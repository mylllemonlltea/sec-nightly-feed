#!/usr/bin/env python3
"""EDGAR Form 424B5 priced follow-on offering collector (robot side).

Environment:
  OFFER_YEARS  comma separated years, default "2026"
  OFFER_MAX    cap on filings per year (smoke test), default 0 = no cap

Per year: read EDGAR's quarterly form index (form.idx) for the four
quarters and keep every Form 424B5 filing. Per filing: the filing
directory index.json -> the EX-FILING FEES exhibit (Exhibit 107, required
on every 424b prospectus supplement since 31 Jan 2022) -> its HTML fee
table gives security type, class title, amount registered, proposed
maximum offering price per unit and maximum aggregate offering price.
For priced equity rows the acceptance datetime and the current ticker
come from the CIK's data.sec.gov submissions JSON (cached per CIK).

Writes data/offerings/offerings_YYYY.csv with columns
  filed, acc_time, cik, ticker, company, acc, sec_type, class_title,
  shares, price, agg, note
(note '' = parsed fee row carrying a per-unit price; else nofee |
 feefail | nofeeq | nopx).

SEC fair-access: declared User-Agent, ~8 requests/second, retries.
Idempotent: unchanged files are not rewritten.
"""

import csv
import io
import json
import os
import re
import time
import urllib.request
from datetime import datetime
from html import unescape
from zoneinfo import ZoneInfo

UA = "InsiderPipe research; Jennifer mail1706841@protonmail.com"
BASE = "https://www.sec.gov"
SEC_DATA = "https://data.sec.gov"
DELAY = 0.12
OUT_DIR = os.path.join("data", "offerings")
COLS = ["filed", "acc_time", "cik", "ticker", "company", "acc", "sec_type",
        "class_title", "shares", "price", "agg", "note"]
ET = ZoneInfo("America/New_York")
REQ = 0
_SUBS = {}


def fetch(url, tries=3):
    global REQ
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read().decode("utf-8", "replace")
            REQ += 1
            time.sleep(DELAY)
            return body
        except Exception as exc:
            last = exc
            time.sleep(1.5 * (i + 1))
    raise last


def parse_idx(text):
    """Rows of EDGAR's quarterly form.idx for Form 424B5."""
    out = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line.endswith(".txt"):
            continue
        parts = line.split(None, 1)
        if len(parts) < 2 or parts[0] != "424B5":
            continue
        rest = parts[1].rsplit(None, 3)
        if len(rest) != 4:
            continue
        out.append(rest)          # company, cik, filed, path
    return out


_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.I | re.S)
_CELL = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")
_FN = re.compile(r"\(\s*\d+\s*\)")


def _txt(s):
    s = _TAG.sub(" ", s)
    s = unescape(s)
    s = s.replace("\xa0", " ").replace("\u200b", "").replace("\u200c", "")
    return re.sub(r"\s+", " ", s).strip()


def _rows(html):
    out = []
    for r in _ROW.findall(html):
        cells = [_txt(c) for c in _CELL.findall(r)]
        if cells:
            out.append(cells)
    return out


def _num(s):
    if not s:
        return None
    t = s.replace(",", "").replace("$", "")
    t = _FN.sub("", t)
    m = re.search(r"-?\d+(?:\.\d+)?", t)
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:
        return None


def _hdr_map(low):
    idx = {}
    for k, c in enumerate(low):
        if "per unit" in c:
            idx.setdefault("price", k)
        elif "aggregate" in c:
            idx.setdefault("agg", k)
        elif "amount" in c and "fee" not in c:
            idx.setdefault("shares", k)
        elif "class" in c:
            idx.setdefault("class", k)
        elif "security type" in c or c.strip() == "type":
            idx.setdefault("type", k)
    return idx


def _pick_fee(items):
    best = None
    for it in items:
        nm = (it.get("name") or "").lower()
        ty = (it.get("type") or "").lower()
        if "filing fee" in ty or "ex-filing" in ty or "exfiling" in ty:
            return it.get("name")
        for k, w in (("filingfee", 1), ("filing_fee", 1), ("exfilingfee", 1),
                     ("ex107", 2), ("ex-107", 2), ("ex_107", 2),
                     ("fee", 3)):
            if k in nm and (best is None or w < best[0]):
                best = (w, it.get("name"))
    return best[1] if best else None


def parse_fee(html):
    """First priced Equity (or Debt) row of the fee table, as a dict."""
    rows = _rows(html)
    hdr = None
    cand = []
    for r in rows:
        low = [c.lower() for c in r]
        j = " ".join(low)
        if "per unit" in j and "aggregate" in j:
            hdr = _hdr_map(low)
            continue
        if hdr is None:
            continue
        if "total" in j:
            continue
        st = None
        for c in r:
            cl = c.strip().lower()
            if cl in ("equity", "debt"):
                st = cl
                break
        if st is None:
            continue
        d = {"sec_type": st, "class_title": "", "shares": None,
             "price": None, "agg": None}

        def cell(key):
            k = hdr.get(key)
            if k is not None and k < len(r):
                return r[k]
            return ""

        d["class_title"] = cell("class")[:120]
        d["shares"] = _num(cell("shares"))
        d["price"] = _num(cell("price"))
        d["agg"] = _num(cell("agg"))
        cand.append(d)
    if not cand:
        return None
    eq = [d for d in cand if d["sec_type"] == "equity"]
    com = [d for d in eq if "common" in d["class_title"].lower()]
    pool = com or eq or cand
    for d in pool:
        if d["price"] is not None and d["price"] > 0:
            return d
    return pool[0]


def sub_info(cik):
    if cik in _SUBS:
        return _SUBS[cik]
    info = {"ticker": "", "acc": {}}
    try:
        doc = json.loads(fetch("%s/submissions/CIK%010d.json"
                               % (SEC_DATA, int(cik))))
    except Exception as exc:
        print("WARN subs %s %s" % (cik, exc))
        _SUBS[cik] = info
        return info
    tk = doc.get("tickers") or []
    info["ticker"] = tk[0] if tk else ""
    rec = (doc.get("filings") or {}).get("recent") or {}
    accs = rec.get("accessionNumber") or []
    ats = rec.get("acceptanceDateTime") or []
    for i, a in enumerate(accs):
        if i < len(ats):
            info["acc"][a] = ats[i]
    _SUBS[cik] = info
    return info


def _fmt(v):
    if v is None:
        return ""
    if abs(v - round(v)) < 1e-9:
        return "%d" % int(round(v))
    return ("%.6f" % v).rstrip("0").rstrip(".")


def process_year(year):
    rows = []
    cap = int(os.environ.get("OFFER_MAX", "0") or "0")
    n = 0
    n_px = 0
    for q in (1, 2, 3, 4):
        url = "%s/Archives/edgar/full-index/%d/QTR%d/form.idx" % (BASE, year, q)
        try:
            idx_text = fetch(url)
        except Exception as exc:
            print("WARN idx %d Q%d %s" % (year, q, exc))
            continue
        lst = parse_idx(idx_text)
        print("idx %d Q%d 424B5 %d" % (year, q, len(lst)))
        for company, cik, filed, path in lst:
            if cap and n >= cap:
                break
            n += 1
            acc = path.rsplit("/", 1)[-1].replace(".txt", "")
            acc_nd = acc.replace("-", "")
            try:
                doc = json.loads(fetch("%s/Archives/edgar/data/%s/%s/index.json"
                                       % (BASE, cik, acc_nd)))
            except Exception as exc:
                print("WARN index %s %s" % (acc, exc))
                continue
            items = (doc.get("directory") or {}).get("item") or []
            fname = _pick_fee(items)
            if not fname:
                rows.append([filed, "", cik, "", company, acc, "", "", "",
                             "", "", "nofee"])
                continue
            try:
                fdoc = fetch("%s/Archives/edgar/data/%s/%s/%s"
                             % (BASE, cik, acc_nd, fname))
            except Exception as exc:
                print("WARN feefetch %s %s" % (acc, exc))
                rows.append([filed, "", cik, "", company, acc, "", "", "",
                             "", "", "feefail"])
                continue
            fee = parse_fee(fdoc)
            if fee is None:
                rows.append([filed, "", cik, "", company, acc, "", "", "",
                             "", "", "nofeeq"])
                continue
            priced = fee["price"] is not None and fee["price"] > 0
            tk = ""
            etime = ""
            if priced:
                n_px += 1
                si = sub_info(cik)
                tk = si["ticker"]
                iso = si["acc"].get(acc, "")
                if iso:
                    try:
                        d = datetime.fromisoformat(
                            iso.replace("Z", "+00:00")).astimezone(ET)
                        filed = d.strftime("%Y-%m-%d")
                        etime = d.strftime("%H:%M")
                    except Exception:
                        pass
            rows.append([filed, etime, cik, tk, company, acc, fee["sec_type"],
                         fee["class_title"], _fmt(fee["shares"]),
                         _fmt(fee["price"]), _fmt(fee["agg"]),
                         "" if priced else "nopx"])
            if n % 250 == 0:
                print("%d %d/%d priced %d req %d" % (year, n, len(lst), n_px,
                                                     REQ))
        if cap and n >= cap:
            break
    rows.sort(key=lambda r: (r[0], r[2]))
    return rows, n_px


def main():
    ys = os.environ.get("OFFER_YEARS", "2026").strip()
    years = [int(x) for x in ys.split(",") if x.strip()]
    os.makedirs(OUT_DIR, exist_ok=True)
    for y in years:
        rows, n_px = process_year(y)
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(COLS)
        w.writerows(rows)
        txt = buf.getvalue()
        path = os.path.join(OUT_DIR, "offerings_%d.csv" % y)
        old = None
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                old = fh.read()
        if old != txt:
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(txt)
        print("DONE %d rows %d priced %d req %d changed %s"
              % (y, len(rows), n_px, REQ, old != txt))
        for r in rows[:2]:
            print("SAMPLE", r)
    print("ALL DONE req %d" % REQ)


if __name__ == "__main__":
    main()

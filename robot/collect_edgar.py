#!/usr/bin/env python3
"""EDGAR Form 4 purchase collector (robot side of the insider pipe).

Fetches SEC's daily master index for recent filing days, downloads each
Form 4 XML, extracts open-market purchases, and writes:
  data/YYYYMMDD.csv  - one file per filing date (backtest history)
  data/recent.csv    - merged last 7 days (live feed)

SEC fair-access policy: declared User-Agent (name + email), 4 parallel
workers (well under SEC's 10 requests/second cap).
Missing daily indexes (holidays, weekends, not-yet-published) are skipped
with a WARN line, not treated as failures.
Idempotent: safe to re-run; unchanged files are not rewritten.
"""

import csv
import io
import json
import os
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from datetime import datetime, timedelta, timezone

UA = "InsiderPipe research; Jennifer mail1706841@protonmail.com"
BASE = "https://www.sec.gov"
WORKERS = 4
CATCHUP_DAYS = int(os.environ.get("CATCHUP_DAYS", "5"))
DATA_DIR = "data"
COLUMNS = ["ticker", "traded", "filed", "code", "shares", "price", "usd",
           "officer", "director", "tenpct", "title", "cik", "company"]


def fetch(url, tries=3, retry_http=False):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            # 403/404 will not fix themselves on retry (missing index file
            # or undeclared-tool block); fail fast instead of stalling.
            if exc.code in (403, 404) and not retry_http:
                raise RuntimeError("fetch failed %s: HTTP %s" % (url, exc.code))
            last = exc
            time.sleep(1.5 * (i + 1))
        except Exception as exc:
            last = exc
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("fetch failed %s: %s" % (url, last))


def parse_master_idx(text):
    rows = []
    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) != 5:
            continue
        cik, company, form, filed, fname = parts
        if form not in ("4", "4/A"):
            continue
        if not fname.startswith("edgar/data/"):
            continue
        rows.append((cik, company, fname))
    return rows


def accession_dir(fname):
    seg = fname.split("/")
    if len(seg) < 4:
        return None, None
    return seg[2], seg[3].replace("-", "").split(".")[0]


def xml_paths_for(cik, acc, fname):
    if fname.endswith(".xml"):
        return [fname]
    url = "%s/Archives/edgar/data/%s/%s/index.json" % (BASE, cik, acc)
    try:
        doc = json.loads(fetch(url, tries=4, retry_http=True))
    except Exception:
        return []
    items = doc.get("directory", {}).get("item", [])
    return ["edgar/data/%s/%s/%s" % (cik, acc, it.get("name", ""))
            for it in items if it.get("name", "").endswith(".xml")]


def local(el):
    return el.tag.split("}")[-1]


def child(el, name):
    if el is None:
        return None
    for c in el:
        if local(c) == name:
            return c
    return None


def val(el):
    if el is None:
        return ""
    v = child(el, "value")
    text = (v.text if v is not None else el.text) or ""
    return text.strip()


def parse_form4(xml_text):
    root = ET.fromstring(xml_text)
    if local(root) != "ownershipDocument":
        return []
    issuer = child(root, "issuer")
    ticker = val(child(issuer, "issuerTradingSymbol")) if issuer is not None else ""
    company = val(child(issuer, "issuerName")) if issuer is not None else ""
    icik = val(child(issuer, "issuerCik")) if issuer is not None else ""

    owner = None
    for cand in root:
        if local(cand) == "reportingOwner":
            rel = child(cand, "reportingOwnerRelationship")
            if rel is not None and val(child(rel, "isOfficer")).lower() in ("true", "1"):
                owner = cand
                break
            if owner is None:
                owner = cand
    officer = director = tenpct = False
    title = ""
    if owner is not None:
        rel = child(owner, "reportingOwnerRelationship")
        officer = val(child(rel, "isOfficer")).lower() in ("true", "1")
        director = val(child(rel, "isDirector")).lower() in ("true", "1")
        tenpct = val(child(rel, "isTenPercentOwner")).lower() in ("true", "1")
        title = val(child(rel, "officerTitle"))

    table = child(root, "nonDerivativeTable")
    if table is None:
        return []
    rows = []
    for tx in table:
        if local(tx) != "nonDerivativeTransaction":
            continue
        coding = child(tx, "transactionCoding")
        if val(child(coding, "transactionCode")).upper() != "P":
            continue
        amounts = child(tx, "transactionAmounts")
        shares = val(child(amounts, "transactionShares"))
        price = val(child(amounts, "transactionPricePerShare"))
        traded = val(child(tx, "transactionDate"))
        try:
            sh = float(shares or 0)
            px = float(price or 0)
        except ValueError:
            continue
        if sh <= 0:
            continue
        rows.append({"ticker": ticker, "traded": traded, "code": "P",
                     "shares": sh, "price": px, "usd": round(sh * px, 2),
                     "officer": int(officer), "director": int(director),
                     "tenpct": int(tenpct), "title": title,
                     "cik": icik, "company": company})
    return rows


def write_csv(path, rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS)
    w.writeheader()
    for r in rows:
        w.writerow({c: r.get(c, "") for c in COLUMNS})
    content = buf.getvalue()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read() == content:
                return False
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return True


def merge_rows(existing, new):
    """Union of two row sets: for each distinct row keep the larger count,
    so a flaky re-collection can never remove rows a previous run caught,
    while joint-filer duplicate rows keep their multiplicity."""
    def key(r):
        return tuple(str(r.get(c, "")) for c in COLUMNS)
    have = Counter(map(key, existing))
    got = Counter(map(key, new))
    by_key = {}
    for r in existing + new:
        by_key.setdefault(key(r), r)
    out = []
    for k in sorted(set(have) | set(got)):
        out.extend([by_key[k]] * max(have[k], got[k]))
    return out


def load_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def collect_filing(entry):
    cik, company, fname = entry
    pcik, acc = accession_dir(fname)
    if not acc:
        return []
    rows = []
    for xp in xml_paths_for(pcik, acc, fname):
        try:
            rows.extend(parse_form4(fetch(BASE + "/Archives/" + xp, tries=4, retry_http=True)))
        except Exception:
            continue
    return rows


def process_day(day):
    ymd = day.strftime("%Y%m%d")
    qtr = (day.month - 1) // 3 + 1
    url = "%s/Archives/edgar/daily-index/%d/QTR%d/master.%s.idx" % (
        BASE, day.year, qtr, ymd)
    try:
        text = fetch(url)
    except Exception as exc:
        print("WARN no index %s (holiday, weekend, or blocked?): %s" % (ymd, exc),
              flush=True)
        return 0
    entries = parse_master_idx(text)
    print("%s filings=%d collecting..." % (ymd, len(entries)), flush=True)
    rows = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for i, found in enumerate(pool.map(collect_filing, entries), 1):
            rows.extend(found)
            if i % 200 == 0:
                print("%s progress %d/%d filings, %d purchase rows so far"
                      % (ymd, i, len(entries), len(rows)), flush=True)
    if not rows:
        print("%s rows=0" % ymd, flush=True)
        return 0
    for r in rows:
        r["filed"] = day.isoformat()
    path = os.path.join(DATA_DIR, ymd + ".csv")
    rows = merge_rows(load_csv(path), rows)
    changed = write_csv(path, rows)
    print("%s rows=%d changed=%s" % (ymd, len(rows), changed), flush=True)
    return len(rows)


def write_recent(days=7):
    today = datetime.now(timezone.utc).date()
    merged = []
    for i in range(days):
        p = os.path.join(DATA_DIR, (today - timedelta(days=i)).strftime("%Y%m%d") + ".csv")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as fh:
                merged.extend(list(csv.DictReader(fh)))
    seen, out = set(), []
    for r in merged:
        k = (r["ticker"], r["traded"], r["filed"], r["shares"], r["price"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    changed = write_csv(os.path.join(DATA_DIR, "recent.csv"), out)
    print("recent.csv rows=%d changed=%s" % (len(out), changed), flush=True)


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    today = datetime.now(timezone.utc).date()
    start = (os.environ.get("BACKFILL_START") or "").strip()
    end = (os.environ.get("BACKFILL_END") or "").strip()
    if start:
        d0 = datetime.strptime(start, "%Y%m%d").date()
        d1 = datetime.strptime(end, "%Y%m%d").date() if end else today - timedelta(days=1)
        days = []
        d = d1
        while d >= d0:
            days.append(d)
            d -= timedelta(days=1)
    else:
        days = [today - timedelta(days=i) for i in range(1, CATCHUP_DAYS + 1)]
    total = 0
    for day in days:
        total += process_day(day)
    write_recent()
    print("done: %d purchase rows across %d day(s)" % (total, len(days)), flush=True)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""SEC Form 3/4/5 quarterly bulk data sets -> insider open-market BUYS (code P).

Emits one row per (ticker, filing date, reporting owner) for open-market
purchases with USD value >= OUT_MIN:

  data/buys_YYYY.csv
      ticker,filed,tdate,cik,off,dir,tp,title,usd,sh,sh_after,ratio,
      first2y,n_own7,n_own30
"""
import csv
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from bisect import bisect_left, bisect_right

UA = "InsiderPipe research; Jennifer mail1706841@protonmail.com"
URLS = (
    "https://www.sec.gov/files/structureddata/data/"
    "insider-transactions-data-sets/%s_form345.zip",
    "https://www.sec.gov/files/datastandardsinnovation/data/"
    "insider-transactions-data-sets/%s_form345.zip",
)
DATA_DIR = "data"
FIRST = (2021, 1)
DELAY = 0.5
OUT_MIN = 10000.0
OUT_COLS = ["ticker", "filed", "tdate", "cik", "off", "dir", "tp", "title",
            "usd", "sh", "sh_after", "ratio", "first2y", "n_own7", "n_own30"]


def fetch(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            print("WARN %s HTTP %s" % (url, exc.code))
        except Exception as exc:
            print("WARN %s %s" % (url, exc))
        time.sleep(2.0 * (i + 1))
    return None


def iso(s):
    s = (s or "").strip()
    if not s:
        return ""
    if len(s) == 8 and s.isdigit():
        return "%s-%s-%s" % (s[:4], s[4:6], s[6:8])
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s.upper() if "-" in s else s, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def members(d):
    out = {}
    for root, _dirs, files in os.walk(d):
        for name in files:
            base = name.upper()
            if base.startswith("SUBMISSION"):
                out["sub"] = os.path.join(root, name)
            elif base.startswith("REPORTINGOWNER"):
                out["own"] = os.path.join(root, name)
            elif base.startswith("NONDERIV_TRANS"):
                out["ndt"] = os.path.join(root, name)
    return out


def open_tsv(path):
    fh = open(path, "r", encoding="utf-8", errors="replace", newline="")
    rd = csv.reader(fh, delimiter="\t")
    hdr = [c.strip().upper() for c in next(rd, [])]
    return hdr, rd


def find_col(hdr, exact, contains=(), excl=()):
    for c in exact:
        if c in hdr:
            return hdr.index(c)
    for i, h in enumerate(hdr):
        if all(k in h for k in contains) and not any(k in h for k in excl):
            return i
    return None


def cell(r, i):
    if i is None or i >= len(r):
        return ""
    return r[i].strip()


def num(s):
    try:
        return float(s)
    except Exception:
        return 0.0


def read_quarter(d, tag):
    mem = members(d)
    for k in ("sub", "own", "ndt"):
        if k not in mem:
            print("WARN %s missing %s table" % (tag, k))
            return []

    hdr, rows = open_tsv(mem["sub"])
    i_acc = find_col(hdr, ["ACCESSION_NUMBER"])
    i_tk = find_col(hdr, ["ISSUERTRADINGSYMBOL", "ISSUERTICKER", "TICKER"],
                    ("SYMBOL",))
    i_fd = find_col(hdr, ["FILING_DATE", "FILED"], ("DATE",))
    if i_acc is None or i_tk is None or i_fd is None:
        print("WARN %s SUBMISSION cols %s" % (tag, hdr))
        return []
    sub = {}
    for r in rows:
        acc = cell(r, i_acc)
        tk = cell(r, i_tk).upper()
        if not acc or not tk:
            continue
        fd = iso(cell(r, i_fd))
        if fd:
            sub[acc] = (tk, fd)

    hdr, rows = open_tsv(mem["own"])
    i_acc = find_col(hdr, ["ACCESSION_NUMBER"])
    i_ci = find_col(hdr, ["RPTOWNERCIK", "RPTOWNER_CIK", "OWNERCIK"], ("CIK",))
    i_rel = find_col(hdr, ["RPTOWNER_RELATIONSHIP"], ("RELATION",))
    i_ttl = find_col(hdr, ["RPTOWNER_TITLE"], ("TITLE",))
    i_nm = find_col(hdr, ["RPTOWNERNAME", "RPTOWNER_NAME"], ("NAME",))
    own = {}
    for r in rows:
        acc = cell(r, i_acc)
        if acc not in sub:
            continue
        cid = cell(r, i_ci) or cell(r, i_nm)
        rel = cell(r, i_rel).upper()
        off = 1 if "OFFICER" in rel else 0
        dr = 1 if ("DIRECTOR" in rel or "DIR" in rel) else 0
        tp = 1 if ("TENPERCENT" in rel or "10%" in rel or "TEN" in rel) else 0
        ttl = cell(r, i_ttl)[:60]
        own.setdefault(acc, []).append((cid, off, dr, tp, ttl))

    hdr, rows = open_tsv(mem["ndt"])
    i_acc = find_col(hdr, ["ACCESSION_NUMBER"])
    i_code = find_col(hdr, ["TRANS_CODE"], ("CODE",), ("_FN",))
    i_sh = find_col(hdr, ["TRANS_SHARES"], ("SHARE",),
                    ("OWNED", "POST", "TOTAL", "_FN"))
    i_px = find_col(hdr, ["TRANS_PRICEPERSHARE", "TRANS_PRICE"], ("PRICE",),
                    ("UNIT", "_FN"))
    i_af = find_col(hdr, ["SHRS_OWND_FOLWNG_TRANS"], ("FOLWNG", "SHARE"),
                    ("_FN",))
    if i_af is None:
        i_af = find_col(hdr, ["SHARES_OWNED_FOLLOWING_TRANS"],
                        ("FOLLOW", "SHARE"), ("_FN",))
    i_td = find_col(hdr, ["TRANS_DATE"], ("TRANS", "DATE"), ("_FN",))
    i_di = find_col(hdr, ["DIRECT_INDIRECT_OWNERSHIP"], ("DIRECT",), ("_FN",))
    if i_acc is None or i_code is None or i_sh is None:
        print("WARN %s NONDERIV_TRANS cols %s" % (tag, hdr))
        return []

    agg = {}
    for r in rows:
        if cell(r, i_code).upper() != "P":
            continue
        acc = cell(r, i_acc)
        if acc not in sub:
            continue
        sh = num(cell(r, i_sh))
        px = num(cell(r, i_px))
        if sh <= 0:
            continue
        usd = sh * px if px > 0 else 0.0
        di = cell(r, i_di).upper()
        if di.startswith("I"):
            continue
        af = num(cell(r, i_af))
        td = iso(cell(r, i_td)) or sub[acc][1]
        key = (acc, di)
        cur = agg.get(key)
        if cur is None:
            agg[key] = [sh, usd, af, td]
        else:
            cur[0] += sh
            cur[1] += usd
            if af > cur[2]:
                cur[2] = af
            if td and td < cur[3]:
                cur[3] = td

    out = []
    n_multi = 0
    for (acc, di), sv in agg.items():
        tk, fd = sub[acc]
        ows = own.get(acc, [])
        if len(ows) > 1:
            n_multi += 1
            continue
        if not ows:
            continue
        cid, off, dr, tp, ttl = ows[0]
        out.append({
            "tk": tk, "fd": fd, "td": sv[3], "cik": cid,
            "off": off, "dir": dr, "tp": tp, "title": ttl,
            "usd": sv[1], "sh": sv[0], "af": sv[2],
        })
    if n_multi:
        print("%s multi-owner accessions skipped %d" % (tag, n_multi))
    return out


def _d(s):
    try:
        return date(int(s[:4]), int(s[5:7]), int(s[8:10]))
    except Exception:
        return None


def score_rows(allrows):
    for r in allrows:
        r["_d"] = _d(r["td"])
        r["ratio"] = r["first2y"] = r["n_own7"] = r["n_own30"] = 0
    allrows.sort(key=lambda x: (x["_d"] is None, x["_d"] or date(1900, 1, 1)))

    hist = {}
    by_tk = {}
    for r in allrows:
        d = r["_d"]
        if d is None:
            continue
        prior = r["af"] - r["sh"]
        if prior > 0:
            r["ratio"] = r["sh"] / prior
        elif r["af"] > 0 and r["af"] >= r["sh"]:
            r["ratio"] = 999.0
        else:
            r["ratio"] = -1.0
        k = (r["tk"], r["cik"])
        lst = hist.get(k)
        if lst is None:
            r["first2y"] = 1
            hist[k] = [d]
        else:
            f2 = 1
            for pd in reversed(lst):
                if (d - pd).days > 730:
                    break
                if pd < d:
                    f2 = 0
                    break
            r["first2y"] = f2
            if lst[-1] != d:
                lst.append(d)
        by_tk.setdefault(r["tk"], []).append((d, r["cik"], r))

    for tk, ev in by_tk.items():
        ev.sort(key=lambda x: x[0])
        ds = [x[0] for x in ev]
        for d, cik, r in ev:
            hi = bisect_right(ds, d)
            lo7 = bisect_left(ds, d - timedelta(days=6))
            lo30 = bisect_left(ds, d - timedelta(days=29))
            r["n_own7"] = len(set(x[1] for x in ev[lo7:hi]))
            r["n_own30"] = len(set(x[1] for x in ev[lo30:hi]))
    return allrows


def write_year(year, rows):
    if not os.path.isdir(DATA_DIR):
        os.makedirs(DATA_DIR)
    path = os.path.join(DATA_DIR, "buys_%d.csv" % year)
    lines = [",".join(OUT_COLS)]
    for r in sorted(rows, key=lambda x: (x["fd"], x["tk"], x["cik"])):
        lines.append("%s,%s,%s,%s,%d,%d,%d,%s,%d,%d,%d,%.4f,%d,%d,%d" % (
            r["tk"], r["fd"], r["td"], r["cik"], r["off"], r["dir"],
            r["tp"], r["title"].replace(",", " "), int(round(r["usd"])),
            int(round(r["sh"])), int(round(r["af"])), r["ratio"],
            r["first2y"], r["n_own7"], r["n_own30"]))
    txt = "\n".join(lines) + "\n"
    old = None
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            old = fh.read()
    if old != txt:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(txt)
    print("wrote %s rows %d bytes %d%s" % (path, len(rows), len(txt),
                                           "" if old != txt else " (same)"))


def main():
    now = datetime.now(timezone.utc)
    qs = []
    y, q = FIRST
    last = (now.year, (now.month - 1) // 3 + 1)
    while (y, q) <= last:
        qs.append((y, q))
        q += 1
        if q > 4:
            y, q = y + 1, 1

    allrows = []
    n_ok = 0
    strict = os.environ.get("BUYS_STRICT", "") == "1"
    for (y, q) in qs:
        tag = "%dq%d" % (y, q)
        raw = None
        for pat in URLS:
            raw = fetch(pat % tag)
            if raw is not None:
                break
            time.sleep(DELAY)
        if raw is None:
            print("%s not available yet" % tag)
            continue
        time.sleep(DELAY)
        tmp = tempfile.mkdtemp(prefix="buys_")
        try:
            arch = os.path.join(tmp, "q.zip")
            with open(arch, "wb") as fh:
                fh.write(raw)
            del raw
            out = os.path.join(tmp, "x")
            shutil.unpack_archive(arch, out)
            rows = read_quarter(out, tag)
        except Exception as exc:
            print("WARN %s parse failed: %s" % (tag, exc))
            if strict:
                raise
            continue
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        n_ok += 1
        print("%s rows %d" % (tag, len(rows)))
        allrows.extend(rows)

    print("scoring %d rows" % len(allrows))
    score_rows(allrows)
    keep = [r for r in allrows if r["usd"] >= OUT_MIN]
    print("kept %d rows at usd >= %d" % (len(keep), int(OUT_MIN)))
    by_year = {}
    for r in keep:
        by_year.setdefault(r["fd"][:4], []).append(r)
    for yr in sorted(by_year):
        write_year(int(yr), by_year[yr])
    print("DONE quarters %d of %d" % (n_ok, len(qs)))
    if n_ok == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()

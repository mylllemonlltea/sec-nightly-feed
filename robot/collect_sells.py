#!/usr/bin/env python3
"""SEC Form 3/4/5 quarterly bulk data sets -> insider open-market SALES.

Downloads SEC's quarterly "Insider Transactions Data Sets" archives and keeps
non-derivative open-market sales (NONDERIV_TRANS TRANS_CODE == 'S'),
aggregated per (ticker, filing date) into:

  data/sells_YYYY.csv
      ticker,filed,n_owners,usd,sh,n_tx,off_n,usd_off,max_usd

  n_owners : distinct reporting owners with a code-S sale filed that day
  usd, sh  : quoted value and share count of those sales
  n_tx     : number of code-S transaction rows
  off_n    : distinct owners flagged isOfficer
  usd_off  : usd when at least one owner of the filing is an officer
  max_usd  : largest single transaction value

Run by hand (workflow_dispatch) - not part of the daily edgar.yml schedule.
Also used once for the 2021..2026 backfill. SEC fair-access policy: declared
User-Agent, polite delay between requests, skip missing quarters.
"""

import csv
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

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
OUT_COLS = ["ticker", "filed", "n_owners", "usd", "sh", "n_tx", "off_n",
            "usd_off", "max_usd"]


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
        except Exception as exc:  # noqa: BLE001 - keep going on one bad quarter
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
    # SEC data sets write dates as DD-MON-YYYY (e.g. 04-JAN-2021)
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s.upper() if "-" in s else s, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def members(d):
    """Locate the three TSV tables in an unpacked quarter directory."""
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
    """Return (header, row iterator) over a TSV, header keys upper-cased."""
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
    except Exception:  # noqa: BLE001
        return 0.0


_seen_hdr = set()


def note(tag, name, hdr):
    """Print a table header once per run (diagnostics for the column map)."""
    if name in _seen_hdr:
        return
    _seen_hdr.add(name)
    print("%s hdr %s %s" % (tag, name, ",".join(hdr)))


def read_quarter(d, tag):
    """Return {(ticker, filed): [set_owners, set_off, usd, sh, ntx, max_usd]}."""
    mem = members(d)
    for k in ("sub", "own", "ndt"):
        if k not in mem:
            print("WARN %s missing %s table" % (tag, k))
            return {}

    hdr, rows = open_tsv(mem["sub"])
    note(tag, "sub", hdr)
    i_acc = find_col(hdr, ["ACCESSION_NUMBER"])
    i_tk = find_col(hdr, ["ISSUERTRADINGSYMBOL", "ISSUERTICKER", "TICKER"],
                    ("SYMBOL",))
    i_fd = find_col(hdr, ["FILING_DATE", "FILED"], ("FILING", "DATE"))
    if i_acc is None or i_tk is None or i_fd is None:
        print("WARN %s SUBMISSION cols %s" % (tag, hdr))
        return {}
    sub = {}
    n_sub = 0
    for r in rows:
        n_sub += 1
        acc = cell(r, i_acc)
        tk = cell(r, i_tk).upper()
        if not acc or not tk:
            continue
        fd = iso(cell(r, i_fd))
        if fd:
            sub[acc] = (tk, fd)
    print("%s submission rows %d accs %d" % (tag, n_sub, len(sub)))

    hdr, rows = open_tsv(mem["ndt"])
    note(tag, "ndt", hdr)
    i_acc = find_col(hdr, ["ACCESSION_NUMBER"])
    i_code = find_col(hdr, ["TRANS_CODE"], ("CODE",), ("_FN",))
    i_sh = find_col(hdr, ["TRANS_SHARES"], ("SHARE",),
                    ("OWNED", "POST", "TOTAL", "_FN"))
    i_px = find_col(hdr, ["TRANS_PRICEPERSHARE", "TRANS_PRICE"], ("PRICE",),
                    ("UNIT", "_FN"))
    if i_acc is None or i_code is None or i_sh is None:
        print("WARN %s NONDERIV_TRANS cols %s" % (tag, hdr))
        return {}
    sells = {}
    for r in rows:
        if cell(r, i_code).upper() != "S":
            continue
        acc = cell(r, i_acc)
        if acc not in sub:
            continue
        sh = num(cell(r, i_sh))
        px = num(cell(r, i_px))
        usd = sh * px if px > 0 else 0.0
        cur = sells.get(acc)
        if cur is None:
            sells[acc] = [sh, usd, 1, usd]
        else:
            cur[0] += sh
            cur[1] += usd
            cur[2] += 1
            if usd > cur[3]:
                cur[3] = usd
    if not sells:
        return {}

    hdr, rows = open_tsv(mem["own"])
    note(tag, "own", hdr)
    i_acc = find_col(hdr, ["ACCESSION_NUMBER"])
    i_ci = find_col(hdr, ["RPTOWNERCIK", "RPTOWNER_CIK", "OWNERCIK"],
                    ("CIK",))
    i_of = find_col(hdr, ["RPTOWNER_RELATIONSHIP",
                          "RPTOWNER_OFFICER_INDICATOR"], ("OFFICER",))
    i_nm = find_col(hdr, ["RPTOWNERNAME", "RPTOWNER_NAME"], ("NAME",))
    owners = {}
    for r in rows:
        acc = cell(r, i_acc)
        if acc not in sells:
            continue
        cid = cell(r, i_ci) or cell(r, i_nm)
        rel = cell(r, i_of).upper()
        is_off = "OFFICER" in rel or rel in ("1", "Y", "YES", "TRUE", "T",
                                             "1.0")
        owners.setdefault(acc, []).append((cid, is_off))

    agg = {}
    for acc, sv in sells.items():
        tk, fd = sub[acc]
        rec = agg.get((tk, fd))
        if rec is None:
            rec = agg[(tk, fd)] = [set(), set(), 0.0, 0.0, 0, 0.0]
        for cid, is_off in owners.get(acc, []):
            rec[0].add(cid)
            if is_off:
                rec[1].add(cid)
        rec[2] += sv[1]
        rec[3] += sv[0]
        rec[4] += sv[2]
        if sv[3] > rec[5]:
            rec[5] = sv[3]
    return agg


def write_year(year, agg):
    if not os.path.isdir(DATA_DIR):
        os.makedirs(DATA_DIR)
    path = os.path.join(DATA_DIR, "sells_%d.csv" % year)
    lines = [",".join(OUT_COLS)]
    for (tk, fd) in sorted(agg):
        rec = agg[(tk, fd)]
        lines.append("%s,%s,%d,%d,%d,%d,%d,%d,%d" % (
            tk, fd, len(rec[0]), int(round(rec[2])), int(round(rec[3])),
            rec[4], len(rec[1]),
            int(round(rec[2])) if rec[1] else 0, int(round(rec[5]))))
    txt = "\n".join(lines) + "\n"
    old = None
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            old = fh.read()
    if old != txt:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(txt)
    print("wrote %s rows %d bytes %d%s" % (path, len(agg), len(txt),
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

    # one filing-year is held in memory at a time (a quarter maps to one year)
    agg_y = {}
    cur_y = None
    n_ok = 0
    strict = os.environ.get("SELLS_STRICT", "") == "1"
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
        tmp = tempfile.mkdtemp(prefix="sells_")
        try:
            arch = os.path.join(tmp, "q.zip")
            with open(arch, "wb") as fh:
                fh.write(raw)
            del raw
            out = os.path.join(tmp, "x")
            shutil.unpack_archive(arch, out)
            agg = read_quarter(out, tag)
        except Exception as exc:  # noqa: BLE001 - report and move on
            print("WARN %s parse failed: %s" % (tag, exc))
            if strict:
                raise
            continue
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        n_ok += 1
        print("%s rows %d" % (tag, len(agg)))
        for key, rec in agg.items():
            fy = int(key[1][:4])
            if cur_y is not None and fy != cur_y:
                write_year(cur_y, agg_y)
                agg_y = {}
            cur_y = fy
            cur = agg_y.get(key)
            if cur is None:
                agg_y[key] = rec
            else:
                cur[0] |= rec[0]
                cur[1] |= rec[1]
                cur[2] += rec[2]
                cur[3] += rec[3]
                cur[4] += rec[4]
                if rec[5] > cur[5]:
                    cur[5] = rec[5]

    if cur_y is not None:
        write_year(cur_y, agg_y)
    print("DONE quarters %d of %d" % (n_ok, len(qs)))
    if n_ok == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()

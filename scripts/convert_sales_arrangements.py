#!/usr/bin/env python3
"""
Convert SRPE Sales Arrangement (SA) PDFs to text, resumably.

Sales arrangements are bilingual statutory forms (prose, not tables), so they
are read with PyMuPDF rather than Tabula. PDFs are only ever read from the
source drive; nothing but extracted text is written elsewhere.

Steps (each is safe to stop and re-run; finished files are skipped):

  unzip  Unzip "Sales Arrangements Backfill*.zip" in place and verify.
  text   Extract the text layer of every *SA.pdf into <out>/sa_text.csv
         (one row per PDF, pages separated by form feed). Files with no
         usable text layer are marked method=needs_ocr.
  ocr    OCR the needs_ocr files (tesseract eng+chi_tra, pages rendered in
         memory) into <out>/sa_text_ocr.csv.

Pause: create a file named STOP in --work, or pass --max-minutes. The step
finishes the batch in progress, saves, and exits.

Usage:
  python scripts/convert_sales_arrangements.py unzip --src <weekly_dl>
  python scripts/convert_sales_arrangements.py text --src <weekly_dl> --out <csv_SA> --work <dir>
  python scripts/convert_sales_arrangements.py ocr  --src <weekly_dl> --out <csv_SA> --work <dir>

Requires: PyMuPDF (fitz); for ocr also the `tesseract` binary on PATH (eng + chi_tra).
"""
import argparse
import csv
import glob
import io
import os
import re
import subprocess
import sys
import time
import zipfile
from multiprocessing import Pool

csv.field_size_limit(1 << 30)

ZIP_GLOB = "Sales Arrangements Backfill*.zip"
DIR_GLOB = "Sales Arrangements Backfill - *"
BATCH = 200
FIELDS = ["code", "dev_id", "rel_path", "bytes", "pages", "chars",
          "page_chars", "method", "error", "text"]


# ----------------------------------------------------------------- helpers
def _member_name(info):
    """Zip member name as UTF-8 (Drive zips may omit the UTF-8 flag)."""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        return info.filename.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return info.filename


def list_pdfs(src):
    out = []
    for d in sorted(glob.glob(os.path.join(src, DIR_GLOB))):
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            for f in files:
                if f.startswith("._") or not f.lower().endswith("sa.pdf"):
                    continue
                out.append(os.path.join(root, f))
    return sorted(out)


def should_stop(work, t0, max_minutes):
    if work and os.path.exists(os.path.join(work, "STOP")):
        print("STOP file found; pausing.", flush=True)
        return True
    if max_minutes and (time.time() - t0) > max_minutes * 60:
        print("Time limit reached; pausing.", flush=True)
        return True
    return False


class ResumableCsv:
    """Append-only CSV with a sidecar byte offset of the last complete batch."""

    def __init__(self, path):
        self.path = path
        self.prog = path + ".progress"
        offset = 0
        if os.path.exists(self.prog):
            offset = int(open(self.prog).read().strip() or 0)
        elif os.path.exists(path) and os.path.getsize(path) > 0:
            offset = os.path.getsize(path)  # copied without its sidecar: trust it, never wipe
            self._save(offset)
        if not os.path.exists(path) or offset == 0:
            buf = io.StringIO()
            csv.writer(buf).writerow(FIELDS)
            with open(path, "wb") as fh:
                fh.write(buf.getvalue().encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            offset = os.path.getsize(path)
            self._save(offset)
        elif os.path.getsize(path) != offset:
            with open(path, "r+b") as fh:  # drop a half-written batch
                fh.truncate(offset)

    def _save(self, offset):
        with open(self.prog, "w") as fh:
            fh.write(str(offset))
            fh.flush()
            os.fsync(fh.fileno())

    def done_codes(self):
        with open(self.path, newline="", encoding="utf-8") as fh:
            return {r["code"]: r for r in
                    ({k: v for k, v in row.items() if k != "text"}
                     for row in csv.DictReader(fh))}

    def append(self, rows):
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=FIELDS)
        for r in rows:
            w.writerow(r)
        with open(self.path, "ab") as fh:
            fh.write(buf.getvalue().encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        self._save(os.path.getsize(self.path))


def _base_row(path, src):
    code = os.path.splitext(os.path.basename(path))[0]
    m = re.search(r"\[(\d+)\]", os.path.basename(os.path.dirname(path)))
    return {"code": code, "dev_id": m.group(1) if m else "",
            "rel_path": os.path.relpath(path, src),
            "bytes": os.path.getsize(path), "pages": "", "chars": "",
            "page_chars": "", "method": "", "error": "", "text": ""}


# -------------------------------------------------------------------- unzip
def cmd_unzip(a):
    n_new = n_ok = 0
    expected = {}
    for z in sorted(glob.glob(os.path.join(a.src, ZIP_GLOB))):
        with zipfile.ZipFile(z) as zf:
            for info in zf.infolist():
                name = _member_name(info)
                if name.endswith("/") or name.startswith("./"):
                    continue
                dest = os.path.join(a.src, name)
                expected[dest] = info.file_size
                if os.path.exists(dest) and os.path.getsize(dest) == info.file_size:
                    n_ok += 1
                    continue
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                tmp = dest + ".part"
                with zf.open(info) as fi, open(tmp, "wb") as fo:
                    while True:
                        chunk = fi.read(1 << 20)
                        if not chunk:
                            break
                        fo.write(chunk)
                os.replace(tmp, dest)
                n_new += 1
                if n_new % 1000 == 0:
                    print(f"  unzipped {n_new}", flush=True)
    bad = [p for p, s in expected.items()
           if not os.path.exists(p) or os.path.getsize(p) != s]
    print(f"zip members: {len(expected)}  newly written: {n_new}  "
          f"already present: {n_ok}  missing/size mismatch: {len(bad)}  "
          f"bytes: {sum(expected.values())}")
    for p in bad[:20]:
        print("  BAD", p)
    return 1 if bad else 0


# --------------------------------------------------------------------- text
def _extract_one(args):
    path, src = args
    import fitz
    row = _base_row(path, src)
    try:
        with fitz.open(path) as doc:
            pages = [p.get_text() for p in doc]
        pc = [len(t.strip()) for t in pages]
        row.update(pages=len(pages), chars=sum(pc),
                   page_chars=" ".join(map(str, pc)),
                   text="\f".join(pages))
        # no usable text layer on at least one page -> OCR later
        row["method"] = "text" if pages and min(pc) >= 50 else "needs_ocr"
    except Exception as exc:  # corrupt / encrypted PDF
        row.update(method="failed", error=f"{type(exc).__name__}: {exc}"[:300])
    return row


def cmd_text(a):
    t0 = time.time()
    os.makedirs(a.out, exist_ok=True)
    os.makedirs(a.work, exist_ok=True)
    store = ResumableCsv(os.path.join(a.out, "sa_text.csv"))
    done = store.done_codes()
    todo = [p for p in list_pdfs(a.src)
            if os.path.splitext(os.path.basename(p))[0] not in done]
    print(f"done {len(done)}  to do {len(todo)}", flush=True)
    with Pool(a.jobs) as pool:
        for i in range(0, len(todo), BATCH):
            if should_stop(a.work, t0, a.max_minutes):
                break
            rows = pool.map(_extract_one, [(p, a.src) for p in todo[i:i + BATCH]])
            store.append(rows)
            print(f"  {len(done) + i + len(rows)} files  "
                  f"{(time.time() - t0) / 60:.1f} min", flush=True)
    summarize(store)


def summarize(store):
    from collections import Counter
    c = Counter(r["method"] for r in store.done_codes().values())
    print("rows by method:", dict(c), flush=True)


# ---------------------------------------------------------------------- ocr
def _ocr_one(args):
    path, src, page_chars, dpi = args
    import fitz
    row = _base_row(path, src)
    try:
        out = []
        with fitz.open(path) as doc:
            for n, page in enumerate(doc):
                if page_chars and n < len(page_chars) and page_chars[n] >= 50:
                    out.append(page.get_text())  # keep a good text layer
                    continue
                png = page.get_pixmap(dpi=dpi).tobytes("png")
                res = subprocess.run(
                    ["tesseract", "stdin", "stdout", "-l", "eng+chi_tra",
                     "--psm", "6"],
                    input=png, capture_output=True, timeout=300)
                out.append(res.stdout.decode("utf-8", "replace"))
        pc = [len(t.strip()) for t in out]
        row.update(pages=len(out), chars=sum(pc),
                   page_chars=" ".join(map(str, pc)), method="ocr",
                   text="\f".join(out))
    except Exception as exc:
        row.update(method="failed", error=f"{type(exc).__name__}: {exc}"[:300])
    return row


def cmd_ocr(a):
    t0 = time.time()
    os.makedirs(a.work, exist_ok=True)
    base = ResumableCsv(os.path.join(a.out, "sa_text.csv")).done_codes()
    store = ResumableCsv(os.path.join(a.out, "sa_text_ocr.csv"))
    done = store.done_codes()
    todo = [(os.path.join(a.src, r["rel_path"]), a.src,
             [int(x) for x in r["page_chars"].split()], a.dpi)
            for c, r in sorted(base.items())
            if r["method"] == "needs_ocr" and c not in done]
    if a.force_list:  # text layer exists but is unusable (e.g. unmapped fonts): OCR every page
        force = [l.strip() for l in open(a.force_list) if l.strip()]
        todo += [(os.path.join(a.src, base[c]["rel_path"]), a.src, [], a.dpi)
                 for c in force if c in base and c not in done]
    print(f"ocr done {len(done)}  to do {len(todo)}", flush=True)
    step = max(a.jobs * 2, 8)
    with Pool(a.jobs) as pool:
        for i in range(0, len(todo), step):
            if should_stop(a.work, t0, a.max_minutes):
                break
            rows = pool.map(_ocr_one, todo[i:i + step])
            store.append(rows)
            print(f"  {len(done) + i + len(rows)} files  "
                  f"{(time.time() - t0) / 60:.1f} min", flush=True)
    summarize(store)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["unzip", "text", "ocr"])
    ap.add_argument("--src", required=True, help="folder holding the SA zips / unzipped folders")
    ap.add_argument("--out", help="output folder for sa_text.csv (e.g. hk_re/csv_SA)")
    ap.add_argument("--work", help="local working folder (STOP file is looked for here)")
    ap.add_argument("--max-minutes", type=float, default=0)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--dpi", type=int, default=200)
    ap.add_argument("--force-list", help="ocr: file of codes to OCR in full even though they have a text layer")
    a = ap.parse_args()
    if a.step != "unzip" and not (a.out and a.work):
        ap.error("--out and --work are required for text / ocr")
    return {"unzip": cmd_unzip, "text": cmd_text, "ocr": cmd_ocr}[a.step](a) or 0


if __name__ == "__main__":
    sys.exit(main())

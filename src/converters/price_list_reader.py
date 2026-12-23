"""Price-list reader: PDF -> one checked CSV row per unit, without Tabula.

Used by the weekly job as the fallback for price lists that Tabula cannot
convert (src/converters/convert.py). Entry point: convert_price_list().

Moved here on 2026-12-22 from the payment-terms work
(dataprep/out/bkp2_merge_evidence_20261202/reader/pl_reader2.py), unchanged
except that a unit with a price history prints its area once, not on every row,
and that two parts tied to that project's data are not used here:
  * the list-number correction that needed a table of known lists (PL_FIX5)
    is removed;
  * the cross-check of OCR rows against other lists and registers (PL_REG)
    stays in the code but has no data in the weekly job, so it is inert.
OCR (added 2026-12-23): convert_price_list(ocr_pages=...) reads the named pages
with tesseract and the rest from the text layer. The original accepted an OCR
row only when another list or the register of the same development confirmed
its unit. The weekly job has no such data, so self_verify() stands in for it:
an OCR row is written only when two independent reads of its floor and unit
agree (see self_verify). Rows that fail go to the rejects, never to the CSV.

Original description:

Price-list PDF -> unit-table CSV that clean_po_v2.R reads (bare-named file => its value-anchored Metric-Job parser).

One reader for both sources:
  text : words from the PDF text layer (PyMuPDF page.get_text("words")), table rules from the vector drawings;
  ocr  : the page rendered with PyMuPDF and read by tesseract (TSV word boxes), table rules found in the raster;
         the floor and unit cells are re-read in a second tesseract pass on a stacked image of those cells only
         (whitelist A-Z0-9), because whole-page OCR confuses "A1"/"Al", "A9"/"AQ".
Table model: one record per saleable-area token "m2 (ft2)" in the area column; the record's row band is the pair of
horizontal rules around it; block / floor / unit come from the cells of the Block, Floor and Unit columns (located by
their English header words) that span the record's centre, so merged floor/block cells are shared correctly.
Row-level checks (a record failing one is rejected and logged, never written):
  A  area: ft2 == round(m2 * 10.7639) +/- 1
  P  every price: |price / m2 - rate_m2| <= 1   (rate per m2 printed on the same record) or, when only the per-ft2 rate
     is printed, |price / ft2 - rate_ft2| <= max(1, 0.4%)
  U  unit and floor shaped like codes; no repeated (block, floor, unit) in one list
  ocr rows must pass P with a printed rate; text rows without any rate are kept (flag 'nocheck').
Output CSV (no header): canonical header rows (name, address, print date + list number, revision rows) then one row per
price: "block floor unit", "m2 (ft2)", price, "rate_m2 (rate_ft2)"; a unit with a price history gets one row per price,
oldest first, with the area on the first of them only (the cleaner's TW step joins them: price = last, old_price = the one before).
usage: python3 -I pl_reader.py <jobs.csv: stem,path,mode> <outdir> <workers> [dpi]
"""
import collections, csv, gzip, json, os, re, subprocess, sys, tempfile, time
import fitz
import numpy as np

ENV = dict(os.environ, OMP_THREAD_LIMIT="1")
## pl_reader2: switches (env, "1" = on; all off reproduces pl_reader.py)
FORCE = set()   # switches turned on by convert_price_list() for files with OCR pages
SW = lambda k: k in FORCE or os.environ.get(k, "0") == "1"
TIMEOUTS = [0]  # tesseract calls stopped by the time limit (reset per file)
def page_timeout():
    try: return float(os.environ.get("HKRE_OCR_PAGE_TIMEOUT", "120"))
    except ValueError: return 120.0
def run_tess(cmd):
    """tesseract with the per-call time limit; '' when it runs out"""
    try:
        return subprocess.run(cmd, capture_output=True, env=ENV, timeout=page_timeout()).stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        TIMEOUTS[0] += 1; return ""
# PL_FIX1 area m2 read with a spaced or comma decimal ("26. 390 (284)", "26,670 (287)"), guarded by ft2 >= 100 and ft2/m2 in [9, 12]
# PL_FIX2 area cell re-read (OCR pages): an area-like token whose ratio fails is re-read from a 300-dpi crop of its line
# PL_FIX3 reject an OCR row whose floor re-read contradicts a clean "NN/F" read on the page OCR
# PL_FIX4 580171-style cipher text layer: floor / unit taken from the decoded text layer (map learned per file)
# PL_REPARSE  reuse stored OCR word boxes + header lines (PL_INTERMED_IN/<stem>.json.gz); re-render only for rules and cell re-reads
JUNK = re.compile(r"Balcony|露台|Utility|Platform|工作平台|Verandah|陽台|n/a|^[:：;]$|^-+$|^—+$|座$|^Block$|^Name$|^Floor$|^Unit$|^Flat$")
R_AREA = re.compile(r"(\d{1,3}(?:,\d{3})?\.\d{1,3})\s*\(\s*(\d[\d,]{1,6})\s*\.?\s*\)")
R_AREA_SP = re.compile(r"(\d{1,3}(?:,\d{3})?\.\s\d{1,3})\s*\(\s*(\d[\d,]{1,6})\s*\.?\s*\)")
R_AREA_CM = re.compile(r"(?<![\d,.])(\d{1,3}),\s?(\d{3})(?![\d.,])\s*\(\s*(\d[\d,]{1,6})\s*\.?\s*\)")
R_AREA_ANY = re.compile(r"(?<![\d,.])(\d{1,4})\.\s?(\d{1,3})\s*\(\s*(\d[\d,]{0,5})\s*\.?\s*\)")
R_PRICE = re.compile(r"(?<![\d,.])\$?\s?(\d{1,3}(?:,\d{3}){2,})(?![\d,])")
R_RM2 = re.compile(r"(?<![\d,.(])\$?(\d{2,3},\d{3})(?:\.\d\d)?(?![\d,])(?!\s*\))")
R_RF2 = re.compile(r"\(\s*\$?(\d{1,2},\d{3})(?:\.\d\d)?\s*\.?\s*\)")
R_DATE = re.compile(r"(\d{1,2})\s*[/\-.]\s*(\d{1,2}|[A-Za-z]{3,9})\s*[/\-.]\s*(\d{4}|\d{2})\b|(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})|(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
R_LNO = re.compile(r"^[0-9]{1,3}[A-Z]{0,4}[0-9]?$")
MON = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}

# ---------------------------------------------------------------- page sources
def text_page(page):
    m = page.rotation_matrix
    W = []
    for w in page.get_text("words"):
        r = fitz.Rect(w[:4]) * m
        W.append((r.x0, r.y0, r.x1, r.y1, w[4]))
    def highlight(b):   # a box that only wraps a word or a few (background behind text) is not a table cell
        ws = [w for w in W if b.x0 - 1 <= (w[0] + w[2]) / 2 <= b.x1 + 1 and b.y0 - 1 <= (w[1] + w[3]) / 2 <= b.y1 + 1]
        if not ws: return False
        return (abs(min(w[0] for w in ws) - b.x0) < 2 and abs(max(w[2] for w in ws) - b.x1) < 2
                and abs(min(w[1] for w in ws) - b.y0) < 2 and abs(max(w[3] for w in ws) - b.y1) < 2)
    H, V = [], []
    for d in page.get_drawings():
        for it in d["items"]:
            if it[0] == "l":
                p1, p2 = it[1] * m, it[2] * m
                if abs(p1.y - p2.y) < 1.5 and abs(p1.x - p2.x) > 5: H.append((p1.y, min(p1.x, p2.x), max(p1.x, p2.x)))
                elif abs(p1.x - p2.x) < 1.5 and abs(p1.y - p2.y) > 5: V.append((p1.x, min(p1.y, p2.y), max(p1.y, p2.y)))
            elif it[0] == "re":
                r = it[1] * m
                if r.height < 2.5 and r.width > 5: H.append(((r.y0 + r.y1) / 2, r.x0, r.x1))
                elif r.width < 2.5 and r.height > 5: V.append(((r.x0 + r.x1) / 2, r.y0, r.y1))
                elif r.width > 5 and r.height > 5 and not (r.height < 30 and highlight(r)):
                    H += [(r.y0, r.x0, r.x1), (r.y1, r.x0, r.x1)]; V += [(r.x0, r.y0, r.y1), (r.x1, r.y0, r.y1)]
    return W, H, V, 1.0, None

def raster_rules(a):
    d = a < 140
    H, V = [], []
    def runs(line, minlen):
        m = np.concatenate([[0], line.astype(np.int8), [0]]); dd = np.diff(m)
        return [(s, e) for s, e in zip(np.where(dd == 1)[0], np.where(dd == -1)[0]) if e - s >= minlen]
    hmin = max(60, int(a.shape[1] * 0.03)); vmin = max(60, int(a.shape[0] * 0.03))
    for y in np.where(d.sum(1) > hmin)[0]:
        for s, e in runs(d[y], hmin): H.append((float(y), float(s), float(e)))
    for x in np.where(d.sum(0) > vmin)[0]:
        for s, e in runs(d[:, x], vmin): V.append((float(x), float(s), float(e)))
    return H, V

def tess(png, psm, extra=()):
    rows = run_tess(["tesseract", png, "stdout", "-l", "eng", "--psm", str(psm)] + list(extra) + ["tsv"]).splitlines()
    out = []
    for ln in rows[1:]:
        f = ln.split("\t")
        if len(f) < 12 or not f[11].strip(): continue
        l, t, w, h = map(int, f[6:10])
        out.append((float(l), float(t), float(l + w), float(t + h), f[11].strip(), float(f[10]), (int(f[2]), int(f[3]), int(f[4]))))
    return out

def ocr_page_stored(page, dpi, words):
    """PL_REPARSE: stored OCR word boxes; the page is re-rendered only for the table rules (and later the cell re-reads)"""
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    H, V = raster_rules(a)
    return [tuple(w) for w in words], H, V, dpi / 72.0, (None, a, page)

def ocr_page(page, dpi, tmpdir):
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    png = os.path.join(tmpdir, "p.png"); pix.save(png)
    a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    W = [w[:5] for w in tess(png, 6)]
    H, V = raster_rules(a)
    return W, H, V, dpi / 72.0, (png, a, page)

# ---------------------------------------------------------------- geometry helpers
def clus(vals, tol):
    vals = sorted(vals); out = []
    for v in vals:
        if out and v - out[-1][-1] <= tol: out[-1].append(v)
        else: out.append([v])
    return [sum(c) / len(c) for c in out]

def lines_of(W, s):
    ws = sorted(W, key=lambda w: ((w[1] + w[3]) / 2, w[0])); L, cur, cy = [], [], None
    for w in ws:
        y = (w[1] + w[3]) / 2; h = max(w[3] - w[1], 1)
        if cy is not None and abs(y - cy) > 0.45 * h: L.append(sorted(cur)); cur = []
        cur.append(w); cy = y if len(cur) == 1 else (cy * (len(cur) - 1) + y) / len(cur)
    if cur: L.append(sorted(cur))
    return L

def tokens(W, s):
    """regex tokens over physical lines, each with the bbox of the words it spans"""
    T = []
    for ln in lines_of(W, s):
        txt = ""; spans = []
        for w in ln:
            if txt: txt += " "
            spans.append((len(txt), len(txt) + len(w[4]), w)); txt += w[4]
        def bbox(a, b):
            ws = [w for (s0, s1, w) in spans if s0 < b and s1 > a]
            return (min(w[0] for w in ws), min(w[1] for w in ws), max(w[2] for w in ws), max(w[3] for w in ws))
        got = []
        for m in R_AREA.finditer(txt):
            m2 = float(m.group(1).replace(",", "")); f2 = float(m.group(2).replace(",", ""))
            if f2 >= 100 and 9 <= f2 / m2 <= 12: T.append(("area", (m2, f2), bbox(*m.span()), m.span(), id(ln))); got.append(m.span())
        if SW("PL_FIX1"):
            for rx, conv in ((R_AREA_SP, lambda m: (float(m.group(1).replace(",", "").replace(" ", "")), m.group(2))),
                             (R_AREA_CM, lambda m: (float(m.group(1) + "." + m.group(2)), m.group(3)))):
                for m in rx.finditer(txt):
                    if any(a < m.end() and m.start() < b for a, b in got): continue
                    m2, f2 = conv(m); f2 = float(f2.replace(",", ""))
                    if m2 > 0 and f2 >= 100 and 9 <= f2 / m2 <= 12:
                        T.append(("area", (m2, f2), bbox(*m.span()), m.span(), id(ln), "fix1")); got.append(m.span())
        if SW("PL_FIX2"):   # area-like tokens whose ratio fails: candidates for the area cell re-read
            for m in R_AREA_ANY.finditer(txt):
                if any(a < m.end() and m.start() < b for a, b in got): continue
                f2 = float(m.group(3).replace(",", ""))
                if f2 >= 100: T.append(("area_bad", None, bbox(*m.span()), m.span(), id(ln)))
        for m in R_PRICE.finditer(txt):
            v = int(m.group(1).replace(",", ""))
            if v >= 1_000_000: T.append(("price", v, bbox(*m.span(1)), m.span(1), id(ln)))
        for m in R_RF2.finditer(txt):
            T.append(("rf2", int(m.group(1).replace(",", "")), bbox(*m.span()), m.span(), id(ln)))
        for m in R_RM2.finditer(txt):
            T.append(("rm2", int(m.group(1).replace(",", "")), bbox(*m.span(1)), m.span(1), id(ln)))
    # an rf2 inside an area token's parens is the area's ft2, not a rate
    ar = [t for t in T if t[0] == "area"]
    T = [t for t in T if not (t[0] in ("rf2", "rm2") and any(a[4] == t[4] and a[3][0] <= t[3][0] < a[3][1] for a in ar))]
    return T

def cell_span(H, xc, y, tol):
    """rules crossing x = xc: (nearest above y, nearest below y)"""
    ys = [h[0] for h in H if h[1] - tol <= xc <= h[2] + tol]
    up = [v for v in ys if v <= y]; dn = [v for v in ys if v >= y]
    return (max(up) if up else None, min(dn) if dn else None)

# ---------------------------------------------------------------- one page
def parse_page(W, H, V, s, img=None, tmpdir=None):
    tol = 2.5 * s
    T = tokens(W, s)
    areas = [t for t in T if t[0] == "area"]; prices = [t for t in T if t[0] == "price"]
    if not areas or not prices: return []
    pxc = sorted((t[2][0] + t[2][2]) / 2 for t in prices)[len(prices) // 2]
    anchors = sorted([t for t in areas if (t[2][0] + t[2][2]) / 2 < pxc], key=lambda t: (t[2][1], t[2][0]))
    if not anchors: return []
    if SW("PL_FIX2") and img is not None:
        xs = [(t[2][0] + t[2][2]) / 2 for t in anchors]; lo_, hi_ = min(xs) - 30 * s, max(xs) + 30 * s
        for t in [t for t in T if t[0] == "area_bad" and lo_ <= (t[2][0] + t[2][2]) / 2 <= hi_]:
            if any(abs(a[2][1] - t[2][1]) < 3 * s for a in anchors): continue
            v = reread_area(img[2], t[2], s)
            if v: anchors.append(("area", v, t[2], t[3], t[4], "fix2"))
        anchors.sort(key=lambda t: (t[2][1], t[2][0]))
    ax0 = min(t[2][0] for t in anchors)
    # header labels
    top = anchors[0][2][1]
    def lab(rx):
        c = [w for w in W if re.fullmatch(rx, w[4]) and w[3] <= top + tol and w[2] < ax0 + 5 * s]
        return max(c, key=lambda w: w[1]) if c else None
    lb = {"block": lab(r"Block"), "floor": lab(r"Floor"), "unit": lab(r"Unit|Flat")}
    vx = clus([v[0] for v in V if v[2] - v[1] > 15 * s], tol)
    def col_range(w):
        xc = (w[0] + w[2]) / 2
        L = [x for x in vx if x <= xc]; R = [x for x in vx if x > xc]
        return (max(L) if L else 0, min(R) if R else xc + 30 * s)
    cols = {}
    for k, w in lb.items():
        if w: cols[k] = col_range(w)
    # fallback / sanity: label-based ranges without rules
    labs = sorted([(k, (w[0] + w[2]) / 2) for k, w in lb.items() if w], key=lambda z: z[1])
    for i, (k, xc) in enumerate(labs):
        lo = (labs[i - 1][1] + xc) / 2 if i else 0
        hi = (xc + labs[i + 1][1]) / 2 if i + 1 < len(labs) else ax0
        if k not in cols or cols[k][1] - cols[k][0] > 3 * (hi - lo) + 40 * s or cols[k][1] > ax0 + tol: cols[k] = (lo, hi)
    if len([k for k in lb if lb[k]]) < 3:   # labels not all read (OCR): descriptor columns from the vertical rules
        ylo, yhi = anchors[0][2][1], anchors[-1][2][3]
        vr = clus([v[0] for v in V if v[2] - v[1] > 15 * s and v[1] <= yhi and v[2] >= ylo and v[0] < ax0 - tol], 3 * tol)
        iv = [(vr[i], vr[i + 1]) for i in range(len(vr) - 1) if vr[i + 1] - vr[i] > 8 * s]
        if len(iv) >= 2:
            cols = dict(zip(["block", "floor", "unit"][-min(3, len(iv)):], iv[-3:]))
    hy = clus([h[0] for h in H], tol); Hs = []
    for y in hy:  # merged rules at y with their union x-extent(s)
        segs = sorted([(h[1], h[2]) for h in H if abs(h[0] - y) <= tol])
        m = []
        for a, b in segs:
            if m and a <= m[-1][1] + tol: m[-1][1] = max(m[-1][1], b)
            else: m.append([a, b])
        Hs += [(y, a, b) for a, b in m]
    recs = []
    for i, a in enumerate(anchors):
        xc = (a[2][0] + a[2][2]) / 2; yc = (a[2][1] + a[2][3]) / 2; h = a[2][3] - a[2][1]
        up, dn = cell_span(Hs, xc, a[2][1] + tol, tol) if Hs else (None, None)
        if up is not None and up > a[2][1] + tol: up = None
        nxt = anchors[i + 1][2][1] if i + 1 < len(anchors) else None
        if up is None: up = (recs[-1]["y1"] if recs else a[2][1] - 1.5 * h)
        if dn is None or (nxt is not None and dn > nxt + tol): dn = (nxt - 0.6 * h) if nxt is not None else a[2][3] + 8 * h
        recs.append({"y0": up, "y1": dn, "yc": yc, "area": a[1], "ax0": a[2][0], "ruled": up is not None, "area_src": a[5] if len(a) > 5 else "page"})
    # money tokens to records
    for r in recs:
        inb = lambda t: r["y0"] - tol / 2 <= (t[2][1] + t[2][3]) / 2 <= r["y1"] + tol / 2 and t[2][0] > r["ax0"] - tol
        srt = lambda L: sorted(L, key=lambda t: (round(t[2][1] / (3 * s)), t[2][0]))
        r["prices"] = [t[1] for t in srt([t for t in prices if inb(t)])]
        r["rm2"] = [t[1] for t in srt([t for t in T if t[0] == "rm2" and inb(t)])]
        r["rf2"] = [t[1] for t in srt([t for t in T if t[0] == "rf2" and inb(t)])]
        r["_n"] = [id(t) for t in prices if inb(t)]
    # prices in the price column, at or below the first unit, that no record took: the caller must not trust the page
    got = {n for r in recs for n in r.pop("_n")}
    lost = [t[1] for t in prices if id(t) not in got and abs((t[2][0] + t[2][2]) / 2 - pxc) < 30 * s and t[2][3] >= recs[0]["y0"]]
    recs[0]["lost"] = lost
    # descriptor cells
    for k, (lo, hi) in cols.items():
        cx = (lo + hi) / 2
        ws = [w for w in W if lo - tol <= (w[0] + w[2]) / 2 < hi and w[1] >= top - tol and not JUNK.search(w[4])]
        for r in recs:
            up, dn = cell_span(Hs, cx, r["yc"], tol) if Hs else (None, None)
            if up is None or dn is None or dn - up < tol: up, dn = r["y0"], r["y1"]
            r["cell_" + k] = (lo, up, hi, dn)
            sel = sorted([w for w in ws if up - tol / 2 <= (w[1] + w[3]) / 2 <= dn + tol / 2], key=lambda w: (round(w[1] / (3 * s)), w[0]))
            r[k] = " ".join(w[4] for w in sel)
    if not cols:  # no header labels: words left of the area column inside the band
        for r in recs:
            sel = sorted([w for w in W if w[2] < r["ax0"] - tol and r["y0"] <= (w[1] + w[3]) / 2 <= r["y1"] and not JUNK.search(w[4])], key=lambda w: w[0])
            toks = [w[4] for w in sel]
            fl = [t for t in toks if re.fullmatch(r"\d{1,3}|G|LG\d?|UG", t)]
            r["floor"] = fl[0] if fl else ""; rest = toks[toks.index(fl[0]) + 1:] if fl else toks
            r["unit"] = rest[0] if rest else ""; r["block"] = " ".join(toks[:toks.index(fl[0])]) if fl else ""
    if img is not None and "unit" in cols:
        reread_cells(recs, img[2], tmpdir, s)
    return recs

def reread_area(page, bb, s, dpi2=300):
    """PL_FIX2: re-read one area token from a crop of its line (page coords = bbox / s); accept only a ratio-valid read"""
    x0, y0, x1, y1 = bb[0] / s - 15, bb[1] / s - 2, bb[2] / s + 15, bb[3] / s + 2
    pix = page.get_pixmap(clip=fitz.Rect(x0, y0, x1, y1), dpi=dpi2, colorspace=fitz.csGRAY)
    fd, png = tempfile.mkstemp(suffix=".png"); os.close(fd)
    try:
        pix.save(png)
        t = run_tess(["tesseract", png, "stdout", "-l", "eng", "--psm", "7", "-c", "tessedit_char_whitelist=0123456789.(),"]).strip()
    finally:
        os.remove(png)
    m = re.search(r"(\d{1,3}(?:,\d{3})?\.\d{1,3})\s*\(\s*(\d[\d,]{1,6})\s*\)", t)
    if not m: return None
    m2 = float(m.group(1).replace(",", "")); f2 = float(m.group(2).replace(",", ""))
    return (m2, f2) if f2 >= 100 and 9 <= f2 / m2 <= 12 else None

def reread_cells(recs, page, tmpdir, s, dpi2=250):
    """second OCR pass: block / floor / unit cells re-rendered from the PDF at dpi2 (clip), trimmed to ink, stacked
    one record per row, one tesseract call per column (floor / unit with a code whitelist)"""
    WL = {"floor": "0123456789GLUF/", "unit": "ABCDEFGHJKLMNPQRSTUVWXYZ0123456789", "block": None}
    for k in ("block", "floor", "unit"):
        crops = []
        for r in recs:
            c = r.get("cell_" + k)
            if not c: crops.append(None); continue
            x0, y0, x1, y1 = [v / s for v in c]; pad = 2.0
            rect = fitz.Rect(x0 + pad, y0 + pad, x1 - pad, y1 - pad)
            if rect.is_empty or rect.width < 3 or rect.height < 3: crops.append(None); continue
            pix = page.get_pixmap(clip=rect, dpi=dpi2, colorspace=fitz.csGRAY)
            sub = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
            ink = np.where(sub < 140)
            if len(ink[0]) == 0: crops.append(None); continue
            crops.append(sub[ink[0].min():ink[0].max() + 1, ink[1].min():ink[1].max() + 1])
        if not any(c is not None for c in crops): continue
        hmax = max(c.shape[0] for c in crops if c is not None); wmax = max(c.shape[1] for c in crops if c is not None)
        gap = max(40, int(hmax * 0.8)); m = 50
        canvas = np.full((2 * m + len(crops) * (hmax + gap), 2 * m + wmax), 255, np.uint8)
        for i, c in enumerate(crops):
            if c is None: continue
            y = m + i * (hmax + gap); canvas[y:y + c.shape[0], m:m + c.shape[1]] = c
        png = os.path.join(tmpdir, "cells_%s.png" % k); fitz.Pixmap(fitz.csGRAY, canvas.shape[1], canvas.shape[0], canvas.tobytes(), False).save(png)
        ws = tess(png, 6, ["-c", "tessedit_char_whitelist=" + WL[k]] if WL[k] else [])
        got = [""] * len(crops)
        for w in sorted(ws, key=lambda w: w[0]):
            i = int(((w[1] + w[3]) / 2 - m + gap / 2) // (hmax + gap))
            if 0 <= i < len(crops): got[i] = (got[i] + " " + w[4]).strip()
        for r, g in zip(recs, got):
            r[k + "_ocr1"] = r.get(k, "")
            r[k] = g if k == "block" else g.replace(" ", "")


# ---------------------------------------------------------------- register check (OCR rows)
REG = {}; STACK = {}; KEYS = {}; PBLK = {}
def load_reg(path):
    """reg.csv (bk_p rows of other lists: devm_id, block, floor, unit, size_m2) and reg_rt.csv (bk_rt keys) next to it.
    STACK: (block, unit) -> areas seen in any list (a unit stack keeps its area on every floor);
    KEYS: (block, floor, unit) seen in a price list or the register of transactions"""
    if not path or not os.path.exists(path): return
    for fn in (path, os.path.join(os.path.dirname(path), "reg_rt.csv")):
        if not os.path.exists(fn): continue
        for r in csv.DictReader(open(fn, encoding="utf-8")):
            d = r["devm_id"]; b, f, u = r["block"] or "", r["floor"] or "", (r["unit"] or "").upper()
            if fn != path and PBLK.get(d) and b not in PBLK[d]: continue   # register-side block the lists never use (371701 "8")
            if fn == path: PBLK.setdefault(d, set()).add(b)
            REG.setdefault(d, True); KEYS.setdefault(d, set()).add((b, f, u))
            try: STACK.setdefault(d, {}).setdefault((b, u), set()).add(round(float(r["size_m2"]), 3))
            except Exception: pass
CONF = str.maketrans({"Q": "9", "Y": "9", "L": "1", "I": "1", "S": "5", "G": "6", "Z": "2", "T": "7", "O": "0", "D": "0", "B": "8", "|": "1", "]": "1", "l": "1"})
def code_variants(u):
    """the read itself, then letter prefix (1 or 2 letters) + the rest through the confusion map; "A" -> "A1" (lost 1)"""
    u = u.upper().replace(" ", ""); out = [u]
    for p in (1, 2):
        if len(u) > p and u[:p].isalpha():
            v = u[:p] + u[p:].translate(CONF)
            if v not in out: out.append(v)
    if re.fullmatch(r"[A-Z]{1,2}", u): out.append(u + "1")
    return out
def block_code(*txts):
    for t in txts:
        if not t: continue
        t2 = re.sub(r"(Tower|Block)\s*[|l\]I](?![0-9A-Za-z])", r"\1 1", t)
        m = re.search(r"(?:Tower|Block|座)\s*([0-9]{1,2}[A-Z]?)\b", t2) or re.search(r"第\s*([0-9A-Z]{1,3})\s*座", t2)
        if m: return m.group(1)
    return None
def reg_verify(r, devm):
    """-> (status, block, floor, unit): 'exact' = the OCR read is a known unit of this development (price list or
    register of transactions) whose stack carries the same saleable area; 'mapped' = the same after the OCR confusion
    map (Q/Y->9, l/I->1, S->5, G->6 ...); 'ambiguous' / 'none' = rejected"""
    if devm not in REG: return ("noreg", None, r["floor"], r["unit"])
    K = KEYS[devm]; S = STACK.get(devm, {}); a = round(r["area"][0], 3)
    known = {k[0] for k in K}
    cands = [block_code(t) for t in (r.get("block"), r.get("block_ocr1"))]
    cands = [c for c in cands if c and c in known]
    if not cands:   # a known block code inside the read ("Tower SB2A" -> 2A), only when exactly one is found
        for t in (r.get("block"), r.get("block_ocr1")):
            t = re.sub(r"\s", "", t or "").upper()
            hit = {k for k in known if len(k) >= 2 and re.search(r"(?<![0-9])" + re.escape(k.upper()) + r"(?![0-9])", t)}
            if len(hit) == 1: cands = list(hit); break
    B = [cands[0]] if cands else sorted(known)
    def fx(f):   # "26樓 26/F" read as "264826/F": keep the code before "/F"
        f = (f or "").replace(" ", ""); m = re.search(r"([0-9]{1,2}|G|LG[0-9]?|UG)/F$", f.upper())
        return m.group(1) if m else f
    f0, f1 = fx(r["floor"]), fx(r.get("floor_ocr1"))
    fl = [f0] + [f for f in [f0.translate(CONF), f1, f1.translate(CONF)] if f and f != f0]
    fl = list(dict.fromkeys(fl))
    us = code_variants(r["unit"]) + [v for v in code_variants(r.get("unit_ocr1") or "") if v]
    for st, F, U in [("exact", fl[:1], us[:1]), ("mapped", fl[:1], us), ("mapped", fl, us)]:
        hits = {(b, f, u) for b in B for f in F for u in U if (b, f, u) in K and any(abs(x - a) < 0.0015 for x in S.get((b, u), ()))}
        if len(hits) == 1:
            h = hits.pop(); return (st, h[0], h[1], h[2])
        if len(hits) > 1: return ("ambiguous", None, r["floor"], r["unit"])
    # 'stack': key unseen anywhere (an unsold unit) but its stack has this area, and both OCR reads give the same floor
    if f0 and f0 == f1.translate(CONF) and re.fullmatch(r"[0-9]{1,3}|G|LG[0-9]?|UG", f0):
        hits = {(b, u) for b in B for u in us[:2] if any(abs(x - a) < 0.0015 for x in S.get((b, u), ()))}
        if len(hits) == 1:
            h = hits.pop(); return ("stack", h[0], f0, h[1])
    return ("none", None, r["floor"], r["unit"])

def self_verify(recs):
    """OCR rows when no register of the development is at hand (the weekly job). Whole-page OCR and the cell re-read
    are two independent reads of the same floor, unit and block; a row is confirmed only when they agree:
      unit   both reads give the same code (or the page read is empty). When most units of the file are a letter and
             digits ("A9"), the characters after the first go through the confusion map first (AQ -> A9, BS -> B5).
      floor  both reads agree, or, failing that, the re-read lies between the floors of the rows above and below it
             on the page, which are at most two floors apart.
      block  the page read names it in English ("Tower 2"); or there is no block cell; or both reads give the same
             text. A block read only from the cell re-read is not trusted.
    Sets r["sv"] to 'agree' / 'neighbours' / 'unconfirmed' and r["block_ok"]; unconfirmed rows are rejected by
    the caller (flags V, B). On 45 lists whose units were known from the register (December 2026), 4,723 rows
    confirmed this way held no wrong floor or unit; about one row in five is left unconfirmed."""
    ocr = [r for r in recs if r.get("src") == "ocr"]
    if not ocr: return
    ux = lambda u: re.sub(r"[^A-Z0-9]", "", (u or "").upper())
    mapd = lambda u: u[:1] + u[1:].translate(CONF) if len(u) > 1 else u
    def fx(f):
        f = (f or "").replace(" ", "").upper(); m = re.search(r"([0-9]{1,2}|G|LG[0-9]?|UG)/F$", f)
        return m.group(1) if m else f
    priced = [r for r in ocr if r.get("prices")] or ocr
    pat = sum(bool(re.fullmatch(r"[A-Z][0-9]{1,2}", mapd(ux(r.get("unit"))))) for r in priced) / len(priced) >= 0.7
    bypage = collections.defaultdict(list)
    for r in ocr: bypage[r["page"]].append(r)
    for L in bypage.values(): L.sort(key=lambda r: (round(r.get("ax0", 0) / 200), r["yc"]))
    raw_floor = {id(r): fx(r.get("floor")) for r in ocr}   # "26樓 26/F" read as "264826/F": the code before "/F"
    def val(q):
        f = raw_floor[id(q)]; return int(f) if f.isdigit() else None
    def fits(r):
        L = bypage[r["page"]]; i = next(k for k, q in enumerate(L) if q is r); v = val(r)
        if v is None: return False
        pv = next((val(q) for q in reversed(L[:i]) if val(q) is not None), None)
        nx = next((val(q) for q in L[i + 1:] if val(q) is not None), None)
        return pv is not None and nx is not None and min(pv, nx) <= v <= max(pv, nx) and abs(pv - nx) <= 2
    for r in ocr:
        u, u1 = ux(r.get("unit")), ux(r.get("unit_ocr1")); f0, f1 = raw_floor[id(r)], fx(r.get("floor_ocr1"))
        if pat:
            u, u1 = mapd(u), mapd(u1); uok = bool(re.fullmatch(r"[A-Z][0-9]{1,2}", u)) and (u1 == u or not u1)
        else:
            uok = bool(u) and bool(re.fullmatch(r"[A-Z]{0,2}[0-9]{0,3}[A-Z]{0,2}", u)) and (u1 == u or not u1)
        fa = bool(re.fullmatch(r"[0-9]{1,3}|G|LG[0-9]?|UG", f0)) and (f1 == f0 or not f1 or f1.translate(CONF) == f0)
        r["sv"] = "agree" if (uok and fa) else ("neighbours" if (uok and fits(r)) else "unconfirmed")
        r["floor"] = f0
        if r["sv"] != "unconfirmed": r["unit"] = u
        b1, b2 = (r.get("block_ocr1") or "").strip(), (r.get("block") or "").strip()
        c1 = block_code(b1); r["block_ok"] = True
        if c1:
            w = re.search(r"Tower|Block", b1 + " " + b2); r["block"] = (w.group(0) if w else "Tower") + " " + c1
        elif not b1 and not b2: r["block"] = ""
        elif " ".join(b1.split()) == " ".join(b2.split()): r["block"] = b2
        else: r["block_ok"] = False

def cipher_fix2(path, recs, log, devm, mode):
    """PL_FIX4: a font-cipher text layer (580171) prints each unit row as '<block> <floor> <unit>(' just above a dash line of
    ten identical 2-glyph tokens. glyph->char is learned (majority, >= 95% share, >= 3 sightings) from OCR rows the register
    check verified 'exact'. Then, per OCR row with exactly one cipher row in its band and all glyphs known:
      kept row whose floor/unit differ from the cipher  -> flag C4 (rejected; blank over wrong)
      row rejected only for R / U / F                    -> floor/unit from the cipher, register check re-run; kept if 'exact'"""
    rows = []
    for i, pg in enumerate(fitz.open(path)):
        m = pg.rotation_matrix
        ws = [tuple(fitz.Rect(w[:4]) * m) + (w[4],) for w in pg.get_text("words")]
        L = lines_of(ws, 1.0)
        for j in range(len(L) - 1):
            if re.match(r"^(\S\S)( \1){9}$", " ".join(w[4] for w in L[j + 1])) and len(L[j]) >= 3:
                toks = [w[4] for w in L[j]]
                k = next((q for q in range(1, len(toks)) if "(" in toks[q]), None)
                if k is None: continue
                mid = [re.sub(r"[('$]+$", "", t) for t in toks[1:k + 1]]   # glyph tokens between the block and the area: floor, unit (a cell may split)
                rows.append((i + 1, L[j][0][1] * 300 / 72, mid[0], mid[1] if len(mid) == 2 else None, "".join(mid)))
    if not rows: return
    inb = lambda r: [c for c in rows if c[0] == r["page"] and r["y0"] - 20 <= c[1] <= r["y1"]]
    cnt = collections.defaultdict(collections.Counter)
    for r in recs:
        if r.get("src") != "ocr" or r.get("verify") != "exact": continue
        c = inb(r)
        if len(c) == 1 and c[0][3] is not None and len(c[0][2]) == len(r["floor"]) and len(c[0][3]) == len(r["unit"]):
            for g, ch in list(zip(c[0][2], r["floor"])) + list(zip(c[0][3], r["unit"].upper())): cnt[g][ch] += 1
    mp = {g: v.most_common(1)[0][0] for g, v in cnt.items() if sum(v.values()) >= 3 and v.most_common(1)[0][1] / sum(v.values()) >= 0.95}
    n_chk = n_c4 = n_res = 0; badset = {"A", "P", "U", "F", "D", "R", "F3", "noprice"}
    for r in recs:
        if r.get("src") != "ocr": continue
        c = inb(r)
        if len(c) != 1 or not all(g in mp for g in c[0][4]): continue
        fu = "".join(mp[g] for g in c[0][4]); r["fu_cipher"] = fu
        rej = set(r["flags"]) & badset
        if not rej:   # check: floor+unit as one string (a split cell cannot be told apart, the concatenation can)
            if not fu or len(fu) != len(r["floor"] + r["unit"]): continue   # a glyph the text layer does not carry (unit letter): no check
            n_chk += 1
            if fu != r["floor"] + r["unit"].upper(): r["flags"].append("C4"); n_c4 += 1
            continue
        if c[0][3] is None: continue
        f, u = "".join(mp[g] for g in c[0][2]), "".join(mp[g] for g in c[0][3]); r["floor_cipher"], r["unit_cipher"] = f, u
        if rej <= {"R", "U", "F"}:
            q = dict(r, floor=f, unit=u, floor_ocr1=f, unit_ocr1=u)
            st, b, f2, u2 = reg_verify(q, devm)
            if st == "exact":
                r["block"] = clean_block(("Tower " + b) if b else ""); r["floor"], r["unit"] = f2, u2; r["verify"] = "cipher"
                r["flags"] = check(r, "ocr"); n_res += 1
    log["cipher"] = "rows %d map %d checked %d C4 %d rescued %d" % (len(rows), len(mp), n_chk, n_c4, n_res)

# ---------------------------------------------------------------- checks and output
def clean_block(b):
    b = re.sub(r"\s+", " ", b).strip()
    en = re.search(r"(Tower|Block|House)\s*[0-9A-Z]{1,4}(\s*\([0-9A-Z]{1,4}\))?", b)
    if en: return en.group(0)
    cn = re.search(r"第\s*[0-9A-Za-z一二三四五六七八九十]{1,4}\s*座(\s*\([0-9A-Za-z]+\))?", b)
    return cn.group(0) if cn else b

def check(r, mode):
    m2, f2 = r["area"]; fl = []
    if abs(f2 - round(m2 * 10.7639)) > 1: fl.append("A")
    ps = r["prices"]
    if not ps: fl.append("noprice")
    any_rate = False; r["price_ok"] = []
    for i, p in enumerate(ps):
        okp = None
        for rm in (r["rm2"][i:i + 1] or r["rm2"]):
            any_rate = True
            if abs(p / m2 - rm) <= 1.0: okp = True; break
            okp = False
        if okp is not True:
            for rf in (r["rf2"][i:i + 1] or r["rf2"]):
                any_rate = True
                if abs(p / f2 - rf) <= max(1.0, 0.004 * rf): okp = True; break
                okp = False
        good = okp is True or (okp is None and mode != "ocr")
        r.setdefault("price_ok", []).append(good)
    # the current (last) price must pass; an earlier price of the history that fails is dropped, never written
    if ps and not r["price_ok"][-1]: fl.append("P")
    elif not all(r["price_ok"]): fl.append("p_dropped")
    if not any_rate: fl.append("nocheck")
    if not re.fullmatch(r"[A-Z]{0,2}[0-9]{0,3}[A-Z]{0,2}[#*@^]*", r["unit"].upper().replace(" ", "")) or not r["unit"].strip(): fl.append("U")
    if not re.fullmatch(r"[0-9]{1,3}|G|LG[0-9]?|UG|[0-9]{1,2}[A-Z]?/F|地下", r["floor"].replace(" ", "")): fl.append("F")
    return fl

def norm_date(m):
    g = m.groups()
    if g[0]: d, mo, y = g[0], g[1], g[2]
    elif g[3]: d, mo, y = g[3], g[4], g[5]
    else: y, mo, d = g[6], g[7], g[8]
    if not mo.isdigit():
        mo = MON.get(mo[:3].lower())
        if not mo: return None
    y = int(y); y = y + 2000 if y < 100 else y
    try: return "%02d/%02d/%04d" % (int(d), int(mo), y)
    except Exception: return None

def header(lines):
    """lines: physical text lines of page 1 (and 2). -> dict name, addr, print (date, lno), revisions [(date, lno, flag)]"""
    out = {"name": [], "addr": [], "print": None, "rev": []}
    mode = None
    for ln in lines:
        if re.search(r"發展項目名稱|期數名稱|Name of (the )?(Development|Phase)", ln): out["name"].append(ln)
        if re.search(r"發展項目位置|Location of (the )?(Development|Phase)", ln): out["addr"].append(ln)
        if re.search(r"Date of Printing|印製日期", ln): mode = "print"; continue
        if re.search(r"Date of Revision|修改日期", ln): mode = "rev"; continue
        if re.search(r"Description of|物業的描述|Part 2|第二部", ln): mode = None
        if mode is None: continue
        m = R_DATE.search(ln)
        if not m: continue
        dt = norm_date(m); rest = ln[m.end():].split()
        lno = next((t.upper() for t in rest if R_LNO.match(t.upper().replace(" ", ""))), "")
        if mode == "print" and out["print"] is None: out["print"] = (dt, lno)
        elif mode == "rev": out["rev"].append((dt, lno, " ".join(t for t in rest if t.upper() != lno)[:20]))
    return out

FOOT_RX = re.compile(r"Price\s*List\s*No\.?\s*[:：]?\s*([0-9]{1,3}[A-Za-z0-9]{0,5})\b|價單第\s*([0-9]{1,3}[A-Za-z0-9]{0,5})\s*號")
def foot_reads(W, s):
    return [(m.group(1) or m.group(2)).upper() for ln in lines_of(W, s) for m in FOOT_RX.finditer(" ".join(w[4] for w in ln))]

def run_one(job, outdir, dpi, ocr_pages=None, deadline=None):
    """ocr_pages: 0-based pages to read by OCR whatever the mode (the rest follow the mode);
    deadline: time.time() after which no further page is OCR'd (those pages are counted in log['ocr_skipped'])"""
    ocr_pages = set(ocr_pages or ()); TIMEOUTS[0] = 0
    stem, path, mode = job["stem"], job["path"], job["mode"]
    lp = os.path.join(outdir, "logs", stem + ".json")
    if os.path.exists(lp): return dict(json.load(open(lp)), resumed=True)   # resumable: done before
    t0 = time.time(); log = {"stem": stem, "mode": mode, "pages": 0, "recs": 0, "written": 0, "rej": 0, "err": ""}
    pages_dump = []
    tmpdir = tempfile.mkdtemp(dir=os.path.join(outdir, "tmp"))
    recs_all, hdr_lines, foot, got_table, foot_pages = [], [], [], False, []
    hdr_src = "text"   # "ocr" when any line of the header was read by OCR
    st_pages, st_hdr = None, None
    if SW("PL_REPARSE"):
        fn = os.path.join(os.environ["PL_INTERMED_IN"], stem + ".json.gz")
        if os.path.exists(fn):
            j = json.load(gzip.open(fn, "rt", encoding="utf-8")); st_pages = {p["page"]: p["words"] for p in j["ocr_pages"]}; st_hdr = j["header_lines"]
        else: st_pages, st_hdr = {}, None
    try:
        doc = fitz.open(path); log["pages"] = len(doc)
        for pi, page in enumerate(doc):
            if st_pages is not None:   # reparse: the stored run decided which pages were OCR'd
                src = "ocr" if (pi + 1) in st_pages else "text"
                W, H, V, s, img = text_page(page) if src == "text" else ocr_page_stored(page, dpi, st_pages[pi + 1])
                recs = parse_page(W, H, V, s, img, tmpdir)
                if src == "ocr": log["ocr_pages"] = log.get("ocr_pages", 0) + 1
                if st_hdr is None and not got_table: hdr_lines += [" ".join(w[4] for w in ln) for ln in lines_of(W, s)]
                got_table = got_table or bool(recs)
                if pi < 3: foot += [" ".join(w[4] for w in ln) for ln in lines_of(W, s)]
                for r in recs: r["page"] = pi + 1; r["src"] = src
                foot_pages.append(foot_reads(W, s))
                recs_all += recs
                continue
            src = "ocr" if (mode == "ocr" or pi in ocr_pages) else "text"
            if src == "ocr" and deadline is not None and time.time() > deadline:
                log["ocr_skipped"] = log.get("ocr_skipped", 0) + 1; foot_pages.append([]); continue
            W, H, V, s, img = text_page(page) if src == "text" else ocr_page(page, dpi, tmpdir)
            recs = parse_page(W, H, V, s, img, tmpdir)
            if src == "ocr":   # what the OCR'd pages hold, for the caller: unit records and area-like tokens
                log["ocr_recs"] = log.get("ocr_recs", 0) + len(recs)
                log["ocr_area_tokens"] = log.get("ocr_area_tokens", 0) + len(R_AREA_ANY.findall(" ".join(w[4] for w in W)))
            txt = re.sub(r"\s", "", "".join(w[4] for w in W))
            scr = len(txt) >= 50 and len(re.findall(r"[A-Za-z0-9\u4e00-\u9fff%$.,()/:;\-]", txt)) / len(txt) < 0.7
            if mode == "auto" and not recs and (len(W) < 40 or scr):   # page drawn as outlines / image / scrambled text: OCR it
                src = "ocr"; W, H, V, s, img = ocr_page(page, dpi, tmpdir); recs = parse_page(W, H, V, s, img, tmpdir)
                log["ocr_pages"] = log.get("ocr_pages", 0) + 1
            if not got_table and src == "ocr": hdr_src = "ocr"
            if not got_table and src == "ocr":   # header: a second, layout-preserving read (psm 4) keeps the date / list-number row
                hdr_lines += [l for l in run_tess(["tesseract", img[0], "stdout", "-l", "eng", "--psm", "4"]).splitlines() if l.strip()]
            elif not got_table: hdr_lines += [" ".join(w[4] for w in ln) for ln in lines_of(W, s)]
            got_table = got_table or bool(recs)
            if pi < 3: foot += [" ".join(w[4] for w in ln) for ln in lines_of(W, s)]
            for r in recs: r["page"] = pi + 1; r["src"] = src
            foot_pages.append(foot_reads(W, s))
            if src == "ocr": pages_dump.append({"page": pi + 1, "scale": s, "words": [[round(w[0], 1), round(w[1], 1), round(w[2], 1), round(w[3], 1), w[4]] for w in W]})
            recs_all += recs
            if img is not None:
                for f in os.listdir(tmpdir): os.remove(os.path.join(tmpdir, f))
    except Exception as e:
        log["err"] = repr(e)[:200]
    finally:
        for f in os.listdir(tmpdir): os.remove(os.path.join(tmpdir, f))
        os.rmdir(tmpdir)
    if st_hdr is not None: hdr_lines = st_hdr
    hd = header(hdr_lines)
    # list number printed in the page footer ("Price List No.: 2", "價單第1A號"): fallback and cross-check
    fl_no = [m.group(1).upper() for l in foot for m in [re.search(r"Price\s*List\s*No\.?\s*:?\s*([0-9]{1,3}[A-Za-z]{0,4})\b|價單第\s*([0-9]{1,3}[A-Z]{0,4})\s*號", l)] if m and m.group(1)]
    log["foot_lno"] = max(set(fl_no), key=fl_no.count) if fl_no else ""
    if hd["print"] and not hd["print"][1] and log["foot_lno"] and not hd["rev"]: hd["print"] = (hd["print"][0], log["foot_lno"])
    if hdr_src == "ocr":
        # A header read by OCR misreads list numbers ("5O" as "50", "5A" as "oA") and nothing in the row checks them.
        # The number printed in the page footers is read once per page: the current list's number is taken from
        # there when most pages agree, an earlier revision's number is kept only if it fits that one (same digits,
        # an earlier letter), and anything else is left blank.
        allf = [x for pg in foot_pages for x in pg]
        top = collections.Counter(allf).most_common(1)
        M = top[0][0] if top and top[0][1] >= 3 and top[0][1] >= 0.6 * len(allf) else ""
        mm = re.fullmatch(r"([0-9]{1,3})([A-Z]{0,2})", M)
        def fits(l):
            ml = re.fullmatch(r"([0-9]{1,3})([A-Z]{0,2})", l or "")
            return bool(mm and ml and ml.group(1) == mm.group(1) and (len(ml.group(2)), ml.group(2)) <= (len(mm.group(2)), mm.group(2)))
        # The footer number belongs to the newest revision, and OCR may not have read the revision table to its
        # end, so it is given only to the row dated as the file is named (<development><yymmdd>...): that row is
        # the one this file was issued for.
        fdate = "%s/%s/20%s" % (stem[9:11], stem[7:9], stem[5:7]) if re.fullmatch(r"[0-9]{14}.*", stem) else None
        revs = [(dt, lno if fits(lno) else "", "") for dt, lno, fl in hd["rev"]]
        placed = False
        if M and revs and revs[-1][0] == fdate: revs[-1] = (fdate, M, ""); placed = True
        hd["rev"] = revs
        if hd["print"]:
            own = hd["print"][1] if fits(hd["print"][1]) else ""
            if M and not revs and hd["print"][0] == fdate: own = M; placed = True
            hd["print"] = (hd["print"][0], own)
        log["lno_confirmed"] = placed
    if not REG: load_reg(os.environ.get("PL_REG", ""))
    seen = {}; devm = stem[:5] + "1"
    if devm not in REG: self_verify(recs_all)   # no register of this development: OCR rows confirmed by agreement of two reads
    for r in recs_all:
        if r.get("src") == "ocr" or mode == "ocr":
            st, b, f, u = reg_verify(r, devm); r["verify"] = st
            if st in ("exact", "mapped", "stack"):
                r["block"] = ("Tower " + b) if b else ""; r["floor"] = f; r["unit"] = u
        else:
            st = reg_verify(dict(r, block=r.get("block", ""), floor=r.get("floor", ""), unit=r.get("unit", "")), devm)[0]; r["verify"] = st
        r["block"] = clean_block(r.get("block", "")); r["floor"] = r.get("floor", "").replace(" ", "")
        r["unit"] = re.sub(r"[一-鿿\s]", "", r.get("unit", ""))
        r["flags"] = check(r, r.get("src", mode))
        if SW("PL_FIX3") and r.get("src") == "ocr":
            mF = re.search(r"(?<![0-9])([0-9]{1,2})\s*/\s*F", r.get("floor_ocr1") or "")
            if mF and mF.group(1) != r["floor"]: r["flags"].append("F3")
        if (r.get("src") == "ocr" or mode == "ocr") and r["verify"] == "noreg":   # self_verify stands in for the register
            if r.get("sv") == "unconfirmed": r["flags"].append("V")
            if not r.get("block_ok", True): r["flags"].append("B")
        elif (r.get("src") == "ocr" or mode == "ocr") and r["verify"] not in ("exact", "mapped", "stack"): r["flags"].append("R")
    if SW("PL_FIX4") and not log["err"]: cipher_fix2(path, recs_all, log, devm, mode)
    for r in recs_all:
        if SW("PL_FIX3") and "F3" in r["flags"]: continue   # a row rejected for a contradicted floor must not void the real unit by D
        k = (r["block"], r["floor"], r["unit"].upper()); seen.setdefault(k, []).append(r)
    for k, rs in seen.items():
        if len(rs) > 1:
            for r in rs: r["flags"].append("D")
    rows = []
    rows.append([hd["name"][0] if hd["name"] else "發展項目名稱"]);
    for x in hd["name"][1:2] + hd["addr"][:2]: rows.append([x])
    rows.append(["印製日期", "價單編號"]); rows.append(["Date of Printing", "Number of Price List"])
    if hd["print"]: rows.append([hd["print"][0] or "", hd["print"][1]])
    rows.append(["修改日期", "經修改的價單編號", "價錢 Price"]); rows.append(["Date of Revision", "Numbering of Revised Price List", ""])
    for dt, lno, fl in hd["rev"]:
        if dt: rows.append([dt, lno, fl])
    rows.append(["物業的描述", "Description of Residential Property"])
    rej = []
    for r in recs_all:
        bad = [f for f in r["flags"] if f in ("A", "P", "U", "F", "D", "R", "V", "B", "F3", "C4", "noprice")]
        if bad: rej.append(r); continue
        desc = " ".join(x for x in (r["block"], r["floor"], r["unit"]) if x)
        m2, f2 = r["area"]
        area = "%s (%d)" % (("%.3f" % m2), f2)
        for i, p in enumerate(r["prices"]):
            if not r["price_ok"][i]: continue
            rm = r["rm2"][i] if i < len(r["rm2"]) else ""; rf = r["rf2"][i] if i < len(r["rf2"]) else ""
            rate = ("{:,}".format(rm) + (" ({:,})".format(rf) if rf != "" else "")) if rm != "" else ""
            rows.append([desc, area, "{:,}".format(p), rate])
            area = ""   # printed once per unit: the cleaner takes a second area under the same unit for another flat and blanks both
        log["written"] += 1
    log["recs"] = len(recs_all); log["rej"] = len(rej)
    log["lost"] = sum(len(r.get("lost", [])) for r in recs_all)   # prices on the page that no unit row took
    lf = ([x[1] for x in hd["rev"] if x[0] and x[1]] or [hd["print"][1] if hd["print"] else ""])[-1]
    log["lno_final"] = lf; log["lno_vs_footer"] = "" if not log["foot_lno"] else ("ok" if lf == log["foot_lno"] else "MISMATCH")
    log["print"] = "%s|%s" % hd["print"] if hd["print"] else ""; log["rev_last"] = "%s|%s" % hd["rev"][-1][:2] if hd["rev"] else ""
    with open(os.path.join(outdir, "csv", stem + ".csv"), "w", newline="", encoding="utf-8") as fh:
        csv.writer(fh, quoting=csv.QUOTE_NONNUMERIC).writerows(rows)
    with open(os.path.join(outdir, "recs", stem + ".jsonl"), "w", encoding="utf-8") as fh:
        for r in recs_all:
            fh.write(json.dumps({k: v for k, v in r.items() if not k.startswith("cell_")}, ensure_ascii=False) + "\n")
    log["ocr_pages"] = len(pages_dump); log["ocr_timeouts"] = TIMEOUTS[0]
    log["rej_why"] = ";".join("%s:%d" % kv for kv in collections.Counter(f for r in rej for f in r["flags"] if f in ("A", "P", "U", "F", "D", "R", "V", "B", "F3", "C4", "noprice")).most_common())
    log["verify"] = ";".join("%s:%d" % kv for kv in collections.Counter(r.get("verify") for r in recs_all if r.get("src") == "ocr").most_common())
    log["sec"] = round(time.time() - t0, 1)
    im = os.environ.get("PL_INTERMED", "")
    if im and pages_dump and not log["err"] and not SW("PL_REPARSE"):   # OCR intermediates: word boxes per OCR'd page, header read, records; one gz per PDF
        tmp = os.path.join(im, stem + ".json.gz.tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump({"stem": stem, "pdf": path, "size": os.path.getsize(path), "dpi": dpi, "reader": "pl_reader.py",
                       "ocr_pages": pages_dump, "header_lines": hdr_lines, "log": log,
                       "records": [{k: v for k, v in r.items() if not k.startswith("cell_")} for r in recs_all]}, fh, ensure_ascii=False)
        os.replace(tmp, os.path.join(im, stem + ".json.gz"))
    if not log["err"]:
        json.dump(log, open(lp + ".tmp", "w")); os.replace(lp + ".tmp", lp)
    return log

def run_one_star(a): return run_one(*a)


def convert_price_list(pdf_path, csv_path, mode="text", dpi=300, rejects_path=None, ocr_pages=None, deadline=None):
    """Read one price list PDF and write its unit-table CSV to csv_path.

    mode "text" reads the PDF text layer only (no OCR, no tesseract needed).
    ocr_pages (0-based page numbers) are read by OCR instead, which needs the
    tesseract program; deadline (a time.time() value) stops further OCR pages.
    Extra log keys then: ocr_pages, ocr_recs, ocr_area_tokens, ocr_skipped,
    ocr_timeouts.
    Returns the reader's log dict; the keys that matter to a caller:
      pages, recs (unit records found), written (records written),
      rej (records rejected by the row checks), rej_why, err ('' when fine).
    No CSV is left behind when nothing was written or the reader failed.
    rejects_path, when given, receives the rejected records as JSON lines.
    """
    import shutil
    stem = os.path.splitext(os.path.basename(pdf_path))[0]
    work = tempfile.mkdtemp(prefix="plreader_")
    try:
        for d in ("csv", "recs", "tmp", "logs"): os.makedirs(os.path.join(work, d), exist_ok=True)
        if ocr_pages: FORCE.update(("PL_FIX1", "PL_FIX2", "PL_FIX3"))   # the area and floor re-reads made for OCR pages
        try:
            log = run_one({"stem": stem, "path": pdf_path, "mode": mode}, work, dpi, ocr_pages=ocr_pages, deadline=deadline)
        finally:
            FORCE.clear()
        out = os.path.join(work, "csv", stem + ".csv")
        if not log.get("err") and log.get("written", 0) > 0 and os.path.exists(out):
            shutil.move(out, csv_path)
        if rejects_path and log.get("rej", 0) > 0:
            bad = ("A", "P", "U", "F", "D", "R", "V", "B", "F3", "C4", "noprice")
            with open(os.path.join(work, "recs", stem + ".jsonl"), encoding="utf-8") as fi, open(rejects_path, "w", encoding="utf-8") as fo:
                for line in fi:
                    if any(f in bad for f in json.loads(line).get("flags", [])): fo.write(line)
        return log
    finally:
        shutil.rmtree(work, ignore_errors=True)

if __name__ == "__main__":
    from multiprocessing import Pool
    jobs = list(csv.DictReader(open(sys.argv[1]))); outdir = sys.argv[2]; k = int(sys.argv[3]); dpi = int(sys.argv[4]) if len(sys.argv) > 4 else 300
    load_reg(os.environ.get("PL_REG", ""))
    for d in ("csv", "recs", "tmp", "logs"): os.makedirs(os.path.join(outdir, d), exist_ok=True)
    keys = ["stem", "mode", "pages", "ocr_pages", "recs", "written", "rej", "rej_why", "verify", "cipher", "print", "rev_last", "foot_lno", "lno_final", "lno_vs_footer", "sec", "err"]
    res = []
    with Pool(k) as p:
        for r in p.imap_unordered(run_one_star, [(j, outdir, dpi) for j in jobs], chunksize=1):
            res.append(r); print(len(res), "/", len(jobs), *[r.get(x, "") for x in ("stem", "pages", "written", "rej", "sec", "err")], sep="\t", flush=True)
    with open(os.path.join(outdir, "log_%s.csv" % os.path.basename(sys.argv[1]).replace(".csv", "")), "w", newline="") as fh:
        w = csv.DictWriter(fh, keys, extrasaction="ignore"); w.writeheader(); w.writerows(res)


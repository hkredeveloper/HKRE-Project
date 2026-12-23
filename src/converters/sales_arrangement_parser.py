#!/usr/bin/env python3
"""
Parse extracted Sales Arrangement text (sa_text.csv, plus sa_text_ocr.csv when
present; both written by convert_sales_arrangements.py) into two tables:

  sa_files.csv  one row per SA PDF: document type, SA number, dates, place,
                number of units offered, sale method, price lists referenced.
  sa_units.csv  one row per PDF x unit offered (best effort; unit_raw is
                always kept and parse_ok says whether it was understood).

Needs only the text CSVs, not the PDFs.

Usage:
  python scripts/parse_sales_arrangements.py --text-dir <dir with sa_text.csv> --out <dir> [--per-pdf-dir <dir>]

The weekly job uses convert_pdf_to_csv() from this module for each new SA PDF.

Caveats written into the data rather than hidden:
  * Revised arrangements keep struck-out text in the PDF text layer, so a
    section can show both old and new values. n_units_values lists every
    number found; dates are given as first-mentioned / earliest / latest.
  * units_match says whether the parsed unit count agrees with the stated
    number of units. Use it to filter sa_units.csv.
"""
import argparse
import csv
import datetime as dt
import os
import re
import sys

csv.field_size_limit(1 << 30)

CJK = r"\u3400-\u9fff\uf900-\ufaff"
HAS_CJK = re.compile(f"[{CJK}]")


def ws(s):
    return s.replace(" ", r"\s+")


# (key, pattern, which occurrence)
ANCHORS = [
    ("name", ws(r"Name of the (?:Development|Phase)[^\n:：]{0,40}?") + r"\s*[:：]?", "first"),
    ("date", ws(r"Dates?(?:\(s\))? of (?:the )?Sales?") + r"\s*[:：]?", "first"),
    ("time", ws(r"Times?(?:\(s\))? of (?:the )?Sales?") + r"\s*[:：]?", "first"),
    ("place", ws(r"Places?(?:\(s\))? where the sales? will take place") + r"\s*[:：]?", "first"),
    ("number", ws(r"Number of (?:the )?specified residential propert(?:ies|y\(ies\)|y) that will be (?:offered (?:to be sold|for sale)|suspended (?:for|from) sale)") + r"\s*[:：]?", "first"),
    ("desc", ws(r"Description of the (?:specified )?residential propert(?:ies|y\(ies\)|y) that will be (?:offered (?:to be sold|for sale)|suspended (?:for|from) sale)") + r"\s*[:：﹕]?", "first"),
    ("m1", ws(r"The method to be used to determine the order of priority") + r"[^:：]{0,260}[:：]", "first"),
    ("m2", ws(r"The method to be used, where (?:2|two) or more persons") + r"[^:：]{0,260}[:：]", "first"),
    ("other", r"(?m)^[ \t]*Other\s+matters?\s*[:：]?[ \t]*$", "first"),
    ("hard", ws(r"Hard copies of a document"), "first"),
    ("issue", ws(r"Date of Issue"), "last"),
]
ANCHORS = [(k, re.compile(p, re.I), w) for k, p, w in ANCHORS]


def sections(t):
    pos = []
    for k, rx, which in ANCHORS:
        ms = list(rx.finditer(t))
        if ms and which == "first":  # a quoted mention ("see 'Description of ...' below") is not the heading
            ms = [m for m in ms if not re.search(r"[\"“「']\s*$", t[max(0, m.start() - 3):m.start()])] or ms
        if ms:
            m = ms[0] if which == "first" else ms[-1]
            pos.append((m.start(), m.end(), k))
    pos.sort()
    out = {}
    for i, (_s, e, k) in enumerate(pos):
        out[k] = t[e:(pos[i + 1][0] if i + 1 < len(pos) else len(t))]
    return out


# -------------------------------------------------------------------- dates
MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
MON = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?"
DATE_RX = re.compile(
    rf"(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m1>{MON}),?\s+(?P<y1>(?:19|20)\d{{2}})"
    rf"|(?P<m2>{MON})\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y2>(?:19|20)\d{{2}})"
    rf"|(?<![\d/.\-])(?P<d3>\d{{1,2}})\s*[/.\-]\s*(?P<m3>\d{{1,2}})\s*[/.\-]\s*(?P<y3>(?:19|20)\d{{2}})(?!\d)",
    re.I)
ZH_DATE_RX = re.compile(r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def find_dates(s):
    """All dates in s, in order of appearance (English/numeric; Chinese as fallback)."""
    out = []
    for m in DATE_RX.finditer(s or ""):
        try:
            if m.group("d1"):
                d = dt.date(int(m.group("y1")), MONTHS[m.group("m1")[:3].lower()], int(m.group("d1")))
            elif m.group("d2"):
                d = dt.date(int(m.group("y2")), MONTHS[m.group("m2")[:3].lower()], int(m.group("d2")))
            else:
                d = dt.date(int(m.group("y3")), int(m.group("m3")), int(m.group("d3")))
            out.append(d)
        except (ValueError, KeyError):
            pass
    if not out:
        for m in ZH_DATE_RX.finditer(s or ""):
            try:
                out.append(dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
            except ValueError:
                pass
    return out


def iso(d):
    return d.isoformat() if d else ""


# ------------------------------------------------------------------ helpers
def clean(s, cap=None):
    s = re.sub(r"[ \t\f]+", " ", (s or "").replace("\f", "\n"))
    s = re.sub(r"\s*\n\s*", "\n", s).strip()
    return s[:cap] if cap else s


def english_lines(s):
    """Lines of s with no CJK characters, joined by spaces."""
    return " ".join(l.strip() for l in (s or "").replace("\f", "\n").split("\n")
                    if l.strip() and not HAS_CJK.search(l))


SA_NO_RX = [
    re.compile(r"Sales\s+Arrangements?\s*\(?\s*(?:Nos?\.?|Number)\s*([0-9]{1,3}\s?[A-Za-z]{0,2})\b"),
    re.compile(r"銷售安排(?:資料)?\s*[（(]?\s*第\s*([0-9]{1,3}\s?[A-Za-z]{0,2})\s*號"),
]


def sa_number(t):
    for rx in SA_NO_RX:
        m = rx.search(t)
        if m:
            raw = re.sub(r"\s", "", m.group(1))
            mm = re.match(r"(\d+)([A-Za-z]*)$", raw)
            return raw, mm.group(1), mm.group(2).upper()
    return "", "", ""


def doc_type(t, sec):
    head = t[:600]
    if "m1" in sec and "place" in sec and "number" in sec:
        return "sales_arrangement"  # full statutory form, even if it mentions suspended units
    if re.search(r"Notice\s+of\s+(?:the\s+)?(?:Termination|Cessation)|終止銷售", head, re.I):
        return "termination_notice"
    if re.search(r"Notice\s+of\s+(?:the\s+)?Suspension|暫停銷售|Sales?\s+Suspended|suspended\s+(?:for|from)\s+sale", head, re.I):
        return "suspension_notice"
    if len([k for k in ("date", "time", "place", "number", "desc", "m1") if k in sec]) >= 3:
        return "sales_arrangement"
    if re.search(r"INVITATION\s+FOR\s+PURCHASE|TENDER\s+NOTICE|TENDER\s+DOCUMENT|招標公告", t[:1500], re.I):
        return "tender_document"
    if re.search(r"銷售安排", t[:600]):
        return "sales_arrangement_unreadable"  # form present, English labels not extractable
    return "other"


def sec_start(t, key):
    for k, rx, _w in ANCHORS:
        if k == key:
            m = rx.search(t)
            return m.start() if m else len(t)
    return len(t)


def unit_numbers(s):
    """Integers in the first run of number-only lines of the 'number of units' section."""
    vals = []
    for line in (s or "").replace("\f", "\n").split("\n"):
        line = line.strip()
        if re.fullmatch(r"\d{1,4}(?:\s+\d{1,4})*", line):
            vals += [int(x) for x in line.split()]
        elif vals and line and not HAS_CJK.search(line):
            break
    if vals:
        return vals
    m = re.search(r"(?<![\d/])(\d{1,4})(?![\d/])", english_lines((s or "").split("\f")[0]))
    return [int(m.group(1))] if m else []


def methods(s):
    e = english_lines(s)
    out = []
    if re.search(r"\btender", e, re.I):
        out.append("tender")
    if re.search(r"ballot|drawing\s+of\s+lots|lot[- ]drawing|lucky\s+draw", e, re.I):
        out.append("ballot")
    if re.search(r"first[- ]come[,\- ]+first[- ]served?", e, re.I):
        out.append("first_come_first_served")
    if re.search(r"\bauction", e, re.I):
        out.append("auction")
    return out


PL_RX = re.compile(r"Price\s+Lists?\s+Nos?\.?\s*((?:\d{1,3}[A-Z]{0,2})(?:\s*(?:,|and|&|to|-|–)\s*(?:Nos?\.?\s*)?\d{1,3}[A-Z]{0,2})*)", re.I)


def price_lists(t):
    found = []
    for m in PL_RX.finditer(t):
        for x in re.findall(r"\d{1,3}[A-Z]{0,2}", m.group(1).upper()):
            if x not in found:
                found.append(x)
    return found


# -------------------------------------------------------------------- units
FLOOR = r"(?:\d{1,2}|G|LG|UG|B\d?|R|M)"
WORD_FL = r"(?:Upper\s+Ground|Lower\s+Ground|Ground|First|Second|Third|Fourth|Fifth|Sixth|Roof)\s+Floor"
FL = rf"(?:{FLOOR}(?:st|nd|rd|th)?(?:\s*(?:&|and)\s*{FLOOR}(?:st|nd|rd|th)?)?\s*(?:/F|Floors?)|{WORD_FL})"
MARKS = "#*@%+^~†‡§$αβ"
SEP = "[:：︰﹕]"
P_FLAT_ON = re.compile(
    rf"(?P<type>Flat|Unit|Duplex|Triplex|Apartment|Penthouse)s?[\s\-]+(?P<flat>[A-Z]\d{{0,2}}|\d{{1,2}})\b"
    rf"\s*(?:\([^)]*\))?\s*(?:,|on|of)?\s*(?:the\s+)?"
    rf"(?P<floor>{FL}(?:\s*(?:&|and|,)\s*{FL})*)", re.I)
P_FLOOR_FLAT = re.compile(rf"^(?P<floor>{FLOOR})\s*(?:/F)?\s*[-–]?\s*(?:Flat\s+|Unit\s+)?(?P<flat>[A-Z]\d{{0,2}})$", re.I)
P_FLAT_FLOOR = re.compile(rf"^(?P<flat>[A-Z]\d{{0,2}}|\d{{1,2}})\s*[-–]\s*(?P<floor>{FLOOR})\s*/F$", re.I)
P_DUPLEX = re.compile(rf"^(?P<floor>{FLOOR}\s*(?:/F)?\s*(?:&|and)\s*{FLOOR})\s*(?:/F)?\s*[-–]?\s*(?P<flat>[A-Z]\d{{0,2}})$", re.I)
P_HOUSE = re.compile(r"^(?:Houses?|Villas?|Mansion|Bungalow)\s*(?:No\.?\s*)?(?P<h>[A-Z]?\d{1,3}[A-Z]?|[A-Z])(?:\s+(?P<st>[A-Z][A-Za-z' ]+))?$", re.I)
P_STREET = re.compile(r"^(?:No\.?\s*)?(?P<h>\d{1,3}[A-Z]?)\s+(?P<st>[A-Z][A-Za-z' ]+(?:Avenue|Road|Drive|Path|Street|Lane|Court|Boulevard|Terrace|Crescent|Rise|Way))$")
P_ON = re.compile(rf"^(?:(?:Flat|Unit|No\.?)\s*)?(?P<flat>[A-Z]\d{{0,2}}|\d{{1,2}})\s+on\s+(?:the\s+)?(?P<floor>{FL})$", re.I)
P_FLOOR_COLON = re.compile(rf"^(?P<floor>{FLOOR})\s*/F\s*[:：]\s*(?:Flat|Unit)\s+(?P<flat>[A-Z]?\d{{0,2}}[A-Z]?)$", re.I)
P_DUPLEX2 = re.compile(rf"^(?P<f1>{FLOOR})\s*/F\s*[-–&]\s*(?P<f2>{FLOOR})\s*/F\s*[-–]\s*(?P<flat>[A-Z]\d{{0,2}}|[A-Z][A-Za-z ]{{2,30}})$")
P_FLOOR_BLOCK = re.compile(r"^(?P<floor>\d{1,2})(?P<blk>[A-Z]\d{2})-(?P<flat>[A-Z])$")
P_FLAT_FLOORS = re.compile(r"^(?P<flat>[A-Z]\d{0,2})\s*[:：]\s*(?P<floors>[\dGFRLUB/,\s\-–&]+)$")
P_FLOOR_TOK = re.compile(rf"^(?:(?P<a>{FLOOR})\s*/F|(?P<a2>\d{{1,2}})\s*(?P<f>/F)?\s*[-–]\s*(?P<b>\d{{1,2}}|R)\s*/F)$", re.I)
P_FLOOR_NAMED = re.compile(rf"^(?P<floor>{FLOOR})\s*/F\s*[-–]?\s*(?:(?:Flat|Unit)\s+)?(?P<flat>[A-Z][A-Za-z0-9 ]{{0,30}})$")
P_FLOORS_FLATS = re.compile(r"^(?P<floors>[\d/F,&\s\-–]+/F)\s+(?P<flats>[A-Z]\d?(?:\s*,\s*[A-Z]\d?)*),?$")
P_GENERIC = re.compile(r"^(?:(?:Flat|Unit)\s+)?(?P<u>[A-Z0-9]{1,4}(?:-[A-Z0-9]{1,3})?)$", re.I)
P_TENDER_NO = re.compile(r"^\d{1,3}\s*\(T\)\s*-\s*\d{2,4}$")
NOISE_RX = re.compile(
    r"Sales\s+Arrangements?|^Batch\b|_SA|/SA|SA\d|^Notes?\b|^Page\b|^\d{6,}[.\d]*$|^Group\b|^Tender\s+No|^Block\s+Name$|^Floor$|^Flat$|^Unit$"
    r"|^\(?(?:Floor|Flat|Unit)\s*/\s*(?:Floor|Flat|Unit)\)?$", re.I)


NOISE_TAIL_RX = re.compile(r"\s*(?:Sales\s+Arrangements?\s+No|Page\s+\d|Information\s+on\s+Sales).*$", re.I)


def strip_cjk(line):
    """Keep the English part of a bilingual line."""
    if re.match(rf"\s*[{CJK}（「]", line):
        return ""
    m = HAS_CJK.search(line)
    if not m:
        return line
    head = line[:m.start()]
    if len(HAS_CJK.findall(line)) >= len(head.strip()):
        return ""  # a Chinese line that merely starts with a unit code ("B2 洋房及...")
    if re.search(r"\S\s{3,}\S", head):  # English cell, wide gap, then the Chinese cell
        return head[:[g.start() for g in re.finditer(r"\s{3,}", head)][-1]].rstrip(" ,、(")
    # drop a number that belongs to the Chinese part ("..., 6 樓A 單位", "1號洋房")
    if line[m.start()] in "樓號座室層期翼":
        head = re.sub(r"(?:(?<=[\s,、(])|^)[A-Z]?\d{1,3}[A-Z]?\s*$", "", head)
    return head.rstrip(" ,、(")


def floor_norm(s):
    s = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", s, flags=re.I)
    s = re.sub(r"\s*(/F|Floors?)", "", s, flags=re.I)
    return re.sub(r"\s*(&|and|,)\s*", "&", s.strip(), flags=re.I).upper()


def expand_floors(s, bare_range=False):
    """'5/F - 6/F, 12/F' -> ['5', '6', '12'] (ranges of plain numbers are expanded)."""
    out = []
    for tok in re.split(r"\s*[,&]\s*", s.strip(" ,")):
        m = P_FLOOR_TOK.match(tok.strip())
        if not m and bare_range and re.fullmatch(r"\d{1,2}", tok.strip()):
            out.append(tok.strip())
            continue
        if not m:
            return None
        if m.group("a"):
            out.append(m.group("a").upper())
            continue
        if not m.group("f") and not bare_range:
            return None  # "5-10/F" is flat 5 on 10/F unless the layout says it is a range
        a, b = m.group("a2"), m.group("b").upper()
        if b.isdigit() and int(a) < int(b) <= int(a) + 60:
            out += [str(x) for x in range(int(a), int(b) + 1)]
        else:
            out += [a, b]
    return out


def _unmark(tok):
    """Split footnote marks off a token: '18/F-A*' -> ('18/F-A', '*')."""
    mm = re.search(rf"[{re.escape(MARKS)}&]+$", tok) or re.match(rf"[{re.escape(MARKS)}]+", tok)
    if mm:
        return (tok[:mm.start()] + tok[mm.end():]).strip(), mm.group(0)
    return tok, ""


def classify(tok, block):
    """Unit fields for one token, or None if it is not understood."""
    for rx in (P_FLOOR_FLAT, P_FLAT_FLOOR, P_FLOOR_COLON):
        m = rx.match(tok)
        if m:
            return dict(kind="flat", floor=m.group("floor").upper(), flat=m.group("flat").upper())
    for rx in (P_DUPLEX, P_ON):
        m = rx.match(tok)
        if m:
            return dict(kind="flat", floor=floor_norm(m.group("floor")), flat=m.group("flat").upper())
    m = P_DUPLEX2.match(tok)
    if m:
        return dict(kind="flat", floor=f"{m.group('f1')}&{m.group('f2')}".upper(), flat=m.group("flat").upper())
    m = P_FLOOR_BLOCK.match(tok)
    if m:
        return dict(kind="flat", floor=m.group("floor"), flat=m.group("flat"), block=m.group("blk"))
    m = P_HOUSE.match(tok)
    if m:
        return dict(kind="house", flat=m.group("h").upper(), block=(m.group("st") or block))
    m = P_STREET.match(tok)
    if m:
        return dict(kind="house", flat=m.group("h"), block=m.group("st"))
    m = P_FLOOR_NAMED.match(tok)
    if m:
        return dict(kind="flat", floor=m.group("floor").upper(), flat=m.group("flat").strip())
    m = P_GENERIC.match(tok)
    if m:
        return dict(kind="unit", flat=m.group("u").upper())  # bare unit code
    return None


ENUM_RX = re.compile(r"^\(?\d{1,3}[.)]$")
ENUM_INLINE_RX = re.compile(r"^\(?\d{1,3}[.)]\s+(\S.*)$")
ITEM_ID_RX = re.compile(r"(?:House\s+Unit|House|Unit|Flat|Villa)\s+(?:No\.?\s*)?(?P<u>[A-Z]?\d{1,3}[A-Z]?|[A-Z])\b")


def _enumerated(lines):
    """Items introduced by '1.' / '(2)', each described in prose."""
    items, cur = [], None
    for raw in lines:
        st = raw.strip()
        m = ENUM_INLINE_RX.match(st)
        if ENUM_RX.match(st) or m:
            cur = []
            items.append(cur)
            st = m.group(1) if m else ""
        elif re.match(r"Notes?\b|備註|註", st):
            cur = None
        if cur is not None and st and not NOISE_RX.search(st):
            en = st[:HAS_CJK.search(st).start()] if HAS_CJK.search(st) else st
            if re.search(r"[A-Za-z]{2}", en):
                cur.append(en.strip())
    units = []
    for it in items:
        txt = re.sub(r"\s+", " ", " ".join(it)).strip()
        if not txt:
            continue
        m = ITEM_ID_RX.search(txt)
        units.append(dict(block="", kind="described", floor="", flat=m.group("u") if m else "",
                          unit_raw=txt[:300], mark="", parse_ok=1, withdrawn=0))
    return units


def _header(line):
    """'The following flats in Tower 1 (Floor/Flat):' -> (kind, block) or None."""
    m = re.search(r"\bfollowing\s+(.*)$", line, re.I) \
        or re.match(r"\s*The\s+((?:units?|flats?|houses?)(?:\(s\))?\s+(?:in|of|at)\s+.*)$", line, re.I)
    if not m:
        return None
    rest = re.split(SEP, m.group(1))[0]
    rest = re.sub(rf"[{CJK}].*$", "", rest)
    rest = re.sub(r"\s*\((?:Floor|Flat|Unit|s)[^)]*\)?", "", rest, flags=re.I).strip()
    mm = re.match(r"(?P<kind>.*?)\s+(?:in|of|at)\s+(?:the\s+)?(?P<block>.+)$", rest, re.I)
    if mm:
        block = mm.group("block").strip(" ,")
        if re.fullmatch(r"(?:the\s+)?(?:Development|Phase)", block, re.I):
            block = ""
        return mm.group("kind").lower(), block
    return rest.lower(), ""


def _tender_table(lines):
    """Rows laid out as: tender no / [court] / tower / floor / flat (one cell per line)."""
    units, cur = [], None

    def flush():
        if cur and cur["flat"]:
            units.append(dict(block=" ".join(cur["block"]), kind="flat", floor=cur["floor"],
                              flat=cur["flat"], unit_raw=cur["no"], mark="", parse_ok=1,
                              withdrawn=0))
    for raw in lines:
        line = strip_cjk(raw).strip()
        if not line:
            continue
        if P_TENDER_NO.match(line):
            flush()
            cur = dict(no=line, block=[], floor="", flat="")
        elif cur is None:
            continue
        elif re.match(r"(?:TOWER|COURT|BLOCK)\b", line, re.I):
            cur["block"].append(re.sub(r"\s+", " ", line.title()))
        elif re.fullmatch(r"[A-Z]\d{0,2}", line) and cur["floor"]:
            cur["flat"] = line
        elif re.match(rf"{FLOOR}\b", line, re.I) and not cur["flat"]:
            cur["floor"] = (cur["floor"] + "&" if cur["floor"] else "") + floor_norm(
                re.sub(r"\(.*?\)|\band\b\s*$", "", line, flags=re.I)).strip("&")
    flush()
    return units


def _column_table(lines):
    """Cells one per line under 'Tower / Floor / Flat' headings: 1 / 21 / 'B1, B9'."""
    eng = [strip_cjk(l).strip().rstrip(MARKS) for l in lines]
    eng = [l for l in eng if l]
    if not all(any(re.fullmatch(h, l, re.I) for l in eng) for h in ("Tower", "Floor", "Flat")):
        return []
    units, i = [], 0
    flats_rx = re.compile(r"[A-Z]\d{0,2}(?:\s*,\s*[A-Z]\d{0,2})*,?")
    while i + 2 < len(eng):
        t, fl, fs = eng[i], eng[i + 1], eng[i + 2]
        if re.fullmatch(r"\d{1,2}[A-Z]?", t) and re.fullmatch(rf"{FLOOR}(?:\s*/F)?", fl, re.I) and flats_rx.fullmatch(fs):
            for y in re.findall(r"[A-Z]\d{0,2}", fs):
                units.append(dict(block=f"Tower {t}", kind="flat", floor=floor_norm(fl), flat=y,
                                  unit_raw=f"{t}/{fl}/{y}", mark="", parse_ok=1, withdrawn=0))
            i += 3
        else:
            i += 1
    return units


def parse_units(desc):
    """Return list of dict(block, kind, floor, flat, unit_raw, mark, withdrawn, parse_ok)."""
    lines = (desc or "").replace("\f", "\n").split("\n")
    marks_withdrawn = set()
    for line in lines:
        m = re.match(rf"\s*([{re.escape(MARKS)}]+)\s*.*withdrawn", line, re.I)
        if m:
            marks_withdrawn.add(m.group(1))
    if sum(1 for l in lines if P_TENDER_NO.match(l.strip())) >= 2:
        first = next(i for i, l in enumerate(lines) if P_TENDER_NO.match(l.strip()))
        while first > 0 and not re.search(r"Tender\s+No", lines[first], re.I):
            first -= 1  # back up to the table heading
        head = parse_units("\n".join(lines[:first])) if first > 3 else []
        return head + _tender_table(lines[first:])
    nums = [int(re.sub(r"\D", "", (ENUM_RX.match(l.strip()) or ENUM_INLINE_RX.match(l.strip())).group(0)[:5]))
            for l in lines if ENUM_RX.match(l.strip()) or ENUM_INLINE_RX.match(l.strip())]
    if any(ENUM_RX.match(l.strip()) for l in lines) and nums == list(range(1, len(nums) + 1)):
        en = _enumerated(lines)
        if en:
            return en
    tbl = _column_table(lines)
    if tbl:
        return tbl
    # re-join tokens wrapped at a hyphen ("11/F-" + "A6") and two-line headers
    joined = []
    for l in lines:
        if joined and (re.search(r"[-–]\s*$", joined[-1]) and re.match(r"\s*[A-Z0-9]", l)):
            joined[-1] = joined[-1].rstrip() + l.strip()
        elif joined and joined[-1].count("(") > joined[-1].count(")") and not HAS_CJK.search(joined[-1]):
            joined[-1] = joined[-1].rstrip() + " " + l.strip()
        elif joined and re.search(r"\bfollowing\b", joined[-1], re.I) \
                and not re.search(SEP, joined[-1]) and re.search(SEP, l) and not HAS_CJK.search(l):
            joined[-1] = joined[-1].rstrip() + " " + l.strip()
        else:
            joined.append(l)
    units, block = [], ""
    in_note = False
    pending_floors = []
    seen_lines = set()

    def flush_floors():  # floors with no flat letter: whole-floor units
        for x in pending_floors:
            units.append(dict(block=block, kind="floor", floor=x, flat="", unit_raw=f"{x}/F",
                              mark="", parse_ok=1))
        pending_floors.clear()
    for raw in joined:
        st = raw.strip()
        if re.match(rf"[{re.escape(MARKS)}]+\s*[A-Za-z]{{4,}}[\s(]", st) or re.match(r"Notes?\s*[:：]", st) \
                or re.search(r"withdrawn|suspended|resumed|撤回|暫停", st):
            in_note = "note" if re.match(r"Notes?\s*[:：]", st) else True
            continue
        if not st:
            in_note = in_note == "note"  # a "Note:" runs to the next heading; a marked footnote to a blank line
            continue
        h = _header(st)
        if in_note and h is None:
            continue  # continuation of a footnote
        if h is not None:
            in_note = False
            flush_floors()
            block = h[1]
            st = re.split(SEP, st)[-1] if re.search(SEP, st) else ""
        if h is None and not units and "描述" in st and re.search(SEP, st):
            st = re.split(SEP, st)[-1]  # "...的描述：  House 3 獨立屋3號"
        line = strip_cjk(st).strip()
        if not line or re.fullmatch(r"[\W_]*", line) or NOISE_RX.search(line):
            continue
        if re.fullmatch(r"\d{1,3}", line) or re.search(r"\s{5,}\d{1,3}$", line):
            continue  # a page number, alone or at the end of a running footer
        line = re.sub(rf"[{re.escape(MARKS)}&]\w{{0,2}}-?\s*Leased\b|(?<=\d)P\d-Leased\b", "", line)
        line = re.sub(r"\s*\([^)]*\)", "", line)  # "(Bayside Residence)", "(Duplex)"
        line = re.sub(r"\s+(?:and|with|together\s+with)\s+(?:\w+\s+){0,3}Parking\s+Spaces?.*$", "", line, flags=re.I)
        if (block, line) in seen_lines and len(line) > 3:
            continue  # the same list repeated under the Chinese heading
        seen_lines.add((block, line))
        line = re.sub(r"^\d{1,2}\.\s+(?=[A-Za-z])", "", line)  # "1. Unit ..."
        m = P_FLAT_FLOORS.match(line)
        fl = expand_floors(m.group("floors")) if m else None
        if fl:
            for x in fl:
                units.append(dict(block=block, kind="flat", floor=x, flat=m.group("flat").upper(),
                                  unit_raw=f"{m.group('flat')}:{x}", mark="", parse_ok=1))
            continue
        m = P_FLOORS_FLATS.match(line)
        fl = expand_floors(m.group("floors"), bare_range=True) if m else None
        if fl:  # "2-6/F A,B,C,D": every flat on every floor
            for x in fl:
                for y in re.split(r"\s*,\s*", m.group("flats")):
                    units.append(dict(block=block, kind="flat", floor=x, flat=y,
                                      unit_raw=f"{x}/F {y}", mark="", parse_ok=1))
            continue
        fl = expand_floors(line) if "/F" in line else None
        if fl:  # a line of floors; the flat may follow on its own line
            flush_floors()
            pending_floors += fl
            continue
        if pending_floors and re.fullmatch(r"[A-Z]\d{0,2}", line):
            for x in pending_floors:
                units.append(dict(block=block, kind="flat", floor=x, flat=line,
                                  unit_raw=f"{line}:{x}", mark="", parse_ok=1))
            pending_floors.clear()
            continue
        flush_floors()
        hits = [] if re.search(r"/F\s*[-–]|/F\s+(?:Flat|Unit)\b", line) else list(P_FLAT_ON.finditer(line))
        if hits:
            for m in hits:
                tb = re.match(r"\s*(?:,|of|in)?\s*((?:Tower|Block)\s+\w+)", line[m.end():m.end() + 40], re.I)
                units.append(dict(block=tb.group(1) if tb else block, kind="flat",
                                  floor=floor_norm(m.group("floor")), flat=m.group("flat").upper(),
                                  unit_raw=m.group(0).strip(), mark="", parse_ok=1))
            continue
        for tok in re.split(r"\s*[,;、，]\s*|\s+and\s+|\s{3,}", line):
            tok = re.sub(r"\s+(?:AND|and)$|^(?:and|AND)\s+", "", tok.strip(" ."))
            if not re.search(r"[A-Za-z0-9]", tok) or len(tok) > 80:
                continue
            # "20A & 20B", "10/F-B5 12/F-B5": several units in one token
            parts = [tok]
            for splitter in (r"\s*&\s*", r"\s+"):
                cand = [x for x in re.split(splitter, tok) if x]
                if len(cand) > 1 and all(classify(_unmark(x)[0], block) for x in cand) \
                        and not classify(_unmark(tok)[0], block):
                    parts = cand
                    break
            for part in parts:
                part, mark = _unmark(part)
                got = classify(part, block)
                if got is None and len(part.split()) > 5:
                    continue  # prose, not a unit
                row = dict(block=block, kind="unparsed", floor="", flat="", unit_raw=part, mark=mark,
                           parse_ok=0)
                if got:
                    row.update(got, parse_ok=1)
                units.append(row)
    flush_floors()
    for u in units:
        u["withdrawn"] = 1 if u["mark"] and u["mark"] in marks_withdrawn else 0
    return units


# --------------------------------------------------------------------- main
FILE_FIELDS = [
    "code", "srpe_dev_id", "dev_code", "development_folder", "print_date", "print_seq",
    "pages", "text_method", "doc_type", "sa_no", "sa_no_num", "sa_rev", "name_raw",
    "sale_date_first", "sale_date_min", "sale_date_max", "sale_date_n", "sale_date_raw",
    "sale_time_raw", "sale_place_raw", "n_units_values", "n_units_first", "n_units_last",
    "sale_method", "m_tender", "m_ballot", "m_fcfs", "m_auction", "price_list_nos",
    "notice_effective_date", "issue_date", "revision_date_last", "issue_matches_print", "n_units_parsed", "n_units_withdrawn",
    "n_units_unparsed", "units_match", "sections_found", "rel_path",
]
UNIT_FIELDS = ["code", "srpe_dev_id", "dev_code", "sa_no", "print_date", "unit_seq", "block",
               "kind", "floor", "flat", "withdrawn", "parse_ok", "unit_raw"]


def parse_row(r):
    t = r["text"]
    code = r["code"]
    sec = sections(t)
    dtype = doc_type(t, sec)
    try:
        pd_ = dt.datetime.strptime(code[5:11], "%y%m%d").date()
    except ValueError:
        pd_ = None
    raw, num, rev = sa_number(t)
    f = dict.fromkeys(FILE_FIELDS, "")
    f.update(code=code, srpe_dev_id=r["dev_id"], dev_code=code[:5],
             development_folder=r["rel_path"].split("/")[-2], print_date=iso(pd_),
             print_seq=code[11:14], pages=r["pages"], text_method=r["method"], doc_type=dtype,
             sa_no=raw, sa_no_num=num, sa_rev=rev, sections_found=" ".join(sec),
             rel_path=r["rel_path"], price_list_nos=" ".join(price_lists(t)))
    f["name_raw"] = clean(re.sub(rf"(?m)^[^\n]*名稱\s*[:：︰]?\s*$", "", sec.get("name", "")), 200).replace("\n", " | ")
    idates = find_dates(sec.get("issue", "")[:600])
    if idates:
        f["issue_date"] = iso(idates[0])
        if len(idates) > 1:
            f["revision_date_last"] = iso(idates[-1])
        f["issue_matches_print"] = int(pd_ in idates) if pd_ else ""
    units = []
    if dtype in ("termination_notice", "suspension_notice"):
        body = t[:sec_start(t, "hard")]
        m = re.search(r"(?:with\s+effect\s+from|as\s+from|Suspended\s*:?\s*From|on\s+or\s+before)\s+(.{0,60})", body, re.I | re.S)
        nd = find_dates(m.group(1)) if m else []
        nd = nd or find_dates(sec.get("date", ""))
        if nd:
            f["notice_effective_date"] = iso(nd[0])
        nv = unit_numbers(sec.get("number", ""))
        if nv:
            f.update(n_units_values=" ".join(map(str, nv)), n_units_first=nv[0], n_units_last=nv[-1])
        units = parse_units(sec.get("desc", "")) if "desc" in sec else []
        f.update(n_units_parsed=len(units), n_units_withdrawn=0,
                 n_units_unparsed=sum(1 - u["parse_ok"] for u in units))
        if nv:
            f["units_match"] = int(bool(units) and len(units) in nv)
    if dtype == "sales_arrangement":
        ds = find_dates(sec.get("date", ""))
        if ds:
            f.update(sale_date_first=iso(ds[0]), sale_date_min=iso(min(ds)),
                     sale_date_max=iso(max(ds)), sale_date_n=len(set(ds)))
        f["sale_date_raw"] = clean(sec.get("date", ""), 800)
        f["sale_time_raw"] = clean(sec.get("time", ""), 800)
        f["sale_place_raw"] = clean(sec.get("place", ""), 600)
        nv = unit_numbers(sec.get("number", ""))
        if nv:
            f.update(n_units_values=" ".join(map(str, nv)), n_units_first=nv[0], n_units_last=nv[-1])
        ms = methods(sec.get("m1", "") + "\n" + sec.get("m2", ""))
        f.update(sale_method="+".join(ms), m_tender=int("tender" in ms), m_ballot=int("ballot" in ms),
                 m_fcfs=int("first_come_first_served" in ms), m_auction=int("auction" in ms))
        units = parse_units(sec.get("desc", ""))
        if not [u for u in units if u["parse_ok"]] and 1 in nv:
            raw1 = re.sub(r"\s+", " ", english_lines(sec.get("desc", "")))
            raw1 = NOISE_TAIL_RX.sub("", raw1).strip()
            if raw1:  # one property described in words (a house, a whole development)
                units = [dict(block="", kind="single_property", floor="", flat="", unit_raw=raw1[:300],
                              mark="", parse_ok=1, withdrawn=0)]
        nw = sum(u["withdrawn"] for u in units)
        f.update(n_units_parsed=len(units), n_units_withdrawn=nw,
                 n_units_unparsed=sum(1 - u["parse_ok"] for u in units))
        if nv:
            nok = sum(u["parse_ok"] for u in units)
            f["units_match"] = int(bool(units) and bool({len(units), len(units) - nw, nok, nok - nw} & set(nv)))
    urows = [dict(code=code, srpe_dev_id=r["dev_id"], dev_code=code[:5], sa_no=raw,
                  print_date=iso(pd_), unit_seq=i + 1, block=u["block"], kind=u["kind"],
                  floor=u["floor"], flat=u["flat"], withdrawn=u["withdrawn"],
                  parse_ok=u["parse_ok"], unit_raw=u["unit_raw"])
             for i, u in enumerate(units)]
    return f, urows


# ------------------------------------------------- one CSV per PDF (Drive)
PDF_CSV_FIELDS = ["code", "doc_type", "sa_no", "sale_date_first", "sale_date_max", "sale_method",
                  "n_units", "units_match", "issue_date", "notice_effective_date",
                  "block", "floor", "flat", "withdrawn", "parse_ok", "unit_raw",
                  "text_method"]  # text_method: text, ocr or needs_ocr (see extract_pdf_text_ocr)


def pdf_csv_rows(f, urows):
    """Rows of the per-PDF CSV: one per unit, file-level fields repeated; one row if no units."""
    head = dict(code=f["code"], doc_type=f["doc_type"], sa_no=f["sa_no"],
                sale_date_first=f["sale_date_first"], sale_date_max=f["sale_date_max"],
                sale_method=f["sale_method"], n_units=f["n_units_last"],
                units_match=f["units_match"], issue_date=f["issue_date"],
                notice_effective_date=f["notice_effective_date"], text_method=f.get("text_method", ""))
    if not urows:
        return [dict(head, block="", floor="", flat="", withdrawn="", parse_ok="", unit_raw="")]
    return [dict(head, block=u["block"], floor=u["floor"], flat=u["flat"], withdrawn=u["withdrawn"],
                 parse_ok=u["parse_ok"], unit_raw=u["unit_raw"]) for u in urows]


def write_pdf_csv(f, urows, csv_path):
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=PDF_CSV_FIELDS)
        w.writeheader()
        w.writerows(pdf_csv_rows(f, urows))


def extract_pdf_text(pdf_path):
    """Text layer of a PDF, pages joined by form feed (no OCR). Returns (text, n_pages)."""
    import fitz  # PyMuPDF
    with fitz.open(pdf_path) as doc:
        pages = [p.get_text() for p in doc]
    return "\f".join(pages), len(pages)


OCR_MIN_CHARS = 50  # a page with fewer characters of text has no usable text layer


def ocr_available():
    """True when OCR is switched on (HKRE_OCR, default on) and tesseract has English and Traditional Chinese."""
    import shutil
    import subprocess
    if os.getenv("HKRE_OCR", "1").strip().lower() in ("0", "false", "no"):
        return False
    if not shutil.which("tesseract"):
        return False
    try:
        langs = subprocess.run(["tesseract", "--list-langs"], capture_output=True, timeout=30).stdout.decode().split()
    except Exception:
        return False
    return "eng" in langs and "chi_tra" in langs


def _tess_text(a, timeout):
    """Text of a grey image (numpy array) read by tesseract in English and Traditional Chinese."""
    import subprocess
    import fitz
    import numpy as np
    if a.size == 0 or not (a < 140).any():
        return ""
    png = fitz.Pixmap(fitz.csGRAY, a.shape[1], a.shape[0], np.ascontiguousarray(a).tobytes(), False).tobytes("png")
    res = subprocess.run(["tesseract", "stdin", "stdout", "-l", "eng+chi_tra", "--psm", "6"],
                         input=png, capture_output=True, timeout=timeout)
    return res.stdout.decode("utf-8", "replace").strip()


UNIT_TOKEN_RX = re.compile(r"(?:G|LG|UG|\d{1,2})[A-Z]|\d{1,3}")
UNREAD = "OCR-UNREAD"  # stands in the text for a unit code two reads did not agree on; the parser cannot parse it


def _unit_line(line):
    """The unit codes of a line that is a list of them ('1A, 1B, 1C,'), else None."""
    toks = [t for t in re.split(r"[\s,.;]+", line.strip()) if t]
    if len(toks) >= 2 and sum(bool(UNIT_TOKEN_RX.fullmatch(t)) for t in toks) >= 0.8 * len(toks):
        return toks
    return None


def reconcile_unit_lines(t1, t2):
    """
    t1 with the unit codes that a second read (t2) does not confirm replaced
    by UNREAD. Lists of unit codes have no redundancy: 5J read as 51 is still
    a valid-looking code, so one read cannot be trusted with them. Lines that
    are lists of codes are paired in order; a code stands only where both
    reads have the same code at the same place.
    """
    l1 = t1.split("\n")
    i1 = [i for i, ln in enumerate(l1) if _unit_line(ln)]
    u2 = [u for u in (_unit_line(ln) for ln in t2.split("\n")) if u]
    if not i1:
        return t1
    same_lines = len(i1) == len(u2)
    for k, i in enumerate(i1):
        a = _unit_line(l1[i])
        b = u2[k] if same_lines else None
        if b is not None and len(a) == len(b):
            out = [x if x == y else UNREAD for x, y in zip(a, b)]
        else:
            out = [UNREAD] * len(a)
        l1[i] = ", ".join(out) + ","
    return "\n".join(l1)


def _read_cell(page, a, box, dpi, timeout):
    """One cell (or strip) of the page image a: read once, and its lists of unit codes confirmed by a second read."""
    import fitz
    import numpy as np
    x0, y0, x1, y1 = box
    t1 = _tess_text(a[y0:y1, x0:x1], timeout)
    if not any(_unit_line(ln) for ln in t1.split("\n")):
        return t1
    # the second read: the same cell rendered again at a higher resolution
    f = 4 / 3
    clip = fitz.Rect(x0, y0, x1, y1) * (72 / dpi)
    pix = page.get_pixmap(dpi=int(dpi * f), colorspace=fitz.csGRAY, clip=clip)
    b = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    return reconcile_unit_lines(t1, _tess_text(b, timeout))


def ocr_page_text(page, dpi=300, timeout=300):
    """
    Text of one page by OCR, in the order a text layer gives it.

    A notice is a ruled form: a label cell, then one or more value cells. Read
    as a whole, tesseract goes across the columns, so a label and the values
    of two batches come out interleaved line by line and the parser cannot
    find its sections. Here the table rules are found in the image and each
    cell is read by itself, row by row and left to right, with what stands
    above and below the table read before and after. A page without rules is
    read whole. Lists of unit codes are read twice (see reconcile_unit_lines).
    Assumes an upright page that is not rotated in the PDF.
    """
    import fitz
    import numpy as np
    from .register_reader import grid

    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
    a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    try:
        bands = grid(a)
    except Exception:
        bands = []
    H, W = a.shape
    cell = lambda x0, y0, x1, y1: _read_cell(page, a, (max(0, int(x0)), max(0, int(y0)), min(W, int(x1)), min(H, int(y1))),
                                             dpi, timeout) if x1 - x0 > 12 and y1 - y0 > 12 else ""
    if not bands:
        return cell(0, 0, W, H)
    pad = 6
    out = [cell(0, 0, W, bands[0][0] - pad)]
    for k, (y0, y1, edges) in enumerate(bands):
        if k and y0 - bands[k - 1][1] > 25:  # text between two tables
            out.append(cell(0, bands[k - 1][1] + pad, W, y0 - pad))
        for x0, x1 in zip(edges, edges[1:]):
            if x1 - x0 > 30:
                out.append(cell(x0 + pad, y0 + pad, x1 - pad, y1 - pad))
    out.append(cell(0, bands[-1][1] + pad, W, H))
    return "\n\n".join(t for t in out if t)


def extract_pdf_text_ocr(pdf_path, dpi=300, max_pages=None, page_timeout=300):
    """
    Text of a PDF with the pages that have no usable text layer read by
    tesseract (eng+chi_tra), cell by cell (see ocr_page_text).
    Returns (text, n_pages, method): method is "text" when no page needed OCR,
    "ocr" when the pages that needed it were read, and "needs_ocr" when they
    were not (OCR off or not installed, more than max_pages such pages, or a
    page failed); the text then has only what the text layer gives.
    """
    import subprocess
    import fitz  # PyMuPDF
    if max_pages is None:
        max_pages = int(os.getenv("HKRE_SA_OCR_MAX_PAGES", "20"))
    with fitz.open(pdf_path) as doc:
        pages = [p.get_text() for p in doc]
        todo = [i for i, t in enumerate(pages) if len(t.strip()) < OCR_MIN_CHARS]
        if not todo:
            return "\f".join(pages), len(pages), "text"
        if len(todo) > max_pages or not ocr_available():
            return "\f".join(pages), len(pages), "needs_ocr"
        method = "ocr"
        for i in todo:
            try:
                pages[i] = ocr_page_text(doc[i], dpi=dpi, timeout=page_timeout)
            except Exception:
                method = "needs_ocr"
    return "\f".join(pages), len(pages), method


def convert_pdf_to_csv(pdf_path, csv_path, dev_id=""):
    """
    Parse one SA PDF and write its CSV. Returns the file-level dict; its
    text_method says how the text was obtained: "text", "ocr" (pages without a
    text layer read by OCR) or "needs_ocr" (such pages could not be read).
    """
    text, n, method = extract_pdf_text_ocr(pdf_path)
    code = os.path.splitext(os.path.basename(pdf_path))[0]
    row = {"code": code, "dev_id": str(dev_id), "pages": n, "method": method, "text": text,
           "rel_path": f"{dev_id}/{os.path.basename(pdf_path)}"}
    f, urows = parse_row(row)
    write_pdf_csv(f, urows, csv_path)
    return f


def load_text(text_dir):
    rows = {}
    for name in ("sa_text.csv", "sa_text_ocr.csv"):
        p = os.path.join(text_dir, name)
        if os.path.exists(p):
            with open(p, newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    rows[r["code"]] = r  # OCR rows replace needs_ocr rows
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--text-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--per-pdf-dir", help="also write one <code>.csv per PDF here (the Drive layout)")
    a = ap.parse_args()
    if a.per_pdf_dir:
        os.makedirs(a.per_pdf_dir, exist_ok=True)
    rows = load_text(a.text_dir)
    os.makedirs(a.out, exist_ok=True)
    nf = nu = 0
    with open(os.path.join(a.out, "sa_files.csv"), "w", newline="", encoding="utf-8-sig") as ff, \
         open(os.path.join(a.out, "sa_units.csv"), "w", newline="", encoding="utf-8-sig") as fu:
        wf = csv.DictWriter(ff, fieldnames=FILE_FIELDS)
        wu = csv.DictWriter(fu, fieldnames=UNIT_FIELDS)
        wf.writeheader()
        wu.writeheader()
        for code in sorted(rows):
            f, urows = parse_row(rows[code])
            wf.writerow(f)
            wu.writerows(urows)
            if a.per_pdf_dir:
                write_pdf_csv(f, urows, os.path.join(a.per_pdf_dir, code + ".csv"))
            nf += 1
            nu += len(urows)
    print(f"files: {nf}  unit rows: {nu}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

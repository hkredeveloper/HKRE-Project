"""
Tests for the PDF -> CSV conversion ladder (src/converters/convert.py).

Run from the repository root:

    python -m unittest discover -s tests -v

The sample PDFs in tests/fixtures/ are public SRPE documents, chosen mostly
from files the weekly job could not convert. tests/fixtures/expected.csv says,
for each, what the page check and the ladder must return. Tests that need
Tabula are skipped when `java` is not installed.

To print a table of what every sample does on this machine (for example on a
GitHub runner), run:  python tests/test_conversion.py --report
"""
import csv
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.converters import convert, page_check  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures")
HAVE_JAVA = shutil.which("java") is not None


def expected_rows():
    with open(os.path.join(FIXTURES, "expected.csv"), encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def text_summary(check):
    if check["error"]:
        return "error"
    if not check.get("n_good") and not check["needs_ocr"]:
        return "blank"
    if check["text_ok"]:
        return "all good"
    readable = check.get("n_good", 0)
    return "some need ocr" if readable else "all need ocr"


class TokenTests(unittest.TestCase):
    def test_doc_type(self):
        self.assertEqual(page_check.doc_type_of("22218180521001PO.PDF"), "PL")
        self.assertEqual(page_check.doc_type_of("/x/22218180521001pr.pdf"), "PL")
        self.assertEqual(page_check.doc_type_of("33379211103001RT.PDF"), "RT")
        self.assertEqual(page_check.doc_type_of("71567191228001SA.pdf"), "SA")
        self.assertEqual(page_check.doc_type_of("0020117081100100.PDF"), "")

    def test_tokens_in_text_and_in_csv(self):
        text = "Tower 5 47 A 50.203 (540) 10,740,000 213,931 (19,889) 23-10-2017"
        self.assertEqual(page_check.count_tokens(text), {"prices": 1, "areas": 1, "dates": 1})
        # a CSV cell boundary must not hide an area or a price
        row = '"",50.203 (540),"10,740,000","213,931",-\n,2.038 (22),"$5,123,000"\n'
        self.assertEqual(page_check.count_tokens(row)["areas"], 2)
        self.assertEqual(page_check.count_tokens(row)["prices"], 2)

    def test_csv_complete(self):
        check = {"doc_type": "PL", "n_good": 3, "tokens": {"prices": 40, "areas": 120, "dates": 1}}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.csv")
            self.assertFalse(page_check.csv_complete(p, check)[0])       # no file
            open(p, "w").close()
            self.assertFalse(page_check.csv_complete(p, check)[0])       # empty file
            with open(p, "w") as fh:
                fh.write("50.203 (540)\n" * 119)
            self.assertTrue(page_check.csv_complete(p, check)[0])        # within the slack
            with open(p, "w") as fh:
                fh.write("50.203 (540)\n" * 80)
            ok, found, expected = page_check.csv_complete(p, check)
            self.assertFalse(ok)
            self.assertEqual((found, expected), ({"areas": 80}, {"areas": 120}))

    def test_timeout_grows_with_pages(self):
        self.assertEqual(convert.tabula_timeout(10), 90)
        self.assertEqual(convert.tabula_timeout(200), 400)
        self.assertEqual(convert.tabula_timeout(5000), 900)


class PageCheckTests(unittest.TestCase):
    def test_samples(self):
        for row in expected_rows():
            with self.subTest(file=row["file"]):
                check = page_check.check_pdf(os.path.join(FIXTURES, row["file"]))
                self.assertEqual(text_summary(check), row["text"])


@unittest.skipUnless(HAVE_JAVA, "java is not installed, so Tabula cannot run")
class LadderTests(unittest.TestCase):
    def test_samples(self):
        with tempfile.TemporaryDirectory() as d:
            for row in expected_rows():
                with self.subTest(file=row["file"], why=row["why"]):
                    out = os.path.join(d, os.path.splitext(row["file"])[0] + ".csv")
                    rec = convert.convert_pdf(os.path.join(FIXTURES, row["file"]), out)
                    self.assertEqual(rec["status"], row["status"], rec["note"])
                    self.assertEqual(rec["method"], row["method"], rec["note"])
                    self.assertEqual(os.path.exists(out), rec["status"] != convert.FAILED)
                    if row["min_rows"]:
                        with open(out, encoding="utf-8") as fh:
                            self.assertGreaterEqual(sum(1 for _ in fh), int(row["min_rows"]))
                    # no work files left beside the CSV
                    self.assertEqual([f for f in os.listdir(d) if ".work" in f], [])

    def test_old_behaviour_switch(self):
        row = next(r for r in expected_rows() if r["method"] == "tabula")
        os.environ["HKRE_CONVERT_FALLBACK"] = "0"
        try:
            with tempfile.TemporaryDirectory() as d:
                rec = convert.convert_pdf(os.path.join(FIXTURES, row["file"]), os.path.join(d, "x.csv"))
                self.assertEqual((rec["status"], rec["method"], rec["note"]), ("ok", "tabula", "checks off"))
        finally:
            del os.environ["HKRE_CONVERT_FALLBACK"]


def report():
    """Print what every sample does here: for a first look on a new machine."""
    with tempfile.TemporaryDirectory() as d:
        print("file,why,text,status,method,seconds,expected,found,rows_kept,rows_rejected,note")
        for row in expected_rows():
            pdf = os.path.join(FIXTURES, row["file"])
            check = page_check.check_pdf(pdf)
            rec = convert.convert_pdf(pdf, os.path.join(d, row["file"] + ".csv"))
            print(",".join(str(x).replace(",", ";") for x in (
                row["file"], row["why"], text_summary(check), rec["status"], rec["method"],
                rec["seconds"], rec["expected"], rec["found"], rec["rows_kept"],
                rec["rows_rejected"], rec["note"])))


if __name__ == "__main__":
    if "--report" in sys.argv:
        report()
    else:
        unittest.main()

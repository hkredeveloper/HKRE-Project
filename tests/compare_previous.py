"""
Compare today's conversion with CSVs the weekly job made earlier.

tests/previous_csvs.csv lists files whose CSV came out different when they were
converted on a Mac, with the checksum of the CSV the weekly job had made on
GitHub. This script downloads each PDF from SRPE, converts it here, and says
whether the CSV is the same as before. Run it on GitHub (Conversion check
workflow) to tell machine differences from changes in the code.

    python tests/compare_previous.py
"""
import csv
import hashlib
import os
import sys
import tempfile
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.converters import convert  # noqa: E402

BASE = "https://www.srpe.gov.hk"
HEADERS = {
    "Referer": f"{BASE}/opip/selected_dev_all_development",
    "Origin": BASE,
    "User-Agent": "Mozilla/5.0",
}


def session_token(dev_id):
    r = requests.post(f"{BASE}/api/SrpeWebService/Map/getMapDevResultById",
                      json={"devId": dev_id}, headers=HEADERS, timeout=60)
    r.raise_for_status()
    return r.json()["resultData"]["uniqueSessionId"]


def download(row, path):
    name = row["file"].replace(".PDF", ".pdf")
    url = (f"{BASE}/api/SrpeWebService/download/all_development_map/{row['kind']}/"
           f"{session_token(row['dev_id'])}/{row['file_id']}/{name}/en?devId={row['dev_id']}")
    r = requests.get(url, headers=HEADERS, timeout=120)
    r.raise_for_status()
    if not r.content.startswith(b"%PDF"):
        raise ValueError("the download is not a PDF")
    with open(path, "wb") as fh:
        fh.write(r.content)


def main():
    with open(os.path.join(ROOT, "tests", "previous_csvs.csv"), encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    print("file,result,status,method,lines_before,lines_now,expected,found,seconds,note")
    with tempfile.TemporaryDirectory() as d:
        for row in rows:
            pdf, out = os.path.join(d, row["file"]), os.path.join(d, row["file"] + ".csv")
            try:
                download(row, pdf)
            except Exception as exc:
                print(f"{row['file']},not downloaded,,,,,,,,{type(exc).__name__}", flush=True)
                continue
            rec = convert.convert_pdf(pdf, out)
            data = b""
            if os.path.exists(out):
                with open(out, "rb") as fh:
                    data = fh.read().replace(b"\r\n", b"\n")
            same = hashlib.sha256(data).hexdigest() == row["sha256"]
            print(",".join(str(x).replace(",", ";").replace("\n", " ") for x in (
                row["file"], "same" if same else "different", rec["status"], rec["method"],
                row["lines"], len(data.splitlines()), rec["expected"], rec["found"],
                rec["seconds"], rec["note"][:90])), flush=True)
            time.sleep(1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
One-off local backfill of SRPE Sales Arrangement (SA) files.

Run from the project root, on your own machine (not GitHub Actions):

    python scripts/backfill_sales_arrangements.py --dry-run       # count only, writes nothing
    python scripts/backfill_sales_arrangements.py --limit-devs 3  # small trial
    python scripts/backfill_sales_arrangements.py                 # full backfill

What it does, per development (t18m and non-t18m listings, de-duplicated):
  * reads the SA file list from SRPE's Map API,
  * skips SA files whose file id is already in the "sales arrangements" tab
    of the devm spreadsheet (the tab is created if missing),
  * downloads the rest, uploads them to Drive under
    "<PARENT_FOLDER_ID>/Sales Arrangements Backfill - <date>/Sales Arrangements/<development>/",
  * appends one row per file to the tab.

It is safe to stop and re-run: anything already in the tab is skipped. There is
no per-run file cap here (unlike the weekly job). The Google Docs run log is off
by default to stay under the Docs write quota; progress prints to the console.
"""

import argparse
import os
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="count new SA files only; no download, upload or sheet write")
    ap.add_argument("--limit-devs", type=int, default=0, help="only process the first N developments (0 = all)")
    ap.add_argument("--start", type=int, default=1, help="1-based development index to start from")
    ap.add_argument("--keep-local", action="store_true", help="keep PDFs under data/<version>/sales arrangements/")
    ap.add_argument("--sleep", type=float, default=2.0, help="seconds between downloads (default 2)")
    ap.add_argument("--dev-ids", default="", help="comma-separated devIds to process instead of the listings (ignores --start/--limit-devs)")
    ap.add_argument("--max-files", type=int, default=0, help="stop after collecting this many files (0 = no cap)")
    ap.add_argument("--max-minutes", type=float, default=0, help="stop starting new files after this many minutes (0 = no limit)")
    ap.add_argument("--docs-log", action="store_true", help="also write progress to the Google Docs run log")
    args = ap.parse_args()

    if not args.docs_log:
        os.environ["HKRE_SKIP_DOCS_LOG"] = "1"

    from config import PARENT_FOLDER_ID
    from src.google_services import create_drive_folder, initialize_google_services
    from src.scraping.diagnostics import configure_scraper_logging
    from src.scraping.sales_arrangements import SalesArrangementCollector
    from src.scraping.srpe_api import build_devm_and_pdfs, list_dev_ids

    configure_scraper_logging()
    spreadsheet, docs, drive_service = initialize_google_services()

    # Development ids from both listings, t18m first; keep the first version seen.
    dev_versions = []
    seen = set()
    for version in ("t18m", "non-t18m"):
        for did in list_dev_ids(version=version):
            if did not in seen:
                seen.add(did)
                dev_versions.append((did, version))
    total = len(dev_versions)
    print(f"{total} developments in SRPE listings")

    if args.dev_ids:
        wanted = [d.strip() for d in args.dev_ids.split(",") if d.strip()]
        vmap = dict(dev_versions)
        dev_versions = [(d, vmap.get(d, "non-t18m")) for d in wanted]
        total = len(dev_versions)
        args.start, args.limit_devs = 1, 0
        print(f"Processing {total} given devIds: {', '.join(wanted)}")

    collector = SalesArrangementCollector(
        spreadsheet,
        drive_service,
        docs=docs,
        max_files=(args.max_files or None),
        keep_local=args.keep_local,
        dry_run=args.dry_run,
        download_sleep=args.sleep,
        deadline=(time.time() + args.max_minutes * 60 if args.max_minutes else None),
    )
    print(f"{len(collector.known_ids)} SA files already in the sheet tab")

    # The backfill Drive folder is created only when the first file is about to be saved.
    backfill_folder_id = None

    end = total if not args.limit_devs else min(total, args.start - 1 + args.limit_devs)
    t0 = time.time()
    failed_devs = []
    for idx in range(args.start, end + 1):
        if args.max_files and collector.downloaded >= args.max_files:
            print(f"Stopping: reached --max-files {args.max_files} before devId index {idx}/{total}")
            break
        if collector.deadline and time.time() >= collector.deadline:
            print(f"Stopping: reached --max-minutes {args.max_minutes} before devId index {idx}/{total}")
            break
        dev_id, version = dev_versions[idx - 1]
        try:
            devm, pdfs = build_devm_and_pdfs(dev_id)
        except Exception as exc:
            print(f"[{idx}/{total}] devId {dev_id}: API failed ({exc}); skipping")
            failed_devs.append(dev_id)
            time.sleep(5)
            continue
        sa_files = pdfs.get("sales_arrangements") or []
        name = " ".join(str(devm.get("name") or "").split())
        n_new = len(collector.new_files(sa_files))
        if n_new and not args.dry_run and backfill_folder_id is None:
            backfill_folder_id = create_drive_folder(
                f"Sales Arrangements Backfill - {datetime.now().strftime('%Y-%m-%d')}",
                parent_id=PARENT_FOLDER_ID,
            )
        collector.set_run_context(version, backfill_folder_id)
        try:
            got = collector.collect(dev_id, devm, sa_files) if n_new else 0
        except Exception as exc:
            print(f"[{idx}/{total}] devId {dev_id} {name}: SA collection failed ({exc})")
            failed_devs.append(dev_id)
            continue
        print(
            f"[{idx}/{total}] devId {dev_id} {name}: {len(sa_files)} SA, {n_new} new, "
            f"{got} {'counted' if args.dry_run else 'collected'} "
            f"(total {collector.downloaded}, {(time.time() - t0) / 60:.1f} min)"
        )

    print(
        f"\nDone. {collector.downloaded} SA files {'would be collected' if args.dry_run else 'collected'}, "
        f"{collector.failed} file failures, {len(failed_devs)} development failures."
    )
    elapsed_min = (time.time() - t0) / 60
    rate = collector.downloaded / elapsed_min if elapsed_min > 0 else 0.0
    print(f"Elapsed {elapsed_min:.1f} min, {rate:.1f} files/min")
    if failed_devs:
        print("Re-run to retry; failed devIds: " + ", ".join(failed_devs))


if __name__ == "__main__":
    main()

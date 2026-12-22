#!/usr/bin/env python3
"""
Parse extracted Sales Arrangement text into sa_files.csv / sa_units.csv, and
optionally one CSV per PDF. The parser itself lives in
src/converters/sales_arrangement_parser.py and is shared with the weekly job.

  python scripts/parse_sales_arrangements.py --text-dir <dir> --out <dir> [--per-pdf-dir <dir>]
"""
import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Loaded by path so this script needs neither pandas nor the Google libraries.
_spec = importlib.util.spec_from_file_location(
    "sales_arrangement_parser", os.path.join(ROOT, "src", "converters", "sales_arrangement_parser.py"))
parser = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(parser)

if __name__ == "__main__":
    sys.exit(parser.main())

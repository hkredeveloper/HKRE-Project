# HKRE App

Pulls Hong Kong SRPE residential development listings and documents via **SRPE HTTP APIs** (`src/scraping/srpe_api.py`), compares against **devm** sheets, uploads PDFs to Google Drive, and converts PO/PR/RT PDFs to CSV (Tabula-Java).

## Features

- Automated collection of metadata and PDF links (**t18m** and **non-t18m**) via SRPE HTTP APIs
- Compares scraped data to existing rows in the **devm** sheet; only downloads PDFs when content (SB, RT, PO) has changed
- Granular PDF downloads: e.g. only the specific Price Order or Sales Brochure file that changed, not the whole category
- Register of Transactions (RT): special handling for legacy (no RT in DB) vs. stored RT; RT downloads piggyback when PO or SB changes
- PDF upload to Google Drive and PDF→CSV conversion (Tabula-Java) for PO/PR/RT files
- New/updated rows inserted into **devm t18m** or **devm non-t18m**; text wrap applied to note columns

## Project Structure

```
HKRE App/
├── config/              # Configuration (settings.py, credentials)
├── src/
│   ├── main.py          # Entry point, run loop
│   ├── scraping/        # SRPE HTTP API (`srpe_api`), property_processing, file_download
│   ├── google_services/ # Sheets, Drive, Docs, auth
│   └── converters/      # PDF to CSV (Tabula wrapper)
├── data/                # Local download dirs (t18m / non-t18m)
├── main.py              # Convenience launcher (runs src/main.py)
└── requirements.txt
```

## Quick Start

1. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

2. **Prerequisites**
   - **Python 3.9+**
   - **Java** (for Tabula-Java PDF→CSV)
   - Google API credentials: place `credentials.json` in `config/` (or adjust `CREDENTIALS_FILE` in `settings.py`). Optional: `.env` for `PARENT_FOLDER_ID` and other overrides.

3. **Run**
   From project root:
   ```bash
   python main.py
   ```
   Or:
   ```bash
   python src/main.py
   ```

## Configuration

- `config/settings.py` — SRPE API endpoints/referers, data dirs, credentials path, `PARENT_FOLDER_ID`.
- Environment: `.env` is loaded automatically when present (`python-dotenv`).
- **`HKRE_SKIP_METADATA_SHEET_INSERT`:** omit or set **`1`** to skip spreadsheet prepends when only metadata/note/date columns drift; set **`0`** if you still want those cells refreshed (prepend at row 2).
- **GitHub Actions:** workflow uses **`HKRE_USE_OAUTH_FOR_SHEETS=1`** (OAuth for Sheets+Docs+Drive). Set secrets **`GOOGLE_TOKEN_JSON_B64`** and **`GOOGLE_OAUTH_JSON`** (see YAML header). Locally, using **`GOOGLE_CREDS_JSON`** without that flag requires **sharing the devm Sheet** with the service account or Google returns **403**.

## Requirements (requirements.txt)

- **Data:** pandas, numpy  
- **Google:** google-api-python-client, google-auth*, gspread  
- **Other:** requests, python-dotenv  

Java is required separately for Tabula-based PDF conversion.

## PDF to CSV conversion (price lists and registers)

Each new price list (`…PO.PDF`, `…PR.PDF`) and register of transactions (`…RT.PDF`) is converted to a CSV in `Prices` / `Transactions` by `src/converters/convert.py`. It tries the steps below in order and stops at the first whose CSV holds what the PDF's text holds:

1. **`tabula`**: Tabula as before (stream mode, table guessing on), with a time limit of 90 seconds or 2 seconds per page, at most 15 minutes. A file that converts here gets the same CSV as before.
2. **`reader_text`** (price lists only): a reader that takes the words and their positions straight from the PDF (`src/converters/price_list_reader.py`). Its CSV has a different layout: one line per unit (description, area, price, unit rate), each checked arithmetically; a unit with a price history gets one line per price, oldest first, with the area on the first only. Its CSV is accepted when at most 5% of the rows (or one row) fail the checks and every price has a unit.
3. **`tabula_noguess`**: Tabula with the table-guessing step off. That step is what crashes or runs for minutes on some PDFs. Registers go straight to this step.
4. **`text_tables`** (registers only, up to 200 pages): PyMuPDF's table finder, a raw grid like Tabula's.

Two checks decide (`src/converters/page_check.py`): a page check before conversion (does each page have readable text?) and a completeness check after it (does the CSV hold the PDF's area figures, or for a register the prices before its remarks?).

- Every converted PDF gets a row in **`conversion_log.csv`**, uploaded to the run folder: status (`ok`, `needs_ocr`, `review`, `failed`), method, pages by class, figures expected and found, and a note. Anything that is not a plain `tabula` / `ok` is also written to the run log.
- **OCR for price lists (`reader_ocr`)**: pages with no readable text (scans, or a scrambled text layer) are read with Tesseract by the same reader, the other pages from their text, into one CSV in the reader's layout. Prices and areas are checked arithmetically as for text. Nothing can check a floor, unit or tower that way, so an OCR row is written only when two independent reads of them agree (the whole page, and each cell again by itself); the rest go to the rejects, and the file is marked `review` when more than 5% of its rows are rejected. In an OCR-read header the current price list number is the one printed in the page footers, given to the revision dated as the file is named; if that cannot be done it is left blank and the file is marked `review`. Limits: 80 OCR pages per file (`HKRE_OCR_MAX_PAGES`), 120 seconds per Tesseract call (`HKRE_OCR_PAGE_TIMEOUT`), 45 minutes of OCR per run (`HKRE_OCR_BUDGET_MIN`). `HKRE_OCR=0` turns it off. The workflow installs `tesseract-ocr`.
- **OCR for registers (`register_ocr`)**: a register with no readable page at all is read with Tesseract (`src/converters/register_reader.py`): the page is turned upright, the table rules give the rows and columns, and each cell is read by two different recognisers, Tesseract's newer one (five reads) and its older one (four reads), with only the characters its column can hold. Nothing in a register row can be checked by arithmetic, and one recogniser can be wrong the same way in every read, so a value is written only when the two agree on it, and a row only when that holds for each of its dates, price, block, floor and unit; the older recogniser needs the full `eng.traineddata` of the tesseract-ocr project in the folder named by `HKRE_TESSDATA_LEGACY` (the workflows download it), and without it no register is read; the others are left out and counted in `rows_rejected`. Columns (F), (G) and (H) (price revisions, terms of payment, related party) are left empty, and the CSV has no heading rows. Such a file is never `ok`: `needs_ocr` when rows were left out, `review` otherwise. **This is the weak one of the three OCR steps** (the price list and sales arrangement OCR are not affected): tested in December 2026 on the fully scanned registers of four developments, it wrote 7 of the 15 rows of the one clean scan, all correct, and no row from the poorer scans, the registers of houses or a register without lines between rows. These are 200 dpi fax scans that Tesseract cannot read reliably, so expect a scanned register to come out as `needs_ocr` with few or no rows and to need entering by hand. As of 29 December 2026 no fully scanned register has come up in a weekly run, so this step has only been tried on the test files; when one does, check its row in `conversion_log.csv` against the PDF. A register with some readable pages is not read by OCR.
- `needs_ocr` means some pages have no readable text and were not read in full: a register with scanned pages, or a price list over a limit. Such pages or rows are missing from the CSV, and a scanned register in which no row can be confirmed gets no CSV.
- `HKRE_CONVERT_FALLBACK=0` restores the old behaviour (Tabula once, no limit, no checks). `HKRE_TABULA_TIMEOUT`, `HKRE_TABULA_TIMEOUT_PER_PAGE` and `HKRE_TABULA_TIMEOUT_MAX` set the time limit.
- Tests: `python -m unittest discover -s tests -v` converts the sample PDFs in `tests/fixtures/` (public SRPE documents, mostly ones that used to fail). `python tests/test_conversion.py --report` prints what each sample does on the current machine. The **Conversion check** workflow runs both on GitHub, by hand, with no credentials.

## Sales Arrangements

The weekly run also collects SRPE **Sales Arrangement** PDFs (`src/scraping/sales_arrangements.py`).

- Tracked in the **`sales arrangements`** tab of the devm spreadsheet: a long table, one row per SA file (dev_id, version, development name, phase, sa_file_id, file name, date of printing, submission time, size, Drive link, collected date). The tab is created automatically on first use.
- A file is new when its SRPE `sa_file_id` is not yet in that tab. This is separate from the devm SB/RT/PO comparison, which is unchanged.
- New PDFs are uploaded to the development's own folder in the run folder, `<run folder>/<development>/`, the same folder that holds its new price lists and registers. (The one-off backfill below keeps its own layout, `Sales Arrangements/<development> [devId]/` for PDFs and `Sales Arrangements CSV/` for CSVs.) This layout started with the run of 24 December 2026. Run folders dated before that keep the earlier one, the same as the backfill's, and were not rearranged.
- Each new PDF is also parsed into `<code>SA.csv` and uploaded to `<run folder>/Sales Arrangements/` (flat, next to `Prices` and `Transactions`): one row per unit offered, with the SA number, sale dates, sale method and date of issue repeated; a notice with no units gets a single row. SA files are forms, so they are read with PyMuPDF (`src/converters/sales_arrangement_parser.py`), not Tabula. Pages without a text layer are read by OCR (next bullet). A conversion failure is logged and never stops the collection. `HKRE_SA_CONVERT=0` turns conversion off.
- **OCR for sales arrangements**: pages of a notice with no text layer (fewer than 50 characters) are read with Tesseract in English and Traditional Chinese and parsed like any other text. The table rules are found in the page image and each cell is read by itself, so the text comes in the order a text layer gives it. Lists of unit codes are read a second time at a higher resolution, and a code that the two reads do not give alike is replaced by `OCR-UNREAD`: it becomes a row with `parse_ok` 0 and no floor or flat, never a guessed unit. The last column, `text_method`, says `text`, `ocr` or `needs_ocr` (pages without text that were not read: OCR off, Tesseract or its Chinese data missing, or more than `HKRE_SA_OCR_MAX_PAGES`, default 20, such pages). In a test on one 20-page notice turned into images, 195 of its 220 units came out as from its text, 23 were marked unread and none was wrong; `units_match` was 0, as it should be for an incomplete list. No real scanned notice has been tested.
- `HKRE_COLLECT_SALES_ARRANGEMENTS=0` turns it off; `HKRE_SA_MAX_FILES_PER_RUN` caps downloads per run (default 500, `0` = no cap).

**One-off backfill (run locally, not in GitHub Actions):**
```bash
python scripts/backfill_sales_arrangements.py --dry-run        # count only, writes nothing
python scripts/backfill_sales_arrangements.py --limit-devs 3   # small trial
python scripts/backfill_sales_arrangements.py --dev-ids 8708,10945   # only these devIds
python scripts/backfill_sales_arrangements.py                  # full backfill (~16k files)
```
Safe to stop and re-run: files already in the tab are skipped. Add `--keep-local` to keep PDF copies under `data/<version>/sales arrangements/`.

## Notes for Future RAs:

### If Github Action Fails:
- Check the API keys, they might have expired. 
### If Github Action did not run: 
- Check if Github Action has been disabled. Github Actions automatically disables after 60 days of inactivity. 

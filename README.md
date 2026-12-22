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

## Sales Arrangements

The weekly run also collects SRPE **Sales Arrangement** PDFs (`src/scraping/sales_arrangements.py`).

- Tracked in the **`sales arrangements`** tab of the devm spreadsheet: a long table, one row per SA file (dev_id, version, development name, phase, sa_file_id, file name, date of printing, submission time, size, Drive link, collected date). The tab is created automatically on first use.
- A file is new when its SRPE `sa_file_id` is not yet in that tab. This is separate from the devm SB/RT/PO comparison, which is unchanged.
- New files are uploaded to Drive under `<run folder>/Sales Arrangements/<development> [devId]/`.
- Each new PDF is also parsed into `<code>SA.csv` and uploaded to `<run folder>/Sales Arrangements CSV/` (next to `Prices` and `Transactions`): one row per unit offered, with the SA number, sale dates, sale method and date of issue repeated; a notice with no units gets a single row. SA files are forms, so they are read with PyMuPDF (`src/converters/sales_arrangement_parser.py`), not Tabula. No OCR is done in the weekly job, so a scanned PDF yields a mostly empty CSV. A conversion failure is logged and never stops the collection. `HKRE_SA_CONVERT=0` turns conversion off.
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

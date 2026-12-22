"""
Tables from a PDF's text layer with PyMuPDF, without Tabula.

Fallback for registers of transactions that Tabula cannot open (fonts or
character maps its PDF library does not know). Writes a raw grid, one CSV row
per table row, much like Tabula's own output; nothing is interpreted.

The table finder costs about a second per page, so long files are refused
(MAX_PAGES) rather than left to run for many minutes.
"""
import csv

MAX_PAGES = 200


class TooManyPages(Exception):
    pass


def tables_to_csv(pdf_path, csv_path, max_pages=MAX_PAGES):
    """
    Write every table PyMuPDF finds in the PDF to csv_path.

    Returns {"pages": n, "tables": n, "rows": n}. Raises TooManyPages when the
    PDF has more than max_pages pages. No file is written when no row is found.
    """
    import fitz

    rows = []
    n_tables = 0
    with fitz.open(pdf_path) as doc:
        n_pages = len(doc)
        if max_pages and n_pages > max_pages:
            raise TooManyPages(f"{n_pages} pages (limit {max_pages})")
        for page in doc:
            for table in page.find_tables().tables:
                n_tables += 1
                for row in table.extract():
                    cells = [" ".join((c or "").split()) for c in row]
                    if any(cells):
                        rows.append(cells)
    if rows:
        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows(rows)
    return {"pages": n_pages, "tables": n_tables, "rows": len(rows)}

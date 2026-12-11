"""
Google Docs Operations Module
Handles logging operations in Google Docs
"""

import logging
import os
import random
import ssl
import time
from datetime import datetime

from googleapiclient.errors import HttpError

from config import LOG_DOC_ID, LOG_DOC_CHAR_THRESHOLD

_log = logging.getLogger(__name__)

# Google Docs quotas are strict (often ~60 write requests/min per user). Each update_log
# issues documents.get + batchUpdate; scraping can exceed that burst without throttling/retry.

_LAST_WRITE_MONO = [0.0]


def _docs_write_delay_sec() -> float:
    raw = os.getenv("HKRE_DOCS_WRITE_DELAY_SEC")
    if raw is not None and str(raw).strip() != "":
        return max(0.0, float(raw))
    # In CI bursts are continuous; pace writes below the default Docs write quota (~60/min).
    if os.getenv("GITHUB_ACTIONS", "").strip():
        return 1.1
    return 0.0


def _throttle_writes():
    delay = _docs_write_delay_sec()
    if delay <= 0:
        return
    now = time.monotonic()
    wait = delay - (now - _LAST_WRITE_MONO[0])
    if wait > 0:
        time.sleep(wait)


def get_doc_char_count(docs, doc_id=None):
    """
    Get the total character count of a Google Doc.
    
    Args:
        docs: Google Docs API service object
        doc_id: Document ID (defaults to LOG_DOC_ID from config)
    
    Returns:
        Total character count of the document text content
    """
    if doc_id is None:
        doc_id = LOG_DOC_ID
    
    try:
        document = docs.documents().get(documentId=doc_id).execute()
        body = document.get("body", {}) or {}
        content = body.get("content", []) or []
        
        total_chars = 0
        for element in content:
            if "paragraph" in element:
                paragraph = element["paragraph"]
                for elem in paragraph.get("elements", []):
                    text_run = elem.get("textRun", {})
                    content_text = text_run.get("content", "")
                    total_chars += len(content_text)
        
        return total_chars
    except Exception as e:
        _log.error("Failed to get document character count: %s", e)
        return 0


def create_new_log_doc(drive_service, parent_folder_id=None):
    """
    Create a new Google Doc for logging.
    
    Args:
        drive_service: Google Drive API service object
        parent_folder_id: Optional parent folder ID
    
    Returns:
        New document ID
    """
    try:
        doc_name = f"HKRE Scrape Log - {datetime.now().strftime('%Y-%m-%d %H:%M')}"
        body = {
            "name": doc_name,
            "mimeType": "application/vnd.google-apps.document"
        }
        if parent_folder_id:
            body["parents"] = [parent_folder_id]
        
        new_doc = drive_service.files().create(
            body=body,
            fields="id"
        ).execute()
        
        new_doc_id = new_doc["id"]
        _log.info("Created new log document: %s (ID: %s)", doc_name, new_doc_id)
        return new_doc_id
    except Exception as e:
        _log.error("Failed to create new log document: %s", e)
        raise


def update_log(docs, text, doc_id=None):
    """
    Append text to the Google Docs log document.

    Env:
      HKRE_SKIP_DOCS_LOG=1 — disable Doc writes (scrapes keep running).
      HKRE_DOCS_WRITE_DELAY_SEC — seconds between Doc writes (default 1.1 in GitHub Actions, else 0).
    """
    if os.getenv("HKRE_SKIP_DOCS_LOG", "").strip().lower() in ("1", "true", "yes"):
        return

    if doc_id is None:
        doc_id = LOG_DOC_ID

    backoff = float(os.getenv("HKRE_DOCS_429_RETRY_BASE_SEC", "4"))

    # Retry transient 429 RESOURCE_EXHAUSTED from Docs write quota.
    for attempt in range(12):
        try:
            _throttle_writes()

            document = docs.documents().get(documentId=doc_id).execute()
            body = document.get("body", {}) or {}
            content = body.get("content", []) or []

            end_index = None
            if content:
                last_element = content[-1]
                end_index = last_element.get("endIndex", 1)

            if end_index is None:
                end_index = 2

            requests_payload = [
                {
                    "insertText": {
                        "location": {"index": end_index - 1},
                        "text": f"{text}",
                    }
                }
            ]

            result = docs.documents().batchUpdate(
                documentId=doc_id, body={"requests": requests_payload}
            ).execute()

            _LAST_WRITE_MONO[0] = time.monotonic()
            return result

        except HttpError as e:
            if e.resp is not None and e.resp.status == 429 and attempt < 11:
                ra = getattr(e.resp, "get", lambda k, d=None: d)("retry-after", None)
                try:
                    wait = float(ra) + random.uniform(0.25, 1.25)
                except (TypeError, ValueError):
                    wait = backoff * (2**attempt) + random.uniform(0.5, 2.5)
                time.sleep(min(wait, 120))
                continue
            raise

        except (ssl.SSLError, TimeoutError, ConnectionError, BrokenPipeError) as e:
            # Never let flaky TLS/network to Google (incl. token refresh) kill long scrapes.
            if attempt < 11:
                wait = backoff * (2**attempt) + random.uniform(0.5, 2.5)
                _log.warning(
                    "update_log: transient TLS/network (%s: %s), retry %s/12 after %.1fs",
                    type(e).__name__,
                    e,
                    attempt + 1,
                    wait,
                )
                time.sleep(min(wait, 120))
                continue
            _log.error("update_log: gave up after TLS/network errors", exc_info=True)
            return None

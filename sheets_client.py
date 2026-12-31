"""Google Sheets API v4 tracker for Job Finder MY.

Manages two tabs inside a single Google Spreadsheet:
  - `Kerja Bagus` : High-scoring jobs ready to view on phone or PC.
  - `Seen`        : All previously processed jobs (used for deduplication).

Authenticates using a Google Cloud Service Account JSON passed via raw JSON,
base64-encoded JSON, or a local file path.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from pathlib import Path
from typing import Any

from db import normalize_job_url

logger = logging.getLogger(__name__)

SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

GOOD_JOBS_TAB = "Kerja Bagus"
SEEN_TAB = "Seen"

GOOD_JOBS_HEADERS = [
    "Tarikh",
    "Skor",
    "Status",
    "Jawatan",
    "Syarikat",
    "Lokasi",
    "Jadual",
    "Email HR",
    "Sumber Email HR",
    "Ringkasan AI",
    "Link Iklan",
    "Portal",
    "DedupKey",
]

SEEN_HEADERS = [
    "Tarikh",
    "Status",
    "Skor",
    "Jawatan",
    "Syarikat",
    "Link",
    "NormalizedURL",
    "DedupKey",
    "Sebab",
]


def _load_service_account_info(raw_value: str) -> dict[str, Any]:
    """Parse a Service Account credential from raw JSON, base64 JSON, or file path."""
    cleaned = (raw_value or "").strip()
    if not cleaned:
        raise ValueError(
            "GOOGLE_SERVICE_ACCOUNT_JSON is empty. Provide raw JSON, base64 JSON, "
            "or a path to a service account JSON file."
        )

    # 1. Raw JSON object
    if cleaned.startswith("{"):
        try:
            data = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in GOOGLE_SERVICE_ACCOUNT_JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON must decode to a JSON object.")
        return data

    # 2. Filesystem path to JSON file
    try:
        candidate = Path(cleaned)
        if candidate.is_file():
            data = json.loads(candidate.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Service account file must contain a JSON object: {candidate}")
            return data
    except OSError:
        # Not a valid local path (for example, a long base64 string on Windows).
        pass
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON inside service account file: {exc}") from exc

    # 3. Base64-encoded JSON object
    try:
        decoded = base64.b64decode(cleaned, validate=True).decode("utf-8")
        data = json.loads(decoded)
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            "GOOGLE_SERVICE_ACCOUNT_JSON could not be parsed as raw JSON, "
            f"file path, or base64-encoded JSON: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise ValueError("Decoded GOOGLE_SERVICE_ACCOUNT_JSON must be a JSON object.")
    return data


def _build_sheets_service(service_account_json: str) -> Any:
    """Build a Google Sheets v4 API client using Service Account credentials."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    info = _load_service_account_info(service_account_json)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=SHEETS_SCOPES
    )
    return build("sheets", "v4", credentials=creds, cache_discovery=False)


class GoogleSheetsTracker:
    """Reads and writes job tracking rows to a Google Sheet."""

    def __init__(
        self,
        sheet_id: str,
        service_account_json: str,
        service: Any | None = None,
    ) -> None:
        cleaned_id = (sheet_id or "").strip()
        if not cleaned_id:
            raise ValueError(
                "GOOGLE_SHEET_ID is not set. Add GOOGLE_SHEET_ID to your .env or GitHub Secrets."
            )
        self.sheet_id = cleaned_id
        self._service = (
            service if service is not None else _build_sheets_service(service_account_json)
        )

    def ensure_tabs(self) -> None:
        """Create missing `Kerja Bagus` / `Seen` tabs and initialize empty header rows."""
        meta = (
            self._service.spreadsheets()
            .get(spreadsheetId=self.sheet_id, fields="sheets.properties.title")
            .execute()
        )
        existing_titles = {
            str(sheet.get("properties", {}).get("title", ""))
            for sheet in meta.get("sheets", [])
        }

        add_requests: list[dict[str, Any]] = []
        for title in (GOOD_JOBS_TAB, SEEN_TAB):
            if title not in existing_titles:
                add_requests.append({"addSheet": {"properties": {"title": title}}})

        if add_requests:
            self._service.spreadsheets().batchUpdate(
                spreadsheetId=self.sheet_id,
                body={"requests": add_requests},
            ).execute()
            logger.info("[SHEETS] Created missing tab(s): %d", len(add_requests))

        for title, headers, last_col in (
            (GOOD_JOBS_TAB, GOOD_JOBS_HEADERS, "M"),
            (SEEN_TAB, SEEN_HEADERS, "I"),
        ):
            header_range = f"'{title}'!A1:{last_col}1"
            existing = (
                self._service.spreadsheets()
                .values()
                .get(spreadsheetId=self.sheet_id, range=header_range)
                .execute()
            )
            values = existing.get("values", [])
            if not values or not any(str(cell).strip() for cell in values[0]):
                self._service.spreadsheets().values().update(
                    spreadsheetId=self.sheet_id,
                    range=header_range,
                    valueInputOption="RAW",
                    body={"values": [headers]},
                ).execute()
                logger.info("[SHEETS] Wrote header row for tab '%s'.", title)

    def load_seen_keys(self) -> tuple[set[str], set[str]]:
        """Return `(seen_normalized_urls, seen_company_title_hashes)` from both tabs."""
        seen_urls: set[str] = set()
        seen_hashes: set[str] = set()

        good_resp = (
            self._service.spreadsheets()
            .values()
            .get(spreadsheetId=self.sheet_id, range=f"'{GOOD_JOBS_TAB}'!K2:M")
            .execute()
        )
        for row in good_resp.get("values", []):
            raw_url = str(row[0]).strip() if len(row) > 0 else ""
            dedup_key = str(row[2]).strip() if len(row) > 2 else ""
            if raw_url:
                seen_urls.add(normalize_job_url(raw_url, fallback_hash=dedup_key))
            if dedup_key:
                seen_hashes.add(dedup_key)

        seen_resp = (
            self._service.spreadsheets()
            .values()
            .get(spreadsheetId=self.sheet_id, range=f"'{SEEN_TAB}'!G2:H")
            .execute()
        )
        for row in seen_resp.get("values", []):
            norm_url = str(row[0]).strip() if len(row) > 0 else ""
            dedup_key = str(row[1]).strip() if len(row) > 1 else ""
            if norm_url:
                seen_urls.add(normalize_job_url(norm_url, fallback_hash=dedup_key))
            if dedup_key:
                seen_hashes.add(dedup_key)

        return seen_urls, seen_hashes

    def append_good_jobs(self, rows: list[list[Any]]) -> int:
        """Append high-scoring job rows to the `Kerja Bagus` tab."""
        if not rows:
            return 0
        self._service.spreadsheets().values().append(
            spreadsheetId=self.sheet_id,
            range=f"'{GOOD_JOBS_TAB}'!A:M",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        ).execute()
        return len(rows)

    def append_seen_jobs(self, rows: list[list[Any]]) -> int:
        """Append deduplication history rows to the `Seen` tab."""
        if not rows:
            return 0
        self._service.spreadsheets().values().append(
            spreadsheetId=self.sheet_id,
            range=f"'{SEEN_TAB}'!A:I",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        ).execute()
        return len(rows)

    def load_good_jobs_missing_email(self) -> list[dict[str, Any]]:
        """Return rows in `Kerja Bagus` that have a company name but blank `Email HR`."""
        resp = (
            self._service.spreadsheets()
            .values()
            .get(spreadsheetId=self.sheet_id, range=f"'{GOOD_JOBS_TAB}'!A2:M")
            .execute()
        )
        missing: list[dict[str, Any]] = []
        for offset, row in enumerate(resp.get("values", []), start=2):
            title = str(row[3]).strip() if len(row) > 3 else ""
            company = str(row[4]).strip() if len(row) > 4 else ""
            email = str(row[7]).strip() if len(row) > 7 else ""
            if company and not email:
                missing.append(
                    {
                        "row_number": offset,
                        "title": title,
                        "company": company,
                        "email": email,
                    }
                )
        return missing

    def update_hr_email(self, row_number: int, email: str, source: str) -> None:
        """Update only `Email HR` (H) and `Sumber Email HR` (I) on a specific row."""
        if row_number < 2:
            raise ValueError(f"Invalid sheet row_number: {row_number}")
        self._service.spreadsheets().values().update(
            spreadsheetId=self.sheet_id,
            range=f"'{GOOD_JOBS_TAB}'!H{row_number}:I{row_number}",
            valueInputOption="USER_ENTERED",
            body={"values": [[email.strip(), source.strip()]]},
        ).execute()

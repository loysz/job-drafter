"""Gmail Draft-Only integration using the Gmail API (OAuth2 Desktop flow).

Safety guarantees:
  - Uses ONLY the minimal scope `https://www.googleapis.com/auth/gmail.compose`.
  - Calls ONLY `users().drafts().create(userId="me", body=...)`.
  - No email-transmitting code exists anywhere in this module or project.

Supports both local Desktop usage (`credentials.json` + `token.json` + PDF file)
and headless cloud usage (`GMAIL_TOKEN_JSON` + `RESUME_PDF_B64` + `RESUME_FILENAME`).
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import logging
import sys
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)

# Minimal scope required to create Gmail drafts.
SCOPES = ["https://www.googleapis.com/auth/gmail.compose"]


def _load_token_json_info(raw_value: str) -> dict[str, Any]:
    """Parse OAuth user token JSON from a raw JSON object or base64-encoded JSON."""
    cleaned = (raw_value or "").strip()
    if not cleaned:
        raise ValueError("GMAIL_TOKEN_JSON is empty.")

    if cleaned.startswith("{"):
        data = json.loads(cleaned)
        if not isinstance(data, dict):
            raise ValueError("GMAIL_TOKEN_JSON must decode to a JSON object.")
        return data

    try:
        decoded = base64.b64decode(cleaned, validate=True).decode("utf-8")
        data = json.loads(decoded)
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"GMAIL_TOKEN_JSON could not be parsed as raw or base64 JSON: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise ValueError("Decoded GMAIL_TOKEN_JSON must be a JSON object.")
    return data


def build_mime_message(
    *,
    to_email: str,
    subject: str,
    body: str,
    resume_path: Path | None = None,
    resume_bytes: bytes | None = None,
    resume_filename: str = "Resume.pdf",
) -> EmailMessage:
    """Build a UTF-8 plain-text MIME email with the PDF resume attached."""
    if resume_bytes is not None:
        pdf_bytes = resume_bytes
        attachment_name = Path(resume_filename or "Resume.pdf").name
    elif resume_path is not None:
        if not resume_path.is_file():
            raise FileNotFoundError(f"Resume PDF not found for attachment: {resume_path}")
        pdf_bytes = resume_path.read_bytes()
        attachment_name = resume_path.name
    else:
        raise ValueError("Either resume_path or resume_bytes must be provided.")

    msg = EmailMessage()
    msg["To"] = to_email.strip()
    msg["Subject"] = subject.strip()
    msg.set_content(body.strip(), subtype="plain", charset="utf-8")

    msg.add_attachment(
        pdf_bytes,
        maintype="application",
        subtype="pdf",
        filename=attachment_name,
    )
    return msg


class GmailDrafter:
    """Creates Gmail drafts with the user's PDF resume attached (draft-only)."""

    def __init__(
        self,
        *,
        credentials_path: Path,
        token_path: Path,
        resume_path: Path | None = None,
        token_json_env: str = "",
        resume_pdf_b64: str = "",
        resume_filename: str = "",
        interactive: bool = True,
    ) -> None:
        self.credentials_path = credentials_path
        self.token_path = token_path
        self.resume_path = resume_path
        self.token_json_env = (token_json_env or "").strip()
        self.resume_pdf_b64 = (resume_pdf_b64 or "").strip()
        self.resume_filename = (resume_filename or "").strip()
        self.interactive = interactive
        self._service = None

    def _authenticate(self) -> Credentials:
        """Load OAuth token from env or `token.json`, refreshing or running Desktop flow."""
        creds: Credentials | None = None
        loaded_from_env = False

        if self.token_json_env:
            creds = Credentials.from_authorized_user_info(
                _load_token_json_info(self.token_json_env), SCOPES
            )
            loaded_from_env = True
        elif self.token_path.is_file():
            creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)

        if creds and creds.valid:
            return creds

        if creds and creds.expired and creds.refresh_token:
            try:
                logger.info("[DRAFT] Refreshing expired Gmail OAuth token...")
                creds.refresh(Request())
                if not loaded_from_env:
                    self.token_path.parent.mkdir(parents=True, exist_ok=True)
                    self.token_path.write_text(creds.to_json(), encoding="utf-8")
                return creds
            except RefreshError as exc:
                if not self.interactive:
                    raise RuntimeError(
                        "Gmail OAuth token expired — re-run `python drafter.py --auth-only` "
                        "locally and update the GMAIL_TOKEN_JSON secret."
                    ) from exc
                logger.warning(
                    "[WARN] Gmail token refresh failed (%s); starting fresh OAuth flow.",
                    exc,
                )
                creds = None

        if not creds or not creds.valid:
            if not self.interactive:
                raise RuntimeError("GMAIL_TOKEN_JSON is not configured or invalid.")
            if not self.credentials_path.is_file():
                raise FileNotFoundError(
                    f"Gmail OAuth credentials file not found: {self.credentials_path}. "
                    "Download Desktop App OAuth credentials from Google Cloud Console "
                    "and save as credentials.json."
                )
            logger.info(
                "[DRAFT] Starting Gmail OAuth2 Desktop flow (scope: gmail.compose)..."
            )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(self.credentials_path), SCOPES
            )
            creds = flow.run_local_server(port=0)

        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(creds.to_json(), encoding="utf-8")
        logger.info("[OK] Saved Gmail OAuth token to %s", self.token_path.name)
        return creds

    def _get_service(self):
        if self._service is None:
            creds = self._authenticate()
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def create_draft(self, *, to_email: str, subject: str, body: str) -> str:
        """Create a Gmail Draft (never transmits the email) and return its draft ID."""
        service = self._get_service()
        if self.resume_pdf_b64:
            pdf_bytes = base64.b64decode(self.resume_pdf_b64)
            filename = self.resume_filename or (
                self.resume_path.name if self.resume_path else "Resume.pdf"
            )
            message = build_mime_message(
                to_email=to_email,
                subject=subject,
                body=body,
                resume_bytes=pdf_bytes,
                resume_filename=filename,
            )
        else:
            message = build_mime_message(
                to_email=to_email,
                subject=subject,
                body=body,
                resume_path=self.resume_path,
            )

        raw_encoded = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")

        # DRAFT-ONLY: creates a draft in the user's Gmail Drafts folder.
        created = (
            service.users()
            .drafts()
            .create(userId="me", body={"message": {"raw": raw_encoded}})
            .execute()
        )
        return str(created.get("id", ""))


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-5s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = argparse.ArgumentParser(description="Gmail Draft-Only OAuth helper.")
    parser.add_argument(
        "--auth-only",
        action="store_true",
        help="Run Gmail OAuth Desktop sign-in once and save token.json locally.",
    )
    args = parser.parse_args(argv)
    if not args.auth_only:
        parser.print_help()
        return 0

    from config import load_settings

    settings = load_settings(override=True)
    drafter = GmailDrafter(
        credentials_path=settings.credentials_path,
        token_path=settings.token_path,
        resume_path=settings.resume_path,
        interactive=True,
    )
    drafter._authenticate()
    print(f"[OK] Gmail OAuth token saved locally to: {settings.token_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

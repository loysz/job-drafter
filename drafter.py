"""Gmail Draft-Only integration using the Gmail API (OAuth2 Desktop flow).

Safety guarantees:
  - Uses ONLY the minimal scope `https://www.googleapis.com/auth/gmail.compose`.
  - Calls ONLY `users().drafts().create(userId="me", body=...)`.
  - No email-sending functionality exists anywhere in this module or project.
"""

from __future__ import annotations

import base64
import logging
from email.message import EmailMessage
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)

# Minimal scope required to create Gmail drafts.
SCOPES = ["https://www.googleapis.com/auth/gmail.compose"]


def build_mime_message(
    *,
    to_email: str,
    subject: str,
    body: str,
    resume_path: Path,
) -> EmailMessage:
    """Build a UTF-8 plain-text MIME email with the PDF resume attached."""
    if not resume_path.is_file():
        raise FileNotFoundError(f"Resume PDF not found for attachment: {resume_path}")

    msg = EmailMessage()
    msg["To"] = to_email.strip()
    msg["Subject"] = subject.strip()
    msg.set_content(body.strip(), subtype="plain", charset="utf-8")

    pdf_bytes = resume_path.read_bytes()
    msg.add_attachment(
        pdf_bytes,
        maintype="application",
        subtype="pdf",
        filename=resume_path.name,
    )
    return msg


class GmailDrafter:
    """Creates Gmail drafts with the user's PDF resume attached."""

    def __init__(
        self,
        *,
        credentials_path: Path,
        token_path: Path,
        resume_path: Path,
    ) -> None:
        self.credentials_path = credentials_path
        self.token_path = token_path
        self.resume_path = resume_path
        self._service = None

    def _authenticate(self) -> Credentials:
        """Authenticate via OAuth2 Desktop flow and persist token to `token.json`."""
        creds: Credentials | None = None

        if self.token_path.is_file():
            creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)

        if creds and creds.valid:
            return creds

        if creds and creds.expired and creds.refresh_token:
            try:
                logger.info("[DRAFT] Refreshing expired Gmail OAuth token...")
                creds.refresh(Request())
            except RefreshError as exc:
                logger.warning(
                    "[WARN] Gmail token refresh failed (%s); starting fresh OAuth flow.",
                    exc,
                )
                creds = None

        if not creds or not creds.valid:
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
        draft_id = str(created.get("id", ""))
        return draft_id

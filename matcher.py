"""Resume PDF parser, HR email extractor, and Gemini job evaluator/drafter.

Uses the current `google-genai` SDK (>= 3.8.0) via the Interactions API
(`client.interactions.create`) with structured JSON output backed by Pydantic.

To change the Gemini model:
  - Preferred: set `GEMINI_MODEL=<model>` in your `.env` file.
  - Default in `config.py`: `DEFAULT_GEMINI_MODEL = "gemini-helium"`.
  - Recommended alternatives: `"gemini-3.5-flash-lite"` (fastest/lowest cost),
    `"gemini-4-neon"` (deeper reasoning).
"""

from __future__ import annotations

import logging
import random
import re
import time
from pathlib import Path
from typing import Any, TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field, ValidationError
from pypdf import PdfReader

from config import FALLBACK_GEMINI_MODEL, Settings

logger = logging.getLogger(__name__)

# Regex to find email-like tokens inside job descriptions.
_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15}")

# Non-application local-part tokens (checked both exact and substring where appropriate).
_JUNK_LOCAL_TOKENS = (
    "noreply",
    "no-reply",
    "no_reply",
    "donotreply",
    "do-not-reply",
    "do_not_reply",
    "mailer-daemon",
    "postmaster",
    "privacy",
    "dpo",
    "dataprotection",
    "legal",
    "abuse",
    "security",
    "johndoe",
    "janedoe",
    "yourname",
    "youremail",
    "testuser",
    "sample",
)

# Junk / placeholder / job-board relay domains to exclude.
_JUNK_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "email.com",
        "mail.com",
        "yoursite.com",
        "company.com",
        "test.com",
        "domain.com",
        "yourdomain.com",
        "indeed.com",
        "indeedemail.com",
        "linkedin.com",
        "glassdoor.com",
        "sentry.io",
        "wixpress.com",
    }
)

# File / image extensions that can accidentally match email regex (e.g. icon@2x.png).
_JUNK_TLDS = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "gif",
        "svg",
        "webp",
        "bmp",
        "ico",
        "pdf",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "zip",
        "rar",
        "css",
        "js",
        "json",
        "xml",
        "html",
        "htm",
        "mp4",
        "mp3",
        "woff",
        "woff2",
        "ttf",
    }
)

# Top-priority exact HR/recruitment local-part prefixes.
_TOP_HR_PREFIXES = frozenset({"hr", "career", "careers", "recruit", "talent", "jobs"})

# Secondary HR/recruitment keywords in the local part.
_SECONDARY_HR_KEYWORDS = (
    "hr",
    "career",
    "careers",
    "recruit",
    "recruitment",
    "recruiting",
    "talent",
    "jobs",
    "job",
    "hiring",
    "people",
    "humanresource",
    "humanresources",
    "apply",
)

_SYSTEM_INSTRUCTION = (
    "You are an honest, concise career assistant helping an entry-to-mid level IT "
    "candidate evaluate Malaysian job postings and draft tailored plain-text email "
    "applications. Never fabricate skills, certifications, job titles, or years of "
    "experience that are not explicitly present in the provided resume. Always return "
    "valid JSON matching the required schema."
)

_SCORE_SYSTEM_INSTRUCTION = (
    "You are an honest, concise career assistant helping an entry-to-mid level IT "
    "candidate evaluate Malaysian job postings against their resume. Do NOT draft an "
    "application email. Always return valid JSON matching the required schema."
)

_SchemaT = TypeVar("_SchemaT", bound=BaseModel)


class JobFitScore(BaseModel):
    """Lightweight fit-only evaluation returned by Gemini (no email draft)."""

    score: int = Field(
        ge=1,
        le=10,
        description=(
            "Overall fit score from 1 (poor fit) to 10 (strong fit) considering "
            "technical alignment, experience level, location, and schedule compatibility "
            "with a weekend Master's degree."
        ),
    )
    fit_summary: str = Field(
        description="1-2 concise sentences summarizing fit, strengths, and any gaps."
    )
    schedule_flag: str = Field(
        description=(
            "Short warning describing mandatory weekend shifts, 5.5/6-day workweeks, "
            "24/7 rotational shifts, heavy on-call duties, or 5+ years senior experience "
            "requirements if mentioned; otherwise exactly 'OK'."
        )
    )


class JobEmailDraft(BaseModel):
    """Short, simple English job application email returned by Gemini."""

    email_subject: str = Field(
        description="Short, clear subject line such as 'Application for <Job Title> - <Company>'."
    )
    email_body: str = Field(
        description=(
            "Short, simple English plain-text application email (75-110 words, 3 brief "
            "paragraphs). Friendly, easy to read on a phone, no corporate jargon or Markdown. "
            "Use only genuine skills and experience from the resume, and mention the attached resume."
        )
    )


class JobEvaluation(BaseModel):
    """Structured evaluation and application email draft returned by Gemini."""

    score: int = Field(
        ge=1,
        le=10,
        description=(
            "Overall fit score from 1 (poor fit) to 10 (strong fit) considering "
            "technical alignment, experience level, location, and schedule compatibility "
            "with a weekend Master's degree."
        ),
    )
    fit_summary: str = Field(
        description="1-2 concise sentences summarizing fit, strengths, and any gaps."
    )
    schedule_flag: str = Field(
        description=(
            "Short warning describing mandatory weekend shifts, 5.5/6-day workweeks, "
            "24/7 rotational shifts, heavy on-call duties, or 5+ years senior experience "
            "requirements if mentioned; otherwise exactly 'OK'."
        )
    )
    email_subject: str = Field(
        description="Concise, professional application email subject tailored to the job title and company."
    )
    email_body: str = Field(
        description=(
            "Concise 120-180 word natural plain-text application email in English. "
            "Reference only genuine skills, certifications, projects, and experience "
            "from the candidate's resume, mention the attached resume, and include no "
            "Markdown syntax."
        )
    )


def parse_resume_pdf(pdf_path: Path) -> str:
    """Extract readable plain text from the candidate's PDF resume."""
    if not pdf_path.is_file():
        raise FileNotFoundError(f"Resume PDF not found: {pdf_path}")

    reader = PdfReader(str(pdf_path))
    pages_text: list[str] = []
    for page in reader.pages:
        extracted = page.extract_text() or ""
        if extracted.strip():
            pages_text.append(extracted.strip())

    combined = "\n\n".join(pages_text)
    combined = re.sub(r"\n{3,}", "\n\n", combined).strip()
    if not combined:
        raise ValueError(f"No readable text could be extracted from resume: {pdf_path}")
    return combined


def load_resume_text(settings: Settings) -> str:
    """Return resume text from `RESUME_TEXT` env var (CI/cloud) or parse local PDF."""
    if settings.resume_text_env.strip():
        return settings.resume_text_env.strip()
    return parse_resume_pdf(settings.resume_path)


def _is_junk_email(email: str) -> bool:
    lower = email.lower().strip().strip(".,;:!?()[]<>\"'")
    if "@" not in lower:
        return True
    local, _, domain = lower.partition("@")
    if not local or not domain or "." not in domain:
        return True

    # Exclude image/asset/document pseudo-emails like icon@2x.png.
    tld = domain.rsplit(".", 1)[-1]
    if tld in _JUNK_TLDS:
        return True

    # Exclude placeholder / job-board relay domains and subdomains.
    if domain in _JUNK_DOMAINS or any(
        domain.endswith(f".{junk}") for junk in _JUNK_DOMAINS
    ):
        return True

    # Exclude noreply/privacy/dpo/legal/abuse/security local parts.
    local_parts = re.split(r"[._+\-]+", local)
    if any(token in local for token in _JUNK_LOCAL_TOKENS):
        return True
    if any(part in _JUNK_LOCAL_TOKENS for part in local_parts):
        return True

    return False


def _email_priority(email: str, index: int) -> tuple[int, int]:
    """Lower tuple sorts first: prefer HR/recruitment addresses, preserve appearance order."""
    local = email.lower().split("@", 1)[0]
    normalized_local = local.split("+", 1)[0]
    local_tokens = re.split(r"[._\-]+", normalized_local)

    if normalized_local in _TOP_HR_PREFIXES:
        return (0, index)
    if any(tok in _TOP_HR_PREFIXES for tok in local_tokens):
        return (1, index)
    if any(kw in normalized_local for kw in _SECONDARY_HR_KEYWORDS):
        return (2, index)
    return (3, index)


def is_hr_priority_email(email: str | None) -> bool:
    """Return True if `email` looks like a genuine HR/recruitment address."""
    if not email or _is_junk_email(email):
        return False
    return _email_priority(email, 0)[0] <= 2


def extract_application_email(description: str, extra_emails: str = "") -> str | None:
    """Extract the best candidate HR/application email from job metadata & description."""
    combined = f"{extra_emails or ''}\n{description or ''}"
    seen: set[str] = set()
    candidates: list[str] = []

    for match in _EMAIL_RE.finditer(combined):
        raw = match.group(0).strip(".,;:!?()[]<>\"'").lower()
        if raw in seen:
            continue
        seen.add(raw)
        if not _is_junk_email(raw):
            candidates.append(raw)

    if not candidates:
        return None

    ranked = sorted(
        enumerate(candidates), key=lambda pair: _email_priority(pair[1], pair[0])
    )
    return ranked[0][1]


def _build_fit_score_prompt(
    *,
    resume_text: str,
    title: str,
    company: str,
    location: str,
    site: str,
    date_posted: str,
    description: str,
) -> str:
    trimmed_description = (description or "").strip()
    if len(trimmed_description) > 12000:
        trimmed_description = trimmed_description[:12000] + "\n...[truncated]..."

    return f"""Evaluate this job posting against the candidate's resume. Do NOT write an email draft — only score fit, summarize strengths/gaps, and flag schedule or experience issues.

### Candidate Preferences & Constraints
- Target level: Entry-to-mid level IT Executive, IT Support Executive, IT Officer, IT Support Engineer, Junior System Administrator, Desktop Support Executive, or closely related IT infrastructure/support roles.
- Preferred schedule: Monday-Friday office hours or hybrid roles (the candidate has weekend postgraduate classes, so weekday schedules are strongly preferred).
- Preferred locations: Selangor, Kuala Lumpur, Cyberjaya, Shah Alam, Rawang, or Petaling Jaya, Malaysia.
- Penalize the score and explicitly flag in `schedule_flag` if the job mentions:
  - mandatory weekend shifts (e.g., Saturday/Sunday work, 5.5-day or 6-day workweeks, retail/mall weekend coverage)
  - 24/7 rotational shifts or heavy/frequent after-hours on-call duties
  - senior-level 5+ years of experience requirements
- If none of those concerns appear, set `schedule_flag` to exactly `"OK"`.

### Candidate Resume
{resume_text}

### Job Posting
- Title: {title}
- Company: {company or "Unknown Company"}
- Location: {location or "Not specified"}
- Source: {site or "Unknown"}
- Date Posted: {date_posted or "Not specified"}
- Description:
{trimmed_description or "(No description provided)"}
"""


def _build_simple_email_prompt(
    *,
    resume_text: str,
    title: str,
    company: str,
    location: str,
    description: str,
    sender_name: str,
) -> str:
    sign_off_rule = (
        f"Sign off simply using '{sender_name}' plus phone/email from the resume if available."
        if sender_name
        else "Sign off simply using the candidate's name and phone/email from the resume."
    )
    trimmed_description = (description or "").strip()
    if len(trimmed_description) > 6000:
        trimmed_description = trimmed_description[:6000] + "\n...[truncated]..."

    return f"""Write a short, simple, friendly job application email in plain English.

### Rules
- Keep it **75-110 words** total so the candidate can read it in 10 seconds before sending.
- Use **simple, everyday English** (avoid stiff buzzwords or long formal sentences).
- Structure it in 3 short paragraphs:
  1. Say hello and state the job title you are applying for at {company or "the company"}.
  2. Mention 2-3 real matching skills or experiences from the resume below.
  3. Mention that your resume is attached and thank them politely.
- Plain text only (no Markdown, no bold text, no bullet symbols).
- NEVER invent skills, certifications, or years of experience not in the resume.
- {sign_off_rule}

### Candidate Resume
{resume_text}

### Job Details
- Title: {title}
- Company: {company or "Unknown Company"}
- Location: {location or "Malaysia"}
- Description:
{trimmed_description or "(No detailed description available)"}
"""


def _build_evaluation_prompt(
    *,
    resume_text: str,
    title: str,
    company: str,
    location: str,
    site: str,
    date_posted: str,
    description: str,
    sender_name: str,
) -> str:
    sign_off_rule = (
        f"Sign off naturally using the sender name '{sender_name}' (plus email/phone "
        "from the resume if appropriate)."
        if sender_name
        else "Sign off naturally using the candidate's name and contact details from the resume (or a clean placeholder like '[Your Name]' only if absent)."
    )

    trimmed_description = (description or "").strip()
    if len(trimmed_description) > 12000:
        trimmed_description = trimmed_description[:12000] + "\n...[truncated]..."

    return f"""Evaluate this job posting against the candidate's resume and produce a tailored application email.

### Candidate Preferences & Constraints
- Target level: Entry-to-mid level IT Executive, IT Support Executive, IT Officer, IT Support Engineer, Junior System Administrator, Desktop Support Executive, or closely related IT infrastructure/support roles.
- Preferred schedule: Monday-Friday office hours or hybrid roles (the candidate has weekend postgraduate classes, so weekday schedules are strongly preferred).
- Preferred locations: Selangor, Kuala Lumpur, Cyberjaya, Shah Alam, Rawang, or Petaling Jaya, Malaysia.
- Penalize the score and explicitly flag in `schedule_flag` if the job mentions:
  - mandatory weekend shifts (e.g., Saturday/Sunday work, 5.5-day or 6-day workweeks, retail/mall weekend coverage)
  - 24/7 rotational shifts or heavy/frequent after-hours on-call duties
  - senior-level 5+ years of experience requirements
- If none of those concerns appear, set `schedule_flag` to exactly `"OK"`.

### Email Drafting Rules
- Write `email_body` as a short, simple English application email (80-120 words, plain text, no Markdown).
- Keep sentences clear, natural, and easy to read — avoid stiff corporate buzzwords.
- Reference ONLY genuine skills, experience, projects, education, and certifications explicitly listed in the resume below. Do NOT invent skills, tools, or exaggerate years of experience.
- Mention that the resume is attached for consideration.
- {sign_off_rule}

### Candidate Resume
{resume_text}

### Job Posting
- Title: {title}
- Company: {company or "Unknown Company"}
- Location: {location or "Not specified"}
- Source: {site or "Unknown"}
- Date Posted: {date_posted or "Not specified"}
- Description:
{trimmed_description or "(No description provided)"}
"""


class DailyQuotaExhaustedError(RuntimeError):
    """Raised when the daily Free Tier quota is exhausted on all configured models."""


def _get_http_status_code(exc: Exception) -> int | None:
    """Read HTTP status from either `google.genai.errors` or Interactions API errors."""
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def _is_daily_quota_exhausted(exc: Exception) -> bool:
    """Detect Google Free Tier daily rate limits (e.g. `20 requests per day`)."""
    lower = str(exc).lower()
    status_code = _get_http_status_code(exc)
    is_rate_limit = (
        status_code == 429
        or "too_many_requests" in lower
        or "rate limit" in lower
        or "resource_exhausted" in lower
    )
    if not is_rate_limit:
        return False
    return (
        "per day" in lower
        or "daily" in lower
        or re.search(r"retry in \d+\s*h", lower) is not None
    )


def _parse_short_retry_seconds(exc: Exception) -> float | None:
    """Extract short per-minute wait hints (e.g. `retry in 58s`), ignoring hours/days."""
    lower = str(exc).lower()
    if re.search(r"retry in \d+\s*h", lower):
        return None
    match = re.search(r"retry in (\d+(?:\.\d+)?)\s*s\b", lower)
    if not match:
        return None
    try:
        seconds = float(match.group(1))
    except ValueError:
        return None
    if 1.0 <= seconds <= 65.0:
        return min(65.0, seconds + 1.5)
    return None


def _is_retryable_api_error(exc: Exception) -> bool:
    if isinstance(exc, DailyQuotaExhaustedError):
        return False
    status_code = _get_http_status_code(exc)
    if status_code == 429:
        return True
    if isinstance(status_code, int):
        if 400 <= status_code < 500:
            return False
        if status_code >= 500:
            return True
    if isinstance(exc, genai_errors.ServerError):
        return True
    if isinstance(exc, genai_errors.ClientError):
        return False
    if isinstance(exc, (ValidationError, TimeoutError, ConnectionError, OSError)):
        return True
    exc_text = f"{type(exc).__name__} {exc}".lower()
    transient_markers = (
        "timeout",
        "timed out",
        "connect",
        "network",
        "remotely closed",
        "reset",
        "temporarily",
    )
    return any(marker in exc_text for marker in transient_markers)


class JobMatcher:
    """Evaluates jobs against the candidate's resume using the Gemini API."""

    def __init__(self, settings: Settings, resume_text: str) -> None:
        if not settings.gemini_api_key:
            raise ValueError(
                "GEMINI_API_KEY is not set. Add GEMINI_API_KEY to your .env file "
                "or environment before running."
            )
        self.model = settings.gemini_model
        self.fallback_model = FALLBACK_GEMINI_MODEL
        self.fallback_notice: str | None = None
        self.sender_name = settings.sender_name
        self.delay_seconds = settings.gemini_delay_seconds
        self.max_retries = max(1, settings.gemini_max_retries)
        self.timeout_seconds = max(15.0, float(settings.gemini_timeout_seconds))
        self.resume_text = resume_text
        # CRITICAL: attempts=1 disables Speakeasy's built-in Retry-After sleep,
        # which otherwise sleeps for hours on Free Tier daily 429 headers.
        self._client = genai.Client(
            api_key=settings.gemini_api_key,
            http_options=types.HttpOptions(
                timeout=int(self.timeout_seconds * 1000),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        self._last_call_ts = 0.0

    def _pace_requests(self) -> None:
        if self.delay_seconds <= 0 or self._last_call_ts == 0.0:
            return
        # Stay comfortably under gemini-3.5-flash-lite's 15 RPM Free Tier limit.
        effective_delay = (
            max(self.delay_seconds, 4.2)
            if self.model == FALLBACK_GEMINI_MODEL
            else self.delay_seconds
        )
        elapsed = time.monotonic() - self._last_call_ts
        remaining = effective_delay - elapsed
        if remaining > 0:
            time.sleep(remaining)

    def _call_structured(
        self,
        prompt: str,
        schema_cls: type[_SchemaT],
        *,
        system_instruction: str = _SYSTEM_INSTRUCTION,
    ) -> _SchemaT:
        last_exc: Exception | None = None
        attempt = 0
        while attempt < self.max_retries:
            attempt += 1
            self._pace_requests()
            try:
                self._last_call_ts = time.monotonic()
                interaction: Any = self._client.interactions.create(
                    model=self.model,
                    system_instruction=system_instruction,
                    input=prompt,
                    store=False,
                    timeout=self.timeout_seconds,
                    generation_config={"thinking_level": "low"},
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema_cls.model_json_schema(),
                    },
                )
                output_text = getattr(interaction, "output_text", None) or ""
                if not output_text.strip():
                    raise ValueError("Gemini returned an empty response body.")
                return schema_cls.model_validate_json(output_text)
            except Exception as exc:
                last_exc = exc
                if _is_daily_quota_exhausted(exc):
                    if self.model != self.fallback_model:
                        prev_model = self.model
                        self.model = self.fallback_model
                        self.fallback_notice = (
                            f"Kuota harian Free Tier untuk '{prev_model}' telah habis — "
                            f"bertukar automatik ke '{self.model}'."
                        )
                        logger.warning(
                            "[WARN] Daily Free Tier quota exhausted for '%s'; auto-switching to '%s'.",
                            prev_model,
                            self.model,
                        )
                        # Do not consume a retry attempt or sleep when switching models.
                        attempt -= 1
                        continue
                    raise DailyQuotaExhaustedError(
                        f"Daily Free Tier quota exhausted on '{self.model}': {exc}"
                    ) from exc

                if not _is_retryable_api_error(exc) or attempt >= self.max_retries:
                    raise
                hinted = _parse_short_retry_seconds(exc)
                if hinted is not None:
                    backoff = hinted
                else:
                    backoff = min(25.0, (4.0 * (2 ** (attempt - 1)))) * random.uniform(
                        0.85, 1.15
                    )
                logger.warning(
                    "[WARN] Gemini transient error on attempt %d/%d (%s). Retrying in %.1fs...",
                    attempt,
                    self.max_retries,
                    exc,
                    backoff,
                )
                time.sleep(backoff)

        assert last_exc is not None
        raise last_exc

    def score_job_only(
        self,
        *,
        title: str,
        company: str,
        location: str,
        site: str,
        date_posted: str,
        description: str,
    ) -> JobFitScore:
        """Score a job posting against the resume without generating an email draft."""
        prompt = _build_fit_score_prompt(
            resume_text=self.resume_text,
            title=title,
            company=company,
            location=location,
            site=site,
            date_posted=date_posted,
            description=description,
        )
        return self._call_structured(
            prompt,
            JobFitScore,
            system_instruction=_SCORE_SYSTEM_INSTRUCTION,
        )

    def draft_simple_email(
        self,
        *,
        title: str,
        company: str,
        location: str,
        description: str,
    ) -> JobEmailDraft:
        """Generate a short, simple English plain-text application email via Gemini."""
        prompt = _build_simple_email_prompt(
            resume_text=self.resume_text,
            title=title,
            company=company,
            location=location,
            description=description,
            sender_name=self.sender_name,
        )
        return self._call_structured(
            prompt,
            JobEmailDraft,
            system_instruction=_SYSTEM_INSTRUCTION,
        )

    def evaluate_job(
        self,
        *,
        title: str,
        company: str,
        location: str,
        site: str,
        date_posted: str,
        description: str,
    ) -> JobEvaluation:
        """Score a job posting and generate a tailored application email via Gemini."""
        prompt = _build_evaluation_prompt(
            resume_text=self.resume_text,
            title=title,
            company=company,
            location=location,
            site=site,
            date_posted=date_posted,
            description=description,
            sender_name=self.sender_name,
        )
        return self._call_structured(
            prompt,
            JobEvaluation,
            system_instruction=_SYSTEM_INSTRUCTION,
        )

"""Streamlit Web Dashboard for Job Finder & Gmail Drafter.

Clean 3-step, 3-tab workflow:
  1. Cari & Nilai Kerja       — Scrapes jobs, skips duplicates/senior/non-IT, and
                                scores fit (1-10) ONLY (no email draft yet).
  2. Cari Email HR Serata Web — Looks up HR emails across official career pages,
                                LinkedIn hiring posts, and web-wide HR queries.
  3. Pilih & Simpan Draf      — Pick 1 job from the table, write your own email
                                (or click the optional AI helper button), and save
                                strictly to Gmail Drafts with your PDF resume attached.

Strictly DRAFT-ONLY: uses `gmail.compose` and `users().drafts().create` only.
"""

from __future__ import annotations

import logging
import os
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from config import (
    BASE_DIR,
    Settings,
    load_settings,
    save_env_updates,
)
from db import JobDatabase, compute_company_title_hash, normalize_job_url
from drafter import GmailDrafter
from main import _load_existing_manual_apply_keys, append_manual_apply_row
from matcher import (
    DailyQuotaExhaustedError,
    JobMatcher,
    extract_application_email,
    parse_resume_pdf,
)
from scraper import (
    LinkedInDetailFetcher,
    find_excluded_title_keyword,
    find_non_it_title_reason,
    scrape_all_jobs,
)
from web_finder import find_company_hr_email, search_linkedin_hiring_posts

logger = logging.getLogger("job_drafter.gui")

DEFAULT_MODEL_OPTIONS = [
    "gemini-helium",
    "gemini-3.5-flash-lite",
    "gemini-4-neon",
]
ALL_JOB_SITES = ["indeed", "linkedin", "maukerja", "google", "seek", "glassdoor"]
_SITE_HELP_TEXT = (
    "indeed, linkedin & maukerja berjalan terus secara percuma untuk Malaysia; "
    "google perlukan SerpAPI Key percuma (di bawah) untuk hasil penuh; "
    "seek = JobStreet MY (mungkin perlu proxy); glassdoor tidak sokong Malaysia."
)


def _configure_app_logging(log_path: Path) -> None:
    """Attach a single rotating UTF-8 file handler (`app.log`) across Streamlit reruns."""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    target = str(log_path.resolve())
    for existing in root.handlers:
        if getattr(existing, "_job_drafter_file_handler", False) and getattr(
            existing, "_job_drafter_log_target", ""
        ) == target:
            return

    log_path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        target,
        maxBytes=1_000_000,
        backupCount=2,
        encoding="utf-8",
    )
    handler.setLevel(logging.INFO)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-5s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    handler._job_drafter_file_handler = True  # type: ignore[attr-defined]
    handler._job_drafter_log_target = target  # type: ignore[attr-defined]
    root.addHandler(handler)


class _StreamlitStatusLogHandler(logging.Handler):
    """Forwards WARNING/ERROR logs into the active Streamlit status box live."""

    def __init__(self, emit_fn) -> None:
        super().__init__(level=logging.WARNING)
        self._emit_fn = emit_fn
        self.setFormatter(logging.Formatter("%(levelname)s | %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
            self._emit_fn(record.levelno, text)
        except Exception:
            pass


def _parse_text_list(raw: str) -> list[str]:
    """Parse newline- or comma-separated text into a clean list of non-empty values."""
    items: list[str] = []
    for chunk in raw.replace("\r", "\n").split("\n"):
        for part in chunk.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def _parse_locations_list(raw: str) -> list[str]:
    """Parse locations on newlines or semicolons only (preserve commas in `City, Malaysia`)."""
    items: list[str] = []
    for chunk in raw.replace("\r", "\n").split("\n"):
        for part in chunk.split(";"):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def _is_valid_http_url(url: str) -> bool:
    return url.startswith(("http://", "https://"))


def _schedule_badge(flag: str) -> str:
    cleaned = (flag or "OK").strip()
    if cleaned.upper() == "OK":
        return "🟢 OK"
    return f"🟠 {cleaned}"


def _default_email_subject(title: str, sender_name: str) -> str:
    name = sender_name.strip()
    if name:
        return f"Application for {title} - {name}"
    return f"Application for {title}"


def _extract_hr_source_url(status_reason: str | None) -> str:
    text = (status_reason or "").strip()
    if text.startswith("hr_email_found:"):
        candidate = text.split(":", 1)[1].strip()
        if _is_valid_http_url(candidate):
            return candidate
    return ""


def _queue_manual_apply(
    settings: Settings,
    db: JobDatabase,
    *,
    job_id: int,
    row_data: dict[str, Any],
) -> bool:
    existing_keys = _load_existing_manual_apply_keys(settings.manual_apply_csv)
    appended = append_manual_apply_row(
        settings.manual_apply_csv,
        row_data,
        existing_keys,
    )
    db.update_status(
        job_id=job_id,
        status="manual_apply",
        status_reason=(
            "queued_manual_apply_csv" if appended else "already_in_manual_apply_csv"
        ),
    )
    return appended


def _create_single_draft(
    settings: Settings,
    db: JobDatabase,
    *,
    job_id: int,
    to_email: str,
    subject: str,
    body: str,
    drafter: GmailDrafter | None = None,
) -> tuple[bool, str]:
    """Save edits to SQLite, create a Gmail Draft, and update job status."""
    cleaned_to = to_email.strip()
    cleaned_subject = subject.strip()
    cleaned_body = body.strip()

    if not cleaned_to or "@" not in cleaned_to:
        return False, "Email HR tidak sah. Sila masukkan alamat email yang betul."
    if not cleaned_subject:
        return False, "Subjek email tidak boleh kosong."
    if not cleaned_body:
        return False, "Isi email tidak boleh kosong."

    db.update_draft_fields(
        job_id=job_id,
        extracted_email=cleaned_to,
        email_subject=cleaned_subject,
        email_body=cleaned_body,
    )

    active_drafter = drafter or GmailDrafter(
        credentials_path=settings.credentials_path,
        token_path=settings.token_path,
        resume_path=settings.resume_path,
    )

    try:
        draft_id = active_drafter.create_draft(
            to_email=cleaned_to,
            subject=cleaned_subject,
            body=cleaned_body,
        )
    except Exception as exc:
        db.update_status(
            job_id=job_id,
            status="error",
            status_reason=f"Gmail draft error: {exc}",
        )
        return False, f"Gagal buat Gmail Draft: {exc}"

    db.update_status(
        job_id=job_id,
        status="drafted",
        status_reason="gmail_draft_created",
        gmail_draft_id=draft_id,
    )
    return True, draft_id


def _run_score_only_scan(
    settings: Settings,
    *,
    scrape_new: bool,
    max_evaluations: int = 25,
    include_li_posts: bool = True,
) -> dict[str, int]:
    """Step 1: Scrape + dedup + filter + score fit ONLY (no email drafting yet)."""
    summary = {
        "scraped_raw": 0,
        "new_eligible": 0,
        "duplicates": 0,
        "title_filtered": 0,
        "evaluated": 0,
        "deferred_eval": 0,
        "good_jobs": 0,
        "low_score": 0,
        "errors": 0,
    }

    with st.status("Langkah 1: Sedang mencari & menilai kerja...", expanded=True) as status_box:
        progress_bar = st.progress(0.0, text="Memulakan...")
        log_container = st.container()

        def _render_live_log(levelno: int, message: str) -> None:
            if levelno >= logging.ERROR:
                log_container.error(message)
            else:
                log_container.warning(message)

        live_handler = _StreamlitStatusLogHandler(_render_live_log)
        root_logger = logging.getLogger()
        root_logger.addHandler(live_handler)

        try:
            resume_text = parse_resume_pdf(settings.resume_path)
            st.write(
                f"Resume dimuatkan: `{settings.resume_path.name}` ({len(resume_text)} aksara)."
            )

            with JobDatabase(settings.db_path) as db:
                if scrape_new:
                    if not settings.sites or not settings.search_terms or not settings.locations:
                        st.warning(
                            "Tetapan portal/kata kunci/lokasi kosong. Buka **Tetapan** di panel kiri."
                        )
                        status_box.update(
                            label="Carian dibatalkan — tetapan carian kosong.",
                            state="error",
                        )
                        return summary

                    st.write(
                        f"Mencari kerja di **{', '.join(settings.sites)}** "
                        f"(umur iklan ≤ {settings.hours_old} jam)..."
                    )

                    def _scrape_progress(done: int, total: int, message: str) -> None:
                        frac = 0.40 * (done / max(1, total))
                        progress_bar.progress(min(0.40, frac), text=f"Mencari: {message}")

                    scrape_result = scrape_all_jobs(
                        settings,
                        hours_old=settings.hours_old,
                        on_progress=_scrape_progress,
                    )
                    all_raw_jobs = list(scrape_result.jobs)
                    summary["errors"] += scrape_result.errors

                    if include_li_posts:
                        def _post_progress(done: int, total: int, message: str) -> None:
                            progress_bar.progress(
                                min(0.48, 0.40 + 0.08 * (done / max(1, total))),
                                text=message,
                            )

                        li_post_jobs = search_linkedin_hiring_posts(
                            settings,
                            max_per_query=8,
                            on_progress=_post_progress,
                        )
                        all_raw_jobs.extend(li_post_jobs)
                        st.write(f"Posting LinkedIn awam dijumpai: **{len(li_post_jobs)}**.")

                    summary["scraped_raw"] = len(all_raw_jobs)
                    if scrape_result.disabled_sites:
                        st.warning(
                            "Portal dinyahaktifkan (tidak disokong): "
                            f"{', '.join(scrape_result.disabled_sites)}"
                        )

                    batch_urls: set[str] = set()
                    batch_hashes: set[str] = set()

                    for job in all_raw_jobs:
                        if (
                            job.normalized_url in batch_urls
                            or job.company_title_hash in batch_hashes
                        ):
                            summary["duplicates"] += 1
                            continue
                        if (
                            db.get_existing_job(
                                job.normalized_url, job.company_title_hash
                            )
                            is not None
                        ):
                            summary["duplicates"] += 1
                            batch_urls.add(job.normalized_url)
                            batch_hashes.add(job.company_title_hash)
                            continue

                        batch_urls.add(job.normalized_url)
                        batch_hashes.add(job.company_title_hash)

                        excluded_kw = find_excluded_title_keyword(
                            job.title, settings.excluded_title_keywords
                        )
                        non_it_reason = (
                            None
                            if excluded_kw is not None
                            else find_non_it_title_reason(job.title)
                        )
                        if excluded_kw is not None or non_it_reason is not None:
                            skip_reason = (
                                f"Title exclusion keyword: {excluded_kw}"
                                if excluded_kw is not None
                                else str(non_it_reason)
                            )
                            db.insert_job(
                                job_url=job.job_url,
                                normalized_url=job.normalized_url,
                                company_title_hash=job.company_title_hash,
                                site=job.site,
                                title=job.title,
                                company=job.company,
                                location=job.location,
                                date_posted=job.date_posted,
                                description=job.description,
                                status="skipped",
                                status_reason=skip_reason,
                            )
                            summary["title_filtered"] += 1
                            continue

                        extracted_email = extract_application_email(
                            job.description, job.raw_emails
                        )
                        inserted = db.insert_job(
                            job_url=job.job_url,
                            normalized_url=job.normalized_url,
                            company_title_hash=job.company_title_hash,
                            site=job.site,
                            title=job.title,
                            company=job.company,
                            location=job.location,
                            date_posted=job.date_posted,
                            description=job.description,
                            extracted_email=extracted_email,
                            status="scraped",
                            status_reason="awaiting_evaluation",
                        )
                        if inserted is None:
                            summary["duplicates"] += 1
                        else:
                            summary["new_eligible"] += 1

                    st.write(
                        f"Carian siap: **{summary['scraped_raw']}** iklan dijumpai, "
                        f"**{summary['new_eligible']}** kerja baru untuk dinilai, "
                        f"**{summary['duplicates']}** duplikasi, **{summary['title_filtered']}** ditapis tajuk."
                    )

                pending_rows = [
                    r for r in db.get_pending_scraped_jobs() if r["score"] is None
                ]
                total_pending = len(pending_rows)
                if total_pending == 0:
                    progress_bar.progress(1.0, text="Tiada kerja baru untuk dinilai.")
                    status_box.update(
                        label="Selesai — tiada kerja pending untuk dinilai.", state="complete"
                    )
                    return summary

                st.write(
                    f"Menilai kesesuaian **{min(total_pending, max_evaluations)}** daripada "
                    f"**{total_pending}** kerja menggunakan `{settings.gemini_model}` "
                    "(skor sahaja — jimat kuota AI)..."
                )
                matcher: JobMatcher | None = None
                li_fetcher = LinkedInDetailFetcher(proxies=settings.proxies)
                shown_fallback_notice = False
                start_frac = 0.48 if scrape_new else 0.05
                span_frac = 0.96 - start_frac

                for idx, row in enumerate(pending_rows, start=1):
                    job_id = int(row["id"])
                    title = str(row["title"])
                    company = str(row["company"])
                    location = str(row["location"])
                    site = str(row["site"])
                    date_posted = str(row["date_posted"])
                    job_url = str(row["job_url"])
                    description = str(row["description"])
                    extracted_email = row["extracted_email"] or extract_application_email(
                        description
                    )

                    excluded_kw = find_excluded_title_keyword(
                        title, settings.excluded_title_keywords
                    )
                    non_it_reason = (
                        None
                        if excluded_kw is not None
                        else find_non_it_title_reason(title)
                    )
                    if excluded_kw is not None or non_it_reason is not None:
                        skip_reason = (
                            f"Title exclusion keyword: {excluded_kw}"
                            if excluded_kw is not None
                            else str(non_it_reason)
                        )
                        db.update_status(
                            job_id=job_id,
                            status="skipped",
                            status_reason=skip_reason,
                        )
                        summary["title_filtered"] += 1
                        continue

                    if summary["evaluated"] >= max_evaluations:
                        summary["deferred_eval"] += 1
                        continue

                    progress_bar.progress(
                        min(0.96, start_frac + span_frac * ((idx - 1) / max(1, total_pending))),
                        text=f"Menilai ({summary['evaluated'] + 1}/{min(total_pending, max_evaluations)}): {title} @ {company or 'Unknown'}",
                    )

                    if (
                        site == "linkedin"
                        and settings.linkedin_fetch_description
                        and not description.strip()
                        and not li_fetcher.rate_limited
                    ):
                        fetched_desc = li_fetcher.fetch_description(job_url)
                        if fetched_desc:
                            description = fetched_desc
                            extracted_email = extracted_email or extract_application_email(
                                description
                            )
                            db.update_description_and_email(
                                job_id=job_id,
                                description=description,
                                extracted_email=extracted_email,
                            )

                    if matcher is None:
                        matcher = JobMatcher(settings, resume_text)

                    try:
                        fit = matcher.score_job_only(
                            title=title,
                            company=company,
                            location=location,
                            site=site,
                            date_posted=date_posted,
                            description=description,
                        )
                    except DailyQuotaExhaustedError as exc:
                        st.warning(
                            "Kuota harian Free Tier Gemini untuk kedua-dua model telah penuh. "
                            f"Baki kerja disimpan selamat untuk dinilai esok. ({exc})"
                        )
                        break
                    except Exception as exc:
                        summary["errors"] += 1
                        db.update_status(
                            job_id=job_id,
                            status="error",
                            status_reason=f"Gemini error: {exc}",
                        )
                        st.warning(f"Ralat menilai '{title} @ {company}': {exc}")
                        continue

                    if matcher.fallback_notice and not shown_fallback_notice:
                        st.info(matcher.fallback_notice)
                        shown_fallback_notice = True

                    score = int(fit.score)
                    schedule_flag = (fit.schedule_flag or "OK").strip() or "OK"
                    fit_summary = fit.fit_summary.strip()

                    db.update_evaluation(
                        job_id=job_id,
                        extracted_email=extracted_email,
                        score=score,
                        schedule_flag=schedule_flag,
                        fit_summary=fit_summary,
                        email_subject="",
                        email_body="",
                    )
                    summary["evaluated"] += 1

                    if score < settings.min_score:
                        summary["low_score"] += 1
                        db.update_status(
                            job_id=job_id,
                            status="skipped",
                            status_reason=f"Score {score} < MIN_SCORE {settings.min_score}",
                        )
                    elif extracted_email:
                        summary["good_jobs"] += 1
                        db.update_status(
                            job_id=job_id,
                            status="scraped",
                            status_reason="score_ready_with_email",
                        )
                    else:
                        summary["good_jobs"] += 1
                        _queue_manual_apply(
                            settings,
                            db,
                            job_id=job_id,
                            row_data={
                                "title": title,
                                "company": company,
                                "location": location,
                                "site": site,
                                "date_posted": date_posted,
                                "score": score,
                                "schedule_flag": schedule_flag,
                                "fit_summary": fit_summary,
                                "job_url": job_url,
                                "email_subject": "",
                            },
                        )

            progress_bar.progress(1.0, text="Selesai!")
            deferred_note = (
                f" **{summary['deferred_eval']}** kerja ditangguh untuk pusingan seterusnya."
                if summary["deferred_eval"]
                else ""
            )
            st.write(
                f"Siap! **{summary['good_jobs']}** kerja bagus ditambah ke senarai, "
                f"**{summary['low_score']}** skor rendah, "
                f"**{summary['title_filtered']}** ditapis tajuk.{deferred_note}"
            )
            status_box.update(
                label=f"Langkah 1 siap — {summary['good_jobs']} kerja bagus ditemui!",
                state="complete",
                expanded=False,
            )
        finally:
            root_logger.removeHandler(live_handler)

    return summary


def _lookup_hr_emails_for_jobs(settings: Settings, target_rows: list[Any]) -> int:
    """Step 2: Search across the web for HR emails of listed good companies."""
    found_count = 0
    cache: dict[str, tuple[str | None, str]] = {}

    with st.status(
        "Langkah 2: Sedang mencari email HR syarikat serata web...",
        expanded=True,
    ) as status_box:
        progress_bar = st.progress(0.0, text="Memulakan carian email HR...")
        total = max(1, len(target_rows))

        with JobDatabase(settings.db_path) as db:
            for idx, row in enumerate(target_rows, start=1):
                company = str(row["company"] or "").strip()
                title = str(row["title"] or "")
                progress_bar.progress(
                    (idx - 1) / total,
                    text=f"({idx}/{len(target_rows)}) Mencari email HR: {company or title}",
                )
                if not company:
                    continue

                cache_key = company.lower()
                if cache_key not in cache:
                    cache[cache_key] = find_company_hr_email(
                        company, settings.country_indeed
                    )
                em, src = cache[cache_key]
                if em:
                    db.update_draft_fields(
                        job_id=int(row["id"]),
                        extracted_email=em,
                        email_subject=str(row["email_subject"] or ""),
                        email_body=str(row["email_body"] or ""),
                    )
                    db.update_status(
                        job_id=int(row["id"]),
                        status="scraped",
                        status_reason=f"hr_email_found: {src}",
                    )
                    found_count += 1
                    st.write(f"Jumpa **{company}** → `{em}` ({src})")

        progress_bar.progress(1.0, text="Selesai!")
        status_box.update(
            label=f"Langkah 2 siap — {found_count} email HR dijumpai!",
            state="complete",
            expanded=False,
        )
    return found_count


def _render_sidebar(settings: Settings) -> None:
    with st.sidebar:
        st.caption("**Status**")
        if settings.gemini_api_key:
            st.success("Gemini API Key: Sedia")
        else:
            st.error("Gemini API Key: Belum diisi")

        if settings.resume_path.is_file():
            st.success(f"Resume: `{settings.resume_path.name}`")
        else:
            st.error("Resume PDF tidak dijumpai")

        if settings.token_path.is_file():
            st.success("Gmail Drafts: Disambung")
        elif settings.credentials_path.is_file():
            st.info("Gmail Drafts: `credentials.json` sedia")
        else:
            st.warning("Gmail Drafts: `credentials.json` tiada")

        st.caption("Mod selamat: **Drafts sahaja** (tak pernah auto-hantar).")

        model_options = list(DEFAULT_MODEL_OPTIONS)
        if settings.gemini_model not in model_options:
            model_options.insert(0, settings.gemini_model)

        with st.expander("⚙️ Tetapan (API Key, Portal, Lokasi)", expanded=False):
            with st.form("settings_form"):
                api_key_input = st.text_input(
                    "Gemini API Key",
                    value=settings.gemini_api_key,
                    type="password",
                    placeholder="AIza...",
                )
                model_input = st.selectbox(
                    "Gemini Model",
                    options=model_options,
                    index=model_options.index(settings.gemini_model),
                    help="Jika kuota harian gemini-helium penuh, app automatik guna gemini-3.5-flash-lite.",
                )
                sender_name_input = st.text_input(
                    "Nama Pengirim",
                    value=settings.sender_name,
                )
                min_score_input = st.slider(
                    "Skor Minimum",
                    min_value=1,
                    max_value=10,
                    value=max(1, min(10, settings.min_score)),
                )
                col_a, col_b = st.columns(2)
                with col_a:
                    max_drafts_input = st.number_input(
                        "Max Drafts",
                        min_value=1,
                        max_value=50,
                        value=max(1, min(50, settings.max_drafts)),
                    )
                    results_input = st.number_input(
                        "Results/Query",
                        min_value=5,
                        max_value=30,
                        value=max(5, min(30, settings.results_per_query)),
                    )
                with col_b:
                    hours_old_input = st.number_input(
                        "Umur Iklan (jam)",
                        min_value=12,
                        max_value=336,
                        value=max(12, min(336, settings.hours_old)),
                    )

                sites_input = st.multiselect(
                    "Portal Kerja",
                    options=ALL_JOB_SITES,
                    default=[s for s in settings.sites if s in ALL_JOB_SITES]
                    or ["indeed", "linkedin", "maukerja"],
                    help=_SITE_HELP_TEXT,
                )
                search_terms_input = st.text_area(
                    "Kata Kunci Jawatan (satu baris satu)",
                    value="\n".join(settings.search_terms),
                    height=110,
                )
                locations_input = st.text_area(
                    "Lokasi (satu baris satu)",
                    value="\n".join(settings.locations),
                    height=90,
                )
                proxies_input = st.text_input(
                    "Proxy (pilihan)",
                    value="; ".join(settings.proxies),
                    placeholder="Kosongkan jika guna Wi-Fi biasa",
                )
                serpapi_input = st.text_input(
                    "SerpAPI Key (pilihan — Google Jobs)",
                    value=settings.serpapi_key,
                    type="password",
                )

                if st.form_submit_button(
                    "Simpan Tetapan",
                    type="primary",
                    width="stretch",
                ):
                    cleaned_terms = _parse_text_list(search_terms_input)
                    cleaned_locations = _parse_locations_list(locations_input)
                    save_env_updates(
                        {
                            "GEMINI_API_KEY": api_key_input.strip(),
                            "GEMINI_MODEL": model_input,
                            "SENDER_NAME": sender_name_input.strip(),
                            "MIN_SCORE": str(int(min_score_input)),
                            "MAX_DRAFTS": str(int(max_drafts_input)),
                            "HOURS_OLD": str(int(hours_old_input)),
                            "RESULTS_PER_QUERY": str(int(results_input)),
                            "JOB_SITES": ",".join(
                                sites_input or ["indeed", "linkedin", "maukerja"]
                            ),
                            "SEARCH_TERMS": ",".join(
                                cleaned_terms or settings.search_terms
                            ),
                            "LOCATIONS": "; ".join(
                                cleaned_locations or settings.locations
                            ),
                            "PROXIES": proxies_input.strip(),
                            "SERPAPI_KEY": serpapi_input.strip(),
                        }
                    )
                    st.success("Tetapan disimpan ke .env!")
                    st.rerun()

        with st.expander("📄 Tukar Resume PDF", expanded=False):
            uploaded_pdf = st.file_uploader(
                "Pilih fail PDF resume baru",
                type=["pdf"],
                accept_multiple_files=False,
            )
            if uploaded_pdf is not None and st.button(
                "Guna Resume Ini", width="stretch"
            ):
                safe_name = Path(uploaded_pdf.name).name
                dest_path = (BASE_DIR / safe_name).resolve()
                dest_path.write_bytes(uploaded_pdf.getvalue())
                save_env_updates({"RESUME_FILE": safe_name})
                st.success(f"Resume ditukar kepada `{safe_name}`!")
                st.rerun()

        st.divider()
        if st.button(
            "Matikan App (Stop Server)",
            type="secondary",
            width="stretch",
        ):
            logger.info("[OK] Server shutdown requested via GUI button.")
            st.success("Pelayan sedang dimatikan... Anda boleh tutup tab browser ini.")
            threading.Timer(0.6, os._exit, args=(0,)).start()


def _render_good_jobs_tab(settings: Settings, good_rows: list[Any]) -> None:
    if not good_rows:
        st.info(
            "Belum ada kerja bagus dalam senarai. Tekan **1. Cari & Nilai Kerja** di atas untuk mula."
        )
        return

    filter_choice = st.radio(
        "Tapis senarai:",
        options=["Semua Kerja Bagus", "Ada Email HR Sahaja", "Belum Ada Email HR"],
        horizontal=True,
        label_visibility="collapsed",
    )

    if filter_choice == "Ada Email HR Sahaja":
        shown_rows = [r for r in good_rows if (r["extracted_email"] or "").strip()]
    elif filter_choice == "Belum Ada Email HR":
        shown_rows = [r for r in good_rows if not (r["extracted_email"] or "").strip()]
    else:
        shown_rows = list(good_rows)

    if not shown_rows:
        st.info("Tiada kerja untuk penapis ini.")
        return

    table_data = []
    for r in shown_rows:
        url = str(r["job_url"] or "")
        table_data.append(
            {
                "Skor": int(r["score"] or 0),
                "Jawatan": str(r["title"] or ""),
                "Syarikat": str(r["company"] or "-"),
                "Lokasi": str(r["location"] or "-"),
                "Jadual": _schedule_badge(str(r["schedule_flag"] or "OK")),
                "Email HR": str(r["extracted_email"] or "—"),
                "Sumber": str(r["site"] or ""),
                "Link": url if _is_valid_http_url(url) else "",
            }
        )

    st.dataframe(
        pd.DataFrame(table_data),
        width="stretch",
        hide_index=True,
        column_config={
            "Skor": st.column_config.NumberColumn("Skor", format="%d/10", width="small"),
            "Link": st.column_config.LinkColumn("Link", display_text="Buka Iklan"),
        },
    )

    st.divider()

    option_map: dict[int, Any] = {int(r["id"]): r for r in shown_rows}
    option_ids = list(option_map.keys())

    def _format_option(jid: int) -> str:
        r = option_map[jid]
        email_tag = "Ada Email HR" if (r["extracted_email"] or "").strip() else "Tiada Email HR"
        return (
            f"[{int(r['score'] or 0)}/10] {r['title']} @ "
            f"{r['company'] or 'Unknown'} — {email_tag}"
        )

    selected_id = st.selectbox(
        "Pilih kerja untuk lihat info & buat Gmail Draft:",
        options=option_ids,
        format_func=_format_option,
    )
    row = option_map[selected_id]

    job_id = int(row["id"])
    title = str(row["title"] or "")
    company = str(row["company"] or "Unknown Company")
    location = str(row["location"] or "Not specified")
    site = str(row["site"] or "")
    date_posted = str(row["date_posted"] or "-")
    job_url = str(row["job_url"] or "")
    score = int(row["score"] or 0)
    schedule_flag = str(row["schedule_flag"] or "OK")
    fit_summary = str(row["fit_summary"] or "")
    description = str(row["description"] or "")
    stored_email = str(row["extracted_email"] or "").strip()
    stored_subject = str(row["email_subject"] or "").strip()
    stored_body = str(row["email_body"] or "")
    hr_source_url = _extract_hr_source_url(row["status_reason"])

    with st.container(border=True):
        h_left, h_right = st.columns([3.6, 1.4])
        with h_left:
            st.markdown(f"### {title} @ {company}")
            st.markdown(
                f"**Skor:** `{score}/10` | **Lokasi:** {location} | "
                f"**Jadual:** {_schedule_badge(schedule_flag)} | **Sumber:** `{site}` ({date_posted})"
            )
            st.write(f"**Ringkasan AI:** {fit_summary}")
            if hr_source_url:
                st.caption(f"Email HR ditemui dari web: {hr_source_url}")
        with h_right:
            if _is_valid_http_url(job_url):
                st.link_button("Buka Iklan Asal", job_url, width="stretch")
            if not stored_email:
                if st.button(
                    "Cari Email HR Syarikat Ini",
                    key=f"find_one_hr_{job_id}",
                    width="stretch",
                ):
                    with st.spinner(f"Mencari email HR untuk {company}..."):
                        found_em, found_src = find_company_hr_email(
                            company, settings.country_indeed
                        )
                    if found_em:
                        with JobDatabase(settings.db_path) as db:
                            db.update_draft_fields(
                                job_id=job_id,
                                extracted_email=found_em,
                                email_subject=stored_subject,
                                email_body=stored_body,
                            )
                            db.update_status(
                                job_id=job_id,
                                status="scraped",
                                status_reason=f"hr_email_found: {found_src}",
                            )
                        st.session_state[f"draft_ver_{job_id}"] = (
                            st.session_state.get(f"draft_ver_{job_id}", 0) + 1
                        )
                        st.success(f"Jumpa email HR: `{found_em}`")
                        st.rerun()
                    else:
                        st.info("Tiada email HR awam ditemui untuk syarikat ini.")

        with st.expander("Lihat Deskripsi Penuh", expanded=False):
            st.text(description or "(Tiada deskripsi)")

        ver = int(st.session_state.get(f"draft_ver_{job_id}", 0))
        default_subject = stored_subject or _default_email_subject(
            title, settings.sender_name
        )

        to_val = st.text_input(
            "To (Email HR)",
            value=stored_email,
            placeholder="hr@company.com.my",
            key=f"to_{job_id}_v{ver}",
        )
        subj_val = st.text_input(
            "Subject",
            value=default_subject,
            key=f"subj_{job_id}_v{ver}",
        )
        body_val = st.text_area(
            "Isi Email (Tulis ayat anda sendiri di sini)",
            value=stored_body,
            height=200,
            placeholder=(
                "Tulis ayat permohonan anda di sini... "
                "(atau tekan butang '✨ Tolong Karangkan Ayat (AI)' di bawah jika mahu bantuan)."
            ),
            key=f"body_{job_id}_v{ver}",
        )

        act1, act2, act3 = st.columns([2, 1.8, 1.2])
        with act1:
            if st.button(
                "Simpan ke Gmail Drafts",
                key=f"save_gmail_{job_id}",
                type="primary",
                width="stretch",
            ):
                with JobDatabase(settings.db_path) as db:
                    ok, detail = _create_single_draft(
                        settings,
                        db,
                        job_id=job_id,
                        to_email=to_val,
                        subject=subj_val,
                        body=body_val,
                    )
                if ok:
                    st.success(f"Disimpan ke Gmail Drafts! (ID: `{detail}`)")
                    st.rerun()
                else:
                    st.error(detail)

        with act2:
            if st.button(
                "✨ Tolong Karangkan Ayat (AI)",
                key=f"ai_write_{job_id}",
                width="stretch",
                help="Pilihan sahaja — guna Gemini sekali untuk karangkan draf kerja ini sahaja.",
            ):
                if not settings.gemini_api_key:
                    st.error("Sila isi Gemini API Key di panel kiri dahulu.")
                elif not settings.resume_path.is_file():
                    st.error("Fail resume PDF tidak dijumpai.")
                else:
                    with st.spinner("Sedang mengarang ayat permohonan dengan Gemini..."):
                        try:
                            resume_text = parse_resume_pdf(settings.resume_path)
                            matcher = JobMatcher(settings, resume_text)
                            evaluation = matcher.evaluate_job(
                                title=title,
                                company=company,
                                location=location,
                                site=site,
                                date_posted=date_posted,
                                description=description,
                            )
                            with JobDatabase(settings.db_path) as db:
                                db.update_draft_fields(
                                    job_id=job_id,
                                    extracted_email=to_val.strip() or None,
                                    email_subject=evaluation.email_subject.strip(),
                                    email_body=evaluation.email_body.strip(),
                                )
                            st.session_state[f"draft_ver_{job_id}"] = ver + 1
                            st.toast("Draf AI siap diisikan! Semak & edit sesuka hati.")
                            st.rerun()
                        except DailyQuotaExhaustedError as exc:
                            st.warning(f"Kuota harian Gemini penuh buat masa ini: {exc}")
                        except Exception as exc:
                            st.error(f"Gagal menjana draf AI: {exc}")

        with act3:
            if st.button(
                "Abaikan / Buang Kerja Ini",
                key=f"dismiss_{job_id}",
                width="stretch",
            ):
                with JobDatabase(settings.db_path) as db:
                    db.update_status(
                        job_id=job_id,
                        status="skipped",
                        status_reason="Dismissed in GUI",
                    )
                st.rerun()


def _render_drafted_tab(drafted_rows: list[Any]) -> None:
    st.link_button(
        "Buka Gmail Drafts",
        "https://mail.google.com/mail/u/0/#drafts",
        type="primary",
    )
    st.caption(
        "Semua email di bawah tersimpan sebagai draf sahaja — semak dan tekan Send sendiri di Gmail."
    )

    if not drafted_rows:
        st.info("Belum ada Gmail Draft dicipta lagi.")
        return

    for row in drafted_rows:
        title = str(row["title"])
        company = str(row["company"] or "Unknown Company")
        score = int(row["score"] or 0)
        to_email = str(row["extracted_email"] or "")
        subject = str(row["email_subject"] or "")
        draft_id = str(row["gmail_draft_id"] or "-")
        updated_at = str(row["updated_at"] or "")
        body = str(row["email_body"] or "")
        job_url = str(row["job_url"] or "")

        with st.expander(
            f"✅ {score}/10 | {title} @ {company} → {to_email} ({updated_at[:10]})",
            expanded=False,
        ):
            st.markdown(f"- **Draft ID:** `{draft_id}`")
            st.markdown(f"- **To:** `{to_email}`")
            st.markdown(f"- **Subject:** {subject}")
            if _is_valid_http_url(job_url):
                st.link_button("Buka Iklan Kerja", job_url)
            st.text_area(
                "Kandungan Draft",
                value=body,
                height=160,
                disabled=True,
                key=f"done_body_{int(row['id'])}",
            )


def _render_others_tab(settings: Settings, all_rows: list[Any]) -> None:
    view = st.radio(
        "Pilih paparan:",
        options=[
            "Semua Rekod (jobs.db)",
            "Tampal Iklan Manual",
            "Log Aktiviti (app.log)",
        ],
        horizontal=True,
        label_visibility="collapsed",
    )
    st.divider()

    if view == "Semua Rekod (jobs.db)":
        _render_all_records_view(settings, all_rows)
    elif view == "Tampal Iklan Manual":
        _render_paste_jd_view(settings)
    else:
        _render_logs_view(settings)


def _render_all_records_view(settings: Settings, all_rows: list[Any]) -> None:
    c1, c2, c3 = st.columns([2, 2, 1.3])
    with c1:
        status_filter = st.multiselect(
            "Tapis status",
            options=["drafted", "manual_apply", "scraped", "skipped", "error"],
            default=["drafted", "manual_apply", "scraped", "skipped", "error"],
        )
    with c2:
        search_query = (
            st.text_input(
                "Cari tajuk atau syarikat",
                placeholder="Contoh: Shah Alam / Support / Acme",
            )
            .strip()
            .lower()
        )
    with c3:
        error_count = sum(1 for r in all_rows if r["status"] == "error")
        st.write("")
        if error_count > 0 and st.button(
            f"Retry Error ({error_count})",
            width="stretch",
        ):
            with JobDatabase(settings.db_path) as db:
                for row in all_rows:
                    if row["status"] == "error":
                        db.update_status(
                            job_id=int(row["id"]),
                            status="scraped",
                            status_reason="retry_requested_in_gui",
                        )
            st.success(f"{error_count} job ralat direset ke `scraped`.")
            st.rerun()

    filtered = []
    for row in all_rows:
        if status_filter and row["status"] not in status_filter:
            continue
        haystack = f"{row['title']} {row['company']} {row['location']}".lower()
        if search_query and search_query not in haystack:
            continue
        filtered.append(
            {
                "Status": row["status"],
                "Score": row["score"],
                "Title": row["title"],
                "Company": row["company"],
                "Location": row["location"],
                "Site": row["site"],
                "HR Email": row["extracted_email"] or "",
                "Schedule Flag": row["schedule_flag"] or "",
                "Reason": row["status_reason"] or "",
                "Updated": str(row["updated_at"] or "")[:19].replace("T", " "),
            }
        )

    if filtered:
        st.dataframe(pd.DataFrame(filtered), width="stretch", hide_index=True)
    else:
        st.info("Tiada rekod sepadan.")

    if settings.manual_apply_csv.is_file():
        st.download_button(
            label=f"Muat Turun {settings.manual_apply_csv.name}",
            data=settings.manual_apply_csv.read_bytes(),
            file_name=settings.manual_apply_csv.name,
            mime="text/csv",
        )

    with st.expander("Pratonton Teks Resume PDF", expanded=False):
        if settings.resume_path.is_file():
            try:
                st.text(parse_resume_pdf(settings.resume_path))
            except Exception as exc:
                st.error(f"Gagal membaca resume PDF: {exc}")
        else:
            st.warning(f"Fail resume tidak dijumpai: {settings.resume_path}")


def _render_paste_jd_view(settings: Settings) -> None:
    st.caption(
        "Buka portal Malaysia yang perlukan log masuk / sekat skrip, kemudian tampal teks iklan "
        "di bawah untuk Gemini nilai skor dan masukkan terus ke tab **Senarai Kerja Bagus**."
    )

    r1_a, r1_b, r1_c = st.columns(3)
    r1_a.link_button(
        "Google Jobs MY",
        "https://www.google.com/search?q=IT+Executive+jobs+Selangor+Kuala+Lumpur&ibp=htl;jobs",
        width="stretch",
    )
    r1_b.link_button(
        "MauKerja MY",
        "https://www.maukerja.my/en/jobsearch/it-executive-jobs-in-kuala-lumpur,shah-alam,petaling-jaya,subang-jaya",
        width="stretch",
    )
    r1_c.link_button(
        "JobStreet MY",
        "https://my.jobstreet.com/it-executive-jobs/in-Selangor?daterange=3",
        width="stretch",
    )
    r2_a, r2_b, r2_c = st.columns(3)
    r2_a.link_button(
        "MYFutureJobs",
        "https://candidates.myfuturejobs.gov.my/search-jobs?what=IT%20Executive&where=Selangor",
        width="stretch",
    )
    r2_b.link_button(
        "Hiredly",
        "https://my.hiredly.com/jobs?search=IT%20Executive",
        width="stretch",
    )
    r2_c.link_button(
        "Ricebowl",
        "https://www.ricebowl.my/jobsearch/it-executive-jobs-in-selangor",
        width="stretch",
    )

    st.write("")
    with st.form("manual_jd_form"):
        c_left, c_right = st.columns(2)
        with c_left:
            title_in = st.text_input(
                "Tajuk Jawatan *",
                placeholder="Contoh: IT Executive",
            )
            company_in = st.text_input(
                "Nama Syarikat",
                placeholder="Contoh: ABC Holdings Sdn Bhd",
            )
            location_in = st.text_input(
                "Lokasi",
                value="Selangor, Malaysia",
            )
        with c_right:
            source_in = st.selectbox(
                "Sumber Portal",
                options=["jobstreet", "myfuturejobs", "hiredly", "ricebowl", "maukerja", "lain-lain"],
            )
            url_in = st.text_input(
                "Link Iklan Kerja (pilihan)",
                placeholder="https://my.jobstreet.com/job/...",
            )
            hr_email_in = st.text_input(
                "Email HR (pilihan — auto-kesan dari teks)",
                placeholder="hr@company.com.my",
            )

        desc_in = st.text_area(
            "Deskripsi Penuh Kerja *",
            height=200,
            placeholder="Tampal maklumat jawatan, syarat kelayakan & waktu bekerja di sini...",
        )

        eval_submitted = st.form_submit_button(
            "Nilai Skor & Tambah ke Senarai",
            type="primary",
            width="stretch",
        )

    if not eval_submitted:
        return

    if not settings.gemini_api_key:
        st.error("Sila masukkan Gemini API Key di panel kiri dahulu.")
    elif not settings.resume_path.is_file():
        st.error(f"Fail resume PDF tidak dijumpai: `{settings.resume_path}`")
    elif not title_in.strip() or not desc_in.strip():
        st.error("Sila isi **Tajuk Jawatan** dan **Deskripsi Penuh Kerja**.")
    else:
        title_val = title_in.strip()
        company_val = company_in.strip()
        location_val = location_in.strip() or "Selangor, Malaysia"
        url_val = url_in.strip()
        desc_val = desc_in.strip()
        extracted_email = hr_email_in.strip() or extract_application_email(desc_val)

        ct_hash = compute_company_title_hash(company_val, title_val)
        norm_url = normalize_job_url(url_val, fallback_hash=ct_hash)
        final_url = url_val or norm_url

        with st.spinner("Sedang menilai iklan kerja (skor sahaja)..."):
            try:
                resume_text = parse_resume_pdf(settings.resume_path)
                matcher = JobMatcher(settings, resume_text)
                fit = matcher.score_job_only(
                    title=title_val,
                    company=company_val,
                    location=location_val,
                    site=source_in,
                    date_posted="manual",
                    description=desc_val,
                )
            except DailyQuotaExhaustedError as exc:
                st.warning(f"Kuota harian Free Tier Gemini penuh: {exc}")
                return
            except Exception as exc:
                st.error(f"Gagal menilai iklan kerja: {exc}")
                return

        if matcher.fallback_notice:
            st.info(matcher.fallback_notice)

        score = int(fit.score)
        schedule_flag = (fit.schedule_flag or "OK").strip() or "OK"
        fit_summary = fit.fit_summary.strip()

        with JobDatabase(settings.db_path) as db:
            existing = db.get_existing_job(norm_url, ct_hash)
            if existing is not None:
                job_id = int(existing["id"])
                db.update_description_and_email(
                    job_id=job_id,
                    description=desc_val,
                    extracted_email=extracted_email,
                )
            else:
                inserted_id = db.insert_job(
                    job_url=final_url,
                    normalized_url=norm_url,
                    company_title_hash=ct_hash,
                    site=source_in,
                    title=title_val,
                    company=company_val,
                    location=location_val,
                    date_posted="manual",
                    description=desc_val,
                    extracted_email=extracted_email,
                    status="scraped",
                    status_reason="manual_jd_eval",
                )
                job_id = int(inserted_id or 0)

            if job_id:
                db.update_evaluation(
                    job_id=job_id,
                    extracted_email=extracted_email,
                    score=score,
                    schedule_flag=schedule_flag,
                    fit_summary=fit_summary,
                    email_subject="",
                    email_body="",
                )
                if score < settings.min_score:
                    db.update_status(
                        job_id=job_id,
                        status="skipped",
                        status_reason=f"Manual JD score {score} < MIN_SCORE {settings.min_score}",
                    )
                    st.info(
                        f"Skor **{score}/10** (bawah minimum {settings.min_score}) — disimpan sebagai `skipped`."
                    )
                elif extracted_email:
                    db.update_status(
                        job_id=job_id,
                        status="scraped",
                        status_reason="score_ready_with_email",
                    )
                    st.success(
                        f"Skor **{score}/10**! Ditambah ke tab **Senarai Kerja Bagus**."
                    )
                else:
                    _queue_manual_apply(
                        settings,
                        db,
                        job_id=job_id,
                        row_data={
                            "title": title_val,
                            "company": company_val,
                            "location": location_val,
                            "site": source_in,
                            "date_posted": "manual",
                            "score": score,
                            "schedule_flag": schedule_flag,
                            "fit_summary": fit_summary,
                            "job_url": final_url,
                            "email_subject": "",
                        },
                    )
                    st.success(
                        f"Skor **{score}/10**! Ditambah ke tab **Senarai Kerja Bagus** "
                        "(tekan langkah 2 untuk cari email HR)."
                    )


def _render_logs_view(settings: Settings) -> None:
    log_path = settings.log_path
    filter_mode = st.radio(
        "Paparan log:",
        options=["Semua log", "Amaran & Ralat (WARN/ERROR) sahaja"],
        index=0,
        horizontal=True,
    )

    c1, c2, c3 = st.columns([1.2, 1.5, 1.3])
    with c1:
        if st.button("Muat Semula Log", width="stretch"):
            st.rerun()
    with c2:
        if log_path.is_file() and log_path.stat().st_size > 0:
            st.download_button(
                label="Muat Turun app.log",
                data=log_path.read_bytes(),
                file_name=log_path.name,
                mime="text/plain",
                width="stretch",
            )
    with c3:
        if log_path.is_file() and st.button("Kosongkan Log", width="stretch"):
            try:
                log_path.write_text("", encoding="utf-8")
                st.toast("Log dikosongkan.")
                st.rerun()
            except OSError as exc:
                st.error(f"Gagal mengosongkan log: {exc}")

    if not log_path.is_file():
        st.info("Belum ada fail log (`app.log`) lagi.")
        return

    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        st.error(f"Gagal membaca log: {exc}")
        return

    if filter_mode != "Semua log":
        lines = [
            line
            for line in lines
            if any(
                marker in line.upper()
                for marker in ("| WARN", "| ERROR", "[WARN]", "[ERROR]", "ERROR:")
            )
        ]

    tail_lines = lines[-200:]
    if not tail_lines:
        st.info("Tiada entri log sepadan.")
    else:
        st.caption(f"Menunjukkan {len(tail_lines)} baris terakhir daripada `{log_path.name}`.")
        st.code("\n".join(tail_lines), language="text")


def main() -> None:
    st.set_page_config(
        page_title="Job Finder & Gmail Drafter",
        page_icon="💼",
        layout="wide",
    )

    settings = load_settings(override=True)
    _configure_app_logging(settings.log_path)
    _render_sidebar(settings)

    st.title("💼 Job Finder & Gmail Drafter")
    st.caption(
        "Langkah 1: Cari & tapis kerja sesuai → Langkah 2: Cari email HR syarikat → "
        "Langkah 3: Pilih kerja & simpan ke Gmail Drafts."
    )

    if not settings.gemini_api_key:
        st.warning(
            "**GEMINI_API_KEY belum diisi.** Buka **Tetapan** di panel sebelah kiri untuk masukkan key anda."
        )

    with JobDatabase(settings.db_path) as db:
        counts = db.get_status_counts()
        all_rows = db.list_jobs()

    good_rows = [
        r
        for r in all_rows
        if r["status"] in ("scraped", "manual_apply")
        and r["score"] is not None
        and int(r["score"]) >= settings.min_score
    ]
    missing_email_good_rows = [
        r for r in good_rows if not (r["extracted_email"] or "").strip()
    ]
    unevaluated_rows = [
        r for r in all_rows if r["status"] == "scraped" and r["score"] is None
    ]
    drafted_rows = [r for r in all_rows if r["status"] == "drafted"]

    with st.expander("Pilihan Carian (jika nak ubah)", expanded=False):
        max_evaluations = int(
            st.number_input(
                "Had Penilaian AI setiap Run",
                min_value=5,
                max_value=150,
                value=25,
                step=5,
                help="Elak kuota free tier cepat habis. Kerja selebihnya disimpan untuk pusingan seterusnya.",
            )
        )
        include_li_posts = st.checkbox(
            "Cari juga pos LinkedIn",
            value=True,
            help="Cari pos recruiter awam di LinkedIn yang menyertakan email HR.",
        )
        pending_only = False
        if unevaluated_rows or counts["error"] > 0:
            pending_only = st.checkbox(
                f"Nilai baki kerja pending sahaja ({len(unevaluated_rows) + counts['error']} — tak perlu crawl semula)",
                value=False,
            )

    btn1, btn2 = st.columns(2)
    with btn1:
        step1_clicked = st.button(
            "1. Cari & Nilai Kerja",
            type="primary",
            width="stretch",
        )
    with btn2:
        step2_label = (
            f"2. Cari Email HR Serata Web ({len(missing_email_good_rows)})"
            if missing_email_good_rows
            else "2. Cari Email HR Serata Web"
        )
        step2_clicked = st.button(
            step2_label,
            type="secondary",
            disabled=(len(missing_email_good_rows) == 0),
            width="stretch",
        )

    if step1_clicked:
        if not settings.gemini_api_key:
            st.error("Sila masukkan Gemini API Key di panel kiri dahulu.")
        elif not settings.resume_path.is_file():
            st.error(f"Fail resume PDF tidak dijumpai: `{settings.resume_path}`")
        else:
            if pending_only and counts["error"] > 0:
                with JobDatabase(settings.db_path) as db:
                    for r in all_rows:
                        if r["status"] == "error":
                            db.update_status(
                                job_id=int(r["id"]),
                                status="scraped",
                                status_reason="retry_requested_in_gui",
                            )
            summary = _run_score_only_scan(
                settings,
                scrape_new=(not pending_only),
                max_evaluations=max_evaluations,
                include_li_posts=include_li_posts,
            )
            st.toast(
                f"Siap! {summary['good_jobs']} kerja bagus ditemui (skor ≥ {settings.min_score})."
            )
            st.rerun()

    if step2_clicked and missing_email_good_rows:
        found = _lookup_hr_emails_for_jobs(settings, missing_email_good_rows)
        st.toast(f"Selesai! Jumpa {found} email HR.")
        st.rerun()

    st.write("")

    tab_good, tab_drafted, tab_others = st.tabs(
        [
            f"📋 Senarai Kerja Bagus ({len(good_rows)})",
            f"✅ Gmail Drafts Siap ({len(drafted_rows)})",
            "📂 Lain-Lain (Semua Rekod, Paste JD & Log)",
        ]
    )

    with tab_good:
        _render_good_jobs_tab(settings, good_rows)
    with tab_drafted:
        _render_drafted_tab(drafted_rows)
    with tab_others:
        _render_others_tab(settings, all_rows)


if __name__ == "__main__":
    main()

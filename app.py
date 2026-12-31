"""Streamlit Web Dashboard for IT Executive Job Drafter.

Features:
  - Double-click launch via `Run Job Drafter.bat` (no PowerShell needed).
  - Sidebar settings form persisted directly to `.env` (UTF-8).
  - Optional PDF resume upload right from the browser.
  - Two workflow modes:
      1. Review & Edit first (preview/edit email before clicking Create Gmail Draft).
      2. 1-Click Auto-Draft (automatically creates Gmail Drafts up to MAX_DRAFTS).
  - Strictly DRAFT-ONLY: uses `gmail.compose` and `users().drafts().create` only.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import replace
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
MODE_REVIEW = "Review & Pilih Dulu (Preview & Edit sebelum masuk Gmail Drafts)"
MODE_AUTODRAFT = "1-Klik Auto-Draft Terus (Terus buat Gmail Drafts — tak pernah auto-hantar)"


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


def _run_gui_pipeline(
    settings: Settings,
    *,
    auto_draft: bool,
    scrape_new: bool,
    selected_sites: list[str],
    selected_terms: list[str],
    selected_locations: list[str],
    max_evaluations: int = 25,
    include_li_posts: bool = True,
    auto_lookup_hr: bool = True,
) -> dict[str, int]:
    """Run scrape + dedup + Gemini matching + routing with live Streamlit progress."""
    summary = {
        "scraped_raw": 0,
        "new_eligible": 0,
        "duplicates": 0,
        "title_filtered": 0,
        "evaluated": 0,
        "deferred_eval": 0,
        "hr_found_web": 0,
        "low_score": 0,
        "pending_review": 0,
        "drafted": 0,
        "manual_apply": 0,
        "errors": 0,
    }

    run_settings = replace(
        settings,
        sites=selected_sites,
        search_terms=selected_terms,
        locations=selected_locations,
    )

    with st.status(
        "Sedang menjalankan carian & padanan kerja...", expanded=True
    ) as status_box:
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
            resume_text = parse_resume_pdf(run_settings.resume_path)
            st.write(
                f"Resume dimuatkan: `{run_settings.resume_path.name}` ({len(resume_text)} aksara)."
            )

            with JobDatabase(run_settings.db_path) as db:
                if scrape_new:
                    if not selected_sites or not selected_terms or not selected_locations:
                        st.warning("Sila pilih sekurang-kurangnya 1 portal, kata kunci, dan lokasi.")
                        status_box.update(
                            label="Carian dibatalkan — penapis carian kosong.",
                            state="error",
                        )
                        return summary

                    st.write(
                        f"Fasa 1/3: Mencari kerja di **{', '.join(selected_sites)}** "
                        f"(umur iklan ≤ {run_settings.hours_old} jam)..."
                    )

                    def _scrape_progress(done: int, total: int, message: str) -> None:
                        frac = 0.45 * (done / max(1, total))
                        progress_bar.progress(min(0.45, frac), text=f"Fasa 1/3: {message}")

                    scrape_result = scrape_all_jobs(
                        run_settings,
                        hours_old=run_settings.hours_old,
                        on_progress=_scrape_progress,
                    )
                    all_raw_jobs = list(scrape_result.jobs)
                    summary["errors"] += scrape_result.errors

                    if include_li_posts:
                        st.write("Mencari posting LinkedIn awam yang menyertakan email HR...")

                        def _post_progress(done: int, total: int, message: str) -> None:
                            progress_bar.progress(
                                min(0.45, 0.38 + 0.07 * (done / max(1, total))),
                                text=f"Fasa 1/3: {message}",
                            )

                        li_post_jobs = search_linkedin_hiring_posts(
                            run_settings,
                            max_per_query=8,
                            on_progress=_post_progress,
                        )
                        all_raw_jobs.extend(li_post_jobs)
                        st.write(f"Posting LinkedIn dijumpai: **{len(li_post_jobs)}**.")

                    summary["scraped_raw"] = len(all_raw_jobs)

                    if scrape_result.disabled_sites:
                        st.warning(
                            f"Portal dinyahaktifkan untuk run ini (konfigurasi tidak disokong): "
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
                        if db.get_existing_job(
                            job.normalized_url, job.company_title_hash
                        ) is not None:
                            summary["duplicates"] += 1
                            batch_urls.add(job.normalized_url)
                            batch_hashes.add(job.company_title_hash)
                            continue

                        batch_urls.add(job.normalized_url)
                        batch_hashes.add(job.company_title_hash)

                        excluded_kw = find_excluded_title_keyword(
                            job.title, run_settings.excluded_title_keywords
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
                        f"Fasa 1 siap: **{summary['scraped_raw']}** iklan dijumpai, "
                        f"**{summary['new_eligible']}** kerja baru layak dinilai, "
                        f"**{summary['duplicates']}** duplikasi & **{summary['title_filtered']}** ditapis tajuk."
                    )

                pending_rows = db.get_pending_scraped_jobs()
                total_pending = len(pending_rows)
                if total_pending == 0:
                    progress_bar.progress(1.0, text="Tiada kerja baru untuk dinilai.")
                    status_box.update(
                        label="Selesai — tiada kerja pending untuk dinilai.", state="complete"
                    )
                    return summary

                st.write(
                    f"Fasa 2/3: Menilai **{total_pending}** kerja menggunakan Gemini (`{run_settings.gemini_model}`)..."
                )
                matcher: JobMatcher | None = None
                drafter: GmailDrafter | None = None
                li_fetcher = LinkedInDetailFetcher(proxies=run_settings.proxies)
                company_email_cache: dict[str, tuple[str | None, str]] = {}
                shown_fallback_notice = False
                start_frac = 0.45 if scrape_new else 0.05
                span_frac = 0.95 - start_frac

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

                    progress_bar.progress(
                        min(0.95, start_frac + span_frac * ((idx - 1) / max(1, total_pending))),
                        text=f"Fasa 2/3 ({idx}/{total_pending}): {title} @ {company or 'Unknown'}",
                    )

                    if row["score"] is None:
                        excluded_kw = find_excluded_title_keyword(
                            title, run_settings.excluded_title_keywords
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

                        if (
                            site == "linkedin"
                            and run_settings.linkedin_fetch_description
                            and not description.strip()
                            and not li_fetcher.rate_limited
                        ):
                            progress_bar.progress(
                                min(
                                    0.95,
                                    start_frac + span_frac * ((idx - 1) / max(1, total_pending)),
                                ),
                                text=f"Fasa 2/3: Ambil deskripsi LinkedIn ({title})...",
                            )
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
                            matcher = JobMatcher(run_settings, resume_text)
                        try:
                            evaluation = matcher.evaluate_job(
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
                                "Baki kerja disimpan selamat dalam status `scraped` (pending) — "
                                f"cuba semula esok atau guna kunci Paid Tier. ({exc})"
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

                        score = int(evaluation.score)
                        schedule_flag = (evaluation.schedule_flag or "OK").strip() or "OK"
                        fit_summary = evaluation.fit_summary.strip()
                        email_subject = evaluation.email_subject.strip()
                        email_body = evaluation.email_body.strip()

                        db.update_evaluation(
                            job_id=job_id,
                            extracted_email=extracted_email,
                            score=score,
                            schedule_flag=schedule_flag,
                            fit_summary=fit_summary,
                            email_subject=email_subject,
                            email_body=email_body,
                        )
                        summary["evaluated"] += 1
                    else:
                        score = int(row["score"])
                        schedule_flag = str(row["schedule_flag"] or "OK")
                        fit_summary = str(row["fit_summary"] or "")
                        email_subject = str(row["email_subject"] or "")
                        email_body = str(row["email_body"] or "")

                    if score < run_settings.min_score:
                        summary["low_score"] += 1
                        db.update_status(
                            job_id=job_id,
                            status="skipped",
                            status_reason=f"Score {score} < MIN_SCORE {run_settings.min_score}",
                        )
                        continue

                    if not extracted_email and auto_lookup_hr and company.strip():
                        cache_key = company.strip().lower()
                        if cache_key not in company_email_cache:
                            progress_bar.progress(
                                min(
                                    0.95,
                                    start_frac + span_frac * ((idx - 1) / max(1, total_pending)),
                                ),
                                text=f"Fasa 3/3: Cari email HR rasmi ({company})...",
                            )
                            company_email_cache[cache_key] = find_company_hr_email(
                                company, run_settings.country_indeed
                            )
                        found_email, found_src = company_email_cache[cache_key]
                        if found_email:
                            extracted_email = found_email
                            summary["hr_found_web"] += 1
                            db.update_draft_fields(
                                job_id=job_id,
                                extracted_email=found_email,
                                email_subject=email_subject,
                                email_body=email_body,
                            )
                            st.write(
                                f"Jumpa email HR rasmi untuk **{company}**: `{found_email}` ({found_src})"
                            )

                    if extracted_email:
                        if auto_draft and summary["drafted"] < run_settings.max_drafts:
                            if drafter is None:
                                drafter = GmailDrafter(
                                    credentials_path=run_settings.credentials_path,
                                    token_path=run_settings.token_path,
                                    resume_path=run_settings.resume_path,
                                )
                            ok, detail = _create_single_draft(
                                run_settings,
                                db,
                                job_id=job_id,
                                to_email=extracted_email,
                                subject=email_subject,
                                body=email_body,
                                drafter=drafter,
                            )
                            if ok:
                                summary["drafted"] += 1
                            else:
                                summary["errors"] += 1
                                st.warning(f"Gagal draft '{title} @ {company}': {detail}")
                        else:
                            summary["pending_review"] += 1
                            db.update_status(
                                job_id=job_id,
                                status="scraped",
                                status_reason="gui_pending_review",
                            )
                    else:
                        appended = _queue_manual_apply(
                            run_settings,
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
                                "email_subject": email_subject,
                            },
                        )
                        if appended:
                            summary["manual_apply"] += 1

            progress_bar.progress(1.0, text="Selesai!")
            deferred_note = (
                f" **{summary['deferred_eval']}** kerja ditangguh untuk pusingan seterusnya."
                if summary["deferred_eval"]
                else ""
            )
            st.write(
                f"Fasa 3/3 siap: **{summary['drafted']}** Gmail Draft dicipta, "
                f"**{summary['pending_review']}** sedia untuk Review/Edit, "
                f"**{summary['manual_apply']}** masuk Manual Apply, "
                f"**{summary['low_score']}** skor rendah, "
                f"**{summary['title_filtered']}** ditapis tajuk.{deferred_note}"
            )
            status_box.update(
                label="Proses selesai! Semak keputusan dalam tab di bawah.",
                state="complete",
                expanded=False,
            )
        finally:
            root_logger.removeHandler(live_handler)

    return summary


def _render_sidebar(settings: Settings) -> None:
    with st.sidebar:
        st.header("Status Sistem")

        if settings.gemini_api_key:
            st.success("GEMINI_API_KEY: OK")
        else:
            st.error("GEMINI_API_KEY: Belum diisi")

        if settings.resume_path.is_file():
            st.success(f"Resume PDF: `{settings.resume_path.name}`")
        else:
            st.error(f"Resume PDF tiada: `{settings.resume_path.name}`")

        if settings.token_path.is_file():
            st.success("Gmail OAuth: Sudah disambung (`token.json`)")
        elif settings.credentials_path.is_file():
            st.info("Gmail OAuth: `credentials.json` sedia (login masa draft pertama)")
        else:
            st.warning("Gmail OAuth: `credentials.json` tidak dijumpai")

        st.caption("Mod keselamatan: **Gmail Drafts sahaja** (`gmail.compose`).")
        st.divider()

        st.header("Tetapan (.env)")
        model_options = list(DEFAULT_MODEL_OPTIONS)
        if settings.gemini_model not in model_options:
            model_options.insert(0, settings.gemini_model)

        with st.form("settings_form"):
            api_key_input = st.text_input(
                "Gemini API Key",
                value=settings.gemini_api_key,
                type="password",
                placeholder="AIza...",
                help="Dapatkan dari Google AI Studio. Disimpan secara lokal dalam fail .env.",
            )
            model_input = st.selectbox(
                "Gemini Model",
                options=model_options,
                index=model_options.index(settings.gemini_model),
                help="gemini-helium ada had Free Tier 20/hari — jika penuh, app automatik bertukar ke gemini-3.5-flash-lite.",
            )
            sender_name_input = st.text_input(
                "Nama Pengirim (Sign-off)",
                value=settings.sender_name,
            )
            min_score_input = st.slider(
                "Minimum Score",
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
                    "Hours Old",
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
                "Kata Kunci Jawatan (satu baris satu / koma)",
                value="\n".join(settings.search_terms),
                height=120,
            )
            locations_input = st.text_area(
                "Lokasi (satu baris satu)",
                value="\n".join(settings.locations),
                height=100,
                help="Letak satu lokasi setiap baris supaya koma dalam 'Selangor, Malaysia' kekal utuh.",
            )
            proxies_input = st.text_input(
                "Proxy (Pilihan — kosongkan jika guna Wi-Fi biasa)",
                value="; ".join(settings.proxies),
                placeholder="Contoh: http://user:pass@host:port",
                help="Tak wajib diisi. Guna hanya jika anda ada proxy sendiri untuk kurangkan had LinkedIn 429.",
            )
            serpapi_input = st.text_input(
                "SerpAPI Key (Pilihan — untuk Google Jobs automatik)",
                value=settings.serpapi_key,
                type="password",
                placeholder="Pilihan: percuma di serpapi.com",
                help="Jika diisi, portal 'google' akan guna endpoint rasmi Google Jobs Malaysia (SerpAPI) untuk tarik hasil penuh.",
            )

            submitted = st.form_submit_button(
                "Simpan Tetapan (Save Settings)",
                type="primary",
                width="stretch",
            )
            if submitted:
                cleaned_terms = _parse_text_list(search_terms_input)
                cleaned_locations = _parse_locations_list(locations_input)
                updates = {
                    "GEMINI_API_KEY": api_key_input.strip(),
                    "GEMINI_MODEL": model_input,
                    "SENDER_NAME": sender_name_input.strip(),
                    "MIN_SCORE": str(int(min_score_input)),
                    "MAX_DRAFTS": str(int(max_drafts_input)),
                    "HOURS_OLD": str(int(hours_old_input)),
                    "RESULTS_PER_QUERY": str(int(results_input)),
                    "JOB_SITES": ",".join(sites_input or ["indeed", "linkedin", "maukerja"]),
                    "SEARCH_TERMS": ",".join(cleaned_terms or settings.search_terms),
                    "LOCATIONS": "; ".join(cleaned_locations or settings.locations),
                    "PROXIES": proxies_input.strip(),
                    "SERPAPI_KEY": serpapi_input.strip(),
                }
                save_env_updates(updates)
                st.success("Tetapan berjaya disimpan ke .env!")
                st.rerun()

        with st.expander("Kemas Kini Resume PDF"):
            uploaded_pdf = st.file_uploader(
                "Upload PDF Resume baru (pilihan)",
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
                st.success(f"Resume dikemas kini kepada `{safe_name}`!")
                st.rerun()

        st.divider()
        if st.button(
            "Matikan App (Stop Server)",
            type="secondary",
            width="stretch",
            help="Guna butang ini untuk matikan pelayan latar belakang jika dibuka guna pelancar senyap (.vbs).",
        ):
            logger.info("[OK] Server shutdown requested via GUI button.")
            st.success("Pelayan sedang dimatikan... Anda boleh tutup tab browser ini.")
            threading.Timer(0.6, os._exit, args=(0,)).start()


def _schedule_badge(flag: str) -> str:
    cleaned = (flag or "OK").strip()
    if cleaned.upper() == "OK":
        return "🟢 Jadual OK"
    return f"🟠 {cleaned}"


def _render_pending_tab(
    settings: Settings,
    pending_review_rows: list[Any],
    *,
    manual_count: int = 0,
    unevaluated_count: int = 0,
) -> None:
    st.subheader("Review & Edit Email Sebelum Masuk Gmail Drafts")
    if not pending_review_rows:
        if manual_count > 0:
            st.success(
                f"Tiada iklan beremail HR menunggu review — tetapi ada **{manual_count}** kerja "
                f"yang lulus skor dalam tab **Manual Apply ({manual_count})** di sebelah kanan!"
            )
        if unevaluated_count > 0:
            st.info(
                f"Masih ada **{unevaluated_count}** kerja belum dinilai. "
                "Klik butang **Nilai Semula Kerja Pending** di atas untuk sambung."
            )
        if manual_count == 0 and unevaluated_count == 0:
            st.info(
                "Tiada kerja pending untuk disemak buat masa ini. "
                "Klik **Mula Cari & Padankan Kerja** di atas untuk mula."
            )
        return

    st.caption(
        "Semak, edit penerima/subjek/isi email jika perlu, kemudian buat Gmail Draft "
        "satu per satu atau tanda banyak sekaligus."
    )

    if st.button(
        "Buat Gmail Draft untuk Semua yang Ditanda (Create Selected Drafts)",
        type="primary",
    ):
        selected_rows = [
            row
            for row in pending_review_rows
            if st.session_state.get(f"sel_{int(row['id'])}", True)
        ]
        if not selected_rows:
            st.warning("Tiada kerja ditanda.")
        else:
            drafter = GmailDrafter(
                credentials_path=settings.credentials_path,
                token_path=settings.token_path,
                resume_path=settings.resume_path,
            )
            ok_count = 0
            err_count = 0
            with JobDatabase(settings.db_path) as db:
                for row in selected_rows:
                    jid = int(row["id"])
                    to_val = st.session_state.get(
                        f"to_{jid}", str(row["extracted_email"] or "")
                    )
                    subj_val = st.session_state.get(
                        f"subj_{jid}", str(row["email_subject"] or "")
                    )
                    body_val = st.session_state.get(
                        f"body_{jid}", str(row["email_body"] or "")
                    )
                    ok, detail = _create_single_draft(
                        settings,
                        db,
                        job_id=jid,
                        to_email=to_val,
                        subject=subj_val,
                        body=body_val,
                        drafter=drafter,
                    )
                    if ok:
                        ok_count += 1
                    else:
                        err_count += 1
                        st.error(f"Gagal draft '{row['title']}': {detail}")
            if ok_count:
                st.success(
                    f"Berjaya cipta **{ok_count}** Gmail Draft! (Ralat: {err_count})"
                )
            st.rerun()

    for row in pending_review_rows:
        job_id = int(row["id"])
        title = str(row["title"])
        company = str(row["company"] or "Unknown Company")
        location = str(row["location"] or "Not specified")
        site = str(row["site"] or "")
        date_posted = str(row["date_posted"] or "N/A")
        job_url = str(row["job_url"] or "")
        score = int(row["score"] or 0)
        schedule_flag = str(row["schedule_flag"] or "OK")
        fit_summary = str(row["fit_summary"] or "")
        description = str(row["description"] or "")

        header = (
            f"Skor {score}/10 | {title} @ {company} — "
            f"{location} ({site})"
        )
        with st.expander(header, expanded=True):
            top_left, top_right = st.columns([4, 1])
            with top_left:
                st.checkbox(
                    "Pilih untuk Bulk Draft",
                    value=True,
                    key=f"sel_{job_id}",
                )
                st.markdown(
                    f"**{_schedule_badge(schedule_flag)}** | "
                    f"Tarikh: `{date_posted}` | Site: `{site}`"
                )
                st.write(f"**Fit Summary:** {fit_summary}")
            with top_right:
                if _is_valid_http_url(job_url):
                    st.link_button("Buka Iklan Kerja", job_url, width="stretch")

            to_val = st.text_input(
                "To (Email HR)",
                value=str(row["extracted_email"] or ""),
                key=f"to_{job_id}",
            )
            subj_val = st.text_input(
                "Subject",
                value=str(row["email_subject"] or ""),
                key=f"subj_{job_id}",
            )
            body_val = st.text_area(
                "Email Body",
                value=str(row["email_body"] or ""),
                height=190,
                key=f"body_{job_id}",
            )

            btn1, btn2, btn3 = st.columns([2, 1.5, 1])
            with btn1:
                if st.button(
                    "Create Gmail Draft",
                    key=f"draft_btn_{job_id}",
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
                        st.success(f"Gmail Draft siap dicipta! (ID: `{detail}`)")
                        st.rerun()
                    else:
                        st.error(detail)

            with btn2:
                if st.button(
                    "Simpan Edit Sahaja",
                    key=f"save_btn_{job_id}",
                    width="stretch",
                ):
                    with JobDatabase(settings.db_path) as db:
                        db.update_draft_fields(
                            job_id=job_id,
                            extracted_email=to_val.strip() or None,
                            email_subject=subj_val.strip(),
                            email_body=body_val.strip(),
                        )
                    st.toast("Perubahan disimpan ke jobs.db.")

            with btn3:
                if st.button(
                    "Skip / Abaikan",
                    key=f"skip_btn_{job_id}",
                    width="stretch",
                ):
                    with JobDatabase(settings.db_path) as db:
                        db.update_status(
                            job_id=job_id,
                            status="skipped",
                            status_reason="Dismissed in GUI",
                        )
                    st.rerun()

            with st.expander("Lihat Deskripsi Penuh Kerja", expanded=False):
                st.text(description or "(Tiada deskripsi)")


def _render_manual_tab(settings: Settings, manual_rows: list[Any]) -> None:
    st.subheader("Manual Apply (Portal Kerja — Tiada Email HR Dijumpai)")

    top_a, top_b = st.columns([2.2, 1.4])
    with top_a:
        if manual_rows and st.button(
            "Auto-Cari Email HR untuk Semua Kerja Manual Apply",
            type="primary",
            width="stretch",
        ):
            cache: dict[str, tuple[str | None, str]] = {}
            found_count = 0
            prog = st.progress(0.0, text="Memulakan carian email HR rasmi...")
            with JobDatabase(settings.db_path) as db:
                for idx, row in enumerate(manual_rows, start=1):
                    company = str(row["company"] or "").strip()
                    prog.progress(
                        (idx - 1) / max(1, len(manual_rows)),
                        text=f"Semak laman web rasmi ({idx}/{len(manual_rows)}): {company or 'Unknown'}",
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
            prog.progress(1.0, text="Selesai!")
            if found_count > 0:
                st.success(
                    f"Jumpa **{found_count}** email HR rasmi! "
                    "Kerja tersebut telah dipindahkan ke tab **Review & Buat Gmail Draft**."
                )
                st.rerun()
            else:
                st.info(
                    "Tiada email HR awam ditemui di laman web syarikat tersebut. "
                    "Awak masih boleh apply terus guna butang **Buka & Apply di Portal**."
                )

    with top_b:
        if settings.manual_apply_csv.is_file():
            st.download_button(
                label=f"Muat Turun {settings.manual_apply_csv.name}",
                data=settings.manual_apply_csv.read_bytes(),
                file_name=settings.manual_apply_csv.name,
                mime="text/csv",
                width="stretch",
            )

    if not manual_rows:
        st.info("Tiada kerja dalam senarai Manual Apply.")
        return

    for row in manual_rows:
        job_id = int(row["id"])
        title = str(row["title"])
        company = str(row["company"] or "Unknown Company")
        location = str(row["location"] or "Not specified")
        site = str(row["site"] or "")
        job_url = str(row["job_url"] or "")
        score = int(row["score"] or 0)
        schedule_flag = str(row["schedule_flag"] or "OK")
        fit_summary = str(row["fit_summary"] or "")
        email_subject = str(row["email_subject"] or "")
        email_body = str(row["email_body"] or "")

        with st.container(border=True):
            c1, c2 = st.columns([4, 1])
            with c1:
                st.markdown(
                    f"### Skor {score}/10 — {title} @ {company}"
                )
                st.markdown(
                    f"Lokasi: **{location}** | Portal: `{site}` | "
                    f"**{_schedule_badge(schedule_flag)}**"
                )
                st.write(f"**Fit Summary:** {fit_summary}")
            with c2:
                if _is_valid_http_url(job_url):
                    st.link_button("Buka & Apply di Portal", job_url, width="stretch")

            with st.expander("Copy Cover Note & Subject", expanded=False):
                st.caption("Subjek:")
                st.code(email_subject, language="text")
                st.caption("Isi Surat / Cover Note:")
                st.code(email_body, language="text")

            m_col1, m_col2, m_col3 = st.columns([2.6, 1.1, 1.2])
            with m_col1:
                manual_email = st.text_input(
                    "Jumpa email HR secara manual? Masukkan di sini:",
                    placeholder="hr@company.com.my",
                    key=f"manual_hr_{job_id}",
                )
            with m_col2:
                st.write("")
                st.write("")
                if st.button(
                    "Cari Email HR",
                    key=f"lookup_hr_{job_id}",
                    width="stretch",
                ):
                    with st.spinner(f"Mencari email HR rasmi untuk {company}..."):
                        found_em, found_src = find_company_hr_email(
                            company, settings.country_indeed
                        )
                    if found_em:
                        with JobDatabase(settings.db_path) as db:
                            db.update_draft_fields(
                                job_id=job_id,
                                extracted_email=found_em,
                                email_subject=email_subject,
                                email_body=email_body,
                            )
                            db.update_status(
                                job_id=job_id,
                                status="scraped",
                                status_reason=f"hr_email_found: {found_src}",
                            )
                        st.success(
                            f"Jumpa **`{found_em}`** dari {found_src}! "
                            "Dipindahkan ke tab **Review & Buat Gmail Draft**."
                        )
                        st.rerun()
                    else:
                        st.info("Tiada email HR awam dijumpai untuk syarikat ini.")
            with m_col3:
                st.write("")
                st.write("")
                if st.button(
                    "Buat Gmail Draft",
                    key=f"manual_draft_{job_id}",
                    width="stretch",
                ):
                    with JobDatabase(settings.db_path) as db:
                        ok, detail = _create_single_draft(
                            settings,
                            db,
                            job_id=job_id,
                            to_email=manual_email,
                            subject=email_subject,
                            body=email_body,
                        )
                    if ok:
                        st.success(f"Ditukar ke Gmail Draft! (ID: `{detail}`)")
                        st.rerun()
                    else:
                        st.error(detail)


def _render_manual_jd_tab(settings: Settings) -> None:
    st.subheader("JobStreet / MYFutureJobs & Portal Malaysia Lain")
    st.caption(
        "Portal Malaysia seperti **JobStreet**, **MYFutureJobs**, **Hiredly**, dan **Ricebowl** "
        "menyekat skrip automatik tanpa proxy/log masuk. Buka pautan pantas di bawah, kemudian "
        "**copy & paste** teks iklan ke kotak penilaian untuk Gemini bagi skor, semak jadual, "
        "dan siapkan draf email / cover note."
    )

    st.markdown("**Pautan Pantas Carian IT Executive (Selangor / KL):**")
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

    st.divider()
    st.markdown("### Tampal & Nilai Iklan Kerja (Paste JD)")

    with st.form("manual_jd_form"):
        c_left, c_right = st.columns(2)
        with c_left:
            title_in = st.text_input(
                "Tajuk Jawatan *",
                placeholder="Contoh: IT Executive / IT Support Officer",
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
                "Link Iklan Kerja (Pilihan)",
                placeholder="https://my.jobstreet.com/job/...",
            )
            hr_email_in = st.text_input(
                "Email HR (Pilihan — auto-kesan dari teks jika kosong)",
                placeholder="hr@company.com.my",
            )

        desc_in = st.text_area(
            "Deskripsi Penuh Kerja (Copy & Paste dari portal) *",
            height=220,
            placeholder="Tampal semua maklumat jawatan, syarat kelayakan, waktu bekerja & cara mohon di sini...",
        )

        eval_submitted = st.form_submit_button(
            "Nilai Dengan Gemini & Jana Draf",
            type="primary",
            width="stretch",
        )

    if eval_submitted:
        if not settings.gemini_api_key:
            st.error("Sila masukkan GEMINI_API_KEY di panel kiri dahulu.")
        elif not settings.resume_path.is_file():
            st.error(f"Fail resume PDF tidak dijumpai: `{settings.resume_path}`")
        elif not title_in.strip() or not desc_in.strip():
            st.error("Sila isi sekurang-kurangnya **Tajuk Jawatan** dan **Deskripsi Penuh Kerja**.")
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

            with st.spinner("Sedang menilai iklan kerja dengan Gemini..."):
                try:
                    resume_text = parse_resume_pdf(settings.resume_path)
                    matcher = JobMatcher(settings, resume_text)
                    evaluation = matcher.evaluate_job(
                        title=title_val,
                        company=company_val,
                        location=location_val,
                        site=source_in,
                        date_posted="manual",
                        description=desc_val,
                    )
                except DailyQuotaExhaustedError as exc:
                    st.warning(
                        f"Kuota harian Free Tier Gemini untuk kedua-dua model telah penuh. ({exc})"
                    )
                    return
                except Exception as exc:
                    st.error(f"Gagal menilai iklan kerja: {exc}")
                    return

            if matcher.fallback_notice:
                st.info(matcher.fallback_notice)

            score = int(evaluation.score)
            schedule_flag = (evaluation.schedule_flag or "OK").strip() or "OK"
            fit_summary = evaluation.fit_summary.strip()
            email_subject = evaluation.email_subject.strip()
            email_body = evaluation.email_body.strip()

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
                        email_subject=email_subject,
                        email_body=email_body,
                    )
                    if score < settings.min_score:
                        db.update_status(
                            job_id=job_id,
                            status="skipped",
                            status_reason=f"Manual JD score {score} < MIN_SCORE {settings.min_score}",
                        )
                        route_note = f"Skor bawah had minimum ({settings.min_score}) — ditanda `skipped`."
                    elif extracted_email:
                        db.update_status(
                            job_id=job_id,
                            status="scraped",
                            status_reason="gui_pending_review",
                        )
                        route_note = "Sedia dalam tab **Review & Buat Gmail Draft**."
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
                                "email_subject": email_subject,
                            },
                        )
                        route_note = "Tiada email HR dijumpai — disimpan dalam tab **Manual Apply**."
                else:
                    route_note = "Disimpan untuk paparan."

            st.session_state["last_manual_jd_result"] = {
                "job_id": job_id,
                "title": title_val,
                "company": company_val,
                "score": score,
                "schedule_flag": schedule_flag,
                "fit_summary": fit_summary,
                "extracted_email": extracted_email or "",
                "email_subject": email_subject,
                "email_body": email_body,
                "route_note": route_note,
            }
            st.success(f"Penilaian siap! Skor **{score}/10**. {route_note}")

    last_res = st.session_state.get("last_manual_jd_result")
    if last_res:
        with st.container(border=True):
            st.markdown(
                f"#### Keputusan Terakhir: Skor {last_res['score']}/10 — "
                f"{last_res['title']} @ {last_res['company'] or 'Unknown'}"
            )
            st.markdown(
                f"**{_schedule_badge(last_res['schedule_flag'])}** | {last_res['route_note']}"
            )
            st.write(f"**Fit Summary:** {last_res['fit_summary']}")
            st.caption("Subjek Email:")
            st.code(last_res["email_subject"], language="text")
            st.caption("Isi Email / Cover Note:")
            st.code(last_res["email_body"], language="text")

            dr1, dr2 = st.columns([3, 1.3])
            with dr1:
                direct_email = st.text_input(
                    "Email HR untuk terus buat Gmail Draft:",
                    value=str(last_res.get("extracted_email") or ""),
                    placeholder="hr@company.com.my",
                    key="last_manual_jd_hr_email",
                )
            with dr2:
                st.write("")
                st.write("")
                if st.button(
                    "Create Gmail Draft Sekarang",
                    key="last_manual_jd_draft_btn",
                    type="primary",
                    width="stretch",
                ):
                    target_id = int(last_res.get("job_id") or 0)
                    if not target_id:
                        st.error("Rekod kerja tidak dijumpai dalam database.")
                    else:
                        with JobDatabase(settings.db_path) as db:
                            ok, detail = _create_single_draft(
                                settings,
                                db,
                                job_id=target_id,
                                to_email=direct_email,
                                subject=str(last_res["email_subject"]),
                                body=str(last_res["email_body"]),
                            )
                        if ok:
                            st.success(f"Gmail Draft berjaya dicipta! (ID: `{detail}`)")
                            st.session_state.pop("last_manual_jd_result", None)
                            st.rerun()
                        else:
                            st.error(detail)


def _render_drafted_tab(drafted_rows: list[Any]) -> None:
    st.subheader("Gmail Drafts Siap")
    st.link_button(
        "Buka Gmail Drafts Sekarang",
        "https://mail.google.com/mail/u/0/#drafts",
        type="primary",
    )
    st.caption(
        "Semua email di bawah tersimpan sebagai Draf sahaja. "
        "Semak di Gmail sebelum tekan Send secara manual."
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
            f"✅ Skor {score}/10 | {title} @ {company} → {to_email} ({updated_at[:10]})",
            expanded=False,
        ):
            st.markdown(f"- **Draft ID:** `{draft_id}`")
            st.markdown(f"- **To:** `{to_email}`")
            st.markdown(f"- **Subject:** {subject}")
            st.markdown(f"- **Dikemas kini:** `{updated_at}`")
            if _is_valid_http_url(job_url):
                st.link_button("Buka Iklan Kerja", job_url)
            st.text_area(
                "Kandungan Draft",
                value=body,
                height=160,
                disabled=True,
                key=f"done_body_{int(row['id'])}",
            )


def _render_history_tab(settings: Settings, all_rows: list[Any]) -> None:
    st.subheader("Sejarah & Semua Kerja")

    col_f1, col_f2, col_f3 = st.columns([2, 2, 1.3])
    with col_f1:
        status_filter = st.multiselect(
            "Tapis mengikut status",
            options=["drafted", "manual_apply", "scraped", "skipped", "error"],
            default=["drafted", "manual_apply", "scraped", "skipped", "error"],
        )
    with col_f2:
        search_query = st.text_input(
            "Cari tajuk atau syarikat",
            placeholder="Contoh: Shah Alam / Support / Acme",
        ).strip().lower()
    with col_f3:
        error_count = sum(1 for r in all_rows if r["status"] == "error")
        st.write("")
        if error_count > 0 and st.button(
            f"Retry Semua Job Error ({error_count})",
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
            st.success(f"{error_count} job ralat telah direset ke status `scraped`.")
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
        st.info("Tiada rekod sepadan dengan penapis semasa.")

    with st.expander("Pratonton Teks Resume yang Diekstrak", expanded=False):
        if settings.resume_path.is_file():
            try:
                st.text(parse_resume_pdf(settings.resume_path))
            except Exception as exc:
                st.error(f"Gagal membaca resume PDF: {exc}")
        else:
            st.warning(f"Fail resume tidak dijumpai: {settings.resume_path}")


def _render_logs_tab(settings: Settings) -> None:
    st.subheader("Log Aktiviti & Amaran (app.log)")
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
        st.info("Belum ada fail log (`app.log`) dicipta lagi.")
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
            if any(marker in line.upper() for marker in ("| WARN", "| ERROR", "[WARN]", "[ERROR]", "ERROR:"))
        ]

    tail_lines = lines[-200:]
    if not tail_lines:
        st.info("Tiada entri log sepadan dengan penapis semasa.")
    else:
        st.caption(f"Menunjukkan {len(tail_lines)} baris terakhir daripada `{log_path.name}`.")
        st.code("\n".join(tail_lines), language="text")


def main() -> None:
    st.set_page_config(
        page_title="IT Executive Job Drafter",
        page_icon="💼",
        layout="wide",
    )

    settings = load_settings(override=True)
    _configure_app_logging(settings.log_path)
    _render_sidebar(settings)

    st.title("💼 IT Executive Job Drafter")
    st.caption(
        "Cari kerja IT Executive terkini → Padankan dengan resume guna Gemini → "
        "Simpan sebagai **Gmail Drafts sahaja** (selamat, tiada penghantaran automatik)."
    )

    if not settings.gemini_api_key:
        st.warning(
            "**GEMINI_API_KEY belum diisi.** Buka panel sebelah kiri (**Tetapan**), "
            "masukkan Gemini API Key anda, dan klik **Simpan Tetapan (Save Settings)**."
        )

    with JobDatabase(settings.db_path) as db:
        counts = db.get_status_counts()
        all_rows = db.list_jobs()

    pending_review_rows = [
        row
        for row in all_rows
        if row["status"] == "scraped"
        and row["score"] is not None
        and int(row["score"]) >= settings.min_score
        and row["extracted_email"]
    ]
    unevaluated_rows = [
        row for row in all_rows if row["status"] == "scraped" and row["score"] is None
    ]
    manual_rows = [row for row in all_rows if row["status"] == "manual_apply"]
    drafted_rows = [row for row in all_rows if row["status"] == "drafted"]

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Menunggu Review / Draft", len(pending_review_rows))
    m2.metric("Gmail Drafts Siap", counts["drafted"])
    m3.metric("Manual Apply (Portal)", counts["manual_apply"])
    m4.metric("Skipped / Tapis", counts["skipped"])
    m5.metric("Errors", counts["error"])

    st.divider()
    st.subheader("Kawalan Carian & Padanan")

    chosen_mode = st.radio(
        "Pilih mod kerja:",
        options=[MODE_REVIEW, MODE_AUTODRAFT],
        index=0,
        horizontal=True,
    )
    auto_draft_mode = chosen_mode == MODE_AUTODRAFT

    with st.expander("Penapis Pantas (pilihan — ubah untuk carian lebih laju)", expanded=False):
        q1, q2, q3 = st.columns(3)
        with q1:
            quick_sites = st.multiselect(
                "Portal",
                options=ALL_JOB_SITES,
                default=[s for s in settings.sites if s in ALL_JOB_SITES]
                or ["indeed", "linkedin", "maukerja"],
                key="quick_sites",
                help=_SITE_HELP_TEXT,
            )
        with q2:
            quick_terms = st.multiselect(
                "Kata Kunci",
                options=settings.search_terms,
                default=settings.search_terms,
                key="quick_terms",
            )
        with q3:
            quick_locations = st.multiselect(
                "Lokasi",
                options=settings.locations,
                default=settings.locations,
                key="quick_locations",
            )
        max_evaluations = int(
            st.number_input(
                "Had Penilaian AI setiap Run (Max AI Evaluations)",
                min_value=5,
                max_value=150,
                value=25,
                step=5,
                help="Elak kuota free tier sesak. Kerja selebihnya disimpan sebagai pending untuk klik seterusnya.",
            )
        )
        st.caption(
            "Tip: Kalau terminal memaparkan ralat LinkedIn `429`, buang tanda `linkedin` "
            "buat sementara waktu atau kurangkan kata kunci supaya carian lebih lancar."
        )

    opt1, opt2 = st.columns(2)
    with opt1:
        include_li_posts = st.checkbox(
            "Cari juga Posting LinkedIn (HR post yang ada email)",
            value=True,
            help="Cari pos awam recruiter di LinkedIn (`site:linkedin.com/posts`) yang selalu terus letak email HR.",
        )
    with opt2:
        auto_lookup_hr = st.checkbox(
            "Auto-cari email HR di laman web rasmi syarikat jika iklan tiada email",
            value=True,
            help="Semak laman kerjaya rasmi syarikat secara automatik untuk cari `hr@` / `careers@`.",
        )

    btn_col1, btn_col2 = st.columns([2.2, 1.8])
    with btn_col1:
        start_clicked = st.button(
            "Mula Cari & Padankan Kerja (Start Scan)",
            type="primary",
            width="stretch",
        )
    with btn_col2:
        retry_label = f"Nilai Semula Kerja Pending / Retry Errors ({len(unevaluated_rows) + counts['error']})"
        retry_clicked = (
            st.button(retry_label, width="stretch")
            if (unevaluated_rows or counts["error"] > 0)
            else False
        )

    if start_clicked or retry_clicked:
        if not settings.gemini_api_key:
            st.error("Sila masukkan GEMINI_API_KEY di panel kiri dahulu.")
        elif not settings.resume_path.is_file():
            st.error(f"Fail resume PDF tidak dijumpai: `{settings.resume_path}`")
        else:
            if retry_clicked and counts["error"] > 0:
                with JobDatabase(settings.db_path) as db:
                    for row in all_rows:
                        if row["status"] == "error":
                            db.update_status(
                                job_id=int(row["id"]),
                                status="scraped",
                                status_reason="retry_requested_in_gui",
                            )
            summary = _run_gui_pipeline(
                settings,
                auto_draft=auto_draft_mode,
                scrape_new=start_clicked,
                selected_sites=quick_sites,
                selected_terms=quick_terms,
                selected_locations=quick_locations,
                max_evaluations=max_evaluations,
                include_li_posts=include_li_posts,
                auto_lookup_hr=auto_lookup_hr,
            )
            st.toast(
                f"Siap! Draft: {summary['drafted']} | Review: {summary['pending_review']} | Manual: {summary['manual_apply']}"
            )
            st.rerun()

    st.divider()

    tab_review, tab_manual, tab_my, tab_drafted, tab_history, tab_logs = st.tabs(
        [
            f"Review & Buat Gmail Draft ({len(pending_review_rows)})",
            f"Manual Apply ({len(manual_rows)})",
            "Portal Malaysia / Paste JD",
            f"Gmail Drafts Siap ({len(drafted_rows)})",
            f"Sejarah & Semua Kerja ({len(all_rows)})",
            "Log Aktiviti",
        ]
    )

    with tab_review:
        _render_pending_tab(
            settings,
            pending_review_rows,
            manual_count=len(manual_rows),
            unevaluated_count=len(unevaluated_rows),
        )
    with tab_manual:
        _render_manual_tab(settings, manual_rows)
    with tab_my:
        _render_manual_jd_tab(settings)
    with tab_drafted:
        _render_drafted_tab(drafted_rows)
    with tab_history:
        _render_history_tab(settings, all_rows)
    with tab_logs:
        _render_logs_tab(settings)


if __name__ == "__main__":
    main()

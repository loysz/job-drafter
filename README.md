# IT Executive Job Drafter

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Streamlit](https://img.shields.io/badge/Streamlit-Web%20GUI-FF4B4B?logo=streamlit&logoColor=white)
![Gemini API](https://img.shields.io/badge/Gemini%20API-google--genai-4285F4?logo=google&logoColor=white)
![Gmail API](https://img.shields.io/badge/Gmail%20API-Draft--Only-EA4335?logo=gmail&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

A modular Python CLI and Streamlit web dashboard that crawls recent IT job listings via [`python-jobspy`](https://github.com/speedyapply/JobSpy), filters and scores them against your PDF resume using the **Gemini API** (`google-genai` Interactions API, default `gemini-helium`), and saves tailored application emails **only as Gmail Drafts** (never sends emails automatically).

---

## Key Features

- **Multi-board scraping with fault isolation**: Searches **Indeed**, **LinkedIn** (with full descriptions), and **Glassdoor** independently so one blocked or unsupported board never stops the pipeline.
- **Two-layer deduplication (SQLite)**: Tracks every listing in `jobs.db` using both a normalized job URL (stripping tracking parameters while preserving job-ID params like `?jk=` and `?jobListingId=`) and a SHA-256 hash of `(company.lower(), title.lower())` to skip reposts.
- **Smart word-boundary title filtering**: Skips irrelevant seniority/role keywords (`Senior`, `Lead`, `Manager`, `Head`, `Director`, `Principal`, `Architect`, `Intern`, `Internship`) before spending Gemini tokens, while keeping valid titles like `"Internal IT Support Executive"`.
- **HR email extraction & ranking**: Parses job descriptions for real application emails, prioritizes `hr@`, `career@`, `careers@`, `recruit@`, `talent@`, and `jobs@`, and filters out `noreply@`, `privacy@`, `dpo@`, `legal@`, `abuse@`, `security@`, placeholder domains, and asset filenames.
- **Structured Gemini evaluation**: Uses Pydantic-validated JSON output (`score` 1–10, `fit_summary`, `schedule_flag` warning for weekend shifts / 5.5-day weeks / 24/7 rotations / 5+ years experience requirements, tailored `email_subject`, and a grounded 120–180 word plain-text `email_body`).
- **Dual-mode Streamlit GUI + CLI**: Review and edit drafts in your browser before creating Gmail Drafts, run 1-click auto-drafting, or schedule the CLI via Windows Task Scheduler / cron.
- **Strict safety guarantee (Draft-Only)**: Uses **only** the minimal `https://www.googleapis.com/auth/gmail.compose` scope and **only** `users().drafts().create(...)`. There is **no email-sending code anywhere** in this repository.

---

## How It Works

```mermaid
flowchart LR
    A["JobSpy Scraper\n(Indeed / LinkedIn / Glassdoor)"] --> B["SQLite Dedup & Title Filter\n(jobs.db)"]
    B --> C["HR Email Extractor\n(regex + ranking)"]
    C --> D["Gemini Matcher\n(Resume PDF + Job JD)"]
    D -->|"Score < MIN_SCORE"| E["Skipped"]
    D -->|"Score >= MIN_SCORE\n& Valid HR Email"| F["Gmail Drafts\n(PDF Resume Attached)"]
    D -->|"Score >= MIN_SCORE\n& No HR Email"| G["Manual Apply Queue\n(manual_apply.csv + GUI)"]
```

---

## Prerequisites & Step-by-Step Setup

### 1. Clone the Repository & Add Your Resume PDF

```powershell
git clone https://github.com/loysz/job-drafter.git
cd job-drafter
```

Drop your resume PDF into the project root as `resume.pdf` (or any `*.pdf` filename — if `RESUME_FILE` is not set in `.env`, the app automatically detects `resume.pdf` or the most recently modified `.pdf` file in the folder). You can also upload a new PDF later from the GUI sidebar.

### 2. Get a Gemini API Key

1. Visit **Google AI Studio**: https://aistudio.google.com/apikey
2. Sign in with your Google account and click **Create API key**.
3. Copy the key (starts with `AIza...`). You can paste it directly into the **GUI sidebar** (auto-saves to `.env`) or into `.env` manually.

**Recommended Gemini Models:**
- `gemini-helium` *(default)* — Best balance of quality and speed, works on the free tier.
- `gemini-3.5-flash-lite` — Fastest and lightest on quota for high-volume runs.
- `gemini-4-neon` — Deeper reasoning for complex jobs (paid tier / billing required).

### 3. Set Up Gmail OAuth (`credentials.json`)

> `credentials.json` is separate from `GEMINI_API_KEY`. It lets the app save drafts in your Gmail Drafts folder via OAuth2.

1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create (or select) a project.
2. Navigate to **APIs & Services → Library**, search for **Gmail API**, and click **Enable**.
3. Go to **APIs & Services → OAuth consent screen**:
   - Choose **External** and fill in the required app name and email fields.
   - Under **Test users**, add **your own Gmail address** (prevents `Error 403: access_denied` during login).
4. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Application type: **Desktop app**.
   - Click **Create**, download the JSON file, rename it to **`credentials.json`**, and place it in the project root folder.
5. On your first draft creation, a browser window will open asking you to grant **`gmail.compose`** permission (draft creation only). The token is stored locally in `token.json`.

---

## How to Run

### Option 1: Web Dashboard GUI (Recommended — No PowerShell Needed)

**On Windows 11:** simply **double-click `Run Job Drafter.bat`**.
- Automatically creates `.venv` and installs dependencies on first launch.
- Bypasses Streamlit's first-run email prompt and opens the dashboard in your browser.
- Keep the terminal window open while using the dashboard.

*(Cross-platform / manual launch: `streamlit run app.py` inside your activated virtual environment.)*

Inside the dashboard:
- **Left Sidebar (`Tetapan`)**: Enter your `GEMINI_API_KEY`, select `GEMINI_MODEL`, set `SENDER_NAME`, tune `MIN_SCORE`, `MAX_DRAFTS`, `HOURS_OLD`, `RESULTS_PER_QUERY`, job sites, keywords, locations, or upload a new resume PDF — everything saves directly to `.env`.
- **Two Workflow Modes**:
  1. **Review & Pilih Dulu (Review & Edit First)** — Crawls and evaluates jobs, then lets you edit `To`, `Subject`, and `Email Body` before clicking **Create Gmail Draft** (individually or bulk).
  2. **1-Klik Auto-Draft Terus (1-Click Auto-Draft)** — Crawls, evaluates, and immediately creates Gmail Drafts (up to `MAX_DRAFTS`, still **draft-only**).
- **Four Tabs**:
  1. **Review & Buat Gmail Draft** — Pending high-score matches with HR emails ready to edit or draft.
  2. **Manual Apply** — Portal-only roles without HR emails, complete with direct links, copyable cover note/subject, CSV download, and a manual HR email box to convert into a Gmail Draft.
  3. **Gmail Drafts Siap** — Completed drafts with Draft IDs and a quick button to open Gmail Drafts.
  4. **Sejarah & Semua Kerja** — Searchable history across all statuses, one-click retry for errors, and extracted resume text preview.

### Option 2: Command-Line Interface (`main.py`)

```powershell
# 1. Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
python -m pip install -r requirements.txt

# 3. Create your local config file
Copy-Item .env.example .env
# Edit .env to add GEMINI_API_KEY (and optional overrides)

# 4. Preview matches WITHOUT calling Gmail API (writes dry_run_preview.md)
python main.py --dry-run

# 5. Create real Gmail Drafts (never sends automatically)
python main.py --max-drafts 10

# 6. Override posting age filter (e.g., last 48 hours)
python main.py --hours-old 48 --dry-run
```

> High-scoring jobs with valid HR emails previewed during `--dry-run` stay in `scraped` status inside `jobs.db`, so running `python main.py` live afterward creates Gmail Drafts for them without re-spending Gemini tokens.

---

## Configuration Reference (`.env`)

| Variable | Default | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | *(required)* | API key from Google AI Studio |
| `GEMINI_MODEL` | `gemini-helium` | Model used for evaluation & drafting (`gemini-3.5-flash-lite`, `gemini-4-neon`, etc.) |
| `SENDER_NAME` | *(blank)* | Name used in email sign-off (uses resume contact details if blank) |
| `MIN_SCORE` | `7` | Minimum fit score (1–10) required to draft or queue for manual apply |
| `MAX_DRAFTS` | `10` | Maximum Gmail Drafts created per run |
| `HOURS_OLD` | `72` | Maximum age of job listings in hours |
| `RESULTS_PER_QUERY` | `15` | Listings requested per `(site, search_term, location)` query |
| `COUNTRY_INDEED` | `Malaysia` | Indeed regional country setting |
| `JOB_SITES` | `indeed,linkedin,glassdoor` | Comma-separated job boards to query |
| `SEARCH_TERMS` | IT Executive & support roles | Comma-separated search keywords |
| `LOCATIONS` | Selangor, KL, Cyberjaya, Shah Alam | Comma-separated target locations |
| `EXCLUDED_TITLE_KEYWORDS` | Senior, Lead, Manager, Head, Director, Principal, Architect, Intern, Internship | Comma-separated title exclusions (word-boundary matched) |
| `RESUME_FILE` | *(auto-detect)* | Path to resume PDF (`resume.pdf` or newest root `*.pdf` if unset) |

---

## Project Structure

```text
job-drafter/
├── app.py                  # Streamlit web dashboard (GUI)
├── Run Job Drafter.bat     # Windows double-click launcher
├── main.py                 # CLI runner (--dry-run, --max-drafts, --hours-old)
├── config.py               # .env loader, live saver & resume auto-detection
├── db.py                   # SQLite persistence & two-layer deduplication
├── scraper.py              # Fault-isolated JobSpy scraper & title exclusion filter
├── matcher.py              # PDF parser, HR email extractor & Gemini evaluator
├── drafter.py              # Draft-only Gmail API integration (gmail.compose)
├── requirements.txt        # Python dependencies
├── .env.example            # Safe configuration template
├── .streamlit/config.toml  # Streamlit defaults (usage stats disabled)
├── .gitignore              # Blocks secrets, PDFs, DBs, and CSV exports
└── LICENSE                 # MIT License
```

---

## Privacy & Security

All sensitive and personal files are excluded from Git via `.gitignore`:
- **Secrets & tokens**: `.env`, `credentials.json`, `*client_secret*.json`, `token.json`, `.streamlit/secrets.toml`
- **Personal documents**: `*.pdf` (your resume never leaves your local machine except when attached to your own Gmail Drafts or parsed locally for Gemini evaluation)
- **Local runtime data**: `*.db*` (`jobs.db`), `*.csv` (`manual_apply.csv`), `dry_run_preview.md`, `.venv/`

---

## License

Released under the [MIT License](LICENSE).

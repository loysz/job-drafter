# Job Drafter — Google Sheets Auto-Runner

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-Daily%208AM%20MYT-2088FF?logo=github-actions&logoColor=white)
![Google Sheets](https://img.shields.io/badge/Google%20Sheets-Phone%20%26%20PC-34A853?logo=googlesheets&logoColor=white)
![Gemini AI](https://img.shields.io/badge/Gemini%20AI-google--genai-4285F4?logo=google&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

- **GitHub Actions** runs daily at **8:00 AM Malaysia Time**:
  - Searches **Indeed**, **LinkedIn**, **Google Jobs Malaysia via SerpAPI** (3 smart queries/day — brings in **MauKerja**, **Hiredly**, **LinkedIn**, etc.), and public LinkedIn hiring posts.
  - Filters out duplicates & senior/intern/non-IT roles, then scores fit (`1–10`) with **Gemini AI**.
  - Finds verified company HR emails across 3 web angles (strictly rejecting unrelated companies & foreign-TLD fallbacks).
  - For good jobs **with an HR email**: writes a **short, simple English email (75–110 words)** into the **`Draf Email`** column and creates a **Gmail Draft with your PDF resume attached** (DRAFT-ONLY — never sends automatically!).
  - For good jobs **without an HR email**: saves them as `Baru` with the clickable link so you can apply easily via LinkedIn / JobStreet / MYFutureJobs / Indeed.

No black terminal windows, no `.vbs` launchers, and no "Stop Server" buttons — just open the Google Sheets app on your phone whenever you want to check new jobs!

---

## How It Works

```text
+------------------------------------+
| 1. GitHub Actions wakes up daily   |
|    8:00 AM MYT (+ manual Run btn)  |
+-----------------+------------------+
                  |
                  v
+------------------------------------+
| 2. Search Malaysian IT jobs        |
|    Indeed, LinkedIn, MauKerja &    |
|    public LinkedIn hiring posts    |
+-----------------+------------------+
                  |
                  v
+------------------------------------+
| 3. Skip duplicates & bad titles    |
|    Uses Google Sheets 'Seen' tab   |
|    & ignores Senior/Manager/Intern |
+-----------------+------------------+
                  |
                  v
+------------------------------------+
| 4. Score fit with Gemini AI        |
|    Score 1-10 + schedule warnings  |
|    (No email drafted — saves quota)|
+-----------------+------------------+
                  |
                  v
+------------------------------------+
| 5. Find HR emails across the web   |
|    Career pages, LinkedIn & web    |
+-----------------+------------------+
                  |
                  v
+------------------------------------+
| 6. Save to Google Sheets           |
|    Open 'Kerja Bagus' on Phone/PC  |
|    Click link / email & apply!     |
+------------------------------------+
```

---

## Google Sheet Tabs

1. **`Kerja Bagus`** — High-scoring jobs (`score >= MIN_SCORE`) with:
   - `Tarikh`, `Skor` (color-coded green/yellow), `Status` dropdown (`Baru`, `Berminat`, `Sudah Mohon`, `Interview`, `Abaikan`), `Jawatan`, `Syarikat`, `Lokasi`, `Jadual`, `Email HR`, `Sumber Email HR`, `Ringkasan AI`, `Link Iklan`, `Portal`, `DedupKey`.
   - New runs **never** overwrite your `Status` edits. Missing `Email HR` cells are automatically backfilled when found later.
2. **`Seen`** — Internal history of every job checked so reposts and skipped jobs are never processed twice.

---

## Setup (GitHub Actions + Google Sheets)

### Step 1: Get a Free Gemini API Key
1. Go to [Google AI Studio](https://aistudio.google.com/apikey) and click **Create API key**.
2. Default model is `gemini-helium` (automatically switches to `gemini-3.5-flash-lite` if the daily free quota runs out).

### Step 2: Create a Google Sheet & Service Account
1. Create a blank Google Sheet and copy its **Sheet ID** (the part between `/d/` and `/edit` in the URL).
2. In [Google Cloud Console](https://console.cloud.google.com/):
   - Enable the **Google Sheets API**.
   - Go to **IAM & Admin → Service Accounts → Create Service Account**.
   - Open the new service account → **Keys → Add Key → Create new key (JSON)** and download it.
3. Copy the service account email (looks like `something@...iam.gserviceaccount.com`) and **Share** your Google Sheet with that email as **Editor**.

### Step 3: Add GitHub Repository Secrets
In your repo **Settings → Secrets and variables → Actions → New repository secret**, add:

| Secret Name | Value |
| --- | --- |
| `GEMINI_API_KEY` | Your Gemini API key from Google AI Studio |
| `RESUME_TEXT` | Plain text copied from your PDF resume (keeps your PDF off GitHub) |
| `GOOGLE_SHEET_ID` | Your Google Sheet ID |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Full contents of the downloaded Service Account JSON file |
| `SERPAPI_KEY` | *(Optional)* Free SerpAPI key for automated Google Jobs Malaysia (includes MauKerja, Hiredly, etc.) |
| `GMAIL_TOKEN_JSON` | *(Optional)* Contents of `token.json` from `python drafter.py --auth-only` to auto-create **Gmail Drafts** |
| `RESUME_PDF_B64` | *(Optional)* Base64 string of your PDF resume for Gmail Draft attachments |
| `RESUME_FILENAME` | *(Optional)* Attachment filename shown to HR (e.g. `Resume.pdf`) |
| `SENDER_NAME` | *(Optional)* Your full name for the email sign-off |

### Step 4: Done!
- GitHub Actions runs automatically every day at **8:00 AM MYT** (`0 0 * * *` UTC).
- To run it anytime manually, open your repo's **Actions** tab → **Daily Job Finder to Google Sheets** → **Run workflow**.

---

## Optional Local CLI Usage

You can still run the scripts locally from PowerShell if you ever want to test or create Gmail Drafts:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env

# Test Google Sheets sync locally (no Sheet writes)
python sheets_sync.py --dry-run

# Run live Google Sheets sync + backfill missing HR emails
python sheets_sync.py --backfill-hr

# Optional legacy CLI: save tailored Gmail Drafts directly (draft-only, never sends)
python main.py --dry-run
```

> **Gmail Draft-Only Safety:** `drafter.py` uses scope `gmail.compose` and creates drafts only — it never sends emails automatically.

---

## Files in This Repo

```text
job-drafter/
├── .github/workflows/daily_jobs.yml  # Daily 8:00 AM MYT GitHub Actions auto-runner
├── sheets_sync.py                    # Cloud & CLI sync runner (scrape -> score -> HR -> Sheet)
├── sheets_client.py                  # Google Sheets API v4 helper (Kerja Bagus & Seen tabs)
├── config.py                         # Loads settings from .env / environment variables
├── scraper.py                        # Indeed, LinkedIn, MauKerja & optional SerpAPI Google Jobs
├── web_finder.py                     # 3-angle web search for LinkedIn posts & company HR emails
├── matcher.py                        # Resume loader, email cleaner & Gemini score-only / drafter
├── db.py                             # URL normalization, hashing & optional local SQLite DB
├── drafter.py                        # Optional Gmail Drafts helper (draft-only)
├── main.py                           # Optional local CLI for direct Gmail Drafts
├── requirements.txt                  # Python dependencies
├── .env.example                      # Safe settings template
├── .gitignore                        # Blocks secrets, resumes, service account keys & local DBs
└── LICENSE                           # MIT License
```

---

## Privacy & Security

Secrets, resumes, and local data are blocked by `.gitignore` and never committed to GitHub:
- `.env`, `credentials.json`, `*client_secret*.json`, `*service_account*.json`, `token.json`
- All `*.pdf` resume files (GitHub Actions uses encrypted `RESUME_TEXT` secret instead)
- Local runtime files (`*.db*`, `*.csv`, `*.log`, `dry_run_preview.md`, `.venv/`)

---

## Credits & Open-Source Acknowledgements

Huge thanks to the open-source projects powering this tool (installed via `pip`):

- **[JobSpy (`python-jobspy`)](https://github.com/speedyapply/JobSpy)** (MIT) — Fetches job listings from Indeed and LinkedIn.
- **[ddgs](https://github.com/deedy5/ddgs)** (MIT) — Searches public LinkedIn hiring posts and company career pages for HR emails.
- **[Google GenAI Python SDK (`google-genai`)](https://github.com/googleapis/python-genai)** (Apache-2.0) — Gemini API client for resume scoring.
- **[Google API Python Client](https://github.com/googleapis/google-api-python-client)** & **[Google Auth](https://github.com/googleapis/google-auth-library-python)** (Apache-2.0) — Connects to Google Sheets API v4 (and optional Gmail Drafts).
- **[pypdf](https://github.com/py-pdf/pypdf)** (BSD-3-Clause) — Extracts text from local PDF resumes.
- **[Pydantic](https://github.com/pydantic/pydantic)** (MIT) — Structured JSON validation for Gemini responses.
- **[python-dotenv](https://github.com/theskumar/python-dotenv)** (BSD-3-Clause) — Loads `.env` settings locally.

---

## License

Released under the [MIT License](LICENSE).

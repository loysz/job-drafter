# Job Drafter

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Streamlit](https://img.shields.io/badge/Streamlit-Web%20App-FF4B4B?logo=streamlit&logoColor=white)
![Gemini AI](https://img.shields.io/badge/Gemini%20AI-google--genai-4285F4?logo=google&logoColor=white)
![Gmail API](https://img.shields.io/badge/Gmail-Drafts%20Only-EA4335?logo=gmail&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

**Job Drafter** is a simple tool that helps you apply for IT jobs faster. It searches recent job posts, reads your PDF resume, uses **Google Gemini AI** to score how well each job fits you, and writes a custom application email saved inside your **Gmail Drafts** (with your resume already attached).

> [!IMPORTANT]
> **100% Safe — Drafts Only:** This tool **never** sends emails automatically. It only saves drafts in your Gmail Drafts folder so you can read, edit, or delete them before clicking **Send** yourself.

---

## What It Does

- **Searches major job sites together** — Checks **Indeed**, **LinkedIn**, and **MauKerja Malaysia** (plus optional **Google Jobs** via free SerpAPI key) for recent posts. If one site fails or blocks requests, the others keep running.
- **Skips duplicates and wrong job levels** — Remembers jobs it already checked (even reposts) and skips titles like *Senior*, *Manager*, *Lead*, *Director*, or *Intern* before using your AI quota.
- **Scores each job & warns about tough schedules** — Gives each job a `1–10` fit score based on your resume and flags posts that mention weekend work, 5.5/6-day weeks, 24/7 shifts, or 5+ years of experience.
- **Writes honest, natural emails** — Creates a short 120–180 word email using **only** real skills and experience from your PDF resume (no fake or exaggerated claims).
- **Handles both Email Apply & Portal Apply** — Finds real HR emails directly inside job posts, **public LinkedIn hiring posts**, or on **official company career pages** to prepare a **Gmail Draft** with your PDF resume attached. If no email is found, it saves the job link and a ready-to-copy cover note in your **Manual Apply** list.

---

## How It Works

```text
+-----------------------------------+
| 1. Find recent IT jobs            |
|    Indeed, LinkedIn & MauKerja    |
+-----------------+-----------------+
                  |
                  v
+-----------------------------------+
| 2. Filter out bad fits            |
|    Skip duplicates & Senior/Intern|
+-----------------+-----------------+
                  |
                  v
+-----------------------------------+
| 3. Score fit with Gemini AI       |
|    Score 1-10 + schedule warning  |
+-----------------+-----------------+
                  |
                  v
+-----------------------------------+
| 4. Find HR emails across the web  |
|    Career pages, LinkedIn & web   |
+-----------------+-----------------+
                  |
                  v
  Pick a job -> write your own email
  (or optional AI helper) -> save to
  Gmail Drafts (NEVER auto-sends)
```

1. **Find recent jobs** — Searches your chosen job titles, locations, and posting age (for example, the last 72 hours).
2. **Filter out bad fits** — Saves seen jobs in a local database (`jobs.db`) so repeats are skipped, and ignores senior/intern roles you do not want.
3. **Score & write email with AI** — Gemini reads your PDF resume and the job description to give a score (`1–10`), a short summary, any schedule warning, and a tailored email draft.
4. **Save to Gmail Drafts or Manual Apply** — High-scoring jobs go to **Gmail Drafts** (if an HR email is found) or to your **Manual Apply** list (if you need to apply on the job portal directly). Low-scoring jobs are skipped.

---

## Before You Start

You only need three things:
1. **Python 3.10 or newer** installed on your computer.
2. **Your resume** saved as a **PDF** file.
3. **Two Google files/keys** (both free to set up):
   - A **Gemini API Key** (lets the AI score jobs and write emails).
   - A **`credentials.json` file** (lets the app save drafts into your Gmail Drafts folder).

---

## Step-by-Step Setup

### Step 1: Download This Project & Add Your Resume

```powershell
git clone https://github.com/loysz/job-drafter.git
cd job-drafter
```

Drop your resume PDF into this folder as `resume.pdf` (any `.pdf` filename works — if `RESUME_FILE` is blank, the app automatically picks `resume.pdf` or the newest `.pdf` file in the folder). You can also upload a new PDF later from the web dashboard.

### Step 2: Get a Free Gemini API Key

1. Go to **Google AI Studio**: https://aistudio.google.com/apikey
2. Sign in with your Google account and click **Create API key**.
3. Copy the key (starts with `AIza...`). You will paste it into the dashboard's left sidebar (or into `.env`).

**Which model should I pick?**
- `gemini-helium` *(default — recommended)* — Best balance of speed and email quality on the free tier (~20 requests/day). If that daily limit is reached, the app automatically switches to `gemini-3.5-flash-lite`.
- `gemini-3.5-flash-lite` — Fastest and lightest on quota for large scans.
- `gemini-4-neon` — Stronger reasoning for complex roles (requires paid billing).

### Step 3: Connect Gmail Drafts (`credentials.json`)

> `credentials.json` is different from your Gemini API key. It only gives this app permission to save **drafts** in your Gmail.

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create (or pick) a project.
2. Go to **APIs & Services → Library**, search for **Gmail API**, and click **Enable**.
3. Go to **APIs & Services → OAuth consent screen**:
   - Select **External** and fill in the required app name and email fields.
   - Under **Test users**, add **your own Gmail address** (this prevents `Error 403: access_denied`).
4. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Choose **Desktop app** as the application type.
   - Download the JSON file, rename it to **`credentials.json`**, and put it inside the project folder.
5. The first time you create a draft, your browser will ask you to allow **`gmail.compose`** (draft creation only). Your login token is then saved locally in `token.json`.

---

## How to Use It

### Option 1: Web Dashboard (Easiest — No Terminal Needed on Windows)

On Windows 11, you have two double-click options:
- **`Run Job Drafter (Silent).vbs`** *(recommended)* — Opens the dashboard in your browser with **no black terminal window**. When finished, click **Matikan App (Stop Server)** at the bottom of the left sidebar.
- **`Run Job Drafter.bat`** — Same dashboard with a visible terminal window (also auto-installs packages on first launch).

*(On macOS/Linux, run `streamlit run app.py` inside your virtual environment.)*

Inside the dashboard *(note: UI labels mix simple English and Malay for Malaysian job seekers)*:
- **Minimalist Left Sidebar**: Shows compact status indicators, a collapsed **`Tetapan`** panel (API key, model, score, portals, locations, resume upload), and the **`Matikan App (Stop Server)`** button.
- **Simple 3-Step Workflow**:
  1. **`1. Cari & Nilai Kerja`** — Searches job boards (plus optional public LinkedIn posts), skips duplicates/senior/non-IT roles, and uses Gemini to **score fit only** (`1–10`, summary & schedule flag — faster and saves quota).
  2. **`2. Cari Email HR Serata Web`** — Searches official company career/contact pages, public LinkedIn hiring posts, and web-wide HR email queries for companies in your good-jobs list.
  3. **Pick a job & write your own email** — Select a job from the clean table, write your own message (or click the optional **`Tolong Karangkan Ayat (AI)`** helper button), and save directly to **Gmail Drafts** (never auto-sends).
- **Three Clean Tabs**:
  1. **`Senarai Kerja Bagus`** — All high-scoring jobs in one place (with HR email filter, clickable job links, per-company HR lookup, and Gmail Draft editor).
  2. **`Gmail Drafts Siap`** — Completed drafts with a button to open Gmail Drafts.
  3. **`Lain-Lain (Semua Rekod, Paste JD & Log)`** — Full `jobs.db` history, Malaysia portal quick links + score-only Paste JD form (**Google Jobs MY**, **MauKerja MY**, **JobStreet MY**, **MYFutureJobs**, **Hiredly**, **Ricebowl**), and live `app.log` viewer.

### Option 2: Command Line (`main.py`)

If you prefer running from PowerShell or scheduling with Task Scheduler / cron:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env

# Preview matches first (does NOT touch Gmail; writes dry_run_preview.md)
python main.py --dry-run

# Create real Gmail Drafts (capped at 10 per run)
python main.py --max-drafts 10
```

> Jobs previewed during `--dry-run` stay queued in `jobs.db`, so running `python main.py` live afterward creates drafts for them without re-using your Gemini quota.

---

## Main Settings (`.env`)

| Setting | Default | What It Controls |
| --- | --- | --- |
| `GEMINI_API_KEY` | *(required)* | Your API key from Google AI Studio |
| `GEMINI_MODEL` | `gemini-helium` | Gemini model used (auto-falls back to `gemini-3.5-flash-lite` when daily free quota runs out) |
| `SENDER_NAME` | *(blank)* | Name for your email sign-off (uses your resume if blank) |
| `MIN_SCORE` | `7` | Lowest score (`1–10`) needed to keep a job |
| `MAX_DRAFTS` | `10` | Maximum Gmail Drafts created per run |
| `HOURS_OLD` | `72` | Only check jobs posted within this many hours |
| `RESULTS_PER_QUERY` | `15` | Max listings fetched per site, title, and location search |
| `COUNTRY_INDEED` | `Malaysia` | Country filter used for Indeed |
| `JOB_SITES` | `indeed,linkedin,maukerja` | Job sites to search (`google` uses SerpAPI if set; `seek` = JobStreet MY may need proxy) |
| `SERPAPI_KEY` | *(blank)* | Optional free SerpAPI key (`serpapi.com`) for automated Google Jobs Malaysia results |
| `SEARCH_TERMS` | IT Executive & support roles | Job titles to search (comma-separated) |
| `LOCATIONS` | Selangor, KL, Cyberjaya, Shah Alam | Locations to search (comma-separated) |
| `EXCLUDED_TITLE_KEYWORDS` | Senior, Lead, Manager, Head, Director, Principal, Architect, Intern, Internship | Title words to skip automatically |
| `PROXIES` | *(blank)* | Optional proxy URL(s) for scraping (comma/semicolon-separated; not needed on normal Wi-Fi) |
| `RESUME_FILE` | *(auto-detect)* | Resume PDF path (`resume.pdf` or newest `*.pdf` if blank) |

---

## Files in This Repo

```text
job-drafter/
├── app.py                        # Web dashboard (Streamlit)
├── launch_gui.py                 # Background launcher for silent mode
├── Run Job Drafter (Silent).vbs  # Windows double-click launcher (no black window)
├── Run Job Drafter.bat           # Windows double-click launcher (with terminal)
├── main.py                 # Command-line version
├── config.py               # Loads/saves .env settings & finds your PDF resume
├── db.py                   # Local SQLite database (prevents duplicates)
├── scraper.py              # Searches Indeed, LinkedIn, MauKerja & optional Google Jobs (SerpAPI)
├── web_finder.py           # Finds LinkedIn hiring posts & official company HR emails
├── matcher.py              # Reads your PDF, finds HR emails & calls Gemini AI
├── drafter.py              # Saves emails to Gmail Drafts (draft-only)
├── requirements.txt        # List of Python packages to install
├── .env.example            # Blank settings template (safe to share)
├── .streamlit/config.toml  # Basic dashboard settings (no usage tracking)
├── .gitignore              # Keeps secrets, resumes, and local data private
└── LICENSE                 # MIT License
```

---

## Privacy & Security

Personal and secret files are **never uploaded to GitHub** (blocked by `.gitignore`):
- **Secrets & tokens:** `.env`, `credentials.json`, `*client_secret*.json`, `token.json`, `.streamlit/secrets.toml`
- **Your resume:** All `*.pdf` files
- **Local app data:** `jobs.db` (`*.db*`), `manual_apply.csv` (`*.csv`), `dry_run_preview.md`, `.venv/`

---

## Credits & Open-Source Acknowledgements

All application code in this repository was built from scratch, and it relies on these awesome open-source projects (installed cleanly via `pip`, never copied into this repo). Huge thanks to their creators and maintainers:

- **[JobSpy (`python-jobspy`)](https://github.com/speedyapply/JobSpy)** by *speedyapply* (MIT License) — Fetches job listings from Indeed, LinkedIn, and Glassdoor.
- **[ddgs](https://github.com/deedy5/ddgs)** (MIT License) — Searches public LinkedIn hiring posts and official company career pages for HR emails.
- **[Google GenAI Python SDK (`google-genai`)](https://github.com/googleapis/python-genai)** by *Google* (Apache-2.0 License) — Connects to the Gemini API for job scoring and email writing.
- **[Streamlit](https://github.com/streamlit/streamlit)** (Apache-2.0 License) — Powers the easy browser-based web dashboard.
- **[pypdf](https://github.com/py-pdf/pypdf)** (BSD-3-Clause License) — Reads text locally from your PDF resume.
- **[Pydantic](https://github.com/pydantic/pydantic)** (MIT License) — Keeps Gemini's output clean and properly structured.
- **[Google API Python Client](https://github.com/googleapis/google-api-python-client)** & **[Google Auth OAuthlib](https://github.com/googleapis/google-auth-library-python-oauthlib)** by *Google* (Apache-2.0 License) — Handles secure OAuth2 sign-in to save Gmail Drafts.
- **[python-dotenv](https://github.com/theskumar/python-dotenv)** by *Saurabh Kumar* (BSD-3-Clause License) — Loads and saves settings in your local `.env` file.

---

## License

This project is released under the [MIT License](LICENSE).

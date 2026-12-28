@echo off
setlocal
cd /d "%~dp0"
title IT Executive Job Drafter

:: Prevent Streamlit first-run email prompt from blocking launch
if not exist "%USERPROFILE%\.streamlit\credentials.toml" (
    if not exist "%USERPROFILE%\.streamlit" mkdir "%USERPROFILE%\.streamlit"
    > "%USERPROFILE%\.streamlit\credentials.toml" (
        echo [general]
        echo email = ""
    )
)

:: Auto-setup virtual environment if missing
if not exist ".venv\Scripts\python.exe" (
    echo [INFO] Virtual environment belum ada. Sedang membina .venv dan memasang pakej...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Gagal membina .venv. Pastikan Python sudah dipasang.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Gagal memasang pakej daripada requirements.txt.
        pause
        exit /b 1
    )
)

echo.
echo ================================================================
echo   Membuka IT Executive Job Drafter di browser anda...
echo   Jangan tutup tingkap hitam ini selagi sedang guna dashboard.
echo ================================================================
echo.

".venv\Scripts\python.exe" -m streamlit run app.py
if errorlevel 1 (
    echo.
    echo [ERROR] Aplikasi terhenti dengan ralat. Sila semak mesej di atas.
    pause
)

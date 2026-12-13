@echo off
setlocal
cd /d "%~dp0"
title Arhivele Nationale - cautare

rem uv aduce singur Python-ul si pachetele necesare; se instaleaza o singura data.
where uv >nul 2>nul
if errorlevel 1 (
    if exist "%USERPROFILE%\.local\bin\uv.exe" (
        set "PATH=%USERPROFILE%\.local\bin;%PATH%"
    ) else (
        echo Prima pornire: instalez uv ^(aduce Python si pachetele necesare^)...
        powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
        set "PATH=%USERPROFILE%\.local\bin;%PATH%"
    )
)
where uv >nul 2>nul
if errorlevel 1 (
    echo.
    echo Nu am putut instala uv. Verifica conexiunea la internet si porneste din nou.
    pause
    exit /b 1
)

echo.
echo Pornesc programul. Prima data dureaza 1-3 minute.
echo Se deschide singur in browser.
echo NU inchide fereastra asta cat timp folosesti programul.
echo.
set "STREAMLIT_SERVER_SHOW_EMAIL_PROMPT=false"
set "STREAMLIT_BROWSER_GATHER_USAGE_STATS=false"
uv run --python 3.12 --with-requirements requirements.txt streamlit run src\app.py
if errorlevel 1 (
    echo.
    echo Programul s-a oprit cu o eroare. Trimite un screenshot cu fereastra asta.
    pause
)

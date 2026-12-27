@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "_ANKI_CARD_ENV=venv"
if not exist "venv\pyvenv.cfg" goto launch
if not exist "venv\Scripts\python.exe" goto launch
rem A Windows venv launcher returns 103 if its base Python is gone.
"venv\Scripts\python.exe" -I -S -B -c "pass" >nul 2>nul
if "%errorlevel%"=="103" set "_ANKI_CARD_ENV=venv-recovery"
:launch
if exist "%_ANKI_CARD_ENV%\Scripts\python.exe" (
    "%_ANKI_CARD_ENV%\Scripts\python.exe" -I -B -X utf8 start_web.py %*
) else (
    where.exe py.exe >nul 2>nul
    if errorlevel 1 (
        python.exe -I -B -X utf8 start_web.py %*
    ) else (
        py.exe -3 -I -B -X utf8 start_web.py %*
    )
)
set "result=%errorlevel%"
popd
if not "%result%"=="0" if "%~1"=="" (
    echo See QUICKSTART.md for help. Requires Python 3.11 or later.
    pause
)
exit /b %result%

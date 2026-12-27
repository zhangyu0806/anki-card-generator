@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
set "_ANKI_CARD_ENV=venv"
set "_ANKI_RECOVERY=0"
:probe
if not exist "%_ANKI_CARD_ENV%\" goto launch
rem An interrupted setup may leave either half of the virtual environment.
if not exist "%_ANKI_CARD_ENV%\pyvenv.cfg" goto recover
if not exist "%_ANKI_CARD_ENV%\Scripts\python.exe" goto recover
rem An existing interpreter may no longer find its base Python (launcher exit 103).
"%_ANKI_CARD_ENV%\Scripts\python.exe" -I -S -B -c "pass" >nul 2>nul
rem 106 and 107 mean a missing or incomplete configuration.
if errorlevel 108 goto launch
if errorlevel 106 goto recover
if errorlevel 104 goto launch
if not errorlevel 103 goto launch
:recover
set /a "_ANKI_RECOVERY+=1" >nul
set "_ANKI_CARD_ENV=venv-recovery"
if not "%_ANKI_RECOVERY%"=="1" set "_ANKI_CARD_ENV=venv-recovery-%_ANKI_RECOVERY%"
goto probe
:launch
if exist "%_ANKI_CARD_ENV%\Scripts\python.exe" (
    "%_ANKI_CARD_ENV%\Scripts\python.exe" -I -B -X utf8 start_web.py %*
) else (
    rem py.exe can still point at an uninstalled or older Python. Probe before starting the app.
    where.exe py.exe >nul 2>nul && py.exe -3 -I -S -B -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul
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

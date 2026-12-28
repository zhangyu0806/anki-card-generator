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
"%_ANKI_CARD_ENV%\Scripts\python.exe" -I -S -B -c "import sys; sys.exit(11 if sys.version_info < (3, 11) else 0)" >nul 2>nul
rem An older interpreter can still run, but cannot start this project.
if errorlevel 11 if not errorlevel 12 goto recover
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
    if errorlevel 1 goto fallback
    py.exe -3 -I -B -X utf8 start_web.py %*
)
goto finish

:fallback
rem Even without a system launcher, an existing backup may still know its base Python.
for /f "delims=" %%D in ('dir /b /ad-l /on venv-recovery* 2^>nul ^| %SystemRoot%\System32\findstr.exe /r /x "venv-recovery venv-recovery-[1-9][0-9]*"') do (
    call :ready "%%D"
    if not errorlevel 1 (
        set "_ANKI_CARD_ENV=%%D"
        goto launch
    )
)
python.exe -I -B -X utf8 start_web.py %*
goto finish

:ready
setlocal EnableDelayedExpansion
set "_ANKI_CARD_ENV=%~1"
set "_ANKI_RECOVERY_PROBE=1"
for %%F in ("%~1\pyvenv.cfg" "%~1\Scripts" "%~1\Scripts\python.exe") do (
    if not exist "%%~F" exit /b 1
    set "attrs=%%~aF"
    if not "!attrs:l=!"=="!attrs!" exit /b 1
)
"%~1\Scripts\python.exe" -I -B -X utf8 start_web.py --check >nul 2>nul
exit /b %errorlevel%

:finish
set "result=%errorlevel%"
popd
if not "%result%"=="0" if "%~1"=="" (
    echo See QUICKSTART.md for help. Requires Python 3.11 or later.
    pause
)
exit /b %result%

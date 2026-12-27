@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" -I -B -X utf8 start_web.py %*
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

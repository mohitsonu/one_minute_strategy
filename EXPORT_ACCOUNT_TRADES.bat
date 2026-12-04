@echo off
setlocal
cd /d "%~dp0"
call "%~dp0RUN_WITH_PYTHON.bat" "%~dp0run_strategy.py" --export-account-csv
set "RESULT=%ERRORLEVEL%"
echo.
if not "%RESULT%"=="0" (
    echo Account trade export reported an error. Review the messages above.
) else (
    echo Account trade export finished. Review runtime\live\account-trades-YYYY-MM-DD.csv.
)
pause
exit /b %RESULT%

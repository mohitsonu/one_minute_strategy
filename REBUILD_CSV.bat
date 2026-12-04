@echo off
setlocal
cd /d "%~dp0"
call "%~dp0RUN_WITH_PYTHON.bat" "%~dp0run_strategy.py" --rebuild-csv
set "RESULT=%ERRORLEVEL%"
echo.
if not "%RESULT%"=="0" (
    echo CSV repair reported an error. Review the messages above.
) else (
    echo CSV check finished. Review the trade CSV in runtime\paper.
)
pause
exit /b %RESULT%

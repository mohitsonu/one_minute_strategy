@echo off
setlocal
cd /d "%~dp0"
call "%~dp0RUN_WITH_PYTHON.bat" "%~dp0run_strategy.py" --paper
set "RESULT=%ERRORLEVEL%"
echo.
echo Paper strategy ended. No broker orders were sent. Review the message above for details.
pause
exit /b %RESULT%


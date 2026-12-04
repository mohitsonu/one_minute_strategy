@echo off
setlocal
cd /d "%~dp0"
call "%~dp0RUN_WITH_PYTHON.bat" "%~dp0run_strategy.py" --paper --test-now
set "RESULT=%ERRORLEVEL%"
echo.
echo Current-time paper test ended. No broker orders were sent.
echo See the output above for the daily trade CSV in runtime\paper.
pause
exit /b %RESULT%

@echo off
setlocal
cd /d "%~dp0"
call "%~dp0RUN_WITH_PYTHON.bat" "%~dp0websocket_probe.py" --headless --duration 20
set "RESULT=%ERRORLEVEL%"
echo.
if not "%RESULT%"=="0" (
    echo WebSocket test did not fully pass. Review the messages above.
) else (
    echo WebSocket test passed. The current REST strategy was not changed.
)
echo Results are under runtime\websocket_probe.
pause
exit /b %RESULT%

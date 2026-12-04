@echo off
setlocal EnableExtensions EnableDelayedExpansion

set "REPO_ROOT=%~dp0"
set "PYTHON_EXE=%STRATEGY_PYTHON%"

if not defined PYTHON_EXE if exist "%REPO_ROOT%.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%REPO_ROOT%.venv\Scripts\python.exe"
)

if not defined PYTHON_EXE (
    set "BROKER_ROOT=%SHOONYA_PROJECT_DIR%"
    if not defined BROKER_ROOT set "BROKER_ROOT=!REPO_ROOT!..\SHOONYA PAPER"
    if exist "!BROKER_ROOT!\.venv\Scripts\python.exe" (
        set "PYTHON_EXE=!BROKER_ROOT!\.venv\Scripts\python.exe"
    )
)

if not defined PYTHON_EXE (
    echo Python environment not found.
    echo Create .venv in this repository or set STRATEGY_PYTHON.
    echo See README.md for setup instructions.
    exit /b 2
)

if not exist "%PYTHON_EXE%" (
    echo Configured Python interpreter does not exist: %PYTHON_EXE%
    exit /b 2
)

"%PYTHON_EXE%" %*
exit /b %ERRORLEVEL%

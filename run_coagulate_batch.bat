@echo off
setlocal
cd /d "%~dp0"

set "PYTHON_EXE=python"
if exist ".venv\Scripts\python.exe" set "PYTHON_EXE=.venv\Scripts\python.exe"

echo ============================================================
echo   STRANGELET COAGULATE (Mode A Lite — SFZ Batch Renderer)
echo ============================================================
echo.

"%PYTHON_EXE%" coagulate\batch_runner.py %*
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if not "%EXIT_CODE%"=="0" (
  echo [ERROR] Coagulate exited with code %EXIT_CODE%.
) else (
  echo [OK] Coagulate finished cleanly.
)
pause
exit /b %EXIT_CODE%

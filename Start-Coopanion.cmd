@echo off
setlocal
python -B "%~dp0scripts\phase2\coopanion.py" --launch %*
if errorlevel 1 (
  echo Memory Palace could not start Coopanion. Check compatibility before retrying.
  pause
  exit /b 1
)

@echo off
rem Launch the QQ_Farm GUI with the project's Python 3.12 venv.
rem Run this from the normal desktop (outside DSH) so background clicks work.
cd /d "%~dp0"
".venv\Scripts\python.exe" "main.py"
pause

@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" -u main.py
if errorlevel 1 pause

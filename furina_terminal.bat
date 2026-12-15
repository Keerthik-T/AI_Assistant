@echo off
title FurinaOS AI Assistant (Terminal Mode)
cd /d "%~dp0"
call .venv\Scripts\activate.bat
python run_terminal.py
pause

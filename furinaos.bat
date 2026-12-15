@echo off
title FurinaOS AI Assistant
cd /d "%~dp0"
call .venv\Scripts\activate.bat
python ui_desktop.py

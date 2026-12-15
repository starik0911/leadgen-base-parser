@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" call "%~dp0Установка.bat"
start "" ".venv\Scripts\pythonw.exe" server.py

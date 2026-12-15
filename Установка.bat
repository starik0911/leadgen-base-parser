@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Устанавливаю парсер (нужен Python 3.12 и интернет)...
py -3.12 -m venv .venv || (echo Не найден Python 3.12. Установите его с python.org & pause & exit /b 1)
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || (pause & exit /b 1)
".venv\Scripts\python.exe" -m playwright install chromium || (pause & exit /b 1)
echo Готово.

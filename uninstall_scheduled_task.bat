@echo off
chcp 65001 >nul
REM Удаляет ранее созданную задачу автозапуска.
schtasks /delete /tn "RedCat Estate Scraper" /f
pause

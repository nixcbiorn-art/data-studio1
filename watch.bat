@echo off
chcp 65001 >nul
REM Сторож: один короткий цикл GET-проб по источникам из config/watch.json.
REM Для постоянного наблюдения задайте в Планировщике Windows запуск этого
REM файла каждые 15-30 минут — долгоживущий процесс не нужен: каждый цикл
REM сам завершается, сбой одного цикла не мешает следующему.
REM
REM --dry-run — без Telegram, только печать в консоль (для проверки).
cd /d %~dp0
set PYTHONIOENCODING=utf-8
python -m redcat.collection.watcher %* >> watch_log.txt 2>&1
echo %date% %time% - сторож завершён с кодом %ERRORLEVEL% >> watch_log.txt

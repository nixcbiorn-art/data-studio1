@echo off
chcp 65001 >nul
REM Запускает скрапер из его собственной папки и пишет вывод в run_log.txt
REM
REM Для разового запуска со свежим токеном (не трогая .env) можно вызвать:
REM     run_redcat_scraper.bat "eyJ...новый_токен"
REM Для автозапуска по расписанию токен НЕ передаётся сюда — он берётся
REM из .env, поэтому .env нужно обновлять вручную, пока он не истёк
REM (скрипт сам предупредит в run_log.txt, если срок истекает менее чем
REM через сутки).
cd /d %~dp0
REM Лог пишется в файл через перенаправление: без UTF-8 любой emoji в print()
REM (⚠/✅ есть во многих модулях redcat) уронит процесс с UnicodeEncodeError.
set PYTHONIOENCODING=utf-8

REM Если используете виртуальное окружение venv, раскомментируйте строку ниже:
REM call venv\Scripts\activate.bat

if "%~1"=="" (
    python -m redcat.collection.redcat_scraper >> run_log.txt 2>&1
) else (
    python -m redcat.collection.redcat_scraper --token "%~1" >> run_log.txt 2>&1
)

echo %date% %time% - завершено с кодом %ERRORLEVEL% >> run_log.txt

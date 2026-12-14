@echo off
chcp 65001 >nul
cd /d %~dp0
title Проверки сборки RedCat Studio

echo === 1/3  Тесты (pytest tests) ===
python -m pytest tests -q
if errorlevel 1 goto :fail

echo.
echo === 2/3  Режим «только чтение» (selftest_readonly) ===
python -m redcat.tools.selftest_readonly
if errorlevel 1 goto :fail

echo.
echo === 3/3  Конфиги источников (--list-sources) ===
python -m redcat.collection.redcat_scraper --list-sources
if errorlevel 1 goto :fail

echo.
echo ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ. Можно работать и ставить автозапуск.
goto :end

:fail
echo.
echo ❌ ПРОВЕРКА НЕ ПРОЙДЕНА — см. текст выше, в сбор по расписанию
echo    такое выпускать нельзя.

:end
echo.
echo Нажмите любую клавишу, чтобы закрыть окно.
pause >nul
exit /b %ERRORLEVEL%

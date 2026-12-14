@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d %~dp0
title RedCat Stand

python -m redcat.stand %*

if errorlevel 1 (
    echo.
    echo ----------------------------------------------------------------
    echo RedCat Stand did not start.
    echo.
    echo Check:
    echo   1^) python is installed:  python --version   ^(Python 3.11 or newer^)
    echo   2^) data are collected:  reports\redcat_data.db exists,
    echo      otherwise run launcher.bat first to collect the data.
    echo.
    echo The stand needs no extra libraries, only Python itself.
    echo ----------------------------------------------------------------
    pause
)

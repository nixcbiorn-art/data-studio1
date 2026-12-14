@echo off
chcp 65001 >nul
cd /d %~dp0
title Вход в RedCat CRM

echo.
echo   Проверяю вход в CRM (crm.redcat.ai) по REDCAT_CRM_LOGIN
echo   и REDCAT_CRM_PASSWORD из .env.
echo.
echo   Токен печатается замаскированным: значение не выводится
echo   и не попадает в логи. Само по себе ничего не меняется —
echo   POST используется только для входа, данные читаются GET'ом.
echo.

python -m redcat.tools.crm_login %*

echo.
echo   Другие режимы:
echo     crm_login.bat --probe     показать структуру ответов CRM-ручек
echo     crm_login.bat --force     забыть кэш и зайти заново
echo     crm_login.bat --clear     удалить сохранённый токен
echo.
echo Нажмите любую клавишу, чтобы закрыть окно.
pause >nul

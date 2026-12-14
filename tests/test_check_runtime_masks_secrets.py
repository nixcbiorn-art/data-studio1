"""Диагностика окружения не имеет права печатать начало секрета.

`python -m redcat.tools.check_runtime` — инструмент, чей вывод копируют и
приносят «разбираться»: в чат, в тикет, скриншотом. Он печатал по каждому
параметру `.env` первые четыре символа значения (`v[:4] + "..."`), то есть для
`REDCAT_TOKEN`, `REDCAT_IMAP_PASSWORD`, `REDCAT_SMTP_PASSWORD` наружу уходил
кусом настоящий секрет. По четырем символам короткого пароля или префиксу токена
его восстанавливают быстрее, чем кажется, а «предупреждение» в выводе — не
защита.

Проверяемое поведение: секрет показывается как факт наличия (и длина), а
обычные настройки — как есть.
"""
from redcat.tools import check_runtime as cr


def test_secret_value_is_not_printed_even_a_prefix():
    token = "very_secret_token_1234567890"
    line = cr.render_line("REDCAT_API_TOKEN", token)
    assert token[:4] not in line, line
    assert "very" not in line, line
    assert "задан" in line and str(len(token)) in line, line


def test_secret_detected_by_name_hints():
    for key in ("REDCAT_TOKEN", "REDCAT_IMAP_PASSWORD", "SMPT_PASSPHRASE",
                "AWS_SECRET_ACCESS_KEY", "AUTH_HEADER"):
        line = cr.render_line(key, "s3cr3tvalue")
        assert "s3cr3t" not in line, f"{key} засветился: {line}"


def test_ordinary_setting_is_shown():
    line = cr.render_line("REDCAT_HOST", "api.redcat.ai")
    assert "api.redcat.ai" in line, line


def test_empty_secret_is_flagged_as_missing():
    line = cr.render_line("REDCAT_TOKEN", "")
    assert "пусто" in line, line


def test_env_report_masks_every_secret(tmp_path):
    text = ("# комментарий\n"
            "REDCAT_API_TOKEN=abcdef123456\n"
            "REDCAT_SOURCE_TIMEOUT=25\n"
            "REDCAT_IMAP_PASSWORD=\n")
    out = "\n".join(cr.env_report(text))
    assert "abcdef" not in out, out
    assert "25" in out, out
    assert "пусто" in out, out

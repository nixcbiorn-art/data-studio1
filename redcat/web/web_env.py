"""web_env — единый безопасный доступ к файлу .env.

Раньше пары `_read_env` / `_upsert_env` были скопированы в web_mail_settings,
web_mail_actions, web_mail_notify, web_mail_send и web_stream_mail. Здесь —
один вариант для всех модулей веб-студии.

Главное назначение — очистка значений при записи. Значение с переносом строки
внедрило бы в .env посторонний ключ, например
«imap.example.com\\nREDCAT_MAIL_ALLOW_DELETE=1», то есть одно нажатие «Сохранить»
включало бы удаление писем. Поэтому значение, которое нельзя уместить в одну
строку, отклоняем целиком.
"""
from __future__ import annotations

import os
import re
import threading

from redcat.web.web_config import ENV_FILE

# Имя ключа .env: латиница, цифры, подчёркивание; не может начинаться с цифры.
_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Запись файла с несколькими потоками (HTTP-поток + планировщик + IMAP-воркер).
_lock = threading.RLock()

# Символы, разрывающие строку .env.
_BAD_CHARS = ("\r", "\n", "\x00")


class EnvValueError(ValueError):
    """Значение нельзя безопасно записать в .env (одна строка — и точка)."""


def clean_env_value(value, key: str = "") -> str:
    """Возвращает однострочное значение для .env.

    Leading/trailing пробелы срезаются. Если внутри остались переносы строки
    или NUL — значение отклоняется: иначе в файл впишется чужой ключ.
    """
    s = "" if value is None else str(value)
    s = s.strip()
    if any(ch in s for ch in _BAD_CHARS):
        name = f" «{key}»" if key else ""
        raise EnvValueError(
            f"Знач{name} содержит перенос строки — так нельзя: "
            "в .env оказался бы посторонний ключ.")
    return s


def read_env() -> dict:
    """Читает .env в словарь. Пустые строки и комментарии пропускает."""
    out: dict = {}
    if not ENV_FILE.exists():
        return out
    text = ENV_FILE.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def upsert_env(updates: dict) -> dict:
    """Обновляет/дописывает ключи в .env, не трогая остальные строки.

    Каждый ключ проверяется на допустимое имя, каждое значение — на
    «одну строку» (см. clean_env_value). Файл пишется атомарно: сначала
    временный файл в той же папке, потом os.replace.
    """
    safe: dict = {}
    for key, value in (updates or {}).items():
        name = clean_env_value(key)
        if not _KEY_RE.match(name):
            raise EnvValueError(f"Недопустимое имя ключа: {key!r}")
        safe[name] = clean_env_value(value, name)

    with _lock:
        lines = []
        if ENV_FILE.exists():
            lines = ENV_FILE.read_text(
                encoding="utf-8", errors="replace").splitlines()
        seen = set()
        for i, line in enumerate(lines):
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k = s.split("=", 1)[0].strip()
            if k in safe:
                lines[i] = f"{k}={safe[k]}"
                seen.add(k)
        for k, v in safe.items():
            if k not in seen:
                lines.append(f"{k}={v}")

        tmp = ENV_FILE.with_name(ENV_FILE.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, ENV_FILE)
    return safe

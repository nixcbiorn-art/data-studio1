"""web_mail_task_keys — ключ переписки для задач из писем.

В mail_inbox нет References/In-Reply-To, поэтому тред определяется
нормализованной темой (Re:/Fwd: снимаются) и окном 14 дней.
Пустая тема ключуется отправителем и получателями — иначе все письма
без темы склеились бы в одну переписку.

Окно применяется при группировке: если между соседними письмами одной
темы прошло больше 14 дней, это уже новый тред (и может быть новая
задача). Это тот же fallback, что описан в MAIL-TASK-RULES.
"""
from __future__ import annotations

import re
from datetime import datetime

from redcat.web.web_mail_threads import normalize_subject

WINDOW_DAYS = 14
NO_SUBJECT_PREFIX = "no-subject"

_EMPTY_SUBJECTS = {
    "",
    "(без темы)",
    "без темы",
    "(no subject)",
    "no subject",
    "none",
}

# Для заголовка задачи: снимаем Re:/Fwd: и т.п., но сохраняем регистр
# и текст темы (в отличие от normalize_subject, который нижний регистр).
_TITLE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:re|fwd?|fw|ответ|пересл|otv|vs|тема)\s*"
    r"(?:\[\d+\]|\(\d+\))?\s*[:\-]\s*)+",
    re.I | re.UNICODE)
_SPACES_RE = re.compile(r"\s+", re.UNICODE)


def clean_subject(subject: str) -> str:
    """Тема для title задачи: без Re:/Fwd: и лишних пробелов."""
    s = str(subject or "").strip()
    prev = None
    while prev != s:
        prev = s
        s = _TITLE_PREFIX_RE.sub("", s)
    return _SPACES_RE.sub(" ", s).strip()


def parse_dt(value) -> datetime | None:
    """Строка даты из mail_inbox → naive datetime (или None)."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1]
    # Отбрасываем таймзону и доли секунды: сравнение идёт по локальному
    # времени писем, как оно лежит в выгрузке.
    try:
        return datetime.fromisoformat(s[:19])
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def thread_key_for(subject: str, from_addr: str = "",
                   to_addr: str = "") -> str:
    """Канонический ключ переписки для письма/задачи."""
    key = normalize_subject(subject or "")
    if key in _EMPTY_SUBJECTS:
        # Тему восстановить нельзя — держимся за участников. Для ответов
        # без темы это единственная доступная зацепка.
        sender = (from_addr or "").strip().lower()
        recipients = (to_addr or "").strip().lower()
        return f"{NO_SUBJECT_PREFIX}|{sender}|{recipients}"
    return key

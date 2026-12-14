"""tg_api — обёртки над Telegram Bot API (отправка, правка, callback, документы)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import requests
from redcat.bot.tg_common import (API, ENV, LOG, REQUEST_TIMEOUT,
                                  sanitize_exc_text)

# ──────────────────────────────────────────────────────────────
#  .env и конфиг
# ──────────────────────────────────────────────────────────────
def _read_env() -> dict:
    values: dict = {}
    if not ENV.exists():
        return values
    for line in ENV.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values

def _get_conf():
    env = _read_env()
    token = (env.get("TELEGRAM_BOT_TOKEN")
             or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (env.get("TELEGRAM_CHAT_ID")
               or os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    extra = (env.get("TELEGRAM_EXTRA_CHATS")
             or os.environ.get("TELEGRAM_EXTRA_CHATS") or "").strip()
    return token, chat_id, [c.strip() for c in extra.split(",") if c.strip()]

# ──────────────────────────────────────────────────────────────
#  Telegram API
# ──────────────────────────────────────────────────────────────
def _api_call(method: str, token: str, **payload) -> dict | None:
    url = f"{API}/bot{token}/{method}"
    try:
        r = requests.post(url, data=payload, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as e:
        LOG.warning("%s: %s: %s", method, type(e).__name__,
                    sanitize_exc_text(str(e)))
        return None
    try:
        data = r.json()
    except ValueError:
        LOG.warning("%s: ответ не JSON (HTTP %s)", method, r.status_code)
        return None
    if not data.get("ok"):
        LOG.warning("%s: Telegram отклонил: %s",
                    method, data.get("description"))
        return None
    return data

# Тег (<b>, </b>, <code …>, <br/>…>) или HTML-сущность (&amp;, &#39;…).
_HTML_TOKEN_RE = re.compile(r"<[^>]+>|&[a-zA-Z]+;|&#\d{1,5};")
_OPEN_TAG_RE = re.compile(r"^<([a-zA-Z][a-zA-Z0-9]*)(\s[^>]*)?>$")
_CLOSE_TAG_RE = re.compile(r"^</([a-zA-Z][a-zA-Z0-9]*)\s*>$")


def _tokenize_html(s: str) -> list[tuple[str, str]]:
    """Разбивает текст на [('text'|'tok', содержимое), …].

    Теги и сущности идут отдельными атомарными токенами — их нельзя
    разрывать между чанками. Обычный текст группится в куски.
    """
    out: list[tuple[str, str]] = []
    pos = 0
    for m in _HTML_TOKEN_RE.finditer(s):
        if m.start() > pos:
            out.append(("text", s[pos:m.start()]))
        out.append(("tok", m.group(0)))
        pos = m.end()
    if pos < len(s):
        out.append(("text", s[pos:]))
    return out


def _split_text(s: str, limit: int) -> list[str]:
    """Режет HTML-текст на чанки, не разрывая теги/сущности между ними.

    Telegram с parse_mode=HTML отвергает сообщение с незакрытым тегом,
    поэтому каждый чанк делаем самодостаточным: незакрытые в конце теги
    дописываем закрывающими, а в следующем чанке заново открываем. Границы
    режем только между токенами (тег/сущность) или внутри обычного текста.
    Если один кусок текста длиннее лимита и тег при этом открыт — для
    хвостовой части снимаем теги (strip), чтобы чанк остался валидным.
    """
    if not isinstance(s, str):
        s = str(s)
    if len(s) <= limit:
        return [s]

    tokens = _tokenize_html(s)
    chunks: list[str] = []
    cur: list[str] = []       # части текущего чанка
    cur_len = 0               # длина тела текущего чанка
    stack: list[tuple[str, str]] = []  # [(имя, полный открывающий тег)]

    def closes_len() -> int:
        return sum(len("</%s>" % name) for name, _ in stack)

    def open_prefix() -> str:
        return "".join(opentext for _, opentext in stack)

    def finalize():
        nonlocal cur, cur_len
        if cur or stack:
            chunks.append("".join(cur)
                          + "".join("</%s>" % n for n, _ in reversed(stack)))
        cur, cur_len = [], 0

    def start_next():
        # Продолжаем со reopened-тегов текущего чанка.
        pre = open_prefix()
        cur.append(pre)
        return len(pre)

    for kind, tok in tokens:
        if kind == "tok":
            m_open = _OPEN_TAG_RE.match(tok)
            m_close = _CLOSE_TAG_RE.match(tok)
            # Если токен откроет тег, в конце чанка понадобится парная
            # </…> — резервируем под неё место заранее.
            extra = len("</%s>" % m_open.group(1)) if m_open else 0
            cap = limit - closes_len() - extra
            # Атомарный токен: при переполнении закрываем чанк и продолжаем.
            if cur and cur_len + len(tok) > cap:
                finalize()
                cur_len = start_next()
            cur.append(tok)
            cur_len += len(tok)
            if m_open:
                stack.append((m_open.group(1), tok))
            elif m_close:
                name = m_close.group(1)
                for i in range(len(stack) - 1, -1, -1):
                    if stack[i][0] == name:
                        del stack[i]
                        break
            # Самозакрывающийся/одиночный тег (<br>, <hr>) стек не трогает.
            continue

        # Кусок обычного текста — можно рвать где угодно (лучше по пробелу).
        seg = tok
        while seg:
            cap = limit - closes_len()
            avail = cap - cur_len
            if avail <= 0:
                finalize()
                cur_len = start_next()
                avail = (limit - closes_len()) - cur_len
            take = min(len(seg), max(avail, 0))
            if take == 0:
                # Лимит съеден открытыми тегами — валидный чанк собрать
                # нельзя; снимаем теги и отдаём текст плоским куском.
                plain = _strip_tags(seg)
                step = max(limit, 1)
                for i in range(0, len(plain), step):
                    chunks.append(plain[i:i + step])
                seg = ""
                continue
            if take < len(seg):
                sp = seg.rfind(" ", 0, take)
                if sp > 0:
                    take = sp + 1
            cur.append(seg[:take])
            cur_len += take
            seg = seg[take:]
            if seg:
                finalize()
                cur_len = start_next()

    finalize()
    return [c for c in chunks if c] or [s[:limit]]


def _strip_tags(s: str) -> str:
    """Убирает теги и раскрывает базовые сущности (запас при переполнении)."""
    out = _HTML_TOKEN_RE.sub("", s)
    return (out.replace("&amp;", "&").replace("&lt;", "<")
            .replace("&gt;", ">").replace("&quot;", '"'))

def send_message(token: str, chat_id: str, text: str,
                 parse_mode: str | None = "HTML",
                 reply_markup: dict | None = None) -> bool:
    chunks = _split_text(text, 4000)
    ok_all = True
    for i, chunk in enumerate(chunks):
        payload = {"chat_id": chat_id, "text": chunk,
                   "disable_web_page_preview": "true"}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        # reply_markup — только на первой части, чтобы не дублировать.
        if reply_markup and i == 0:
            payload["reply_markup"] = json.dumps(reply_markup)
        ok_all &= bool(_api_call("sendMessage", token, **payload))
    return ok_all

def edit_message_text(token: str, chat_id: str, message_id: int, text: str,
                      reply_markup: dict | None = None) -> bool:
    # 4096 — жёсткий лимит Telegram на текст сообщения. Режем так же,
    # как sendMessage (без разрыва тегов); хвост, не влезший в редактируемое
    # сообщение, уходит отдельными сообщениями, чтобы не терялся.
    chunks = _split_text(text, 4096)
    head = chunks[0] if chunks else ""
    payload = {"chat_id": chat_id, "message_id": message_id,
               "text": head, "parse_mode": "HTML",
               "disable_web_page_preview": "true"}
    if reply_markup is not None:
        payload["reply_markup"] = json.dumps(reply_markup)
    ok = bool(_api_call("editMessageText", token, **payload))
    for extra in chunks[1:]:
        ok &= send_message(token, chat_id, extra, parse_mode="HTML")
    return ok

_SILENT_CALLBACK_ERRORS = (
    "query is too old",
    "response timeout expired",
    "query ID is invalid",
    "message is not modified",
)

def answer_callback(token: str, cb_id: str, text: str = "") -> None:
    """Отвечает на callback. Молча глотает «устаревшие» ошибки."""
    payload = {"callback_query_id": cb_id}
    if text:
        payload["text"] = text
    url = f"{API}/bot{token}/answerCallbackQuery"
    try:
        r = requests.post(url, data=payload, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as e:
        LOG.warning("answerCallbackQuery: %s: %s", type(e).__name__,
                    sanitize_exc_text(str(e)))
        return
    try:
        data = r.json()
    except ValueError:
        return
    if data.get("ok"):
        return
    desc = str(data.get("description") or "")
    for frag in _SILENT_CALLBACK_ERRORS:
        if frag in desc:
            LOG.debug("answerCallbackQuery: %s (тихо)", desc)
            return
    LOG.warning("answerCallbackQuery: %s", desc)

def send_document(token: str, chat_id: str, path: Path,
                  caption: str = "") -> bool:
    if not path.exists():
        return False
    url = f"{API}/bot{token}/sendDocument"
    try:
        with path.open("rb") as fh:
            r = requests.post(url, data={
                "chat_id": chat_id, "caption": caption[:1000],
                "parse_mode": "HTML",
            }, files={"document": (path.name, fh)}, timeout=60)
    except requests.RequestException as e:
        LOG.warning("sendDocument: %s: %s", type(e).__name__,
                    sanitize_exc_text(str(e)))
        return False
    try:
        data = r.json()
    except ValueError:
        return False
    if not data.get("ok"):
        LOG.warning("sendDocument: %s", data.get("description"))
        return False
    return True

def _html_escape(s) -> str:
    return (str(s or "").replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))

# ──────────────────────────────────────────────────────────────
#  Обработчик команд
# ──────────────────────────────────────────────────────────────
def _reply(token: str, chat_id: str, text: str,
           reply_markup: dict | None = None) -> None:
    send_message(token, chat_id, text, parse_mode="HTML",
                 reply_markup=reply_markup)
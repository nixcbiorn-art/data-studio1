"""tg_bot.py — Telegram-бот для отчётов по проблемным ЖК.
=========================================================
С кнопками:

  • Reply-клавиатура снизу — постоянные кнопки основных команд.
  • Inline-кнопки под /top, /find, /filter — каждая ЖК кликабельна,
    ведёт в карточку. Клик меняет текущее сообщение.

Запуск:
    python -m redcat.bot.tg_bot
    python -m redcat.bot.tg_bot --watch
    python -m redcat.bot.tg_bot --send-only "текст"

Требуется:
    pip install requests"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
import requests
from redcat.bot.tg_api import _api_call, _get_conf, _html_escape, answer_callback, send_document, send_message
from redcat.bot.tg_callbacks import handle_callback
from redcat.bot.tg_commands import handle_command
from redcat.bot.tg_common import API, BOT_STARTED_AT, LOG, POLL_TIMEOUT, REPORTS, STATE, WATCH_BASELINE_MTIME_OFFSET, WATCH_INTERVAL, bot_users, log_startup_environment, sanitize_exc_text
from redcat.bot import tg_common
from redcat.bot.tg_reports import build_report_caption
from redcat.bot.tg_ui import main_keyboard

# ──────────────────────────────────────────────────────────────
#  Long polling
# ──────────────────────────────────────────────────────────────
def _state_bak() -> "os.PathLike":
    """Резервная копия предыдущего состояния: <name>.json.bak."""
    return STATE.with_name(STATE.name + ".bak")

def _read_state_file(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        LOG.debug("состояние %s не прочитано: %s", path.name, e)
        return None
    return data if isinstance(data, dict) else None

def _load_state() -> dict:
    """offset поллинга; при обрыве основной записи — из .bak.

    Потерять offset дешевле всего: getUpdates с offset=0 приносит весь
    накопившийся суточный очередь, и бот повторно выполняет команды
    (/run, /report, гашение приглашений) от уже отвеченных сообщений.
    """
    for candidate, label in ((STATE, "основной"), (_state_bak(), "резервный")):
        if not candidate.exists():
            continue
        data = _read_state_file(candidate)
        if data is None:
            continue
        if candidate != STATE:
            LOG.error("offset поллинга восстановлен из %s-копии: "
                      "основной файл %s повреждён", label, candidate.name)
        return data
    return {"offset": 0}

def _read_offset(state: dict) -> int:
    """offset из состояния: битое значение → 0, но не исключение наружу."""
    raw = (state or {}).get("offset")
    try:
        n = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        LOG.warning("offset в tg_bot_state.json не число (%r) — начинаем с 0",
                    raw)
        return 0
    return n if n > 0 else 0

def _save_state(state: dict) -> bool:
    """Атомарная запись: temp + os.replace, предыдущий файл — в .bak."""
    tmp = None
    try:
        if STATE.exists() and _read_state_file(STATE) is not None:
            try:
                os.replace(STATE, _state_bak())
            except OSError as e:
                LOG.warning("Резервная копия состояния не создана: %s", e)
        fd, tmp = tempfile.mkstemp(dir=str(STATE.parent),
                                   prefix="." + STATE.name + ".",
                                   suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, STATE)
        tmp = None
        return True
    except OSError as e:
        LOG.error("%s не записан: %s", STATE.name, e)
        return False
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

# Семейства inline-кнопок, которым соответствует команда (для can_run).
_CB_CMD_MAP = {
    "set": "/settings",
    "html": "/html",
    "fill": "/fill",
    "mail": "/mail",
}

def _callback_allowed(from_id: str, cb_chat_id: str, data: str) -> bool:
    """Разрешено ли нажавшему inline-кнопку — по его from.id, не по чату.

    В групповом чате сообщение принадлежит группе, но нажать кнопку может
    любой её участник. Сверяем именно нажавшего (from.id) с системой доступа:
    read-only кнопки (карточка ЖК, «назад») — любому известному пользователю,
    кнопки-команды (настройки/запуск/html/fill/почта) — по can_run для
    соответствующей команды. Чужому отказываем.
    """
    if bot_users is None:
        return True
    if not from_id:
        return False
    # Приватный чат: нажавший и есть владелец чата. Если чат в env-списке,
    # пускаем даже когда он вдруг ещё не в bot_users (роль проставится позже).
    role = bot_users.get_role(from_id)
    if role is None:
        return False
    if not data:
        return True
    prefix = data.split(":", 1)[0]
    # Просмотр карточки и «назад» — только чтение, доступны любому в списке.
    if prefix == "jc" or data == "back":
        return True
    cmd = _CB_CMD_MAP.get(prefix)
    # Кнопка «▶️ Запустить» внутри настроек — это /run, а не /settings.
    if prefix == "set" and data.split(":", 2)[1:2] == ["run"]:
        cmd = "/run"
    if not cmd:
        return True
    ok, _reason = bot_users.can_run(from_id, cmd)
    return ok

def _dispatch_update(token: str, upd: dict, allowed_chats: set) -> None:
    """Обрабатывает одно обновление. Исключения наружу не выпускаем:
    один кривой апдейт не должен вешать весь цикл поллинга."""

    # 1. Inline-кнопки.
    cb = upd.get("callback_query")
    if cb:
        chat = (cb.get("message") or {}).get("chat") or {}
        cb_chat_id = str(chat.get("id") or "")
        # Пускаем апдейт, если чат в env-списке ИЛИ это известный
        # боту пользователь: приглашённые (/start <код>) попадают в
        # bot_users, но их нет в allowed_chats — без этой «или» их
        # кнопки блокировались бы на поллинге.
        _cb_known = (bot_users is not None
                     and bot_users.get_role(cb_chat_id) is not None)
        if allowed_chats and cb_chat_id not in allowed_chats \
                and not _cb_known:
            LOG.warning("callback от %s — не разрешён", cb_chat_id)
            return
        # В групповом чате кнопки видны всем участникам — сверяем
        # нажавшего (from.id), а не только чат, иначе посторонний
        # нажал бы /settings, /run, /html.
        from_id = str((cb.get("from") or {}).get("id") or "")
        if not _callback_allowed(from_id, cb_chat_id,
                                 cb.get("data") or ""):
            LOG.warning("callback от %s (чат %s) — нет прав",
                        from_id, cb_chat_id)
            answer_callback(token, cb.get("id") or "",
                            "⛔ Недостаточно прав.")
            return
        handle_callback(token, cb)
        return

    # 2. Обычные сообщения.
    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    text = msg.get("text") or ""
    if not chat_id or not text:
        return
    # Пускаем апдейт, если чат в env-списке ИЛИ chat_id есть в
    # bot_users как пользователь. Иначе приглашённые через /start <код>
    # (попадают в bot_users, но не в allowed_chats) блокировались бы
    # здесь и до handle_command не доходили.
    _msg_known = (bot_users is not None
                  and bot_users.get_role(chat_id) is not None)
    if allowed_chats and chat_id not in allowed_chats \
            and not _msg_known:
        # Deep-ссылка приглашения (/start <код>) от неизвестного чата
        # пропускаем к handle_command: там идёт собственная проверка
        # bot_users (use_invite / add_pending). Без этого приглашения
        # не погашались бы вообще.
        if not (bot_users is not None
                and text.strip().startswith("/start")
                and len(text.split(maxsplit=1)) > 1):
            LOG.warning("сообщение от %s — не в списке разрешённых",
                        chat_id)
            return
    handle_command(token, chat_id, text,
                   role=(bot_users.get_role(chat_id)
                         if bot_users else "viewer"))

def poll_loop(token: str, allowed_chats: set) -> None:
    state = _load_state()
    offset = _read_offset(state)
    me = _api_call("getMe", token)
    if not me:
        print("❌ Токен не принят Telegram.")
        LOG.error("getMe отклонил токен")
        return
    username = ((me.get("result") or {}).get("username")) or "?"
    tg_common._BOT_USERNAME = username
    print(f"🤖 Бот @{username} запущен (long polling).")
    # Роли для тех, кто из окружения.
    # chat_id в poll_loop появляется только внутри цикла обработки
    # сообщений. Здесь берём его из окружения напрямую.
    #
    # TELEGRAM_CHAT_ID     → admin (владелец)
    # TELEGRAM_EXTRA_CHATS → viewer (гости, только чтение)
    _main_chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if bot_users is not None and _main_chat:
        if bot_users.get_role(_main_chat) is None:
            bot_users.ensure_admin(_main_chat)
            LOG.info("TELEGRAM_CHAT_ID добавлен как admin: %s",
                     _main_chat)
    # Гости из extra — viewer, если их ещё нет.
    _extra_raw = (os.environ.get("TELEGRAM_EXTRA_CHATS") or "").strip()
    if bot_users is not None and _extra_raw:
        for _cid in [x.strip() for x in _extra_raw.split(",") if x.strip()]:
            if _cid == _main_chat:
                continue
            if bot_users.get_role(_cid) is None:
                bot_users.add_user(_cid, "viewer")
                LOG.info("TELEGRAM_EXTRA_CHATS: %s → viewer", _cid)
    log_startup_environment()
    LOG.info("Бот @%s запущен", username)

    # Уведомление о запуске + устанавливаем клавиатуру снизу.
    try:
        msg = (f"🤖 <b>Бот @{_html_escape(username)} запущен</b>\n"
               f"Время: {BOT_STARTED_AT:%d.%m.%Y %H:%M:%S}\n"
               f"Снизу — кнопки основных команд.")
        for cid in allowed_chats:
            send_message(token, cid, msg, parse_mode="HTML",
                         reply_markup=main_keyboard(
                             bot_users.get_role(cid) or "viewer"
                             if bot_users else "viewer"))
    except Exception as e:
        LOG.warning("не удалось отправить уведомление о старте: %s", e)

    while True:
        try:
            r = requests.get(
                f"{API}/bot{token}/getUpdates",
                params={"offset": offset, "timeout": POLL_TIMEOUT,
                        "allowed_updates": json.dumps(
                            ["message", "edited_message", "callback_query"])},
                timeout=POLL_TIMEOUT + 10)
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            # str(e) содержит полный URL с токеном — чистим перед логом.
            LOG.warning("getUpdates: %s: %s", type(e).__name__,
                        sanitize_exc_text(str(e)))
            time.sleep(3)
            continue
        if not isinstance(data, dict) or not data.get("ok"):
            LOG.warning("getUpdates: %s",
                        data.get("description") if isinstance(data, dict)
                        else f"неожиданный ответ ({type(data).__name__})")
            time.sleep(3)
            continue

        for upd in data.get("result") or []:
            # update_id отсутствует в битом ответе API — без проверки KeyError
            # обрывал цикл, и бот замолкал навсегда без единой ошибки для
            # пользователя.
            uid = upd.get("update_id") if isinstance(upd, dict) else None
            if not isinstance(uid, int):
                LOG.warning("getUpdates: апдейт без update_id пропущен: %s",
                            sanitize_exc_text(repr(upd))[:160])
                continue
            offset = uid + 1
            state["offset"] = offset
            _save_state(state)
            try:
                _dispatch_update(token, upd, allowed_chats)
            except Exception as e:
                LOG.exception("апдейт %s: %s: %s", uid, type(e).__name__,
                              sanitize_exc_text(str(e)))

# ──────────────────────────────────────────────────────────────
#  Watch
# ──────────────────────────────────────────────────────────────
def watch_loop(token: str, chat_ids: list, baseline_ts: float) -> None:
    LOG.info("Следим за %s (каждые %d сек).", REPORTS, WATCH_INTERVAL)
    seen: set = set()
    while True:
        try:
            for md in REPORTS.glob("problem_jc_*.md"):
                if md.name in seen:
                    continue
                try:
                    mtime = md.stat().st_mtime
                except OSError:
                    continue
                if mtime <= baseline_ts:
                    seen.add(md.name)
                    continue
                seen.add(md.name)
                LOG.info("новый отчёт: %s", md.name)
                caption = build_report_caption(md)
                for cid in chat_ids:
                    send_document(token, cid, md, caption=caption)
                    csv = md.with_suffix(".csv")
                    if csv.exists():
                        send_document(token, cid, csv,
                                      caption="Проблемы (CSV)")
        except Exception as e:
            LOG.warning("watch: %s: %s", type(e).__name__, e)
        time.sleep(WATCH_INTERVAL)

# ──────────────────────────────────────────────────────────────
#  main
# ──────────────────────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser(description="Telegram-бот для проблемных ЖК")
    ap.add_argument("--send-only", metavar="TEXT")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--chat", default=None)
    ap.add_argument("--token", default=None)
    args = ap.parse_args()

    token, chat_id, extra = _get_conf()
    if args.token:
        token = args.token.strip()
    if args.chat:
        chat_id = args.chat.strip()

    if not token:
        print("❌ TELEGRAM_BOT_TOKEN не задан в .env или через --token.")
        return 1

    if args.send_only:
        if not chat_id:
            print("❌ TELEGRAM_CHAT_ID не задан.")
            return 1
        ok = send_message(token, chat_id, args.send_only, parse_mode=None)
        print("✅ отправлено" if ok else "❌ не отправлено")
        return 0 if ok else 1

    if not chat_id:
        print("❌ TELEGRAM_CHAT_ID не задан.")
        return 1

    allowed = {chat_id} | set(extra)
    baseline = time.time() - WATCH_BASELINE_MTIME_OFFSET

    if args.watch:
        threading.Thread(target=watch_loop,
                         args=(token, list(allowed), baseline),
                         daemon=True).start()

    try:
        poll_loop(token, allowed)
    except KeyboardInterrupt:
        print("\nОстановлено.")
        LOG.info("Остановлено пользователем (Ctrl+C)")
    return 0

if __name__ == "__main__":
    from redcat.core import safe_stdout
    safe_stdout.enable()
    sys.exit(main())
"""
РЕЗЕРВНЫЕ КОПИИ БАЗ И ИХ ЦЕЛОСТНОСТЬ
=====================================
В приложении четыре базы, и две из них пересоздаёт сборщик, а одна
(studio.db) содержит только то, что человек делал руками: правки ячеек,
заметки, теги, сохранённые виды. Потеря studio.db невосстановима ничем —
её нечем перекачать.

Что здесь есть
--------------
`create` — копия через `sqlite3` backup API (файл «как есть» нельзя снять
с живой базы в WAL: получишь смешанный по времени снимок), с манифестом
(размер + sha256 + число таблиц). `verify` — сверка контрольной суммы и
`PRAGMA integrity_check`. `restore_plan`/`restore` — восстановление,
причём план отдельно: перед заменой текущая копия сохраняется рядом.

Чего здесь намеренно нет
------------------------
Авто-удаления старых копий. `prune_plan` только перечисляет кандидатов;
стирается исключительно по явному `confirm=True` от вызывающего. Приложение
не имеет права тихо сокращать чужие бэкапы — «оставить десять последних»
означает удалить всё, что дороже.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

MANIFEST_NAME = "manifest.json"
INTEGRITY_OK = "ok"


def _now() -> datetime:
    return datetime.now()


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y%m%d_%H%M%S")


def sha256_of(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _table_count(path) -> int | None:
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        return int(conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0])
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _backup_one(source, dest) -> tuple:
    """(ok, reason). Файл-копия на dest."""
    if not Path(str(source)).exists():
        return False, "файла базы ещё нет — сбор или работа с интерфейсом не запускались"
    try:
        src = sqlite3.connect(str(source))
    except sqlite3.Error as e:
        return False, f"не открыть исходник: {type(e).__name__}: {e}"
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    except sqlite3.Error as e:
        return False, f"копирование не удалось: {type(e).__name__}: {e}"
    finally:
        src.close()
    return True, None


def create(out_dir, bases, label="", moment=None) -> dict:
    """bases: [(имя, путь), ...] — копия каждой базы в свой файл.

    Возвращает частичный успех как успех: если одной базы нет, остальные
    всё равно скопированы, а пропущенная названа причиной. Молча
    «скопировано 3 из 4» было бы хуже, чем падение.
    """
    moment = moment or _now()
    folder = Path(str(out_dir))
    folder.mkdir(parents=True, exist_ok=True)
    stamp = _stamp(moment)
    taken: list = []
    skipped_items: list = []
    for name, path in bases:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in str(name))
        dest = folder / f"{safe}_{stamp}.db"
        ok, reason = _backup_one(path, dest)
        if not ok:
            if dest.exists():
                dest.unlink()
            skipped_items.append({"name": name, "source": str(path),
                                  "reason": reason,
                                  "kind": "empty" if "ещё нет" in (reason or "")
                                  else "broken"})
            continue
        taken.append({"name": name, "file": dest.name, "source": str(path),
                      "size": dest.stat().st_size, "sha256": sha256_of(dest),
                      "tables": _table_count(dest)})
    manifest = {"taken_at": moment.isoformat(timespec="seconds"),
                "label": label or "", "stamp": stamp,
                "items": taken, "skipped": skipped_items}
    (folder / f"{stamp}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"stamp": stamp, "dir": str(folder), "copied": len(taken),
            "skipped_count": len(skipped_items), "items": taken,
            "skipped": skipped_items, "total_bytes": sum(i["size"] for i in taken),
            "manifest": f"{stamp}.json"}


def _manifests(out_dir) -> list:
    folder = Path(str(out_dir))
    if not folder.is_dir():
        return []
    files = sorted(folder.glob("*.json"), reverse=True)
    out = []
    for f in files:
        if f.name == MANIFEST_NAME:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(data, dict) and "items" in data:
            data["_manifest_file"] = f.name
            out.append(data)
    return out


def list_backups(out_dir) -> dict:
    """Что лежит в папке: манифесты + файлы без манифеста (их не удаляем молча)."""
    folder = Path(str(out_dir))
    manifests = _manifests(folder)
    known = {i["file"] for m in manifests for i in m.get("items", [])}
    stray = []
    if folder.is_dir():
        stray = sorted(p.name for p in folder.glob("*.db") if p.name not in known)
    return {"available": folder.is_dir(),
            "dir": str(folder),
            "sets": [{"stamp": m.get("stamp"), "taken_at": m.get("taken_at"),
                      "label": m.get("label"), "items": m.get("items"),
                      "skipped": m.get("skipped", []),
                      "total_bytes": sum(int(i.get("size") or 0)
                                         for i in m.get("items", []))}
                     for m in manifests],
            "orphan_files": stray,
            "note": (f"файлов копий без манифеста: {len(stray)} — они не"
                     f" создавались этим инструментом, удалять их не будем")
            if stray else None}


def verify(out_dir, stamp=None) -> dict:
    """Контрольная сумма + integrity_check каждой копии из манифеста."""
    folder = Path(str(out_dir))
    manifests = [m for m in _manifests(folder) if not stamp or m.get("stamp") == stamp]
    if not manifests:
        return {"ok": False, "checked": 0,
                "reason": "резервных копий в папке нет — сначала создайте",
                "reason_kind": "empty", "problems": []}
    problems: list = []
    checked = 0
    for manifest in manifests:
        for item in manifest.get("items", []):
            path = folder / item["file"]
            if not path.exists():
                problems.append({"file": item["file"],
                                 "reason": "файл копии исчез с диска",
                                 "kind": "broken"})
                continue
            checked += 1
            actual = sha256_of(path)
            if actual != item.get("sha256"):
                problems.append({"file": item["file"],
                                 "reason": "содержимое не совпадает с манифестом"
                                           " (база менялась после копирования?)",
                                 "kind": "broken"})
                continue
            integrity = INTEGRITY_OK
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                try:
                    integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
                finally:
                    conn.close()
            except sqlite3.Error as e:
                integrity = f"не открыть: {type(e).__name__}: {e}"
            if integrity != INTEGRITY_OK:
                problems.append({"file": item["file"],
                                 "reason": f"целостность: {integrity}",
                                 "kind": "broken"})
    return {"ok": not problems, "checked": checked, "problems": problems,
            "sets": len(manifests)}


def restore_plan(out_dir, stamp, name, target) -> dict:
    """Что произойдёт при восстановлении. Ничего не меняет."""
    folder = Path(str(out_dir))
    item = None
    for manifest in _manifests(folder):
        if manifest.get("stamp") == stamp:
            item = next((i for i in manifest.get("items", [])
                         if i["name"] == name), None)
            break
    if item is None:
        return {"ok": False, "reason": f"копии «{name}» со штампом {stamp} нет",
                "reason_kind": "broken"}
    source = folder / item["file"]
    if not source.exists():
        return {"ok": False, "reason": "файла копии нет на диске",
                "reason_kind": "broken"}
    tgt = Path(str(target))
    current = {"exists": tgt.exists(),
               "size": tgt.stat().st_size if tgt.exists() else 0,
               "sha256": sha256_of(tgt) if tgt.exists() else None}
    return {"ok": True, "copy": item["file"], "stamp": stamp, "name": name,
            "target": str(tgt), "would_overwrite": current["exists"],
            "current": current,
            "safety_copy": f"pre_restore_{name}_{_stamp(_now())}.db",
            "requires": "confirm"}


def restore(out_dir, stamp, name, target, confirm=False, moment=None) -> dict:
    """Восстановление копии на место. Без confirm=True — только план.

    Живая база перед заменой копируется в ту же папку: откат ошибки
    восстановления должен быть возможен без резервной копии «на всякий
    случай, которая не сработала».
    """
    plan = restore_plan(out_dir, stamp, name, target)
    if not plan.get("ok"):
        return plan
    if not confirm:
        return {"planned": True, "written": False, **plan,
                "reason": "восстановление перезапишет файл — нужен"
                          " подтверждённый запуск (confirm=True)"}
    folder = Path(str(out_dir))
    moment = moment or _now()
    target_path = Path(str(target))
    if target_path.exists():
        safety = folder / f"pre_restore_{name}_{_stamp(moment)}.db"
        ok, reason = _backup_one(target_path, safety)
        if not ok:
            return {"written": False, "reason": f"живую базу не скопировать"
                                                f" для отката: {reason}",
                    "kind": "broken"}
        safety_info = safety.name
    else:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        safety_info = None
    ok, reason = _backup_one(folder / plan["copy"], target_path)
    if not ok:
        return {"written": False, "reason": reason, "kind": "broken"}
    written = {"written": True, "target": str(target_path),
               "safety_copy": safety_info, "restored_from": plan["copy"],
               "at": moment.isoformat(timespec="seconds")}
    manifest = {"taken_at": moment.isoformat(timespec="seconds"),
                "label": f"копия живая перед восстановлением {name}",
                "stamp": f"pre_restore_{_stamp(moment)}",
                "items": ([{"name": f"pre_restore:{name}",
                            "file": safety_info, "source": str(target_path),
                            "size": (folder / safety_info).stat().st_size,
                            "sha256": sha256_of(folder / safety_info),
                            "tables": _table_count(folder / safety_info)}]
                          if safety_info else []),
                "skipped": [], "action": "restore",
                "restored": {"name": name, "copy": plan["copy"],
                             "target": str(target_path)}}
    (folder / f"{manifest['stamp']}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return written


def prune_plan(out_dir, keep=5, moment=None) -> dict:
    """Кандидаты на удаление — только список. Ничего не стирается.

    `keep` считает НАБОРЫ (по штампу), а не файлы: набор из трёх баз
    должен либо жить целиком, либо умирать целиком — иначе «восстановить
    среду» станет «восстановить две базы из трёх».
    """
    moment = moment or _now()
    sets = list_backups(out_dir)["sets"]
    keep = max(1, int(keep or 1))
    candidates = [s["stamp"] for s in sets[keep:]]
    return {"keep_sets": keep, "total_sets": len(sets),
            "kept": [s["stamp"] for s in sets[:keep]],
            "candidates": candidates,
            "bytes_reclaimable": sum(int(s.get("total_bytes") or 0)
                                     for s in sets[keep:]),
            "deleted": False,
            "note": ("удаление не выполнено: резервные копии стираются"
                     " только по явному подтверждению"
                     if candidates else "удалять нечего")}


def prune(out_dir, keep=5, confirm=False, moment=None) -> dict:
    plan = prune_plan(out_dir, keep=keep, moment=moment)
    if not plan["candidates"]:
        return {**plan, "removed": []}
    if not confirm:
        return {**plan, "removed": [],
                "reason": "подтвердите удаление (confirm=True)"}
    folder = Path(str(out_dir))
    removed: list = []
    for stamp in plan["candidates"]:
        manifest = next((m for m in _manifests(folder) if m.get("stamp") == stamp),
                        None)
        files = []
        if manifest:
            files = [folder / i["file"] for i in manifest.get("items", [])]
            files.append(folder / manifest["_manifest_file"])
        for path in files:
            if path.exists():
                path.unlink()
                removed.append(path.name)
    return {**plan, "removed": removed, "deleted": True}

"""scrape_snapshot — снимки данных и их сравнение."""
from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from redcat.collection.scrape_config import HISTORY_DIR
from redcat.collection.scrape_dedup import row_key


# ──────────────────────────────────────────────────────────────
#  СНАПШОТЫ И СРАВНЕНИЕ
# ──────────────────────────────────────────────────────────────
def _bak_path(path: Path) -> Path:
    # Резервная копия предыдущего снимка: <name>.json.bak.
    return path.with_name(path.name + ".bak")


def load_snapshot(name):
    """Читает снимок; при повреждённом основном файле — из .bak.

    Молча вернуть {} при JSONDecodeError означало бы «базы сравнения нет»,
    is_first_run соврал бы, а свежий полный снимок затёр бы улики. Поэтому
    падаем на резервную копию и громко логируем это.
    """
    path = HISTORY_DIR / f"{name}.json"
    for candidate, label in ((path, "основной"),
                             (_bak_path(path), "резервный")):
        if not candidate.exists():
            continue
        try:
            with open(candidate, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logging.warning("Снапшот %s (%s файл) не прочитан: %s",
                            name, label, e)
            continue
        if candidate != path:
            logging.error("Снапшот %s восстановлен из %s-копии: основной "
                          "файл повреждён", name, label)
        return data
    return {}


def save_snapshot(name, snapshot):
    """Атомарная запись: temp + os.replace, предыдущий файл — в .bak.

    open(...,"w")+json.dump не атомарны: обрыв в середине дампа оставляет
    обрезанный JSON. Поэтому пишем во временный файл в том же каталоге и
    переключаем его через os.replace. OSError не выпускаем наружу — прогон
    уже перезаписал SQLite и не должен падать из-за снапшота; возвращаем
    False как сигнал, который вызывающий вправе проигнорировать.
    """
    path = HISTORY_DIR / f"{name}.json"
    bak = _bak_path(path)
    tmp = None
    try:
        # Сохраняем предыдущий снимок как .bak до замены основного файла.
        if path.exists():
            try:
                os.replace(path, bak)
            except OSError as e:
                logging.warning("Резервная копия %s не создана: %s", name, e)
        fd, tmp = tempfile.mkstemp(dir=str(HISTORY_DIR),
                                   prefix=f".{name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, default=str)
        os.replace(tmp, path)
        tmp = None
        return True
    except OSError as e:
        logging.error("Снапшот %s не записан: %s", name, e)
        return False
    finally:
        # Не оставляем осиротевших временных файлов при неудаче.
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def compare_snapshots(old, new_rows, spec):
    """Возвращает (changes, new_snapshot, id_less).

    id_less — сколько строк НЕ попали в снапшот из-за отсутствия id
    (раньше они исключались молча). Вызывающий обязан показать это число
    в итоге запуска: без id строка не участвует в сравнении и её
    исчезновение не будет замечено.
    """
    label = spec.title or spec.key
    new_snap, id_less = {}, 0
    for r in new_rows:
        # Тот же ключ, что у дедупа: иначе строки с повторяющимся id
        # (регламент × ЖК) схлопнутся и в снапшоте, и изменения
        # перестанут быть видны.
        rid = row_key(r, spec)
        if rid is None:
            id_less += 1
            continue
        new_snap[rid] = r
    old_ids, new_ids = set(old), set(new_snap)
    changes = []

    for rid in sorted(new_ids - old_ids):
        changes.append({"Категория": f"{label}: Новая запись", "ID": rid,
                        "Название": new_snap[rid].get(spec.name_field),
                        "Поле": "", "Было": "", "Стало": ""})
    for rid in sorted(old_ids - new_ids):
        changes.append({"Категория": f"{label}: Запись пропала", "ID": rid,
                        "Название": old[rid].get(spec.name_field),
                        "Поле": "", "Было": "", "Стало": ""})
    for rid in sorted(old_ids & new_ids):
        for fld in spec.track_fields:
            o, n = old[rid].get(fld), new_snap[rid].get(fld)
            if str(o) != str(n):
                changes.append({"Категория": f"{label}: Изменение поля", "ID": rid,
                                "Название": new_snap[rid].get(spec.name_field),
                                "Поле": fld, "Было": o, "Стало": n})
    if id_less:
        logging.warning("[%s] %d строк(а) без '%s' — в снапшот не попали, "
                        "сравнение по ним невозможно",
                        spec.key, id_less, spec.id_field)
    return changes, new_snap, id_less

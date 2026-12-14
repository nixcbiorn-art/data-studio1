"""hc_rekey — возвращает квартирам связь с ЖК после переезда платформы.

Переезд 20.10.2026 поменял не только адрес ручки, но и ключи: у портала ЖК
были числовые `id` (`770`), у шлюза кабинета — UUID
(`00647f76-348f-4987-9e59-9834f4da44dc`), и числовое поле в старом снимке
больше ни с чем не связывается. Проверено живым запросом: `JOIN apartments →
housing_complexes` на несвязанной базе даёт 0 строк, поэтому карточки ЖК
пустые, `hc_crosscheck` рисует «у 1367 ЖК нет ни одной квартиры», а отчёты по
застройщикам (`redcat.reporting.ss_developers`) и фильтры витрины, которые
идут по `housing_complex_id`, теряют квартиры целиком.

Мост — экспорт портала от 19.10 (`exports/housing_complexes.csv`): в нём у
каждого ЖК есть и числовой `id`, и `uuid`, и этот `uuid` = id того же ЖК на
шлюзе (проверено: все 1273 старые записи присутствуют в новом каталоге).
Того же эффекта от свежей сборки с шлюза добьёшься другим путём —
`fast_apartments_by_hc` клеймит строку UUID-родителя сразу, — поэтому здесь
важно правило, а не результат: **значение, похожее на UUID, не трогаем**.
Скрипт идемпотентен, его можно гонять после каждого прогона, пока в таблице
лежат строки старого снимка.

Старое числовое значение не выбрасываем: оно уезжает в
`housing_complex_legacy_id`, чтобы историю и правки студии всегда можно было
довести до исходного id.

    python -m redcat.collection.hc_rekey [--dry-run]
        [--db reports/redcat_data.db] [--export exports/housing_complexes.csv]

    python -m redcat.collection.hc_rekey --labels-only
        только добрать квартирам `housing_complex_name` и `developer_name` из
        справочника ЖК — без пересвязки (чистка снимка, который студии
        отвечает HTTP 400 «нет колонки «housing_complex_name»»).
"""
from __future__ import annotations

import argparse
import csv
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DB = ROOT / "reports" / "redcat_data.db"
DEFAULT_EXPORT = ROOT / "exports" / "housing_complexes.csv"

LEGACY_COL = "housing_complex_legacy_id"
#: 36 символов и четыре дефиса на своих местах — ровно форма UUID из шлюза.
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
                     r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def is_uuid(value) -> bool:
    return bool(UUID_RE.match(str(value or "").strip()))


def build_bridge(export_path) -> dict:
    """{числовой id ЖК портала: uuid того же ЖК на шлюзе}.

    Строки без uuid или с уже UUID-образным `id` в мост не попадают: мост
    нужен ровно для одного перехода «число → UUID», и подставлять в него
    мусор нельзя.
    """
    bridge = {}
    with open(export_path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            old = str(row.get("id") or "").strip()
            new = str(row.get("uuid") or "").strip()
            if old and new and not is_uuid(old) and is_uuid(new):
                bridge[old] = new
    return bridge


def _columns(conn, table: str) -> list:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def _coverage(conn) -> dict:
    """Сколько ЖК нового каталога вообще видят квартиры. Повторно запускать
    скрипт безопасно именно потому, что этот счётчик показывает и «ничего не
    изменилось» тоже."""
    return {
        "catalog": conn.execute(
            "select count(*) from housing_complexes").fetchone()[0],
        "covered": conn.execute(
            "select count(distinct a.housing_complex_id) from apartments a "
            "join housing_complexes h on h.id = a.housing_complex_id").fetchone()[0],
        "linked_rows": conn.execute(
            "select count(*) from apartments a join housing_complexes h "
            "on h.id = a.housing_complex_id").fetchone()[0],
    }


def rekey(db_path, export_path, dry_run: bool = False) -> dict:
    """Привязывает `apartments` к новому каталогу. Возвращает сводку.

    Ничего не пишется, если мост пуст или таблиц нет: молча обнулить колонку
    «потому что экспорт не подложили» хуже, чем ничего не сделать.
    """
    out = {"converted": 0, "already_uuid": 0, "unmatched": 0,
           "bridge": 0, "unmatched_ids": [], "catalog": 0, "covered": 0,
           "dry_run": dry_run, "skipped": ""}
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {r[0] for r in conn.execute(
            "select name from sqlite_master where type='table'")}
        if "apartments" not in tables or "housing_complexes" not in tables:
            out["skipped"] = "в базе нет apartments или housing_complexes"
            return out

        try:
            bridge = build_bridge(export_path)
        except OSError as e:
            out["skipped"] = f"экспорт-мост не прочитан ({export_path}): {e}"
            return out
        out["bridge"] = len(bridge)
        if not bridge:
            out["skipped"] = f"в экспорте {export_path} нет пары id→uuid"
            return out

        rows = conn.execute(
            "SELECT rowid, housing_complex_id FROM apartments").fetchall()
        updates, unmatched = [], {}
        for rowid, value in rows:
            text = str(value or "").strip()
            if is_uuid(text):
                out["already_uuid"] += 1
                continue
            new = bridge.get(text)
            if new:
                updates.append((new, rowid))
            else:
                unmatched[text] = unmatched.get(text, 0) + 1
        out["converted"] = len(updates)
        out["unmatched"] = sum(unmatched.values())
        out["unmatched_ids"] = sorted(unmatched,
                                      key=lambda k: -unmatched[k])[:10]
        if not updates or dry_run:
            out.update(_coverage(conn))
            return out

        cols = _columns(conn, "apartments")
        if LEGACY_COL not in cols:
            conn.execute(f'ALTER TABLE apartments ADD COLUMN "{LEGACY_COL}"')
        conn.execute(f'CREATE INDEX IF NOT EXISTS idx_apartments_{LEGACY_COL} '
                     f'ON apartments("{LEGACY_COL}")')
        conn.executemany(
            f'UPDATE apartments SET housing_complex_id = ?, "{LEGACY_COL}" = '
            f'CAST(housing_complex_id AS TEXT) WHERE rowid = ?', updates)
        conn.execute('CREATE INDEX IF NOT EXISTS idx_apartments_housing_complex_id '
                     'ON apartments("housing_complex_id")')
        conn.commit()
        out.update(_coverage(conn))
        return out
    finally:
        conn.close()


LABEL_COLUMNS = ("housing_complex_name", "developer_name")


def fill_labels(db_path, dry_run: bool = False) -> dict:
    """Дописывает квартирам название ЖК и застройщика по уже готовой связке.

    Правая панель студии, coverage и отчёты по застройщикам читают
    `housing_complex_name` и `developer_name` из самой таблицы квартир. Если
    прогон шёл кодом до правки 20.10.2026 (шлюзовые лоты приходят без этих
    полей, а старый обогащатель искал ЖК только по корпусу), колонок в таблице
    нет вообще — и экран отвечает HTTP 400 «нет колонки
    «housing_complex_name»». Обогащение это починено, но существующий снимок
    никто не заполняет, кроме этой функции.
    """
    out = {"added": [], "filled_name": 0, "filled_dev": 0, "skipped": ""}
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {r[0] for r in conn.execute(
            "select name from sqlite_master where type='table'")}
        if "apartments" not in tables or "housing_complexes" not in tables:
            out["skipped"] = "в базе нет apartments или housing_complexes"
            return out
        cols = _columns(conn, "apartments")
        for col in LABEL_COLUMNS:
            if col not in cols:
                out["added"].append(col)
                if not dry_run:
                    conn.execute(f'ALTER TABLE apartments ADD COLUMN "{col}"')
        if dry_run:
            return out
        # Имена колонок справочника различаются по контурам: портал звал
        # застройщика developer_name, шлюз — developer. Спрашиваем то, что
        # реально лежит в таблице, а не гадаем: SELECT по несуществующей
        # колонке рвёт всю пересвязку на середине.
        hcols = set(_columns(conn, "housing_complexes"))
        name_col = "name" if "name" in hcols else None
        dev_col = next((c for c in ("developer_name", "developer")
                        if c in hcols), None)
        if name_col:
            conn.execute(
                'UPDATE apartments SET housing_complex_name = ('
                f'  SELECT h."{name_col}" FROM housing_complexes h'
                '  WHERE h.id = apartments.housing_complex_id)'
                ' WHERE housing_complex_id IN'
                ' (SELECT id FROM housing_complexes)')
        if dev_col:
            conn.execute(
                'UPDATE apartments SET developer_name = ('
                f'  SELECT h."{dev_col}" FROM housing_complexes h'
                '  WHERE h.id = apartments.housing_complex_id)'
                ' WHERE housing_complex_id IN'
                ' (SELECT id FROM housing_complexes)')
        conn.commit()
        out["filled_name"] = conn.execute(
            "select count(*) from apartments where housing_complex_name "
            "is not null and housing_complex_name != ''").fetchone()[0]
        out["filled_dev"] = conn.execute(
            "select count(*) from apartments where developer_name "
            "is not null and developer_name != ''").fetchone()[0]
        return out
    finally:
        conn.close()


def format_report(stats: dict) -> str:
    if stats.get("skipped"):
        return f"⏭️ Пересвязка пропущена: {stats['skipped']}"
    head = ("🧾 Проба без записи" if stats["dry_run"] else "✅ Связь восстановлена")
    lines = [f"{head}: привязано {stats['converted']} строк, "
             f"уже UUID {stats['already_uuid']}, без пары {stats['unmatched']}"]
    if stats.get("unmatched_ids"):
        lines.append("   id, для которых нет пары в экспорте: "
                     + ", ".join(stats["unmatched_ids"]))
    if stats["dry_run"]:
        return "\n".join(lines)
    lines.append(f"   ЖК с квартирами: {stats['covered']} из {stats['catalog']},"
                 f" связанных строк: {stats['linked_rows']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.add_argument("--export", default=str(DEFAULT_EXPORT))
    p.add_argument("--dry-run", action="store_true",
                   help="посчитать и показать, не записывая")
    p.add_argument("--labels-only", action="store_true",
                   help="только добрать название ЖК и застройщика, без пересвязки")
    a = p.parse_args(argv)

    code = 0
    if a.labels_only:
        print("⏭️ Пересвязка пропущена по флагу --labels-only")
    else:
        stats = rekey(a.db, a.export, dry_run=a.dry_run)
        print(format_report(stats))
        code = 0 if not stats.get("skipped") else 1
    labels = fill_labels(a.db, dry_run=a.dry_run)
    if labels.get("skipped"):
        print(f"⏭️ Метки ЖК не добраны: {labels['skipped']}")
    else:
        added = ", ".join(labels["added"]) or "колонки уже были"
        print(f"🏷️ Метки ЖК: {added}; заполнено названий {labels['filled_name']}, "
              f"застройщиков {labels['filled_dev']}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())

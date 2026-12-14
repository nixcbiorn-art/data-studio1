"""
Ревизия локальных правок: какие из них уже не на что накладывать
================================================================
Правки хранятся в studio.db и накладываются на собранные данные при чтении.
После пересбора записи могут исчезнуть из источника, поле — переименоваться,
а таблица — пропасть вовсе. Такие правки невидимы в выдаче, но продолжают
попадать в выгрузку «списка правок», которую отдают тому, кто поправляет
первоисточник.

Использование:
    python -m redcat.tools.audit_edits                 — отчёт по людям
    python -m redcat.tools.audit_edits --json          — машиночитаемо
    python -m redcat.tools.audit_edits --csv problems.csv — проблемные правки файлом
    python -m redcat.tools.audit_edits --source apartments
    python -m redcat.tools.audit_edits --studio studio.db --db reports/redcat_data.db

База данных открывается только на чтение (mode=ro): ревизия не может ни во
что вмешаться — ни в studio.db, ни в собранные данные, ни в API.
"""

from __future__ import annotations

from redcat.core import paths
import argparse
import json
import sys
from pathlib import Path

from redcat.data import edit_audit
from redcat.data.do_export import to_csv

DEFAULT_STUDIO = paths.STUDIO_DB
DEFAULT_DB = paths.REPORTS_DIR / "redcat_data.db"


def _write_csv(rows, out_path: Path) -> None:
    text = to_csv(rows, ["источник", "причина", "запись", "поля", "правок"])
    out_path.write_text("﻿" + text, encoding="utf-8")
    print(f"→ записано: {out_path} ({len(rows)} стр.)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m redcat.tools.audit_edits",
        description="Проверяет, накладываются ли активные правки на актуальные данные.")
    ap.add_argument("--studio", default=str(DEFAULT_STUDIO),
                    help="путь к studio.db (журнал правок)")
    ap.add_argument("--db", default=str(DEFAULT_DB),
                    help="путь к базе собранных данных")
    ap.add_argument("--source", default=None,
                    help="проверить только один источник (таблицу)")
    ap.add_argument("--json", action="store_true", help="вывести результат JSON")
    ap.add_argument("--csv", metavar="ФАЙЛ", default=None,
                    help="проблемные правки отдельным CSV-файлом")
    args = ap.parse_args(argv)

    res = edit_audit.audit_edits(args.studio, args.db, source=args.source)

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"studio: {Path(args.studio).name}, данные: {Path(args.db).name}")
        print(edit_audit.format_report(res))

    if args.csv:
        rows = edit_audit.to_csv_rows(res)
        if not rows:
            print("Проблемных правок нет — CSV не создан.")
        else:
            _write_csv(rows, Path(args.csv))
    # код возврата удобен для проверок в bat-файлах:
    # 0 — всё чисто, 1 — есть проблемные правки, 2 — ревизию сделать не удалось
    if res.get("reason"):
        return 2
    return 0 if not res["problem_edits"] else 1


if __name__ == "__main__":
    from redcat.core import safe_stdout
    safe_stdout.enable()
    sys.exit(main())

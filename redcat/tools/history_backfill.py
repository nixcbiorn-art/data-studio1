"""history_backfill — первая точка ряда заполненности из уже сохранённых профилей.

История заполненности по запускам появилась позже, чем профили: прогоны
были, а график пустой и выглядит как «динамики нет». Профиль лежит под тем
же run_id, что и строка запуска, поэтому ряд можно начать честным
переносом уже посчитанного — ничего не додумывается.

Команда только добавляет строки в историю, ничего не удаляет. Повторный
запуск безопасен: источник с готовой строкой этого запуска пропускается.

    python -m redcat.tools.history_backfill --dry-run
    python -m redcat.tools.history_backfill
"""
from __future__ import annotations

import argparse
import json
import sys

from redcat.quality import drift

WOULD = drift.WOULD_BACKFILL


def render(outcomes: list, dry_run: bool) -> str:
    skipped = [o for o in outcomes if "skipped" in o]
    pending = [o for o in skipped if o["skipped"] == WOULD]
    written = [o for o in outcomes if "skipped" not in o]
    already = [o for o in skipped if o["skipped"] != WOULD]

    lines = []
    if dry_run:
        lines.append(f"Посмотрели без записи: источников {len(outcomes)}, "
                     f"новых точек {len(pending)}, уже в истории {len(already)}, "
                     f"непереносимо {len(skipped) - len(pending) - len(already)}.")
    else:
        lines.append(f"Занесено в историю: {len(written)} из {len(outcomes)} "
                     f"источников, пропущено {len(skipped)}.")
    for o in (pending if dry_run else written):
        pct = o.get("overall_pct")
        mark = "→" if dry_run else "✓"
        lines.append(f"  {mark} {o['source']}: запуск #{o['run_id']}, "
                     f"заполненность {'—' if pct is None else f'{pct:.1f}%'}")
    for o in skipped:
        if o["skipped"] == WOULD:
            continue
        lines.append(f"  ⏭ {o['source']} (запуск #{o['run_id']}): {o['skipped']}")
    if not outcomes:
        lines.append("Профилей источников в базе нет — начать ряд не из чего. "
                     "Сначала выполните сбор.")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m redcat.tools.history_backfill",
        description="Переносит посчитанные профили в историю заполненности.")
    parser.add_argument("--db", default=None,
                        help="файл истории запусков (по умолчанию history/run_stats.db)")
    parser.add_argument("--dry-run", action="store_true",
                        help="только показать, что будет занесено, не писать")
    parser.add_argument("--json", action="store_true",
                        help="машинный вывод для скриптов")
    args = parser.parse_args(argv)

    from redcat.web.web_config import STATS_DB
    db_path = args.db or STATS_DB

    try:
        outcomes = drift.backfill_from_profiles(db_path, dry_run=args.dry_run)
    except drift.ReadError as e:
        print(f"❌ База профилей не читается: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"db": str(db_path), "dry_run": bool(args.dry_run),
                          "items": outcomes}, ensure_ascii=False, default=str))
    else:
        print(render(outcomes, args.dry_run))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

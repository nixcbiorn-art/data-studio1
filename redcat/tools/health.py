"""
health.py — здоровье студии одной командой.
===========================================

Показывает то, что в интерфейсе размазано по пяти вкладкам: что не
читается, жив ли воркер ленты, какие базы на месте, сколько попыток записи
отбил guard.

Использование:
    python -m redcat.tools.health
    python -m redcat.tools.health --json

Код возврата:
    0 — замечаний нет
    1 — есть проблемы (список напечатан)
    2 — сам отчёт собрать не удалось

Ничего не читает из API и ничего не пишет: только локальные базы и
состояние процесса.
"""

from __future__ import annotations

import argparse
import json
import sys


def render(report: dict) -> str:
    """Текстовый вид отчёта. Пустой список проблем — отдельная строка,
    а не молчание: «проблем нет» должно быть сказано вслух."""
    lines = []
    lines.append("─" * 62)
    lines.append("  ЗДОРОВЬЕ СТУДИИ")
    lines.append("─" * 62)
    lines.append(f"  время отчёта: {report.get('server_time', '—')}")
    lines.append("")
    lines.append("  ПРОБЛЕМЫ:")
    problems = report.get("problems") or []
    if problems:
        for p in problems:
            lines.append(f"    ✗ {p}")
    else:
        lines.append("    нет (проверено: " + "; ".join(report.get("checked") or []) + ")")
    lines.append("")
    notes = report.get("notes") or []
    if notes:
        lines.append("  СОСТОЯНИЕ (это не сбои):")
        for n in notes:
            lines.append(f"    • {n}")
        lines.append("")
    lines.append("  БАЗЫ:")
    for d in report.get("databases") or []:
        if d.get("exists"):
            size = f"{(d.get('size') or 0):,}".replace(",", " ")
            lines.append(f"    OK {d['name']} — {size} байт")
        else:
            lines.append(f"    -- {d['name']} — нет файла")
    lines.append("")
    guard = report.get("guard") or {}
    feed = report.get("feed") or {}
    lines.append(f"  guard только-чтение: {guard.get('text', '—')} "
                 f"(заблокировано: {guard.get('blocked', 0)})")
    lines.append(f"  лента: источников {feed.get('sources', 0)}, "
                 f"последний опрос {feed.get('last_poll') or 'не было'}")
    lines.append("  примечание: лента и guard живут в памяти процесса — здесь видно")
    lines.append("             состояние ЭТОГО запуска команды; у открытой студии своё,")
    lines.append("             оно в /api/health.")
    lines.append("─" * 62)
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Диагностика студии")
    ap.add_argument("--json", action="store_true", help="машинный вид отчёта")
    args = ap.parse_args(argv)

    try:
        from redcat.web import web_health
        report = web_health.collect()
    except Exception as e:  # noqa: BLE001 — отчет обязан объяснить отказ
        print(f"❌ Отчёт не собран: {type(e).__name__}: {e}")
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    from redcat.core import safe_stdout
    safe_stdout.enable()
    sys.exit(main())

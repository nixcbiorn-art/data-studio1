# -*- coding: utf-8 -*-
"""Спеки под фиды, добытые из отчёта парсинга CRM.

Список адресов берётся из /api/parsing/overview (поле `sources` у модулей,
комплексов и застройщиков) — из сохранённого JSON или из уже собранной таблицы
`crm_parsing_overview_links`. Наружу ходит тот же http_fetcher, что у веб-пробника
(через public_get и api_guard), схему, ключ, пагинацию и семантику полей
предлагает боевой spec_autogen.build_spec — здесь только пакетный обход и
доводка до конвенций внешних источников.

Спеки создаются выключенными: 180+ обращений к сайтам застройщиков в общий
прогон включается отдельно и осознанно.

Запуск:
    python -m redcat.tools.make_feed_specs --overview overview.json
    python -m redcat.tools.make_feed_specs --from-db --kind yandex
    python -m redcat.tools.make_feed_specs --from-db --enable --min-confidence 0.7

Образец фида по умолчанию берётся в пределах --max-bytes (2 МБ) через Range и
доводится до разбираемого документа — фиды весят десятки мегабайт, а тег, id и
типы полей видны на первых десятках записей. Ценой этого: «записей N» в отчёте
на обрезанном образце означает N в префиксе, пагинация на таких фидах не
проверяется, и помечено это флагом `sampled`. --max-bytes 0 возвращает прежнее
чтение целиком; если образец не поддаётся доводке, фид докачивается целиком
автоматически — дешевле потерять один запрос, чем построить спек по рваному
куску.

Адрес, который сегодня не ответил, не уменьшает число источников: прежний спек
переносится из файла `--out` и помечается в аудите `carried_over`
(--no-carry-over возвращает прежнее поведение «пишем только сегодняшнее»).
То же — для адреса, которого нет в сегодняшнем снимке ссылок: отчёт парсинга
показывает только те фиды, что сбор успел обойти, и спек, собранный раньше,
терять из-за этого нечего.
"""
from __future__ import annotations

from redcat.core import paths
import argparse
import io
import json
import os
import re
import sqlite3
import sys
import urllib.parse

HERE = paths.ROOT
sys.path.insert(0, str(HERE))

from redcat.sources import spec_autogen
from redcat.sources.reg_core import SourceSpec

SPEC_FIELDS = set(SourceSpec.__dataclass_fields__)                     # noqa: E402
from redcat.sources.registry import load_from_dir as _load  # noqa: E402

KIND_OF = {"yandex": "фид Яндекса", "xml": "XML-экспорт", "json": "JSON"}
DEFAULT_OUT = os.path.join(str(HERE), "config", "sources_external",
                           "parsing_feeds.json")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _machine_kind(url: str):
    """Формат адреса по пути и запросу: годится ли он для автосбора."""
    try:
        parsed = urllib.parse.urlparse(str(url))
    except Exception:  # noqa: BLE001
        return None
    if not parsed.netloc:
        return None
    text = ((parsed.path or "") + " " + (parsed.query or "")).lower()
    if "yandex" in text or "yml" in text:
        return "фид Яндекса"
    if ".xml" in text or "xml" in (parsed.path or "").lower():
        return "XML-экспорт"
    if ".json" in text or "json" in text:
        return "JSON"
    return None


def feeds_from_json(path: str) -> dict:
    with io.open(path, encoding="utf-8-sig") as fh:
        body = json.load(fh)
    body = body.get("data", body)
    out = {}
    for group in ("modules", "complexes", "developers"):
        for item in body.get(group) or []:
            mods = str(item.get("module") or "").strip()
            for url in (item.get("sources") or []):
                url = str(url or "").strip()
                kind = _machine_kind(url)
                if not kind:
                    continue
                rec = out.setdefault(url, {"kind": kind, "modules": set(),
                                            "objects": set()})
                if mods:
                    rec["modules"].add(mods)
                if item.get("name"):
                    rec["objects"].add(str(item["name"]))
    return out


def feeds_from_db() -> dict:
    db = os.path.join(str(HERE), "reports", "redcat_data.db")
    con = sqlite3.connect("file:%s?mode=ro" % db.replace("\\", "/"), uri=True)
    try:
        rows = con.execute(
            "SELECT link, link_kind, module, name FROM crm_parsing_overview_links"
        ).fetchall()
    except sqlite3.Error as e:  # noqa: BLE001
        raise SystemExit("Таблица crm_parsing_overview_links недоступна (%s). "
                         "Сначала соберите источник, или передайте --overview." % e)
    finally:
        con.close()
    out = {}
    for link, kind, module, name in rows:
        link = str(link or "").strip()
        if not link or kind not in set(KIND_OF.values()):
            continue
        rec = out.setdefault(link, {"kind": kind, "modules": set(), "objects": set()})
        if module:
            rec["modules"].add(str(module))
        if name:
            rec["objects"].add(str(name))
    return out


def already_collected(exclude=None) -> set:
    """URL, под которые спеки уже есть, — дубли нам ни к чему."""
    _load(os.path.join(str(HERE), "config", "sources"))
    _load(os.path.join(str(HERE), "config", "sources_external"))
    from redcat.sources import registry as src
    urls = set()
    keep = os.path.abspath(str(exclude or ""))
    for spec in src.all_sources(include_disabled=True):
        # файл, который мы перегенерируем, в «уже собранном» не участвует:
        # иначе второй пропуск начал бы исключать собственные спеки
        if str(getattr(spec, "key", "")).startswith("feed_"):
            continue  # спеки предыдущего прогона этого же инструмента
        u = str(getattr(spec, "url", "") or "")
        if u.startswith("http"):
            urls.add(u.split("?")[0].rstrip("/"))
    return urls


def make_key(url: str, taken: set) -> str:
    parsed = urllib.parse.urlparse(url)
    base = re.sub(r"[^a-z0-9]+", "_",
                  ((parsed.netloc.split(":")[0]) + parsed.path).lower()).strip("_")
    key = ("feed_" + base)[:52] or "feed"
    stem, n = key, 2
    while key in taken:
        key = "%s_%d" % (stem, n)
        n += 1
    taken.add(key)
    return key


def previous_by_url(out_path: str, report_path: str) -> dict:
    """Прежний прогон: url → (спек, строка аудита).

    Нужен, чтобы недоступный сегодня адрес — и адрес, которого отчёт парсинга
    вообще не показал, — не сносил готовую спеку. Без этого
    файл переписывается только тем, что удалось скачать сейчас: прогон 21.10
    потерял так 23 спека (хосты не ответили за 90 с), включая 12 профилей
    profitbase, и это выглядело как «источников стало меньше». Переносится ровно
    прежний результат с пометкой `carried_over` в аудите; следующий удачный прогон
    обновит его обычным способом.
    """
    specs, audit = {}, {}
    for path, dst, key in ((out_path, specs, "url"), (report_path, audit, "url")):
        try:
            with io.open(path, encoding="utf-8-sig") as fh:
                rows = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(rows, list):
            continue
        for row in rows:
            url = str((row or {}).get(key) or "").strip()
            if url:
                dst[url] = row
    out = {}
    for url, spec in specs.items():
        out[url] = (spec, audit.get(url) or {"url": url, "key": spec.get("key")})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Спеки под фиды из отчёта парсинга CRM")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--overview", help="сохранённый ответ /api/parsing/overview")
    src.add_argument("--from-db", action="store_true",
                     help="взять адреса из таблицы crm_parsing_overview_links")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--kind", choices=("all", "yandex", "xml", "json"), default="all")
    ap.add_argument("--limit", type=int, default=0, help="не больше N фидов (проба)")
    ap.add_argument("--skip-known", action="store_true", default=True,
                    help="пропустить адреса, уже covered существующими спеками")
    ap.add_argument("--enable", action="store_true",
                    help="включить спеки, которые автогенератор подтвердил")
    ap.add_argument("--min-confidence", type=float, default=0.6)
    ap.add_argument("--timeout", type=int, default=90,
                    help="секунды на чтение одного фида: фиды весят десятки мегабайт")
    ap.add_argument("--max-bytes", type=int, default=2_000_000,
                    help="сколько байт фида брать для образца (0 = качать целиком); "
                         "для 173 фидов это разница между ~30 минутами и минутами")
    ap.add_argument("--workers", type=int, default=6,
                    help="сколько фидов грузить одновременно")
    ap.add_argument("--report",
                    default=os.path.join(str(HERE), "config",
                                         "parsing_feeds_report.json"),
                    help="отчёт: уверенность и число записей по каждому фиду. Не "
                         "в папке спеков: load_from_dir читает все *.json каталога "
                         "источников и принял бы строки отчёта за спеки — ключи "
                         "совпадают, боевые спеки перезатёрлись бы пустыми описаниями")
    ap.add_argument("--no-fetch", action="store_true",
                    help="не ходить наружу, только разложить уже известные поля")
    ap.add_argument("--no-carry-over", dest="carry_over", action="store_false",
                    help="не переносить прежние спеки по адресам, которые сегодня "
                         "не ответили или которых нет в снимке ссылок (по умолчанию "
                         "переносятся: недоступный хост и пропавшая строка отчёта "
                         "не должны уменьшать число источников)")
    args = ap.parse_args(argv)

    feeds = feeds_from_db() if args.from_db else feeds_from_json(args.overview)
    if args.kind != "all":
        want = KIND_OF[args.kind]
        feeds = {u: f for u, f in feeds.items() if f["kind"] == want}
    urls = sorted(feeds)
    skipped_known = 0
    skipped = set()             # адреса, убранные --skip-known: они живы, но покрыты
    if args.skip_known:
        known = already_collected(exclude=args.out)
        keep = []
        for u in urls:
            if u.split("?")[0].rstrip("/") in known:
                skipped_known += 1
                skipped.add(u)
            else:
                keep.append(u)
        urls = keep
    if args.limit:
        urls = urls[:args.limit]

    print("фидов на разбор: %d | уже есть в других спеках: %d"
          % (len(urls), skipped_known))
    fetch = (None if args.no_fetch else
             spec_autogen.http_fetcher(timeout=args.timeout,
                                       max_bytes=args.max_bytes))

    from redcat.core import safe_stdout
    safe_stdout.enable()

    # Ответы снимаются параллельно, но обрабатываются по мере готовности:
    # фид весит десятки мегабайт, а держать в памяти все 138 образцов нельзя.
    from concurrent.futures import ThreadPoolExecutor

    def grab(u):
        try:
            res = fetch(u)
            return res.get("content"), None, bool(res.get("sampled"))
        except Exception as e:  # noqa: BLE001
            return None, str(e)[:120], False

    pool = None
    if fetch is not None:
        pool = ThreadPoolExecutor(max_workers=max(1, args.workers))
        results = pool.map(grab, urls)
    else:
        results = iter((None, None, False) for _ in urls)

    specs, failed, audit = [], [], []
    sampled_count = 0
    taken = set()
    planned = {}          # url → ключ, который достался бы ему в этом прогоне
    for i, url in enumerate(urls, 1):
        meta = feeds[url]
        key = make_key(url, taken)
        planned[url] = key
        title = "Фид %s — %s (%d объектов отчёта)" % (
            urllib.parse.urlparse(url).netloc, meta["kind"], len(meta["objects"]))
        content, err, sampled = next(results)
        sampled_count += 1 if sampled else 0
        if err:
            failed.append((url, "адрес не ответил: %s" % err))
            continue
        if content is None:
            # без образца автогенератор не работает — спек не придумываем
            failed.append((url, "нет образца ответа (--no-fetch)"))
            continue
        built = spec_autogen.build_spec(url, content, key=key, title=title,
                                        fetcher=None)   # фидам пагинация не нужна
        spec = built["spec"]
        report = built["report"]
        spec.update({
            "external": True,
            "enabled": bool(args.enable and
                           report.get("confidence", 0) >= args.min_confidence),
            # фид отдаётся целиком за один ответ: пагинация на нём лишняя
            "pagination_strategy": "stop",
            "page_size_param": "", "page_number_param": "",
            "next_link_path": [], "total_path": [],
            "headers": {"User-Agent": UA},
            "title": title,
            "split_stamp_field": "",
        })
        spec.setdefault("parse_strategy", "xml_tag")
        # в spec автогенератор кладёт и служебные ключи (warnings и др.);
        # загрузчик помечает их неизвестными, поэтому оставляем только
        # поля SourceSpec
        spec = {k: v for k, v in spec.items() if k in SPEC_FIELDS}
        # None или «отсутствует» — плохой первичный ключ: дедуп по
        # нему либо съест записи, либо не отличит одну от другой.
        cur = str(spec.get("id_field") or "")
        if cur in ("", "None", "nan"):
            spec["id_field"] = ("internal-id" if spec.get("format") == "xml" else "id")
            # name_field = id_field здесь был ложной ролью: колонка «name»
            # показывала номер записи. Если настоящего имени нет — пусть роль
            # останется пустой, её заполнит человек.
        specs.append(spec)
        audit.append({"key": spec["key"], "url": url,
                      "confidence": report.get("confidence"),
                      "records_in_sample": report.get("records_count"),
                      "format": spec.get("format"),
                      "record_tag": spec.get("xml_record_tag"),
                      "id_field": spec.get("id_field"),
                      "enabled": spec.get("enabled"),
                      # образец или весь фид: «записей N» на образце — это N
                      # в префиксе, а не размер фида; без флага отчёт читался
                      # бы как «источник на 49 записей»
                      "sampled": bool(sampled),
                      "errors": [n["text"] for n in report.get("notes", [])
                                   if n.get("level") == "error"]})
        worst = [n["text"] for n in report.get("notes", []) if n.get("level") == "error"]
        print("  [%3d/%3d] %-58s conf %s записей %s%s%s"
              % (i, len(urls), url[:58], report.get("confidence"),
                 report.get("records_count"),
                 " (образец)" if sampled else "",
                 (" | " + worst[0][:60]) if worst else ""))

    carried = 0
    if args.carry_over:
        prev = previous_by_url(args.out, args.report)
        done = {str(s.get("url") or "") for s in specs}
        keys = {str(s.get("key") or "") for s in specs}
        why_by_url = dict(failed)
        # Переносим ВСЕ прежние спеки, которых нет в сегодняшней сборке: и по
        # адресам, которые не ответили, и по тем, которые сегодня вообще не
        # разбирались — нет в снимке ссылок, его снял `--skip-known` или не
        # хватило `--limit`. Причина пишется в `errors[0]`, чтобы в аудите было
        # видно, ПОЧЕМУ спек старый. Живой пример: у прогона 00:38 не хватило
        # трёх адресов из боевого файла (`api.macroserver.ru/…OzA5…`,
        # `feeds.atrealt.ru/…`, `tone.setl.ru/…`).
        # Источник выключен (`enabled` не поднимается), поэтому лишний спек
        # ничего не ломает, а потерянный — это молча исчезнующая работа.
        for url in sorted(prev):
            if url in done:
                continue
            spec, row = prev[url]
            if url in why_by_url:
                why = why_by_url[url]
            elif url in skipped:
                why = ("адрес пропущен (--skip-known): его уже покрывает другой "
                       "спек, перестраивать его сегодня не нужно")
            elif url not in planned:
                why = ("адреса нет в сегодняшнем разборе: в снимке ссылок CRM его "
                       "не оказалось (или его срезал --limit) — спек перенесён, "
                       "чтобы источник не исчез из-за строки отчёта")
            else:
                why = "спек сегодня не построен (причина в протоколе прогона)"
            spec = {k: v for k, v in spec.items() if k in SPEC_FIELDS}
            spec["url"] = url
            # ключ берётся тот, что назначен адресу в этом прогоне: прежний
            # спек того же url даёт ровно его, а `taken` занят именно им
            want = str(planned.get(url) or spec.get("key") or "")
            if not want or want in keys:
                want = make_key(url, taken)
            keys.add(want)
            spec["key"] = want
            spec.setdefault("enabled", False)
            specs.append(spec)
            row = {**row, "url": url, "key": want, "carried_over": True,
                   "errors": [why]}
            audit.append(row)
            done.add(url)
            carried += 1
        if carried:
            print("\nперенесено прежних спеков (адрес не ответил либо его сегодня "
                  "не разбирали — нет в снимке ссылок, --skip-known, --limit): "
                  "%d (в аудите — carried_over; --no-carry-over, если нужно "
                  "только сегодняшнее)" % carried)

    if not specs:
        print("ни одной спеки не построено и переносить нечего — смотрите "
              "список отказов")
    with io.open(args.report, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(audit, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    if pool is not None:
        pool.shutdown(wait=False)
    with io.open(args.out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(specs, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print("\nзаписано: %d спеков → %s" % (len(specs), args.out))
    if carried:
        print("  из них построено сейчас %d, перенесено прежних %d"
              % (len(specs) - carried, carried))
    on = sum(1 for s in specs if s.get("enabled"))
    print("  включено: %d | выключено (Await ручной проверки или --enable): %d"
          % (on, len(specs) - on))
    if args.max_bytes:
        print("  образец до %d байт: %d из %d фидов обрезаны (пагинация на них "
              "не проверялась, размер фида не известен)"
              % (args.max_bytes, sampled_count, len(urls)))
    if failed:
        print("  отказов: %d" % len(failed))
        for url, why in failed[:12]:
            print("     %-62s %s" % (url[:62], why))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

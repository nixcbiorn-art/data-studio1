"""scrape_cli — аргументы командной строки и диагностика."""
from __future__ import annotations

import argparse
import logging
from redcat.quality import anomalies as anomaly_lib
from redcat.sources import registry as src
from redcat.collection.scrape_config import DATA_DB, REQUEST_TIMEOUT
from redcat.collection.scrape_env import requests
from redcat.collection.scrape_pages import find_total
from redcat.collection.scrape_token import resolve_token


def build_arg_parser():
    p = argparse.ArgumentParser(description="RedCat Scraper — универсальный сборщик по API")
    p.add_argument("--token", default=None, help="Токен на этот запуск (перекрывает .env)")
    p.add_argument("--only", nargs="+", metavar="SOURCE",
                   help="Собрать только эти источники (зависимости подтянутся)")
    p.add_argument("--list-sources", action="store_true",
                   help="Показать зарегистрированные источники и выйти")
    p.add_argument("--excel", action="store_true",
                   help="Дополнительно записать .xlsx")
    p.add_argument("--no-anomalies", action="store_true", help="Пропустить поиск аномалий")
    p.add_argument("--sensitivity", type=float, default=anomaly_lib.DEFAULT_Z,
                   help=f"Порог z-score для аномалий (по умолчанию {anomaly_lib.DEFAULT_Z})")
    p.add_argument("--concurrency", type=int, default=None,
                   help="Переопределить параллельность дробящихся источников")
    p.add_argument("--source-workers", type=int, default=None, metavar="N",
                   help="Сколько источников собирать одновременно "
                        "(1 = прежняя последовательная очередь)")
    p.add_argument("--host-inflight", type=int, default=None, metavar="N",
                   help="Сколько запросов к одному хосту может лететь "
                        "одновременно (0 = без бюджета)")
    p.add_argument("--diagnose", nargs="*", metavar="SOURCE",
                   help="Проверить источники запрос за запросом")
    p.add_argument("--fail-on-critical", action="store_true",
                   help="Выйти с кодом 2 при критичных аномалиях")
    return p


def _blank_session():
    s = requests.Session()
    s.trust_env = False
    s.headers.update({"Accept": "application/json"})
    return s


def _portal_session(cli_token):
    token = resolve_token(cli_token)
    s = _blank_session()
    s.headers.update({"Authorization": f"Bearer {token}"})
    return s


def _portal_session_soft(cli_token):
    """Токен портала желателен, но прогон диагностики из-за него не рвём.

    Так проверяют припаркованные (`enabled: false`) портал-спеки: живым
    источникам шлюза токен не нужен, а `resolve_token()` при отсутствии или
    просрочке ключа делает `sys.exit(1)` — из-за мёртвой ручки, которую
    смотреть и так полезно, падала бы вся диагностика.
    """
    try:
        return _portal_session(cli_token)
    except SystemExit:
        print("ℹ️ Токена портала нет — портал-источники проверю без него: "
              "401/410 в отчёте и есть ответ переехавшей ручки.")
        return _blank_session()


def session_for(spec, portal_session, external_session=None):
    """Сессия под контур доступа источника — как в сборщике.

    Иначе диагностика вынесла бы «источник сломан» на живых ручках: шлюз
    кабинета требует X-Tenant-Id (и не требует портала), у CRM свой
    X-Auth-Token. Наружу уходит только то, что положено этому контуру:
    внешним источникам и шлюзу портал-токен не отправляется.
    """
    if spec is None or getattr(spec, "external", False):
        return external_session or _blank_session()
    realm = getattr(spec, "auth_realm", "")
    if realm == "cabinet":
        from redcat.collection import cabinet_auth
        return cabinet_auth.session()
    if realm == "crm":
        from redcat.collection import crm_auth
        payload = crm_auth.load_cache() or {}
        if payload.get("token") and crm_auth.expiry_of(payload) > 0:
            return crm_auth.session_from(payload)
        try:
            return crm_auth.session_from(crm_auth.login())
        except crm_auth.CrmAuthError as e:
            logging.warning("Диагностика CRM: входа нет — %s", e)
            return None
    return portal_session


def run_diagnostics(keys, cli_token, params) -> int:
    from redcat.collection import diagnose as diag

    specs = src.all_sources(only=keys or None)
    if not specs:
        print("❌ Нет источников для проверки.")
        return 1

    # Токен портала нужен только живым источникам портала: ради шлюза или CRM
    # сборщик-диагност не должен требовать ключ, который ему не пригодится.
    # Припаркованные портал-спеки в списке всё равно остаются — проверить
    # «мёртвая ручка мёртвая» можно и без токена.
    portal_specs = [s for s in specs if not s.external and
                    getattr(s, "auth_realm", "") not in ("crm", "cabinet")]
    if not portal_specs:
        base_session = _blank_session()
    elif any(s.enabled for s in portal_specs):
        base_session = _portal_session(cli_token)
    else:
        base_session = _portal_session_soft(cli_token)

    print("\n🩺 ДИАГНОСТИКА ИСТОЧНИКОВ")
    print(f"   Проверяю: {', '.join(s.key for s in specs)}")

    parents, reports = {}, []
    for spec in specs:
        session = session_for(spec, base_session) or base_session
        if spec.split_values_from and spec.split_values_from not in parents:
            parent = src.get(spec.split_values_from)
            if parent:
                parent_session = session_for(parent, base_session)
                if parent_session is None:
                    parents[spec.split_values_from] = []
                else:
                    try:
                        url = parent.resolved_url(params)
                        sep = "&" if "?" in url else "?"
                        resp = parent_session.get(
                            f"{url}{sep}{parent.page_size_param}=25"
                            f"&{parent.page_number_param}=1", timeout=REQUEST_TIMEOUT)
                        rows = src.dig(resp.json(), parent.data_path)
                        parents[spec.split_values_from] = (
                            rows if isinstance(rows, list) else [])
                    except Exception as e:  # noqa: BLE001
                        # Текст сетевой ошибки содержит полный URL родителя —
                        # в лог он должен попадать с замаскированными токенами пути.
                        logging.warning("Диагностика: родитель %s недоступен: %s",
                                        spec.split_values_from,
                                        src.mask_url_secrets(str(e)))
                        parents[spec.split_values_from] = []

        report = diag.diagnose_source(spec, session, params, DATA_DB,
                                      find_total, parents)
        report.print()
        reports.append(report)

    broken = [r for r in reports if r.problems]
    print(f"\n{'═' * 62}")
    if broken:
        print(f"❌ Поломок найдено: {', '.join(r.key for r in broken)}")
        return 2
    risky = [r for r in reports if any(l["level"] == "⚠️" for l in r.lines)]
    if risky:
        print(f"⚠️ Поломок нет, но есть предупреждения: "
              f"{', '.join(r.key for r in risky)}")
        return 0
    print("✅ Все источники проверены, замечаний нет.")
    return 0

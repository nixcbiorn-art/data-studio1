"""web_routes_stand — стенд контент-менеджера как экран основного продукта.

Стенд поднимался отдельным сервером на 8899. Этот миксин даёт те же маршруты
внутри студии: `/api/stand/<имя>` превращается в `/api/<имя>` слоя стенда, а
считает ответ `redcat/stand/stand_api.py` — тот же самый код, что и у
standalone-сервера. Два сервера, одна логика: расхождение «в студии цены
считаются иначе, чем на 8899» здесь невозможно по устройству.

Что важно держать
-----------------
1. **Наружу не выходит ничего.** Маршруты только читают собранные базы
   (`stand_data`, `mode=ro`) и пишут правки/импорт в локальный `stand.db`.
   Сетевых вызовов в слое стенда нет, поэтому `api_guard` маршрутам не нужен.
2. **Guard студии работает и здесь.** Экран отдаётся из `static/`, запросы идут
   на тот же origin, POST проверяется общим `_guard` (Host/Origin и
   `application/json`) — то есть «стенд внутри продукта» не открывает никакой
   новой двери наружу.
3. **Перенос в студию остаётся явным.** `/api/stand/push` без `confirm` — 400,
   ровно как в standalone-стенде.
"""
from __future__ import annotations

from redcat.stand import stand_api

# Префикс маршрутов внутри общего `/api/*` студии. Имя с косой чертой, чтобы
# список маршрутов студии (`crm_status`, `lab_*`, …) не превращался в кашу из
# двадцати новых ключей в одной строке.
PREFIX = "stand/"


class StandRoutes:
    """Маршруты `/api/stand/*`. Возвращают True, если маршрут их."""

    def _api_stand_get(self, route, p=None) -> bool:
        if not route.startswith(PREFIX):
            return False
        return self._stand_reply(stand_api.get(_sub(route), stand_api.flat_params(p)))

    def _api_stand_post(self, route, body) -> bool:
        if not route.startswith(PREFIX):
            return False
        return self._stand_reply(stand_api.post(_sub(route), body or {}))

    def _stand_reply(self, r: "stand_api.Response") -> bool:
        """Ответ слоя стенда → транспорт студии.

        `csv` идёт байтами с `Content-Disposition`: `_send` умеет и bytes, и
        свои заголовки, так что выгрузка выборки работает из продукта так же,
        как из отдельного сервера.
        """
        if r.kind == "csv":
            self._send(str(r.payload).encode("utf-8"), 200,
                       "text/csv; charset=utf-8",
                       {"Content-Disposition":
                        f'attachment; filename="{r.filename}"'})
            return True
        if r.kind == "error":
            self._error(r.payload, r.code)
            return True
        self._send(r.payload, r.code)
        return True


def _sub(route: str) -> str:
    """`stand/catalog` → `/api/catalog` — путь в терминах слоя стенда."""
    return "/api/" + route[len(PREFIX):]

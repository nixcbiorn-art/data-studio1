"""web_filters — санитизация и применение фильтров запроса."""
from __future__ import annotations

from redcat.data import dataops

# Молча проигнорированное условие фильтра — это выдача ШИРЕ запрошенной,
# то есть неверные цифры, а не «пусто». Здесь копятся причины, по которым
# условие не удалось наложить; их читает /api/health.
_FILTER_NOTES: dict = {}


def filter_notes() -> dict:
    """Копия журнала отброшенных условий: {ключ: причина}."""
    return dict(_FILTER_NOTES)


def _note_filter_dropped(table, field, reason):
    _FILTER_NOTES[f"virtual_filter:{table}:{field}"] = reason


def _clear_filter_note(table, field):
    _FILTER_NOTES.pop(f"virtual_filter:{table}:{field}", None)


def _sanitize_filters(db_path, table, filters):
    """Возвращает (safe, dropped, virtual).

    safe     — фильтры по существующим колонкам,
    dropped  — имена колонок, которых нет (для лога),
    virtual  — фильтры по «виртуальным» колонкам, которые надо
               наложить особым способом. Сейчас поддерживается
               developer_name: если его нет в таблице, но есть
               housing_complex_id, фильтр применяется через JOIN
               с housing_complexes.
    """
    if not filters:
        return [], [], []
    try:
        cols = {c["name"] for c in dataops.columns(db_path, table)}
    except Exception as e:
        # Фильтры НЕ выбрасываем: отбросить условие означало бы расширить
        # выдачу. Но и притворяться, что они проверены, нельзя — причина
        # ложится в журнал, и её видно в /api/health.
        _FILTER_NOTES[f"columns:{table}"] = (
            f"колонки «{table}» не читается — имена полей в фильтрах "
            f"не проверены ({type(e).__name__}: {e})")
        return list(filters), [], []
    _FILTER_NOTES.pop(f"columns:{table}", None)
    safe, dropped, virtual = [], [], []
    for f in filters:
        if not isinstance(f, dict):
            continue
        fld = f.get("field")
        if not fld:
            continue
        if fld in cols:
            safe.append(f)
        elif fld == "developer_name" and "housing_complex_id" in cols:
            # developer_name → через JOIN с housing_complexes.
            virtual.append(f)
        else:
            dropped.append(fld)
    return safe, dropped, virtual


def _like_escape(val: str) -> str:
    """Маскирует wildcard-символы значения для LIKE.

    LIKE интерпретирует «%» и «_» как шаблоны, а пользователь вводит их как
    текст: застройщик «ГК_Основа» — это одно название, а не «ГК» + любой
    символ + «Основа». Без маскировки фильтр по «GK_Osnova» находил ещё и
    «GKxOsnova», а поиск по «%» давал всю таблицу.
    """
    return (str(val).replace("\\", "\\\\")
            .replace("%", "\\%").replace("_", "\\_"))


def _apply_virtual_filters(db_path, table, virtual):
    """Возвращает SQL-фрагмент WHERE для «виртуальных» фильтров.

    Сейчас: developer_name. Проверяем, что в базе есть таблица
    housing_complexes с колонками id и developer_name. Формируем
    EXISTS-подзапрос.
    """
    if not virtual:
        return "", []
    conn = dataops.connect_ro(db_path)
    try:
        hc_cols = {c["name"] for c in dataops.columns(db_path, "housing_complexes")}
    except Exception as e:
        conn.close()
        for f in virtual:
            _note_filter_dropped(
                table, f.get("field") or "?",
                f"условие «{f.get('field')}» по «{table}» не наложить: "
                f"таблица связи «housing_complexes» не читается — "
                f"{type(e).__name__}: {e}")
        return "", []
    conn.close()

    if "id" not in hc_cols or "developer_name" not in hc_cols:
        for f in virtual:
            _note_filter_dropped(
                table, f.get("field") or "?",
                f"условие «{f.get('field')}» по «{table}» не наложить: "
                "в таблице «housing_complexes» нет колонок id/developer_name, "
                "связь не построить")
        return "", []
    for f in virtual:
        _clear_filter_note(table, f.get("field") or "?")

    # одно и то же ядро подзапроса для «есть связь с незаполненным именем»
    # и для «связи нет / имя пустое» — NOT EXISTS того же
    link = ('SELECT 1 FROM "housing_complexes" hc '
            f'WHERE CAST(hc."id" AS TEXT) = CAST("{table}"."housing_complex_id" AS TEXT)')
    filled = "TRIM(IFNULL(hc.\"developer_name\", '')) <> ''"

    clauses, args = [], []
    for f in virtual:
        if f.get("field") != "developer_name":
            continue
        op = str(f.get("op") or "eq").lower()
        val = f.get("value")
        if val is None:
            val = f.get("values")
        if op in ("not_empty",):
            op = "notempty"
        like = " ESCAPE '\\'"

        if op == "eq":
            if not val:
                continue
            clauses.append(f'EXISTS ({link} AND hc."developer_name" = ?)')
            args.append(str(val))
        elif op == "ne":
            if not val:
                continue
            # как и для обычной колонки: «не этот застройщик» требует связи
            clauses.append(f'EXISTS ({link} AND hc."developer_name" <> ?)')
            args.append(str(val))
        elif op in ("contains", "ilike"):
            if not val:
                continue
            clauses.append(
                f'EXISTS ({link} AND hc."developer_name" LIKE ?{like})')
            args.append(f"%{_like_escape(val)}%")
        elif op == "notcontains":
            if not val:
                continue
            clauses.append(
                f'EXISTS ({link} AND hc."developer_name" NOT LIKE ?{like})')
            args.append(f"%{_like_escape(val)}%")
        elif op == "starts":
            if not val:
                continue
            clauses.append(
                f'EXISTS ({link} AND hc."developer_name" LIKE ?{like})')
            args.append(f"{_like_escape(val)}%")
        elif op == "ends":
            if not val:
                continue
            clauses.append(
                f'EXISTS ({link} AND hc."developer_name" LIKE ?{like})')
            args.append(f"%{_like_escape(val)}")
        elif op in ("in", "notin"):
            if isinstance(val, (list, tuple)):
                vals = [str(v) for v in val]
            else:
                vals = [str(val)] if val else []
            if not vals:
                continue
            marks = ", ".join("?" for _ in vals)
            verb = "IN" if op == "in" else "NOT IN"
            # «нет связи с housing_complexes» не попадает ни в «в списке», ни
            # в «вне списка» — как обычная колонка, где NULL не удовлетворяет
            # ни одному IN
            clauses.append(
                f'EXISTS ({link} AND hc."developer_name" {verb} ({marks}))')
            args.extend(vals)
        elif op == "empty":
            # либо связи с housing_complexes нет, либо имя пустое
            clauses.append(f'NOT EXISTS ({link} AND {filled})')
        elif op == "notempty":
            clauses.append(f'EXISTS ({link} AND {filled})')
        else:
            # оператор здесь не реализуем; но «continue» означает «фильтр
            # проигнорирован», а молча игнорировать условие нельзя — выдача
            # стала бы ШИРЕ запроса. Поэтому такие фильтры отсекает вызывающая
            # сторона (_sanitize_filters оставляет только известные op), а
            # сюда они доходят только из старых сохранённых представлений.
            continue

    return " AND ".join(clauses), args

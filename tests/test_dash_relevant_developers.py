"""ss_html_dev: подсветка «относящихся к источнику» застройщиков была мертва.

После swap_report st["source"] — это ТАБЛИЦА REDCAT (она теперь слева), а
ключ внешнего источника лежит в st["_report"]["with_table"] (см. комментарий
в ss_developers._aliases_for). _relevant_developers искал spec по
st["source"], ничего не находил и молча возвращал пустое множество:
селект «— только относящиеся —» не появлялся, и посторонние застройщики
смешивались со «своими» без единого предупреждения.
"""
import types

from redcat.reporting import ss_html_dev


def _st():
    """То, что передаёт ss_html_page: summarize()-словарь + _report."""
    return {
        "source": "apartments",           # Redcat-таблица после swap
        "_report": {"with_table": "samolet_apartments"},  # внешний ключ
        "by_developer": [
            # «свой» застройщик, но в сопоставленных классах не участвует:
            # step 2 его не добавит, спасает только фильтр из спеки
            {"developer": "Самолёт-XX", "jc_count": 3,
             "critical": 0, "warn": 0, "ok": 0, "insufficient": 0,
             "left_only": 3, "right_only": 0},
            {"developer": "Чужой Девелопмент", "jc_count": 2,
             "critical": 0, "warn": 0, "ok": 0, "insufficient": 0,
             "left_only": 2, "right_only": 0},
        ],
    }


def _specs():
    return {"samolet_apartments": types.SimpleNamespace(
        cross_check={"filter_right": [
            {"field": "developer_name", "op": "contains",
             "value": "Самолёт"}]})}


def test_relevant_developers_uses_external_spec_after_swap():
    rel = ss_html_dev._relevant_developers(_st(), _specs())
    assert "Самолёт-XX" in rel
    assert "Чужой Девелопмент" not in rel


def test_relevant_developers_matched_devs_still_included():
    """Шаг 2 не ломается: застройщик с сопоставленными ЖК относится всегда."""
    st = _st()
    st["by_developer"][1]["ok"] = 1
    rel = ss_html_dev._relevant_developers(st, _specs())
    assert {"Самолёт-XX", "Чужой Девелопмент"} <= rel


def test_relevant_developers_without_report_falls_back_to_source():
    """Старый вызов (без _report) не должен падать — просто step 2."""
    st = {"source": "samolet_apartments",
          "by_developer": [{"developer": "Самолёт-XX",
                            "ok": 1, "warn": 0, "critical": 0,
                            "insufficient": 0, "left_only": 0,
                            "right_only": 0}]}
    rel = ss_html_dev._relevant_developers(st, _specs())
    assert rel == {"Самолёт-XX"}

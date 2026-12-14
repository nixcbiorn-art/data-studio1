"""scrape_log — печать прогона, когда источники идут одновременно.

Проблема
--------
Весь живой отчёт сборщика написан на `print`, и он рассчитан на один
источник в каждый момент времени: обход дробления печатает
`\\r  📡 [apartments] 12/1367 — записей: 4521` поверх той же строки, а
постраничный обход дописывает `[1:100] [10:1000]` через `end=" "`. Как только
источники поехали параллельно, это перестало быть «одной строкой»: четыре
источника, перезаписывающих друг друга, дают кашу, а `print` — это два
вызова `write` (текст и перевод строки), которые из разных потоков
перемешиваются и посередине строки.

Решение
-------
Обёртка над `sys.stdout`, а не переписывание сотни `print`:

  • каждый поток-источник регистрирует свой префикс (`set_prefix`), и любая
    законченная строка его получает — в перемешанном выводе всегда видно,
    кто говорил;
  • запись целиком (вместе с переводом строки) уходит под одним замком,
    поэтому строки не рвутся друг о друга;
  • в параллельном режиме строка без перевода (тот самый `\\r`-прогресс или
    `end=" "`) при flush печатается как отдельная полная строка. Приёмы
    «перетереть себя же» физически невозможны, когда писателей несколько,
    зато прогресс остаётся — просто построчно;
  • в последовательном режиме вывод побайтово такой же, как был: один
    источник, одна живая строка, ничего не поменялось.

`flush()` здесь не косметика: код повсеместно зовёт `print(..., flush=True)`,
чтобы строчка счётчика страниц появилась сразу. Обёртка обязана отдавать
незавершённый буфер по flush, иначе живая лента замолчала бы до первого
перевода строки.

Поток назначения берётся на момент записи, а не при attach: pytest подменяет
`sys.stdout` (capsys, `redirect_stdout`) уже после импорта модулей, и
захватывать «настоящий» поток надо у него, а не у нашей обёртки.
"""
from __future__ import annotations

import sys
import threading

_LOCK = threading.Lock()
_LOCAL = threading.local()
_PARALLEL = False
_WRITER = None


def set_prefix(text: str = ""):
    """Префикс для строк текущего потока (имя источника)."""
    _LOCAL.prefix = text or ""


def get_prefix() -> str:
    return getattr(_LOCAL, "prefix", "")


def is_parallel() -> bool:
    """Идёт ли сбор одновременно по нескольким источникам."""
    return _PARALLEL


def progress_step(total: int) -> int:
    """Как часто печатать прогресс обхода.

    Последовательный прогон — на каждом шаге: строка одна, она же и вся
    картина. Параллельный — примерно 20 строк на источник: при 1367 значениях
    дробления и четырёх источниках «каждый шаг» дал бы пять тысяч строк,
    в которых уже ничего не разобрать.
    """
    if not _PARALLEL:
        return 1
    try:
        n = int(total)
    except (TypeError, ValueError):
        return 1
    if n <= 0:
        return 1
    return max(1, min(50, n // 20))


def clear_thread():
    """Закрыть незавершённую строку потока: пул переиспользует треды, а
    обрезок прошлого источника не должен приклеиться к следующему."""
    ident = threading.get_ident()
    writer = _WRITER
    if writer is not None and isinstance(sys.stdout, _PrefixedWriter):
        writer = sys.stdout
    if writer is None:
        return
    writer.flush()
    writer._buf.pop(ident, None)
    set_prefix("")


def configure(parallel: bool, prefix: str = "") -> None:
    """Режим печати + обёртка stdout. `parallel=False` — вывод «как раньше».

    Обёртка снимается, как только параллельность кончается: оставлять в
    `sys.stdout` свой объект на весь процесс — вежливость к pytest'у не
    гарантирующая.
    """
    global _PARALLEL
    _PARALLEL = bool(parallel)
    if parallel:
        attach()
        if prefix:
            set_prefix(prefix)
    else:
        detach()


def _target():
    """Куда писать: текущий sys.stdout, если его подменили, — иначе наш."""
    cur = sys.stdout
    if isinstance(cur, _PrefixedWriter):
        return cur._real
    return cur


class _PrefixedWriter:
    """Буферизует вывод потока и отдаёт его строками под замком."""

    def __init__(self, real):
        self._real = real
        self._buf: dict = {}   # thread.ident -> незавершённая строка

    # ── внутреннее ──────────────────────────────────────────
    def _emit(self, text: str, terminator: str):
        """Напечатать кусок с префиксом текущего потока.

        `terminator` — чем закончить строку ('\\n' или ''). В параллельном
        режиме у незавершённых кусков тоже '\\n': перезаписать себя сверху
        несколькими писателями нельзя, поэтому прогресс становится строкой.
        """
        if not text and not terminator:
            return
        prefix = get_prefix()
        with _LOCK:
            out = _target()
            try:
                if prefix and text:
                    out.write(prefix + text)
                else:
                    out.write(text)
                out.write(terminator)
                out.flush()
            except (ValueError, OSError):
                # Поток закрыт (прогон завершился, а поток дописывает) —
                # тишина лучше падения сбора на последней стрке лога.
                pass

    def _tail(self, ident) -> str:
        return self._buf.get(ident, "")

    # ── файловый интерфейс ──────────────────────────────────
    def write(self, s):
        if not isinstance(s, str):
            s = str(s)
        ident = threading.get_ident()
        head = self._buf.setdefault(ident, "")
        # Перевод строки (или \\r прогресса) закрывает текущую строку.
        parts = s.replace("\r\n", "\n").split("\n")
        first = parts[0]
        rest = parts[1:]
        if not rest:                      # строка не закончена
            self._buf[ident] = head + first
            if _PARALLEL and "\r" in s:
                # прогресс-строка: отдаём как есть, одна строка за раз
                self._buf[ident] = s.replace("\r", "").rstrip()
                self._emit(self._buf[ident], "\n")
                self._buf[ident] = ""
            return len(s)
        # Есть переводы строк: head+first — хвост текущей, средние — целые,
        # последний элемент — начало следующей.
        self._emit(head + first, "\n")
        self._buf[ident] = ""
        for i, line in enumerate(rest):
            if i == len(rest) - 1:
                self._buf[ident] = line
            else:
                self._emit(line, "\n")
        return len(s)

    def flush(self):
        ident = threading.get_ident()
        pending = self._tail(ident)
        if not pending:
            try:
                _target().flush()
            except (ValueError, OSError):
                pass
            return
        self._buf[ident] = ""
        self._emit(pending, "\n" if _PARALLEL else "")

    def close(self):
        # sys.stdout закрывать нельзя — прогон должен дорассказать итог.
        self.flush()

    def isatty(self):
        try:
            return _target().isatty()
        except (AttributeError, ValueError, OSError):
            return False

    @property
    def encoding(self):
        return getattr(_target(), "encoding", "utf-8")

    def writable(self):
        return True

    def __getattr__(self, name):
        # Всё остальое (errors, buffer, fileno) — у настоящего потока.
        return getattr(_target(), name)


def attach():
    """Подставить обёртку поверх sys.stdout (идемпотентно)."""
    global _WRITER
    cur = sys.stdout
    if isinstance(cur, _PrefixedWriter):
        _WRITER = cur
        return cur
    real = cur if cur is not None else sys.__stdout__
    _WRITER = sys.stdout = _PrefixedWriter(real)
    return _WRITER


def detach():
    """Вернуть sys.stdout как было (из тестов и по завершении прогона)."""
    global _WRITER, _PARALLEL
    if isinstance(sys.stdout, _PrefixedWriter):
        sys.stdout.flush()
        sys.stdout = sys.stdout._real
    _WRITER = None
    _PARALLEL = False
    set_prefix("")

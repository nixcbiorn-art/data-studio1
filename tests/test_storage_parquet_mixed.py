"""Регрессия: Parquet-выгрузка падала на object-колонках со смешанными
типами (pyarrow.lib.ArrowTypeError: Expected bytes, got a 'int' object —
реальный случай: колонка «Название» с числами среди строк).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from redcat.data import storage

try:
    import pyarrow  # noqa: F401
    HAVE_ARROW = True
except ImportError:
    HAVE_ARROW = False


@unittest.skipUnless(HAVE_ARROW, "pyarrow не установлен — проверяется CSV-фолбэк")
class TestParquetMixedColumns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name)

    def test_mixed_str_int_column_writes_parquet(self):
        rows = [{"Название": "Пейв", "id": 1},
                {"Название": 12345, "id": 2},
                {"Название": None, "id": 3}]
        written = storage.write_columnar(self.out, {"demo": rows}, "t1")
        self.assertTrue(written[0].name.endswith(".parquet"))
        df = pd.read_parquet(written[0])
        self.assertEqual(df.loc[0, "Название"], "Пейв")
        self.assertEqual(df.loc[1, "Название"], "12345")
        self.assertTrue(pd.isna(df.loc[2, "Название"]))

    def test_nested_values_become_json_text(self):
        rows = [{"id": 1, "payload": {"a": 1}},
                {"id": 2, "payload": "строка"}]
        written = storage.write_columnar(self.out, {"demo": rows}, "t2")
        df = pd.read_parquet(written[0])
        self.assertEqual(df.loc[0, "payload"], '{"a": 1}')
        self.assertEqual(df.loc[1, "payload"], "строка")

    def test_homogeneous_columns_keep_types(self):
        rows = [{"id": 1, "price": 100.5}, {"id": 2, "price": 200.0}]
        written = storage.write_columnar(self.out, {"demo": rows}, "t3")
        df = pd.read_parquet(written[0])
        self.assertEqual(df["id"].dtype.kind, "i")
        self.assertEqual(df["price"].dtype.kind, "f")

    def test_plain_string_column_untouched(self):
        rows = [{"name": "а"}, {"name": "б"}]
        written = storage.write_columnar(self.out, {"demo": rows}, "t4")
        df = pd.read_parquet(written[0])
        self.assertEqual(list(df["name"]), ["а", "б"])


if __name__ == "__main__":
    unittest.main()

"""Регрессия: python-dotenv — необязательная зависимость, но redcat_scraper
реэкспортирует dotenv_values/find_dotenv из scrape_env. При отсутствии пакета
импорт падал ещё до понятного сообщения о зависимостях.
"""

from __future__ import annotations

import importlib
import sys
import unittest
from unittest import mock

from redcat.collection import scrape_env


class TestDotenvIsOptional(unittest.TestCase):
    def test_names_exist_even_without_python_dotenv(self):
        with mock.patch.dict(sys.modules, {"dotenv": None}):
            mod = importlib.reload(scrape_env)
            self.assertTrue(hasattr(mod, "dotenv_values"))
            self.assertTrue(hasattr(mod, "find_dotenv"))
            self.assertIsNone(mod.dotenv_values)
            self.assertIsNone(mod.find_dotenv)

    def tearDown(self):
        # возвращаем модуль в нормальное состояние для остальных тестов
        importlib.reload(scrape_env)


if __name__ == "__main__":
    unittest.main()

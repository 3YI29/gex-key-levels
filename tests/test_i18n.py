from datetime import UTC, datetime
from pathlib import Path
from string import Formatter
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from gex.config import Settings
from gex.i18n import LOCALES, Translator, catalog, match_language, message
from gex.presentation import board_data, clipboard_report, scope_title
from gex.providers import DemoProvider


def fields(template):
    return {name for _, name, _, _ in Formatter().parse(template) if name is not None}


class LocalizationTests(TestCase):
    def test_catalogs_cover_the_same_keys_and_placeholders(self):
        english = catalog("en")
        for language in LOCALES:
            with self.subTest(language=language):
                translations = catalog(language)
                self.assertEqual(translations.keys(), english.keys())
                for key, value in translations.items():
                    self.assertTrue(value.strip(), key)
                    self.assertEqual(fields(value), fields(english[key]), key)

    def test_detects_regional_languages_and_reads_preference(self):
        examples = {"zh_Hans_CN": "zh-CN", "zh-Hant-HK": "zh-TW", "zh_TW": "zh-TW", "es-MX.UTF-8": "es",
                    "en-GB": "en", "ja_JP": "ja", "ko_KR": "ko", "de-DE": None}
        for native, expected in examples.items():
            self.assertEqual(match_language(native), expected)
        with TemporaryDirectory() as directory, patch("gex.config.system_language", return_value="es"):
            path = Path(directory) / "config.json"
            settings = Settings(path)
            self.assertEqual(settings.language, "es")
            settings.values["language"] = "ja"
            settings.save()
            self.assertEqual(Settings(path).language, "ja")

    def test_same_card_renders_broadcast_in_six_languages(self):
        now = datetime(2026, 12, 9, 14, 14, tzinfo=UTC)
        base = DemoProvider().snapshot("SPY", now, "all")
        card = board_data(base, Settings().values["analysis"], True)
        reports = set()
        for language in LOCALES:
            t = Translator(language)
            output = clipboard_report(card, translate=t)
            reports.add(output)
            self.assertIn(scope_title(card["front"], t), output)
            self.assertIn(t("level.negative"), output)
            self.assertNotIn(t("level.negative"), clipboard_report(card, "long", t))
            self.assertEqual(t(message("status.fetching", ticker="SPY")), t("status.fetching", ticker="SPY"))
        self.assertEqual(len(reports), len(LOCALES))

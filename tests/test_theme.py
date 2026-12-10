from datetime import datetime, UTC
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
from unittest import TestCase
from unittest.mock import patch

from PIL import ImageColor
from gex.config import Settings
from gex.i18n import LOCALES
from gex.presentation import board_data, dashboard_chart
from gex.providers import DemoProvider
from gex.theme import DARK, LIGHT, palette
from gex.ui import Viewer


class ThemeTests(TestCase):
    def test_default_and_semantic_colors(self):
        self.assertIs(palette(), LIGHT)
        self.assertIs(palette("dark").other(), LIGHT)
        self.assertIs(LIGHT.other(), DARK)
        self.assertEqual((LIGHT.ground, LIGHT.blue, LIGHT.gold, LIGHT.grid),
                         ("#F5F7FA", "#2563EB", "#D97706", "#E2E8F0"))

    def test_both_chart_palettes(self):
        snap = DemoProvider().snapshot("SPX", datetime.now(UTC), "all")
        card = board_data(snap, Settings().values["analysis"], full=True)
        card["front"]["levels"] = [(snap.spot * .99, -100), (snap.spot * 1.02, 100)]
        for theme in (LIGHT, DARK):
            chart = dashboard_chart(card, theme).convert("RGB")
            colors = {rgb for _, rgb in chart.getcolors(chart.width * chart.height)}
            for value in (theme.panel, theme.up, theme.down, theme.blue, theme.gold):
                self.assertIn(ImageColor.getrgb(value), colors)

    def test_hot_switch_persistence_popup_and_layout(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.geometry("+12000+12000")
        with TemporaryDirectory() as td, patch.object(Viewer, "request"), patch.object(Viewer, "tick"):
            settings = Settings(Path(td) / "config.json")
            settings.values.update(watchlist=["SPX", "NDX"], selected_symbol="SPX")
            viewer = Viewer(root, settings, provider="demo", disable_cnn=True)
            try:
                snap = DemoProvider().snapshot("NDX", datetime.now(UTC))
                snap.spot, snap.change_pct = 26494.14, -1.33
                card = board_data(snap, settings.values["analysis"])
                card["front"]["levels"] = [(26490, -10), (26540, 10)]
                viewer.cards["NDX"] = card
                viewer.open_sentiment()
                for theme in (DARK, LIGHT):
                    viewer.toggle_theme()
                    self.assertEqual(Settings(settings.path).values["theme"], theme.name)
                    self.assertEqual(viewer.sentiment_popup.cget("bg"), theme.panel)
                    for language, label in LOCALES.items():
                        viewer.chosen_language.set(label)
                        viewer.change_language()
                        root.update_idletasks()
                        frame, _, price, flip, change, _ = viewer.tiles["NDX"]
                        self.assertEqual((price.cget("text"), change.cget("text")), ("26,494.14", "-1.33%"))
                        self.assertGreaterEqual(change.winfo_rootx() - flip.winfo_rootx() - flip.winfo_width(), 8)
                        for widget in (price, flip, change):
                            self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth(), language)
                            self.assertLess(widget.winfo_rootx() + widget.winfo_width(),
                                            frame.winfo_rootx() + frame.winfo_width())
            finally:
                viewer.close()

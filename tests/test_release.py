from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import tkinter as tk
from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageColor

from gex.config import Settings
from gex.i18n import LOCALES, catalog
from gex.presentation import board_data
from gex.providers import DemoProvider, ProviderError
from gex.theme import DARK, LIGHT
from gex.ui import Viewer
from gex.worker import QuoteWorker, Refresh


class ReleaseTests(TestCase):
    def test_default_watchlist_and_all_export_translations(self):
        with TemporaryDirectory() as directory:
            settings = Settings(Path(directory) / "config.json")
            self.assertEqual(settings.values["watchlist"], ["SPY", "QQQ", "SPX", "NDX", "SMH", "MU", "NVDA"])
            self.assertEqual(settings.values["theme"], "light")
        for language in LOCALES:
            for key in ("ui.add", "ui.export", "status.export_saved", "status.export_failed"):
                self.assertTrue(catalog(language)[key].strip())

    def test_failed_symbol_does_not_cancel_other_refreshes(self):
        source = DemoProvider()
        snapshot = source.snapshot
        def some_fail(ticker, now, coverage):
            if ticker == "UNKNOWN":
                raise ProviderError("error.yahoo_chain")
            return snapshot(ticker, now, coverage)
        worker = QuoteWorker()
        try:
            worker.latest_generation = 1
            request = Refresh(1, "yahoo", Settings().values, ("UNKNOWN", "SPY"), "UNKNOWN")
            with patch.object(source, "snapshot", side_effect=some_fail):
                worker.refresh(request, source, {})
            messages = list(worker.messages.queue)
            self.assertTrue(any(event == "symbol_error" and payload[0] == "UNKNOWN" for _, event, payload in messages))
            self.assertTrue(any(event == "card" and payload["symbol"] == "SPY" for _, event, payload in messages))
        finally:
            worker.close()

    def test_add_remove_reload_and_export_both_themes(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.geometry("+12000+12000")
        with TemporaryDirectory() as directory, patch.object(Viewer, "request") as request, patch.object(Viewer, "tick"):
            settings = Settings(Path(directory) / "config.json")
            settings.values.update(watchlist=["SPY"], selected_symbol="SPY", language="en")
            app = Viewer(root, settings, provider="demo", disable_cnn=True)
            try:
                app.add_value.set(" tsla ")
                app.add_symbol()
                app.add_value.set("TSLA")
                app.add_symbol()
                self.assertEqual(Settings(settings.path).values["watchlist"], ["SPY", "TSLA"])
                self.assertEqual(app.selected, "TSLA")
                request.assert_called()
                chart = DemoProvider().snapshot("TSLA", datetime.now(UTC), "all")
                app.cards["TSLA"] = board_data(chart, settings.values["analysis"], full=True)
                for colors in (LIGHT, DARK):
                    if app.colors != colors:
                        app.toggle_theme()
                    app.paint_tiles()
                    app.paint_panel()
                    output = Path(directory) / f"{colors.name}.png"
                    with patch("gex.ui.filedialog.asksaveasfilename", return_value=str(output)):
                        app.export_button.invoke()
                    with Image.open(output) as image:
                        self.assertEqual(image.format, "PNG")
                        self.assertEqual(image.width, 2800)
                        self.assertEqual(image.getpixel((0, 0)), ImageColor.getrgb(colors.ground))
                app.remove_symbol("SPY")
                app.remove_symbol("TSLA")
                reloaded = Settings(settings.path)
                self.assertEqual(reloaded.values["watchlist"], ["TSLA"])
                self.assertEqual(reloaded.values["theme"], "dark")
            finally:
                app.close()

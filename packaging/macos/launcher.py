"""Entry point for the self-contained macOS app."""
import os
from pathlib import Path
import sys
import traceback

from gex.__main__ import main

MAC_FONTS = {
    "zh-CN": "PingFang SC",
    "zh-TW": "PingFang TC",
    "en": "Helvetica Neue",
    "es": "Helvetica Neue",
    "ja": "Hiragino Sans",
    "ko": "Apple SD Gothic Neo",
}


def check_bundle(result_path):
    from time import monotonic
    from tkinter import Tk
    from unittest.mock import patch

    from PIL import Image
    from gex.config import Settings
    from gex.i18n import LOCALES, catalog
    from gex.providers import make_provider
    from gex.ui import Viewer

    for language in LOCALES:
        assert catalog(language)["app.title"]

    settings = Settings(result_path.with_name("smoke-config.json"))
    settings.values.update(language="zh-CN", watchlist=["SPY"], selected_symbol="SPY")
    # Include the production provider's native transport without querying live market data.
    provider = make_provider("yahoo", settings.values)
    try:
        ticker = provider.ticker_factory("SPY")
        assert ticker.ticker == "SPY"
    finally:
        provider.close()

    root = Tk()
    assert root.tk.call("tk", "windowingsystem") == "aqua"
    viewer = Viewer(root, settings, provider="demo", disable_cnn=True)
    output = result_path.with_suffix(".png")
    deadline = monotonic() + 40
    error = None

    def verify_chart():
        nonlocal error
        if viewer.active_image is None and monotonic() < deadline:
            root.after(100, verify_chart)
            return
        try:
            assert viewer.active_image is not None, "Demo dashboard did not render"
            with patch("gex.ui.filedialog.asksaveasfilename", return_value=str(output)):
                viewer.export_board()
            with Image.open(output) as image:
                assert image.format == "PNG" and image.width == 2800
        except Exception:
            error = traceback.format_exc()
        finally:
            viewer.close()

    root.after(100, verify_chart)
    root.mainloop()
    if error:
        raise RuntimeError(error)
    assert output.is_file()
    result_path.write_text("macOS Aqua + demo dashboard + PNG export: OK\n", encoding="utf-8")


if __name__ == "__main__":
    os.environ.setdefault("MPLBACKEND", "Agg")
    from gex.ui import FONTS

    FONTS.update(MAC_FONTS)
    if len(sys.argv) == 3 and sys.argv[1] == "--verify-bundle":
        path = Path(sys.argv[2]).resolve()
        try:
            check_bundle(path)
        except Exception:
            path.write_text(traceback.format_exc(), encoding="utf-8")
            raise SystemExit(1)
    else:
        sys.exit(main())

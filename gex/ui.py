from __future__ import annotations

from datetime import UTC, datetime
from queue import Empty
from tkinter import TclError, filedialog, font as tkfont, ttk
from zoneinfo import ZoneInfo
import ctypes
import logging
import math
import os
import tkinter as tk

from . import __version__, presentation as board
from .config import normalize_symbol
from .crowding_view import CrowdingPanel
from .export import save_board
from .i18n import LOCALES, Translator, error_message
from .monitor import Monitor
from .providers import PROVIDER_LABELS
from .sentiment import INDICATORS, SentimentFeed
from .vix import VixFeed
from .autotrade import AutoTrader, TradeEvent
from .worker import QuoteWorker


from .theme import palette

FONTS = {"zh-CN": "Microsoft YaHei UI", "zh-TW": "Microsoft JhengHei UI",
         "en": "Segoe UI", "es": "Segoe UI", "ja": "Yu Gothic UI", "ko": "Malgun Gothic"}
TEMPLATES = {"overview": "copy.overview", "long": "copy.long"}
MARKET_COLORS = ("#ed6975", "#f29b69", "#e2c36f", "#a1cc7f", "#65c997")
TIPS = ("hint.flip", "hint.positive", "hint.negative")


def screen_font(window, language):
    preferred = FONTS[language]
    return preferred if preferred in tkfont.families(window) else "TkDefaultFont"


def enable_dpi_awareness():
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except OSError:
            pass


def delta_text(value):
    return f"{value:+.1f}" if abs(value) >= .05 else "0.0"


def tooltip(widget, message, font, colors):
    handle = {"job": None, "popup": None}

    def show():
        handle["job"] = None
        if not widget.winfo_exists():
            return
        popup = handle["popup"] = tk.Toplevel(widget)
        popup.overrideredirect(True)
        popup.attributes("-topmost", True)
        body = tk.Label(popup, text=message, bg=colors.raised, fg=colors.text, padx=10, pady=7,
                        font=(font, 10), justify="left", wraplength=300)
        body.pack()
        popup.update_idletasks()
        left = min(widget.winfo_rootx(), widget.winfo_screenwidth() - popup.winfo_reqwidth() - 10)
        popup.geometry(f"+{max(0, left)}+{widget.winfo_rooty() + widget.winfo_height() + 5}")

    def enter(_event):
        handle["job"] = widget.after(350, show)

    def leave(_event):
        if handle["job"]:
            widget.after_cancel(handle["job"])
            handle["job"] = None
        if handle["popup"]:
            handle["popup"].destroy()
            handle["popup"] = None

    widget.bind("<Enter>", enter)
    widget.bind("<Leave>", leave)
    widget.bind("<Destroy>", leave)


class Viewer:
    def __init__(self, window, settings, provider=None, disable_cnn=False):
        self.window = window
        self.settings = settings
        self.config = settings.values
        self.zone = ZoneInfo(self.config["display_timezone"])
        self.colors = palette(self.config.get("theme"))
        self.t = Translator(settings.language)
        self.font = screen_font(window, self.t.language)
        self.provider = provider or self.config["provider"]
        self.selected = self.config["selected_symbol"]
        self.cards = {}
        self.errors = {}
        self.images = {}
        self.tiles = {}
        self.active_chart = None
        self.image_ref = None
        self.resize_job = None
        self.copy_job = None
        self.generation = None
        self.last_status = ("status.loading", self.colors.gold)
        self.status = tk.StringVar(value=self.t("status.loading"))
        self.chosen_provider = tk.StringVar(value=self.t(PROVIDER_LABELS[self.provider]))
        self.chosen_template = tk.StringVar(value=self.t(TEMPLATES[self.config["copy_template"]]))
        self.chosen_language = tk.StringVar(value=LOCALES[self.t.language])
        self.auto_text = tk.StringVar(value=self.t("ui.pause" if self.config["auto_refresh"] else "ui.resume"))
        self.add_value = tk.StringVar()
        self.sentiment_value = None
        self.sentiment_state = "cnn.loading"
        self.sentiment_popup = None
        self.sentiment_body = None
        self.crowding = CrowdingPanel(self)
        options = self.config["sentiment"]
        self.sentiment_feed = SentimentFeed(options, settings.data_dir / "cnn-cache.json") if options["enabled"] and not disable_cnn else None
        if not self.sentiment_feed:
            self.sentiment_state = "cnn.disabled"
        self.vix_curve, self.vix_state = None, "vix.loading"
        self.vix_popup = None
        self.trader = None
        self.trader_all = None
        self.start_trader()
        vix = self.config["vix"]
        self.vix_feed = VixFeed(vix) if vix["enabled"] and not disable_cnn else None
        self.worker = QuoteWorker()
        self.monitor = Monitor(self.config["alerts"])
        self.alerts = []
        self.unseen_alerts = 0
        self.refreshed = set()
        self.alert_popup = None
        self.toasts = []

        window.title(f"{self.t('app.title')} v{__version__}")
        window.configure(bg=self.colors.ground)
        width = min(1480, window.winfo_screenwidth() - 44)
        height = min(880, window.winfo_screenheight() - 76)
        window.geometry(f"{width}x{height}")
        window.minsize(900, min(740, max(570, window.winfo_screenheight() - 76)))
        window.protocol("WM_DELETE_WINDOW", self.close)
        self.build()
        self.rebuild_tiles()
        self.paint_panel()
        self.paint_sentiment()
        self.paint_vix()
        self.request()
        if self.sentiment_feed:
            self.sentiment_feed.thread.start()
        if self.vix_feed:
            self.vix_feed.thread.start()
        self.tick()
        self.auto_job = window.after(int(self.settings.refresh_seconds(self.provider) * 1000), self.auto_poll)

    def label(self, parent, text="", size=10, fg=None, bg=None, bold=False, **options):
        return tk.Label(parent, text=text, bg=bg or self.colors.panel, fg=fg or self.colors.text, anchor="w",
                        font=(self.font, size, "bold" if bold else "normal"), **options)

    def button(self, parent, text, action, primary=False, **options):
        bg, fg = (self.colors.primary, self.colors.primary_text) if primary else (self.colors.raised, self.colors.text)
        return tk.Button(parent, text=text, command=action, bg=bg, fg=fg, bd=0, relief="flat",
                         activebackground=self.colors.primary if primary else self.colors.hover, activeforeground=fg,
                         disabledforeground=self.colors.muted, highlightthickness=1, highlightbackground=self.colors.border,
                         highlightcolor=self.colors.blue, cursor="hand2", padx=8, pady=5, font=(self.font, 9), **options)

    def build(self):
        self.content = tk.Frame(self.window, bg=self.colors.ground)
        self.content.pack(fill="both", expand=True)
        top = tk.Frame(self.content, bg=self.colors.ground)
        top.pack(fill="x", padx=17, pady=(9, 4))
        commands = tk.Frame(self.content, bg=self.colors.ground)
        commands.pack(fill="x", padx=17, pady=(0, 7))
        mark = tk.Canvas(top, width=23, height=24, bg=self.colors.ground, highlightthickness=0)
        mark.pack(side="left", padx=(0, 7))
        mark.create_line(11, 3, 11, 22, fill=self.colors.muted)
        for a, b, y, color in [(11, 22, 6, self.colors.up_text), (11, 17, 11, self.colors.up_text),
                               (5, 11, 16, self.colors.down_text), (1, 11, 21, self.colors.down_text)]:
            mark.create_line(a, y, b, y, width=2, fill=color)
        self.label(top, self.t("app.title"), 16, bg=self.colors.ground, bold=True).pack(side="left")

        style = ttk.Style(self.window)
        style.theme_use("clam")
        style.configure("Board.TCombobox", fieldbackground=self.colors.raised, background=self.colors.raised,
                        foreground=self.colors.text, arrowcolor=self.colors.text, bordercolor=self.colors.rule, padding=4)
        style.map("Board.TCombobox", fieldbackground=[("readonly", self.colors.raised)], foreground=[("readonly", self.colors.text)],
                  selectbackground=[("readonly", self.colors.raised)], selectforeground=[("readonly", self.colors.text)])
        style.configure("Board.Vertical.TScrollbar", background=self.colors.raised, troughcolor=self.colors.panel,
                        bordercolor=self.colors.panel, arrowcolor=self.colors.muted, lightcolor=self.colors.raised, darkcolor=self.colors.raised,
                        width=8, arrowsize=6)
        self.language_box = ttk.Combobox(top, textvariable=self.chosen_language, width=13,
                                         values=tuple(LOCALES.values()), style="Board.TCombobox", state="readonly")
        self.language_box.pack(side="right")
        self.language_box.bind("<<ComboboxSelected>>", self.change_language)
        self.label(top, self.t("ui.language"), size=9, fg=self.colors.muted, bg=self.colors.ground).pack(side="right", padx=7)
        self.button(top, self.t("theme." + self.colors.other().name), self.toggle_theme).pack(side="right", padx=7)
        self.export_button = self.button(top, self.t("ui.export"), self.export_board)
        self.export_button.pack(side="right", padx=(0, 4))
        self.alerts_button = self.button(commands, self.alerts_caption(), self.open_alerts)
        self.alerts_button.pack(side="left")
        tooltip(self.alerts_button, self.t("alert.empty"), self.font, self.colors)
        self.vix_button = None
        self.trade_button = self.button(commands, self.trade_caption(), self.toggle_trader)
        if self.trader:
            self.trade_button.pack(side="left", padx=(6, 0))
            tooltip(self.trade_button, self.t("trade.hint"), self.font, self.colors)
        if self.vix_feed:
            self.vix_button = self.button(commands, self.vix_caption(), self.open_vix)
            self.vix_button.pack(side="left", padx=(6, 0))
            tooltip(self.vix_button, self.t("vix.hint"), self.font, self.colors)
        self.refresh_button = self.button(commands, self.t("ui.refresh"), self.refresh, True)
        self.refresh_button.pack(side="right")
        self.copy_button = self.button(commands, self.t("ui.copy"), self.copy_report)
        self.copy_button.pack(side="right", padx=(0, 6))
        template = ttk.Combobox(commands, textvariable=self.chosen_template, width=20,
                                values=tuple(self.t(key) for key in TEMPLATES.values()), style="Board.TCombobox", state="readonly")
        template.pack(side="right", padx=(0, 6))
        template.bind("<<ComboboxSelected>>", self.change_template)
        pause = self.button(commands, "", self.toggle, textvariable=self.auto_text)
        pause.pack(side="right", padx=(0, 7))
        provider = ttk.Combobox(commands, textvariable=self.chosen_provider, width=15,
                                values=tuple(self.t(key) for key in PROVIDER_LABELS.values()), style="Board.TCombobox", state="readonly")
        provider.pack(side="right", padx=(0, 8))
        provider.bind("<<ComboboxSelected>>", self.change_source)
        tooltip(provider, self.t("ui.source_hint"), self.font, self.colors)
        self.status_view = self.label(commands, size=9, fg=self.colors.muted, bg=self.colors.ground, textvariable=self.status)
        self.status_view.pack(side="right", padx=(0, 4))
        self.lamp = tk.Canvas(commands, width=11, height=13, bg=self.colors.ground, highlightthickness=0)
        self.lamp.pack(side="right", padx=(4, 5))
        self.lamp_dot = self.lamp.create_oval(2, 3, 9, 10, fill=self.colors.gold, outline="")

        layout = tk.Frame(self.content, bg=self.colors.ground)
        layout.pack(fill="both", expand=True, padx=17, pady=(0, 12))
        layout.grid_columnconfigure(1, weight=1)
        layout.grid_rowconfigure(0, weight=1)
        sidebar = tk.Frame(layout, bg=self.colors.panel, width=269)
        sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 10))
        sidebar.pack_propagate(False)
        self.label(sidebar, self.t("ui.watchlist"), 12, bold=True).pack(fill="x", padx=13, pady=(11, 7))
        add = tk.Frame(sidebar, bg=self.colors.panel)
        add.pack(fill="x", padx=10, pady=(0, 7))
        entry = tk.Entry(add, textvariable=self.add_value, bg=self.colors.ground, fg=self.colors.text, insertbackground=self.colors.text,
                         relief="flat", highlightbackground=self.colors.rule, highlightcolor=self.colors.blue, highlightthickness=1,
                         font=(self.font, 10), width=8)
        entry.pack(side="left", fill="x", expand=True, ipady=4)
        entry.bind("<Return>", lambda _event: self.add_symbol())
        tooltip(entry, self.t("ui.symbol_hint"), self.font, self.colors)
        self.button(add, self.t("ui.add"), self.add_symbol).pack(side="right", padx=(5, 0))

        self.build_sentiment(sidebar)
        viewport = tk.Frame(sidebar, bg=self.colors.panel)
        viewport.pack(fill="both", expand=True, pady=(0, 4))
        self.watch_canvas = tk.Canvas(viewport, bg=self.colors.panel, borderwidth=0, highlightthickness=0,
                                      yscrollincrement=12)
        self.watch_canvas.pack(side="left", fill="both", expand=True)
        self.watch_scrollbar = ttk.Scrollbar(viewport, orient="vertical", style="Board.Vertical.TScrollbar",
                                             command=self.watch_canvas.yview)
        self.watch_canvas.configure(yscrollcommand=self.update_watch_scrollbar)
        self.watch_frame = tk.Frame(self.watch_canvas, bg=self.colors.panel)
        content = self.watch_canvas.create_window((0, 0), window=self.watch_frame, anchor="nw")
        self.watch_frame.bind("<Configure>", self.update_watch_region)
        self.watch_canvas.bind("<Configure>",
                               lambda event: self.watch_canvas.itemconfigure(content, width=event.width))
        self.watch_wheel_delta = 0
        for view in (self.watch_canvas, self.watch_frame, self.watch_scrollbar):
            view.bind("<MouseWheel>", self.scroll_watch)

        detail = tk.Frame(layout, bg=self.colors.panel)
        detail.grid(row=0, column=1, sticky="nsew")
        detail.grid_columnconfigure(0, weight=1)
        detail.grid_rowconfigure(6, weight=1)
        heading = tk.Frame(detail, bg=self.colors.panel)
        heading.grid(row=0, column=0, sticky="ew", padx=12, pady=(9, 7))
        self.title = self.label(heading, size=19, bold=True)
        self.title.pack(side="left")
        self.quote_meta = self.label(heading, size=9, fg=self.colors.muted)
        self.quote_meta.pack(side="right")

        self.auth_bar = tk.Frame(detail, bg=self.colors.raised)
        self.auth_bar.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 7))
        self.label(self.auth_bar, self.t("ui.authorization"), size=9,
                   bg=self.colors.raised, fg=self.colors.muted).pack(side="left", padx=9, pady=5)
        self.button(self.auth_bar, self.t("ui.enable_yahoo"), self.enable_yahoo).pack(side="right", padx=4, pady=2)

        keys = tk.Frame(detail, bg=self.colors.panel)
        keys.grid(row=2, column=0, sticky="ew", padx=12)
        self.key_tiles = []
        for col, (title, tone) in enumerate(((self.t("level.flip"), self.colors.gold),
                                             (self.t("level.positive"), self.colors.up_text),
                                             (self.t("level.negative"), self.colors.down_text))):
            keys.grid_columnconfigure(col, weight=1, uniform="key")
            frame = tk.Frame(keys, bg=self.colors.card, highlightthickness=1, highlightbackground=self.colors.rule)
            frame.grid(row=0, column=col, sticky="nsew", padx=(0, 7) if col < 2 else 0)
            caption = tk.Frame(frame, bg=self.colors.card)
            caption.pack(fill="x", padx=9, pady=(6, 2))
            caption_text = self.label(caption, title, 10, fg=tone, bg=self.colors.card, bold=True, justify="left")
            hint = self.label(caption, "?", 9, fg=self.colors.muted, bg=self.colors.raised, cursor="question_arrow", padx=5)
            hint.pack(side="right", padx=(4, 0))
            caption_text.pack(side="left", fill="x", expand=True)
            caption.bind("<Configure>", lambda event, item=caption_text: item.configure(wraplength=max(90, event.width - 28)))
            tooltip(hint, self.t(TIPS[col]), self.font, self.colors)
            top_value = self.label(frame, "—", 13, bg=self.colors.card, bold=True)
            sub_value = self.label(frame, bg=self.colors.card, fg=self.colors.muted, size=9, justify="left")
            top_value.pack(fill="x", padx=9)
            sub_value.pack(fill="x", padx=9, pady=(1, 6))
            frame.bind("<Configure>", lambda event, item=sub_value: item.configure(wraplength=max(115, event.width - 18)))
            self.key_tiles.append((top_value, sub_value))

        self.summary = self.label(detail, size=10, justify="left", wraplength=650)
        self.summary.grid(row=3, column=0, sticky="ew", padx=12, pady=(7, 4))
        self.far = self.label(detail, size=9, fg=self.colors.muted, justify="left", wraplength=650)
        self.far.grid(row=4, column=0, sticky="ew", padx=12, pady=(0, 5))

        chart_header = tk.Frame(detail, bg=self.colors.ground)
        chart_header.grid(row=5, column=0, sticky="ew", padx=12)
        chart_header.grid_columnconfigure((0, 1), weight=1, uniform="chart")
        self.chart_front = self.label(chart_header, size=10, bg=self.colors.ground, bold=True)
        self.chart_full = self.label(chart_header, size=10, bg=self.colors.ground, bold=True)
        self.chart_front.grid(row=0, column=0, sticky="w", padx=11, pady=5)
        self.chart_full.grid(row=0, column=1, sticky="w", padx=11, pady=5)
        chart_box = tk.Frame(detail, bg=self.colors.ground, width=400, height=145)
        chart_box.grid(row=6, column=0, sticky="nsew", padx=12)
        chart_box.pack_propagate(False)
        self.chart = tk.Label(chart_box, bg=self.colors.panel, fg=self.colors.muted, font=(self.font, 10))
        self.chart.pack(fill="both", expand=True)
        chart_box.bind("<Configure>", self.resize)
        detail.bind("<Configure>", lambda event: self.wrap_notes(event.width))
        self.tech = self.label(detail, size=8, fg=self.colors.muted, justify="left", wraplength=650)
        self.tech.grid(row=7, column=0, sticky="ew", padx=12, pady=(6, 8))
        self.crowding.build(detail)

    def build_sentiment(self, parent):
        card = tk.Frame(parent, bg=self.colors.ground, cursor="hand2", highlightthickness=1,
                        highlightbackground=self.colors.border)
        card.pack(side="bottom", fill="x", padx=9, pady=(4, 9))
        title = self.label(card, self.t("cnn.card_title"), 9, fg=self.colors.muted, bg=self.colors.ground, bold=True,
                           justify="left", wraplength=212, cursor="hand2")
        title.pack(fill="x", padx=8, pady=(5, 1))
        self.sentiment_text = self.label(card, self.t("cnn.loading"), 10, bg=self.colors.ground, bold=True,
                                         justify="left", wraplength=212, cursor="hand2")
        self.sentiment_text.pack(fill="x", padx=8)
        self.sentiment_cache_badge = self.label(card, self.t("cnn.cached"), 8, fg=self.colors.muted, bg=self.colors.ground,
                                                cursor="hand2")
        self.sentiment_bar = tk.Canvas(card, width=188, height=11, bg=self.colors.ground, highlightthickness=0, cursor="hand2")
        self.sentiment_bar.pack(fill="x", padx=8, pady=(2, 4))
        self.sentiment_bar.bind("<Configure>", lambda _event: self.paint_sentiment())
        for widget in (card, title, self.sentiment_text, self.sentiment_cache_badge, self.sentiment_bar):
            widget.bind("<Button-1>", lambda _event: self.open_sentiment())

    def start_trader(self):
        options = self.config["autotrade"]
        if self.trader or not options["enabled"] or self.provider != "public":
            return
        try:
            from .providers import make_provider
            source = make_provider("public", self.config | {"_runtime_data_dir": self.settings.data_dir})
        except Exception:
            logging.exception("Auto-trader could not open a Public.com connection")
            return
        self.trader = AutoTrader(options, self.config["alerts"], source, self.settings.data_dir,
                                 watchlist=self.config["watchlist"])
        self.trader.thread.start()
        # Dry-run comparison: trade every strong GEX pick, logged only (ledger column "variant" = all).
        self.trader_all = AutoTrader(options, self.config["alerts"], source, self.settings.data_dir,
                                     variant="all", force_dry=True, quiet=True)
        self.trader_all.thread.start()

    def trade_caption(self):
        if not self.trader:
            return self.t("trade.off")
        if self.trader.paused:
            return self.t("trade.paused")
        return self.t("trade.live" if self.config["autotrade"]["live"] else "trade.dry")

    def toggle_trader(self):
        if not self.trader:
            return
        self.trader.paused = self.trader_all.paused = not self.trader.paused
        self.trade_button.configure(text=self.trade_caption(),
                                    fg=self.colors.muted if self.trader.paused else self.colors.text)

    def trade_words(self, event):
        d = event.detail
        side = self.t("trade.call" if event.direction == "up" else "trade.put")
        title = self.t(f"trade.{event.kind}", side=side)
        stamp = event.at.astimezone(self.zone)
        parts = []
        if d.get("contract"):
            parts.append(self.t("trade.contract", quantity=d.get("quantity", ""), contract=d["contract"],
                                price=f"{d.get('price', 0):.2f}"))
        if d.get("stop") is not None:
            parts.append(self.t("trade.stop_at", stop=f"{d['stop']:.2f}", locked=f"{d.get('locked', 0):+g}"))
        if d.get("gain") is not None:
            parts.append(self.t("trade.gain", gain=f"{d['gain']:+.1f}"))
        if d.get("reason"):
            parts.append(str(d["reason"]))
        if d.get("lean") is not None:
            parts.append(self.t("trade.lean", lean=f"{d['lean']:+.2f}"))
        return f"{stamp:%m-%d %H:%M}  {event.symbol} · {title}", " · ".join(parts)

    def vix_tone(self, curve):
        return {"vix.up": self.colors.up_text, "vix.flat": self.colors.gold, "vix.down": self.colors.down_text}[curve.shape]

    def vix_caption(self):
        curve = self.vix_curve
        if not curve:
            return self.t("vix.button")
        return f"VIX {curve.now[1]:.2f} · 9D/3M {curve.ratio:.2f} · {self.t(curve.status)}"

    def open_vix(self):
        if self.vix_popup and self.vix_popup.winfo_exists():
            self.vix_popup.lift()
            return
        popup = self.vix_popup = tk.Toplevel(self.window, bg=self.colors.panel)
        popup.title(self.t("vix.title"))
        popup.transient(self.window)
        popup.geometry("760x500")
        popup.minsize(480, 340)
        self.vix_headline = self.label(popup, self.t(self.vix_state), 14, bold=True, bg=self.colors.panel,
                                       justify="left")
        self.vix_headline.pack(fill="x", padx=16, pady=(14, 2))
        self.vix_note = self.label(popup, self.t("vix.legend", time="—"), 9, fg=self.colors.muted, bg=self.colors.panel,
                                   justify="left")
        self.vix_note.pack(fill="x", padx=16)
        self.label(popup, self.t("vix.hint"), 9, fg=self.colors.muted, bg=self.colors.panel, justify="left",
                   wraplength=720).pack(side="bottom", fill="x", padx=16, pady=(4, 12))
        self.vix_canvas = tk.Canvas(popup, bg=self.colors.panel, highlightthickness=0)
        self.vix_canvas.pack(fill="both", expand=True, padx=16, pady=(6, 0))
        self.vix_canvas.bind("<Configure>", lambda _event: self.paint_vix())
        popup.bind("<Escape>", lambda _event: popup.destroy())
        self.paint_vix()

    def paint_vix(self):
        if self.vix_button:
            curve = self.vix_curve
            self.vix_button.configure(text=self.vix_caption(), fg=self.vix_tone(curve) if curve else self.colors.text)
        if not (self.vix_popup and self.vix_popup.winfo_exists()):
            return
        curve = self.vix_curve
        canvas = self.vix_canvas
        canvas.delete("all")
        if not curve:
            self.vix_headline.configure(text=self.t(self.vix_state), fg=self.colors.muted)
            return
        tone = self.vix_tone(curve)
        before = f" ({curve.previous_ratio:.2f})" if curve.previous_ratio else ""
        stale = f" · {self.t('vix.stale')}" if self.vix_state == "vix.stale" else ""
        self.vix_headline.configure(text=f"{self.t(curve.status)} · " + self.t(
            "vix.summary", vix=f"{curve.now[1]:.2f}", ratio=f"{curve.ratio:.2f}", before=before,
            shape=self.t(curve.shape)) + stale, fg=tone)
        when = curve.at.astimezone(self.zone).strftime("%m-%d %H:%M") if curve.at else "—"
        self.vix_note.configure(text=self.t("vix.legend", time=when))
        width, height = max(200, canvas.winfo_width()), max(160, canvas.winfo_height())
        values = [v for v in (*curve.now, *curve.previous) if v]
        low, high = min(values), max(values)
        pad = (high - low) * .2 or 1
        low, high = low - pad, high + pad
        left, right, top, bottom = 52, width - 40, 30, height - 40
        x = lambda i: left + (right - left) * i / (len(curve.now) - 1)
        y = lambda v: bottom - (bottom - top) * (v - low) / (high - low)
        step = max(.5, round((high - low) / 5 * 2) / 2)
        level = math.ceil(low / step) * step
        while level <= high:
            canvas.create_line(left, y(level), right, y(level), fill=self.colors.grid)
            canvas.create_text(left - 8, y(level), text=f"{level:g}", fill=self.colors.muted, font=(self.font, 9), anchor="e")
            level += step
        previous = [(x(i), y(v)) for i, v in enumerate(curve.previous) if v]
        if len(previous) > 1:
            canvas.create_line(*[c for point in previous for c in point], fill=self.colors.muted, width=2, dash=(6, 4))
        points = [(x(i), y(v)) for i, v in enumerate(curve.now)]
        canvas.create_line(*[c for point in points for c in point], fill=tone, width=3)
        for i, ((px, py), value, label) in enumerate(zip(points, curve.now, curve.labels)):
            # Each label sits on the outer side of its line, so "now" and "previous close" never collide.
            prior = curve.previous[i]
            above = prior is None or value >= prior
            if prior:
                qy = y(prior)
                canvas.create_oval(px - 3, qy - 3, px + 3, qy + 3, fill=self.colors.muted, outline="")
                canvas.create_text(px, qy + (12 if above else -12), text=f"{prior:.2f}", fill=self.colors.muted,
                                   font=(self.font, 9), anchor="n" if above else "s")
            canvas.create_oval(px - 5, py - 5, px + 5, py + 5, fill=tone, outline="")
            canvas.create_text(px, py + (-10 if above else 10), text=f"{value:.2f}", fill=self.colors.text,
                               font=(self.font, 11, "bold"), anchor="s" if above else "n")
            canvas.create_text(px, height - 12, text=label, fill=self.colors.text, font=(self.font, 10))

    def rebuild_tiles(self):
        for widget in self.watch_frame.winfo_children():
            widget.destroy()
        self.tiles.clear()
        for ticker in self.config["watchlist"]:
            tile = tk.Frame(self.watch_frame, bg=self.colors.ground, cursor="hand2", takefocus=True,
                            highlightthickness=1, highlightcolor=self.colors.blue, highlightbackground=self.colors.panel)
            tile.pack(fill="x", padx=7, pady=(0, 6))
            tile.grid_columnconfigure(1, weight=1)
            name = self.label(tile, ticker, 11, bold=True, bg=self.colors.ground)
            price = self.label(tile, "—", 11, bold=True, bg=self.colors.ground)
            metrics = tk.Frame(tile, bg=self.colors.ground)
            metrics.grid(row=1, column=0, columnspan=3, sticky="ew")
            metrics.grid_columnconfigure(0, weight=1)
            flip = self.label(metrics, "Flip  —", 9, fg=self.colors.muted, bg=self.colors.ground)
            change_label = self.label(metrics, size=9, fg=self.colors.muted, bg=self.colors.ground, padx=4)
            badge = self.label(tile, self.t("status.wait_quote"), 9, fg=self.colors.muted, bg=self.colors.raised, padx=5,
                               justify="left", wraplength=202)
            name.grid(row=0, column=0, sticky="w", padx=8, pady=(5, 0))
            price.configure(padx=4)
            price.grid(row=0, column=1, sticky="e", padx=(4, 9), pady=(5, 0))
            flip.grid(row=0, column=0, sticky="w", padx=(8, 4))
            change_label.grid(row=0, column=1, sticky="e", padx=(4, 9))
            badge.grid(row=2, column=0, columnspan=3, sticky="w", padx=8, pady=(2, 5))
            if len(self.config["watchlist"]) > 1:
                remove = tk.Button(tile, text="×", command=lambda symbol=ticker: self.remove_symbol(symbol),
                                   bg=self.colors.panel, fg=self.colors.muted, bd=0, padx=4, pady=0,
                                   activebackground=self.colors.hover, font=(self.font, 11), cursor="hand2")
                remove.grid(row=0, column=2, sticky="ne", padx=(0, 5), pady=(4, 0))
                tooltip(remove, self.t("ui.remove", ticker=ticker), self.font, self.colors)
                remove.bind("<MouseWheel>", self.scroll_watch)
            for widget in (tile, metrics, name, price, flip, change_label, badge):
                widget.bind("<Button-1>", lambda _event, symbol=ticker: self.select(symbol))
                widget.bind("<Button-3>", lambda event, symbol=ticker: self.ask_remove(event, symbol))
                widget.bind("<MouseWheel>", self.scroll_watch)
            tile.bind("<Return>", lambda _event, symbol=ticker: self.select(symbol))
            tile.bind("<FocusIn>", lambda event: self.reveal_watch_tile(event.widget))
            self.tiles[ticker] = (tile, name, price, flip, change_label, badge)
        self.paint_tiles()

    def wrap_notes(self, width):
        for widget in (self.summary, self.far, self.tech):
            widget.configure(wraplength=max(400, width - 30))

    def update_watch_region(self, _event):
        self.watch_canvas.configure(scrollregion=self.watch_canvas.bbox("all"))

    def update_watch_scrollbar(self, first, last):
        self.watch_scrollbar.set(first, last)
        fits = float(first) <= 0 and float(last) >= 1
        if fits and self.watch_scrollbar.winfo_manager():
            self.watch_scrollbar.pack_forget()
        elif not fits and not self.watch_scrollbar.winfo_manager():
            self.watch_scrollbar.pack(side="right", fill="y", before=self.watch_canvas)

    def scroll_watch(self, event):
        first, last = self.watch_canvas.yview()
        if first <= 0 and last >= 1:
            return
        self.watch_wheel_delta += event.delta
        steps = int(self.watch_wheel_delta / 120)
        if steps:
            self.watch_wheel_delta -= steps * 120
            self.watch_canvas.yview_scroll(-steps * 3, "units")
        return "break"

    def reveal_watch_tile(self, tile):
        top = self.watch_canvas.canvasy(0)
        height = self.watch_canvas.winfo_height()
        tile_top = tile.winfo_y()
        tile_bottom = tile_top + tile.winfo_height()
        if tile_top < top:
            self.watch_canvas.yview_moveto(tile_top / self.watch_frame.winfo_height())
        elif tile_bottom > top + height:
            self.watch_canvas.yview_moveto((tile_bottom - height) / self.watch_frame.winfo_height())

    def persist(self):
        try:
            self.settings.save()
        except OSError:
            self.set_status("status.config_failed", self.colors.down_text)

    def select(self, ticker, refresh_all=False):
        self.selected = ticker
        self.config["selected_symbol"] = ticker
        self.persist()
        self.paint_tiles()
        self.paint_panel()
        if refresh_all:
            self.request()
        elif not (self.cards.get(ticker, {}).get("all") or {}).get("put_call"):
            self.request((ticker,))

    def add_symbol(self):
        try:
            ticker = normalize_symbol(self.add_value.get())
        except ValueError as error:
            self.set_status(error_message(error), self.colors.gold)
            return
        self.add_value.set("")
        if ticker not in self.config["watchlist"]:
            self.config["watchlist"].append(ticker)
            self.rebuild_tiles()
        self.select(ticker, refresh_all=True)
        self.window.update_idletasks()
        self.reveal_watch_tile(self.tiles[ticker][0])

    def ask_remove(self, event, ticker):
        menu = tk.Menu(self.window, tearoff=False, bg=self.colors.raised, fg=self.colors.text)
        menu.add_command(label=self.t("ui.remove", ticker=ticker), command=lambda: self.remove_symbol(ticker))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def remove_symbol(self, ticker):
        if len(self.config["watchlist"]) <= 1 or ticker not in self.config["watchlist"]:
            return
        self.config["watchlist"].remove(ticker)
        self.cards.pop(ticker, None)
        self.errors.pop(ticker, None)
        self.images.pop(ticker, None)
        self.monitor.forget(ticker)
        if self.selected == ticker:
            self.selected = next(iter(self.config["watchlist"]), None)
        self.config["selected_symbol"] = self.selected
        self.persist()
        self.rebuild_tiles()
        self.paint_panel()
        self.request()

    def paint_tiles(self):
        for ticker, (frame, name, price, flip_label, change_label, badge) in self.tiles.items():
            card = self.cards.get(ticker)
            selected = ticker == self.selected
            bg = self.colors.selected if selected else self.colors.card
            frame.configure(bg=bg, highlightbackground=self.colors.blue if selected else self.colors.rule)
            for item in (name, price, flip_label.master, flip_label, change_label):
                item.configure(bg=bg)
            if card:
                flip, state, tint, _, _ = board.read_view(card, self.colors)
                change = card.get("change_pct")
                price.configure(text=board.display_price(card["spot"]))
                change_label.configure(text=f"{change:+.2f}%" if change is not None else "")
                flip_label.configure(text=f"Flip  {board.display_price(flip.estimate)}" if flip else "Flip  —")
                badge_bg = self.colors.up_bg if tint == self.colors.up_text else self.colors.down_bg if tint == self.colors.down_text else self.colors.raised
                label = self.t("badge.demo", state=self.t(state)) if card["provider"] == "demo" else self.t(state)
                badge.configure(text=label, fg=tint, bg=badge_bg)
            else:
                price.configure(text="—")
                change_label.configure(text="")
                flip_label.configure(text="Flip  —")
                badge.configure(text=self.t("status.no_quote" if ticker in self.errors else "status.wait_quote"), fg=self.colors.muted, bg=self.colors.raised)

    def paint_panel(self):
        self.crowding.refresh()
        has_levels = any(panel and panel["levels"]
                         for panel in (self.cards.get(self.selected, {}).get("front"),
                                       self.cards.get(self.selected, {}).get("all")))
        self.export_button.configure(state="normal" if has_levels else "disabled")
        if self.provider == "yahoo" and not self.config["yahoo"]["allow_network"]:
            self.auth_bar.grid()
        else:
            self.auth_bar.grid_remove()
        card = self.cards.get(self.selected)
        self.copy_button.configure(state="normal" if card else "disabled")
        self.refresh_button.configure(state="normal" if self.selected else "disabled")
        self.title.configure(text=self.selected or self.t("status.watch_empty"))
        if not card:
            self.quote_meta.configure(text="")
            for top, sub in self.key_tiles:
                top.configure(text="—")
                sub.configure(text="")
            notice = self.errors.get(self.selected, "status.wait_chain" if self.selected else "status.enter_symbol")
            self.summary.configure(text=self.t(notice))
            for item in (self.far, self.tech):
                item.configure(text="")
            self.chart_front.configure(text=self.t("chart.near"))
            self.chart_full.configure(text=self.t("chart.expiries"))
            self.active_chart = None
            self.draw_chart()
            return
        symbol, spot = card["symbol"], card["spot"]
        stamp = datetime.fromisoformat(card["quote_at"] or card["captured"]).astimezone(self.zone)
        stamp_label = self.t("quote.timestamp" if card["quote_at"] else "quote.captured")
        tz_label = self.t("quote.shanghai") if self.zone.key == "Asia/Shanghai" else stamp.tzname()
        self.title.configure(text=f"{symbol}  {board.display_price(spot)}")
        self.quote_meta.configure(text=f"{self.t(card['source'])} · {self.t(card['kind'])} · {stamp_label} {stamp:%m-%d %H:%M} {tz_label}")
        flip, state, color, positive, negative = board.read_view(card, self.colors)
        front, whole = card["front"], card["all"]
        flip_top, flip_note = self.key_tiles[0]
        if flip:
            distance = board.distance_pct(spot, flip)
            flip_top.configure(text=board.display_price(flip.estimate))
            distance_text = self.t("level.distance", distance=f"{distance:+.2f}%")
            flip_note.configure(text=f"{distance_text} · {self.t(state)}", fg=color)
        else:
            flip_top.configure(text=self.t("level.no_flip"))
            flip_note.configure(text=self.t(state), fg=color)
        for (top, sub), points in zip(self.key_tiles[1:], (positive, negative)):
            top.configure(text=board.level_text(points[0]) if points else self.t("level.no_near"))
            range_label = self.t("level.near_band", percent=f"{card['near']:.0%}")
            sub.configure(text=board.level_text(points[1]) if len(points) > 1 else range_label, fg=self.colors.muted)

        self.summary.configure(text="\n".join(board.trader_summary(card, translate=self.t)))
        far = board.far_walls(whole["levels"], spot, card["near"]) if whole else (None, None)
        distant = [f"{self.t(side)} {board.level_text(point)}"
                   for side, point in zip(("level.above", "level.below"), far) if point]
        extra = self.t("level.far", levels=" / ".join(distant)) if distant else ""
        if self.errors.get(symbol):
            extra += (" · " if extra else "") + self.t(self.errors[symbol])
        self.far.configure(text=extra)
        self.chart_front.configure(text=board.scope_title(front, self.t))
        if whole:
            captured = datetime.fromisoformat(whole["captured"]).astimezone(self.zone)
            self.chart_full.configure(text=f"{board.scope_title(whole, self.t)} · {captured:%H:%M}")
        else:
            self.chart_full.configure(text=self.t("chart.pending"))
        coverage = self.t("chart.left", valid=f"{front['valid']:,}", expected=f"{front['expected']:,}")
        if whole:
            coverage += " · " + self.t("chart.right", valid=f"{whole['valid']:,}", expected=f"{whole['expected']:,}")
        model = {"yahoo": "chart.model", "public": "chart.model_public"}.get(card["provider"])
        source = self.t(model) if model and has_levels else self.t(card["source"])
        info = [source, self.t("chart.legend"), self.t("chart.units"), self.t("chart.coverage", coverage=coverage)]
        info.extend(self.t(warning) for warning in card["warnings"])
        self.tech.configure(text=" ".join(info))

        self.active_chart = None
        if front["levels"] or (whole and whole["levels"]):
            self.active_chart = symbol, card, (card["captured"], whole["captured"] if whole else None, card["provider"])
        self.draw_chart()

    def resize(self, _event):
        if self.resize_job is not None:
            self.window.after_cancel(self.resize_job)
        self.resize_job = self.window.after(100, self.draw_chart)

    def draw_chart(self):
        if self.resize_job is not None:
            self.window.after_cancel(self.resize_job)
            self.resize_job = None
        image = None
        if self.active_chart is not None:
            # Render at the chart area's exact pixel size so the chart fills it at any window size.
            symbol, card, key = self.active_chart
            size = (max(160, self.chart.winfo_width() - 4), max(80, self.chart.winfo_height() - 6))
            cached = self.images.get(symbol)
            if cached and cached[:2] == (key, size):
                image = cached[2]
            else:
                try:
                    image = board.dashboard_chart(card, self.colors, dpi=self.window.winfo_fpixels("1i"), size=size)
                    self.images[symbol] = key, size, image
                except (ValueError, OSError, ImportError, RuntimeError):
                    logging.exception("Dashboard rendering failed")
        if image is None:
            self.image_ref = None
            self.chart.configure(image="", text=self.t("status.wait_chart"))
            return
        from PIL import ImageTk
        self.image_ref = ImageTk.PhotoImage(image, master=self.window)
        self.chart.configure(image=self.image_ref, text="")

    def set_status(self, text, color):
        self.last_status = (text, color)
        self.status.set(self.t(text))
        self.lamp.itemconfigure(self.lamp_dot, fill=color)

    def change_language(self, _event=None):
        language = next(code for code, name in LOCALES.items() if name == self.chosen_language.get())
        self.config["language"] = language
        if language == self.t.language:
            self.persist()
            return
        self.t = Translator(language)
        self.font = screen_font(self.window, language)
        self.window.title(f"{self.t('app.title')} v{__version__}")
        self.rebuild_appearance()

    def toggle_theme(self):
        old = self.colors
        self.colors = old.other()
        self.config["theme"] = self.colors.name
        message, color = self.last_status
        role = next((name for name in ("up_text", "down_text", "gold") if getattr(old, name) == color), "muted")
        self.last_status = message, getattr(self.colors, role)
        self.images.clear()
        self.rebuild_appearance()

    def rebuild_appearance(self):
        self.window.configure(bg=self.colors.ground)
        scroll = self.watch_canvas.yview()[0]
        for job in ("resize_job", "copy_job"):
            callback = getattr(self, job)
            if callback is not None:
                self.window.after_cancel(callback)
                setattr(self, job, None)
        self.content.destroy()
        self.chosen_provider.set(self.t(PROVIDER_LABELS[self.provider]))
        self.chosen_template.set(self.t(TEMPLATES[self.config["copy_template"]]))
        self.auto_text.set(self.t("ui.pause" if self.config["auto_refresh"] else "ui.resume"))
        self.build()
        self.set_status(*self.last_status)
        self.rebuild_tiles()
        self.watch_canvas.yview_moveto(scroll)
        self.paint_panel()
        self.paint_sentiment()
        self.paint_vix()
        if self.sentiment_popup and self.sentiment_popup.winfo_exists():
            self.sentiment_popup.title(self.t("cnn.title"))
            self.sentiment_popup.configure(bg=self.colors.panel)
            self.sentiment_body.configure(bg=self.colors.panel)
            self.draw_sentiment_detail()
        if self.alert_popup and self.alert_popup.winfo_exists():
            self.alert_popup.destroy()
            self.open_alerts()
        if self.vix_popup and self.vix_popup.winfo_exists():
            self.vix_popup.destroy()
            self.open_vix()
        self.persist()

    def change_source(self, _event=None):
        provider = next(name for name, label in PROVIDER_LABELS.items() if self.t(label) == self.chosen_provider.get())
        self.set_provider(provider)

    def set_provider(self, provider):
        self.provider = provider
        self.chosen_provider.set(self.t(PROVIDER_LABELS[provider]))
        self.config["provider"] = provider
        if provider == "public" and not self.trader:
            self.start_trader()
            if self.trader and not self.trade_button.winfo_manager():
                self.trade_button.pack(side="left", padx=(6, 0), after=self.alerts_button)
        if self.trader:
            self.trade_button.configure(text=self.trade_caption())
        self.cards.clear()
        self.errors.clear()
        self.images.clear()
        self.monitor.reset()
        self.refreshed.clear()
        self.persist()
        self.paint_tiles()
        self.paint_panel()
        self.request()
        if self.auto_job is not None:
            self.window.after_cancel(self.auto_job)
        self.auto_job = self.window.after(int(self.settings.refresh_seconds(provider) * 1000), self.auto_poll)

    def enable_yahoo(self):
        if self.confirm(self.t("ui.enable_yahoo"), self.t("ui.enable_yahoo_question")):
            self.config["yahoo"]["allow_network"] = True
            self.set_provider("yahoo")

    def confirm(self, title, description):
        popup = tk.Toplevel(self.window, bg=self.colors.panel)
        popup.title(title)
        popup.transient(self.window)
        popup.resizable(False, False)
        body = tk.Frame(popup, bg=self.colors.panel)
        body.pack(fill="both", padx=15, pady=13)
        result = False

        def close(confirmed=False):
            nonlocal result
            result = confirmed
            popup.destroy()

        self.label(body, description, size=10, justify="left", wraplength=410).pack(fill="x", pady=(0, 10))
        yes = self.button(body, self.t("dialog.yes"), lambda: close(True), True)
        yes.pack(side="right")
        self.button(body, self.t("dialog.no"), close).pack(side="right", padx=(0, 6))
        popup.bind("<Escape>", lambda _event: close())
        popup.bind("<Return>", lambda _event: close(True))
        popup.protocol("WM_DELETE_WINDOW", close)
        popup.grab_set()
        yes.focus_set()
        self.window.wait_window(popup)
        return result

    def change_template(self, _event=None):
        self.config["copy_template"] = next(name for name, label in TEMPLATES.items()
                                            if self.t(label) == self.chosen_template.get())
        self.persist()

    def request(self, symbols=None, *, manual=False):
        options = self.config | {"_runtime_data_dir": self.settings.data_dir}
        self.generation = self.worker.submit(self.provider, options,
                                             symbols if symbols is not None else self.config["watchlist"],
                                             self.selected, manual=manual)
        self.set_status("status.waiting" if self.selected else "status.watch_empty", self.colors.gold)

    def refresh(self):
        if self.selected:
            self.request((self.selected,), manual=True)

    def toggle(self):
        self.config["auto_refresh"] = not self.config["auto_refresh"]
        self.auto_text.set(self.t("ui.pause" if self.config["auto_refresh"] else "ui.resume"))
        self.persist()
        if self.config["auto_refresh"]:
            self.request()

    def auto_poll(self):
        if self.config["auto_refresh"] and self.generation is None and self.config["watchlist"]:
            self.request()
        self.auto_job = self.window.after(int(self.settings.refresh_seconds(self.provider) * 1000), self.auto_poll)

    def export_board(self):
        card = self.cards.get(self.selected)
        if not card:
            return
        path = filedialog.asksaveasfilename(parent=self.window, title=self.t("ui.export"),
                                           initialfile=f"GEX-{self.selected}.png",
                                           defaultextension=".png", filetypes=[("PNG", "*.png")])
        if not path:
            return
        labels = ("level.flip", "level.positive", "level.negative")
        metrics = [(self.t(label), top.cget("text"), sub.cget("text"))
                   for label, (top, sub) in zip(labels, self.key_tiles)]
        watchlist = [(symbol, tile[2].cget("text"), tile[4].cget("text")) for symbol, tile in self.tiles.items()]
        try:
            save_board(path, self.colors, board.dashboard_chart(card, self.colors, dpi=250),
                       title=self.title.cget("text"), meta=self.quote_meta.cget("text"), metrics=metrics,
                       headings=(self.chart_front.cget("text"), self.chart_full.cget("text")),
                       summary=self.summary.cget("text"), footer=self.tech.cget("text"),
                       watchlist_title=self.t("ui.watchlist"), watchlist=watchlist,
                       sentiment=f"{self.t('cnn.card_title')}  {self.sentiment_text.cget('text')}",
                       font_family=self.font)
        except (OSError, RuntimeError, ValueError):
            logging.exception("Dashboard export failed")
            self.set_status("status.export_failed", self.colors.down_text)
        else:
            self.set_status("status.export_saved", self.colors.up_text)

    def copy_report(self):
        card = self.cards.get(self.selected)
        if not card:
            return
        try:
            self.window.clipboard_clear()
            self.window.clipboard_append(board.clipboard_report(
                card, self.config["copy_template"], self.t, crowding=self.crowding.copy_reference()))
        except TclError:
            self.set_status("status.clipboard_failed", self.colors.down_text)
            return
        self.copy_button.configure(text=self.t("ui.copied"))
        if self.copy_job is not None:
            self.window.after_cancel(self.copy_job)
        self.copy_job = self.window.after(1500, self.reset_copy_button)

    def reset_copy_button(self):
        self.copy_job = None
        self.copy_button.configure(text=self.t("ui.copy"))

    def alerts_caption(self):
        return self.t("ui.alerts_count", count=self.unseen_alerts) if self.unseen_alerts else self.t("ui.alerts")

    def alert_words(self, alert):
        if isinstance(alert, TradeEvent):
            return self.trade_words(alert)
        title = self.t(f"alert.{alert.direction}")
        reason = self.t(f"alert.{alert.rule}", level=board.display_level(alert.level))
        reason += " " + self.t(f"alert.bias_{alert.bias}")
        stamp = alert.at.astimezone(self.zone)
        return (f"{stamp:%m-%d %H:%M}  {alert.symbol} {board.display_price(alert.spot)} · {title} "
                f"· {alert.score:.0f}/100", reason)

    def run_monitor(self):
        """Check every symbol refreshed in the finished cycle; alert only on fresh signals."""
        symbols, self.refreshed = self.refreshed, set()
        now = datetime.now(UTC)
        # Market symbols first, so their half-hour move is current when the others are scored.
        order = sorted(symbols, key=lambda symbol: symbol not in self.config["alerts"]["market_symbols"])
        fresh = [alert for symbol in order for alert in self.monitor.check(self.cards.get(symbol), now)]
        self.write_candidates()
        if not fresh:
            return
        self.alerts[:0] = fresh
        del self.alerts[200:]
        self.unseen_alerts += len(fresh)
        self.alerts_button.configure(text=self.alerts_caption())
        try:
            self.settings.data_dir.mkdir(parents=True, exist_ok=True)
            with open(self.settings.data_dir / "alerts.log", "a", encoding="utf-8") as log:
                log.writelines(" · ".join(self.alert_words(alert)) + "\n" for alert in fresh)
        except OSError:
            logging.exception("Could not write the alert log")
        if self.alert_popup and self.alert_popup.winfo_exists():
            self.fill_alerts()
        options = self.config["alerts"]
        if options["sound"]:
            self.window.bell()
        if options["popup"]:
            for alert in fresh:
                self.show_toast(alert)

    def show_trades(self, events):
        self.alerts[:0] = events[::-1]
        del self.alerts[200:]
        self.unseen_alerts += len(events)
        self.alerts_button.configure(text=self.alerts_caption())
        if self.alert_popup and self.alert_popup.winfo_exists():
            self.fill_alerts()
        if self.config["alerts"]["sound"]:
            self.window.bell()
        for event in events:
            self.show_toast(event)

    def write_candidates(self):
        """Append every scored setup (sent or skipped) to alert-candidates.log for calibration."""
        journal, self.monitor.journal = self.monitor.journal, []
        if not journal:
            return
        try:
            with open(self.settings.data_dir / "alert-candidates.log", "a", encoding="utf-8") as log:
                for alert, outcome in journal:
                    log.write(f"{alert.at.astimezone(self.zone):%Y-%m-%d %H:%M} {alert.symbol} {alert.direction} "
                              f"{alert.rule} level {alert.level:.2f} price {alert.spot:.2f} "
                              f"score {alert.score:.1f} bias {alert.bias} {outcome}\n")
        except OSError:
            logging.exception("Could not write the alert candidates log")

    def show_toast(self, alert):
        self.toasts = [toast for toast in self.toasts if toast.winfo_exists()]
        tone = self.colors.up_text if alert.direction == "up" else self.colors.down_text
        toast = tk.Toplevel(self.window, bg=tone)
        toast.overrideredirect(True)
        toast.attributes("-topmost", True)
        body = tk.Frame(toast, bg=self.colors.panel, cursor="hand2")
        body.pack(fill="both", expand=True, padx=(4, 1), pady=1)
        header, reason = self.alert_words(alert)
        parts = [self.label(body, header.split("  ", 1)[1], 11, fg=tone, bold=True),
                 self.label(body, reason, 10, justify="left", wraplength=330),
                 self.label(body, self.t("alert.open", symbol=alert.symbol), 8, fg=self.colors.muted)]
        for part, pad in zip(parts, ((9, 2), (0, 3), (0, 8))):
            part.pack(fill="x", padx=11, pady=pad)

        def close(_event=None):
            if toast.winfo_exists():
                toast.destroy()

        def open_symbol(_event=None):
            close()
            self.window.deiconify()
            self.window.lift()
            if alert.symbol in self.tiles:
                self.select(alert.symbol)

        for widget in (body, *parts):
            widget.bind("<Button-1>", open_symbol)
        toast.update_idletasks()
        width, height = max(360, toast.winfo_reqwidth()), toast.winfo_reqheight()
        bottom = self.window.winfo_screenheight() - 64 - sum(t.winfo_height() + 8 for t in self.toasts)
        toast.geometry(f"{width}x{height}+{self.window.winfo_screenwidth() - width - 18}+{max(0, bottom - height)}")
        self.toasts.append(toast)
        toast.after(int(self.config["alerts"]["popup_seconds"] * 1000), close)

    def open_alerts(self):
        self.unseen_alerts = 0
        self.alerts_button.configure(text=self.alerts_caption())
        if self.alert_popup and self.alert_popup.winfo_exists():
            self.alert_popup.lift()
            return
        popup = self.alert_popup = tk.Toplevel(self.window, bg=self.colors.panel)
        popup.title(self.t("alert.log_title"))
        popup.transient(self.window)
        popup.geometry("620x440")
        self.label(popup, self.t("alert.note"), 9, fg=self.colors.muted).pack(side="bottom", fill="x", padx=14, pady=(4, 10))
        self.alert_list = tk.Text(popup, bg=self.colors.panel, fg=self.colors.text, relief="flat", wrap="word",
                                  font=(self.font, 10), padx=14, pady=10, highlightthickness=0, cursor="arrow")
        self.alert_list.pack(fill="both", expand=True)
        self.alert_list.tag_configure("up", foreground=self.colors.up_text, font=(self.font, 10, "bold"))
        self.alert_list.tag_configure("down", foreground=self.colors.down_text, font=(self.font, 10, "bold"))
        self.alert_list.tag_configure("muted", foreground=self.colors.muted)
        popup.bind("<Escape>", lambda _event: popup.destroy())
        self.fill_alerts()

    def fill_alerts(self):
        view = self.alert_list
        view.configure(state="normal")
        view.delete("1.0", "end")
        if not self.alerts:
            view.insert("end", self.t("alert.empty"), "muted")
        for alert in self.alerts:
            header, reason = self.alert_words(alert)
            view.insert("end", header + "\n", alert.direction)
            view.insert("end", reason + "\n\n")
        view.configure(state="disabled")

    def tick(self):
        refresh_tiles, refresh_panel = False, False
        while True:
            try:
                generation, event, payload = self.worker.messages.get_nowait()
            except Empty:
                break
            if generation != self.generation:
                continue
            if event == "card":
                symbol = payload["symbol"]
                if symbol in self.tiles:
                    self.cards[symbol] = payload
                    self.refreshed.add(symbol)
                    self.errors.pop(symbol, None)
                    refresh_tiles = True
                    refresh_panel |= symbol == self.selected
            elif event == "symbol_error":
                symbol, message = payload
                self.errors[symbol] = message
                refresh_tiles = True
                refresh_panel |= symbol == self.selected
            elif event == "done":
                self.generation = None
                try:
                    self.run_monitor()
                except (TclError, KeyError, TypeError, ValueError):
                    logging.exception("Watchlist monitor failed")  # never stop the refresh loop
                if self.trader and self.provider == "public":
                    self.trader.submit(self.cards)
                    self.trader_all.submit(self.cards)
            elif event == "ready":
                if self.selected in self.errors:
                    self.set_status(self.errors[self.selected], self.colors.down_text)
                else:
                    self.set_status(payload, self.colors.up_text)
            elif event == "error":
                self.set_status(payload, self.colors.down_text)
                if self.selected:
                    self.errors[self.selected] = payload
                    refresh_panel = True
            elif event == "demo":
                self.set_status("provider.demo", self.colors.gold)
            elif event == "loading":
                self.set_status(payload, self.colors.gold)
        if refresh_tiles:
            self.paint_tiles()
        if refresh_panel:
            self.paint_panel()
        if self.sentiment_feed:
            changed = False
            while True:
                try:
                    self.sentiment_value, self.sentiment_state = self.sentiment_feed.messages.get_nowait()
                    changed = True
                except Empty:
                    break
            if changed:
                self.paint_sentiment()
                if self.sentiment_popup and self.sentiment_popup.winfo_exists():
                    self.draw_sentiment_detail()
        if self.trader:
            events = []
            while True:
                try:
                    events.append(self.trader.messages.get_nowait())
                except Empty:
                    break
            if events:
                self.show_trades(events)
        if self.vix_feed:
            changed = False
            while True:
                try:
                    self.vix_curve, self.vix_state = self.vix_feed.messages.get_nowait()
                    changed = True
                except Empty:
                    break
            if changed:
                self.paint_vix()
        self.crowding.tick()
        self.window.after(250, self.tick)

    def paint_sentiment(self):
        value = self.sentiment_value
        if value:
            change = f" ({delta_text(value.change)})" if value.change is not None else ""
            self.sentiment_text.configure(text=f"{value.score:.1f} · {self.t(value.rating)}{change}", fg=self.colors.text)
        else:
            self.sentiment_text.configure(text=self.t(self.sentiment_state), fg=self.colors.muted)
        cached = value and self.sentiment_state == "cnn.cached"
        packed = bool(self.sentiment_cache_badge.winfo_manager())
        if cached and not packed:
            self.sentiment_cache_badge.pack(fill="x", padx=8, before=self.sentiment_bar)
        elif packed and not cached:
            self.sentiment_cache_badge.pack_forget()
        canvas = self.sentiment_bar
        canvas.delete("all")
        width = max(12, canvas.winfo_width() - 3)
        for index, color in enumerate(MARKET_COLORS):
            canvas.create_rectangle(1 + width * index / 5, 4, width * (index + 1) / 5, 8,
                                    fill=color if value else self.colors.rule, outline="")
        if value:
            x = min(width, max(2, 1 + width * value.score / 100))
            canvas.create_line(x, 1, x, 11, fill=self.colors.text, width=2)

    def open_sentiment(self):
        if self.sentiment_popup and self.sentiment_popup.winfo_exists():
            self.sentiment_popup.lift()
            return
        self.sentiment_popup = tk.Toplevel(self.window, bg=self.colors.panel)
        self.sentiment_popup.title(self.t("cnn.title"))
        self.sentiment_popup.geometry("500x625")
        self.sentiment_popup.transient(self.window)
        self.sentiment_body = tk.Frame(self.sentiment_popup, bg=self.colors.panel)
        self.sentiment_body.pack(fill="both", expand=True, padx=16, pady=12)
        self.draw_sentiment_detail()

    def draw_sentiment_detail(self):
        body, value = self.sentiment_body, self.sentiment_value
        for widget in body.winfo_children():
            widget.destroy()
        self.label(body, self.t("cnn.title"), 14, bold=True).pack(fill="x", pady=(0, 5))
        gauge = tk.Canvas(body, width=325, height=154, bg=self.colors.panel, highlightthickness=0)
        gauge.pack()
        for i, color in enumerate(MARKET_COLORS):
            gauge.create_arc(55, 13, 275, 233, start=180 - 36 * (i + 1), extent=35,
                             style="arc", width=13, outline=color if value else self.colors.rule)
        if value:
            angle = math.pi * (1 - value.score / 100)
            gauge.create_line(165, 123, 165 + 86 * math.cos(angle), 123 - 86 * math.sin(angle),
                              fill=self.colors.text, width=2)
            gauge.create_oval(162, 120, 168, 126, fill=self.colors.text, outline="")
        gauge.create_text(55, 145, text="0", fill=self.colors.muted, font=(self.font, 9))
        gauge.create_text(275, 145, text="100", fill=self.colors.muted, font=(self.font, 9))
        if value:
            self.label(body, f"{value.score:.1f} · {self.t(value.rating)}", 12, bold=True).pack(anchor="center", pady=(0, 4))
            metrics = tk.Frame(body, bg=self.colors.raised)
            metrics.pack(fill="x", pady=(0, 7))
            for col, (label, prior) in enumerate(zip(("cnn.previous_close", "cnn.previous_week", "cnn.previous_month"),
                                                     (value.previous_close, value.previous_week, value.previous_month))):
                metrics.grid_columnconfigure(col, weight=1, uniform="sentiment")
                self.label(metrics, self.t(label), 8, fg=self.colors.muted, bg=self.colors.raised).grid(row=0, column=col, padx=4, pady=(4, 0))
                comparison = f"{prior:.1f} ({delta_text(value.score - prior)})" if prior is not None else "—"
                self.label(metrics, comparison, 9, bg=self.colors.raised).grid(row=1, column=col, padx=4, pady=(0, 4))
        else:
            self.label(body, self.t(self.sentiment_state), 11, fg=self.colors.muted).pack(anchor="center", pady=(0, 8))
        for name, state, score in value.indicators if value else ((key, "cnn.unknown", None) for key in INDICATORS):
            row = tk.Frame(body, bg=self.colors.ground)
            row.pack(fill="x", pady=1)
            self.label(row, self.t(f"cnn.factor.{name}"), 9, bg=self.colors.ground).pack(side="left", padx=8, pady=3)
            text = f"{self.t(state)}  {score:.0f}" if score is not None else self.t(state)
            self.label(row, text, 9, fg=self.colors.muted, bg=self.colors.ground).pack(side="right", padx=8)
        if value:
            timestamp = datetime.fromisoformat(value.updated or value.fetched).astimezone(self.zone)
            tz_label = self.t("quote.shanghai") if self.zone.key == "Asia/Shanghai" else timestamp.tzname()
            self.label(body, f"{self.t(self.sentiment_state)} · {timestamp:%m-%d %H:%M} {tz_label}", 8, fg=self.colors.muted).pack(fill="x", pady=(7, 0))

    def close(self):
        self.worker.close()
        self.crowding.feed.close()
        if self.sentiment_feed:
            self.sentiment_feed.stop.set()
        if self.vix_feed:
            self.vix_feed.stop.set()
        if self.trader:
            self.trader.stop.set()
            self.trader_all.stop.set()
        self.window.destroy()

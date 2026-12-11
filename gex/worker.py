from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from queue import Queue
from threading import Event, Thread
import logging

from .i18n import error_message, message
from .presentation import board_data
from .providers import DemoProvider, ProviderError, ProviderUnavailable, make_provider


LOG = logging.getLogger(__name__)


@dataclass
class Refresh:
    generation: int
    provider: str
    settings: dict
    symbols: tuple[str, ...]
    selected: str | None
    manual: bool = False


class QuoteWorker:
    def __init__(self):
        self.requests = Queue()
        self.messages = Queue()
        self.closing = Event()
        self.latest_generation = 0
        self.thread = Thread(target=self.run, daemon=True, name="gex-quotes")
        self.thread.start()

    def submit(self, provider, settings, symbols, selected, *, manual=False):
        self.latest_generation += 1
        request = Refresh(self.latest_generation, provider, deepcopy(settings), tuple(symbols), selected, manual)
        self.requests.put(request)
        return request.generation

    def current(self, request):
        return not self.closing.is_set() and request.generation == self.latest_generation

    def emit(self, request, kind, payload=None):
        if self.current(request):
            self.messages.put((request.generation, kind, payload))

    def close(self):
        self.closing.set()
        self.requests.put(None)

    def run(self):
        source, source_key = None, None
        by_symbol = {}
        try:
            while not self.closing.is_set():
                request = self.requests.get()
                if request is None:
                    return
                if not self.current(request):
                    continue
                key = (request.provider, request.settings.get(request.provider), request.settings["analysis"])
                if key != source_key:
                    if source:
                        source.close()
                    source, source_key = None, None
                    try:
                        selected = ("demo" if request.provider == "yahoo"
                                    and not request.settings["yahoo"]["allow_network"] else request.provider)
                        source = make_provider(selected, request.settings)
                        source_key = key
                    except ProviderUnavailable as error:
                        self.emit(request, "error", error_message(error))
                        self.emit(request, "done")
                        continue
                try:
                    self.refresh(request, source, by_symbol)
                except Exception as error:
                    LOG.exception("Uncaught quote provider failure")
                    self.emit(request, "error", error_message(error))
                    if source:
                        source.close()
                    source, source_key = None, None
                finally:
                    self.emit(request, "done")
        finally:
            if source:
                source.close()

    def refresh(self, request, source, by_symbol):
        analysis = request.settings["analysis"]
        if not request.symbols:
            return
        if request.manual:
            source.clear_rate_limit()
        chosen = request.selected if request.selected in request.symbols else request.symbols[0]
        order = (chosen, *(ticker for ticker in request.symbols if ticker != chosen))
        failed = {}
        selected_source = source
        for ticker, coverage in (*[(symbol, "near") for symbol in order], (chosen, "all")):
            if not self.current(request):
                return
            if coverage == "all" and ticker in failed:
                continue
            if coverage == "near":
                self.emit(request, "loading", message("status.fetching", ticker=ticker))
            try:
                snapshot = selected_source.snapshot(ticker, datetime.now(UTC), coverage)
            except (ProviderUnavailable, ProviderError) as error:
                failed[ticker] = error_message(error)
                self.emit(request, "symbol_error", (ticker, failed[ticker]))
                continue
            key = (snapshot.provider, ticker)
            card = board_data(snapshot, analysis, coverage == "all", by_symbol.get(key))
            by_symbol[key] = card
            self.emit(request, "card", card)
        if request.provider == "yahoo" and isinstance(source, DemoProvider):
            self.emit(request, "demo")
        elif len(failed) == len(order):
            self.emit(request, "error", next(iter(failed.values())))
        elif request.provider == "demo":
            self.emit(request, "demo")
        else:
            self.emit(request, "ready", message("status.ready" if not failed else "status.partial"))

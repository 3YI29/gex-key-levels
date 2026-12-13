from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo
import json
import re

from .providers import PROVIDER_LABELS
from .i18n import LOCALES, LocalizedError, system_language


ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config.example.json"
USER_CONFIG = Path.home() / ".gex_key_levels" / "config.json"
SYMBOL = re.compile(r"[A-Z][A-Z0-9.-]{0,14}")


def normalize_symbol(value):
    symbol = value.strip().upper()
    if not SYMBOL.fullmatch(symbol) or symbol.endswith((".", "-")):
        raise LocalizedError("error.symbol")
    return symbol


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


class Settings:
    def __init__(self, path=None):
        self.path = Path(path or USER_CONFIG).expanduser().resolve()
        defaults = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        overrides = json.loads(self.path.read_text(encoding="utf-8-sig")) if self.path.exists() else {}
        if not isinstance(overrides, dict):
            raise LocalizedError("error.config_object")
        self.values = defaults | {key: value for key, value in overrides.items() if key in defaults}
        for key, value in defaults.items():
            if isinstance(value, dict):
                extra = overrides.get(key, {})
                if not isinstance(extra, dict):
                    raise LocalizedError("error.config_group", key=key)
                self.values[key] = value | {option: setting for option, setting in extra.items() if option in value}
        self._validate()

    def _validate(self):
        values = self.values
        if values["theme"] not in ("light", "dark"):
            values["theme"] = "light"
        if values["provider"] not in PROVIDER_LABELS:
            raise LocalizedError("error.config_provider", choices=", ".join(PROVIDER_LABELS))
        if values["copy_template"] not in {"long", "overview"}:
            raise LocalizedError("error.config_template")
        if not isinstance(values["watchlist"], list) or not all(isinstance(x, str) for x in values["watchlist"]):
            raise LocalizedError("error.config_watchlist")
        values["watchlist"] = list(dict.fromkeys(normalize_symbol(x) for x in values["watchlist"]))
        if not values["watchlist"]:
            values["selected_symbol"] = None
        elif values["selected_symbol"] not in values["watchlist"]:
            values["selected_symbol"] = values["watchlist"][0]
        ZoneInfo(values["display_timezone"])
        rules = [(values, "refresh_seconds", 60, 3600),
                 (values["analysis"], "view_pct", 1, 25),
                 (values["analysis"], "near_pct", 1, 30),
                 (values["analysis"], "risk_free_rate", -0.15, 1),
                 (values["analysis"], "dividend_yield", 0, 1),
                 (values["yahoo"], "max_expirations", 0, 80),
                 (values["yahoo"], "request_interval_seconds", 0.65, 30),
                 (values["yahoo"], "cache_seconds", 0, 900),
                 (values["public"], "refresh_seconds", 60, 3600),
                 (values["public"], "max_expirations", 0, 80),
                 (values["public"], "request_interval_seconds", 0.1, 30),
                 (values["public"], "timeout_seconds", 1, 60),
                 (values["public"], "token_validity_minutes", 5, 1440),
                 (values["sentiment"], "timeout_seconds", .1, 30),
                 (values["sentiment"], "refresh_minutes", 10, 15),
                 (values["snapshots"], "keep_days", 1, 365),
                 (values["vix"], "refresh_seconds", 15, 3600),
                 (values["autotrade"], "quantity", 1, 100),
                 (values["autotrade"], "max_premium", .05, 100),
                 (values["autotrade"], "max_trades_per_day", 0, 50),
                 (values["autotrade"], "strong_lean", 0, 1),
                 (values["autotrade"], "stop_loss_pct", 1, 100),
                 (values["autotrade"], "trail_step", 0, 100),
                 (values["autotrade"], "fill_seconds", 3, 120),
                 (values["autotrade"], "buy_attempts", 1, 10),
                 (values["alerts"], "buffer_pct", 0, 5),
                 (values["alerts"], "min_wall_share", 0, 1),
                 (values["alerts"], "bias_threshold", 0, 1),
                 (values["alerts"], "put_call_up", 0, 10),
                 (values["alerts"], "put_call_down", 0, 10),
                 (values["alerts"], "min_flip_share", 0, 1),
                 (values["alerts"], "total_refresh_minutes", 1, 240),
                 (values["alerts"], "cooldown_minutes", 0, 1440),
                 (values["alerts"], "confirm_refreshes", 1, 10),
                 (values["alerts"], "touch_pct", 0, 5),
                 (values["alerts"], "bounce_pct", 0, 5),
                 (values["alerts"], "min_score", 0, 100),
                 (values["alerts"], "max_alerts_per_day", 0, 100),
                 (values["alerts"], "market_minutes", 5, 240),
                 (values["alerts"], "quiet_last_minutes", 0, 390),
                 (values["alerts"], "popup_seconds", 3, 600)]
        for group, key, low, high in rules:
            number = group.get(key)
            if isinstance(number, bool) or not isinstance(number, (int, float)) or not low <= number <= high:
                raise LocalizedError("error.config_range", key=key, low=low, high=high)
        for group, key in [(values["yahoo"], "max_expirations"), (values["public"], "max_expirations"),
                           (values["public"], "token_validity_minutes"), (values["snapshots"], "keep_days"), (values["autotrade"], "quantity"), (values["autotrade"], "max_trades_per_day"), (values["autotrade"], "buy_attempts")]:
            if not isinstance(group[key], int):
                raise LocalizedError("error.config_int", key=key)
        trade = values["autotrade"]
        times = [trade[key] for key in ("session_start", "session_end", "blackout_start", "blackout_end", "entry_start", "entry_end")]
        ladder = trade["stop_ladder"]
        if not isinstance(ladder, list) or not all(
                isinstance(rung, list) and len(rung) == 2 and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in rung)
                for rung in ladder):
            raise LocalizedError("error.config_group", key="autotrade")
        if trade["trigger"] not in ("cross", "zone") or not all(
                isinstance(text, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text) for text in times):
            raise LocalizedError("error.config_group", key="autotrade")
        triggers = values["alerts"]["triggers"]
        known = {"dip_buy", "rip_sell", "flip_up", "flip_down", "call_break", "put_break"}
        market = values["alerts"]["market_symbols"]
        if (not isinstance(triggers, list) or not set(triggers) <= known
                or not isinstance(market, list) or not all(isinstance(x, str) for x in market)):
            raise LocalizedError("error.config_group", key="alerts")
        for key in ("secret_key", "account_id"):
            if not isinstance(values["public"][key], str):
                raise LocalizedError("error.config_group", key="public")
        for group, key in [(values, "auto_refresh"), (values["yahoo"], "allow_network"),
                           (values["public"], "use_public_gamma"), (values["sentiment"], "enabled"),
                           (values["snapshots"], "enabled"), (values["vix"], "enabled"), (values["autotrade"], "enabled"), (values["autotrade"], "live"), (values["autotrade"], "use_blackout"), (values["autotrade"], "allow_0dte"), (values["autotrade"], "index_exit"), (values["autotrade"], "one_per_symbol"), (values["alerts"], "enabled"), (values["alerts"], "popup"), (values["alerts"], "sound"),
                           (values["alerts"], "counter_bias")]:
            if not isinstance(group[key], bool):
                raise LocalizedError("error.config_bool", key=key)

    def refresh_seconds(self, provider):
        """Public.com quotes are real-time, so it keeps its own (default one-minute) cadence."""
        group = self.values.get(provider)
        if provider == "public" and isinstance(group, dict):
            return group["refresh_seconds"]
        return self.values["refresh_seconds"]

    @property
    def language(self):
        saved = self.values.get("language")
        return saved if isinstance(saved, str) and saved in LOCALES else system_language()

    @property
    def data_dir(self):
        return (self.path.parent / Path(self.values["data_dir"]).expanduser()).resolve()

    def save(self):
        self._validate()
        write_json(self.path, self.values)

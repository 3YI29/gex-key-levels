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
                 (values["sentiment"], "timeout_seconds", .1, 30),
                 (values["sentiment"], "refresh_minutes", 10, 15)]
        for group, key, low, high in rules:
            number = group.get(key)
            if isinstance(number, bool) or not isinstance(number, (int, float)) or not low <= number <= high:
                raise LocalizedError("error.config_range", key=key, low=low, high=high)
        if not isinstance(values["yahoo"]["max_expirations"], int):
            raise LocalizedError("error.config_int", key="max_expirations")
        for group, key in [(values, "auto_refresh"), (values["yahoo"], "allow_network"),
                           (values["sentiment"], "enabled")]:
            if not isinstance(group[key], bool):
                raise LocalizedError("error.config_bool", key=key)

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

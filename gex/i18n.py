"""Small JSON-based i18n layer shared by the UI, workers and CLI."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
import ctypes
import json
import locale
import os


LOCALES = {
    "zh-CN": "简体中文", "zh-TW": "繁體中文", "en": "English",
    "ja": "日本語", "ko": "한국어", "es": "Español",
}
FALLBACK = "en"
CATALOG_DIR = Path(__file__).resolve().parent.parent / "locales"


def match_language(value):
    """Map a platform locale such as zh_Hant_HK or es-MX.UTF-8 to a catalog."""
    parts = value.split(".", 1)[0].replace("_", "-").lower().split("-") if value else []
    if not parts:
        return None
    if parts[0] == "zh":
        return "zh-TW" if set(parts[1:]) & {"hant", "tw", "hk", "mo", "cht"} else "zh-CN"
    return parts[0] if parts[0] in LOCALES else None


def system_language():
    if os.name == "nt":
        try:
            buffer = ctypes.create_unicode_buffer(85)
            if ctypes.windll.kernel32.GetUserDefaultLocaleName(buffer, len(buffer)):
                return match_language(buffer.value) or FALLBACK
        except (AttributeError, OSError):
            pass
    environment = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG")
    try:
        native = environment or locale.getlocale()[0]
    except ValueError:
        native = environment
    return match_language(native) or FALLBACK


@lru_cache(maxsize=len(LOCALES))
def catalog(language):
    return json.loads((CATALOG_DIR / f"{language}.json").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Message:
    key: str
    values: dict = field(default_factory=dict)


def message(code, **values):
    return Message(code, values)


class LocalizedError(ValueError):
    def __init__(self, code, **values):
        super().__init__(code)
        self.message = message(code, **values)


def error_message(error, fallback="error.generic"):
    return error.message if isinstance(error, LocalizedError) else message(fallback)


class Translator:
    def __init__(self, language=None):
        self.language = language if language in LOCALES else system_language()
        self.messages = catalog(self.language)
        self.fallback = catalog(FALLBACK)

    def __call__(self, code, **values):
        if isinstance(code, Message):
            code, values = code.key, code.values | values
        template = self.messages.get(code, self.fallback.get(code))
        if template is None:
            return str(code)
        resolved = {name: self(value) if isinstance(value, Message) else value for name, value in values.items()}
        return template.format(**resolved)

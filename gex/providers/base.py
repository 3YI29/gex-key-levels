from abc import ABC, abstractmethod
from datetime import datetime
from typing import Literal

from ..model import ChainSnapshot
from ..i18n import LocalizedError


class ProviderError(LocalizedError):
    """The requested market data was unavailable or incomplete."""


class ProviderUnavailable(ProviderError):
    """The provider could not open a connection or requires setup."""


class OptionChainProvider(ABC):
    @abstractmethod
    def snapshot(self, ticker: str, now: datetime,
                 coverage: Literal["near", "all"] = "near") -> ChainSnapshot:
        """Return a normalized quote and contracts, with explicit loaded coverage."""

    def close(self):
        """Release resources owned by the provider."""

    def clear_rate_limit(self):
        """Clear any local cooldown in response to an explicit user refresh."""

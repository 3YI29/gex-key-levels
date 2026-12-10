from .base import OptionChainProvider, ProviderError, ProviderUnavailable
from .demo import DemoProvider
from .yahoo import YahooProvider

PROVIDER_LABELS = {"yahoo": "provider.yahoo", "demo": "provider.demo"}
# Optional adapters can register a constructor with identical settings and snapshot semantics.
PROVIDER_FACTORIES = {
    "yahoo": lambda settings: YahooProvider(settings["yahoo"], settings["analysis"], cache_dir=settings.get("_runtime_data_dir")),
    "demo": lambda settings: DemoProvider(),
}
EXTENSION_SLOTS = ("tradier", "polygon")


def make_provider(name, settings):
    try:
        factory = PROVIDER_FACTORIES[name]
    except KeyError as error:
        raise ProviderUnavailable("error.provider_missing", name=name) from error
    return factory(settings)

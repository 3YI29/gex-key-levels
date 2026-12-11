from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from gex.config import Settings
from gex.providers import DemoProvider, ProviderUnavailable, YahooProvider
from gex.worker import QuoteWorker, Refresh


class YahooRateLimitTests(TestCase):
    def test_429_resets_for_manual_retry_but_keeps_request_spacing(self):
        settings = Settings().values
        provider = YahooProvider(settings["yahoo"], settings["analysis"], ticker_factory=Mock())
        timestamp = [100.0]
        def sleep(seconds):
            timestamp[0] += seconds
        function = Mock(side_effect=[RuntimeError("HTTP 429"), "ok", "another"])
        with patch("gex.providers.yahoo.monotonic", side_effect=lambda: timestamp[0]), \
             patch("gex.providers.yahoo.sleep", side_effect=sleep) as pacer:
            with self.assertRaises(ProviderUnavailable):
                provider._request(function)
            self.assertEqual(provider.rate_limited_until, 160)
            with self.assertRaises(ProviderUnavailable):
                provider._request(function)
            self.assertEqual(function.call_count, 1)
            provider.clear_rate_limit()
            self.assertEqual(provider.rate_limited_until, 0.0)
            self.assertEqual(provider._request(function), "ok")
            self.assertEqual(provider._request(function), "another")
            self.assertEqual([call.args[0] for call in pacer.call_args_list], [1.25, 1.25])

    def test_manual_refresh_reaches_live_provider_and_auto_does_not_reset(self):
        settings = Settings().values
        source = DemoProvider()
        worker = QuoteWorker()
        try:
            worker.latest_generation = 1
            with patch.object(source, "clear_rate_limit") as reset:
                worker.refresh(Refresh(1, "demo", settings, ("SPY",), "SPY"), source, {})
                reset.assert_not_called()
                worker.refresh(Refresh(1, "demo", settings, ("SPY",), "SPY", manual=True), source, {})
                reset.assert_called_once_with()
        finally:
            worker.close()

    def test_http_status_without_rate_limit_text_is_recognized(self):
        settings = Settings().values
        provider = YahooProvider(settings["yahoo"], settings["analysis"], ticker_factory=Mock())
        failure = RuntimeError("temporary failure")
        failure.response = SimpleNamespace(status_code=429)
        with patch("gex.providers.yahoo.monotonic", return_value=100), self.assertRaises(ProviderUnavailable):
            provider._request(Mock(side_effect=failure))
        self.assertEqual(provider.rate_limited_until, 160)

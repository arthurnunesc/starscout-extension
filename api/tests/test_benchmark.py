import importlib.util
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location(
    "benchmark", Path(__file__).resolve().parents[1] / "tools/benchmark.py"
)
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


class GeneratorTest(unittest.TestCase):
    def test_rejects_public_dns_and_loopback_targets(self):
        for url in (
            "https://example.com:443",
            "http://example.com:8000",
            "http://1.1.1.1:8000",
            "http://127.0.0.1:8000",
            "http://username@192.168.1.100:8888",
        ):
            with self.subTest(url=url), self.assertRaises(benchmark.InputError):
                benchmark.target(url, None)
        self.assertEqual(
            benchmark.target("http://192.168.1.100:8000", None)[:3],
            ("http", "192.168.1.100", 8000),
        )

    def test_rejects_path_in_key(self):
        with self.assertRaises(benchmark.InputError):
            benchmark.key("../nonfixture")

    def test_does_not_count_intentional_fallback_as_success(self):
        config = {
            "duration_seconds": 0.05,
            "timeout_seconds": 0.1,
            "max_workers": 1,
            "max_dispatch_lag_ms": 5,
            "dispatch_tolerance": 0.01,
            "expect": {"status": 200, "json_subset": {"analyzed": True}},
            "expect_by_key": {
                "slow": {
                    "status": 200,
                    "json_subset": {"currentStars": 25},
                    "intentional_fault": True,
                }
            },
            "arrivals": {"rate_per_second": 20, "keys": ["slow"]},
        }
        conn = Mock()
        with (
            patch.object(
                benchmark, "exchange", return_value=(200, b'{"currentStars":25}')
            ) as exchange,
            patch.object(benchmark, "connection", return_value=conn),
        ):
            result = benchmark.run(None, config, benchmark.schedule(config))
        exchange.assert_called_once_with(conn, "/repos/Bench/slow/star-integrity")
        conn.close.assert_called_once()
        self.assertEqual(result["offered"], 1)
        self.assertEqual(result["success"], 0)
        self.assertEqual(result["outcomes"], {"intentional_fault:200": 1})
        self.assertIsNone(result["p95_ms"])


if __name__ == "__main__":
    unittest.main()

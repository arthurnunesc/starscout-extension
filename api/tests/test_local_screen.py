import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from local_screen import CANDIDATES, compare, cpu_seconds  # noqa: E402


class LocalScreenTest(unittest.TestCase):
    def test_cpu_time_formats(self):
        self.assertAlmostEqual(cpu_seconds("0:07.31"), 7.31)
        self.assertAlmostEqual(cpu_seconds("01:02:03.4"), 3723.4)
        self.assertEqual(cpu_seconds("1-02:00:00"), 93600)

    def test_invalid_load_cannot_bracket_boundary(self):
        def result(candidate, rate, valid, p95):
            return dict(
                workload="unknown",
                target_rate=rate,
                trial=1,
                candidate=candidate,
                generator_valid=valid,
                offered=100,
                success=100,
                p95_ms=p95,
                p50_ms=1,
                p99_ms=2,
                api_cpu_per_success=0.01,
                loaded_rss_bytes=100,
                peak_sampled_rss_bytes=200,
            )

        data = [result(name, 10, True, 1) for name in CANDIDATES]
        data += [result(name, 20, name != "python", 123) for name in CANDIDATES]
        _, capacities = compare(data, {"error_fraction": 0.01, "p95_ms": 100})
        self.assertEqual(
            capacities["unknown"]["rust"]["highest_passing_tested_rps"], 10
        )
        self.assertFalse(capacities["unknown"]["rust"]["higher_valid_failure_observed"])

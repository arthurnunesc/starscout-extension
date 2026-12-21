import copy
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "compare", Path(__file__).resolve().parents[1] / "tools/compare.py"
)
compare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare)


def reports():
    workloads = {}
    for w in sorted(compare.WORKLOADS | {"mix_alt"}):
        workloads[w] = dict(
            fixture=w,
            kind="fault"
            if w in ("github_fault", "database_fault", "saturation")
            else "healthy",
            duration_seconds=100,
            latency_budget_ms=100,
            rates=[10, 20],
            gated_rates=[10],
        )
    workloads["cold_same_key"].update(burst_size=50, burst_count=20)
    plan = dict(
        id="plan",
        declared_before="before runs",
        error_budget=0.01,
        success_rate_tolerance=0.01,
        host_cost_allowance=0.02,
        generator_p95_lag_ms=5,
        dispatch_tolerance=0.01,
        overlap_samples=100,
        overlap_bursts=20,
        workloads=workloads,
    )
    evidence = {
        k: True
        for k in (
            "ordinary_parity",
            "fault_expectations",
            "isolated_equivalent_setup",
            "sweep_complete",
            "rate_limit_test",
            "limits_hold",
            "health_responsive",
            "no_unbounded_queue",
            "no_swap_or_oom",
            "no_sustained_growth",
        )
    }
    evidence.update(soak_seconds=1800, sweep_concurrency=[1, 8, 32, 64, 128])
    result = {}
    for n in compare.CANDIDATES:
        trials = []
        for w, cfg in workloads.items():
            for rate in cfg["rates"]:
                for i in range(3):
                    # High grid rate is intentionally outside latency budget.
                    t = dict(
                        id=str(i),
                        workload=w,
                        rate=rate,
                        fixture=w,
                        duration_seconds=100,
                        offered=1000 if w == "cold_same_key" else rate * 100,
                        success=1000 if w == "cold_same_key" else rate * 100,
                        outcomes={"timeout": 0},
                        p50_ms=1,
                        p95_ms=10 if rate == 10 else 110,
                        p99_ms=120,
                        api_cpu_per_success=0.7 if n == "candidate" else 1,
                        loaded_rss_bytes=60 if n == "candidate" else 100,
                        idle_rss_bytes=20,
                        peak_memory_bytes=100,
                        host_cpu_per_success=1,
                        host_memory_bytes=100,
                        dispatch_rate=rate,
                        generator_p95_lag_ms=1,
                        generator_cpu_seconds=1,
                        db_cpu_seconds=1,
                        db_memory_bytes=1,
                        db_connections=1,
                        pool_wait_ms=0,
                        query_ms=1,
                        upstream_calls=20 if w == "cold_same_key" else 0,
                        active_lookups=0,
                        process_growth=0,
                        fd_growth=0,
                    )
                    if w == "cold_same_key":
                        t.update(
                            overlap_samples=100,
                            overlap_bursts=20,
                            burst_count=20,
                            overlap_p95_ms=5,
                            upstream_calls_per_burst=[1] * 20,
                            cold_keys_verified=True,
                            write_completion_verified=True,
                            cache_reset_verified=True,
                            overlap_instrumented=True,
                        )
                    trials.append(t)
        result[n] = dict(
            schema_version=1,
            candidate=n,
            build_id=n,
            plan=copy.deepcopy(plan),
            evidence=copy.deepcopy(evidence),
            trials=trials,
        )
    return result


class ComparisonTest(unittest.TestCase):
    def test_valid(self):
        result = compare.compare(reports())
        self.assertTrue(result["passed"], result["failures"])

    def test_capacity_boundary_is_not_needed_when_cpu_target_passes(self):
        data = reports()
        for report in data.values():
            for trial in report["trials"]:
                if trial["workload"] in compare.LOCAL:
                    trial["p95_ms"] = 10
        result = compare.compare(data)
        self.assertTrue(result["passed"], result["failures"])
        self.assertTrue(result["warnings"])

    def test_error_counts_all_offered(self):
        r = reports()
        t = r["candidate"]["trials"][0]
        t["success"] -= 11
        t["outcomes"]["timeout"] = 11
        self.assertFalse(compare.compare(r)["passed"])

    def test_missing_set_fails_closed(self):
        r = reports()
        r["candidate"]["trials"].pop()
        with self.assertRaises(compare.EvidenceError):
            compare.compare(r)

    def test_overlap_insufficient(self):
        r = reports()
        t = next(
            t
            for t in r["candidate"]["trials"]
            if t["workload"] == "cold_same_key" and t["rate"] == 10
        )
        t["overlap_samples"] = 99
        self.assertFalse(compare.compare(r)["passed"])

    def test_invalid_generator_requires_more_trials(self):
        r = reports()
        r["deployed"]["trials"][0]["generator_p95_lag_ms"] = 6
        with self.assertRaises(compare.EvidenceError):
            compare.compare(r)

    def test_parity_and_latency(self):
        r = reports()
        r["candidate"]["evidence"]["ordinary_parity"] = False
        self.assertFalse(compare.compare(r)["passed"])

    def test_invalid_number(self):
        r = reports()
        r["candidate"]["trials"][0]["p95_ms"] = float("nan")
        with self.assertRaises(compare.EvidenceError):
            compare.compare(r)

    def test_intentional_fault_can_have_no_successes(self):
        r = reports()
        t = next(
            t for t in r["candidate"]["trials"] if t["workload"] == "database_fault"
        )
        t.update(
            success=0,
            outcomes={"503": t["offered"]},
            p50_ms=None,
            p95_ms=None,
            p99_ms=None,
            api_cpu_per_success=None,
            host_cpu_per_success=None,
        )
        self.assertTrue(compare.compare(r)["passed"])


if __name__ == "__main__":
    unittest.main()

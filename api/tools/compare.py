#!/usr/bin/env python3
"""Compare three Phase 5 benchmark reports; see benchmark-report.md for schema.

This is an offline evidence checker, not a benchmark runner. Exit 0 with
--check only when every gate passes; malformed or missing evidence fails closed.
"""

import argparse
import json
import math
import statistics
import sys

CANDIDATES = ("deployed", "pooled", "candidate")
WORKLOADS = {
    "unknown",
    "fresh_hot",
    "fresh_broad",
    "cold_distinct",
    "cold_same_key",
    "github_fault",
    "database_fault",
    "saturation",
    "mix",
}
LOCAL = {"unknown", "fresh_hot", "fresh_broad"}


class EvidenceError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise EvidenceError(message)


def number(value, path, minimum=0, maximum=None, integer=False):
    require(
        type(value) in (int, float) and math.isfinite(value),
        f"{path}: expected finite number",
    )
    require(
        value >= minimum and (maximum is None or value <= maximum),
        f"{path}: out of range",
    )
    require(not integer or type(value) is int, f"{path}: expected integer")
    return value


def obj(value, path):
    require(isinstance(value, dict), f"{path}: expected object")
    return value


def flag(value, path):
    require(type(value) is bool, f"{path}: expected boolean")
    return value


def text(value, path):
    require(
        isinstance(value, str) and bool(value.strip()),
        f"{path}: expected nonempty string",
    )
    return value


def positive(value, path):
    n = number(value, path)
    require(n > 0, f"{path}: must be positive")
    return n


def compare(reports):
    failures = []
    summaries = []
    warnings = []

    def fail(message):
        failures.append(message)

    for name in CANDIDATES:
        obj(reports[name], name)
        require(
            reports[name].get("schema_version") == 1,
            f"{name}: unsupported schema version",
        )
        require(
            reports[name].get("candidate") == name,
            f"{name}: incorrect candidate identity",
        )
    plan = obj(reports["candidate"].get("plan"), "plan")
    require(
        all(reports[n].get("plan") == plan for n in CANDIDATES),
        "plans differ between reports",
    )
    text(plan.get("id"), "plan.id")
    text(plan.get("declared_before"), "plan.declared_before")
    error_budget = number(plan.get("error_budget"), "plan.error_budget", maximum=1)
    tolerance = number(
        plan.get("success_rate_tolerance"), "plan.success_rate_tolerance", maximum=0.1
    )
    allowance = number(
        plan.get("host_cost_allowance"), "plan.host_cost_allowance", maximum=0.1
    )
    lag_limit = positive(plan.get("generator_p95_lag_ms"), "plan.generator_p95_lag_ms")
    require(lag_limit <= 5, "generator lag threshold exceeds 5 ms")
    dispatch_tolerance = number(
        plan.get("dispatch_tolerance"), "plan.dispatch_tolerance", maximum=0.01
    )
    min_overlap = number(
        plan.get("overlap_samples"), "plan.overlap_samples", minimum=100, integer=True
    )
    min_bursts = number(
        plan.get("overlap_bursts"), "plan.overlap_bursts", minimum=20, integer=True
    )
    workloads = obj(plan.get("workloads"), "plan.workloads")
    require(WORKLOADS <= set(workloads), "plan missing required workloads")
    require(
        len([k for k in workloads if k == "mix" or k.startswith("mix_")]) >= 2,
        "plan must declare several mixes (mix and mix_<name>)",
    )
    for w, config in workloads.items():
        text(w, "workload name")
        obj(config, w)
        text(config.get("fixture"), f"{w}.fixture")
        kind = config.get("kind")
        require(kind in ("healthy", "fault"), f"{w}: kind must be healthy or fault")
        require(
            kind
            == (
                "fault"
                if w in ("github_fault", "database_fault", "saturation")
                else "healthy"
            ),
            f"{w}: incorrect workload kind",
        )
        duration = positive(config.get("duration_seconds"), f"{w}.duration_seconds")
        positive(config.get("latency_budget_ms"), f"{w}.latency_budget_ms")
        rates = config.get("rates")
        require(
            isinstance(rates, list) and len(rates) >= 2,
            f"{w}: need at least two grid rates",
        )
        for rate in rates:
            positive(rate, f"{w}.rate")
        require(
            rates == sorted(set(rates)), f"{w}: rates must be unique and increasing"
        )
        gated = config.get("gated_rates")
        require(
            isinstance(gated, list)
            and bool(gated)
            and len(set(gated)) == len(gated)
            and all(r in rates for r in gated),
            f"{w}: invalid gated_rates",
        )
        if w == "cold_same_key":
            number(config.get("burst_size"), f"{w}.burst_size", minimum=2, integer=True)
            number(
                config.get("burst_count"),
                f"{w}.burst_count",
                minimum=min_bursts,
                integer=True,
            )
        # State whether failures are expected in this workload. All offered
        # outcomes still count against its declared budget, so fault tests may
        # use a separate, explicitly predeclared budget.
        number(config.get("error_budget", error_budget), f"{w}.error_budget", maximum=1)
        require(duration > 0, "invalid duration")

    grouped = {n: {} for n in CANDIDATES}
    for name in CANDIDATES:
        report = reports[name]
        text(report.get("build_id"), f"{name}.build_id")
        evidence = obj(report.get("evidence"), f"{name}.evidence")
        for key in (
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
        ):
            if name != "candidate" and key in (
                "limits_hold",
                "health_responsive",
                "no_unbounded_queue",
                "no_swap_or_oom",
                "no_sustained_growth",
            ):
                continue
            if not flag(evidence.get(key), f"{name}.evidence.{key}"):
                fail(f"{name}: {key} failed")
        number(evidence.get("soak_seconds"), f"{name}.soak_seconds", minimum=1800)
        for key in ("sweep_concurrency",):
            require(
                evidence.get(key) == [1, 8, 32, 64, 128],
                f"{name}: missing concurrency sweep",
            )
        trials = report.get("trials")
        require(isinstance(trials, list), f"{name}.trials: expected list")
        for t in trials:
            obj(t, f"{name}.trial")
            w = text(t.get("workload"), "trial.workload")
            require(w in workloads, f"{name}: undeclared workload {w}")
            rate = positive(t.get("rate"), "trial.rate")
            require(rate in workloads[w]["rates"], f"{name}/{w}: undeclared rate")
            trial_id = text(t.get("id"), "trial.id")
            key = (w, rate, trial_id)
            require(key not in grouped[name], f"{name}: duplicate trial {key}")
            require(
                t.get("fixture") == workloads[w]["fixture"],
                f"{name}/{key}: fixture mismatch",
            )
            require(
                t.get("duration_seconds") == workloads[w]["duration_seconds"],
                f"{name}/{key}: duration mismatch",
            )
            offered = number(t.get("offered"), "trial.offered", minimum=1, integer=True)
            success = number(
                t.get("success"), "trial.success", maximum=offered, integer=True
            )
            counts = obj(t.get("outcomes"), "trial.outcomes")
            require(all(isinstance(k, str) and k for k in counts), "invalid outcomes")
            for k, v in counts.items():
                number(v, f"outcomes.{k}", integer=True)
            require(
                sum(counts.values()) == offered - success,
                f"{name}/{key}: outcomes do not sum to failures",
            )
            for field in (
                "loaded_rss_bytes",
                "idle_rss_bytes",
                "peak_memory_bytes",
                "host_memory_bytes",
            ):
                positive(t.get(field), f"{name}/{key}.{field}")
            for field in (
                "p50_ms",
                "p95_ms",
                "p99_ms",
                "api_cpu_per_success",
                "host_cpu_per_success",
            ):
                if success:
                    positive(t.get(field), f"{name}/{key}.{field}")
                else:
                    require(
                        field in t and t[field] is None,
                        f"{name}/{key}.{field}: expected null with zero successes",
                    )
            if success:
                require(
                    t["p50_ms"] <= t["p95_ms"] <= t["p99_ms"],
                    f"{name}/{key}: latency percentiles out of order",
                )
            positive(t.get("dispatch_rate"), "trial.dispatch_rate")
            number(t.get("generator_p95_lag_ms"), "trial.generator_p95_lag_ms")
            number(t.get("generator_cpu_seconds"), "trial.generator_cpu_seconds")
            for field in (
                "db_cpu_seconds",
                "db_memory_bytes",
                "db_connections",
                "pool_wait_ms",
                "query_ms",
                "upstream_calls",
                "active_lookups",
                "process_growth",
                "fd_growth",
            ):
                number(t.get(field), f"trial.{field}")
            if w == "cold_same_key":
                number(t.get("overlap_samples"), "trial.overlap_samples", integer=True)
                number(t.get("overlap_bursts"), "trial.overlap_bursts", integer=True)
                number(t.get("burst_count"), "trial.burst_count", integer=True)
                require(
                    t["burst_count"] == workloads[w]["burst_count"],
                    f"{name}/{key}: burst count mismatch",
                )
                require(
                    offered == t["burst_count"] * workloads[w]["burst_size"],
                    f"{name}/{key}: incomplete burst schedule",
                )
                require(
                    t["overlap_bursts"] <= t["burst_count"]
                    and t["overlap_samples"] <= offered,
                    f"{name}/{key}: invalid overlap counts",
                )
                number(t.get("overlap_p95_ms"), "trial.overlap_p95_ms")
                calls = t.get("upstream_calls_per_burst")
                require(
                    isinstance(calls, list) and len(calls) == t["burst_count"],
                    f"{name}/{key}: missing per-burst upstream counts",
                )
                for c in calls:
                    number(c, "upstream_calls_per_burst", integer=True)
                require(
                    sum(calls) == t["upstream_calls"],
                    f"{name}/{key}: upstream counts mismatch",
                )
                for f in (
                    "cold_keys_verified",
                    "write_completion_verified",
                    "cache_reset_verified",
                    "overlap_instrumented",
                ):
                    if not flag(t.get(f), f"trial.{f}"):
                        fail(f"{name}/{key}: {f} failed")
            grouped[name][key] = t

    for w, config in workloads.items():
        capacity = {n: [] for n in CANDIDATES}
        valid_by_rate = {}
        for rate in config["rates"]:
            ids = [{k[2] for k in grouped[n] if k[:2] == (w, rate)} for n in CANDIDATES]
            require(ids[0] == ids[1] == ids[2], f"{w}/{rate}: unmatched trial sets")
            valid = []
            for trial_id in sorted(ids[0]):
                ts = {n: grouped[n][(w, rate, trial_id)] for n in CANDIDATES}
                # A generator-invalid member invalidates the entire set.
                if any(
                    t["generator_p95_lag_ms"] > lag_limit
                    or abs(t["dispatch_rate"] / rate - 1) > dispatch_tolerance
                    for t in ts.values()
                ):
                    warnings.append(
                        f"{w}/{rate}/{trial_id}: generator-invalid matched set excluded"
                    )
                    continue
                valid.append(ts)
            require(
                len(valid) >= 3,
                f"{w}/{rate}: fewer than three valid matched trial sets",
            )
            valid_by_rate[rate] = valid
            passes = {n: True for n in CANDIDATES}
            for ts in valid:
                for n, t in ts.items():
                    error = (t["offered"] - t["success"]) / t["offered"]
                    if config["kind"] == "healthy" and error > config.get(
                        "error_budget", error_budget
                    ):
                        passes[n] = False
                        (fail if rate in config["gated_rates"] else warnings.append)(
                            f"{w}/{rate}/{t['id']}/{n}: all-offered error budget exceeded"
                        )
                    if config["kind"] == "healthy" and (
                        t["p95_ms"] is None or t["p95_ms"] > config["latency_budget_ms"]
                    ):
                        passes[n] = False
                    if (
                        config["kind"] == "healthy"
                        and abs(t["success"] / t["duration_seconds"] / rate - 1)
                        > tolerance
                    ):
                        passes[n] = False
                    if (
                        rate in config["gated_rates"]
                        and w == "cold_same_key"
                        and (
                            t["overlap_samples"] < min_overlap
                            or t["overlap_bursts"] < min_bursts
                        )
                    ):
                        fail(
                            f"{w}/{rate}/{t['id']}/{n}: insufficient overlapping cohort"
                        )
                # Matching is relative to each reference, not merely target.
                c_rate = (
                    ts["candidate"]["success"] / ts["candidate"]["duration_seconds"]
                )
                for ref in ("deployed", "pooled"):
                    r_rate = ts[ref]["success"] / ts[ref]["duration_seconds"]
                    if (
                        config["kind"] == "healthy"
                        and rate in config["gated_rates"]
                        and (r_rate == 0 or abs(c_rate / r_rate - 1) > tolerance)
                    ):
                        fail(
                            f"{w}/{rate}/{ts['candidate']['id']}: successful rates not matched vs {ref}"
                        )
            for n in CANDIDATES:
                if passes[n]:
                    capacity[n].append(rate)
                for metric in (
                    "p95_ms",
                    "loaded_rss_bytes",
                    "api_cpu_per_success",
                    "host_cpu_per_success",
                    "host_memory_bytes",
                ):
                    values = [ts[n][metric] for ts in valid]
                    available = [v for v in values if v is not None]
                    summaries.append(
                        {
                            "workload": w,
                            "rate": rate,
                            "candidate": n,
                            "metric": metric,
                            "trials": values,
                            "median": statistics.median(available)
                            if available
                            else None,
                            "range": [min(available), max(available)]
                            if available
                            else None,
                        }
                    )

            def med(n, m):
                return statistics.median(ts[n][m] for ts in valid)

            # Never use the successful latency of an error-budget failure as evidence.
            if (
                config["kind"] == "healthy"
                and rate in config["gated_rates"]
                and all(passes.values())
            ):
                for ref in ("deployed", "pooled"):
                    if med("candidate", "p95_ms") > med(ref, "p95_ms") * 1.1:
                        fail(f"{w}/{rate}: p95 regression vs {ref}")
                if (
                    med("candidate", "loaded_rss_bytes")
                    > med("pooled", "loaded_rss_bytes") * 0.7
                ):
                    fail(f"{w}/{rate}: RSS reduction below 30%")
                for metric in ("host_cpu_per_success", "host_memory_bytes"):
                    for ref in ("deployed", "pooled"):
                        if med("candidate", metric) > med(ref, metric) * (
                            1 + allowance
                        ):
                            fail(f"{w}/{rate}: total host {metric} increase vs {ref}")
            elif config["kind"] == "healthy" and rate in config["gated_rates"]:
                fail(f"{w}/{rate}: latency or achieved-rate budget failed")
        if w in LOCAL:
            bracketed = True
            for n in ("pooled", "candidate"):
                if not capacity[n] or capacity[n][-1] == config["rates"][-1]:
                    bracketed = False
                    warnings.append(
                        f"{w}/{n}: sustainable throughput boundary not bracketed"
                    )
            throughput_gain = False
            if bracketed:

                def throughput(n):
                    r = capacity[n][-1]
                    return statistics.median(
                        ts[n]["success"] / ts[n]["duration_seconds"]
                        for ts in valid_by_rate[r]
                    )

                throughput_gain = throughput("candidate") >= throughput("pooled") * 1.2
            common = (
                set(capacity["pooled"])
                & set(capacity["candidate"])
                & set(capacity["deployed"])
            )
            matched = [
                rate
                for rate in common
                if all(
                    ts["pooled"]["success"] > 0
                    and abs(ts["candidate"]["success"] / ts["pooled"]["success"] - 1)
                    <= tolerance
                    for ts in valid_by_rate[rate]
                )
            ]
            cpu_gain = False
            if matched:
                trials = valid_by_rate[max(matched)]
                candidate = statistics.median(
                    ts["candidate"]["api_cpu_per_success"] for ts in trials
                )
                baseline = statistics.median(
                    ts["pooled"]["api_cpu_per_success"] for ts in trials
                )
                cpu_gain = candidate <= baseline * 0.8
            if not cpu_gain and not throughput_gain:
                fail(f"{w}: neither CPU nor sustainable throughput target met")
    return {
        "passed": not failures,
        "failures": failures,
        "warnings": warnings,
        "summaries": summaries,
        "trials": {name: reports[name]["trials"] for name in CANDIDATES},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for n in CANDIDATES:
        parser.add_argument("--" + n, required=True, help=f"{n} report JSON")
    parser.add_argument(
        "--check", action="store_true", help="exit nonzero unless all gates pass"
    )
    args = parser.parse_args()
    try:
        reports = {}
        for n in CANDIDATES:
            with open(getattr(args, n), encoding="utf-8") as f:
                reports[n] = json.load(
                    f,
                    parse_constant=lambda x: (_ for _ in ()).throw(
                        ValueError("non-finite JSON number")
                    ),
                )
        result = compare(reports)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        result = {
            "passed": False,
            "failures": [f"invalid evidence: {exc}"],
            "summaries": [],
        }
    json.dump(result, sys.stdout, indent=2, allow_nan=False)
    print()
    return 1 if args.check and not result["passed"] else 0


if __name__ == "__main__":
    sys.exit(main())

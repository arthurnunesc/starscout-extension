"""Screen matched local API workloads; not a production benchmark."""

import argparse
import importlib.util
import json
import os
import platform
import signal
import statistics
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import benchmark
import httpx
from verify import ROOT, free_port, owned_connection, server

CANDIDATES = ("python", "pooled", "rust")
WORKLOADS = ("unknown", "fresh_broad")
REPOS = 512


def cpu_seconds(value):
    days, sep, remainder = value.partition("-")
    total = int(days) * 86400 if sep else 0
    fields = (remainder if sep else days).split(":")
    for scale, field in zip((1, 60, 3600), reversed(fields)):
        total += scale * float(field)
    return total


def process_sample(pid):
    result = subprocess.check_output(
        ["ps", "-p", str(pid), "-o", "time=", "-o", "rss="],
        text=True,
    )
    cpu, rss = result.split()
    if sys.platform.startswith("linux"):
        # procps time= rounds to whole seconds on Linux. Read kernel ticks.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"), int(
            rss
        ) * 1024
    return cpu_seconds(cpu), int(rss) * 1024


def measure(pid, origin, config):
    initial_cpu, idle_rss = process_sample(pid)
    loaded_rss = []
    done = threading.Event()
    failures = []

    def sample():
        while not done.wait(0.5):
            try:
                loaded_rss.append(process_sample(pid)[1])
            except (subprocess.SubprocessError, ValueError) as exc:
                failures.append(exc)
                return

    thread = threading.Thread(target=sample)
    thread.start()
    try:
        stats = benchmark.run(origin, config, benchmark.schedule(config))
        end_cpu, end_rss = process_sample(pid)
    finally:
        done.set()
        thread.join()
    if failures:
        raise RuntimeError("API resource sampling failed") from failures[0]
    stats["api_cpu_seconds"] = round(end_cpu - initial_cpu, 6)
    stats["api_cpu_per_success"] = (
        stats["api_cpu_seconds"] / stats["success"] if stats["success"] else None
    )
    stats["idle_rss_bytes"] = idle_rss
    stats["loaded_rss_bytes"] = statistics.median(loaded_rss) if loaded_rss else None
    stats["peak_sampled_rss_bytes"] = max([idle_rss, end_rss, *loaded_rss])
    return stats


def seed():
    # The isolation wrapper has already created the unchanged schema by
    # running the owned importer test. Use only a verified fixture connection.
    with owned_connection() as conn:
        conn.execute(
            """INSERT INTO repo_aggregates
               SELECT 'Bench/fresh' || i, 25, 20, 10, 5, '2025-01-01'
               FROM generate_series(0, %s) AS i""",
            (REPOS - 1,),
        )
        conn.execute(
            """INSERT INTO github_repo_cache
               SELECT 'Bench/fresh' || i, 'Bench/fresh' || i, 100000 + i,
                      'fixture-node', 100, now()
               FROM generate_series(0, %s) AS i""",
            (REPOS - 1,),
        )
        conn.execute("ANALYZE repo_aggregates")
        conn.execute("ANALYZE github_repo_cache")


def settings(workload, rate, seconds):
    known = workload == "fresh_broad"
    return {
        "duration_seconds": seconds,
        "timeout_seconds": 4,
        "max_workers": 128,
        "max_dispatch_lag_ms": 5,
        "dispatch_tolerance": 0.01,
        "expect": {
            "status": 200,
            "json_subset": {
                "analyzed": known,
                "currentStars": 100 if known else None,
                "suspectedNonLegitPercent": 25.0 if known else None,
            },
        },
        "arrivals": {
            "rate_per_second": rate,
            "keys": [f"{'fresh' if known else 'unknown'}{i}" for i in range(REPOS)],
        },
    }


def start_candidate(label, binary, port, upstream_port):
    upstream = f"http://127.0.0.1:{upstream_port}"
    env = os.environ | {
        "STARSCOUT_HOST": "127.0.0.1",
        "STARSCOUT_PORT": str(port),
        "STARSCOUT_GITHUB_BASE_URL": upstream,
        "STARSCOUT_GITHUB_TOKEN": "",
        "STARSCOUT_ENABLE_DOCS": "false",
        "STARSCOUT_REPO_INTEGRITY_RATE_LIMIT_PER_MINUTE": "0",
        "STARSCOUT_LOG_LEVEL": "warning",
    }
    if label == "rust":
        command = [str(binary)]
    else:
        script = "reference.py" if label == "python" else "pooled.py"
        command = [
            sys.executable,
            str(ROOT / "api/tools" / script),
            "--port",
            str(port),
            "--github",
            upstream,
            "--log-level",
            "warning",
        ]
    return server(command, env, port)


class NoUpstream(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.calls += 1
        self.send_error(500)

    def log_message(self, *_):
        pass


def compare(trials, budgets):
    groups = []
    capacities = {}
    for workload in WORKLOADS:
        passing = {name: [] for name in CANDIDATES}
        rates = sorted({t["target_rate"] for t in trials if t["workload"] == workload})
        invalid = []
        for rate in rates:
            data = [
                t
                for t in trials
                if t["workload"] == workload and t["target_rate"] == rate
            ]
            row = {"workload": workload, "target_rate": rate, "candidates": {}}
            groups.append(row)
            # Do not let a generator-limited run establish or bracket capacity.
            if not all(t["generator_valid"] for t in data):
                row["result"] = "generator-limited"
                invalid.append(rate)
                continue
            row["matched_success_rates"] = all(
                min(t["success"] for t in data if t["trial"] == trial)
                >= 0.98 * max(t["success"] for t in data if t["trial"] == trial)
                for trial in {t["trial"] for t in data}
            )
            for name in CANDIDATES:
                stages = [t for t in data if t["candidate"] == name]
                passed = all(
                    t["success"] / t["offered"] >= 1 - budgets["error_fraction"]
                    and t["p95_ms"] is not None
                    and t["p95_ms"] <= budgets["p95_ms"]
                    for t in stages
                )
                if passed:
                    passing[name].append(rate)
                summary = {"meets_budget_in_every_trial": passed}
                for metric in (
                    "p50_ms",
                    "p95_ms",
                    "p99_ms",
                    "api_cpu_per_success",
                    "loaded_rss_bytes",
                    "peak_sampled_rss_bytes",
                ):
                    samples = [t[metric] for t in stages if t[metric] is not None]
                    summary[metric] = statistics.median(samples) if samples else None
                row["candidates"][name] = summary
        capacities[workload] = {}
        for name, rates_passed in passing.items():
            rate = max(rates_passed, default=None)
            higher_valid_failure = rate is not None and any(
                r > rate and r not in invalid and r not in rates_passed for r in rates
            )
            capacities[workload][name] = {
                "highest_passing_tested_rps": rate,
                "higher_valid_failure_observed": higher_valid_failure,
            }
    return groups, capacities


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='Example: bash api/tools/benchmark.sh --local-screen -- --output "$HOME/starscout-screen.json"',
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="absolute new report path"
    )
    parser.add_argument(
        "--rates", default="25,75,200,500", help="comma-separated RPS grid"
    )
    parser.add_argument(
        "--seconds", type=int, default=10, help="seconds per candidate/workload/rate"
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=3,
        help="matched trials per workload/rate (3 or more)",
    )
    parser.add_argument(
        "--p95-ms", type=float, default=100, help="screening p95 latency budget"
    )
    parser.add_argument("--error-fraction", type=float, default=0.01)
    args = parser.parse_args()
    try:
        rates = sorted({int(rate) for rate in args.rates.split(",")})
    except ValueError:
        parser.error("--rates must be a comma-separated list of integers")
    if (
        len(rates) < 2
        or not 1 <= rates[0] <= rates[-1] <= 10000
        or not 2 <= args.seconds <= 1800
        or not 3 <= args.trials <= 30
        or not 0 < args.p95_ms <= 4000
        or not 0 <= args.error_fraction <= 0.1
    ):
        parser.error("invalid duration, trials, rate grid, or latency/error budgets")
    if (
        not args.output.is_absolute()
        or args.output.exists()
        or not args.output.parent.is_dir()
    ):
        parser.error(
            "--output must be an absolute path to a new file in an existing directory"
        )
    binary = ROOT / "api/target/release/starscout-api"
    if not binary.is_file() or importlib.util.find_spec("psycopg_pool") is None:
        parser.error(
            "build release Rust and install psycopg-pool in backend/.venv; see api/README.md"
        )
    dsn = urlsplit(os.environ.get("TEST_POSTGRES_DSN", ""))
    if dsn.hostname != "127.0.0.1":
        parser.error("use the disposable integration wrapper")

    with ThreadingHTTPServer(("127.0.0.1", 0), NoUpstream) as upstream:
        upstream.calls = 0
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        try:
            run(args, binary, rates, upstream)
        finally:
            upstream.shutdown()
            thread.join()


def run(args, binary, rates, upstream):
    seed()
    trials = []
    budgets = {"p95_ms": args.p95_ms, "error_fraction": args.error_fraction}
    for workload in WORKLOADS:
        for rate in rates:
            for trial in range(args.trials):
                order = CANDIDATES[trial % 3 :] + CANDIDATES[: trial % 3]
                for label in order:
                    port = free_port()
                    config = settings(workload, rate, args.seconds)
                    print(
                        f"{workload}: {rate} rps trial {trial + 1} {label}", flush=True
                    )
                    with start_candidate(
                        label, binary, port, upstream.server_port
                    ) as running:
                        with httpx.Client(
                            base_url=f"http://127.0.0.1:{port}",
                            trust_env=False,
                            timeout=4,
                        ) as client:
                            keys = config["arrivals"]["keys"]
                            for key in ["fresh0", "unknown0", *keys]:
                                response = client.get(
                                    f"/repos/Bench/{key}/star-integrity",
                                    headers={"Origin": "https://github.com"},
                                )
                                response.raise_for_status()
                                body = response.json()
                                assert (
                                    response.headers["Access-Control-Allow-Origin"]
                                    == "https://github.com"
                                )
                                assert body["analyzed"] == key.startswith("fresh")
                                assert body["currentStars"] == (
                                    100 if body["analyzed"] else None
                                )
                        data = measure(
                            running.pid, ("http", "127.0.0.1", port, None), config
                        )
                    data.update(
                        workload=workload,
                        target_rate=rate,
                        trial=trial + 1,
                        candidate=label,
                    )
                    trials.append(data)
    if upstream.calls:
        raise RuntimeError(
            f"Local DB workloads unexpectedly contacted the GitHub stub {upstream.calls} times"
        )
    matched, capacity = compare(trials, budgets)
    report = {
        "kind": "single-machine-screening-only",
        "commit": subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True
        ).strip(),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "budgets": budgets,
        "rates": rates,
        "stage_seconds": args.seconds,
        "trials_per_point": args.trials,
        "matched": matched,
        "capacity": capacity,
        "trials": trials,
    }
    with args.output.open("x") as output:
        json.dump(report, output, indent=2, allow_nan=False)
        output.write("\n")
    print(f"Screening report: {args.output}")


if __name__ == "__main__":

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    main()

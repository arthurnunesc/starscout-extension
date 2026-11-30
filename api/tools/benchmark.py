#!/usr/bin/env python3
"""Standalone Phase 5 load generator; this is not the comparison orchestrator.

Example schedule (all times in seconds, paths are constructed, never supplied):
  {"duration_seconds": 10, "timeout_seconds": 2, "max_workers": 32,
   "max_dispatch_lag_ms": 5, "dispatch_tolerance": 0.01,
   "arrivals": {"rate_per_second": 20, "keys": ["one", "two"]},
   "bursts": [{"key": "cold", "offsets_seconds": [1, 1, 1]}],
   "expect": {"status": 200, "json_subset": {"analyzed": false}}}

Either arrivals or bursts may be omitted, but at least one request is required.
The alternate expectation is {"status": 200, "body": "exact response"}.
Use expect_by_key to override expectations for mixed workloads. Set
intentional_fault=true on expected failure or fallback responses so they are
never counted in successful throughput.
Set arrivals.unique=true for a distinct miss schedule. A burst key can appear
only once in the schedule and cannot overlap the fixed-arrival keys.
Identity file contains a per-run random hexadecimal token (at least 128 bits);
the identity endpoint must return exactly that token as ASCII, without a newline.
The generator output is raw trial evidence, not a compare.py report.
"""

import argparse
import concurrent.futures
import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
import sys
import threading
import time
from urllib.parse import urlsplit


class InputError(ValueError):
    pass


def require(ok, message):
    if not ok:
        raise InputError(message)


def fields(value, required, optional=()):
    require(type(value) is dict, "expected object")
    require(
        set(required) <= value.keys()
        and not (value.keys() - set(required) - set(optional)),
        "missing or unknown object fields",
    )


def number(value, name, minimum=0, maximum=None, integer=False):
    try:
        finite = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        finite = False
    require(finite, name + " must be finite")
    require(
        value >= minimum and (maximum is None or value <= maximum),
        name + " out of range",
    )
    require(not integer or type(value) is int, name + " must be an integer")
    return value


def key(value):
    require(
        type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) is not None,
        "invalid synthetic repository key",
    )
    return value


def target(value, ca_file):
    try:
        url = urlsplit(value)
        require(
            url.scheme in ("http", "https") and bool(url.netloc),
            "target must be an HTTP(S) URL",
        )
        require(
            not url.username
            and not url.password
            and url.path in ("", "/")
            and not url.query
            and not url.fragment,
            "target must be an origin without credentials or path",
        )
        require(
            url.hostname is not None
            and url.port is not None
            and 1 <= url.port <= 65535,
            "target requires an explicit port",
        )
        address = ipaddress.ip_address(url.hostname)
        require("%" not in url.hostname, "IPv6 zone identifiers are not supported")
        allowed = (
            address.version == 4
            and any(
                address in ipaddress.ip_network(net)
                for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            )
        ) or (address.version == 6 and address in ipaddress.ip_network("fc00::/7"))
        require(allowed, "target must be an RFC1918 IPv4 or IPv6 ULA address")
        require(url.scheme != "https" or bool(ca_file), "HTTPS requires --ca-file")
        require(url.scheme != "http" or not ca_file, "--ca-file requires HTTPS")
        context = (
            ssl.create_default_context(cafile=ca_file)
            if url.scheme == "https"
            else None
        )
        return url.scheme, str(address), url.port, context
    except (ValueError, OSError) as exc:
        raise InputError(str(exc)) from exc


def expectation(expect):
    fields(expect, ("status",), ("json_subset", "body", "intentional_fault"))
    number(expect["status"], "status", minimum=100, maximum=599, integer=True)
    require(
        type(expect.get("intentional_fault", False)) is bool,
        "intentional_fault must be boolean",
    )
    require(
        200 <= expect["status"] <= 299 or expect.get("intentional_fault"),
        "non-2xx expectations must be declared intentional faults",
    )
    require(
        ("json_subset" in expect) != ("body" in expect), "choose json_subset or body"
    )
    if "body" in expect:
        require(type(expect["body"]) is str, "body must be a string")
    else:
        require(type(expect["json_subset"]) is dict, "json_subset must be an object")


def schedule(data):
    fields(
        data,
        (
            "duration_seconds",
            "timeout_seconds",
            "max_workers",
            "max_dispatch_lag_ms",
            "dispatch_tolerance",
            "expect",
        ),
        ("arrivals", "bursts", "expect_by_key"),
    )
    duration = number(data["duration_seconds"], "duration_seconds", minimum=0.001)
    number(data["timeout_seconds"], "timeout_seconds", minimum=0.001)
    number(data["max_workers"], "max_workers", minimum=1, maximum=1024, integer=True)
    number(data["max_dispatch_lag_ms"], "max_dispatch_lag_ms", minimum=0, maximum=5)
    number(data["dispatch_tolerance"], "dispatch_tolerance", minimum=0, maximum=0.01)
    expectation(data["expect"])
    by_key = data.get("expect_by_key", {})
    require(type(by_key) is dict, "expect_by_key must be an object")
    for k, expect in by_key.items():
        key(k)
        expectation(expect)
    events = []
    warm_keys = set()
    if "arrivals" in data:
        a = data["arrivals"]
        fields(a, ("rate_per_second", "keys"), ("unique",))
        require(type(a.get("unique", False)) is bool, "unique must be boolean")
        rate = number(a["rate_per_second"], "rate_per_second", minimum=0.001)
        require(type(a["keys"]) is list and a["keys"], "keys must be a nonempty array")
        keys = [key(k) for k in a["keys"]]
        warm_keys.update(keys)
        require(math.isfinite(duration * rate), "arrival count must be finite")
        count = math.ceil(duration * rate)
        if a.get("unique"):
            require(
                len(set(keys)) == len(keys) and len(keys) >= count,
                "distinct misses require one unique key per request",
            )
        events.extend(
            (i / rate, keys[i % len(keys)]) for i in range(count) if i / rate < duration
        )
    if "bursts" in data:
        require(type(data["bursts"]) is list, "bursts must be an array")
        for burst in data["bursts"]:
            fields(burst, ("key", "offsets_seconds"))
            k = key(burst["key"])
            require(k not in warm_keys, "each burst must use a separate cold key")
            warm_keys.add(k)
            offsets = burst["offsets_seconds"]
            require(
                type(offsets) is list and len(offsets) >= 2,
                "burst needs at least two offsets",
            )
            for offset in offsets:
                number(offset, "burst offset")
                require(offset < duration, "burst offset must be within duration")
                events.append((offset, k))
    require(bool(events), "schedule must offer at least one request")
    return sorted(events)


def subset(expected, actual):
    if type(expected) is dict:
        return type(actual) is dict and all(
            k in actual and subset(v, actual[k]) for k, v in expected.items()
        )
    if type(expected) is list:
        return (
            type(actual) is list
            and len(expected) == len(actual)
            and all(map(lambda x: subset(*x), zip(expected, actual)))
        )
    return type(expected) is type(actual) and expected == actual


def connection(origin, timeout):
    scheme, host, port, context = origin
    return (
        http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
        if scheme == "https"
        else http.client.HTTPConnection(host, port, timeout=timeout)
    )


def exchange(conn, path):
    conn.request(
        "GET",
        path,
        headers={"Accept": "application/json", "Origin": "https://github.com"},
    )
    response = conn.getresponse()
    body = response.read(1024 * 1024 + 1)
    if len(body) > 1024 * 1024:
        conn.close()
    return response.status, body


def request(origin, path, timeout):
    conn = connection(origin, timeout)
    try:
        return exchange(conn, path)
    finally:
        conn.close()


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    return values[max(0, math.ceil(p * len(values)) - 1)]


def run(origin, config, events):
    duration = config["duration_seconds"]
    start = time.monotonic()
    cpu_start = time.process_time()
    local = threading.local()
    connections = []
    lock = threading.Lock()

    def offer(offset, repo):
        actual = time.monotonic()
        lag = max(0, (actual - start - offset) * 1000)
        if not hasattr(local, "conn"):
            local.conn = connection(origin, config["timeout_seconds"])
            with lock:
                connections.append(local.conn)
        expect = config.get("expect_by_key", {}).get(repo, config["expect"])
        try:
            status, body = exchange(
                local.conn, "/repos/Bench/" + repo + "/star-integrity"
            )
            elapsed = (time.monotonic() - actual) * 1000
            if status != expect["status"]:
                return lag, actual - start, str(status), "unexpected_status", elapsed
            try:
                if "body" in expect:
                    match = len(body) <= 1024 * 1024 and body == expect["body"].encode(
                        "utf-8"
                    )
                else:
                    match = len(body) <= 1024 * 1024 and subset(
                        expect["json_subset"], json.loads(body)
                    )
            except (ValueError, UnicodeError):
                match = False
            outcome = (
                "unexpected_body"
                if not match
                else "intentional_fault"
                if expect.get("intentional_fault")
                else "success"
            )
            return lag, actual - start, str(status), outcome, elapsed
        except (socket.timeout, TimeoutError):
            local.conn.close()
            return (
                lag,
                actual - start,
                "timeout",
                "timeout",
                (time.monotonic() - actual) * 1000,
            )
        except (OSError, http.client.HTTPException):
            local.conn.close()
            return (
                lag,
                actual - start,
                "error",
                "error",
                (time.monotonic() - actual) * 1000,
            )

    try:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=config["max_workers"]
        ) as pool:
            futures = []
            for offset, repo in events:
                delay = start + offset - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                futures.append(pool.submit(offer, offset, repo))
            delay = start + duration - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            results = [f.result() for f in futures]
    finally:
        for conn in connections:
            conn.close()
    cpu = time.process_time() - cpu_start
    lags = [r[0] for r in results]
    latencies = [r[4] for r in results if r[3] == "success"]
    statuses, outcomes, by_outcome = {}, {}, {}
    for _, _, status, outcome, elapsed in results:
        statuses[status] = statuses.get(status, 0) + 1
        if outcome != "success":
            label = f"{outcome}:{status}"
            outcomes[label] = outcomes.get(label, 0) + 1
            by_outcome.setdefault(label, []).append(elapsed)
    on_time = sum(r[1] < duration for r in results)
    dispatch_rate = on_time / duration
    offered_rate = len(events) / duration
    p95_lag = percentile(lags, 0.95)
    return {
        "offered": len(events),
        "success": len(latencies),
        "outcomes": outcomes,
        "status_counts": statuses,
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
        "p99_ms": percentile(latencies, 0.99),
        "outcome_p95_ms": {k: percentile(v, 0.95) for k, v in by_outcome.items()},
        "dispatch_rate": dispatch_rate,
        "offered_rate": offered_rate,
        "generator_p95_lag_ms": p95_lag,
        "generator_cpu_seconds": cpu,
        "generator_valid": p95_lag <= config["max_dispatch_lag_ms"]
        and dispatch_rate >= offered_rate * (1 - config["dispatch_tolerance"]),
    }


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser(
        "generate",
        help="run one standalone private-host generator stage",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    for arg in ("target", "identity-file", "schedule", "output"):
        gen.add_argument("--" + arg, required=True)
    gen.add_argument("--ca-file")
    args = parser.parse_args()
    try:
        origin = target(args.target, args.ca_file)
        with open(args.identity_file, encoding="ascii") as f:
            identity = f.read().strip()
        require(
            re.fullmatch(r"(?:[0-9a-fA-F]{2}){16,}", identity) is not None,
            "identity file must contain at least 128 bits of hexadecimal",
        )
        with open(args.schedule, encoding="utf-8") as f:
            config = json.load(
                f,
                parse_constant=lambda x: (_ for _ in ()).throw(
                    InputError("non-finite JSON number")
                ),
            )
        events = schedule(config)
        status, body = request(
            origin, "/__starscout_benchmark_identity", config["timeout_seconds"]
        )
        require(
            status == 200 and body == identity.encode("ascii"),
            "identity verification failed",
        )
        result = run(origin, config, events)
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, allow_nan=False)
            f.write("\n")
        return 0 if result["generator_valid"] else 2
    except (
        InputError,
        OSError,
        ValueError,
        UnicodeError,
        http.client.HTTPException,
    ) as exc:
        print("benchmark: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

"""memtier_benchmark runner module.

Spawns the vendored `bin/memtier_benchmark` binary against the Cluster A
binding. Args are validated against a whitelist; the connection target
(host/port/password/tls) is always taken from the bound service so
end users cannot point the load generator at arbitrary endpoints.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

BENCH_BIN = Path(__file__).parent / "bin" / "memtier_benchmark"
JSON_OUT_DIR = Path("/tmp")
MAX_TEST_TIME_S = 60
SUBPROCESS_HARD_TIMEOUT_S = 90

PROFILES: dict[str, dict[str, Any]] = {
    "smoke": {
        "label": "Smoke (5s, 5 clients, 32B)",
        "args": {"--test-time": "5", "--clients": "5", "--threads": "1",
                 "--data-size": "32", "--ratio": "1:1", "--pipeline": "1"},
    },
    "light": {
        "label": "Light (10s, 10 clients, 128B)",
        "args": {"--test-time": "10", "--clients": "10", "--threads": "2",
                 "--data-size": "128", "--ratio": "1:1", "--pipeline": "1"},
    },
    "medium": {
        "label": "Medium (15s, 25 clients, 512B, pipeline 5)",
        "args": {"--test-time": "15", "--clients": "25", "--threads": "4",
                 "--data-size": "512", "--ratio": "1:3", "--pipeline": "5"},
    },
    "heavy": {
        "label": "Heavy (30s, 50 clients, 1KB, pipeline 10)",
        "args": {"--test-time": "30", "--clients": "50", "--threads": "4",
                 "--data-size": "1024", "--ratio": "1:1", "--pipeline": "10"},
    },
}

# Whitelisted args for both profile overrides and custom mode. Excludes
# --server, --port, --authenticate, --tls*: those are locked to the binding.
ALLOWED_ARGS: set[str] = {
    "--test-time", "--requests", "--clients", "--threads", "--data-size",
    "--ratio", "--pipeline", "--key-pattern", "--key-prefix",
    "--key-minimum", "--key-maximum", "--random-data", "--data-size-range",
    "--data-size-pattern", "--print-percentile", "--distinct-client-seed",
    "--randomize", "--run-count", "--expiry-range", "--data-import",
    "--data-verify", "--verify-only", "--no-expiry", "--multi-key-get",
    "--reconnect-interval", "--debug",
}
NUMERIC_ARGS: set[str] = {
    "--test-time", "--requests", "--clients", "--threads", "--data-size",
    "--pipeline", "--key-minimum", "--key-maximum", "--run-count",
    "--print-percentile", "--multi-key-get", "--reconnect-interval",
}
BOOLEAN_ARGS: set[str] = {
    "--random-data", "--randomize", "--data-verify", "--verify-only",
    "--no-expiry", "--debug", "--distinct-client-seed",
}


class BenchError(Exception):
    """Raised when user-supplied args fail validation."""


def parse_custom_args(raw: str) -> list[str]:
    """Tokenize and validate a free-form custom args string.

    Returns a flat list like ['--clients', '10', '--threads', '2'].
    Raises BenchError on any forbidden flag or shell metacharacter.
    """
    if not raw or not raw.strip():
        return []
    if re.search(r"[;&|`$<>(){}\\]", raw):
        raise BenchError("custom args contain forbidden shell metacharacters")
    tokens = shlex.split(raw)
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--") and "=" in tok:
            flag, _, val = tok.partition("=")
        elif tok.startswith("--"):
            flag = tok
            nxt = tokens[i + 1] if i + 1 < len(tokens) else None
            val = nxt if nxt is not None and not nxt.startswith("--") else None
        else:
            raise BenchError(f"unexpected positional token '{tok}'")
        if flag not in ALLOWED_ARGS:
            raise BenchError(f"argument '{flag}' is not allowed")
        _validate_value(flag, val)
        out.append(flag)
        consumed_inline = "=" in tok
        if val is not None:
            out.append(val)
            if not consumed_inline:
                i += 1
        i += 1
    return out


def _validate_value(flag: str, val: str | None) -> None:
    if val is None:
        if flag not in BOOLEAN_ARGS:
            raise BenchError(f"{flag} requires a value")
        return
    if flag in NUMERIC_ARGS:
        if not re.fullmatch(r"\d+", val):
            raise BenchError(f"{flag} expects a non-negative integer, got '{val}'")
    elif not re.fullmatch(r"[A-Za-z0-9:_\-./,]+", val):
        raise BenchError(f"{flag} value '{val}' contains invalid characters")


def build_args_from_profile(profile: str,
                            overrides: dict[str, str] | None,
                            custom_args: str | None) -> list[str]:
    """Resolve the final argv tail (without target connection)."""
    if profile == "custom":
        return parse_custom_args(custom_args or "")
    if profile not in PROFILES:
        raise BenchError(f"unknown profile '{profile}'")
    merged = dict(PROFILES[profile]["args"])
    for key, value in (overrides or {}).items():
        flag = key if key.startswith("--") else f"--{key}"
        if flag not in ALLOWED_ARGS:
            raise BenchError(f"override '{flag}' is not allowed")
        if value in (None, ""):
            continue
        _validate_value(flag, str(value))
        merged[flag] = str(value)
    out: list[str] = []
    for flag, value in merged.items():
        out.append(flag)
        if value not in (None, ""):
            out.append(str(value))
    return out


def _enforce_test_time_cap(argv: list[str]) -> None:
    """Cap --test-time at MAX_TEST_TIME_S to keep a worker from being held
    hostage by a runaway request. Raises BenchError when exceeded."""
    for i, tok in enumerate(argv):
        if tok == "--test-time" and i + 1 < len(argv):
            try:
                if int(argv[i + 1]) > MAX_TEST_TIME_S:
                    raise BenchError(
                        f"--test-time exceeds cap of {MAX_TEST_TIME_S}s")
            except ValueError as exc:
                raise BenchError(f"invalid --test-time: {argv[i + 1]}") from exc


def _mask_password(argv: list[str]) -> list[str]:
    masked = list(argv)
    for i, tok in enumerate(masked):
        if tok in ("--authenticate", "-a") and i + 1 < len(masked):
            masked[i + 1] = "***"
    return masked


def run_benchmark(target: dict[str, Any],
                  profile: str,
                  overrides: dict[str, str] | None = None,
                  custom_args: str | None = None) -> dict[str, Any]:
    """Run memtier_benchmark against `target` and return a structured result.

    `target` must contain host/port and optionally password/tls. The binary
    path and the JSON output file are managed here; user-provided args
    cannot override the connection target.
    """
    if not BENCH_BIN.exists():
        return {"status": "error",
                "error": f"memtier binary not vendored at {BENCH_BIN}"}
    host = target.get("host")
    port = target.get("port")
    if not host or not port:
        return {"status": "error",
                "error": "target host/port not configured (no VCAP binding?)"}

    tail = build_args_from_profile(profile, overrides, custom_args)
    _enforce_test_time_cap(tail)
    json_out = JSON_OUT_DIR / f"memtier-{os.getpid()}-{int(time.time()*1000)}.json"
    argv: list[str] = [
        str(BENCH_BIN), "--server", str(host), "--port", str(port),
        "--hide-histogram", "--json-out-file", str(json_out),
    ]
    if target.get("password"):
        argv += ["--authenticate", str(target["password"])]
    if target.get("tls"):
        argv += ["--tls", "--tls-skip-verify"]
    argv += tail

    started = time.time()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=SUBPROCESS_HARD_TIMEOUT_S, check=False)
        elapsed = time.time() - started
        json_payload: dict[str, Any] | None = None
        if json_out.exists():
            try:
                json_payload = json.loads(json_out.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                json_payload = {"parse_error": str(exc)}
        status = "success" if proc.returncode == 0 else "failure"
        return {
            "status": status,
            "exit_code": proc.returncode,
            "elapsed_s": round(elapsed, 2),
            "command": " ".join(_mask_password(argv)),
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "json": json_payload,
            "summary": _summarize(json_payload),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "status": "timeout",
            "elapsed_s": round(time.time() - started, 2),
            "command": " ".join(_mask_password(argv)),
            "error": f"hard timeout after {SUBPROCESS_HARD_TIMEOUT_S}s",
            "stdout": exc.stdout or "",
            "stderr": exc.stderr or "",
        }
    finally:
        try:
            json_out.unlink(missing_ok=True)
        except OSError:
            pass


def _summarize(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Extract a compact ops/sec + latency summary from the memtier JSON."""
    if not payload or not isinstance(payload, dict):
        return None
    totals = (payload.get("ALL STATS") or {}).get("Totals") or {}
    if not totals:
        return None
    return {
        "ops_per_sec": totals.get("Ops/sec"),
        "hits_per_sec": totals.get("Hits/sec"),
        "misses_per_sec": totals.get("Misses/sec"),
        "kb_per_sec": totals.get("KB/sec"),
        "latency_avg_ms": totals.get("Average Latency"),
        "latency_p50_ms": totals.get("p50 Latency"),
        "latency_p95_ms": totals.get("p95 Latency"),
        "latency_p99_ms": totals.get("p99 Latency"),
        "latency_p99_9_ms": totals.get("p99.9 Latency"),
    }

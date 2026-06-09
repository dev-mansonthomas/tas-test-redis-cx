"""Unit tests for the bench module and /bench routes.

We never spawn the real memtier binary; `bench.run_benchmark` is patched
out at the app boundary, and direct calls go through `subprocess.run`
which we patch via monkeypatch.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import app as app_module
import bench


# --- argument validation ----------------------------------------------------

def test_parse_custom_args_empty():
    assert bench.parse_custom_args("") == []
    assert bench.parse_custom_args("   ") == []


def test_parse_custom_args_basic():
    out = bench.parse_custom_args("--clients=10 --threads 2 --ratio 1:1")
    assert out == ["--clients", "10", "--threads", "2", "--ratio", "1:1"]


def test_parse_custom_args_rejects_shell_metacharacters():
    for evil in ["--clients=10; rm -rf /", "--clients=`whoami`",
                 "--clients=$(id)", "--clients=10 && echo hi"]:
        with pytest.raises(bench.BenchError):
            bench.parse_custom_args(evil)


def test_parse_custom_args_rejects_forbidden_flag():
    with pytest.raises(bench.BenchError):
        bench.parse_custom_args("--server evil.example.com")
    with pytest.raises(bench.BenchError):
        bench.parse_custom_args("--authenticate hunter2")


def test_parse_custom_args_rejects_non_numeric_for_numeric_flag():
    with pytest.raises(bench.BenchError):
        bench.parse_custom_args("--clients=abc")


def test_build_args_from_profile_smoke():
    args = bench.build_args_from_profile("smoke", None, None)
    assert "--test-time" in args and "5" in args
    assert "--clients" in args


def test_build_args_from_profile_overrides_merge():
    args = bench.build_args_from_profile(
        "smoke", {"clients": "42", "--threads": "8"}, None)
    i = args.index("--clients")
    assert args[i + 1] == "42"
    j = args.index("--threads")
    assert args[j + 1] == "8"


def test_build_args_from_profile_rejects_unknown_profile():
    with pytest.raises(bench.BenchError):
        bench.build_args_from_profile("zomg", None, None)


def test_build_args_from_profile_custom_mode():
    args = bench.build_args_from_profile(
        "custom", None, "--clients=3 --test-time=2")
    assert args == ["--clients", "3", "--test-time", "2"]


def test_enforce_test_time_cap():
    with pytest.raises(bench.BenchError):
        bench._enforce_test_time_cap(
            ["--test-time", str(bench.MAX_TEST_TIME_S + 1)])
    bench._enforce_test_time_cap(["--test-time", str(bench.MAX_TEST_TIME_S)])


def test_mask_password_redacts_authenticate():
    masked = bench._mask_password(
        ["bin", "--server", "x", "--authenticate", "secret", "--clients", "1"])
    assert "secret" not in masked
    assert masked[masked.index("--authenticate") + 1] == "***"


# --- summary extraction -----------------------------------------------------

def test_summarize_handles_missing_payload():
    assert bench._summarize(None) is None
    assert bench._summarize({}) is None
    assert bench._summarize({"ALL STATS": {}}) is None


def test_summarize_extracts_totals():
    payload = {"ALL STATS": {"Totals": {
        "Ops/sec": 12345.6, "p50 Latency": 0.5, "p99 Latency": 2.1,
    }}}
    s = bench._summarize(payload)
    assert s["ops_per_sec"] == 12345.6
    assert s["latency_p99_ms"] == 2.1


# --- Flask integration ------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("VCAP_SERVICES", raising=False)
    monkeypatch.setenv("REDIS_A_HOST", "redis-a.example.com")
    monkeypatch.setenv("REDIS_A_PORT", "6379")
    monkeypatch.setenv("REDIS_A_PASSWORD", "pwd-a")
    monkeypatch.setenv("REDIS_A_TLS", "false")
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def test_bench_page_renders(client):
    res = client.get("/bench")
    assert res.status_code == 200
    assert b"memtier_benchmark" in res.data
    assert b"redis-a.example.com" in res.data


def test_bench_run_unbound_cluster(monkeypatch):
    monkeypatch.delenv("VCAP_SERVICES", raising=False)
    monkeypatch.delenv("REDIS_A_HOST", raising=False)
    monkeypatch.delenv("REDIS_A_SERVICE_NAME", raising=False)
    app_module.app.config["TESTING"] = True
    res = app_module.app.test_client().post(
        "/bench/run", json={"profile": "smoke"})
    assert res.status_code == 400
    assert res.get_json()["status"] == "error"


def test_bench_run_invokes_runner(client):
    fake_result = {"status": "success", "exit_code": 0, "elapsed_s": 1.2,
                   "command": "memtier --server x", "stdout": "ok",
                   "stderr": "", "json": None, "summary": None}
    with patch.object(bench, "run_benchmark", return_value=fake_result) as mock_run:
        res = client.post("/bench/run", json={"profile": "smoke"})
    assert res.status_code == 200
    data = res.get_json()
    assert data["status"] == "success"
    assert data["target"]["host"] == "redis-a.example.com"
    assert data["profile"] == "smoke"
    mock_run.assert_called_once()


def test_bench_run_rejects_bad_custom_args(client):
    res = client.post("/bench/run", json={
        "profile": "custom", "custom_args": "--server evil"})
    assert res.status_code == 400
    assert "not allowed" in res.get_json()["error"]

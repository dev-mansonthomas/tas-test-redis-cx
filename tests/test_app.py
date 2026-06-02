"""Unit tests for the connectivity probe.

We mock `app._build_client` (which itself wraps `redis.Redis`) so the tests
never touch a real Redis server, and we assert the JSON shape of every
endpoint the README/manifest depend on.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

import app as app_module


@pytest.fixture
def client(monkeypatch):
    # Fallback path: env vars only, no VCAP_SERVICES, no service-name binding.
    monkeypatch.delenv("VCAP_SERVICES", raising=False)
    monkeypatch.delenv("REDIS_A_SERVICE_NAME", raising=False)
    monkeypatch.delenv("REDIS_B_SERVICE_NAME", raising=False)
    monkeypatch.delenv("REDIS_A_HOST_OVERRIDE", raising=False)
    monkeypatch.delenv("REDIS_B_HOST_OVERRIDE", raising=False)
    monkeypatch.setenv("REDIS_A_HOST", "redis-a.example.com")
    monkeypatch.setenv("REDIS_A_PORT", "6379")
    monkeypatch.setenv("REDIS_A_PASSWORD", "pwd-a")
    monkeypatch.setenv("REDIS_A_TLS", "false")
    monkeypatch.setenv("REDIS_B_HOST", "redis-b.example.com")
    monkeypatch.setenv("REDIS_B_PORT", "6380")
    monkeypatch.setenv("REDIS_B_PASSWORD", "pwd-b")
    monkeypatch.setenv("REDIS_B_TLS", "true")
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def _ok_redis(get_value: str = "ok", incr_value: int = 1) -> MagicMock:
    m = MagicMock()
    m.ping.return_value = True
    m.set.return_value = True
    m.get.return_value = get_value
    m.incr.return_value = incr_value
    return m


def test_bool_helper():
    assert app_module._bool("true")
    assert app_module._bool("1")
    assert app_module._bool(" YES ")
    assert not app_module._bool("false")
    assert not app_module._bool("")
    assert not app_module._bool(None)


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "up"}


def test_index_lists_endpoints(client):
    body = client.get("/").get_json()
    assert body["app"] == "tas-redis-connectivity-check"
    for ep in ("/health", "/check", "/check/a", "/check/b"):
        assert ep in body["endpoints"]


def test_check_a_success(client):
    with patch("app._build_client", return_value=_ok_redis(get_value="ok")) as build, \
         patch("app._resolve", return_value="10.0.0.1"):
        body = client.get("/check/a").get_json()
    assert body["cluster"] == "A"
    assert body["status"] == "success"
    assert body["ping"] is True
    assert body["set"] == "OK"
    assert body["get"] == "ok"
    assert body["tls"] is False
    # Cluster A does not run the CRDT probe
    assert "incr" not in body
    # _build_client was called with tls=False for cluster A
    _, kwargs = build.call_args
    assert kwargs.get("tls") is False


def test_check_b_success_includes_incr_and_tls(client):
    with patch("app._build_client", return_value=_ok_redis(incr_value=42)) as build, \
         patch("app._resolve", return_value="10.0.0.2"):
        body = client.get("/check/b").get_json()
    assert body["cluster"] == "B"
    assert body["status"] == "success"
    assert body["incr"] == 42
    assert body["tls"] is True
    _, kwargs = build.call_args
    assert kwargs.get("tls") is True


def test_check_all_overall_success(client):
    with patch("app._build_client", return_value=_ok_redis()), \
         patch("app._resolve", return_value="10.0.0.3"):
        body = client.get("/check").get_json()
    assert body["overall"] == "success"
    assert body["cluster_a"]["cluster"] == "A"
    assert body["cluster_b"]["cluster"] == "B"
    assert body["cluster_a"]["status"] == "success"
    assert body["cluster_b"]["status"] == "success"


def test_check_failure_is_reported(client):
    bad = MagicMock()
    bad.ping.side_effect = ConnectionError("boom")
    with patch("app._build_client", return_value=bad), \
         patch("app._resolve", return_value="10.0.0.4"):
        body = client.get("/check/a").get_json()
    assert body["status"] == "failure"
    assert "boom" in body["error"]


def test_check_all_overall_failure_when_one_fails(client):
    good = _ok_redis()
    bad = MagicMock()
    bad.ping.side_effect = TimeoutError("nope")
    # First _build_client call (cluster A) returns good, second (cluster B) returns bad
    with patch("app._build_client", side_effect=[good, bad]), \
         patch("app._resolve", return_value="10.0.0.5"):
        body = client.get("/check").get_json()
    assert body["overall"] == "failure"
    assert body["cluster_a"]["status"] == "success"
    assert body["cluster_b"]["status"] == "failure"


def test_skipped_when_host_missing(client, monkeypatch):
    monkeypatch.setenv("REDIS_A_HOST", "")
    monkeypatch.delenv("VCAP_SERVICES", raising=False)
    monkeypatch.delenv("REDIS_A_SERVICE_NAME", raising=False)
    body = client.get("/check/a").get_json()
    assert body["status"] == "skipped"
    assert "REDIS_A_SERVICE_NAME" in body["error"]
    assert "REDIS_A_HOST" in body["error"]


def test_vcap_services_takes_precedence(client, monkeypatch):
    """When bound to a service, VCAP_SERVICES wins over REDIS_A_HOST."""
    vcap = {
        "redislabs": [
            {
                "name": "small",
                "label": "redislabs",
                "plan": "small-redis",
                "credentials": {
                    "host": "small.db.reca.gcp.paquerette.com",
                    "port": 15711,
                    "password": "broker-secret",
                    "tls": False,
                },
            }
        ]
    }
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(vcap))
    monkeypatch.setenv("REDIS_A_SERVICE_NAME", "small")
    monkeypatch.delenv("REDIS_A_TLS", raising=False)  # honor broker tls flag

    captured = {}

    def fake_build_client(host, port, password, tls=False):
        captured.update(host=host, port=port, password=password, tls=tls)
        return _ok_redis()

    with patch("app._build_client", side_effect=fake_build_client), \
         patch("app._resolve", return_value="10.0.0.42"):
        body = client.get("/check/a").get_json()

    assert body["status"] == "success"
    assert body["host"] == "small.db.reca.gcp.paquerette.com"
    assert body["port"] == 15711
    assert body["tls"] is False
    assert body["source"] == "vcap:small"
    assert captured["password"] == "broker-secret"


def test_vcap_unknown_service_falls_back_to_env(client, monkeypatch):
    """When VCAP_SERVICES doesn't contain the requested name, fall back to env."""
    monkeypatch.setenv("VCAP_SERVICES", json.dumps({"redislabs": [{"name": "other"}]}))
    monkeypatch.setenv("REDIS_A_SERVICE_NAME", "small")  # not present in vcap

    with patch("app._build_client", return_value=_ok_redis()), \
         patch("app._resolve", return_value="10.0.0.1"):
        body = client.get("/check/a").get_json()

    assert body["status"] == "success"
    assert body["host"] == "redis-a.example.com"
    assert body["source"] == "env"


def test_vcap_invalid_json_does_not_crash(client, monkeypatch):
    monkeypatch.setenv("VCAP_SERVICES", "not-json")
    monkeypatch.setenv("REDIS_A_SERVICE_NAME", "small")

    with patch("app._build_client", return_value=_ok_redis()), \
         patch("app._resolve", return_value="10.0.0.1"):
        body = client.get("/check/a").get_json()
    assert body["status"] == "success"
    assert body["source"] == "env"


def test_internal_k8s_host_is_derived_from_sentinel(client, monkeypatch):
    """Broker advertising a `.svc.cluster.local` host -> derive public name."""
    vcap = {
        "redislabs": [
            {
                "name": "small",
                "instance_name": "small",
                "label": "redislabs",
                "credentials": {
                    "host": "redis-15711.rec.redis-enterprise.svc.cluster.local",
                    "port": 15711,
                    "password": "broker-secret",
                    "sentinel_addrs": ["api.reca.gcp.paquerette.com"],
                    "sentinel_port": 8001,
                },
            }
        ]
    }
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(vcap))
    monkeypatch.setenv("REDIS_A_SERVICE_NAME", "small")

    captured = {}

    def fake_build_client(host, port, password, tls=False):
        captured.update(host=host, port=port, password=password, tls=tls)
        return _ok_redis()

    with patch("app._build_client", side_effect=fake_build_client), \
         patch("app._resolve", return_value="34.62.29.185"):
        body = client.get("/check/a").get_json()

    expected_host = "small-15711.db.reca.gcp.paquerette.com"
    assert body["status"] == "success"
    assert body["host"] == expected_host
    assert body["broker_host"] == "redis-15711.rec.redis-enterprise.svc.cluster.local"
    assert body["derived_host"] == expected_host
    assert body["source"] == "vcap:small+derived"
    assert captured["host"] == expected_host
    assert captured["password"] == "broker-secret"


def test_host_override_env_var_wins(client, monkeypatch):
    """REDIS_A_HOST_OVERRIDE forces the host while keeping broker password."""
    vcap = {
        "redislabs": [
            {
                "name": "small",
                "credentials": {
                    "host": "broker-supplied.example.com",
                    "port": 6379,
                    "password": "broker-secret",
                },
            }
        ]
    }
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(vcap))
    monkeypatch.setenv("REDIS_A_SERVICE_NAME", "small")
    monkeypatch.setenv("REDIS_A_HOST_OVERRIDE", "forced.example.com")

    captured = {}

    def fake_build_client(host, port, password, tls=False):
        captured.update(host=host, port=port, password=password, tls=tls)
        return _ok_redis()

    with patch("app._build_client", side_effect=fake_build_client), \
         patch("app._resolve", return_value="1.2.3.4"):
        body = client.get("/check/a").get_json()

    assert body["status"] == "success"
    assert body["host"] == "forced.example.com"
    assert body["broker_host"] == "broker-supplied.example.com"
    assert "+override" in body["source"]
    assert captured["host"] == "forced.example.com"
    assert captured["password"] == "broker-secret"



def test_scan_a_renders_pre_with_all_datatypes(client):
    """`/scan/a` walks SCAN, picks the right read command per type, and
    returns `key = value` lines wrapped in <pre>...</pre>."""
    fake = MagicMock()
    fake.ping.return_value = True
    fake.scan_iter.return_value = iter(["k:str", "k:list", "k:hash", "k:set", "k:zset"])
    type_map = {
        "k:str": "string", "k:list": "list", "k:hash": "hash",
        "k:set": "set", "k:zset": "zset",
    }
    fake.type.side_effect = lambda key: type_map[key]
    fake.get.return_value = "hello"
    fake.lrange.return_value = ["a", "b", "c"]
    fake.hgetall.return_value = {"f1": "v1", "f2": "v2"}
    fake.sscan_iter.return_value = iter(["x", "y"])
    fake.zrange.return_value = [("m1", 1.0), ("m2", 2.0)]

    import html as _html_mod

    with patch("app._build_client", return_value=fake):
        resp = client.get("/scan/a?limit=10")
    assert resp.status_code == 200
    assert resp.mimetype == "text/html"
    text = resp.get_data(as_text=True)
    assert text.startswith("<pre>")
    assert text.endswith("</pre>")
    # The body is HTML-escaped, so compare against the escaped form too.
    for expected in (
        "[string] k:str = hello",
        "[list] k:list = ['a', 'b', 'c']",
        "[hash] k:hash = {'f1': 'v1', 'f2': 'v2'}",
        "[set] k:set = ['x', 'y']",
        "[zset] k:zset = [('m1', 1.0), ('m2', 2.0)]",
    ):
        assert _html_mod.escape(expected) in text, expected
    assert "5 key(s) listed" in text


def test_scan_unconfigured_returns_pre_message(client, monkeypatch):
    monkeypatch.setenv("REDIS_A_HOST", "")
    resp = client.get("/scan/a")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "<pre>" in text and "not configured" in text


def test_scan_limit_caps_results(client):
    fake = MagicMock()
    fake.ping.return_value = True
    fake.scan_iter.return_value = iter([f"k:{i}" for i in range(50)])
    fake.type.return_value = "string"
    fake.get.side_effect = lambda key: f"v-{key}"
    with patch("app._build_client", return_value=fake):
        resp = client.get("/scan/a?limit=3")
    text = resp.get_data(as_text=True)
    assert "k:0 = v-k:0" in text
    assert "k:2 = v-k:2" in text
    assert "k:3" not in text
    assert "stopped at limit=3" in text


def test_index_lists_scan_endpoints(client):
    body = client.get("/").get_json()
    for ep in ("/scan/a", "/scan/b"):
        assert ep in body["endpoints"]



# ---------------------------------------------------------------------------
# Active/Active (CRDB) auto-discovery: services whose name starts with `aa-`
# ---------------------------------------------------------------------------

def _aa_vcap(*names: str) -> dict:
    """Build a minimal VCAP_SERVICES payload with aa-* bindings."""
    instances = []
    for n in names:
        instances.append({
            "name": n,
            "instance_name": n,
            "label": "redislabs",
            "credentials": {
                "host": f"{n}.db.reca.gcp.paquerette.com",
                "port": 16000,
                "password": f"pwd-{n}",
                "tls": False,
            },
        })
    return {"redislabs": instances}


def test_discover_aa_bindings_finds_aa_prefixed_only(monkeypatch):
    vcap = {
        "redislabs": [
            {"name": "small", "credentials": {}},
            {"name": "aa-eu", "credentials": {}},
            {"name": "aa-us", "credentials": {}},
            {"name": "other-aa-not-prefix", "credentials": {}},
        ]
    }
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(vcap))
    found = app_module._discover_aa_bindings()
    assert [b["name"] for b in found] == ["aa-eu", "aa-us"]


def test_discover_aa_bindings_empty_when_no_vcap(monkeypatch):
    monkeypatch.delenv("VCAP_SERVICES", raising=False)
    assert app_module._discover_aa_bindings() == []


def test_check_b_aggregates_when_aa_services_present(client, monkeypatch):
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(_aa_vcap("aa-eu", "aa-us")))

    captured: list[dict] = []

    def fake_build_client(host, port, password, tls=False):
        captured.append({"host": host, "port": port, "password": password})
        return _ok_redis(incr_value=7)

    with patch("app._build_client", side_effect=fake_build_client), \
         patch("app._resolve", return_value="10.0.0.99"):
        body = client.get("/check/b").get_json()

    assert body["cluster"] == "B"
    assert body["mode"] == "active-active"
    assert body["count"] == 2
    assert body["status"] == "success"
    assert [d["cluster"] for d in body["databases"]] == ["aa-eu", "aa-us"]
    for d in body["databases"]:
        assert d["status"] == "success"
        assert d["incr"] == 7
        assert d["source"].startswith("vcap:aa-")
    assert {c["host"] for c in captured} == {
        "aa-eu.db.reca.gcp.paquerette.com",
        "aa-us.db.reca.gcp.paquerette.com",
    }


def test_check_b_falls_back_when_no_aa_services(client):
    """No aa-* bindings -> legacy single-DB shape via REDIS_B_HOST."""
    with patch("app._build_client", return_value=_ok_redis(incr_value=1)), \
         patch("app._resolve", return_value="10.0.0.2"):
        body = client.get("/check/b").get_json()
    assert body["cluster"] == "B"
    assert body.get("mode") is None
    assert body["status"] == "success"
    assert body["incr"] == 1


def test_check_b_aggregate_failure_when_one_db_fails(client, monkeypatch):
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(_aa_vcap("aa-eu", "aa-us")))

    good = _ok_redis(incr_value=1)
    bad = MagicMock()
    bad.ping.side_effect = TimeoutError("nope")

    with patch("app._build_client", side_effect=[good, bad]), \
         patch("app._resolve", return_value="10.0.0.99"):
        body = client.get("/check/b").get_json()

    assert body["mode"] == "active-active"
    assert body["status"] == "failure"
    assert body["databases"][0]["status"] == "success"
    assert body["databases"][1]["status"] == "failure"


def test_check_aa_endpoint_returns_skipped_when_none(client, monkeypatch):
    monkeypatch.delenv("VCAP_SERVICES", raising=False)
    body = client.get("/check/aa").get_json()
    assert body["mode"] == "active-active"
    assert body["count"] == 0
    assert body["status"] == "skipped"
    assert body["databases"] == []


def test_check_aa_endpoint_runs_probe_on_each(client, monkeypatch):
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(_aa_vcap("aa-eu", "aa-us")))
    with patch("app._build_client", return_value=_ok_redis(incr_value=42)), \
         patch("app._resolve", return_value="10.0.0.99"):
        body = client.get("/check/aa").get_json()
    assert body["count"] == 2
    assert body["status"] == "success"
    for d in body["databases"]:
        assert d["incr"] == 42


def test_scan_aa_endpoint_for_named_db(client, monkeypatch):
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(_aa_vcap("aa-eu")))
    fake = MagicMock()
    fake.ping.return_value = True
    fake.scan_iter.return_value = iter(["k:1"])
    fake.type.return_value = "string"
    fake.get.return_value = "v1"
    with patch("app._build_client", return_value=fake):
        resp = client.get("/scan/aa/aa-eu")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "aa=aa-eu" in text
    assert "host=aa-eu.db.reca.gcp.paquerette.com" in text
    assert "[string] k:1 = v1" in text


def test_scan_aa_unknown_returns_404(client, monkeypatch):
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(_aa_vcap("aa-eu")))
    resp = client.get("/scan/aa/aa-missing")
    assert resp.status_code == 404
    assert "no VCAP binding" in resp.get_data(as_text=True)


def test_scan_aa_rejects_non_aa_prefix(client):
    resp = client.get("/scan/aa/small")
    assert resp.status_code == 400
    assert "does not start with" in resp.get_data(as_text=True)


def test_index_lists_aa_endpoints_and_discovery(client, monkeypatch):
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(_aa_vcap("aa-eu", "aa-us")))
    body = client.get("/").get_json()
    for ep in ("/check/aa", "/scan/aa/<name>"):
        assert ep in body["endpoints"]
    assert body["active_active"]["discovered"] == ["aa-eu", "aa-us"]


# ---------------------------------------------------------------------------
# Environment variables dump appended to every /scan response
# ---------------------------------------------------------------------------

def test_scan_appends_env_dump_with_vcap_parsed(client, monkeypatch):
    """The /scan output ends with a pretty-JSON dump of os.environ. The
    VCAP_SERVICES value is parsed back into a nested object (not a string)
    so the dump stays human-readable."""
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(_aa_vcap("aa-eu")))
    monkeypatch.setenv("MY_CUSTOM_VAR", "hello")
    fake = MagicMock()
    fake.ping.return_value = True
    fake.scan_iter.return_value = iter([])
    with patch("app._build_client", return_value=fake):
        text = client.get("/scan/a").get_data(as_text=True)

    assert "Environment variables" in text
    assert "MY_CUSTOM_VAR" in text and "hello" in text
    # The JSON block sits below the SCAN summary
    assert text.index("no keys matched") < text.index("Environment variables")
    # VCAP_SERVICES is a nested JSON object inside the dump (not a quoted
    # string). The parsed object exposes the binding name unescaped.
    assert "&quot;name&quot;: &quot;aa-eu&quot;" in text


def test_scan_unconfigured_still_dumps_env(client, monkeypatch):
    monkeypatch.setenv("REDIS_A_HOST", "")
    monkeypatch.setenv("MY_CUSTOM_VAR", "still-here")
    text = client.get("/scan/a").get_data(as_text=True)
    assert "not configured" in text
    assert "Environment variables" in text
    assert "MY_CUSTOM_VAR" in text


def test_scan_aa_404_still_dumps_env(client, monkeypatch):
    monkeypatch.setenv("VCAP_SERVICES", json.dumps(_aa_vcap("aa-eu")))
    resp = client.get("/scan/aa/aa-missing")
    assert resp.status_code == 404
    text = resp.get_data(as_text=True)
    assert "no VCAP binding" in text
    assert "Environment variables" in text


def test_env_snapshot_handles_invalid_vcap(monkeypatch):
    """If VCAP_SERVICES isn't valid JSON we keep the raw string instead of
    crashing the dump."""
    monkeypatch.setenv("VCAP_SERVICES", "not-json")
    snap = app_module._env_snapshot()
    assert snap["VCAP_SERVICES"] == "not-json"

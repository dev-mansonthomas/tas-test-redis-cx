"""TAS connectivity validator for two Redis Enterprise clusters.

Cluster A: standard Redis Enterprise database.
Cluster B: Active/Active (CRDB) Redis Enterprise database. From a client
perspective an Active/Active DB is reached via a regional endpoint and
behaves like a normal Redis DB; CRDT semantics are enforced server-side.
We add an INCR probe on B to exercise a counter CRDT.
"""
from __future__ import annotations

import json
import logging
import os
import socket
from typing import Any

import html as _html
import redis
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request

import bench

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s - %(message)s",
)
log = logging.getLogger("redis-conn-check")

app = Flask(__name__)

CONNECT_TIMEOUT_S = 5
SOCKET_TIMEOUT_S = 5


def _bool(value: str | None) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _build_client(host: str, port: str | int | None, password: str | None,
                  tls: bool = False) -> redis.Redis:
    kwargs: dict[str, Any] = dict(
        host=host,
        port=int(port) if port else 6379,
        password=password or None,
        socket_connect_timeout=CONNECT_TIMEOUT_S,
        socket_timeout=SOCKET_TIMEOUT_S,
        decode_responses=True,
    )
    if tls:
        # Relaxed validation for initial bring-up against Redis Enterprise on
        # GKE behind a GCP LB - tighten by adding ssl_ca_certs once the CA
        # bundle is available.
        kwargs["ssl"] = True
        kwargs["ssl_cert_reqs"] = "none"
    return redis.Redis(**kwargs)


def _resolve(host: str) -> str:
    try:
        return socket.gethostbyname(host)
    except OSError as exc:
        return f"resolution-failed: {exc}"


INTERNAL_HOST_SUFFIXES = (".svc.cluster.local", ".svc", ".cluster.local")


def _vcap_binding(service_name: str | None) -> dict[str, Any] | None:
    """Return the full binding object for a CF service by instance name.

    CF injects bound services in `VCAP_SERVICES` as a JSON object keyed by
    offering label (e.g. `redislabs`), each value being a list of bound
    instances. We scan all offerings and match on instance `name`.
    """
    if not service_name:
        return None
    raw = os.environ.get("VCAP_SERVICES")
    if not raw:
        return None
    try:
        vcap = json.loads(raw)
    except json.JSONDecodeError as exc:
        log.warning("VCAP_SERVICES is not valid JSON: %s", exc)
        return None
    for instances in vcap.values():
        for instance in instances or []:
            if instance.get("name") == service_name:
                return instance
    return None


def _vcap_credentials(service_name: str | None) -> dict[str, Any] | None:
    binding = _vcap_binding(service_name)
    return (binding or {}).get("credentials") if binding else None


def _is_internal_host(host: str | None) -> bool:
    """Return True if `host` looks like an in-cluster Kubernetes DNS name."""
    if not host:
        return False
    h = host.lower()
    return any(h.endswith(suffix) for suffix in INTERNAL_HOST_SUFFIXES)


def _derive_external_host(creds: dict[str, Any] | None,
                          instance_name: str | None) -> str | None:
    """Derive the public REC database endpoint when the broker advertises an
    in-cluster K8s hostname.

    Redis Enterprise on Kubernetes exposes each database as
    `<instance>-<port>.db.<base-domain>:<port>` while the cluster API is
    reachable via `api.<base-domain>` (advertised in `sentinel_addrs`).
    When the broker only puts the K8s service DNS in `host`, we
    reconstruct the public name from `sentinel_addrs[0]`, the service
    instance name and the database port.
    """
    if not creds or not instance_name:
        return None
    sentinels = creds.get("sentinel_addrs") or []
    if not sentinels:
        return None
    sentinel = sentinels[0]
    if not isinstance(sentinel, str) or "." not in sentinel:
        return None
    port = creds.get("port")
    if not port:
        return None
    base_domain = sentinel.split(".", 1)[1]
    return f"{instance_name}-{port}.db.{base_domain}"


AA_PREFIX = "aa-"


def _resolve_binding(binding: dict[str, Any], label: str) -> dict[str, Any]:
    """Build a (host, port, password, tls, source, ...) config dict from a
    specific VCAP service binding, applying the K8s-internal-host workaround
    when needed. Used both by the letter-based resolver and the aa-* path.
    """
    creds = (binding.get("credentials") or {}) if binding else {}
    instance_name = binding.get("instance_name") or binding.get("name")
    broker_host = creds.get("host")
    host = broker_host
    port = creds.get("port")
    password = creds.get("password")
    tls_default = bool(creds.get("tls"))
    source = f"vcap:{instance_name}"
    derived_host: str | None = None
    if _is_internal_host(host):
        derived_host = _derive_external_host(creds, instance_name)
        if derived_host:
            log.info("%s: broker host '%s' is K8s-internal; using derived '%s'",
                     label, host, derived_host)
            host = derived_host
            source = f"vcap:{instance_name}+derived"
    return {
        "service_name": instance_name,
        "host": host,
        "port": port,
        "password": password,
        "tls": tls_default,
        "source": source,
        "broker_host": broker_host,
        "derived_host": derived_host,
    }


def _discover_aa_bindings() -> list[dict[str, Any]]:
    """Return every VCAP_SERVICES binding whose instance name starts with
    `aa-`. These are treated as Active/Active (CRDB) database endpoints.
    Order is deterministic (sorted by name) so the API response is stable.
    """
    raw = os.environ.get("VCAP_SERVICES")
    if not raw:
        return []
    try:
        vcap = json.loads(raw)
    except json.JSONDecodeError as exc:
        log.warning("VCAP_SERVICES is not valid JSON: %s", exc)
        return []
    found: list[dict[str, Any]] = []
    for instances in vcap.values():
        for instance in instances or []:
            name = instance.get("name") or ""
            if name.startswith(AA_PREFIX):
                found.append(instance)
    found.sort(key=lambda b: b.get("name") or "")
    return found


def _resolve_cluster(letter: str) -> dict[str, Any]:
    """Resolve (host, port, password, tls, source) for cluster A or B.

    Priority for credentials: VCAP_SERVICES[REDIS_<L>_SERVICE_NAME] >
    REDIS_<L>_HOST/PORT/PASSWORD. REDIS_<L>_TLS env always overrides the
    broker `tls` flag when set. REDIS_<L>_HOST_OVERRIDE forces a specific
    hostname while keeping password/port/tls from the binding (useful when
    the broker advertises an unreachable internal name).
    """
    service_name = os.environ.get(f"REDIS_{letter}_SERVICE_NAME") or None
    binding = _vcap_binding(service_name)
    if binding:
        cfg = _resolve_binding(binding, f"Cluster {letter}")
        host = cfg["host"]
        port = cfg["port"]
        password = cfg["password"]
        tls_default = cfg["tls"]
        source = cfg["source"]
        broker_host = cfg["broker_host"]
        derived_host = cfg["derived_host"]
    else:
        host = os.environ.get(f"REDIS_{letter}_HOST") or None
        port = os.environ.get(f"REDIS_{letter}_PORT") or None
        password = os.environ.get(f"REDIS_{letter}_PASSWORD") or None
        tls_default = False
        source = "env" if host else "unconfigured"
        broker_host = None
        derived_host = None

    host_override = os.environ.get(f"REDIS_{letter}_HOST_OVERRIDE") or None
    if host_override:
        log.info("Cluster %s: REDIS_%s_HOST_OVERRIDE set, using '%s' instead of '%s'",
                 letter, letter, host_override, host)
        host = host_override
        source = f"{source}+override"

    tls_override = os.environ.get(f"REDIS_{letter}_TLS")
    tls = _bool(tls_override) if tls_override else tls_default
    return {
        "host": host,
        "port": port,
        "password": password,
        "tls": tls,
        "source": source,
        "broker_host": broker_host,
        "derived_host": derived_host,
    }


def check_redis(name: str, host: str | None, port: str | None, password: str | None,
                crdt_probe: bool = False, tls: bool = False,
                source: str = "env",
                broker_host: str | None = None,
                derived_host: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "cluster": name, "host": host, "port": port, "tls": tls, "source": source,
    }
    if broker_host and broker_host != host:
        result["broker_host"] = broker_host
    if derived_host and derived_host != broker_host:
        result["derived_host"] = derived_host
    if not host:
        result.update(
            status="skipped",
            error=(f"Neither VCAP_SERVICES[REDIS_{name}_SERVICE_NAME] "
                   f"nor REDIS_{name}_HOST is configured"),
        )
        log.warning("Cluster %s skipped: no binding and no env fallback", name)
        return result

    result["resolved_ip"] = _resolve(host)
    try:
        client = _build_client(host, port, password, tls=tls)
        result["ping"] = client.ping()
        key = f"tas-conn-check:{name}"
        client.set(key, "ok", ex=60)
        result["set"] = "OK"
        result["get"] = client.get(key)
        if crdt_probe:
            counter = f"tas-conn-check:{name}:counter"
            result["incr"] = client.incr(counter)
            client.expire(counter, 300)
        result["status"] = "success"
        log.info("Cluster %s OK: %s", name, result)
    except Exception as exc:  # noqa: BLE001 - report any failure verbatim
        result["status"] = "failure"
        result["error"] = f"{type(exc).__name__}: {exc}"
        log.error("Cluster %s FAILED: %s", name, exc)
    return result


def _cluster_a() -> dict[str, Any]:
    cfg = _resolve_cluster("A")
    return check_redis("A", cfg["host"], cfg["port"], cfg["password"],
                       tls=cfg["tls"], source=cfg["source"],
                       broker_host=cfg.get("broker_host"),
                       derived_host=cfg.get("derived_host"))


def _check_aa_databases() -> list[dict[str, Any]]:
    """Run the connectivity + CRDT probe on every aa-* binding discovered
    in VCAP_SERVICES. Each entry includes the service-instance name as the
    `cluster` field so the response stays self-describing.
    """
    results: list[dict[str, Any]] = []
    for binding in _discover_aa_bindings():
        cfg = _resolve_binding(binding, f"AA[{binding.get('name')}]")
        result = check_redis(
            cfg["service_name"],
            cfg["host"], cfg["port"], cfg["password"],
            crdt_probe=True, tls=cfg["tls"], source=cfg["source"],
            broker_host=cfg.get("broker_host"),
            derived_host=cfg.get("derived_host"),
        )
        results.append(result)
    return results


def _cluster_b() -> dict[str, Any]:
    """Return cluster B status. If any aa-* service is bound, treat them as
    Active/Active endpoints and aggregate; otherwise fall back to the legacy
    single-DB resolution via REDIS_B_SERVICE_NAME / REDIS_B_HOST.
    """
    aa = _check_aa_databases()
    if aa:
        overall = "success" if all(d.get("status") == "success" for d in aa) else "failure"
        return {
            "cluster": "B",
            "mode": "active-active",
            "discovery": f"vcap:{AA_PREFIX}*",
            "count": len(aa),
            "status": overall,
            "databases": aa,
        }
    cfg = _resolve_cluster("B")
    return check_redis("B", cfg["host"], cfg["port"], cfg["password"],
                       crdt_probe=True, tls=cfg["tls"], source=cfg["source"],
                       broker_host=cfg.get("broker_host"),
                       derived_host=cfg.get("derived_host"))


SCAN_DEFAULT_LIMIT = 200
SCAN_HARD_LIMIT = 5000


def _value_to_string(client: redis.Redis, key: str) -> tuple[str, str]:
    """Return (type_name, stringified_value) for a Redis key, covering all
    common datatypes. Each fetch is bounded so a single huge collection
    cannot stall the scan.
    """
    try:
        kind = client.type(key)
    except Exception as exc:  # noqa: BLE001
        return "unknown", f"<TYPE error: {type(exc).__name__}: {exc}>"
    try:
        if kind == "string":
            return kind, str(client.get(key))
        if kind == "list":
            return kind, str(client.lrange(key, 0, 999))
        if kind == "hash":
            return kind, str(client.hgetall(key))
        if kind == "set":
            return kind, str(sorted(list(client.sscan_iter(key, count=1000))))
        if kind == "zset":
            return kind, str(client.zrange(key, 0, 999, withscores=True))
        if kind == "stream":
            return kind, str(client.xrange(key, count=100))
        if kind == "ReJSON-RL" or kind == "json":
            return kind, str(client.execute_command("JSON.GET", key))
        return kind, str(client.execute_command("DUMP", key))
    except Exception as exc:  # noqa: BLE001
        return kind, f"<read error: {type(exc).__name__}: {exc}>"


def _env_snapshot() -> dict[str, Any]:
    """Return a JSON-serializable snapshot of `os.environ` with structured
    fields (VCAP_SERVICES / VCAP_APPLICATION) parsed back into objects so
    the dump stays readable instead of containing escaped JSON strings.
    Keys are sorted for stable output across calls.
    """
    snapshot: dict[str, Any] = {}
    for key in sorted(os.environ.keys()):
        value = os.environ[key]
        if key in ("VCAP_SERVICES", "VCAP_APPLICATION") and value:
            try:
                snapshot[key] = json.loads(value)
                continue
            except json.JSONDecodeError:
                pass
        snapshot[key] = value
    return snapshot


def _env_dump_block() -> str:
    """Pretty JSON dump of the runtime environment, ready to append to a
    <pre> page. Includes a section header so it visually separates from the
    scan output above it.
    """
    payload = json.dumps(_env_snapshot(), indent=2, sort_keys=False, default=str)
    return ("\n\n# ===========================================================\n"
            "# Environment variables\n"
            "# ===========================================================\n"
            f"{payload}")


def _scan_response(content_lines: list[str], status: int = 200) -> Response:
    """Wrap pre-formatted scan lines + env dump into the final HTML response."""
    full = "\n".join(content_lines) + _env_dump_block()
    body = "<pre>" + _html.escape(full) + "</pre>"
    return Response(body, mimetype="text/html", status=status)


def _render_scan(cfg: dict[str, Any], label: str, *,
                 unconfigured_msg: str | None = None) -> Response:
    """Render the SCAN output for any resolved binding into a <pre> block,
    followed by a dump of the runtime environment variables (pretty JSON)."""
    host = cfg.get("host")
    if not host:
        msg = unconfigured_msg or f"{label}: not configured"
        return _scan_response([msg])

    try:
        limit = max(1, min(SCAN_HARD_LIMIT, int(request.args.get("limit", SCAN_DEFAULT_LIMIT))))
    except ValueError:
        limit = SCAN_DEFAULT_LIMIT
    match = request.args.get("match", "*")

    lines: list[str] = [
        f"# {label} host={host} port={cfg.get('port')} "
        f"source={cfg.get('source')} match={match} limit={limit}",
        "",
    ]
    try:
        client = _build_client(host, cfg.get("port"), cfg.get("password"), tls=cfg.get("tls", False))
        client.ping()
        seen = 0
        for key in client.scan_iter(match=match, count=200):
            kind, value = _value_to_string(client, key)
            lines.append(f"[{kind}] {key} = {value}")
            seen += 1
            if seen >= limit:
                lines.append(f"# stopped at limit={limit} (use ?limit=N up to {SCAN_HARD_LIMIT})")
                break
        if seen == 0:
            lines.append("# no keys matched")
        else:
            lines.append("")
            lines.append(f"# {seen} key(s) listed")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"# ERROR: {type(exc).__name__}: {exc}")

    return _scan_response(lines)


def _scan_cluster(letter: str) -> Response:
    """Scan keys on cluster <letter> and render `key = value` in a <pre>."""
    cfg = _resolve_cluster(letter)
    unconfigured = (f"cluster {letter}: not configured "
                    f"(neither VCAP_SERVICES[REDIS_{letter}_SERVICE_NAME] "
                    f"nor REDIS_{letter}_HOST is set)")
    return _render_scan(cfg, f"cluster={letter}", unconfigured_msg=unconfigured)


def _scan_aa(name: str) -> Response:
    """Scan keys on the aa-* service whose instance name is `name`."""
    if not name.startswith(AA_PREFIX):
        return _scan_response(
            [f"aa scan: instance name '{name}' does not start with '{AA_PREFIX}'"],
            status=400,
        )
    binding = _vcap_binding(name)
    if not binding:
        return _scan_response(
            [f"aa scan: no VCAP binding found for '{name}'"],
            status=404,
        )
    cfg = _resolve_binding(binding, f"AA[{name}]")
    return _render_scan(cfg, f"aa={name}")


@app.route("/")
def index():
    aa_names = [b.get("name") for b in _discover_aa_bindings()]
    return jsonify({
        "app": "tas-redis-connectivity-check",
        "endpoints": [
            "/health", "/check", "/check/a", "/check/b", "/check/aa",
            "/scan/a", "/scan/b", "/scan/aa/<name>",
            "/bench (UI)", "/bench/run (POST)",
        ],
        "active_active": {
            "discovery": f"VCAP_SERVICES instance names starting with '{AA_PREFIX}'",
            "discovered": aa_names,
        },
        "scan_query_args": {"match": "glob pattern (default '*')",
                            "limit": f"int 1..{SCAN_HARD_LIMIT} (default {SCAN_DEFAULT_LIMIT})"},
    })


@app.route("/health")
def health():
    return jsonify({"status": "up"})


@app.route("/check/a")
def check_a():
    return jsonify(_cluster_a())


@app.route("/check/b")
def check_b():
    return jsonify(_cluster_b())


@app.route("/check/aa")
def check_aa():
    """Run the connectivity + CRDT probe on every aa-* service binding."""
    aa = _check_aa_databases()
    overall = "success" if aa and all(d.get("status") == "success" for d in aa) else (
        "skipped" if not aa else "failure"
    )
    return jsonify({
        "mode": "active-active",
        "discovery": f"vcap:{AA_PREFIX}*",
        "count": len(aa),
        "status": overall,
        "databases": aa,
    })


@app.route("/check")
def check_all():
    a = _cluster_a()
    b = _cluster_b()
    overall = "success" if a.get("status") == "success" and b.get("status") == "success" else "failure"
    return jsonify({"overall": overall, "cluster_a": a, "cluster_b": b})


@app.route("/scan/a")
def scan_a():
    return _scan_cluster("A")


@app.route("/scan/b")
def scan_b():
    return _scan_cluster("B")


@app.route("/scan/aa/<name>")
def scan_aa(name: str):
    return _scan_aa(name)


@app.route("/bench", methods=["GET"])
def bench_page():
    cfg = _resolve_cluster("A")
    target = {
        "host": cfg.get("host"),
        "port": cfg.get("port"),
        "tls": cfg.get("tls"),
        "source": cfg.get("source"),
    }
    profiles = {key: {"label": val["label"], "args": val["args"]}
                for key, val in bench.PROFILES.items()}
    return render_template(
        "bench.html",
        profiles=profiles,
        allowed_args=sorted(bench.ALLOWED_ARGS),
        max_test_time=bench.MAX_TEST_TIME_S,
        target=target,
    )


@app.route("/bench/run", methods=["POST"])
def bench_run():
    payload = request.get_json(silent=True) or request.form.to_dict()
    profile = (payload.get("profile") or "smoke").strip()
    custom_args = payload.get("custom_args") or ""
    overrides = payload.get("overrides") or {}
    if isinstance(overrides, str):
        try:
            overrides = json.loads(overrides)
        except json.JSONDecodeError:
            overrides = {}
    cfg = _resolve_cluster("A")
    if not cfg.get("host"):
        return jsonify({"status": "error",
                        "error": "Cluster A is not bound; cannot run benchmark"}), 400
    try:
        result = bench.run_benchmark(
            target={"host": cfg["host"], "port": cfg["port"],
                    "password": cfg.get("password"), "tls": cfg.get("tls")},
            profile=profile,
            overrides=overrides if isinstance(overrides, dict) else {},
            custom_args=custom_args,
        )
    except bench.BenchError as exc:
        return jsonify({"status": "error", "error": str(exc)}), 400
    result["target"] = {"host": cfg["host"], "port": cfg["port"],
                        "tls": cfg.get("tls"), "source": cfg.get("source")}
    result["profile"] = profile
    return jsonify(result)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port)

# Redis Connectivity Check on VMware Tanzu Application Service

A minimal Python/Flask probe that validates network reachability and
read/write capability against two Redis Enterprise clusters from inside a
**VMware Tanzu Application Service for VMs (TAS) 6.0.10** foundation:

| Cluster | Type                                   | Probes performed              |
| ------- | -------------------------------------- | ----------------------------- |
| A       | Standard Redis Enterprise database     | `PING`, `SET`/`GET`           |
| B       | Active/Active (CRDB) Redis Enterprise  | `PING`, `SET`/`GET`, `INCR`*  |

\* `INCR` exercises a CRDT counter on the Active/Active database.

The probe is exposed as an HTTP service so a single `cf push` lets you
verify connectivity from a Diego cell with `curl https://<route>/check`.

---

## Repository contents

```
.
├── .cfignore             # Excludes .env, tests, Dockerfile, etc. from `cf push`
├── .env                  # Local-dev credentials (DO NOT COMMIT)
├── Dockerfile            # Ubuntu-based dev/deploy tooling container
├── README.md             # This file
├── app.py                # Flask connectivity probe
├── deploy.sh             # Idempotent cf api/auth/target/push driver
├── manifest.yml          # TAS app manifest
├── requirements.txt      # Runtime Python deps (read by python_buildpack)
├── requirements-dev.txt  # Adds pytest on top of runtime deps
└── tests/test_app.py     # pytest suite (mocks redis.Redis)
```

> **Security**: `.env` carries real credentials. Add it to your
> `.gitignore` immediately. Secrets are NOT baked into `manifest.yml`
> nor uploaded to TAS — they are injected at runtime via `cf set-env`.

### Network topology (important)

This TAS foundation runs **outside GCP** with **no VPC peering** to the
GKE cluster hosting Redis Enterprise; the Redis A/B endpoints are reached
over the **public internet via a GCP Load Balancer**. Two consequences:

1. The Diego cells running the app must have outbound internet to the
   GCP LB IP/port. If your foundation has restrictive Application
   Security Groups (ASGs), you will need to open egress (see §6).
2. TLS will eventually be required for any traffic crossing the public
   internet. The probe ships with a per-cluster `REDIS_*_TLS` toggle so
   you can validate plaintext first (current bring-up) then flip to
   TLS once the endpoints are configured for it.

---

## 1. Build the Docker tooling image

From the repository root on your macOS host:

```bash
docker build -t tas-redis-check:dev .
```

The image installs Python 3, `cf` CLI v8, `redis-tools` (for `redis-cli`),
plus `dig`, `nc`, `traceroute`, `openssl`, etc. for manual diagnostics.

---

## 2. Run the container

Mount the project and the `.env` file in:

```bash
docker run --rm -it \
  --name tas-redis-check \
  -v "$PWD":/workspace \
  --env-file .env \
  -p 8080:8080 \
  tas-redis-check:dev
```

Inside the container you have:

```bash
cf --version          # cf version 8.x.x
redis-cli --version   # redis-cli 7.x
python --version      # Python 3.12.x
```

### Quick local smoke test (inside the container)

```bash
# Probe directly against your reachable Redis (A or B):
redis-cli -h "$REDIS_A_HOST" -p "$REDIS_A_PORT" -a "$REDIS_A_PASSWORD" ping
redis-cli -h "$REDIS_B_HOST" -p "$REDIS_B_PORT" -a "$REDIS_B_PASSWORD" ping

# When TLS is on, append --tls (and --insecure during bring-up):
redis-cli -h "$REDIS_A_HOST" -p "$REDIS_A_PORT" -a "$REDIS_A_PASSWORD" --tls --insecure ping

# Run the Flask app locally:
python app.py
# in another shell:
curl -s localhost:8080/check | jq
```

### Run the unit tests

```bash
pytest -q
```

The suite mocks `redis.Redis` so it works with no Redis reachable. It
asserts the JSON shape of every endpoint plus failure-path behaviour.

---

## 3. Deploy to TAS with `deploy.sh`

`deploy.sh` is idempotent — re-run it any time after editing `.env`:

```bash
./deploy.sh
```

What it does, in order:

1. `cf api $TAS_API_URL --skip-ssl-validation` (lab foundation)
2. `cf auth $TAS_USER $TAS_PASS`
3. Ensure org `$TAS_ORG` exists (creates it if missing)
4. Ensure space `$TAS_SPACE` exists in that org (creates it if missing)
5. Resolve the apps domain — uses `$TAS_DOMAIN` if set, otherwise
   auto-discovers the first shared domain from `cf domains`
6. `cf push redis-connectivity-check -f manifest.yml --no-start -d <domain>`
7. `cf set-env` for `REDIS_{A,B}_{HOST,PORT,PASSWORD,TLS}` so secrets
   never enter the droplet or `manifest.yml`
8. `cf start redis-connectivity-check`
9. Print the route and the validation `curl` command

> Org/space creation requires either OrgManager or Admin privileges on
> the foundation. `admin` (the user provided) has both. Domain creation
> is **not** attempted by the script — if `$TAS_DOMAIN` is set but does
> not exist on the foundation, the script aborts with guidance.

### Verify after `deploy.sh`

```bash
ROUTE=$(cf app redis-connectivity-check | awk '/^routes:/ {print $2}')
curl -sk "https://${ROUTE}/health"   # {"status":"up"}
curl -sk "https://${ROUTE}/check"    # full A + B probe report
cf logs redis-connectivity-check --recent
```

A successful payload looks like:

```json
{
  "overall": "success",
  "cluster_a": {"cluster":"A","status":"success","tls":false,"ping":true,"set":"OK","get":"ok"},
  "cluster_b": {"cluster":"B","status":"success","tls":false,"ping":true,"set":"OK","get":"ok","incr":1}
}
```

### Switching to TLS

Once the Redis Enterprise endpoints are TLS-enabled:

```bash
sed -i.bak 's/^REDIS_A_TLS=.*/REDIS_A_TLS=true/' .env
sed -i.bak 's/^REDIS_B_TLS=.*/REDIS_B_TLS=true/' .env
./deploy.sh    # re-applies env and restarts the app
```

The client uses `ssl_cert_reqs="none"` during bring-up; tighten that by
mounting the Redis Enterprise CA bundle and adding `ssl_ca_certs=...` in
`app._build_client`.

---

## 4. Execution plan (laptop → TAS)

| #  | Step                                                           | Where        |
| -- | -------------------------------------------------------------- | ------------ |
| 1  | Fill in `REDIS_A_*` / `REDIS_B_*` in `.env` (TLS off for now)  | macOS host   |
| 2  | `docker build -t tas-redis-check:dev .`                        | macOS host   |
| 3  | `docker run --rm -it --env-file .env -v "$PWD":/workspace -p 8080:8080 tas-redis-check:dev` | macOS host |
| 4  | `pytest -q` — green-light the probe logic                      | Container    |
| 5  | `redis-cli -h $REDIS_A_HOST … ping` against A and B            | Container    |
| 6  | `python app.py` + `curl localhost:8080/check`                  | Container    |
| 7  | `./deploy.sh` — auth, org/space, push, env, start              | Container    |
| 8  | `curl -sk https://<route>/check` from your laptop              | macOS host   |
| 9  | Flip `REDIS_*_TLS=true` in `.env`, re-run `./deploy.sh`        | Container    |
| 10 | Inspect `cf logs redis-connectivity-check --recent` on failure | Container    |

### Triage matrix

- Step 5 fails from container, step 6 fails too → the dev container
  cannot reach the GCP LB. Confirm with `nc -vz $REDIS_A_HOST $REDIS_A_PORT`.
- Step 6 succeeds but step 8 times out → Diego cells lack egress to the
  GCP LB. The foundation's running ASGs need to allow it:

  ```bash
  cat > redis-egress.json <<EOF
  [
    {"protocol":"tcp","destination":"<REDIS_A_HOST>","ports":"<REDIS_A_PORT>"},
    {"protocol":"tcp","destination":"<REDIS_B_HOST>","ports":"<REDIS_B_PORT>"}
  ]
  EOF
  cf create-security-group redis-egress redis-egress.json
  cf bind-security-group   redis-egress france-travail --space space --lifecycle running
  cf restart redis-connectivity-check
  ```

- TLS handshake fails after step 9 → endpoints either aren't yet
  TLS-enabled, or are listening on a different port than the plaintext
  one. Re-confirm port and use `openssl s_client -connect host:port` for
  isolation.

---

## 5. Decisions confirmed (recorded for future maintainers)

| # | Topic | Decision |
| - | ----- | -------- |
| 1 | Language | Python 3.12 + Flask + gunicorn on `python_buildpack` |
| 2 | Redis endpoints | IP:port initially, FQDN later; GCP Load Balancer in front, public-internet reachable |
| 3 | TLS | Per-cluster `REDIS_*_TLS` toggle; bring-up runs plaintext, then flipped to TLS |
| 4 | Org / Space | `france-travail` / `space`; `deploy.sh` creates them if missing |
| 5 | Apps domain | Auto-discovered from `cf domains` if `TAS_DOMAIN` is empty |
| 6 | GCP networking | No VPC peering — TAS reaches Redis over public internet via GCP LB; ASGs may need adjustment |
| 7 | A/A depth | Single-region `INCR` probe on cluster B |
| 8 | Service binding | Plain `cf set-env` (simplest); no user-provided service / `VCAP_SERVICES` |
| 9 | Ops Manager | Treated as foundation context only — not exercised by the probe |

---

## 6. Open items still worth confirming when you have time

1. **Active/Active CRDB regional endpoints** — once you start adding the
   FQDN-based endpoints, do you want one app instance per region, or
   one app talking to a single region? Today we deploy one instance.
2. **Egress restriction** — does the foundation enforce a default-deny
   running ASG? If yes, the §4 ASG snippet will be required *before*
   step 8 succeeds.
3. **TLS CA validation** — when you flip TLS on, is the GCP LB
   presenting a public CA cert (Let's Encrypt / Google Trust Services),
   or the Redis Enterprise self-signed CA? The latter requires mounting
   a CA bundle and tightening `ssl_cert_reqs`.
4. **Route hostname** — `deploy.sh` lets `cf push` choose the default
   hostname (`<APP_NAME>.<TAS_DOMAIN>`). Speak up if you want a
   specific route, e.g. `redis-check-france-travail.<domain>`.

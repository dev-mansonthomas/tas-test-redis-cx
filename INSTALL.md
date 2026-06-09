# tas-redis-cx — installation guide

This package contains a VMware Tanzu Application Service app that
validates connectivity (and measures throughput via memtier_benchmark)
against one or more bound Redis Enterprise databases.

No Docker, no checkout, no build step is needed. Everything required
is already inside this archive.

## Prerequisites

- `cf` CLI v7+ installed (`cf --version`)
- A TAS foundation you can `cf login` to
- An org / space targeted (`cf target -o <org> -s <space>`)
- At least one Redis Enterprise service instance you can bind to. By
  convention the app expects an instance named `small` (override via
  `REDIS_A_SERVICE_NAME`).

## Five-command deployment

```bash
# 1. Extract the package
tar xzf tas-redis-cx-<version>.tar.gz
cd tas-redis-cx-<version>

# 2. Log in to your TAS API endpoint
cf login -a https://api.sys.<your-foundation> --skip-ssl-validation

# 3. Target the right org and space
cf target -o <your-org> -s <your-space>

# 4. (If not already done) Create the Redis service instance
cf create-service <redis-broker> <plan> small

# 5. Push the app (manifest.yml binds the 'small' service automatically)
cf push
```

When `cf push` returns, browse to the route printed in the output
(typically `https://redis-connectivity-check.apps.<your-domain>`).

## Endpoints

| URL | Purpose |
|---|---|
| `/`            | JSON index of all endpoints |
| `/health`      | Liveness probe |
| `/check/a`     | PING + SET + GET on the bound Redis instance |
| `/check/aa`    | Same, on every `aa-*` Active/Active binding (CRDT INCR probe) |
| `/scan/a`      | Show keys / values currently in the bound DB |
| `/bench`       | UI to run memtier_benchmark (Smoke / Light / Medium / Heavy / Custom) |
| `/bench/run`   | POST JSON endpoint behind the UI |

## Binding additional Active/Active databases

```bash
cf create-service <redis-broker> <aa-plan> aa-eu-west-1
cf bind-service tas-redis-connectivity-check aa-eu-west-1
cf restage tas-redis-connectivity-check     # re-injects VCAP_SERVICES
```

Any service instance whose name starts with `aa-` is auto-discovered.

## Configuration (manifest.yml)

The shipped manifest already sets everything you should normally need:

- `memory: 256M`, `disk_quota: 512M`
- `buildpacks:` apt-buildpack (installs libevent for memtier) then
  the python_buildpack (Flask + gunicorn)
- `services: [ small ]` — bound by default

To target a different service instance, edit `manifest.yml`:

```yaml
env:
  REDIS_A_SERVICE_NAME: <your-instance-name>
  REDIS_A_TLS: "true"      # set to match the database TLS setting
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `cf push` complains about `apt-buildpack` not being available | Ask your platform team to enable the community apt-buildpack, or pre-stage it as a system buildpack. |
| `/check/a` returns `WRONG_VERSION_NUMBER` or `Connection reset` | TLS mismatch — toggle `REDIS_A_TLS` in `manifest.yml` and `cf push` again. |
| `/bench` returns "memtier binary not vendored" | The `bin/memtier_benchmark` ELF is missing or non-executable in the tarball — re-download the official package. |
| App OOM-killed during a Heavy benchmark | Increase `memory:` in `manifest.yml` (e.g. 512M) and `cf push` again. |

## Support

Open an issue at https://github.com/dev-mansonthomas/tas-test-redis-cx
with the output of `cf logs tas-redis-connectivity-check --recent` and
the JSON body returned by `/check/a` (passwords are masked).

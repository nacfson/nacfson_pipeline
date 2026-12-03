# Blog analytics DuckDB layer

This directory replaces the PostgreSQL serving layer draft with a DuckDB-first batch analytics store fed from Loki (`blog.analytics` v1 events) and queried by Grafana via the third-party `motherduck-duckdb-datasource` plugin. The `$0` single-VM footprint stays unchanged, with no new VM, no S3 credentials, and no scheduler in this slice.

DEPLOY REQUIRES NINUX'S EXPLICIT OK.

Per [Constitution Amendment 2.4.0](../../.specify/memory/constitution.md#L59), [views.sql](./views.sql), [refresh.py](./refresh.py), [mock_loki.py](../../tests/analytics/mock_loki.py), [duckdb.yml](../../grafana/provisioning/datasources/duckdb.yml), and the SQL embedded in [blog-analytics.json](../../grafana/dashboards/blog-analytics.json) contain zero comments and zero Python docstrings. Explanations live in this document and in [duckdb-grafana.md](../../docs/validation/duckdb-grafana.md).

## Pinned components

| Component | Version / Source | Notes |
| --- | --- | --- |
| Python runtime + `duckdb` | `duckdb==2.0.1` (PyPI) | Batch writer; sets `storage_compatibility_version` to `v1.5.0`. |
| Python YAML parser | `pyyaml==6.0.3` (PyPI) | Used by offline validation tests. |
| DuckDB `loki` extension | `v2.0.0` (`community`) | Pre-installed at build/provisioning time via `INSTALL loki FROM community;` (`prochac/duckdb-loki`). |
| Grafana DuckDB plugin | `v0.4.6` (`motherduckdb/grafana-duckdb-datasource`) | Plugin ID `motherduck-duckdb-datasource`; `motherduck-duckdb-datasource-0.4.6.zip` SHA256 `3464c8ee0a60eb49bdbd778caf103112dd710a234aa26e429faf813f449a8a57`. |
| Grafana OSS (tested locally) | `v12.0.0` (`linux-amd64`) | Requires glibc Linux host; unsigned plugin loading must be enabled. |

## Install dependencies

Create a virtual environment, install the pinned Python packages, and pre-install the DuckDB `loki` extension during image build or VM provisioning rather than downloading unpinned community extensions at query time:

```bash
uv venv .venv
uv pip install --python .venv/bin/python duckdb==2.0.1 pyyaml==6.0.3
.venv/bin/python -c "import duckdb; c = duckdb.connect(':memory:'); c.execute('INSTALL loki FROM community; LOAD loki;')"
```

Verify the SHA256 digest of `motherduck-duckdb-datasource-0.4.6.zip` before extracting it into your Grafana plugins directory and allowing Grafana to load it:

```bash
echo "3464c8ee0a60eb49bdbd778caf103112dd710a234aa26e429faf813f449a8a57  motherduck-duckdb-datasource-0.4.6.zip" | sha256sum -c -
```

```ini
[plugins]
allow_loading_unsigned_plugins = motherduck-duckdb-datasource
```

Equivalently, set `GF_PLUGINS_ALLOW_LOADING_UNSIGNED_PLUGINS=motherduck-duckdb-datasource` in the Grafana server environment.

## How `views.sql` and `refresh.py` work

### Live SQL views over Loki (`views.sql`)

[views.sql](./views.sql) defines two views on top of the `loki` extension:

1. Loads `loki` and registers the `loki` Secret Manager entry using `PROVIDER env`, which reads `LOKI_ADDR`, `LOKI_ORG_ID` (`proj`), and optional `LOKI_BEARER_TOKEN`, `LOKI_USERNAME`, and `LOKI_PASSWORD`.
2. Creates `blog_analytics_events`, calling `loki_scan` with `"limit" := 2000` and `direction := 'backward'` (matching `max_entries_limit_per_query: 2000` in `infra/oci/ansible/roles/loki/templates/loki.yaml.j2`, and retaining today's newest events when trailing 24h volume exceeds `2000`) against `{topic="logs.proj.valid", k8s_namespace_name="proj-blog", k8s_container_name="blog-web", stream_kind="structured"} |= "blog.analytics"` over the trailing 24 hours (`start := -INTERVAL 24 HOUR`, matching `max_query_length: 24h`).
3. Extracts dotted contract keys with `json_extract_string(line, '$."..."')` guarded by `json_valid(line)`, resolves `event_time` in `time` -> `_time` -> `loki_timestamp` UTC order, validates `visitor.id` (`^[0-9a-f]{32}$`) and `home`/`post` field invariants, and deduplicates Fluent Bit or Vector delivery replays via `QUALIFY ROW_NUMBER() OVER (PARTITION BY analytics_day, event_id ORDER BY event_time ASC, loki_timestamp ASC) = 1`.
4. Creates `blog_analytics_daily_live`, filtering to the current UTC day (`analytics_day = CAST(CURRENT_TIMESTAMP AT TIME ZONE 'UTC' AS DATE)`) so partial-day yesterday rows are never emitted, and aggregating `views` (`COUNT(DISTINCT event_id)`) and `unique_visitors` (`COUNT(DISTINCT visitor_id)`) across all five non-overlapping grains (`site`, `home`, `all_posts`, `topic`, `post`) via `GROUP BY GROUPING SETS (...)`.

### Batch materialization (`refresh.py`)

[refresh.py](./refresh.py) queries Loki via DuckDB in bounded 12-hour windows per UTC day (plus an optional post-midnight `--spillover-minutes` window, default `60`, chunked in 12-hour increments to stay under Loki's `24h` query-length limit) and updates `blog_analytics_daily` inside a local `.duckdb` file.

Run against the offline fixture (which lazily loads the HTTP mock server from [mock_loki.py](../../tests/analytics/mock_loki.py) and binds `endpoint` and `tenant` directly without reading ambient `LOKI_BEARER_TOKEN`, `LOKI_USERNAME`, or `LOKI_PASSWORD` environment variables):

```bash
.venv/bin/python analytics/duckdb/refresh.py \
  --fixture tests/analytics/fixtures/blog_analytics_sample.jsonl \
  --db .tools/grafana-e2e/analytics.duckdb \
  --print-summary
```

Run against a live HTTP Loki endpoint (which binds explicit `PROVIDER config` secret options without mutating `os.environ`):

```bash
LOKI_ADDR="http://127.0.0.1:3100" LOKI_ORG_ID="proj" \
  .venv/bin/python analytics/duckdb/refresh.py \
  --db /var/lib/blog-analytics/analytics.duckdb \
  --day 2026-11-25 \
  --print-summary
```

Run against an mTLS-authenticated Loki endpoint such as OCI `A1-2` (`client_auth_type: RequireAndVerifyClientCert`) using [`mtls_forwarder.py`](./mtls_forwarder.py), or initialize an empty schema-compatible `.duckdb` file before the first refresh:

```bash
.venv/bin/python analytics/duckdb/refresh.py \
  --init-empty \
  --db /var/lib/blog-analytics/analytics.duckdb

.venv/bin/python analytics/duckdb/refresh.py \
  --loki-url https://10.200.0.12:3100 \
  --loki-tenant proj \
  --loki-ca /etc/grafana/tls/ca.crt \
  --loki-cert /etc/grafana/tls/grafana-a1-1.crt \
  --loki-key /etc/grafana/tls/grafana-a1-1.key \
  --db /var/lib/blog-analytics/analytics.duckdb \
  --print-summary
```

Environment equivalents (`LOKI_ADDR`, `LOKI_ORG_ID`, `LOKI_CA_FILE`, `LOKI_CERT_FILE`, `LOKI_KEY_FILE`) are also accepted when CLI flags are omitted. Because [`mtls_forwarder.py`](./mtls_forwarder.py) binds strictly to `127.0.0.1:0`, enforces a per-run bearer token (`Authorization: Bearer ...` stripped before upstream forwarding), rejects non-`GET` methods (`405`), and allows only Loki read endpoints (`/ready`, `/loki/api/v1/query_range`, `/loki/api/v1/query`, `/loki/api/v1/labels`, `/loki/api/v1/series`), `prochac/duckdb-loki` `v2.0.0` queries mTLS Loki cleanly with zero plaintext secrets or persistent sockets.

OCI `A1-1` deployment is packaged in [`infra/oci/ansible/roles/grafana/`](../../infra/oci/ansible/roles/grafana/tasks/main.yml), which provisions Grafana (`docker.io/grafana/grafana:12.0.0-ubuntu`), installs the verified DuckDB datasource plugin, provisions `Loki (proj)` / `Loki (quarantine)` / `Loki (ops)` alongside [`duckdb.yml`](../../grafana/provisioning/datasources/duckdb.yml) and [`blog-analytics.json`](../../grafana/dashboards/blog-analytics.json), initializes `/var/lib/blog-analytics/analytics.duckdb`, and runs `blog-analytics-refresh.timer` every `15min` under a hardened systemd unit (`MemoryMax=256M`, `InaccessiblePaths=/etc/grafana/admin-password`).

Key behaviors of `refresh.py`:

* **Adaptive window splitting and fail-loud truncation guard.** Default `--limit` is `2000` to match OCI Loki's `max_entries_limit_per_query: 2000`. If any window returns `>= limit` raw rows, `refresh.py` splits that window in half recursively down to `1 ms`; if a `<= 1 ms` window still hits `limit`, it aborts with `RuntimeError` before modifying the database so truncated counts are never persisted.
* **End-to-end exclusive lock, symlink rejection, and private staging.** `refresh.py` opens the `.lock` file with `O_NOFOLLOW` (`0600`), rejects symlinked `--db` or `.wal` targets, stages all writes and streaming `ATTACH ... (READ_ONLY)` compactions inside a private `0700` `TemporaryDirectory` on the target filesystem, and holds `fcntl.flock` across both Loki reads and atomic writes. When Loki returns zero rows for every requested day without `--allow-empty-overwrite`, any existing healthy database within `--max-bytes` is left untouched (preserving `mtime` and inode).
* **Idempotent per UTC day.** Each refreshed day runs inside a transaction (`DELETE FROM blog_analytics_daily WHERE analytics_day = ?` followed by `INSERT`) so repeated runs converge on identical counts, and `CHECKPOINT` + close asserts no `.wal` file remains.
* **Five dashboard panels without cross-day summing.** `visitor.id` rotates daily in `blog-web` memory, so [blog-analytics.json](../../grafana/dashboards/blog-analytics.json) queries `blog_analytics_daily` by exact `rollup_grain` and never computes `SUM(unique_visitors)`. Panel 2 (`Top Posts`) joins against a UTC `generate_series` date spine so `avg_daily_uniques` averages across all UTC days in the selected range (counting zero-view days as `0`).

## Grafana plugin caveats

1. **Third-party unsigned plugin with SHA256 verification and SQL lockdown.** `motherduckdb/grafana-duckdb-datasource` (`v0.4.6`) is not in Grafana's signed catalog, so Grafana requires `allow_loading_unsigned_plugins = motherduck-duckdb-datasource` and operators must verify `motherduck-duckdb-datasource-0.4.6.zip` against SHA256 `3464c8ee0a60eb49bdbd778caf103112dd710a234aa26e429faf813f449a8a57`. Because [duckdb.yml](../../grafana/provisioning/datasources/duckdb.yml) also serves ad-hoc Grafana Explore SQL, `jsonData.initSql` sets `SET enable_external_access = false; SET lock_configuration = true;` so `read_text`/`read_csv`/`glob`, external `ATTACH`, and configuration unlocks are rejected for all Grafana Viewer and Editor queries.
2. **File-based single-writer lock.** DuckDB rejects concurrent read-write opens and cannot share a writable file with a read-only process across separate OS processes without lock conflicts. Grafana opens the database with `readOnly: true` in [duckdb.yml](../../grafana/provisioning/datasources/duckdb.yml), and `refresh.py` never writes to the target file in place. Instead, `refresh.py` holds an exclusive `fcntl.flock` lock across read and write, copies the target file into a private `0700` staging directory, writes updates, runs `CHECKPOINT`, verifies no `.wal` survives close, bumps `mtime` if unchanged, unlinks any stale target `.wal`, and atomically replaces the target file via `os.replace`. The plugin's `FileWatcher` detects the newer `mtime` on the next query and reopens the database.
3. **Storage format compatibility (`2.0.1` writer vs. `1.5.x` plugin reader).** Python `duckdb==2.0.1` writes storage version 69 by default, whereas `motherduck-duckdb-datasource` `v0.4.6` embeds `duckdb-go/v2` `v2.10506.0` (storage versions 64 through 68). `refresh.py` pins `storage_compatibility_version = 'v1.5.0'` when writing the `.duckdb` file so Grafana can read it.
4. **glibc Linux requirement.** Upstream plugin releases link against glibc and fail on Alpine (`musl`) containers. Deploy on Debian or Ubuntu hosts/images.
5. **Grafana 12.4+ `homeDirectory` requirement.** Newer Grafana releases stop forwarding `GF_PATHS_DATA` to plugin subprocesses, so [duckdb.yml](../../grafana/provisioning/datasources/duckdb.yml) sets `jsonData.homeDirectory: "${BLOG_ANALYTICS_DUCKDB_HOME}"` explicitly.
6. **Binary `format` enum in dashboard queries.** `grafana-plugin-sdk-go` `v0.274.0` defines `sqlutil.Query.Format` as an unsigned integer (`0` for timeseries, `1` for table) with no string unmarshaler, so [blog-analytics.json](../../grafana/dashboards/blog-analytics.json) uses integer `"format": 0` and `"format": 1`.
7. **Pre-deploy operator prerequisites (`DEPLOY REQUIRES NINUX'S EXPLICIT OK.`).** `mtls_forwarder.py` and [`infra/oci/ansible/roles/grafana/`](../../infra/oci/ansible/roles/grafana/tasks/main.yml) resolve the Loki mTLS transport and Ansible role wiring. Before live rollout to `a1-1`, the operator still must:
   - Ensure `/etc/grafana/admin-password` exists on `a1-1` with mode `0400` and owner `472:472` (enforced by fail-loud precheck and `[Unit] AssertPathExists`).
   - Apply `infra/oci/terraform/network.tf` (allowing `10.200.0.11/32` -> TCP `3100`) if not yet applied in OCI VCN.
   - Enroll any operator WireGuard peer public key via `python3 scripts/ops/wg-sync.py operator enroll` so `10.201.1.0/28` can reach `10.200.0.11:3000`.
   - Amend `nacfson_blog/docs/analytics-contract.md` in the `nacfson_blog` repository to reflect the `256 MiB` DuckDB storage-threshold retention cap below.

## File-size retention policy

`refresh.py` enforces a default `--max-bytes` cap of `268435456` bytes (`256 MiB`, validated strictly `> 0`) on the output DuckDB file. Because repeated writes inside DuckDB can leave free blocks inside the `.duckdb` file rather than shrinking it on disk, whenever the staged file exceeds `--max-bytes`, `refresh.py` first runs a streaming `ATTACH ... (READ_ONLY)` lossless full-table compaction into a clean `.duckdb` file; only if the compacted file still exceeds `--max-bytes` does it drop the oldest `analytics_day` one day at a time and re-compact (retaining at least the newest compacted day) before swapping into place.

Because a storage-threshold cap replaces the 30-day retention note in `nacfson_blog/docs/analytics-contract.md`, amend that contract before production rollout alongside Ninux's explicit approval.

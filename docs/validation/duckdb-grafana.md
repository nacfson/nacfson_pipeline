# Local validation report for DuckDB blog analytics

## Branch and pinned environment

| Item | Value |
| --- | --- |
| Worktree path | `/home/nacfson/Projects/nacfson_pipeline/.worktrees/blog-analytics-duckdb` |
| Active branch | `blog-analytics-duckdb` |
| Base commit (`origin/main`) | `057aa6f` |
| Python environment | `.venv` (`CPython 3.14.9`), `duckdb==2.0.1`, `pyyaml==6.0.3` |
| DuckDB `loki` extension | `v2.0.0` (`community`, `prochac/duckdb-loki`) |
| Grafana OSS (local E2E) | `v12.0.0` (`linux-amd64`, commit `4c0e7045f97f356716755b47183b22e7f12bb4bf`) |
| Grafana DuckDB plugin | `motherduck-duckdb-datasource` `v0.4.6` (`motherduckdb/grafana-duckdb-datasource`, ZIP SHA256 `3464c8ee0a60eb49bdbd778caf103112dd710a234aa26e429faf813f449a8a57`) |

## Deliverables in this slice

* [`analytics/duckdb/views.sql`](../../analytics/duckdb/views.sql) defines comment-free `blog_analytics_events` (using `CREATE OR REPLACE SECRET loki (TYPE loki, PROVIDER env)`, `loki_scan(...)` with `"limit" := 2000` and `direction := 'backward'` so today's newest events survive high-volume 24h windows, and `json_extract_string`) and `blog_analytics_daily_live` filtered to `analytics_day = CAST(CURRENT_TIMESTAMP AT TIME ZONE 'UTC' AS DATE)` so yesterday's partial-day rollups are never emitted.
* [`analytics/duckdb/refresh.py`](../../analytics/duckdb/refresh.py) queries Loki in bounded 12-hour windows plus chunked `<= 12h` spillover windows (`DEFAULT_LIMIT = 2000`, with recursive adaptive splitting down to `1 ms` and a fail-loud truncation guard), binds explicit `PROVIDER config` secrets in live mode and direct `endpoint`/`tenant` options in `--fixture` mode without mutating `os.environ` or leaking ambient auth headers, opens `.lock` with `O_NOFOLLOW`, rejects symlinked `--db`/`.wal` targets, stages writes and streaming `ATTACH ... (READ_ONLY)` compactions inside a private `0700` directory, holds `fcntl.flock` across the full read-and-write cycle, updates `blog_analytics_daily` idempotently per day with `storage_compatibility_version = 'v1.5.0'`, verifies no `.wal` survives `CHECKPOINT` + close, skips untouched no-op empty runs, runs lossless compaction before pruning oldest days to enforce the validated `> 0` 256 MiB retention cap, and swaps the file atomically.
* [`tests/analytics/mock_loki.py`](../../tests/analytics/mock_loki.py) isolates the JSONL fixture parser and `ThreadingHTTPServer` mock Loki endpoint (supporting optional `max_entries_limit_per_query` and `max_query_length_ns` enforcement plus nanosecond RFC 3339 parsing) out of production `refresh.py`.
* [`grafana/provisioning/datasources/duckdb.yml`](../../grafana/provisioning/datasources/duckdb.yml) provisions `motherduck-duckdb-datasource` (`uid: blog-analytics-duckdb`) in read-only mode using `${...}` placeholders and `initSql: "SET enable_external_access = false; SET lock_configuration = true;"` to block arbitrary host-file/network access from ad-hoc Grafana SQL.
* [`grafana/dashboards/blog-analytics.json`](../../grafana/dashboards/blog-analytics.json) implements the five dashboard panels against `blog_analytics_daily` using integer `format` (`0` and `1`), DuckDB UTC casts, and a `generate_series` UTC date spine in Panel 2 (`Top Posts`) so `avg_daily_uniques` averages across all UTC days in the selected range.
* [`analytics/duckdb/README.md`](../../analytics/duckdb/README.md) documents installation (including SHA256 verification of `motherduck-duckdb-datasource-0.4.6.zip`), adaptive refresh behavior, Grafana plugin caveats and SQL lockdown, lossless-first 256 MiB file-size retention, and `DEPLOY REQUIRES NINUX'S EXPLICIT OK.`.
* [`tests/analytics/fixtures/blog_analytics_sample.jsonl`](../../tests/analytics/fixtures/blog_analytics_sample.jsonl) and [`tests/analytics/test_blog_analytics_duckdb.py`](../../tests/analytics/test_blog_analytics_duckdb.py) provide the offline fixture and 19-test automated suite.

## Offline refresh and idempotency verification

Commands run:

```bash
.venv/bin/python analytics/duckdb/refresh.py --fixture tests/analytics/fixtures/blog_analytics_sample.jsonl --db .tools/grafana-e2e/analytics.duckdb --print-summary
.venv/bin/python analytics/duckdb/refresh.py --fixture tests/analytics/fixtures/blog_analytics_sample.jsonl --db .tools/grafana-e2e/analytics.duckdb --print-summary
```

Observed output from run 1 and run 2:

```json
{
  "days_requested": [
    "2026-11-25",
    "2026-11-26"
  ],
  "days_refreshed": [
    "2026-11-25",
    "2026-11-26"
  ],
  "days_skipped_empty": [],
  "days_pruned": [],
  "rows_written": 13,
  "db_bytes": 798720,
  "storage_version": "v1.5.0"
}
```

Run 2 wrote the same 13 rows (`db_bytes: 1323008` before lossless compaction). Querying `blog_analytics_daily` via `duckdb==2.0.1` returned exact expected values across both days, with the replayed `event.id` deduplicated, the `2026-11-25T23:59:58.900Z` spillover event (Loki timestamp `2026-11-26T00:03:00Z`) counted in `2026-11-25`, the `_time`-only event accepted, and the non-analytics, non-JSON, and invalid `visitor.id` lines excluded:

```text
('2026-11-25', 'all_posts', 'post', '', '', 4, 2)
('2026-11-25', 'home', 'home', '', '', 3, 2)
('2026-11-25', 'post', 'post', 'first-footprint', 'cloud-native', 2, 2)
('2026-11-25', 'post', 'post', 'second-footprint', 'cloud-native', 1, 1)
('2026-11-25', 'post', 'post', 'k8s-notes', 'kubernetes', 1, 1)
('2026-11-25', 'site', 'site', '', '', 7, 3)
('2026-11-25', 'topic', 'post', '', 'cloud-native', 3, 2)
('2026-11-25', 'topic', 'post', '', 'kubernetes', 1, 1)
('2026-11-26', 'all_posts', 'post', '', '', 1, 1)
('2026-11-26', 'home', 'home', '', '', 1, 1)
('2026-11-26', 'post', 'post', 'k8s-notes', 'kubernetes', 1, 1)
('2026-11-26', 'site', 'site', '', '', 2, 1)
('2026-11-26', 'topic', 'post', '', 'kubernetes', 1, 1)
```

## End-to-end Grafana OSS verification

Grafana OSS `v12.0.0` (`linux-amd64`) and `motherduck-duckdb-datasource` `v0.4.6` (SHA256 `3464c8ee0a60eb49bdbd778caf103112dd710a234aa26e429faf813f449a8a57`) were downloaded into `.tools/grafana-e2e/` (gitignored) and run directly on `127.0.0.1:13001` with `GF_PLUGINS_ALLOW_LOADING_UNSIGNED_PLUGINS=motherduck-duckdb-datasource` and `initSql: "SET enable_external_access = false; SET lock_configuration = true;"`.

Observed API results against `.tools/grafana-e2e/analytics.duckdb` (`2026-11-25T00:00:00Z` to `2026-11-26T23:59:59Z`), including negative lockdown probes and post-refresh hot-reload:

```text
HEALTH: 200 {'database': 'ok', 'version': '12.0.0', 'commit': '4c0e7045f97f356716755b47183b22e7f12bb4bf'}
DASHBOARD: 200 Blog Analytics panels: 5
DS_HEALTH: (200, {'message': 'Data source is working', 'status': 'OK'})
PANEL [1] Site Daily Views & Unique Visitors HTTP 200: {"A": {"status": 200, "frames": [{"fields": [{"name": "time", "labels": null}, {"name": "views", "labels": null}, {"name": "unique_visitors", "labels": null}], "values": [[1795564800000, 1795651200000], [7, 2], [3, 1]]}]}}
PANEL [2] Top Posts HTTP 200: {"A": {"status": 200, "frames": [{"fields": [{"name": "page_slug", "labels": null}, {"name": "page_topic", "labels": null}, {"name": "views", "labels": null}, {"name": "avg_daily_uniques", "labels": null}, {"name": "peak_daily_uniques", "labels": null}], "values": [["first-footprint", "k8s-notes", "second-footprint"], ["cloud-native", "kubernetes", "cloud-native"], [2, 2, 1], [1, 1, 0.5], [2, 1, 1]]}]}}
PANEL [3] Topic Breakdown HTTP 200: {"A": {"status": 200, "frames": [{"fields": [{"name": "page_topic", "labels": null}, {"name": "views", "labels": null}, {"name": "peak_daily_uniques", "labels": null}], "values": [["cloud-native", "kubernetes"], [3, 2], [2, 1]]}]}}
PANEL [4] Topic Breakdown — Daily Unique Visitors HTTP 200: {"A": {"status": 200, "frames": [{"fields": [{"name": "time", "labels": null}, {"name": "unique_visitors", "labels": {"metric": "cloud-native"}}, {"name": "unique_visitors", "labels": {"metric": "kubernetes"}}], "values": [[1795564800000, 1795651200000], [2, null], [1, 1]]}]}}
PANEL [5] Page Kinds HTTP 200: {"A": {"status": 200, "frames": [{"fields": [{"name": "time", "labels": null}, {"name": "views", "labels": {"metric": "home views"}}, {"name": "views", "labels": {"metric": "post views"}}], "values": [[1795564800000, 1795651200000], [3, 1], [4, 1]]}]}, "B": {"status": 200, "frames": [{"fields": [{"name": "time", "labels": null}, {"name": "unique_visitors", "labels": {"metric": "home unique visitors"}}, {"name": "unique_visitors", "labels": {"metric": "post unique visitors"}}], "values": [[1795564800000, 1795651200000], [2, 1], [2, 1]]}]}}
PROBE_READ_TEXT HTTP 400: Permission Error: Cannot access file "/etc/hostname" - file system operations are disabled by configuration
PROBE_REENABLE_EXT HTTP 400: Invalid Input Error: Cannot change configuration option "enable_external_access" - the configuration has been locked
HOT_RELOAD_PANEL_1 HTTP 200: [[1795564800000, 1795651200000], [7, 2], [3, 1]]
GRAFANA STOPPED, exit code: 0
```

Incompatibilities surfaced and resolved during local validation:

1. `duckdb==2.0.1` writes storage version `69` by default, while `motherduck-duckdb-datasource` `v0.4.6` embeds `duckdb-go/v2` `v2.10506.0` (storage versions `64` through `68`). Setting `storage_compatibility_version = 'v1.5.0'` in `refresh.py` resolved the mismatch.
2. `grafana-plugin-sdk-go` `v0.274.0` defines `sqlutil.FormatQueryOption` as `uint32` (`0` = time series, `1` = table) without string JSON unmarshaling, so `blog-analytics.json` uses integer `format` values instead of `"time_series"` or `"table"`.
3. `loki_scan` emits timezone-naive UTC `TIMESTAMP_NS` values, so casting `timestamp` directly to `TIMESTAMPTZ` in a non-UTC host session (`Asia/Seoul`) shifts timestamps by the local offset. Both `views.sql` and `refresh.py` convert `timestamp` via `strftime(..., '%Y-%m-%dT%H:%M:%S.%fZ')` before `TRY_CAST(... AS TIMESTAMPTZ)`.
4. `infra/oci/ansible/roles/loki/templates/loki.yaml.j2` enforces `max_entries_limit_per_query: 2000` and `max_query_length: 24h`, so both `views.sql` and `refresh.py` default `limit` to `2000`, `views.sql` scans `direction := 'backward'` so today's events are not starved by yesterday's tail, `refresh.py` chunks spillover windows to `<= 12h`, and `refresh.py` recursively splits any window returning `>= limit` rows down to `1 ms` (failing loud before touching the database if a `<= 1 ms` window still hits `limit`).

## Automated check suite

Commands run:

```bash
.venv/bin/python -m unittest discover -s tests/analytics -v
python3 scripts/hooks/check-arch-doc-sync.py --worktree
```

All 19 tests in [`tests/analytics/test_blog_analytics_duckdb.py`](../../tests/analytics/test_blog_analytics_duckdb.py) passed (`19/19`), and `check-arch-doc-sync.py --worktree` returned `[ARCH-DOC-SYNC PASS] docs/platform-architecture.html is synchronized.`.

## Query authoring intent: provisioned views plus ad-hoc SQL

This slice deliberately supports two query modes against the same DuckDB datasource.

1. **Provisioned views.** The five panels in [`grafana/dashboards/blog-analytics.json`](../../grafana/dashboards/blog-analytics.json) are read-only, versioned, and reloaded from file. They answer the standard questions: site totals, top posts, topics, and page kinds. Keep `allowUiUpdates: false` so a UI edit cannot silently diverge from the file.
2. **User-authored SQL.** Grafana **Explore** queries the same `blog-analytics-duckdb` datasource with arbitrary SQL, locked down via `initSql` (`SET enable_external_access = false; SET lock_configuration = true;`) so host files and external databases remain inaccessible. **Add to dashboard** saves a panel into a normal, non-provisioned folder such as `Scratch`. Those dashboards belong to the user and are not overwritten by provisioning.

Permissions and configuration:

* The Grafana user needs the **Editor** role to run Explore and save panels. **Viewer** can run queries but cannot save dashboards.
* The datasource stays `editable: false`: that locks connection settings, not query execution.
* Do not enable `allowUiUpdates: true` on the provisioned provider. UI edits to provisioned dashboards live in Grafana's database and can be lost on the next reload. The `Scratch` folder is the supported place for ad-hoc work.
* Dashboard variables such as `page_slug`, `page_topic`, or a date range let a reader change a standard view without writing SQL.

Limits: the DuckDB datasource plugin exposes a SQL editor, not a visual query builder. "Web-level" means SQL typed in the browser, not the absence of SQL. Ad-hoc queries read the materialized DuckDB file, so they see the last successful refresh, not live Loki.

This intent is documented and ready for operator deployment once approved: [`analytics/duckdb/mtls_forwarder.py`](../../analytics/duckdb/mtls_forwarder.py) and [`infra/oci/ansible/roles/grafana/`](../../infra/oci/ansible/roles/grafana/tasks/main.yml) are now implemented and verified offline (`site.yml` deploys `grafana` on `a1-1` alongside `loki`, `vector`, and `error_detector` on `a1-2`), though no live OCI Grafana instance or `Scratch` folder has been deployed yet.

## Remaining pre-production gates

1. **Operator approval.** `DEPLOY REQUIRES NINUX'S EXPLICIT OK.`
2. **A1-1 / OCI / WireGuard prerequisites.** Confirm `infra/oci/terraform/network.tf` (`10.200.0.11/32` -> TCP `3100`) is applied, seed `/etc/grafana/admin-password` (`0400`, `472:472`) on `a1-1`, and enroll operator WireGuard peer public keys via `scripts/ops/wg-sync.py operator enroll`.
3. **Contract amendment.** Amend `nacfson_blog/docs/analytics-contract.md` in the `nacfson_blog` repository for the `256 MiB` retention cap.

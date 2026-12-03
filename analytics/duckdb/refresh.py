#!/usr/bin/env python3

from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import datetime as dt
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Iterator

import duckdb


DEFAULT_SELECTOR = (
    '{topic="logs.proj.valid", k8s_namespace_name="proj-blog", '
    'k8s_container_name="blog-web", stream_kind="structured"} |= "blog.analytics"'
)
DEFAULT_LIMIT = 2000
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_STORAGE_VERSION = "v1.5.0"
MAX_WINDOW_MINUTES = 720
MIN_SPLIT_DELTA = dt.timedelta(milliseconds=1)
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

CREATE_DAILY_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS blog_analytics_daily (
    analytics_day DATE NOT NULL,
    rollup_grain VARCHAR NOT NULL CHECK (rollup_grain IN ('site', 'home', 'all_posts', 'topic', 'post')),
    page_kind VARCHAR NOT NULL CHECK (page_kind IN ('site', 'home', 'post')),
    page_slug VARCHAR NOT NULL DEFAULT '',
    page_topic VARCHAR NOT NULL DEFAULT '',
    views BIGINT NOT NULL CHECK (views >= 0),
    unique_visitors BIGINT NOT NULL CHECK (unique_visitors >= 0 AND unique_visitors <= views),
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (analytics_day, rollup_grain, page_kind, page_slug, page_topic),
    CHECK (
        (rollup_grain = 'site' AND page_kind = 'site' AND page_slug = '' AND page_topic = '')
        OR (rollup_grain = 'home' AND page_kind = 'home' AND page_slug = '' AND page_topic = '')
        OR (rollup_grain = 'all_posts' AND page_kind = 'post' AND page_slug = '' AND page_topic = '')
        OR (rollup_grain = 'topic' AND page_kind = 'post' AND page_slug = '' AND page_topic <> '')
        OR (rollup_grain = 'post' AND page_kind = 'post' AND page_slug <> '' AND page_topic <> '')
    )
)
"""


@dataclass(frozen=True)
class RefreshSummary:
    days_requested: list[str]
    days_refreshed: list[str]
    days_skipped_empty: list[str]
    days_pruned: list[str]
    rows_written: int
    db_bytes: int
    storage_version: str


def load_mock_loki_module():
    mock_path = Path(__file__).resolve().parents[2] / "tests" / "analytics" / "mock_loki.py"
    if not mock_path.is_file():
        raise RuntimeError(f"Fixture mock Loki module not found at {mock_path}")
    spec = importlib.util.spec_from_file_location("blog_analytics_mock_loki", mock_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load mock Loki module from {mock_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["blog_analytics_mock_loki"] = module
    spec.loader.exec_module(module)
    return module


def load_mtls_forwarder_module():
    module_name = "blog_analytics_mtls_forwarder"
    if module_name in sys.modules:
        return sys.modules[module_name]
    forwarder_path = Path(__file__).resolve().with_name("mtls_forwarder.py")
    if not forwarder_path.is_file():
        raise RuntimeError(f"Loki mTLS forwarder module not found at {forwarder_path}")
    spec = importlib.util.spec_from_file_location(module_name, forwarder_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load Loki mTLS forwarder module from {forwarder_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def validate_days(days: list[str]) -> None:
    for day_str in days:
        if not DAY_RE.match(day_str):
            raise ValueError(f"Invalid UTC day format (expected YYYY-MM-DD): {day_str}")
        dt.date.fromisoformat(day_str)


def validate_refresh_params(
    days: list[str],
    limit: int,
    spillover_minutes: int,
    max_bytes: int,
) -> None:
    validate_days(days)
    if limit <= 0:
        raise ValueError(f"limit must be greater than 0, got {limit}")
    if spillover_minutes < 0:
        raise ValueError(f"spillover_minutes must be >= 0, got {spillover_minutes}")
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be greater than 0, got {max_bytes}")


def ensure_loki_loaded(con: duckdb.DuckDBPyConnection) -> None:
    try:
        con.execute("LOAD loki;")
    except duckdb.Error:
        con.execute("INSTALL loki FROM community; LOAD loki;")


def configure_live_loki_secret(
    con: duckdb.DuckDBPyConnection,
    loki_url: str,
    loki_tenant: str | None,
    token_override: str | None = None,
) -> None:
    clauses = ["TYPE loki", "PROVIDER config", "ENDPOINT ?"]
    params: list[object] = [loki_url]
    if loki_tenant:
        clauses.append("TENANT ?")
        params.append(loki_tenant)
    if token_override is not None:
        clauses.append("TOKEN ?")
        params.append(token_override)
    else:
        token = os.environ.get("LOKI_BEARER_TOKEN", "")
        if token:
            clauses.append("TOKEN ?")
            params.append(token)
        username = os.environ.get("LOKI_USERNAME", "")
        password = os.environ.get("LOKI_PASSWORD", "")
        if username and password:
            clauses.append("USERNAME ?")
            clauses.append("PASSWORD ?")
            params.extend([username, password])
    con.execute(f"CREATE OR REPLACE SECRET loki_live ({', '.join(clauses)});", params)


def format_utc_iso(ts: dt.datetime) -> str:
    utc_ts = ts.astimezone(dt.timezone.utc)
    if utc_ts.microsecond == 0:
        return utc_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    return utc_ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def day_windows(day_str: str, spillover_minutes: int) -> list[tuple[dt.datetime, dt.datetime]]:
    if spillover_minutes < 0:
        raise ValueError(f"spillover_minutes must be >= 0, got {spillover_minutes}")
    day_date = dt.date.fromisoformat(day_str)
    day_start = dt.datetime.combine(day_date, dt.time(0, 0), tzinfo=dt.timezone.utc)
    midday = day_start + dt.timedelta(hours=12)
    next_day = day_start + dt.timedelta(days=1)
    windows: list[tuple[dt.datetime, dt.datetime]] = [
        (day_start, midday),
        (midday, next_day),
    ]
    remaining = spillover_minutes
    cursor = next_day
    while remaining > 0:
        step = min(remaining, MAX_WINDOW_MINUTES)
        step_end = cursor + dt.timedelta(minutes=step)
        windows.append((cursor, step_end))
        cursor = step_end
        remaining -= step
    return windows


def query_day_rollup_rows(
    con: duckdb.DuckDBPyConnection,
    day_str: str,
    selector: str,
    limit: int,
    spillover_minutes: int,
    loki_url: str | None = None,
    loki_tenant: str | None = None,
    use_secret: bool = True,
) -> list[tuple[dt.date, str, str, str, str, int, int]]:
    arg_clauses = ["?"]
    base_params: list[object] = [selector]
    if use_secret:
        arg_clauses.append("secret := 'loki_live'")
    else:
        if not loki_url:
            raise ValueError("loki_url is required when use_secret is False")
        arg_clauses.append("endpoint := ?")
        base_params.append(loki_url)
        if loki_tenant:
            arg_clauses.append("tenant := ?")
            base_params.append(loki_tenant)
    arg_clauses.extend(
        [
            "start := CAST(? AS TIMESTAMPTZ)",
            '"end" := CAST(? AS TIMESTAMPTZ)',
            '"limit" := ?',
            "direction := 'forward'",
        ]
    )
    scan_sql = (
        "CREATE OR REPLACE TEMP TABLE scanned_chunk AS "
        f"SELECT timestamp, line FROM loki_scan({', '.join(arg_clauses)})"
    )

    con.execute("CREATE OR REPLACE TEMP TABLE scanned_day (timestamp TIMESTAMP_NS, line VARCHAR);")
    stack = list(reversed(day_windows(day_str, spillover_minutes)))
    while stack:
        win_start, win_end = stack.pop()
        start_iso = format_utc_iso(win_start)
        end_iso = format_utc_iso(win_end)
        con.execute(scan_sql, [*base_params, start_iso, end_iso, limit])
        count_row = con.execute("SELECT COUNT(*) FROM scanned_chunk").fetchone()
        chunk_count = int(count_row[0]) if count_row is not None else 0
        if chunk_count >= limit:
            if (win_end - win_start) <= MIN_SPLIT_DELTA:
                raise RuntimeError(
                    f"Loki scan window [{start_iso}, {end_iso}] hit limit={limit} at minimum split granularity"
                )
            mid = win_start + (win_end - win_start) // 2
            stack.append((mid, win_end))
            stack.append((win_start, mid))
            continue
        if chunk_count > 0:
            con.execute("INSERT INTO scanned_day SELECT timestamp, line FROM scanned_chunk")

    sql = """
    WITH parsed AS (
        SELECT
            timestamp AS loki_timestamp,
            TRY_CAST(
                CASE WHEN json_valid(line) THEN json_extract_string(line, '$."event.id"') END
                AS UUID
            ) AS event_id,
            TRY_CAST(
                CASE WHEN json_valid(line) THEN json_extract_string(line, '$."analytics.day"') END
                AS DATE
            ) AS analytics_day,
            COALESCE(
                TRY_CAST(
                    CASE WHEN json_valid(line) THEN json_extract_string(line, '$."time"') END
                    AS TIMESTAMPTZ
                ),
                TRY_CAST(
                    CASE WHEN json_valid(line) THEN json_extract_string(line, '$."_time"') END
                    AS TIMESTAMPTZ
                ),
                TRY_CAST(
                    strftime(CAST(timestamp AS TIMESTAMP), '%Y-%m-%dT%H:%M:%S.%fZ')
                    AS TIMESTAMPTZ
                )
            ) AS event_time,
            TRY_CAST(
                CASE WHEN json_valid(line) THEN json_extract_string(line, '$."event.version"') END
                AS INTEGER
            ) AS event_version,
            CASE WHEN json_valid(line) THEN json_extract_string(line, '$."service.name"') END AS service_name,
            CASE WHEN json_valid(line) THEN json_extract_string(line, '$."service.version"') END AS service_version,
            CASE WHEN json_valid(line) THEN json_extract_string(line, '$."event.name"') END AS event_name,
            CASE WHEN json_valid(line) THEN json_extract_string(line, '$."visitor.id"') END AS visitor_id,
            CASE WHEN json_valid(line) THEN json_extract_string(line, '$."page.kind"') END AS page_kind,
            CASE WHEN json_valid(line) THEN json_extract_string(line, '$."page.slug"') END AS page_slug,
            CASE WHEN json_valid(line) THEN json_extract_string(line, '$."page.topic"') END AS page_topic
        FROM scanned_day
    ),
    valid_events AS (
        SELECT
            event_id,
            analytics_day,
            event_time,
            visitor_id,
            page_kind,
            page_slug,
            page_topic
        FROM parsed
        WHERE event_name = 'blog.analytics'
          AND service_name = 'blog-web'
          AND event_version = 1
          AND service_version IS NOT NULL
          AND service_version <> ''
          AND event_id IS NOT NULL
          AND analytics_day = CAST(? AS DATE)
          AND event_time IS NOT NULL
          AND visitor_id IS NOT NULL
          AND regexp_matches(visitor_id, '^[0-9a-f]{32}$')
          AND (
              (page_kind = 'home' AND page_slug IS NULL AND page_topic IS NULL)
              OR (
                  page_kind = 'post'
                  AND page_slug IS NOT NULL
                  AND page_slug <> ''
                  AND page_topic IS NOT NULL
                  AND page_topic <> ''
              )
          )
        QUALIFY ROW_NUMBER() OVER (
            PARTITION BY analytics_day, event_id
            ORDER BY event_time ASC, loki_timestamp ASC
        ) = 1
    )
    SELECT
        analytics_day,
        CASE
            WHEN GROUPING(page_kind, page_slug, page_topic) = 7 THEN 'site'
            WHEN GROUPING(page_kind, page_slug, page_topic) = 3 AND page_kind = 'home' THEN 'home'
            WHEN GROUPING(page_kind, page_slug, page_topic) = 3 AND page_kind = 'post' THEN 'all_posts'
            WHEN GROUPING(page_kind, page_slug, page_topic) = 2 THEN 'topic'
            ELSE 'post'
        END AS rollup_grain,
        CASE
            WHEN GROUPING(page_kind, page_slug, page_topic) = 7 THEN 'site'
            ELSE page_kind
        END AS page_kind,
        COALESCE(page_slug, '') AS page_slug,
        COALESCE(page_topic, '') AS page_topic,
        CAST(COUNT(DISTINCT event_id) AS BIGINT) AS views,
        CAST(COUNT(DISTINCT visitor_id) AS BIGINT) AS unique_visitors
    FROM valid_events
    GROUP BY GROUPING SETS (
        (analytics_day),
        (analytics_day, page_kind),
        (analytics_day, page_kind, page_topic),
        (analytics_day, page_kind, page_slug, page_topic)
    )
    HAVING GROUPING(page_kind, page_slug, page_topic) IN (7, 3) OR page_kind = 'post'
    ORDER BY rollup_grain, page_kind, page_topic, page_slug
    """
    return con.execute(sql, [day_str]).fetchall()


def unlink_if_exists(path: Path) -> None:
    path.unlink(missing_ok=True)


def remove_db_and_wal(path: Path) -> None:
    unlink_if_exists(path)
    unlink_if_exists(Path(f"{path}.wal"))


def assert_no_wal(path: Path) -> None:
    wal_path = Path(f"{path}.wal")
    if wal_path.exists() or wal_path.is_symlink():
        raise RuntimeError(f"Unexpected WAL file survived CHECKPOINT and close(): {wal_path}")


@contextmanager
def db_exclusive_lock(db_path: Path) -> Iterator[None]:
    if db_path.is_symlink():
        raise RuntimeError(f"Refusing to lock symlinked database path: {db_path}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = db_path.with_name(f"{db_path.name}.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield


def read_existing_days(db_path: Path) -> list[dt.date]:
    check_con = duckdb.connect(str(db_path), read_only=True)
    try:
        return [
            r[0]
            for r in check_con.execute(
                "SELECT DISTINCT analytics_day FROM blog_analytics_daily ORDER BY analytics_day ASC"
            ).fetchall()
        ]
    finally:
        check_con.close()


def compact_daily_db(
    src_path: Path,
    storage_version: str,
    drop_before_or_equal: dt.date | None = None,
) -> Path:
    if "\x00" in str(src_path):
        raise ValueError("Database path must not contain null bytes")
    compact_path = src_path.with_name(f"{src_path.name}.compact")
    remove_db_and_wal(compact_path)
    dst_con = duckdb.connect(
        str(compact_path),
        config={"storage_compatibility_version": storage_version},
    )
    try:
        dst_con.execute("SET TimeZone = 'UTC';")
        dst_con.execute(CREATE_DAILY_TABLE_SQL)
        escaped_src = str(src_path).replace("'", "''")
        dst_con.execute(f"ATTACH '{escaped_src}' AS src_db (READ_ONLY);")
        where_clause = ""
        params: list[object] = []
        if drop_before_or_equal is not None:
            where_clause = "WHERE analytics_day > ?"
            params.append(drop_before_or_equal)
        dst_con.execute(
            f"""
            INSERT INTO blog_analytics_daily
            SELECT
                analytics_day,
                rollup_grain,
                page_kind,
                page_slug,
                page_topic,
                views,
                unique_visitors,
                updated_at
            FROM src_db.blog_analytics_daily
            {where_clause}
            ORDER BY analytics_day, rollup_grain, page_kind, page_topic, page_slug
            """,
            params,
        )
        dst_con.execute("DETACH src_db;")
        dst_con.execute("CHECKPOINT;")
    finally:
        dst_con.close()
    assert_no_wal(compact_path)
    unlink_if_exists(Path(f"{src_path}.wal"))
    os.replace(compact_path, src_path)
    return src_path


def _write_daily_rollups_unlocked(
    db_path: Path,
    day_rollups: dict[str, list[tuple[dt.date, str, str, str, str, int, int]]],
    storage_version: str,
    max_bytes: int,
    allow_empty_overwrite: bool,
) -> RefreshSummary:
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be greater than 0, got {max_bytes}")
    db_wal = Path(f"{db_path}.wal")
    if db_path.is_symlink() or db_wal.is_symlink():
        raise RuntimeError(f"Refusing to read or write symlinked database path: {db_path}")

    days_requested = sorted(day_rollups.keys())
    validate_days(days_requested)
    days_skipped_empty: list[str] = []
    days_to_apply: list[str] = []
    for day_str in days_requested:
        if not day_rollups[day_str] and not allow_empty_overwrite:
            days_skipped_empty.append(day_str)
        else:
            days_to_apply.append(day_str)

    if (
        db_path.exists()
        and not days_to_apply
        and not db_wal.exists()
        and db_path.stat().st_size <= max_bytes
    ):
        return RefreshSummary(
            days_requested=days_requested,
            days_refreshed=[],
            days_skipped_empty=days_skipped_empty,
            days_pruned=[],
            rows_written=0,
            db_bytes=db_path.stat().st_size,
            storage_version=storage_version,
        )

    db_path.parent.mkdir(parents=True, exist_ok=True)
    days_refreshed: list[str] = []
    days_pruned: list[str] = []
    rows_written = 0
    prev_stat = db_path.stat() if db_path.exists() else None

    with tempfile.TemporaryDirectory(prefix=f".{db_path.name}.stage.", dir=db_path.parent) as stage_dir:
        tmp_path = Path(stage_dir) / "staging.duckdb"
        if db_path.exists():
            shutil.copy2(db_path, tmp_path)
            if db_wal.exists():
                shutil.copy2(db_wal, Path(f"{tmp_path}.wal"))
        con = duckdb.connect(
            str(tmp_path),
            config={"storage_compatibility_version": storage_version},
        )
        try:
            con.execute("SET TimeZone = 'UTC';")
            con.execute(CREATE_DAILY_TABLE_SQL)
            now_utc = dt.datetime.now(dt.timezone.utc)
            for day_str in days_to_apply:
                rows = day_rollups[day_str]
                day_date = dt.date.fromisoformat(day_str)
                con.execute("BEGIN TRANSACTION;")
                try:
                    con.execute(
                        "DELETE FROM blog_analytics_daily WHERE analytics_day = ?",
                        [day_date],
                    )
                    if rows:
                        con.executemany(
                            "INSERT INTO blog_analytics_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            [(*row, now_utc) for row in rows],
                        )
                        rows_written += len(rows)
                    con.execute("COMMIT;")
                    days_refreshed.append(day_str)
                except Exception:
                    con.execute("ROLLBACK;")
                    raise
            con.execute("CHECKPOINT;")
        finally:
            con.close()

        assert_no_wal(tmp_path)

        if tmp_path.stat().st_size > max_bytes:
            compact_daily_db(tmp_path, storage_version, drop_before_or_equal=None)

        while tmp_path.stat().st_size > max_bytes:
            existing_days = read_existing_days(tmp_path)
            if len(existing_days) <= 1:
                break
            oldest_day = existing_days[0]
            compact_daily_db(tmp_path, storage_version, drop_before_or_equal=oldest_day)
            days_pruned.append(oldest_day.isoformat())

        if prev_stat is not None:
            cur_stat = tmp_path.stat()
            if cur_stat.st_mtime_ns <= prev_stat.st_mtime_ns:
                os.utime(tmp_path, ns=(cur_stat.st_atime_ns, prev_stat.st_mtime_ns + 1_000_000))

        final_bytes = tmp_path.stat().st_size
        unlink_if_exists(db_wal)
        os.replace(tmp_path, db_path)

    return RefreshSummary(
        days_requested=days_requested,
        days_refreshed=days_refreshed,
        days_skipped_empty=days_skipped_empty,
        days_pruned=days_pruned,
        rows_written=rows_written,
        db_bytes=final_bytes,
        storage_version=storage_version,
    )


def write_daily_rollups(
    db_path: Path,
    day_rollups: dict[str, list[tuple[dt.date, str, str, str, str, int, int]]],
    storage_version: str,
    max_bytes: int,
    allow_empty_overwrite: bool,
    hold_lock: bool = True,
) -> RefreshSummary:
    lock_cm = db_exclusive_lock(db_path) if hold_lock else nullcontext()
    with lock_cm:
        return _write_daily_rollups_unlocked(
            db_path=db_path,
            day_rollups=day_rollups,
            storage_version=storage_version,
            max_bytes=max_bytes,
            allow_empty_overwrite=allow_empty_overwrite,
        )


def init_empty_db(db_path: Path, storage_version: str) -> RefreshSummary:
    db_wal = Path(f"{db_path}.wal")
    if db_path.is_symlink() or db_wal.is_symlink():
        raise RuntimeError(f"Refusing to read or write symlinked database path: {db_path}")
    with db_exclusive_lock(db_path):
        if db_path.exists():
            return RefreshSummary(
                days_requested=[],
                days_refreshed=[],
                days_skipped_empty=[],
                days_pruned=[],
                rows_written=0,
                db_bytes=db_path.stat().st_size,
                storage_version=storage_version,
            )
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f".{db_path.name}.init.", dir=db_path.parent) as stage_dir:
            tmp_path = Path(stage_dir) / "staging.duckdb"
            con = duckdb.connect(
                str(tmp_path),
                config={"storage_compatibility_version": storage_version},
            )
            try:
                con.execute("SET TimeZone = 'UTC';")
                con.execute(CREATE_DAILY_TABLE_SQL)
                con.execute("CHECKPOINT;")
            finally:
                con.close()
            assert_no_wal(tmp_path)
            unlink_if_exists(db_wal)
            os.replace(tmp_path, db_path)
        return RefreshSummary(
            days_requested=[],
            days_refreshed=[],
            days_skipped_empty=[],
            days_pruned=[],
            rows_written=0,
            db_bytes=db_path.stat().st_size,
            storage_version=storage_version,
        )


def default_live_days() -> list[str]:
    today = dt.datetime.now(dt.timezone.utc).date()
    yesterday = today - dt.timedelta(days=1)
    return [yesterday.isoformat(), today.isoformat()]


def run_refresh(
    db_path: Path,
    days: list[str],
    loki_url: str | None,
    loki_tenant: str | None,
    fixture_path: Path | None,
    selector: str,
    limit: int,
    spillover_minutes: int,
    storage_version: str,
    max_bytes: int,
    allow_empty_overwrite: bool,
    loki_ca: Path | None = None,
    loki_cert: Path | None = None,
    loki_key: Path | None = None,
    init_empty: bool = False,
) -> RefreshSummary:
    validate_refresh_params(days, limit, spillover_minutes, max_bytes)
    mtls_paths = (loki_ca, loki_cert, loki_key)
    has_any_mtls = any(p is not None for p in mtls_paths)
    has_all_mtls = all(p is not None for p in mtls_paths)
    if has_any_mtls and not has_all_mtls:
        raise ValueError("Provide all three mTLS paths: --loki-ca, --loki-cert, and --loki-key")
    if init_empty:
        if fixture_path is not None or days or has_any_mtls:
            raise ValueError("--init-empty cannot be combined with --fixture, --day, or Loki mTLS flags")
        return init_empty_db(db_path=db_path, storage_version=storage_version)
    if fixture_path is not None:
        if has_any_mtls:
            raise ValueError("--fixture cannot be combined with --loki-ca, --loki-cert, or --loki-key")
        mock_loki = load_mock_loki_module()
        records = mock_loki.load_fixture_records(fixture_path)
        target_days = sorted(set(days)) if days else mock_loki.infer_days_from_fixture(records)
        with mock_loki.run_mock_loki(records, loki_tenant) as mock_url:
            return execute_against_loki(
                db_path=db_path,
                days=target_days,
                loki_url=mock_url,
                loki_tenant=loki_tenant,
                selector=selector,
                limit=limit,
                spillover_minutes=spillover_minutes,
                storage_version=storage_version,
                max_bytes=max_bytes,
                allow_empty_overwrite=allow_empty_overwrite,
                allow_env_auth=False,
            )
    resolved_url = loki_url or os.environ.get("LOKI_ADDR", "")
    if not resolved_url:
        raise ValueError("Provide --loki-url, set LOKI_ADDR, or pass --fixture")
    target_days = sorted(set(days)) if days else default_live_days()
    if has_all_mtls:
        assert loki_ca is not None and loki_cert is not None and loki_key is not None
        forwarder = load_mtls_forwarder_module()
        with forwarder.run_mtls_forwarder(resolved_url, loki_ca, loki_cert, loki_key) as (proxy_url, proxy_token):
            return execute_against_loki(
                db_path=db_path,
                days=target_days,
                loki_url=proxy_url,
                loki_tenant=loki_tenant,
                selector=selector,
                limit=limit,
                spillover_minutes=spillover_minutes,
                storage_version=storage_version,
                max_bytes=max_bytes,
                allow_empty_overwrite=allow_empty_overwrite,
                allow_env_auth=True,
                token_override=proxy_token,
            )
    return execute_against_loki(
        db_path=db_path,
        days=target_days,
        loki_url=resolved_url,
        loki_tenant=loki_tenant,
        selector=selector,
        limit=limit,
        spillover_minutes=spillover_minutes,
        storage_version=storage_version,
        max_bytes=max_bytes,
        allow_empty_overwrite=allow_empty_overwrite,
        allow_env_auth=True,
    )


def execute_against_loki(
    db_path: Path,
    days: list[str],
    loki_url: str,
    loki_tenant: str | None,
    selector: str,
    limit: int,
    spillover_minutes: int,
    storage_version: str,
    max_bytes: int,
    allow_empty_overwrite: bool,
    allow_env_auth: bool = True,
    token_override: str | None = None,
) -> RefreshSummary:
    validate_refresh_params(days, limit, spillover_minutes, max_bytes)
    with db_exclusive_lock(db_path):
        day_rollups: dict[str, list[tuple[dt.date, str, str, str, str, int, int]]] = {}
        loki_con = duckdb.connect(":memory:")
        try:
            loki_con.execute("SET TimeZone = 'UTC';")
            ensure_loki_loaded(loki_con)
            if allow_env_auth:
                configure_live_loki_secret(
                    loki_con,
                    loki_url,
                    loki_tenant,
                    token_override=token_override,
                )
            for day_str in days:
                day_rollups[day_str] = query_day_rollup_rows(
                    con=loki_con,
                    day_str=day_str,
                    selector=selector,
                    limit=limit,
                    spillover_minutes=spillover_minutes,
                    loki_url=loki_url,
                    loki_tenant=loki_tenant,
                    use_secret=allow_env_auth,
                )
        finally:
            loki_con.close()

        return write_daily_rollups(
            db_path=db_path,
            day_rollups=day_rollups,
            storage_version=storage_version,
            max_bytes=max_bytes,
            allow_empty_overwrite=allow_empty_overwrite,
            hold_lock=False,
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Refresh daily blog analytics rollups from Loki into DuckDB."
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("BLOG_ANALYTICS_DB_PATH") or "analytics.duckdb",
        help="Target DuckDB database path (default: $BLOG_ANALYTICS_DB_PATH or analytics.duckdb).",
    )
    parser.add_argument(
        "--day",
        action="append",
        default=[],
        help="UTC day YYYY-MM-DD to refresh (repeatable).",
    )
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--loki-url",
        default=None,
        help="Loki base URL (defaults to $LOKI_ADDR when --fixture is omitted).",
    )
    source_group.add_argument(
        "--fixture",
        default=None,
        help="Path to JSONL fixture served via an in-process mock Loki HTTP endpoint.",
    )
    parser.add_argument(
        "--loki-tenant",
        default=os.environ.get("LOKI_ORG_ID") or "proj",
        help="X-Scope-OrgID tenant sent to Loki (default: $LOKI_ORG_ID or proj).",
    )
    parser.add_argument(
        "--loki-ca",
        default=os.environ.get("LOKI_CA_FILE") or None,
        help="CA certificate file for verifying upstream Loki HTTPS server.",
    )
    parser.add_argument(
        "--loki-cert",
        default=os.environ.get("LOKI_CERT_FILE") or None,
        help="Client certificate file for upstream Loki mTLS authentication.",
    )
    parser.add_argument(
        "--loki-key",
        default=os.environ.get("LOKI_KEY_FILE") or None,
        help="Client private key file for upstream Loki mTLS authentication.",
    )
    parser.add_argument(
        "--init-empty",
        action="store_true",
        help="Create an empty schema-compatible DuckDB database if missing and exit.",
    )
    parser.add_argument(
        "--selector",
        default=DEFAULT_SELECTOR,
        help="LogQL selector and line filter passed to loki_scan.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help="Maximum entries requested per loki_scan window before adaptive splitting.",
    )
    parser.add_argument(
        "--spillover-minutes",
        type=int,
        default=60,
        help="Extra minutes scanned after 00:00Z of day+1 for midnight ingestion lag.",
    )
    parser.add_argument(
        "--storage-version",
        default=DEFAULT_STORAGE_VERSION,
        help="DuckDB storage_compatibility_version for the output file.",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help="Maximum DuckDB file size in bytes before pruning oldest days.",
    )
    parser.add_argument(
        "--allow-empty-overwrite",
        action="store_true",
        help="Delete an existing day's rollup rows when Loki returns zero events for that day.",
    )
    parser.add_argument(
        "--print-summary",
        action="store_true",
        help="Print a JSON summary to stdout on completion.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    fixture_path = Path(args.fixture).resolve() if args.fixture else None
    db_path = Path(os.path.abspath(args.db))
    summary = run_refresh(
        db_path=db_path,
        days=args.day,
        loki_url=args.loki_url,
        loki_tenant=args.loki_tenant,
        fixture_path=fixture_path,
        selector=args.selector,
        limit=args.limit,
        spillover_minutes=args.spillover_minutes,
        storage_version=args.storage_version,
        max_bytes=args.max_bytes,
        allow_empty_overwrite=args.allow_empty_overwrite,
        loki_ca=Path(args.loki_ca) if args.loki_ca else None,
        loki_cert=Path(args.loki_cert) if args.loki_cert else None,
        loki_key=Path(args.loki_key) if args.loki_key else None,
        init_empty=args.init_empty,
    )
    if args.print_summary:
        print(
            json.dumps(
                {
                    "days_requested": summary.days_requested,
                    "days_refreshed": summary.days_refreshed,
                    "days_skipped_empty": summary.days_skipped_empty,
                    "days_pruned": summary.days_pruned,
                    "rows_written": summary.rows_written,
                    "db_bytes": summary.db_bytes,
                    "storage_version": summary.storage_version,
                },
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

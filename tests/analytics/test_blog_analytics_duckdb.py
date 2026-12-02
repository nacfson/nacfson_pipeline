import ast
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile
import tokenize
import unittest
from unittest import mock

import duckdb
import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
VIEWS_SQL = REPO_ROOT / "analytics/duckdb/views.sql"
REFRESH_PY = REPO_ROOT / "analytics/duckdb/refresh.py"
MOCK_LOKI_PY = REPO_ROOT / "tests/analytics/mock_loki.py"
ANALYTICS_README = REPO_ROOT / "analytics/duckdb/README.md"
DATASOURCE_YML = REPO_ROOT / "grafana/provisioning/datasources/duckdb.yml"
DASHBOARD_JSON = REPO_ROOT / "grafana/dashboards/blog-analytics.json"
VALIDATION_DOC = REPO_ROOT / "docs/validation/duckdb-grafana.md"
FIXTURE_JSONL = REPO_ROOT / "tests/analytics/fixtures/blog_analytics_sample.jsonl"
THIS_TEST = Path(__file__).resolve()

ENV_VAR_RE = re.compile(r"^\$\{[A-Z0-9_]+\}$")


def load_refresh_module():
    spec = importlib.util.spec_from_file_location("blog_analytics_refresh", REFRESH_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["blog_analytics_refresh"] = module
    spec.loader.exec_module(module)
    return module


def load_mock_loki_module():
    spec = importlib.util.spec_from_file_location("blog_analytics_mock_loki", MOCK_LOKI_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["blog_analytics_mock_loki"] = module
    spec.loader.exec_module(module)
    return module


def make_event_line(
    event_id: str,
    analytics_day: str,
    visitor_id: str,
    page_kind: str,
    time_str: str | None = None,
    underscore_time: str | None = None,
    page_slug: str | None = None,
    page_topic: str | None = None,
    service_name: str = "blog-web",
    service_version: str = "v1.4.2",
    event_name: str = "blog.analytics",
    event_version: int = 1,
) -> str:
    payload: dict[str, object] = {
        "level": "info",
        "msg": "page view",
        "service.name": service_name,
        "service.version": service_version,
        "event.name": event_name,
        "event.version": event_version,
        "event.id": event_id,
        "analytics.day": analytics_day,
        "visitor.id": visitor_id,
        "page.kind": page_kind,
    }
    if time_str is not None:
        payload["time"] = time_str
    if underscore_time is not None:
        payload["_time"] = underscore_time
    if page_slug is not None:
        payload["page.slug"] = page_slug
    if page_topic is not None:
        payload["page.topic"] = page_topic
    return json.dumps(payload, separators=(",", ":"))


def find_sql_comments(sql_text: str) -> list[str]:
    findings: list[str] = []
    i = 0
    n = len(sql_text)
    in_sq = False
    in_dq = False
    while i < n:
        ch = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < n else ""
        if in_sq:
            if ch == "'" and nxt == "'":
                i += 2
                continue
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if in_dq:
            if ch == '"' and nxt == '"':
                i += 2
                continue
            if ch == '"':
                in_dq = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            i += 1
            continue
        if ch == "-" and nxt == "-":
            findings.append("line comment (--)")
            i += 2
            continue
        if ch == "/" and nxt == "*":
            findings.append("block comment (/*)")
            i += 2
            continue
        i += 1
    return findings


def find_yaml_comments(yaml_text: str) -> list[int]:
    lines_with_comments: list[int] = []
    for lineno, line in enumerate(yaml_text.splitlines(), start=1):
        in_sq = False
        in_dq = False
        i = 0
        while i < len(line):
            ch = line[i]
            if in_sq:
                if ch == "'" and i + 1 < len(line) and line[i + 1] == "'":
                    i += 2
                    continue
                if ch == "'":
                    in_sq = False
                i += 1
                continue
            if in_dq:
                if ch == "\\" and i + 1 < len(line):
                    i += 2
                    continue
                if ch == '"':
                    in_dq = False
                i += 1
                continue
            if ch == "'":
                in_sq = True
                i += 1
                continue
            if ch == '"':
                in_dq = True
                i += 1
                continue
            if ch == "#":
                lines_with_comments.append(lineno)
                break
            i += 1
    return lines_with_comments


def find_python_comments_and_docstrings_in_source(
    source: str, filename: str = "<memory>", allow_shebang: bool = False
) -> list[str]:
    issues: list[str] = []
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    for tok in tokens:
        if tok.type == tokenize.COMMENT:
            if allow_shebang and tok.start == (1, 0) and tok.string.startswith("#!"):
                continue
            issues.append(f"comment token at line {tok.start[0]}")
    tree = ast.parse(source, filename=filename)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if ast.get_docstring(node) is not None:
                issues.append(f"docstring on {type(node).__name__}")
    return issues


def find_python_comments_and_docstrings(py_path: Path, allow_shebang: bool = False) -> list[str]:
    return find_python_comments_and_docstrings_in_source(
        py_path.read_text(encoding="utf-8"),
        filename=str(py_path),
        allow_shebang=allow_shebang,
    )


class TestBlogAnalyticsDuckDB(unittest.TestCase):
    def test_dashboard_json_parses(self) -> None:
        data = json.loads(DASHBOARD_JSON.read_text(encoding="utf-8"))
        self.assertEqual(data.get("timezone"), "utc")
        self.assertIs(data.get("editable"), False)
        self.assertEqual(data.get("uid"), "blog-analytics")
        self.assertEqual(data.get("tags"), ["blog", "analytics", "duckdb"])
        panels = data.get("panels")
        self.assertIsInstance(panels, list)
        self.assertEqual(len(panels), 5)
        for panel in panels:
            self.assertTrue(panel.get("targets"), f"Panel {panel.get('title')} has no targets")

    def test_datasource_yaml_parses_and_structural_invariants(self) -> None:
        cfg = yaml.safe_load(DATASOURCE_YML.read_text(encoding="utf-8"))
        self.assertEqual(cfg.get("apiVersion"), 1)
        datasources = cfg.get("datasources")
        self.assertIsInstance(datasources, list)
        self.assertEqual(len(datasources), 1)
        ds = datasources[0]
        self.assertEqual(ds.get("type"), "motherduck-duckdb-datasource")
        self.assertEqual(ds.get("uid"), "blog-analytics-duckdb")
        self.assertEqual(ds.get("access"), "proxy")
        self.assertIs(ds.get("isDefault"), False)
        self.assertIs(ds.get("editable"), False)
        self.assertNotIn("password", ds)
        json_data = ds.get("jsonData", {})
        self.assertRegex(str(json_data.get("path", "")), ENV_VAR_RE)
        self.assertRegex(str(json_data.get("homeDirectory", "")), ENV_VAR_RE)
        init_sql = str(json_data.get("initSql", ""))
        self.assertIn("SET enable_external_access = false", init_sql)
        self.assertIn("SET lock_configuration = true", init_sql)
        self.assertIs(json_data.get("readOnly"), True)
        self.assertGreater(int(json_data.get("maxOpenConns", 0)), 0)
        self.assertNotIn("secureJsonData", ds)

    def test_dashboard_duckdb_sql_and_panel_semantics(self) -> None:
        ds_cfg = yaml.safe_load(DATASOURCE_YML.read_text(encoding="utf-8"))
        ds_uid = ds_cfg["datasources"][0]["uid"]
        dashboard = json.loads(DASHBOARD_JSON.read_text(encoding="utf-8"))
        expected_ds = {"type": "motherduck-duckdb-datasource", "uid": ds_uid}

        expected_panel_grains = {
            "Site Daily Views & Unique Visitors": r"\brollup_grain\s*=\s*'site'",
            "Top Posts": r"\brollup_grain\s*=\s*'post'",
            "Topic Breakdown": r"\brollup_grain\s*=\s*'topic'",
            "Topic Breakdown \u2014 Daily Unique Visitors": r"\brollup_grain\s*=\s*'topic'",
            "Page Kinds": r"\brollup_grain\s+IN\s*\(\s*'home'\s*,\s*'all_posts'\s*\)",
        }
        actual_titles = [panel.get("title") for panel in dashboard["panels"]]
        self.assertEqual(len(actual_titles), len(set(actual_titles)))
        self.assertEqual(set(actual_titles), set(expected_panel_grains.keys()))

        forbidden_substrings = (
            "postgres",
            "website_event",
            "umami",
            "AT TIME ZONE",
            "::timestamptz",
            "::timestamp",
        )
        dashboard_text = DASHBOARD_JSON.read_text(encoding="utf-8")
        for forbidden in forbidden_substrings:
            self.assertNotIn(forbidden.lower(), dashboard_text.lower())

        for panel in dashboard["panels"]:
            self.assertEqual(panel.get("datasource"), expected_ds)
            panel_calcs = panel.get("options", {}).get("legend", {}).get("calcs", [])
            panel_queries_uniques = False
            expected_format = 0 if panel.get("type") == "timeseries" else 1
            for target in panel["targets"]:
                self.assertEqual(target.get("datasource"), expected_ds)
                self.assertIs(target.get("rawQuery"), True)
                self.assertEqual(target.get("editorMode"), "code")
                self.assertIs(type(target.get("format")), int)
                self.assertEqual(target.get("format"), expected_format)
                raw_sql = target.get("rawSql", "")
                self.assertTrue(raw_sql)
                self.assertIn("FROM blog_analytics_daily", raw_sql)
                self.assertIsNone(re.search(r"\bSUM\s*\(\s*unique_visitors\s*\)", raw_sql, re.IGNORECASE))
                self.assertIn("CAST(SUBSTR($__timeFrom(), 1, 10) AS DATE)", raw_sql)
                self.assertIn("CAST(SUBSTR($__timeTo(), 1, 10) AS DATE)", raw_sql)
                self.assertRegex(raw_sql, expected_panel_grains[panel["title"]])
                if expected_format == 0:
                    self.assertIn('CAST(analytics_day AS TIMESTAMP) AS "time"', raw_sql)
                    self.assertRegex(raw_sql, r"\bORDER\s+BY\s+1\b")
                if panel.get("title") == "Top Posts":
                    self.assertRegex(raw_sql, r"\bGROUP\s+BY\s+page_slug,\s*page_topic\b")
                    self.assertIn("generate_series(", raw_sql)
                if "unique_visitors" in raw_sql:
                    panel_queries_uniques = True

            if panel_queries_uniques:
                self.assertNotIn("sum", panel_calcs)

            if panel.get("title") == "Page Kinds":
                targets = panel["targets"]
                self.assertEqual(len(targets), 2)
                self.assertEqual([t.get("refId") for t in targets], ["A", "B"])
                self.assertIn("|| ' views' AS metric", targets[0]["rawSql"])
                self.assertNotIn("unique_visitors", targets[0]["rawSql"])
                self.assertIn("|| ' unique visitors' AS metric", targets[1]["rawSql"])
                self.assertNotIn("views", targets[1]["rawSql"].replace("|| ' unique visitors'", ""))

    def test_views_sql_and_live_loki_scan(self) -> None:
        sql_text = VIEWS_SQL.read_text(encoding="utf-8")
        self.assertIn("CREATE OR REPLACE SECRET loki", sql_text)
        self.assertIn("PROVIDER env", sql_text)
        self.assertIn("loki_scan(", sql_text)
        self.assertIn('"limit" := 2000', sql_text)
        self.assertIn("direction := 'backward'", sql_text)
        self.assertIn("json_extract_string", sql_text)
        self.assertIn("CREATE OR REPLACE VIEW blog_analytics_events", sql_text)
        self.assertIn("CREATE OR REPLACE VIEW blog_analytics_daily_live", sql_text)
        self.assertIn("CAST(CURRENT_TIMESTAMP AT TIME ZONE 'UTC' AS DATE)", sql_text)
        self.assertIn("GROUP BY GROUPING SETS", sql_text)

        mock_loki = load_mock_loki_module()
        now_utc = dt.datetime.now(dt.timezone.utc)
        today_date = now_utc.date()
        yesterday_date = today_date - dt.timedelta(days=1)
        today_midnight = dt.datetime.combine(today_date, dt.time(0, 0), tzinfo=dt.timezone.utc)
        yesterday_ts = today_midnight - dt.timedelta(milliseconds=10)
        t1_dt = today_midnight + dt.timedelta(milliseconds=100)
        t2_dt = today_midnight + dt.timedelta(milliseconds=200)
        t3_dt = today_midnight + dt.timedelta(milliseconds=300)

        t1 = t1_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        t2 = t2_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        y_str = yesterday_ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        ns_y = mock_loki.parse_rfc3339_ns(y_str)
        ns1 = mock_loki.parse_rfc3339_ns(t1)
        ns2 = mock_loki.parse_rfc3339_ns(t2)
        ns3 = mock_loki.parse_rfc3339_ns(t3_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
        assert ns_y is not None and ns1 is not None and ns2 is not None and ns3 is not None

        evt_yesterday = make_event_line(
            event_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa0",
            analytics_day=yesterday_date.isoformat(),
            visitor_id="99999999999999999999999999999999",
            page_kind="home",
            time_str=y_str,
        )
        evt1 = make_event_line(
            event_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
            analytics_day=today_date.isoformat(),
            visitor_id="11111111111111111111111111111111",
            page_kind="home",
            time_str=t1,
        )
        evt2 = make_event_line(
            event_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2",
            analytics_day=today_date.isoformat(),
            visitor_id="11111111111111111111111111111111",
            page_kind="post",
            page_slug="live-view-post",
            page_topic="duckdb",
            underscore_time=t2,
        )
        evt3_fallback = make_event_line(
            event_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3",
            analytics_day=today_date.isoformat(),
            visitor_id="22222222222222222222222222222222",
            page_kind="post",
            page_slug="loki-ts-fallback",
            page_topic="duckdb",
        )
        records = [
            mock_loki.FixtureRecord(ts_ns=ns_y, stream=dict(mock_loki.DEFAULT_STREAM), line=evt_yesterday),
            mock_loki.FixtureRecord(ts_ns=ns1, stream=dict(mock_loki.DEFAULT_STREAM), line=evt1),
            mock_loki.FixtureRecord(ts_ns=ns2, stream=dict(mock_loki.DEFAULT_STREAM), line=evt2),
            mock_loki.FixtureRecord(ts_ns=ns2 + 5_000_000, stream=dict(mock_loki.DEFAULT_STREAM), line=evt2),
            mock_loki.FixtureRecord(ts_ns=ns3, stream=dict(mock_loki.DEFAULT_STREAM), line=evt3_fallback),
            mock_loki.FixtureRecord(ts_ns=ns2, stream=dict(mock_loki.DEFAULT_STREAM), line="bad-line blog.analytics"),
        ]

        with mock_loki.run_mock_loki(records, "proj", max_entries_limit_per_query=2000) as mock_url:
            clean_env = {
                "LOKI_ADDR": mock_url,
                "LOKI_ORG_ID": "proj",
                "LOKI_BEARER_TOKEN": "",
                "LOKI_USERNAME": "",
                "LOKI_PASSWORD": "",
            }
            with mock.patch.dict(os.environ, clean_env):
                con = duckdb.connect(":memory:")
                try:
                    con.execute("SET TimeZone = 'Asia/Seoul';")
                    con.execute(sql_text)
                    events = con.execute(
                        """
                        SELECT analytics_day, page_kind, page_slug, event_time AT TIME ZONE 'UTC'
                        FROM blog_analytics_events
                        ORDER BY analytics_day, page_kind, COALESCE(page_slug, '')
                        """
                    ).fetchall()
                    self.assertEqual(
                        events,
                        [
                            (yesterday_date, "home", None, yesterday_ts.replace(tzinfo=None)),
                            (today_date, "home", None, t1_dt.replace(tzinfo=None)),
                            (today_date, "post", "live-view-post", t2_dt.replace(tzinfo=None)),
                            (today_date, "post", "loki-ts-fallback", t3_dt.replace(tzinfo=None)),
                        ],
                    )
                    daily = con.execute(
                        """
                        SELECT analytics_day, rollup_grain, page_kind, page_slug, page_topic, views, unique_visitors
                        FROM blog_analytics_daily_live
                        ORDER BY analytics_day, rollup_grain, page_kind, page_topic, page_slug
                        """
                    ).fetchall()
                    self.assertEqual(
                        daily,
                        [
                            (today_date, "all_posts", "post", "", "", 2, 2),
                            (today_date, "home", "home", "", "", 1, 1),
                            (today_date, "post", "post", "live-view-post", "duckdb", 1, 1),
                            (today_date, "post", "post", "loki-ts-fallback", "duckdb", 1, 1),
                            (today_date, "site", "site", "", "", 3, 2),
                            (today_date, "topic", "post", "", "duckdb", 2, 2),
                        ],
                    )
                finally:
                    con.close()

    def test_views_sql_and_refresh_rollup_parity(self) -> None:
        refresh = load_refresh_module()
        mock_loki = load_mock_loki_module()
        sql_text = VIEWS_SQL.read_text(encoding="utf-8")

        today_date = dt.datetime.now(dt.timezone.utc).date()
        day_str = today_date.isoformat()
        today_midnight = dt.datetime.combine(today_date, dt.time(0, 0), tzinfo=dt.timezone.utc)
        t1 = (today_midnight + dt.timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t2 = (today_midnight + dt.timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t3 = (today_midnight + dt.timedelta(seconds=3)).strftime("%Y-%m-%dT%H:%M:%SZ")

        lines = [
            make_event_line(
                event_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1",
                analytics_day=day_str,
                visitor_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                page_kind="home",
                time_str=t1,
            ),
            make_event_line(
                event_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2",
                analytics_day=day_str,
                visitor_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                page_kind="post",
                page_slug="alpha-post",
                page_topic="duckdb",
                underscore_time=t2,
            ),
            make_event_line(
                event_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2",
                analytics_day=day_str,
                visitor_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                page_kind="post",
                page_slug="alpha-post",
                page_topic="duckdb",
                underscore_time=t2,
            ),
            make_event_line(
                event_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb3",
                analytics_day=day_str,
                visitor_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                page_kind="post",
                page_slug="beta-post",
                page_topic="kubernetes",
            ),
            "non-json blog.analytics",
        ]
        records = [
            mock_loki.FixtureRecord(
                ts_ns=mock_loki.parse_rfc3339_ns(t1) or 0,
                stream=dict(mock_loki.DEFAULT_STREAM),
                line=lines[0],
            ),
            mock_loki.FixtureRecord(
                ts_ns=mock_loki.parse_rfc3339_ns(t2) or 0,
                stream=dict(mock_loki.DEFAULT_STREAM),
                line=lines[1],
            ),
            mock_loki.FixtureRecord(
                ts_ns=(mock_loki.parse_rfc3339_ns(t2) or 0) + 1_000_000_000,
                stream=dict(mock_loki.DEFAULT_STREAM),
                line=lines[2],
            ),
            mock_loki.FixtureRecord(
                ts_ns=mock_loki.parse_rfc3339_ns(t3) or 0,
                stream=dict(mock_loki.DEFAULT_STREAM),
                line=lines[3],
            ),
            mock_loki.FixtureRecord(
                ts_ns=mock_loki.parse_rfc3339_ns(t3) or 0,
                stream=dict(mock_loki.DEFAULT_STREAM),
                line=lines[4],
            ),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            fixture_path = tmp / "parity.jsonl"
            fixture_path.write_text(
                "\n".join(
                    json.dumps({"loki_ts_ns": r.ts_ns, "stream": r.stream, "line": r.line})
                    for r in records
                )
                + "\n",
                encoding="utf-8",
            )
            db_path = tmp / "parity.duckdb"
            refresh.run_refresh(
                db_path=db_path,
                days=[day_str],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=fixture_path,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=refresh.DEFAULT_MAX_BYTES,
                allow_empty_overwrite=False,
            )

            batch_con = duckdb.connect(str(db_path), read_only=True)
            try:
                batch_rows = batch_con.execute(
                    """
                    SELECT analytics_day, rollup_grain, page_kind, page_slug, page_topic, views, unique_visitors
                    FROM blog_analytics_daily
                    ORDER BY analytics_day, rollup_grain, page_kind, page_topic, page_slug
                    """
                ).fetchall()
            finally:
                batch_con.close()

        with mock_loki.run_mock_loki(records, "proj") as mock_url:
            with mock.patch.dict(
                os.environ,
                {"LOKI_ADDR": mock_url, "LOKI_ORG_ID": "proj", "LOKI_BEARER_TOKEN": ""},
            ):
                live_con = duckdb.connect(":memory:")
                try:
                    live_con.execute("SET TimeZone = 'UTC';")
                    live_con.execute(sql_text)
                    live_rows = live_con.execute(
                        """
                        SELECT analytics_day, rollup_grain, page_kind, page_slug, page_topic, views, unique_visitors
                        FROM blog_analytics_daily_live
                        ORDER BY analytics_day, rollup_grain, page_kind, page_topic, page_slug
                        """
                    ).fetchall()
                finally:
                    live_con.close()

        self.assertEqual(batch_rows, live_rows)

    def test_refresh_fixture_counts_idempotency_no_wipe_and_retention(self) -> None:
        refresh = load_refresh_module()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "analytics.duckdb"

            summary1 = refresh.run_refresh(
                db_path=db_path,
                days=[],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=FIXTURE_JSONL,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=refresh.DEFAULT_MAX_BYTES,
                allow_empty_overwrite=False,
            )
            self.assertEqual(summary1.days_refreshed, ["2026-11-25", "2026-11-26"])
            self.assertEqual(summary1.rows_written, 13)
            self.assertFalse(Path(f"{db_path}.wal").exists())
            with db_path.open("rb") as fh:
                hdr = fh.read(20)
            self.assertEqual(hdr[8:12], b"DUCK")
            self.assertEqual(struct.unpack("<Q", hdr[12:20])[0], 68)
            mtime1 = db_path.stat().st_mtime_ns

            summary2 = refresh.run_refresh(
                db_path=db_path,
                days=[],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=FIXTURE_JSONL,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=refresh.DEFAULT_MAX_BYTES,
                allow_empty_overwrite=False,
            )
            self.assertEqual(summary2.rows_written, 13)
            stat2 = db_path.stat()
            self.assertGreater(stat2.st_mtime_ns, mtime1)

            empty_fixture = tmp / "empty.jsonl"
            empty_fixture.write_text("", encoding="utf-8")
            summary_empty = refresh.run_refresh(
                db_path=db_path,
                days=["2026-11-25"],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=empty_fixture,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=refresh.DEFAULT_MAX_BYTES,
                allow_empty_overwrite=False,
            )
            self.assertEqual(summary_empty.days_skipped_empty, ["2026-11-25"])
            stat_after_empty = db_path.stat()
            self.assertEqual(stat_after_empty.st_mtime_ns, stat2.st_mtime_ns)
            self.assertEqual(stat_after_empty.st_ino, stat2.st_ino)

            con = duckdb.connect(str(db_path), read_only=True)
            try:
                rows = con.execute(
                    """
                    SELECT analytics_day::VARCHAR, rollup_grain, page_kind, page_slug, page_topic, views, unique_visitors
                    FROM blog_analytics_daily
                    ORDER BY analytics_day, rollup_grain, page_kind, page_topic, page_slug
                    """
                ).fetchall()
                expected = [
                    ("2026-11-25", "all_posts", "post", "", "", 4, 2),
                    ("2026-11-25", "home", "home", "", "", 3, 2),
                    ("2026-11-25", "post", "post", "first-footprint", "cloud-native", 2, 2),
                    ("2026-11-25", "post", "post", "second-footprint", "cloud-native", 1, 1),
                    ("2026-11-25", "post", "post", "k8s-notes", "kubernetes", 1, 1),
                    ("2026-11-25", "site", "site", "", "", 7, 3),
                    ("2026-11-25", "topic", "post", "", "cloud-native", 3, 2),
                    ("2026-11-25", "topic", "post", "", "kubernetes", 1, 1),
                    ("2026-11-26", "all_posts", "post", "", "", 1, 1),
                    ("2026-11-26", "home", "home", "", "", 1, 1),
                    ("2026-11-26", "post", "post", "k8s-notes", "kubernetes", 1, 1),
                    ("2026-11-26", "site", "site", "", "", 2, 1),
                    ("2026-11-26", "topic", "post", "", "kubernetes", 1, 1),
                ]
                self.assertEqual(rows, expected)

                dashboard = json.loads(DASHBOARD_JSON.read_text(encoding="utf-8"))
                panel_results: dict[str, list[tuple[object, ...]]] = {}
                for panel in dashboard["panels"]:
                    for target in panel["targets"]:
                        sql = (
                            target["rawSql"]
                            .replace("$__timeFrom()", "'2026-11-25T00:00:00Z'")
                            .replace("$__timeTo()", "'2026-11-26T23:59:59Z'")
                        )
                        key = f"{panel['title']}::{target['refId']}"
                        panel_results[key] = con.execute(sql).fetchall()

                self.assertEqual(
                    panel_results["Site Daily Views & Unique Visitors::A"],
                    [
                        (dt.datetime(2026, 11, 25, 0, 0), 7, 3),
                        (dt.datetime(2026, 11, 26, 0, 0), 2, 1),
                    ],
                )
                self.assertEqual(
                    panel_results["Top Posts::A"],
                    [
                        ("first-footprint", "cloud-native", 2, 1.0, 2),
                        ("k8s-notes", "kubernetes", 2, 1.0, 1),
                        ("second-footprint", "cloud-native", 1, 0.5, 1),
                    ],
                )
                self.assertEqual(
                    panel_results["Topic Breakdown::A"],
                    [
                        ("cloud-native", 3, 2),
                        ("kubernetes", 2, 1),
                    ],
                )
                self.assertEqual(
                    panel_results["Topic Breakdown \u2014 Daily Unique Visitors::A"],
                    [
                        (dt.datetime(2026, 11, 25, 0, 0), "cloud-native", 2),
                        (dt.datetime(2026, 11, 25, 0, 0), "kubernetes", 1),
                        (dt.datetime(2026, 11, 26, 0, 0), "kubernetes", 1),
                    ],
                )
                self.assertEqual(
                    panel_results["Page Kinds::A"],
                    [
                        (dt.datetime(2026, 11, 25, 0, 0), "home views", 3),
                        (dt.datetime(2026, 11, 25, 0, 0), "post views", 4),
                        (dt.datetime(2026, 11, 26, 0, 0), "home views", 1),
                        (dt.datetime(2026, 11, 26, 0, 0), "post views", 1),
                    ],
                )
                self.assertEqual(
                    panel_results["Page Kinds::B"],
                    [
                        (dt.datetime(2026, 11, 25, 0, 0), "home unique visitors", 2),
                        (dt.datetime(2026, 11, 25, 0, 0), "post unique visitors", 2),
                        (dt.datetime(2026, 11, 26, 0, 0), "home unique visitors", 1),
                        (dt.datetime(2026, 11, 26, 0, 0), "post unique visitors", 1),
                    ],
                )
            finally:
                con.close()

            big_db = tmp / "retention.duckdb"
            big_rollups: dict[str, list[tuple[dt.date, str, str, str, str, int, int]]] = {}
            for day_str in ("2026-11-23", "2026-11-24", "2026-11-25"):
                d_obj = dt.date.fromisoformat(day_str)
                big_rollups[day_str] = [
                    (d_obj, "post", "post", f"{day_str}-post-{i:05d}-" + ("x" * 120), "cloud-native", 1, 1)
                    for i in range(6000)
                ]
            unbounded = refresh.write_daily_rollups(
                db_path=big_db,
                day_rollups=big_rollups,
                storage_version="v1.5.0",
                max_bytes=refresh.DEFAULT_MAX_BYTES,
                allow_empty_overwrite=False,
            )
            self.assertEqual(unbounded.days_pruned, [])
            pruned = refresh.write_daily_rollups(
                db_path=big_db,
                day_rollups={},
                storage_version="v1.5.0",
                max_bytes=unbounded.db_bytes - 1,
                allow_empty_overwrite=False,
            )
            self.assertTrue(pruned.days_pruned)
            self.assertIn("2026-11-23", pruned.days_pruned)
            self.assertLess(pruned.db_bytes, unbounded.db_bytes)

            surv_con = duckdb.connect(str(big_db), read_only=True)
            try:
                counts_by_day = surv_con.execute(
                    """
                    SELECT analytics_day::VARCHAR, COUNT(*)
                    FROM blog_analytics_daily
                    GROUP BY analytics_day
                    ORDER BY analytics_day
                    """
                ).fetchall()
                self.assertNotIn("2026-11-23", [row[0] for row in counts_by_day])
                self.assertIn(("2026-11-25", 6000), counts_by_day)
            finally:
                surv_con.close()

    def test_retention_compacts_bloat_before_pruning_and_rejects_non_positive_max_bytes(self) -> None:
        refresh = load_refresh_module()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "bloat.duckdb"

            first = refresh.run_refresh(
                db_path=db_path,
                days=[],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=FIXTURE_JSONL,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=1_000_000,
                allow_empty_overwrite=False,
            )
            self.assertEqual(first.days_pruned, [])
            self.assertLessEqual(first.db_bytes, 1_000_000)

            second = refresh.run_refresh(
                db_path=db_path,
                days=[],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=FIXTURE_JSONL,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=1_000_000,
                allow_empty_overwrite=False,
            )
            self.assertEqual(second.days_pruned, [])
            self.assertLessEqual(second.db_bytes, 1_000_000)

            con = duckdb.connect(str(db_path), read_only=True)
            try:
                days = [
                    r[0]
                    for r in con.execute(
                        "SELECT DISTINCT analytics_day::VARCHAR FROM blog_analytics_daily ORDER BY 1"
                    ).fetchall()
                ]
                self.assertEqual(days, ["2026-11-25", "2026-11-26"])
            finally:
                con.close()

            single_day_db = tmp / "single.duckdb"
            for _ in range(2):
                single = refresh.run_refresh(
                    db_path=single_day_db,
                    days=["2026-11-25"],
                    loki_url=None,
                    loki_tenant="proj",
                    fixture_path=FIXTURE_JSONL,
                    selector=refresh.DEFAULT_SELECTOR,
                    limit=2000,
                    spillover_minutes=60,
                    storage_version="v1.5.0",
                    max_bytes=1_000_000,
                    allow_empty_overwrite=False,
                )
            self.assertEqual(single.days_pruned, [])
            self.assertLessEqual(single.db_bytes, 1_000_000)

            for bad_max in (0, -1):
                with self.assertRaises(ValueError):
                    refresh.write_daily_rollups(
                        db_path=db_path,
                        day_rollups={},
                        storage_version="v1.5.0",
                        max_bytes=bad_max,
                        allow_empty_overwrite=False,
                    )
                with self.assertRaises(ValueError):
                    refresh.run_refresh(
                        db_path=db_path,
                        days=[],
                        loki_url=None,
                        loki_tenant="proj",
                        fixture_path=FIXTURE_JSONL,
                        selector=refresh.DEFAULT_SELECTOR,
                        limit=2000,
                        spillover_minutes=60,
                        storage_version="v1.5.0",
                        max_bytes=bad_max,
                        allow_empty_overwrite=False,
                    )

    def test_adaptive_window_splitting_and_fail_loud_on_unsplittable_limit(self) -> None:
        refresh = load_refresh_module()
        mock_loki = load_mock_loki_module()

        day_str = "2026-11-25"
        start_dt = dt.datetime(2026, 11, 25, 0, 0, 0, tzinfo=dt.timezone.utc)
        records: list[object] = []
        for idx in range(2500):
            ts_dt = start_dt + dt.timedelta(seconds=idx * 10)
            ts_iso = ts_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            ns = mock_loki.parse_rfc3339_ns(ts_iso)
            assert ns is not None
            line = make_event_line(
                event_id=f"00000000-0000-4000-8000-{idx:012d}",
                analytics_day=day_str,
                visitor_id=f"{idx:032x}",
                page_kind="home",
                time_str=ts_iso,
            )
            records.append(mock_loki.FixtureRecord(ts_ns=ns, stream=dict(mock_loki.DEFAULT_STREAM), line=line))

        captured: list[dict[str, object]] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "split.duckdb"
            with mock_loki.run_mock_loki(
                records,
                expected_tenant="proj",
                max_entries_limit_per_query=2000,
                max_query_length_ns=24 * 3600 * 1_000_000_000,
                captured_requests=captured,
            ) as mock_url:
                summary = refresh.execute_against_loki(
                    db_path=db_path,
                    days=[day_str],
                    loki_url=mock_url,
                    loki_tenant="proj",
                    selector=refresh.DEFAULT_SELECTOR,
                    limit=2000,
                    spillover_minutes=60,
                    storage_version="v1.5.0",
                    max_bytes=refresh.DEFAULT_MAX_BYTES,
                    allow_empty_overwrite=False,
                    allow_env_auth=False,
                )

            self.assertEqual(summary.rows_written, 2)
            self.assertGreater(len(captured), 3)
            self.assertTrue(all(int(req["limit"]) <= 2000 for req in captured))

            con = duckdb.connect(str(db_path), read_only=True)
            try:
                site_row = con.execute(
                    "SELECT views, unique_visitors FROM blog_analytics_daily WHERE rollup_grain = 'site'"
                ).fetchone()
                self.assertEqual(site_row, (2500, 2500))
            finally:
                con.close()

            same_ms_ns = mock_loki.parse_rfc3339_ns("2026-11-25T10:00:00.000Z")
            assert same_ms_ns is not None
            dense_records = [
                mock_loki.FixtureRecord(
                    ts_ns=same_ms_ns,
                    stream=dict(mock_loki.DEFAULT_STREAM),
                    line=make_event_line(
                        event_id=f"10000000-0000-4000-8000-{idx:012d}",
                        analytics_day=day_str,
                        visitor_id=f"{idx:032x}",
                        page_kind="home",
                        time_str="2026-11-25T10:00:00.000Z",
                    ),
                )
                for idx in range(10)
            ]
            with mock_loki.run_mock_loki(dense_records, expected_tenant="proj") as dense_url:
                with self.assertRaises(RuntimeError):
                    refresh.execute_against_loki(
                        db_path=db_path,
                        days=[day_str],
                        loki_url=dense_url,
                        loki_tenant="proj",
                        selector=refresh.DEFAULT_SELECTOR,
                        limit=5,
                        spillover_minutes=60,
                        storage_version="v1.5.0",
                        max_bytes=refresh.DEFAULT_MAX_BYTES,
                        allow_empty_overwrite=False,
                        allow_env_auth=False,
                    )

            con = duckdb.connect(str(db_path), read_only=True)
            try:
                site_row_after = con.execute(
                    "SELECT views, unique_visitors FROM blog_analytics_daily WHERE rollup_grain = 'site'"
                ).fetchone()
                self.assertEqual(site_row_after, (2500, 2500))
            finally:
                con.close()

    def test_fixture_does_not_leak_ambient_auth_and_live_mode_config_secret(self) -> None:
        refresh = load_refresh_module()
        mock_loki = load_mock_loki_module()
        records = mock_loki.load_fixture_records(FIXTURE_JSONL)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "auth.duckdb"
            captured_fixture: list[dict[str, object]] = []

            ambient_env = {
                "LOKI_ADDR": "http://127.0.0.1:9",
                "LOKI_ORG_ID": "wrong-tenant",
                "LOKI_BEARER_TOKEN": "ambient-secret-token",
                "LOKI_USERNAME": "ambient-user",
                "LOKI_PASSWORD": "ambient-password",
            }
            with mock.patch.dict(os.environ, ambient_env):
                with mock_loki.run_mock_loki(
                    records,
                    expected_tenant="proj",
                    captured_requests=captured_fixture,
                ) as mock_url:
                    refresh.execute_against_loki(
                        db_path=db_path,
                        days=["2026-11-25"],
                        loki_url=mock_url,
                        loki_tenant="proj",
                        selector=refresh.DEFAULT_SELECTOR,
                        limit=2000,
                        spillover_minutes=60,
                        storage_version="v1.5.0",
                        max_bytes=refresh.DEFAULT_MAX_BYTES,
                        allow_empty_overwrite=False,
                        allow_env_auth=False,
                    )
                self.assertEqual(os.environ["LOKI_ADDR"], "http://127.0.0.1:9")
                self.assertEqual(os.environ["LOKI_ORG_ID"], "wrong-tenant")

            self.assertTrue(captured_fixture)
            for req in captured_fixture:
                headers = {k.lower(): v for k, v in req["headers"].items()}
                self.assertNotIn("authorization", headers)
                self.assertEqual(headers.get("x-scope-orgid"), "proj")

            captured_live: list[dict[str, object]] = []
            live_db = tmp / "live.duckdb"
            with mock.patch.dict(
                os.environ,
                {"LOKI_BEARER_TOKEN": "live-bearer-token", "LOKI_USERNAME": "", "LOKI_PASSWORD": ""},
            ):
                with mock_loki.run_mock_loki(
                    records,
                    expected_tenant="proj",
                    captured_requests=captured_live,
                ) as live_url:
                    summary = refresh.run_refresh(
                        db_path=live_db,
                        days=[],
                        loki_url=live_url,
                        loki_tenant="proj",
                        fixture_path=None,
                        selector=refresh.DEFAULT_SELECTOR,
                        limit=2000,
                        spillover_minutes=60,
                        storage_version="v1.5.0",
                        max_bytes=refresh.DEFAULT_MAX_BYTES,
                        allow_empty_overwrite=False,
                    )
            self.assertEqual(summary.days_requested, refresh.default_live_days())
            self.assertTrue(captured_live)
            for req in captured_live:
                headers = {k.lower(): v for k, v in req["headers"].items()}
                self.assertEqual(headers.get("authorization"), "Bearer live-bearer-token")
                self.assertEqual(headers.get("x-scope-orgid"), "proj")

            unauth_db = tmp / "unauth.duckdb"
            with mock_loki.run_mock_loki(records, expected_tenant="expected-proj") as unauth_url:
                with self.assertRaises(duckdb.Error):
                    refresh.execute_against_loki(
                        db_path=unauth_db,
                        days=["2026-11-25"],
                        loki_url=unauth_url,
                        loki_tenant="wrong-proj",
                        selector=refresh.DEFAULT_SELECTOR,
                        limit=2000,
                        spillover_minutes=60,
                        storage_version="v1.5.0",
                        max_bytes=refresh.DEFAULT_MAX_BYTES,
                        allow_empty_overwrite=False,
                        allow_env_auth=False,
                    )
            self.assertFalse(unauth_db.exists())

    def test_allow_empty_overwrite_and_stale_wal_handling(self) -> None:
        refresh = load_refresh_module()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "overwrite.duckdb"
            refresh.run_refresh(
                db_path=db_path,
                days=[],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=FIXTURE_JSONL,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=refresh.DEFAULT_MAX_BYTES,
                allow_empty_overwrite=False,
            )

            stale_wal = Path(f"{db_path}.wal")
            stale_wal.write_bytes(b"")

            empty_fixture = tmp / "empty.jsonl"
            empty_fixture.write_text("", encoding="utf-8")
            summary = refresh.run_refresh(
                db_path=db_path,
                days=["2026-11-25"],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=empty_fixture,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=refresh.DEFAULT_MAX_BYTES,
                allow_empty_overwrite=True,
            )
            self.assertEqual(summary.days_refreshed, ["2026-11-25"])
            self.assertFalse(stale_wal.exists())
            self.assertFalse(Path(f"{db_path}.wal.wal").exists())

            con = duckdb.connect(str(db_path), read_only=True)
            try:
                days = [
                    r[0]
                    for r in con.execute(
                        "SELECT DISTINCT analytics_day::VARCHAR FROM blog_analytics_daily ORDER BY 1"
                    ).fetchall()
                ]
                self.assertEqual(days, ["2026-11-26"])
            finally:
                con.close()

    def test_cli_boundary_validation_and_rfc3339_parsing(self) -> None:
        refresh = load_refresh_module()
        mock_loki = load_mock_loki_module()

        self.assertEqual(
            mock_loki.parse_rfc3339_ns("1970-01-01t00:00:01.123456789z"),
            1_123_456_789,
        )
        self.assertIsNone(mock_loki.parse_rfc3339_ns("2026-02-30T00:00:00Z"))
        self.assertIsNone(mock_loki.parse_rfc3339_ns("not-a-timestamp"))

        with mock.patch.dict(os.environ, {"LOKI_ORG_ID": ""}):
            args = refresh.build_parser().parse_args([])
            self.assertEqual(args.loki_tenant, "proj")
            self.assertEqual(args.limit, 2000)

        windows_large = refresh.day_windows("2026-11-25", 1500)
        self.assertEqual(len(windows_large), 5)
        for win_start, win_end in windows_large:
            self.assertLessEqual(win_end - win_start, dt.timedelta(hours=12))

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            db_path = tmp / "cli.duckdb"
            stdout_buf = io.StringIO()
            with mock.patch("sys.stdout", stdout_buf):
                rc = refresh.main(
                    [
                        "--fixture",
                        str(FIXTURE_JSONL),
                        "--db",
                        str(db_path),
                        "--spillover-minutes",
                        "1500",
                        "--print-summary",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload["days_refreshed"], ["2026-11-25", "2026-11-26"])
            self.assertEqual(payload["rows_written"], 13)
            self.assertEqual(payload["storage_version"], "v1.5.0")

            for bad_argv in (
                ["--fixture", str(FIXTURE_JSONL), "--db", str(db_path), "--day", "2026/11/25"],
                ["--fixture", str(FIXTURE_JSONL), "--db", str(db_path), "--limit", "0"],
                ["--fixture", str(FIXTURE_JSONL), "--db", str(db_path), "--spillover-minutes", "-1"],
                ["--fixture", str(FIXTURE_JSONL), "--db", str(db_path), "--max-bytes", "0"],
            ):
                with self.assertRaises(ValueError):
                    refresh.main(bad_argv)

    def test_spillover_isolation_and_negative_contract_filters(self) -> None:
        refresh = load_refresh_module()
        mock_loki = load_mock_loki_module()

        records_lines = [
            json.dumps(
                {
                    "loki_ts": "2026-11-26T00:05:00Z",
                    "stream": dict(mock_loki.DEFAULT_STREAM),
                    "line": make_event_line(
                        event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc1",
                        analytics_day="2026-11-26",
                        visitor_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        page_kind="home",
                        time_str="2026-11-26T00:04:59Z",
                    ),
                }
            ),
            make_event_line(
                event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc2",
                analytics_day="2026-11-25",
                visitor_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                page_kind="home",
                time_str="2026-11-25T10:00:00Z",
                service_name="other-service",
            ),
            make_event_line(
                event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc3",
                analytics_day="2026-11-25",
                visitor_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                page_kind="home",
                time_str="2026-11-25T10:01:00Z",
                event_version=2,
            ),
            make_event_line(
                event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc4",
                analytics_day="2026-11-25",
                visitor_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                page_kind="home",
                time_str="2026-11-25T10:02:00Z",
                service_version="",
            ),
            make_event_line(
                event_id="not-a-uuid",
                analytics_day="2026-11-25",
                visitor_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                page_kind="home",
                time_str="2026-11-25T10:03:00Z",
            ),
            make_event_line(
                event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc5",
                analytics_day="2026-11-25",
                visitor_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                page_kind="home",
                time_str="2026-11-25T10:04:00Z",
                page_slug="bad-home-slug",
            ),
            make_event_line(
                event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc6",
                analytics_day="2026-11-25",
                visitor_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                page_kind="post",
                time_str="2026-11-25T10:05:00Z",
                page_topic="cloud-native",
            ),
            make_event_line(
                event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc7",
                analytics_day="2026-11-25",
                visitor_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                page_kind="post",
                time_str="2026-11-25T10:06:00Z",
                page_slug="missing-topic",
            ),
            make_event_line(
                event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc8",
                analytics_day="2026-11-25",
                visitor_id="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                page_kind="home",
                time_str="2026-11-25T10:07:00Z",
            ),
            make_event_line(
                event_id="cccccccc-cccc-4ccc-8ccc-ccccccccccc9",
                analytics_day="2026-11-25",
                visitor_id="dddddddddddddddddddddddddddddddd",
                page_kind="home",
                time_str="2026-11-25T10:08:00Z",
            ),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            fixture_path = tmp / "contract.jsonl"
            fixture_path.write_text("\n".join(records_lines) + "\n", encoding="utf-8")
            db_path = tmp / "contract.duckdb"
            refresh.run_refresh(
                db_path=db_path,
                days=["2026-11-25"],
                loki_url=None,
                loki_tenant="proj",
                fixture_path=fixture_path,
                selector=refresh.DEFAULT_SELECTOR,
                limit=2000,
                spillover_minutes=60,
                storage_version="v1.5.0",
                max_bytes=refresh.DEFAULT_MAX_BYTES,
                allow_empty_overwrite=False,
            )

            con = duckdb.connect(str(db_path), read_only=True)
            try:
                rows = con.execute(
                    """
                    SELECT analytics_day::VARCHAR, rollup_grain, page_kind, views, unique_visitors
                    FROM blog_analytics_daily
                    ORDER BY analytics_day, rollup_grain
                    """
                ).fetchall()
                self.assertEqual(
                    rows,
                    [
                        ("2026-11-25", "home", "home", 1, 1),
                        ("2026-11-25", "site", "site", 1, 1),
                    ],
                )
            finally:
                con.close()

    def test_views_sql_backward_scan_retains_latest_today_events_over_2000(self) -> None:
        mock_loki = load_mock_loki_module()
        sql_text = VIEWS_SQL.read_text(encoding="utf-8")
        now_utc = dt.datetime.now(dt.timezone.utc)
        today_date = now_utc.date()
        yesterday_date = today_date - dt.timedelta(days=1)
        today_midnight = dt.datetime.combine(today_date, dt.time(0, 0), tzinfo=dt.timezone.utc)
        yesterday_start = today_midnight - dt.timedelta(minutes=30)

        records = []
        for idx in range(2050):
            ts_dt = yesterday_start + dt.timedelta(milliseconds=idx * 500)
            ts_iso = ts_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ns = mock_loki.parse_rfc3339_ns(ts_iso)
            assert ns is not None
            records.append(
                mock_loki.FixtureRecord(
                    ts_ns=ns,
                    stream=dict(mock_loki.DEFAULT_STREAM),
                    line=make_event_line(
                        event_id=f"dddddddd-dddd-4ddd-8ddd-{idx:012d}",
                        analytics_day=yesterday_date.isoformat(),
                        visitor_id=f"{idx:032x}",
                        page_kind="home",
                        time_str=ts_iso,
                    ),
                )
            )

        for idx in range(2):
            ts_dt = today_midnight + dt.timedelta(milliseconds=(idx + 1) * 100)
            ts_iso = ts_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            ns = mock_loki.parse_rfc3339_ns(ts_iso)
            assert ns is not None
            records.append(
                mock_loki.FixtureRecord(
                    ts_ns=ns,
                    stream=dict(mock_loki.DEFAULT_STREAM),
                    line=make_event_line(
                        event_id=f"eeeeeeee-eeee-4eee-8eee-{idx:012d}",
                        analytics_day=today_date.isoformat(),
                        visitor_id=f"{(idx + 5000):032x}",
                        page_kind="home",
                        time_str=ts_iso,
                    ),
                )
            )

        with mock_loki.run_mock_loki(records, "proj", max_entries_limit_per_query=2000) as mock_url:
            with mock.patch.dict(
                os.environ,
                {"LOKI_ADDR": mock_url, "LOKI_ORG_ID": "proj", "LOKI_BEARER_TOKEN": ""},
            ):
                con = duckdb.connect(":memory:")
                try:
                    con.execute("SET TimeZone = 'UTC';")
                    con.execute(sql_text)
                    rows = con.execute(
                        """
                        SELECT analytics_day, rollup_grain, views, unique_visitors
                        FROM blog_analytics_daily_live
                        ORDER BY rollup_grain
                        """
                    ).fetchall()
                    self.assertEqual(
                        rows,
                        [
                            (today_date, "home", 2, 2),
                            (today_date, "site", 2, 2),
                        ],
                    )
                finally:
                    con.close()

    def test_symlink_rejection_and_dangling_symlink_cleanup(self) -> None:
        refresh = load_refresh_module()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            real_target = tmp / "real.duckdb"
            real_target.write_bytes(b"")

            sym_db = tmp / "sym.duckdb"
            sym_db.symlink_to(real_target)
            with self.assertRaises(RuntimeError):
                refresh.main(["--fixture", str(FIXTURE_JSONL), "--db", str(sym_db)])
            with self.assertRaises(RuntimeError):
                refresh.write_daily_rollups(
                    db_path=sym_db,
                    day_rollups={},
                    storage_version="v1.5.0",
                    max_bytes=refresh.DEFAULT_MAX_BYTES,
                    allow_empty_overwrite=False,
                )

            wal_target_db = tmp / "wal_sym.duckdb"
            sym_wal = Path(f"{wal_target_db}.wal")
            sym_wal.symlink_to(tmp / "nonexistent-wal")
            with self.assertRaises(RuntimeError):
                refresh.write_daily_rollups(
                    db_path=wal_target_db,
                    day_rollups={},
                    storage_version="v1.5.0",
                    max_bytes=refresh.DEFAULT_MAX_BYTES,
                    allow_empty_overwrite=False,
                )

            lock_target_db = tmp / "lock_sym.duckdb"
            sym_lock = tmp / f"{lock_target_db.name}.lock"
            sym_lock.symlink_to(tmp / "nonexistent-lock")
            with self.assertRaises(OSError):
                refresh.write_daily_rollups(
                    db_path=lock_target_db,
                    day_rollups={},
                    storage_version="v1.5.0",
                    max_bytes=refresh.DEFAULT_MAX_BYTES,
                    allow_empty_overwrite=False,
                )

            dangling = tmp / "dangling.wal"
            dangling.symlink_to(tmp / "missing-target")
            self.assertTrue(dangling.is_symlink())
            refresh.unlink_if_exists(dangling)
            self.assertFalse(dangling.is_symlink())

    def test_readme_and_validation_doc_requirements(self) -> None:
        readme_text = ANALYTICS_README.read_text(encoding="utf-8")
        self.assertIn("DEPLOY REQUIRES NINUX'S EXPLICIT OK.", readme_text)
        self.assertIn("256 MiB", readme_text)
        self.assertIn("motherduck-duckdb-datasource", readme_text)
        self.assertIn("3464c8ee0a60eb49bdbd778caf103112dd710a234aa26e429faf813f449a8a57", readme_text)
        self.assertIn("initSql", readme_text)
        self.assertIn("duckdb==2.0.1", readme_text)
        self.assertIn("storage_compatibility_version", readme_text)
        self.assertNotIn("--limit <= 2000", readme_text)

        val_text = VALIDATION_DOC.read_text(encoding="utf-8")
        self.assertIn("duckdb==2.0.1", val_text)
        self.assertIn("motherduck-duckdb-datasource", val_text)
        self.assertIn("2026-11-25", val_text)
        self.assertNotIn("--limit <= 2000", val_text)

    def test_no_latest_tags(self) -> None:
        forbidden_tag = ":" + "latest"
        for path in (VIEWS_SQL, REFRESH_PY, MOCK_LOKI_PY, DATASOURCE_YML, DASHBOARD_JSON, THIS_TEST):
            self.assertTrue(path.is_file(), f"Missing artifact: {path}")
            self.assertNotIn(forbidden_tag, path.read_text(encoding="utf-8").lower())

        image_ref_re = re.compile(r"[a-zA-Z0-9._/-]+:[A-Za-z0-9._-]*latest\b", re.IGNORECASE)
        for md_path in (ANALYTICS_README, VALIDATION_DOC):
            self.assertTrue(md_path.is_file(), f"Missing doc: {md_path}")
            self.assertIsNone(image_ref_re.search(md_path.read_text(encoding="utf-8")))

    def test_no_secrets_in_slice_files(self) -> None:
        secret_patterns = [
            re.compile("ghp_" + "[a-zA-Z0-9]{36}"),
            re.compile("github_" + "pat_[a-zA-Z0-9_]{82}"),
            re.compile("gho_" + "[a-zA-Z0-9]{36}"),
            re.compile("-----BEGIN " + "(?:RSA|EC|DSA|OPENSSH|PGP|ENCRYPTED)? ?PRIVATE KEY-----"),
            re.compile("AIza" + "[-0-9A-Za-z_]{35}"),
            re.compile("AKIA" + "[0-9A-Z]{16}"),
            re.compile("eyJ[-A-Za-z0-9_]{10,}\\." + "eyJ[-A-Za-z0-9_]{10,}\\." + "[-A-Za-z0-9_]{10,}"),
            re.compile('"auth"\\s*:\\s*"(?!CHANGE_ME|PLACEHOLDER|example)'),
        ]
        slice_files = [
            VIEWS_SQL,
            REFRESH_PY,
            MOCK_LOKI_PY,
            ANALYTICS_README,
            DATASOURCE_YML,
            DASHBOARD_JSON,
            FIXTURE_JSONL,
            VALIDATION_DOC,
            THIS_TEST,
        ]
        for path in slice_files:
            content = path.read_text(encoding="utf-8")
            for pat in secret_patterns:
                self.assertIsNone(pat.search(content), f"Secret pattern {pat.pattern} matched in {path}")

    def test_no_comments_in_code_constitution_v240(self) -> None:
        self.assertEqual(find_sql_comments(VIEWS_SQL.read_text(encoding="utf-8")), [])
        self.assertEqual(find_yaml_comments(DATASOURCE_YML.read_text(encoding="utf-8")), [])
        self.assertEqual(find_python_comments_and_docstrings(REFRESH_PY, allow_shebang=True), [])
        self.assertEqual(find_python_comments_and_docstrings(MOCK_LOKI_PY, allow_shebang=False), [])
        self.assertEqual(find_python_comments_and_docstrings(THIS_TEST, allow_shebang=False), [])
        dashboard = json.loads(DASHBOARD_JSON.read_text(encoding="utf-8"))
        for panel in dashboard["panels"]:
            for target in panel["targets"]:
                self.assertEqual(find_sql_comments(target["rawSql"]), [])

    def test_scanners_reject_invalid_inputs(self) -> None:
        self.assertEqual(find_sql_comments("SELECT '--ok', '/*ok*/' FROM t;"), [])
        self.assertEqual(find_sql_comments("SELECT 1 -- bad\n/* block */"), ["line comment (--)", "block comment (/*)"])
        self.assertEqual(find_yaml_comments("a: '# ok'\n"), [])
        self.assertEqual(find_yaml_comments("# bad\na: 1 # trailing\n"), [1, 2])
        self.assertEqual(find_python_comments_and_docstrings_in_source("#!/usr/bin/env python3\nx = 1\n", allow_shebang=True), [])
        self.assertTrue(find_python_comments_and_docstrings_in_source("x = 1 # bad\n"))
        self.assertTrue(find_python_comments_and_docstrings_in_source('def f():\n    """bad"""\n    return 1\n'))


if __name__ == "__main__":
    unittest.main()

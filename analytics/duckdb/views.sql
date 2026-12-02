INSTALL loki FROM community;
LOAD loki;

CREATE OR REPLACE SECRET loki (
    TYPE loki,
    PROVIDER env
);

CREATE OR REPLACE VIEW blog_analytics_events AS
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
    FROM loki_scan(
        '{topic="logs.proj.valid", k8s_namespace_name="proj-blog", k8s_container_name="blog-web", stream_kind="structured"} |= "blog.analytics"',
        secret := 'loki',
        start := -INTERVAL 24 HOUR,
        "limit" := 2000,
        direction := 'backward'
    )
)
SELECT
    event_id,
    analytics_day,
    event_time,
    event_version,
    service_version,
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
  AND analytics_day IS NOT NULL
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
) = 1;

CREATE OR REPLACE VIEW blog_analytics_daily_live AS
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
FROM blog_analytics_events
WHERE analytics_day = CAST(CURRENT_TIMESTAMP AT TIME ZONE 'UTC' AS DATE)
GROUP BY GROUPING SETS (
    (analytics_day),
    (analytics_day, page_kind),
    (analytics_day, page_kind, page_topic),
    (analytics_day, page_kind, page_slug, page_topic)
)
HAVING GROUPING(page_kind, page_slug, page_topic) IN (7, 3) OR page_kind = 'post';

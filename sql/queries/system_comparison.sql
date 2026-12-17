WITH latest AS (
    SELECT
        id,
        ROW_NUMBER() OVER (
            ORDER BY started_at_utc DESC, id DESC
        ) AS age
    FROM profiling_sessions
    WHERE profiler = 'systems'
    ORDER BY started_at_utc DESC, id DESC
    LIMIT 2
),
selected AS (
    SELECT s.*, latest.age
    FROM v_kernel_graph_stats s
    JOIN latest ON latest.id = s.session_id
),
ambiguous AS (
    SELECT kernel_group_key
    FROM selected
    GROUP BY session_id, kernel_group_key
    HAVING COUNT(DISTINCT kernel_id) > 1
),
pivoted AS (
    SELECT
        s.kernel_group_key,
        MAX(COALESCE(s.logical_kernel_name, s.short_name)) AS kernel,
        MAX(CASE WHEN s.age = 1 THEN s.calls END) AS calls_current,
        MAX(CASE WHEN s.age = 1 THEN s.total_ns END) AS total_current_ns,
        MAX(CASE WHEN s.age = 2 THEN s.total_ns END) AS total_baseline_ns,
        MAX(CASE WHEN s.age = 1 THEN s.avg_ns END) / 1e6 AS avg_current_ms,
        MAX(CASE WHEN s.age = 2 THEN s.avg_ns END) / 1e6 AS avg_baseline_ms,
        MAX(CASE WHEN s.age = 1 THEN s.p50_ns END) / 1e6 AS p50_current_ms,
        MAX(CASE WHEN s.age = 2 THEN s.p50_ns END) / 1e6 AS p50_baseline_ms,
        MAX(CASE WHEN s.age = 1 THEN s.p95_ns END) / 1e6 AS p95_current_ms,
        MAX(CASE WHEN s.age = 2 THEN s.p95_ns END) / 1e6 AS p95_baseline_ms
    FROM selected s
    WHERE s.kernel_group_key NOT IN (
        SELECT kernel_group_key FROM ambiguous
    )
    GROUP BY s.kernel_group_key
)
SELECT
    kernel,
    kernel_group_key,
    calls_current,
    ROUND(avg_baseline_ms, 3) AS avg_baseline_ms,
    ROUND(avg_current_ms, 3) AS avg_current_ms,
    ROUND(100 * (avg_current_ms / NULLIF(avg_baseline_ms, 0) - 1), 2)
        AS avg_change_pct,
    ROUND(100 * (p50_current_ms / NULLIF(p50_baseline_ms, 0) - 1), 2)
        AS p50_change_pct,
    ROUND(100 * (p95_current_ms / NULLIF(p95_baseline_ms, 0) - 1), 2)
        AS p95_change_pct,
    ROUND((avg_current_ms - avg_baseline_ms) * calls_current, 1)
        AS latency_impact_ms,
    ROUND(
        (
            CAST(total_current_ns AS DECIMAL(20, 0))
            - CAST(total_baseline_ns AS DECIMAL(20, 0))
        ) / 1e6,
        1
    ) AS total_delta_ms
FROM pivoted
ORDER BY ABS(latency_impact_ms) DESC;

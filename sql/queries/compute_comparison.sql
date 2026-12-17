WITH recent AS (
    SELECT
        id,
        ROW_NUMBER() OVER (
            ORDER BY started_at_utc DESC, id DESC
        ) AS age
    FROM profiling_sessions
    WHERE profiler = 'compute'
    ORDER BY started_at_utc DESC, id DESC
    LIMIT 2
),
compared AS (
    SELECT
        c.short_name AS kernel,
        c.invocation,
        c.section,
        c.metric_name,
        c.metric_unit,
        MAX(CASE WHEN r.age = 2 THEN c.metric_value END) AS baseline_value,
        MAX(CASE WHEN r.age = 1 THEN c.metric_value END) AS current_value
    FROM v_kernel_compute_metrics c
    JOIN recent r ON r.id = c.session_id
    GROUP BY
        c.short_name,
        c.invocation,
        c.section,
        c.metric_name,
        c.metric_unit
)
SELECT
    kernel,
    invocation,
    section,
    metric_name,
    metric_unit,
    baseline_value,
    current_value,
    ROUND(100 * (current_value / NULLIF(baseline_value, 0) - 1), 2) AS change_pct
FROM compared
ORDER BY kernel, invocation, section, metric_name;

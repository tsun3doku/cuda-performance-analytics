SELECT
    kernel,
    invocation,
    section,
    metric_name,
    metric_unit,
    baseline_value,
    current_value,
    ROUND(100 * (current_value / NULLIF(baseline_value, 0) - 1), 2) AS change_pct
FROM (
    SELECT
        c.kernel,
        c.invocation,
        c.section,
        c.metric_name,
        c.metric_unit,
        MAX(CASE WHEN c.session_id = (SELECT MIN(id) FROM sessions)
            THEN c.metric_value END) AS baseline_value,
        MAX(CASE WHEN c.session_id = (SELECT MAX(id) FROM sessions)
            THEN c.metric_value END) AS current_value
    FROM v_kernel_compute_metrics c
    JOIN (
        SELECT id FROM profiling_sessions
        WHERE profiler = 'compute'
        ORDER BY id DESC
        LIMIT 2
    ) AS sessions ON sessions.id = c.session_id
    GROUP BY c.kernel, c.invocation, c.section,
             c.metric_name, c.metric_unit
) AS compared
ORDER BY kernel, invocation, section, metric_name;

SELECT
    short_name AS kernel,
    invocation,
    section,
    metric_name,
    metric_value,
    metric_unit
FROM v_kernel_compute_metrics
WHERE session_id = (
    SELECT id
    FROM profiling_sessions
    WHERE profiler = 'compute'
    ORDER BY started_at_utc DESC, id DESC
    LIMIT 1
)
ORDER BY kernel, invocation, section, metric_name;

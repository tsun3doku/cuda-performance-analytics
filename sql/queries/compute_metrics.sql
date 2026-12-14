SELECT
    kernel,
    invocation,
    section,
    metric_name,
    metric_value,
    metric_unit
FROM v_kernel_compute_metrics
WHERE session_id = (
    SELECT MAX(id) FROM profiling_sessions WHERE profiler = 'compute'
)
ORDER BY kernel, invocation, section, metric_name;

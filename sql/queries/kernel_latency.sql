SELECT
    kernel_id,
    short_name AS kernel,
    calls,
    ROUND(avg_ns / 1e6, 3) AS avg_ms,
    ROUND(p50_ns / 1e6, 3) AS p50_ms,
    ROUND(p95_ns / 1e6, 3) AS p95_ms,
    ROUND(max_ns / 1e6, 3) AS max_ms
FROM v_kernel_graph_stats
WHERE session_id = (SELECT MAX(id) FROM profiling_sessions)
ORDER BY p95_ns DESC
LIMIT 25;

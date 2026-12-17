SELECT
    kernel_id,
    short_name AS kernel,
    calls,
    ROUND(total_ns / 1e6, 2) AS total_ms,
    ROUND(avg_ns / 1e6, 3) AS avg_ms,
    share_pct,
    ROW_NUMBER() OVER (ORDER BY total_ns DESC) AS time_rank
FROM v_kernel_graph_stats
WHERE session_id = (
    SELECT id
    FROM profiling_sessions
    WHERE profiler = 'systems'
    ORDER BY started_at_utc DESC, id DESC
    LIMIT 1
)
ORDER BY total_ns DESC
LIMIT 25;

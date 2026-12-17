CREATE OR REPLACE VIEW v_kernel_session_stats AS
SELECT
    s.session_id,
    k.id AS kernel_id,
    k.short_name,
    m.logical_kernel_id,
    lk.name AS logical_kernel_name,
    CASE
        WHEN m.logical_kernel_id IS NOT NULL
            THEN CONCAT('logical:', m.logical_kernel_id)
        ELSE CONCAT('kernel:', k.id)
    END AS kernel_group_key,
    s.calls,
    s.total_ns,
    s.total_ns / s.calls AS avg_ns,
    s.p50_ns,
    s.p95_ns,
    s.max_ns,
    ROUND(
        100 * s.total_ns /
        SUM(s.total_ns) OVER (PARTITION BY s.session_id),
        2
    ) AS share_pct
FROM kernel_session_stats s
JOIN kernels k ON k.id = s.kernel_id
LEFT JOIN kernel_group_members m ON m.kernel_id = k.id
LEFT JOIN logical_kernels lk ON lk.id = m.logical_kernel_id
WHERE s.scope = 'all';

CREATE OR REPLACE VIEW v_kernel_graph_stats AS
SELECT
    s.session_id,
    k.id AS kernel_id,
    k.short_name,
    m.logical_kernel_id,
    lk.name AS logical_kernel_name,
    CASE
        WHEN m.logical_kernel_id IS NOT NULL
            THEN CONCAT('logical:', m.logical_kernel_id)
        ELSE CONCAT('kernel:', k.id)
    END AS kernel_group_key,
    s.calls,
    s.total_ns,
    s.total_ns / s.calls AS avg_ns,
    s.p50_ns,
    s.p95_ns,
    s.max_ns,
    ROUND(
        100 * s.total_ns /
        SUM(s.total_ns) OVER (PARTITION BY s.session_id),
        2
    ) AS share_pct
FROM kernel_session_stats s
JOIN kernels k ON k.id = s.kernel_id
LEFT JOIN kernel_group_members m ON m.kernel_id = k.id
LEFT JOIN logical_kernels lk ON lk.id = m.logical_kernel_id
WHERE s.scope = 'graph';

CREATE OR REPLACE VIEW v_run_overview AS
SELECT
    r.id AS run_id,
    r.label AS run_label,
    a.name AS application,
    v.label AS variant_label,
    v.exe_sha256,
    r.device_id,
    s.id AS session_id,
    s.profiler,
    s.tool_version,
    s.started_at_utc,
    s.ended_at_utc,
    TIMESTAMPDIFF(MICROSECOND, s.started_at_utc, s.ended_at_utc)
        / 1000000.0 AS session_seconds,
    COALESCE(stats.executions, 0) AS executions,
    COALESCE(stats.graph_executions, 0) AS graph_executions,
    COALESCE(stats.total_ns, 0) / 1e6 AS total_kernel_ms,
    COALESCE(stats.graph_ns, 0) / 1e6 AS graph_kernel_ms
FROM benchmark_runs r
JOIN applications a ON a.id = r.application_id
JOIN variants v ON v.id = r.variant_id
JOIN profiling_sessions s ON s.run_id = r.id
LEFT JOIN (
    SELECT
        session_id,
        SUM(CASE WHEN scope = 'all' THEN calls ELSE 0 END) AS executions,
        SUM(CASE WHEN scope = 'graph' THEN calls ELSE 0 END) AS graph_executions,
        SUM(CASE WHEN scope = 'all' THEN total_ns ELSE 0 END) AS total_ns,
        SUM(CASE WHEN scope = 'graph' THEN total_ns ELSE 0 END) AS graph_ns
    FROM kernel_session_stats
    GROUP BY session_id
) stats ON stats.session_id = s.id;

CREATE OR REPLACE VIEW v_kernel_compute_metrics AS
SELECT
    p.session_id,
    p.systems_session_id,
    p.kernel_id,
    k.short_name,
    p.invocation,
    p.report_id,
    m.section,
    m.metric_name,
    m.metric_value,
    m.metric_unit
FROM kernel_profiles p
JOIN kernels k ON k.id = p.kernel_id
JOIN kernel_metrics m ON m.profile_id = p.id;

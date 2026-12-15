CREATE OR REPLACE VIEW v_kernel_session_stats AS
SELECT
    r.session_id,
    k.id AS kernel_id,
    k.short_name,
    m.logical_kernel_id,
    lk.name AS logical_kernel_name,
    CASE
        WHEN m.logical_kernel_id IS NOT NULL
            THEN CONCAT('logical:', m.logical_kernel_id)
        ELSE CONCAT('kernel:', k.id)
    END AS kernel_group_key,
    MAX(r.samples) AS calls,
    SUM(r.duration_ns) AS total_ns,
    AVG(r.duration_ns) AS avg_ns,
    MAX(CASE WHEN r.position = CEIL(0.50 * r.samples)
        THEN r.duration_ns END) AS p50_ns,
    MAX(CASE WHEN r.position = CEIL(0.95 * r.samples)
        THEN r.duration_ns END) AS p95_ns,
    MAX(r.duration_ns) AS max_ns,
    ROUND(100 * SUM(r.duration_ns)
          / SUM(SUM(r.duration_ns)) OVER (PARTITION BY r.session_id), 2) AS share_pct
FROM (
    SELECT
        e.session_id,
        e.kernel_id,
        e.duration_ns,
        ROW_NUMBER() OVER (
            PARTITION BY e.session_id, e.kernel_id
            ORDER BY e.duration_ns
        ) AS position,
        COUNT(*) OVER (
            PARTITION BY e.session_id, e.kernel_id
        ) AS samples
    FROM kernel_executions e
) r
JOIN kernels k ON k.id = r.kernel_id
LEFT JOIN kernel_group_members m ON m.kernel_id = k.id
LEFT JOIN logical_kernels lk ON lk.id = m.logical_kernel_id
GROUP BY
    r.session_id,
    k.id,
    k.short_name,
    m.logical_kernel_id,
    lk.name;

CREATE OR REPLACE VIEW v_kernel_graph_stats AS
SELECT
    r.session_id,
    k.id AS kernel_id,
    k.short_name,
    m.logical_kernel_id,
    lk.name AS logical_kernel_name,
    CASE
        WHEN m.logical_kernel_id IS NOT NULL
            THEN CONCAT('logical:', m.logical_kernel_id)
        ELSE CONCAT('kernel:', k.id)
    END AS kernel_group_key,
    MAX(r.samples) AS calls,
    SUM(r.duration_ns) AS total_ns,
    AVG(r.duration_ns) AS avg_ns,
    MAX(CASE WHEN r.position = CEIL(0.50 * r.samples)
        THEN r.duration_ns END) AS p50_ns,
    MAX(CASE WHEN r.position = CEIL(0.95 * r.samples)
        THEN r.duration_ns END) AS p95_ns,
    MAX(r.duration_ns) AS max_ns,
    ROUND(100 * SUM(r.duration_ns)
          / SUM(SUM(r.duration_ns)) OVER (PARTITION BY r.session_id), 2) AS share_pct
FROM (
    SELECT
        e.session_id,
        e.kernel_id,
        e.duration_ns,
        ROW_NUMBER() OVER (
            PARTITION BY e.session_id, e.kernel_id
            ORDER BY e.duration_ns
        ) AS position,
        COUNT(*) OVER (
            PARTITION BY e.session_id, e.kernel_id
        ) AS samples
    FROM kernel_executions e
    WHERE e.graph_id IS NOT NULL
) r
JOIN kernels k ON k.id = r.kernel_id
LEFT JOIN kernel_group_members m ON m.kernel_id = k.id
LEFT JOIN logical_kernels lk ON lk.id = m.logical_kernel_id
GROUP BY
    r.session_id,
    k.id,
    k.short_name,
    m.logical_kernel_id,
    lk.name;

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
    (SELECT COUNT(*) FROM kernel_executions e
        WHERE e.session_id = s.id) AS executions,
    (SELECT COUNT(*) FROM kernel_executions e
        WHERE e.session_id = s.id AND e.graph_id IS NOT NULL) AS graph_executions,
    (SELECT COALESCE(SUM(e.duration_ns), 0) FROM kernel_executions e
        WHERE e.session_id = s.id) / 1e6 AS total_kernel_ms,
    (SELECT COALESCE(SUM(e.duration_ns), 0) FROM kernel_executions e
        WHERE e.session_id = s.id AND e.graph_id IS NOT NULL) / 1e6 AS graph_kernel_ms
FROM benchmark_runs r
JOIN applications a ON a.id = r.application_id
JOIN variants v ON v.id = r.variant_id
JOIN profiling_sessions s ON s.run_id = r.id;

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

INSERT INTO schema_meta (id, version) VALUES (1, 3)
ON DUPLICATE KEY UPDATE version = VALUES(version);

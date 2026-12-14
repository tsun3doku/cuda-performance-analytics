import argparse
import hashlib
import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv

load_dotenv()

CHUNK = 1000


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def name_hash(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def read_metadata(capture, table: str) -> dict:
    result = {}
    for key, value in capture.execute(f"SELECT * FROM {table}"):
        result.setdefault(key, []).append(value)
    return result


def first(metadata: dict, key: str, default=None):
    values = metadata.get(key)
    return values[0] if values else default


def table_exists(capture, name: str) -> bool:
    return (
        capture.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def read_device(capture) -> tuple[str, str] | None:
    if not table_exists(capture, "TARGET_INFO_GPU"):
        return None
    row = capture.execute(
        "SELECT name, computeMajor, computeMinor FROM TARGET_INFO_GPU "
        "WHERE computeMajor > 0 ORDER BY id LIMIT 1"
    ).fetchone()
    if not row or not row[0]:
        return None
    return row[0], f"{row[1]}.{row[2]}"


def connect() -> mysql.connector.MySQLConnection:
    return mysql.connector.connect(
        host=os.getenv("MYSQL_HOST", "localhost"),
        port=int(os.getenv("MYSQL_PORT", "3306")),
        user=os.getenv("MYSQL_USER", "perf"),
        password=os.getenv("MYSQL_PASSWORD", ""),
        database=os.getenv("MYSQL_DATABASE", "cuda_perf_analytics"),
    )


SCHEMA_VERSION = 2
REQUIRED_TABLES = (
    "applications",
    "variants",
    "devices",
    "benchmark_runs",
    "profiling_sessions",
    "kernels",
    "kernel_executions",
    "graph_launches",
    "kernel_profiles",
    "kernel_metrics",
    "logical_kernels",
    "kernel_group_members",
    "schema_meta",
)
REQUIRED_VIEWS = (
    "v_kernel_session_stats",
    "v_kernel_graph_stats",
    "v_run_overview",
    "v_kernel_compute_metrics",
)


def validate_schema(database) -> str | None:
    cursor = database.cursor()
    cursor.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = DATABASE()"
    )
    tables = {row[0] for row in cursor.fetchall()}
    missing_tables = [
        name for name in REQUIRED_TABLES if name not in tables
    ]
    if missing_tables:
        return "missing tables: " + ", ".join(missing_tables)

    cursor.execute(
        "SELECT table_name FROM information_schema.views "
        "WHERE table_schema = DATABASE()"
    )
    views = {row[0] for row in cursor.fetchall()}
    missing_views = [name for name in REQUIRED_VIEWS if name not in views]
    if missing_views:
        return "missing views: " + ", ".join(missing_views)

    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.columns "
        "WHERE table_schema = DATABASE() AND table_name = 'kernel_profiles' "
        "AND column_name = 'report_id'"
    )
    if cursor.fetchone()[0] == 0:
        return "kernel_profiles.report_id is missing; run the migration"

    cursor.execute("SELECT version FROM schema_meta WHERE id = 1")
    row = cursor.fetchone()
    if row is None or int(row[0]) < SCHEMA_VERSION:
        current = "missing" if row is None else str(int(row[0]))
        return (
            f"schema version {current}, expected {SCHEMA_VERSION}"
        )
    return None


def ingest(
    sqlite_path: Path,
    app: str = "",
    variant_label: str = "",
    run_label: str = "",
    exe: Path | None = None,
    parameters: dict | None = None,
) -> int | None:
    sqlite_path = sqlite_path.expanduser().resolve()
    if not sqlite_path.is_file():
        print(f"error: file not found: {sqlite_path}")
        return None

    artifact_sha = sha256_file(sqlite_path)

    capture = sqlite3.connect(f"file:{sqlite_path.as_posix()}?mode=ro", uri=True)
    capture_meta = read_metadata(capture, "META_DATA_CAPTURE")
    export_meta = read_metadata(capture, "META_DATA_EXPORT")

    exe_path = exe
    if exe_path is None:
        command = first(capture_meta, "PROCESS_0:COMMAND")
        if command:
            exe_path = Path(command)
    if exe_path is None or not exe_path.is_file():
        print("error: executable not found; pass --exe explicitly")
        return None
    exe_path = exe_path.expanduser().resolve()
    exe_sha = sha256_file(exe_path)

    application = app or exe_path.stem
    tool_version = first(export_meta, "EXPORT_PRODUCT_VERSION", "unknown")
    export_time = datetime.strptime(
        first(export_meta, "EXPORT_TIME_UTC"), "%Y-%m-%dT%H:%M:%S"
    )
    duration_ms = int(first(capture_meta, "RUN_DURATION_MS", "0"))
    ended_at = export_time
    started_at = ended_at - timedelta(milliseconds=duration_ms)

    capture_config = {
        key: values[0]
        for key, values in capture_meta.items()
        if "ENVIRONMENT_VARIABLE" not in key
    }
    run_parameters = {"run_duration_ms": duration_ms}
    if parameters:
        run_parameters.update(parameters)

    try:
        database = connect()
    except mysql.connector.Error as exc:
        print(f"error: cannot connect to MySQL: {exc}")
        return None
    problem = validate_schema(database)
    if problem is not None:
        print(f"error: database schema is not ready: {problem}")
        print(
            "run sql/schema.sql and sql/views.sql as an administrative "
            "user first"
        )
        database.close()
        return None
    cursor = database.cursor()

    cursor.execute(
        "SELECT id FROM profiling_sessions WHERE profiler = 'systems' "
        "AND artifact_sha256 = %s LIMIT 1",
        (artifact_sha,),
    )
    existing = cursor.fetchone()
    if existing:
        print(f"already ingested as session {existing[0]}; nothing to do")
        return existing[0]

    cursor.execute(
        "INSERT INTO applications (name) VALUES (%s) "
        "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
        (application,),
    )
    application_id = cursor.lastrowid

    variant_label = variant_label or f"{exe_path.stem}-{exe_sha[:12]}"
    cursor.execute(
        "INSERT INTO variants (application_id, label, exe_sha256) "
        "VALUES (%s, %s, %s) "
        "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
        (application_id, variant_label, exe_sha),
    )
    variant_id = cursor.lastrowid

    device_id = None
    device = read_device(capture)
    if device is not None:
        device_name, compute_capability = device
        cursor.execute(
            "INSERT INTO devices (name, compute_capability) VALUES (%s, %s) "
            "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
            (device_name, compute_capability),
        )
        device_id = cursor.lastrowid

    cursor.execute(
        "INSERT INTO benchmark_runs "
        "(application_id, variant_id, device_id, label, parameters, "
        "started_at_utc, ended_at_utc) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (
            application_id,
            variant_id,
            device_id,
            run_label or None,
            json.dumps(run_parameters),
            started_at,
            ended_at,
        ),
    )
    run_id = cursor.lastrowid

    cursor.execute(
        "INSERT INTO profiling_sessions "
        "(run_id, profiler, tool_version, capture_config, artifact_path, "
        "artifact_sha256, started_at_utc, ended_at_utc) "
        "VALUES (%s, 'systems', %s, %s, %s, %s, %s, %s)",
        (
            run_id,
            tool_version,
            json.dumps(capture_config),
            str(sqlite_path),
            artifact_sha,
            started_at,
            ended_at,
        ),
    )
    session_id = cursor.lastrowid

    launches = []
    if table_exists(capture, "CUPTI_ACTIVITY_KIND_GRAPH_TRACE"):
        launches = capture.execute(
            "SELECT graphId, graphExecId, start, end "
            "FROM CUPTI_ACTIVITY_KIND_GRAPH_TRACE ORDER BY start"
        ).fetchall()
    if launches:
        cursor.executemany(
            "INSERT INTO graph_launches "
            "(session_id, graph_id, graph_exec_id, start_ns, end_ns) "
            "VALUES (%s, %s, %s, %s, %s)",
            [(session_id, *row) for row in launches],
        )

    kernels = capture.execute(
        """
        SELECT k.start, k.end,
               sd.value AS demangled_name,
               ss.value AS short_name,
               sm.value AS mangled_name,
               k.gridX, k.gridY, k.gridZ,
               k.blockX, k.blockY, k.blockZ,
               k.registersPerThread,
               k.localMemoryPerThread,
               k.staticSharedMemory,
               k.dynamicSharedMemory,
               k.graphId,
               k.graphNodeId
        FROM CUPTI_ACTIVITY_KIND_KERNEL k
        LEFT JOIN StringIds sd ON sd.id = k.demangledName
        LEFT JOIN StringIds ss ON ss.id = k.shortName
        LEFT JOIN StringIds sm ON sm.id = k.mangledName
        ORDER BY k.start
        """
    ).fetchall()

    unnamed = sum(1 for row in kernels if not row[2])
    if unnamed:
        print(
            f"error: {unnamed} kernel executions have no demangled name; "
            "nothing ingested"
        )
        database.rollback()
        capture.close()
        database.close()
        return None

    unique_kernels = {}
    for row in kernels:
        unique_kernels.setdefault(row[2], (row[3], row[4]))

    cursor.executemany(
        "INSERT IGNORE INTO kernels "
        "(application_id, demangled_name, short_name, mangled_name, name_hash) "
        "VALUES (%s, %s, %s, %s, %s)",
        [
            (application_id, demangled, short_name, mangled_name, name_hash(demangled))
            for demangled, (short_name, mangled_name) in unique_kernels.items()
        ],
    )

    cursor.execute(
        "SELECT name_hash, id FROM kernels WHERE application_id = %s",
        (application_id,),
    )
    kernel_ids = {row[0]: row[1] for row in cursor.fetchall()}

    invocations = {}
    executions = []
    for row in kernels:
        hashed = name_hash(row[2])
        index = invocations.get(hashed, 0)
        invocations[hashed] = index + 1
        executions.append(
            (
                session_id,
                kernel_ids[hashed],
                index,
                row[0],
                row[1] - row[0],
                row[5], row[6], row[7],
                row[8], row[9], row[10],
                row[11], row[12], row[13], row[14],
                row[15], row[16],
            )
        )

    insert_columns = (
        "session_id, kernel_id, invocation_index, start_ns, duration_ns, "
        "grid_x, grid_y, grid_z, block_x, block_y, block_z, "
        "registers_per_thread, local_memory_per_thread_b, "
        "static_shared_memory_b, dynamic_shared_memory_b, "
        "graph_id, graph_node_id"
    )
    placeholders = (
        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s"
    )

    for batch in (
        executions[i:i + CHUNK] for i in range(0, len(executions), CHUNK)
    ):
        cursor.executemany(
            f"INSERT INTO kernel_executions ({insert_columns}) "
            f"VALUES ({placeholders})",
            batch,
        )

    cursor.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT m.logical_kernel_id
            FROM kernel_executions e
            JOIN kernel_group_members m ON m.kernel_id = e.kernel_id
            WHERE e.session_id = %s
            GROUP BY m.logical_kernel_id
            HAVING COUNT(DISTINCT e.kernel_id) > 1
        ) AS conflicts
        """,
        (session_id,),
    )
    if cursor.fetchone()[0] > 0:
        print(
            "error: this capture contains multiple signatures mapped to "
            "one logical kernel; resolve the mapping before ingestion"
        )
        database.rollback()
        database.close()
        return None

    cursor.execute(
        "SELECT COUNT(*) FROM kernel_executions WHERE session_id = %s",
        (session_id,),
    )
    stored = cursor.fetchone()[0]
    if stored != len(executions):
        print(
            f"error: stored {stored} of {len(executions)} executions; "
            "transaction rolled back"
        )
        database.rollback()
        database.close()
        return None
    if launches:
        cursor.execute(
            "SELECT COUNT(*) FROM graph_launches WHERE session_id = %s",
            (session_id,),
        )
        stored_launches = cursor.fetchone()[0]
        if stored_launches != len(launches):
            print(
                f"error: stored {stored_launches} of {len(launches)} "
                "graph launches; transaction rolled back"
            )
            database.rollback()
            database.close()
            return None

    database.commit()

    print(f"run {run_id}, session {session_id}")
    print(f"artifact: {sqlite_path.name} ({artifact_sha[:12]})")
    print(f"session duration: {duration_ms / 1000:.1f} s")
    print(f"variant: {variant_label} ({exe_sha[:12]})")
    print(f"kernels: {len(unique_kernels)} unique, {len(executions)} executions")
    print(f"graph launches: {len(launches)}")
    print(f"stored executions: {stored}")

    capture.close()
    database.close()

    return session_id


def ingest_compute(
    report: dict,
    kernels: list[dict],
    compute_config: dict,
    systems_session_id: int,
) -> int | None:
    if not report.get("metrics"):
        print("error: no compute metrics were parsed from the report")
        return None
    if report.get("missing_names"):
        print("error: incomplete compute capture; nothing ingested")
        for name in report["missing_names"]:
            print(f"  missing: {name}")
        return None

    report_path = Path(report["report_path"])
    if not report_path.is_file():
        print(f"error: report not found: {report_path}")
        return None
    artifact_sha = sha256_file(report_path)
    started_at = report["started_at"].astimezone(timezone.utc).replace(tzinfo=None)
    ended_at = report["ended_at"].astimezone(timezone.utc).replace(tzinfo=None)

    database = connect()
    cursor = database.cursor()
    cursor.execute(
        "SELECT id FROM profiling_sessions WHERE profiler = 'compute' "
        "AND artifact_sha256 = %s LIMIT 1",
        (artifact_sha,),
    )
    existing = cursor.fetchone()
    if existing:
        print(f"already ingested as compute session {existing[0]}")
        database.close()
        return int(existing[0])

    cursor.execute(
        "SELECT run_id FROM profiling_sessions WHERE id = %s",
        (systems_session_id,),
    )
    row = cursor.fetchone()
    if row is None:
        print(f"error: systems session {systems_session_id} not found")
        database.close()
        return None
    run_id = row[0]

    capture_config = dict(compute_config)
    if report.get("app_exit_code") is not None:
        capture_config["app_exit_code"] = report["app_exit_code"]

    cursor.execute(
        "INSERT INTO profiling_sessions "
        "(run_id, profiler, tool_version, capture_config, artifact_path, "
        "artifact_sha256, started_at_utc, ended_at_utc) "
        "VALUES (%s, 'compute', %s, %s, %s, %s, %s, %s)",
        (
            run_id,
            str(report["tool_version"])[:64],
            json.dumps(capture_config),
            str(report_path),
            artifact_sha,
            started_at,
            ended_at,
        ),
    )
    session_id = cursor.lastrowid

    by_name = {
        kernel["mangled_name"]: kernel["kernel_id"]
        for kernel in kernels
        if kernel.get("mangled_name")
    }
    metrics_by_profile = defaultdict(list)
    profile_meta = {}
    unknown = set()
    for metric in report["metrics"]:
        kernel_id = by_name.get(metric["kernel_name"])
        if kernel_id is None:
            if metric["kernel_name"]:
                unknown.add(metric["kernel_name"])
            continue
        report_id = metric.get("report_id")
        if report_id is None:
            print(
                "error: Compute export has no per-launch report ID; "
                "cannot identify invocations"
            )
            database.rollback()
            database.close()
            return None
        key = (kernel_id, int(report_id))
        metrics_by_profile[key].append(metric)
        if key not in profile_meta:
            profile_meta[key] = (
                int(metric.get("invocation") or 1),
                metric.get("device_index"),
                metric.get("context_id"),
                metric.get("stream_id"),
            )

    missing_kernels = set(by_name.values()) - {
        kernel_id for kernel_id, _ in metrics_by_profile
    }
    if missing_kernels:
        print(
            f"error: {len(missing_kernels)} selected kernels were not captured; "
            "nothing ingested"
        )
        database.rollback()
        database.close()
        return None

    profile_ids = {}
    for (kernel_id, report_id), metrics in metrics_by_profile.items():
        invocation, device_index, context_id, stream_id = profile_meta[
            (kernel_id, report_id)
        ]
        cursor.execute(
            "INSERT INTO kernel_profiles "
            "(session_id, systems_session_id, kernel_id, invocation, "
            "report_id, device_index, context_id, stream_id, report_path) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                session_id,
                systems_session_id,
                kernel_id,
                invocation,
                report_id,
                device_index,
                context_id,
                stream_id,
                str(report_path),
            ),
        )
        profile_ids[(kernel_id, report_id)] = cursor.lastrowid

    rows = [
        (
            profile_ids[key],
            metric["section"],
            metric["metric_name"],
            metric["metric_value"],
            metric["metric_unit"],
        )
        for key, metrics in metrics_by_profile.items()
        for metric in metrics
    ]
    for start in range(0, len(rows), CHUNK):
        cursor.executemany(
            "INSERT INTO kernel_metrics "
            "(profile_id, section, metric_name, metric_value, metric_unit) "
            "VALUES (%s, %s, %s, %s, %s)",
            rows[start:start + CHUNK],
        )

    database.commit()
    print(
        f"compute session {session_id}: {len(profile_ids)} kernels, "
        f"{len(rows)} metrics"
    )
    if unknown:
        print(f"warning: {len(unknown)} unknown kernel name(s) ignored")
    database.close()
    return session_id


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("sqlite", type=Path)
    parser.add_argument("--app", default="")
    parser.add_argument("--variant-label", default="")
    parser.add_argument("--run-label", default="")
    parser.add_argument("--exe", type=Path)
    parser.add_argument("--parameters", default="")
    args = parser.parse_args()

    parameters = json.loads(args.parameters) if args.parameters else None
    result = ingest(
        args.sqlite,
        app=args.app,
        variant_label=args.variant_label,
        run_label=args.run_label,
        exe=args.exe,
        parameters=parameters,
    )
    return 0 if result is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())

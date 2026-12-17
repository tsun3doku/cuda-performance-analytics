import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv

load_dotenv()

CHUNK = 5000
ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
MANIFEST_NAME = "run.json"
MANIFEST_VERSION = 1
LOGICAL_MAPPING_PATH = ROOT / "logical_kernels.json"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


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


SCHEMA_VERSION = 4
REQUIRED_TABLES = (
    "applications",
    "variants",
    "devices",
    "benchmark_runs",
    "profiling_sessions",
    "kernels",
    "kernel_executions",
    "kernel_session_stats",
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
        return (
            "kernel_profiles.report_id is missing; recreate the database "
            "with init_db.py"
        )

    cursor.execute(
        "SELECT IS_NULLABLE FROM information_schema.columns "
        "WHERE table_schema = DATABASE() AND table_name = 'variants' "
        "AND column_name = 'exe_sha256'"
    )
    row = cursor.fetchone()
    if row is None or row[0] != "YES":
        return (
            "variants.exe_sha256 must be nullable; recreate the "
            "database with init_db.py"
        )

    cursor.execute("SELECT version FROM schema_meta WHERE id = 1")
    row = cursor.fetchone()
    if row is None or int(row[0]) != SCHEMA_VERSION:
        current = "missing" if row is None else str(int(row[0]))
        return (
            f"schema version {current}, expected {SCHEMA_VERSION}"
        )
    return None


def normalize_capture_id(value: str) -> str:
    try:
        parsed = uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"invalid capture_id: {value!r}") from exc
    normalized = str(parsed)
    if normalized != str(value).lower():
        raise ValueError(f"capture_id must be a canonical UUID: {value!r}")
    return normalized


def normalize_sha256(value: str) -> str:
    sha = str(value).strip().lower()
    if not SHA256_RE.fullmatch(sha):
        raise ValueError("exe_sha256 must be 64 hexadecimal characters")
    return sha


def validate_manifest(manifest: dict) -> None:
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        raise ValueError(
            f"unsupported manifest_version: {manifest.get('manifest_version')}"
        )
    normalize_capture_id(manifest.get("capture_id"))
    profiler = manifest.get("profiler")
    if profiler not in ("systems", "compute"):
        raise ValueError(f"invalid profiler: {profiler!r}")
    if not str(manifest.get("application") or "").strip():
        raise ValueError("manifest application is required")
    if manifest.get("exe_sha256") is not None:
        normalize_sha256(manifest.get("exe_sha256"))
    if profiler == "compute":
        if manifest.get("systems_capture_id") is not None:
            normalize_capture_id(manifest.get("systems_capture_id"))
        keys = manifest.get("kernels")
        if not isinstance(keys, list) or not keys or not all(
            isinstance(name, str) and name for name in keys
        ):
            raise ValueError("compute manifest requires a non-empty kernels list")
    for key in ("parameters", "capture_config"):
        if key in manifest and not isinstance(manifest[key], dict):
            raise ValueError(f"manifest {key} must be an object")


def write_manifest(directory: Path, manifest: dict) -> Path:
    validate_manifest(manifest)
    path = directory / MANIFEST_NAME
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)
    return path


def read_manifest(path: Path) -> dict:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a JSON object")
    validate_manifest(manifest)
    return manifest


def manifest_artifact(manifest_path: Path, manifest: dict, key: str, default: str) -> Path:
    base = manifest_path.parent.resolve()
    path = (base / manifest.get(key, default)).resolve()
    if path != base and base not in path.parents:
        raise ValueError(f"manifest {key} escapes the capture directory")
    return path


def load_logical_mappings(path: Path = LOGICAL_MAPPING_PATH) -> dict:
    if not path.is_file():
        return {"version": 1, "applications": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(f"unsupported logical mapping file: {path}")
    if not isinstance(data.get("applications"), dict):
        raise ValueError(f"invalid logical mapping file: {path}")
    return data


def save_logical_mapping(
    application: str,
    logical: str,
    entries: list[dict],
    path: Path = LOGICAL_MAPPING_PATH,
) -> None:
    data = load_logical_mappings(path)
    applications = data["applications"]
    app = applications.setdefault(application, {})
    merged = {
        entry["name_hash"]: entry
        for entry in app.get(logical, [])
        if isinstance(entry, dict) and entry.get("name_hash")
    }
    for entry in entries:
        merged[entry["name_hash"]] = entry
    app[logical] = [merged[key] for key in sorted(merged)]
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def apply_logical_mappings(database, path: Path = LOGICAL_MAPPING_PATH) -> None:
    if not path.is_file():
        return
    data = load_logical_mappings(path)
    cursor = database.cursor()
    for application, logicals in data["applications"].items():
        cursor.execute(
            "SELECT id FROM applications WHERE name = %s", (application,)
        )
        row = cursor.fetchone()
        if row is None:
            print(
                f"warning: logical mappings skipped for missing application "
                f"{application}"
            )
            continue
        application_id = int(row[0])
        for logical, entries in logicals.items():
            kernel_ids = []
            for entry in entries:
                cursor.execute(
                    "SELECT id FROM kernels "
                    "WHERE application_id = %s AND name_hash = %s",
                    (application_id, entry.get("name_hash")),
                )
                found = cursor.fetchone()
                if found is None:
                    print(
                        f"warning: kernel signature missing for logical "
                        f"{application}/{logical}: "
                        f"{entry.get('mangled_name') or entry.get('name_hash')}"
                    )
                    continue
                kernel_ids.append(int(found[0]))
            if not kernel_ids:
                continue
            cursor.execute(
                "INSERT INTO logical_kernels (application_id, name) "
                "VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
                (application_id, logical),
            )
            logical_id = int(cursor.lastrowid)
            conflict = False
            for kernel_id in kernel_ids:
                cursor.execute(
                    "SELECT logical_kernel_id FROM kernel_group_members "
                    "WHERE kernel_id = %s",
                    (kernel_id,),
                )
                existing = cursor.fetchone()
                if existing is not None and int(existing[0]) != logical_id:
                    print(
                        f"warning: kernel {kernel_id} already linked to "
                        f"another logical kernel; skipping {application}/{logical}"
                    )
                    conflict = True
                    break
            if conflict:
                database.rollback()
                continue
            for kernel_id in kernel_ids:
                cursor.execute(
                    "INSERT IGNORE INTO kernel_group_members "
                    "(kernel_id, application_id, logical_kernel_id) "
                    "VALUES (%s, %s, %s)",
                    (kernel_id, application_id, logical_id),
                )
            cursor.execute(
                """
                SELECT s.session_id
                FROM kernel_session_stats s
                JOIN kernel_group_members m ON m.kernel_id = s.kernel_id
                WHERE m.logical_kernel_id = %s
                  AND s.scope = 'all'
                GROUP BY s.session_id
                HAVING COUNT(*) > 1
                """,
                (logical_id,),
            )
            sessions = cursor.fetchall()
            if sessions:
                print(
                    f"warning: logical {application}/{logical} has conflicting "
                    f"signatures in session(s) "
                    f"{', '.join(str(int(row[0])) for row in sessions)}; skipped"
                )
                database.rollback()
                continue
            database.commit()
            print(
                f"restored logical kernel {application}/{logical} "
                f"({len(kernel_ids)} signature(s))"
            )


def rebuild_session_stats(cursor, session_id: int) -> None:
    cursor.execute(
        "DELETE FROM kernel_session_stats WHERE session_id = %s",
        (session_id,),
    )
    for scope in ("all", "graph"):
        graph_filter = (
            "AND graph_id IS NOT NULL" if scope == "graph" else ""
        )
        cursor.execute(
            f"""
            INSERT INTO kernel_session_stats (
                session_id, scope, kernel_id,
                calls, total_ns, p50_ns, p95_ns, max_ns
            )
            SELECT
                session_id,
                %s,
                kernel_id,
                MAX(samples),
                SUM(duration_ns),
                MAX(CASE WHEN position = CEIL(0.50 * samples)
                    THEN duration_ns END),
                MAX(CASE WHEN position = CEIL(0.95 * samples)
                    THEN duration_ns END),
                MAX(duration_ns)
            FROM (
                SELECT
                    session_id,
                    kernel_id,
                    duration_ns,
                    ROW_NUMBER() OVER (
                        PARTITION BY kernel_id
                        ORDER BY duration_ns
                    ) AS position,
                    COUNT(*) OVER (
                        PARTITION BY kernel_id
                    ) AS samples
                FROM kernel_executions
                WHERE session_id = %s
                {graph_filter}
            ) ranked
            GROUP BY session_id, kernel_id
            """,
            (scope, session_id),
        )


def missing_summary_sessions(cursor) -> list[int]:
    cursor.execute(
        """
        SELECT p.id
        FROM profiling_sessions p
        WHERE p.profiler = 'systems'
          AND EXISTS (
              SELECT 1 FROM kernel_executions e
              WHERE e.session_id = p.id
          )
          AND NOT EXISTS (
              SELECT 1 FROM kernel_session_stats s
              WHERE s.session_id = p.id
          )
        ORDER BY p.id
        """
    )
    return [int(row[0]) for row in cursor.fetchall()]


def backfill_session_stats(connection) -> int:
    cursor = connection.cursor()
    session_ids = missing_summary_sessions(cursor)
    for session_id in session_ids:
        cursor.execute("START TRANSACTION")
        try:
            rebuild_session_stats(cursor, session_id)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    return len(session_ids)


def ingest(
    sqlite_path: Path,
    app: str = "",
    variant_label: str = "",
    run_label: str = "",
    exe: Path | None = None,
    parameters: dict | None = None,
    exe_sha256: str | None = None,
    capture_id: str | None = None,
) -> int | None:
    sqlite_path = sqlite_path.expanduser().resolve()
    if not sqlite_path.is_file():
        print(f"error: file not found: {sqlite_path}")
        return None

    if capture_id is not None:
        try:
            capture_id = normalize_capture_id(capture_id)
        except ValueError as exc:
            print(f"error: {exc}")
            return None

    exe_path = exe.expanduser().resolve() if exe is not None else None
    exe_sha: str | None = None
    if exe_sha256 is not None:
        try:
            exe_sha = normalize_sha256(exe_sha256)
        except ValueError as exc:
            print(f"error: {exc}")
            return None
        if exe_path is not None and exe_path.is_file():
            if sha256_file(exe_path) != exe_sha:
                print("error: executable hash does not match exe_sha256")
                return None
    elif exe_path is not None:
        if not exe_path.is_file():
            print(f"error: executable not found: {exe_path}")
            return None
        exe_sha = sha256_file(exe_path)

    application = app.strip()
    if not application:
        if exe_path is None:
            print(
                "error: application is required when the executable path "
                "is not provided"
            )
            return None
        application = exe_path.stem

    artifact_sha = sha256_file(sqlite_path)

    capture = sqlite3.connect(f"file:{sqlite_path.as_posix()}?mode=ro", uri=True)
    database = None
    try:
        capture_meta = read_metadata(capture, "META_DATA_CAPTURE")
        export_meta = read_metadata(capture, "META_DATA_EXPORT")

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
        if capture_id is not None:
            capture_config["capture_id"] = capture_id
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
                "run python python/init_db.py as an administrator first"
            )
            return None
        cursor = database.cursor()

        cursor.execute(
            "SELECT id, capture_config FROM profiling_sessions "
            "WHERE profiler = 'systems' AND artifact_sha256 = %s LIMIT 1",
            (artifact_sha,),
        )
        existing = cursor.fetchone()
        if existing:
            existing_id = int(existing[0])
            existing_config = existing[1]
            if isinstance(existing_config, str):
                try:
                    existing_config = json.loads(existing_config)
                except ValueError:
                    existing_config = None
            if (
                capture_id is not None
                and isinstance(existing_config, dict)
                and not existing_config.get("capture_id")
            ):
                existing_config["capture_id"] = capture_id
                cursor.execute(
                    "UPDATE profiling_sessions SET capture_config = %s "
                    "WHERE id = %s",
                    (json.dumps(existing_config), existing_id),
                )
                database.commit()
            print(f"already ingested as session {existing_id}; nothing to do")
            return existing_id

        cursor.execute(
            "INSERT INTO applications (name) VALUES (%s) "
            "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
            (application,),
        )
        application_id = cursor.lastrowid

        exe_stem = exe_path.stem if exe_path is not None else application
        if exe_sha is not None:
            variant_label = variant_label or f"{exe_stem}-{exe_sha[:12]}"
            cursor.execute(
                "INSERT INTO variants (application_id, label, exe_sha256) "
                "VALUES (%s, %s, %s) "
                "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
                (application_id, variant_label, exe_sha),
            )
        else:
            suffix = (capture_id or artifact_sha)[:8]
            variant_label = variant_label or f"{exe_stem}-unknown-{suffix}"
            cursor.execute(
                "INSERT INTO variants (application_id, label, exe_sha256) "
                "VALUES (%s, %s, NULL)",
                (application_id, variant_label),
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
        kernel_ids_by_hash = {row[0]: row[1] for row in cursor.fetchall()}
        kernel_ids = {
            demangled: kernel_ids_by_hash[name_hash(demangled)]
            for demangled in unique_kernels
        }

        invocations = {}
        executions = []
        for row in kernels:
            kernel_id = kernel_ids[row[2]]
            index = invocations.get(kernel_id, 0)
            invocations[kernel_id] = index + 1
            executions.append(
                (
                    session_id,
                    kernel_id,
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
                return None

        rebuild_session_stats(cursor, session_id)
        cursor.execute(
            """
            SELECT 1
            FROM kernel_session_stats s
            JOIN kernel_group_members m ON m.kernel_id = s.kernel_id
            WHERE s.session_id = %s
              AND s.scope = 'all'
            GROUP BY m.logical_kernel_id
            HAVING COUNT(*) > 1
            LIMIT 1
            """,
            (session_id,),
        )
        if cursor.fetchone() is not None:
            print(
                "error: this capture contains multiple signatures mapped to "
                "one logical kernel; resolve the mapping before ingestion"
            )
            database.rollback()
            return None
        database.commit()

        print(f"run {run_id}, session {session_id}")
        print(f"artifact: {sqlite_path.name} ({artifact_sha[:12]})")
        print(f"session duration: {duration_ms / 1000:.1f} s")
        exe_label = exe_sha[:12] if exe_sha is not None else "unknown"
        print(f"variant: {variant_label} ({exe_label})")
        print(f"kernels: {len(unique_kernels)} unique, {len(executions)} executions")
        print(f"graph launches: {len(launches)}")
        print(f"stored executions: {stored}")

        return session_id
    finally:
        try:
            if database is not None:
                database.close()
        finally:
            capture.close()


def ingest_compute(
    report: dict,
    kernels: list[dict],
    compute_config: dict,
    systems_session_id: int | None,
    capture_id: str | None = None,
    systems_capture_id: str | None = None,
    application: str | None = None,
    run_label: str = "",
    variant_label: str = "",
    exe_sha256: str | None = None,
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

    normalized_capture_id = None
    if capture_id is not None:
        try:
            normalized_capture_id = normalize_capture_id(capture_id)
        except ValueError as exc:
            print(f"error: {exc}")
            return None
    normalized_systems_capture_id = None
    if systems_capture_id is not None:
        try:
            normalized_systems_capture_id = normalize_capture_id(
                systems_capture_id
            )
        except ValueError as exc:
            print(f"error: {exc}")
            return None
    normalized_exe_sha = None
    if exe_sha256 is not None:
        try:
            normalized_exe_sha = normalize_sha256(exe_sha256)
        except ValueError as exc:
            print(f"error: {exc}")
            return None

    database = None
    try:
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
            return int(existing[0])

        if systems_session_id is not None:
            cursor.execute(
                "SELECT run_id FROM profiling_sessions WHERE id = %s",
                (systems_session_id,),
            )
            row = cursor.fetchone()
            if row is None:
                print(f"error: systems session {systems_session_id} not found")
                return None
            run_id = row[0]
        else:
            app_name = (application or "").strip()
            if not app_name:
                print(
                    "error: application is required for an unlinked compute "
                    "capture"
                )
                return None
            cursor.execute(
                "INSERT INTO applications (name) VALUES (%s) "
                "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
                (app_name,),
            )
            application_id = cursor.lastrowid
            suffix = (normalized_capture_id or artifact_sha)[:8]
            if normalized_exe_sha is not None:
                label = variant_label or (
                    f"{app_name}-{normalized_exe_sha[:12]}"
                )
                cursor.execute(
                    "INSERT INTO variants (application_id, label, exe_sha256) "
                    "VALUES (%s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
                    (application_id, label, normalized_exe_sha),
                )
            else:
                label = variant_label or f"{app_name}-unknown-{suffix}"
                cursor.execute(
                    "INSERT INTO variants (application_id, label, exe_sha256) "
                    "VALUES (%s, %s, NULL)",
                    (application_id, label),
                )
            variant_id = cursor.lastrowid
            cursor.execute(
                "INSERT INTO benchmark_runs "
                "(application_id, variant_id, device_id, label, parameters, "
                "started_at_utc, ended_at_utc) "
                "VALUES (%s, %s, NULL, %s, %s, %s, %s)",
                (
                    application_id,
                    variant_id,
                    run_label or f"compute-{suffix}",
                    json.dumps({"unlinked_compute": True}),
                    started_at,
                    ended_at,
                ),
            )
            run_id = cursor.lastrowid

        capture_config = dict(compute_config)
        if report.get("app_exit_code") is not None:
            capture_config["app_exit_code"] = report["app_exit_code"]
        if normalized_capture_id is not None:
            capture_config["capture_id"] = normalized_capture_id
        if normalized_systems_capture_id is not None:
            capture_config["systems_capture_id"] = normalized_systems_capture_id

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
        return session_id
    finally:
        if database is not None:
            database.close()


def default_out_root() -> Path:
    if CONFIG_PATH.is_file():
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            out_root = Path(config.get("out_root", "runs"))
            return out_root if out_root.is_absolute() else ROOT / out_root
        except (OSError, ValueError):
            pass
    return ROOT / "runs"


def _systems_session_for_capture(capture_id: str) -> int | None:
    database = connect()
    try:
        cursor = database.cursor()
        cursor.execute(
            "SELECT id FROM profiling_sessions "
            "WHERE profiler = 'systems' "
            "AND JSON_UNQUOTE(JSON_EXTRACT(capture_config, '$.capture_id')) "
            "= %s LIMIT 1",
            (capture_id,),
        )
        row = cursor.fetchone()
        return int(row[0]) if row is not None else None
    finally:
        database.close()


def _compute_manifest_inputs(
    manifest_path: Path, manifest: dict
) -> tuple[dict, list[dict]]:
    from capture_ncu import parse_metrics

    report_path = manifest_artifact(
        manifest_path, manifest, "artifact", "profile.ncu-rep"
    )
    metrics_path = manifest_artifact(
        manifest_path, manifest, "metrics", "metrics.csv"
    )
    if not report_path.is_file():
        raise ValueError(f"compute report not found: {report_path}")
    if not metrics_path.is_file():
        raise ValueError(f"compute metrics not found: {metrics_path}")
    if not manifest.get("started_at") or not manifest.get("ended_at"):
        raise ValueError("compute manifest is missing started_at/ended_at")

    capture_config = dict(manifest.get("capture_config") or {})
    invocation = int(capture_config.get("invocation", 1))
    metrics = parse_metrics(
        metrics_path.read_text(encoding="utf-8"), invocation
    )
    expected = list(manifest["kernels"])
    captured = sorted(
        {row["kernel_name"] for row in metrics if row["kernel_name"]}
    )
    missing = [name for name in expected if name not in captured]

    started_at = datetime.fromisoformat(manifest["started_at"])
    ended_at = datetime.fromisoformat(manifest["ended_at"])
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    if ended_at.tzinfo is None:
        ended_at = ended_at.replace(tzinfo=timezone.utc)

    database = connect()
    try:
        cursor = database.cursor()
        cursor.execute(
            "SELECT id FROM applications WHERE name = %s",
            (manifest["application"],),
        )
        app_row = cursor.fetchone()
        if app_row is None:
            raise ValueError(
                f"application not found: {manifest['application']}"
            )
        placeholders = ", ".join(["%s"] * len(expected))
        cursor.execute(
            "SELECT id, mangled_name FROM kernels "
            f"WHERE application_id = %s AND mangled_name IN ({placeholders})",
            (int(app_row[0]), *expected),
        )
        kernel_ids = {
            row[1]: int(row[0]) for row in cursor.fetchall()
        }
    finally:
        database.close()
    absent = [name for name in expected if name not in kernel_ids]
    if absent:
        raise ValueError(
            "selected kernels not found in database: " + ", ".join(absent)
        )
    kernels = [
        {"kernel_id": kernel_ids[name], "mangled_name": name}
        for name in expected
    ]

    report = {
        "report_path": str(report_path),
        "metrics_path": str(metrics_path),
        "source_path": str(
            manifest_artifact(
                manifest_path, manifest, "source", "source.txt"
            )
        ),
        "details_path": str(
            manifest_artifact(
                manifest_path, manifest, "details", "details.txt"
            )
        ),
        "tool_version": manifest.get("tool_version", "unknown"),
        "started_at": started_at,
        "ended_at": ended_at,
        "app_exit_code": manifest.get(
            "app_exit_code", capture_config.get("app_exit_code")
        ),
        "metrics": metrics,
        "captured_names": captured,
        "missing_names": missing,
    }
    return report, kernels


def _directory_identity(directory: Path) -> tuple[str, str]:
    name = directory.name
    parts = name.split("_", 2)
    if (
        len(parts) == 3
        and len(parts[0]) == 8
        and parts[0].isdigit()
        and len(parts[1]) == 6
        and parts[1].isdigit()
    ):
        return f"{parts[0]}_{parts[1]}", parts[2] or "unknown"
    return name, "unknown"


def _legacy_systems_manifest(artifact: Path) -> dict:
    run_directory = artifact.parent.parent
    run_label, directory_application = _directory_identity(run_directory)
    try:
        capture = sqlite3.connect(
            f"file:{artifact.as_posix()}?mode=ro", uri=True
        )
        try:
            capture_meta = read_metadata(capture, "META_DATA_CAPTURE")
            export_meta = read_metadata(capture, "META_DATA_EXPORT")
        finally:
            capture.close()
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read capture metadata: {exc}") from exc

    command = first(capture_meta, "PROCESS_0:COMMAND") or ""
    exe_path = Path(command) if command else None
    application = (
        exe_path.stem
        if exe_path is not None and exe_path.stem
        else directory_application
    )
    export_time = first(export_meta, "EXPORT_TIME_UTC")
    if export_time:
        captured = datetime.strptime(
            export_time, "%Y-%m-%dT%H:%M:%S"
        ).replace(tzinfo=timezone.utc)
    else:
        captured = datetime.fromtimestamp(
            artifact.stat().st_mtime, timezone.utc
        )
    capture_config = {}
    for key in (
        "RUN_DURATION_MS",
        "START_TRIGGER",
        "STOP_TRIGGER",
        "CUDA_GRAPH_TRACE_OPTIONS:MODE",
    ):
        value = first(capture_meta, key)
        if value is not None:
            capture_config[key] = value
    return {
        "manifest_version": MANIFEST_VERSION,
        "capture_id": str(uuid.uuid4()),
        "profiler": "systems",
        "application": application,
        "run_label": run_label,
        "variant_label": "",
        "exe_path": command,
        "exe_sha256": None,
        "captured_at": captured.isoformat(),
        "parameters": {},
        "capture_config": capture_config,
        "artifact": artifact.name,
    }


def _legacy_compute_manifest(compute_directory: Path) -> dict:
    from capture_ncu import parse_metrics

    metrics_path = compute_directory / "metrics.csv"
    report_path = compute_directory / "profile.ncu-rep"
    if not metrics_path.is_file():
        raise ValueError(f"compute metrics not found: {metrics_path}")
    if not report_path.is_file():
        raise ValueError(f"compute report not found: {report_path}")
    metrics = parse_metrics(
        metrics_path.read_text(encoding="utf-8"), 1
    )
    kernels = sorted(
        {row["kernel_name"] for row in metrics if row["kernel_name"]}
    )
    if not kernels:
        raise ValueError(f"no kernels found in {metrics_path}")
    run_label, application = _directory_identity(compute_directory.parent)
    captured = datetime.fromtimestamp(
        report_path.stat().st_mtime, timezone.utc
    )
    return {
        "manifest_version": MANIFEST_VERSION,
        "capture_id": str(uuid.uuid4()),
        "profiler": "compute",
        "systems_capture_id": None,
        "application": application,
        "run_label": run_label,
        "variant_label": "",
        "exe_path": "",
        "exe_sha256": None,
        "captured_at": captured.isoformat(),
        "parameters": {},
        "capture_config": {"invocation": 1},
        "artifact": "profile.ncu-rep",
        "metrics": "metrics.csv",
        "source": "source.txt",
        "details": "details.txt",
        "tool_version": "unknown",
        "started_at": captured.isoformat(),
        "ended_at": captured.isoformat(),
        "kernels": kernels,
    }


def ingest_all(out_root: Path) -> bool:
    out_root = out_root.expanduser().resolve()
    if not out_root.exists():
        print(f"no capture directory found at {out_root}; skipping import")
        return True
    if not out_root.is_dir():
        print(f"error: capture path is not a directory: {out_root}")
        return False

    systems: list[tuple[Path, dict]] = []
    computes: list[tuple[Path, dict]] = []
    manifest_dirs: set[Path] = set()
    failures = 0
    generated = 0

    for artifact in sorted(
        path for path in out_root.rglob("trace.sqlite")
        if path.parent.name == "nsys"
    ):
        manifest_path = artifact.parent / MANIFEST_NAME
        try:
            if manifest_path.is_file():
                manifest = read_manifest(manifest_path)
            else:
                manifest = _legacy_systems_manifest(artifact)
                write_manifest(artifact.parent, manifest)
                generated += 1
            if manifest["profiler"] != "systems":
                raise ValueError("manifest profiler does not match artifact")
            manifest_dirs.add(manifest_path.parent)
            systems.append((manifest_path, manifest))
        except Exception as exc:
            print(f"error: {manifest_path}: {exc}")
            failures += 1

    compute_candidates: set[Path] = set()
    for name in ("metrics.csv", "profile.ncu-rep"):
        for path in out_root.rglob(name):
            compute_candidates.add(path.parent)
    for compute_dir in sorted(compute_candidates):
        manifest_path = compute_dir / MANIFEST_NAME
        try:
            if manifest_path.is_file():
                manifest = read_manifest(manifest_path)
            else:
                manifest = _legacy_compute_manifest(compute_dir)
                write_manifest(compute_dir, manifest)
                generated += 1
            if manifest["profiler"] != "compute":
                raise ValueError("manifest profiler does not match artifact")
            manifest_dirs.add(manifest_path.parent)
            computes.append((manifest_path, manifest))
        except Exception as exc:
            print(f"error: {manifest_path}: {exc}")
            failures += 1

    for manifest_path in sorted(out_root.rglob(MANIFEST_NAME)):
        if manifest_path.parent in manifest_dirs:
            continue
        try:
            manifest = read_manifest(manifest_path)
            if manifest["profiler"] == "systems":
                systems.append((manifest_path, manifest))
            else:
                computes.append((manifest_path, manifest))
        except Exception as exc:
            print(f"error: {manifest_path}: {exc}")
            failures += 1

    if generated:
        print(
            f"generated {generated} legacy manifest(s) with unknown "
            "executable hashes"
        )

    processed = 0
    for path, manifest in systems:
        try:
            artifact = manifest_artifact(
                path, manifest, "artifact", "trace.sqlite"
            )
            if not artifact.is_file():
                raise ValueError(f"artifact not found: {artifact}")
            result = ingest(
                artifact,
                app=manifest["application"],
                variant_label=manifest.get("variant_label") or "",
                run_label=manifest.get("run_label") or "",
                exe=None,
                parameters=manifest.get("parameters") or {},
                exe_sha256=manifest.get("exe_sha256"),
                capture_id=manifest["capture_id"],
            )
            if result is None:
                failures += 1
            else:
                processed += 1
        except Exception as exc:
            print(f"error: {path}: {exc}")
            failures += 1

    try:
        database = connect()
        try:
            problem = validate_schema(database)
            if problem is not None:
                raise ValueError(problem)
            apply_logical_mappings(database)
        finally:
            database.close()
    except Exception as exc:
        print(f"error: logical kernel mappings: {exc}")
        failures += 1

    for path, manifest in computes:
        try:
            systems_capture_id = manifest.get("systems_capture_id")
            systems_session_id = None
            if systems_capture_id is not None:
                systems_capture_id = normalize_capture_id(
                    systems_capture_id
                )
                systems_session_id = _systems_session_for_capture(
                    systems_capture_id
                )
                if systems_session_id is None:
                    raise ValueError(
                        "original systems capture has not been ingested: "
                        f"{systems_capture_id}"
                    )
            report, kernels = _compute_manifest_inputs(path, manifest)
            result = ingest_compute(
                report,
                kernels,
                manifest.get("capture_config") or {},
                systems_session_id,
                capture_id=manifest["capture_id"],
                systems_capture_id=systems_capture_id,
                application=manifest["application"],
                run_label=manifest.get("run_label") or "",
                variant_label=manifest.get("variant_label") or "",
                exe_sha256=manifest.get("exe_sha256"),
            )
            if result is None:
                failures += 1
            else:
                processed += 1
        except Exception as exc:
            print(f"error: {path}: {exc}")
            failures += 1

    print(
        f"bulk ingest: {processed} manifest(s) processed, "
        f"{failures} failure(s)"
    )
    return failures == 0

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import mysql.connector

from analysis import print_ranking, rank_kernels
from capture_ncu import capture_compute
from capture_nsys import capture, resolve_exe
from ingest import (
    MANIFEST_VERSION,
    apply_logical_mappings,
    connect,
    ingest,
    ingest_compute,
    sha256_file,
    validate_schema,
    write_manifest,
)


def load_parameters(value) -> dict:
    if isinstance(value, dict):
        parameters = dict(value)
    elif value:
        parameters = json.loads(value)
    else:
        parameters = {}
    parameters.pop("run_duration_ms", None)
    return parameters


def capture_and_ingest_compute(
    exe: Path,
    systems_session_id: int,
    kernels: list[dict],
    compute_config: dict,
    app_args: list[str],
    out_root: Path,
    allow_app_crash: bool,
    context: dict,
) -> int:
    try:
        report = capture_compute(
            exe,
            kernels,
            compute_config,
            app_args,
            out_root,
            compute_config.get("tool", "ncu"),
            allow_app_crash,
        )
    except Exception as exc:
        print(f"error: compute capture failed: {exc}")
        return 1
    print(f"      {report['report_path']}")
    compute_capture_id = str(uuid.uuid4())
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "capture_id": compute_capture_id,
        "profiler": "compute",
        "systems_capture_id": context["systems_capture_id"],
        "application": context["application"],
        "run_label": context["run_label"],
        "variant_label": context["variant_label"],
        "exe_path": str(exe),
        "exe_sha256": context["exe_sha256"],
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "parameters": context["parameters"],
        "capture_config": {
            **compute_config,
            "app_exit_code": report.get("app_exit_code"),
        },
        "artifact": "profile.ncu-rep",
        "metrics": "metrics.csv",
        "source": "source.txt",
        "details": "details.txt",
        "tool_version": report["tool_version"],
        "started_at": report["started_at"].astimezone(timezone.utc).isoformat(),
        "ended_at": report["ended_at"].astimezone(timezone.utc).isoformat(),
        "kernels": [kernel["mangled_name"] for kernel in kernels],
    }
    try:
        write_manifest(Path(report["report_path"]).parent, manifest)
    except (OSError, ValueError) as exc:
        print(f"error: failed to write compute manifest: {exc}")
        return 1
    if report["missing_names"]:
        print("error: incomplete Compute capture")
        for name in report["missing_names"]:
            print(f"  missing: {name}")
        return 1
    compute_session = ingest_compute(
        report,
        kernels,
        compute_config,
        systems_session_id,
        capture_id=compute_capture_id,
        systems_capture_id=context["systems_capture_id"],
    )
    return 0 if compute_session is not None else 1


def run_compute_only(
    session_id: int,
    exe: Path,
    config: dict,
    app_args: list[str],
    allow_app_crash: bool,
) -> int:
    try:
        database = connect()
    except mysql.connector.Error as exc:
        print(f"error: cannot connect to MySQL: {exc}")
        return 1
    try:
        problem = validate_schema(database)
        if problem is not None:
            print(f"error: database schema is not ready: {problem}")
            print(
                "run python python/init_db.py as an administrator first"
            )
            return 1
        cursor = database.cursor()
        cursor.execute(
            """
            SELECT v.exe_sha256, v.label, r.label, a.name, r.parameters,
                   p.capture_config
            FROM profiling_sessions p
            JOIN benchmark_runs r ON r.id = p.run_id
            JOIN variants v ON v.id = r.variant_id
            JOIN applications a ON a.id = r.application_id
            WHERE p.id = %s AND p.profiler = 'systems'
            """,
            (session_id,),
        )
        row = cursor.fetchone()
        if row is not None:
            capture_config = row[5]
            if isinstance(capture_config, str):
                try:
                    capture_config = json.loads(capture_config)
                except ValueError:
                    capture_config = {}
            capture_config = (
                dict(capture_config) if isinstance(capture_config, dict) else {}
            )
            systems_capture_id = capture_config.get("capture_id")
            if not systems_capture_id:
                systems_capture_id = str(uuid.uuid4())
                capture_config["capture_id"] = systems_capture_id
                cursor.execute(
                    "UPDATE profiling_sessions SET capture_config = %s "
                    "WHERE id = %s",
                    (json.dumps(capture_config), session_id),
                )
                database.commit()
        else:
            systems_capture_id = None
    finally:
        database.close()

    if row is None:
        print(f"error: systems session {session_id} not found")
        return 1
    exe_sha = row[0]
    if sha256_file(exe) != exe_sha:
        print("error: executable does not match the session variant")
        return 1

    compute_config = config.get("compute", {})
    scope = config.get("analysis", {}).get("scope", "graph")
    top_k = int(compute_config.get("top_k", 5))
    selected = rank_kernels(session_id, scope=scope, limit=top_k)
    if not selected:
        print("error: no kernels selected for compute profiling")
        return 1

    context = {
        "application": row[3],
        "run_label": row[2] or "",
        "variant_label": row[1] or "",
        "exe_sha256": exe_sha,
        "parameters": load_parameters(row[4]),
        "systems_capture_id": systems_capture_id,
    }
    print(f"[compute-only] session {session_id}, {len(selected)} kernels")
    return capture_and_ingest_compute(
        exe,
        session_id,
        selected,
        compute_config,
        app_args,
        Path(config.get("out_root", "runs")),
        allow_app_crash,
        context,
    )

RANGES = ("none", "cudaProfilerApi", "nvtx", "hotkey")


def load_config() -> dict:
    path = Path(__file__).resolve().parents[1] / "config.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("exe", type=Path)
    parser.add_argument("--app", default="")
    parser.add_argument("--run-name", default="")
    parser.add_argument("--variant-label", default="")
    parser.add_argument("--parameters", default="")
    parser.add_argument("--out-root", type=Path)
    parser.add_argument("--nsys")
    parser.add_argument("--duration", type=int)
    parser.add_argument("--capture-range", choices=RANGES)
    parser.add_argument("--nvtx-capture")
    parser.add_argument("--hotkey-capture")
    parser.add_argument("--compute-only", type=int)
    parser.add_argument("--allow-app-crash", action="store_true")

    raw = sys.argv[1:]
    if "--" in raw:
        split = raw.index("--")
        own_args, app_args = raw[:split], raw[split + 1:]
    else:
        own_args, app_args = raw, []
    args = parser.parse_args(own_args)

    config = load_config()
    defaults = config.get("capture", {})
    out_root = args.out_root or Path(config.get("out_root", "runs"))
    nsys = args.nsys or config.get("nsys", "nsys")
    duration = (
        args.duration
        if args.duration is not None
        else int(defaults.get("duration", 0))
    )
    capture_range = args.capture_range or defaults.get("range", "none")
    if capture_range not in RANGES:
        parser.error(f"invalid capture range in config.json: {capture_range}")
    nvtx_capture = (
        args.nvtx_capture
        if args.nvtx_capture is not None
        else defaults.get("nvtx", "")
    )
    hotkey_capture = (
        args.hotkey_capture
        if args.hotkey_capture is not None
        else defaults.get("hotkey", "F12")
    )
    analysis_config = config.get("analysis", {})
    scope = analysis_config.get("scope", "graph")
    if scope not in ("graph", "all"):
        parser.error(f"invalid analysis scope in config.json: {scope}")
    top_k = int(analysis_config.get("top_k", 10))
    compute_config = config.get("compute", {})
    compute_enabled = bool(compute_config.get("enabled", False))
    compute_top_k = int(compute_config.get("top_k", 5))

    exe = resolve_exe(args.exe)
    if exe is None:
        print(f"error: executable not found: {args.exe}")
        return 1

    if args.compute_only is not None:
        return run_compute_only(
            args.compute_only,
            exe,
            config,
            app_args,
            args.allow_app_crash,
        )

    app_name = args.app or exe.stem
    parameters = load_parameters(args.parameters) if args.parameters else {}
    exe_sha = sha256_file(exe)
    systems_capture_id = str(uuid.uuid4())

    print(f"[1/5] capture: {exe.name} under nsys")
    sqlite_path = capture(
        exe,
        out_root,
        nsys,
        app_args,
        duration,
        capture_range,
        nvtx_capture,
        hotkey_capture,
    )
    print(f"      {sqlite_path}")
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "capture_id": systems_capture_id,
        "profiler": "systems",
        "application": app_name,
        "run_label": args.run_name,
        "variant_label": args.variant_label,
        "exe_path": str(exe),
        "exe_sha256": exe_sha,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "parameters": parameters,
        "capture_config": {
            "range": capture_range,
            "duration_seconds": duration,
            "hotkey": hotkey_capture,
            "nvtx_capture": nvtx_capture,
        },
        "artifact": "trace.sqlite",
    }
    try:
        write_manifest(sqlite_path.parent, manifest)
    except (OSError, ValueError) as exc:
        print(f"error: failed to write capture manifest: {exc}")
        return 1

    print("[2/5] ingest into MySQL")
    session_id = ingest(
        sqlite_path,
        app=app_name,
        variant_label=args.variant_label,
        run_label=args.run_name,
        exe=exe,
        parameters=parameters,
        exe_sha256=exe_sha,
        capture_id=systems_capture_id,
    )
    if session_id is None:
        return 1

    try:
        with connect() as database:
            apply_logical_mappings(database)
    except (mysql.connector.Error, OSError, ValueError) as exc:
        print(f"error: could not restore logical kernel mappings: {exc}")
        return 1

    print("[3/5] ranking")
    kernels = rank_kernels(session_id, scope=scope, limit=top_k)
    print_ranking(kernels, scope)

    if not compute_enabled:
        print("[4/5] compute disabled")
        print("[5/5] skipped")
        return 0

    selected = rank_kernels(session_id, scope=scope, limit=compute_top_k)
    if not selected:
        print("error: no kernels selected for compute profiling")
        return 1

    print(f"[4/5] compute capture: {len(selected)} kernels")
    context = {
        "application": app_name,
        "run_label": args.run_name,
        "variant_label": args.variant_label,
        "exe_sha256": exe_sha,
        "parameters": parameters,
        "systems_capture_id": systems_capture_id,
    }
    status = capture_and_ingest_compute(
        exe,
        session_id,
        selected,
        compute_config,
        app_args,
        out_root,
        args.allow_app_crash,
        context,
    )
    if status == 0:
        print("[5/5] compute ingest complete")
    return status


if __name__ == "__main__":
    raise SystemExit(main())

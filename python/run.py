import argparse
import json
import sys
from pathlib import Path

import mysql.connector

from analysis import print_ranking, rank_kernels
from capture_ncu import capture_compute
from capture_nsys import capture, resolve_exe
from ingest import (
    connect,
    ingest,
    ingest_compute,
    sha256_file,
    validate_schema,
)


def capture_and_ingest_compute(
    exe: Path,
    systems_session_id: int,
    kernels: list[dict],
    compute_config: dict,
    app_args: list[str],
    out_root: Path,
    allow_app_crash: bool,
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
    if report["missing_names"]:
        print("error: incomplete Compute capture")
        for name in report["missing_names"]:
            print(f"  missing: {name}")
        return 1
    compute_session = ingest_compute(
        report, kernels, compute_config, systems_session_id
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
                "run sql/schema.sql and sql/views.sql as an "
                "administrative user first"
            )
            return 1
        cursor = database.cursor()
        cursor.execute(
            """
            SELECT v.exe_sha256
            FROM profiling_sessions p
            JOIN benchmark_runs r ON r.id = p.run_id
            JOIN variants v ON v.id = r.variant_id
            WHERE p.id = %s AND p.profiler = 'systems'
            """,
            (session_id,),
        )
        row = cursor.fetchone()
    finally:
        database.close()

    if row is None:
        print(f"error: systems session {session_id} not found")
        return 1
    if sha256_file(exe) != row[0]:
        print("error: executable does not match the session variant")
        return 1

    compute_config = config.get("compute", {})
    scope = config.get("analysis", {}).get("scope", "graph")
    top_k = int(compute_config.get("top_k", 5))
    selected = rank_kernels(session_id, scope=scope, limit=top_k)
    if not selected:
        print("error: no kernels selected for compute profiling")
        return 1

    print(f"[compute-only] session {session_id}, {len(selected)} kernels")
    return capture_and_ingest_compute(
        exe,
        session_id,
        selected,
        compute_config,
        app_args,
        Path(config.get("out_root", "runs")),
        allow_app_crash,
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

    print("[2/5] ingest into MySQL")
    parameters = json.loads(args.parameters) if args.parameters else None
    session_id = ingest(
        sqlite_path,
        app=args.app or exe.stem,
        variant_label=args.variant_label,
        run_label=args.run_name,
        exe=exe,
        parameters=parameters,
    )
    if session_id is None:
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
    status = capture_and_ingest_compute(
        exe,
        session_id,
        selected,
        compute_config,
        app_args,
        out_root,
        args.allow_app_crash,
    )
    if status == 0:
        print("[5/5] compute ingest complete")
    return status


if __name__ == "__main__":
    raise SystemExit(main())

import csv
import io
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path


def resolve_tool(name: str) -> list[str]:
    candidate = name
    if not candidate.lower().endswith(".exe"):
        found = shutil.which(candidate + ".exe")
        if found:
            return [found]
    found = shutil.which(candidate)
    if not found:
        return [candidate]
    if found.lower().endswith((".bat", ".cmd")):
        return ["cmd", "/c", found]
    return [found]


def tool_version(tool: list[str]) -> str:
    try:
        completed = subprocess.run(
            tool + ["--version"],
            check=True,
            capture_output=True,
            text=True,
        )
        output = completed.stdout.strip() or completed.stderr.strip()
        first_line = output.splitlines()[0] if output else "unknown"
        return first_line[:64]
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def parse_int(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_long_metrics(
    lines: list[str], start: int, invocation: int
) -> list[dict]:
    reader = csv.DictReader(io.StringIO("\n".join(lines[start:])))
    metrics = []
    for row in reader:
        name = (row.get("Metric Name") or "").strip()
        if not name:
            continue
        value_text = (row.get("Metric Value") or "").strip().replace(",", "")
        try:
            value = float(value_text)
        except ValueError:
            value = None
        metrics.append(
            {
                "kernel_name": (row.get("Kernel Name") or "").strip(),
                "section": (row.get("Section Name") or "").strip() or None,
                "metric_name": name,
                "metric_value": value,
                "metric_unit": (row.get("Metric Unit") or "").strip() or None,
                "invocation": invocation,
                "report_id": parse_int(row.get("ID")),
                "device_index": parse_int(row.get("Device")),
                "context_id": parse_int(row.get("Context")),
                "stream_id": parse_int(row.get("Stream")),
            }
        )
    return metrics


def parse_metrics(text: str, invocation: int = 1) -> list[dict]:
    lines = text.splitlines()
    header_index = None
    long_format = False
    for index, line in enumerate(lines):
        if "Kernel Name" in line:
            header_index = index
            long_format = "Metric Name" in line
            break
    if header_index is None:
        return []
    if long_format:
        return _parse_long_metrics(lines, header_index, invocation)

    rows = list(csv.reader(io.StringIO("\n".join(lines[header_index:]))))
    if len(rows) < 3:
        return []
    header = [column.strip() for column in rows[0]]
    units = [unit.strip() for unit in rows[1]] if len(rows) > 1 else []
    common = {
        "ID",
        "Process ID",
        "Process Name",
        "Host Name",
        "Kernel Name",
        "Context",
        "Stream",
        "Block Size",
        "Grid Size",
        "Device",
        "CC",
    }
    metric_columns = [
        (index, name)
        for index, name in enumerate(header)
        if name and name not in common
    ]

    metrics = []
    for values in rows[2:]:
        if not values or not any(value.strip() for value in values):
            continue
        record = dict(zip(header, values))
        kernel_name = (record.get("Kernel Name") or "").strip()
        if not kernel_name:
            continue
        device_index = parse_int(record.get("Device"))
        context_id = parse_int(record.get("Context"))
        stream_id = parse_int(record.get("Stream"))
        report_id = parse_int(record.get("ID"))
        for index, name in metric_columns:
            if index >= len(values):
                continue
            raw = (values[index] or "").strip().replace(",", "")
            if not raw:
                continue
            try:
                value = float(raw)
            except ValueError:
                continue
            unit = units[index] if index < len(units) else None
            metrics.append(
                {
                    "kernel_name": kernel_name,
                    "section": None,
                    "metric_name": name,
                    "metric_value": value,
                    "metric_unit": unit or None,
                    "invocation": invocation,
                    "report_id": report_id,
                    "device_index": device_index,
                    "context_id": context_id,
                    "stream_id": stream_id,
                }
            )
    return metrics


def capture_compute(
    exe: Path,
    kernels: list[dict],
    config: dict,
    app_args: list[str],
    out_root: Path,
    tool_name: str = "ncu",
    allow_app_crash: bool = False,
) -> dict:
    names = [kernel.get("mangled_name") for kernel in kernels]
    if not all(names) or len(set(names)) != len(names):
        raise ValueError("missing or ambiguous kernel identities")

    invocation = int(config.get("invocation", 1))
    tool = resolve_tool(tool_name)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    compute_dir = (
        out_root.expanduser().resolve() / f"{stamp}_{exe.stem}" / "compute"
    )
    compute_dir.mkdir(parents=True, exist_ok=True)
    report_path = compute_dir / "profile.ncu-rep"
    metrics_path = compute_dir / "metrics.csv"
    source_path = compute_dir / "source.txt"
    details_path = compute_dir / "details.txt"

    pattern = "^(" + "|".join(re.escape(name) for name in names) + ")$"
    command = tool + [
        "--kernel-id",
        f"::regex:{pattern}:{invocation}",
        "--kernel-name-base",
        "mangled",
        "--graph-profiling",
        config.get("graph_profiling", "node"),
        "--replay-mode",
        config.get("replay_mode", "kernel"),
        "--cache-control",
        config.get("cache_control", "all"),
        "--clock-control",
        config.get("clock_control", "base"),
        "--import-source",
        "yes",
        "--force-overwrite",
        "--export",
        str(report_path),
    ]
    for section in config.get("sections", []):
        command += ["--section", section]
    command += ["--", str(exe), *app_args]

    started_at = datetime.now(timezone.utc)
    completed = subprocess.run(command, check=False, cwd=exe.parent)
    ended_at = datetime.now(timezone.utc)
    app_exit_code = completed.returncode
    if not report_path.is_file() or report_path.stat().st_size == 0:
        raise RuntimeError(
            "Nsight Compute failed "
            f"(exit {app_exit_code}) and no report was written"
        )
    if app_exit_code != 0:
        if not allow_app_crash:
            raise RuntimeError(
                "application exited with code "
                f"{app_exit_code}; report retained at {report_path}"
            )
        print(
            f"warning: application exited with code {app_exit_code}; "
            "accepted explicitly"
        )

    imported = subprocess.run(
        tool
        + [
            "--import",
            str(report_path),
            "--csv",
            "--page",
            "raw",
            "--print-kernel-base",
            "mangled",
            "--print-units",
            "base",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    metrics_path.write_text(imported.stdout, encoding="utf-8")
    metrics = parse_metrics(imported.stdout, invocation)

    for page, path in (("source", source_path), ("details", details_path)):
        extra = (
            ["--print-source", "cuda,sass"] if page == "source" else []
        )
        exported = subprocess.run(
            tool + ["--import", str(report_path), "--page", page] + extra,
            check=True,
            capture_output=True,
            text=True,
        )
        path.write_text(exported.stdout, encoding="utf-8")

    captured = sorted(
        {row["kernel_name"] for row in metrics if row["kernel_name"]}
    )
    missing = [name for name in names if name not in captured]

    return {
        "report_path": str(report_path),
        "metrics_path": str(metrics_path),
        "source_path": str(source_path),
        "details_path": str(details_path),
        "tool_version": tool_version(tool),
        "started_at": started_at,
        "ended_at": ended_at,
        "app_exit_code": app_exit_code,
        "metrics": metrics,
        "captured_names": captured,
        "missing_names": missing,
    }

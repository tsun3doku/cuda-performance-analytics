import shutil
import subprocess
from datetime import datetime
from pathlib import Path


def resolve_exe(value: Path) -> Path | None:
    exe = value.expanduser().resolve()
    if not exe.is_file():
        found = shutil.which(str(value))
        if found:
            exe = Path(found).resolve()
    return exe if exe.is_file() else None


def capture(
    exe: Path,
    out_root: Path,
    nsys: str,
    app_args: list[str],
    duration: int = 0,
    capture_range: str = "none",
    nvtx_capture: str = "",
    hotkey_capture: str = "F12",
) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    nsys_dir = out_root.expanduser().resolve() / f"{stamp}_{exe.stem}" / "nsys"
    nsys_dir.mkdir(parents=True, exist_ok=True)

    command = [
        nsys,
        "profile",
        "--trace=cuda,nvtx",
        "--cuda-graph-trace=node",
        "--force-overwrite=true",
    ]
    if capture_range != "none":
        command += ["-c", capture_range]
    if capture_range == "nvtx" and nvtx_capture:
        command += ["-p", nvtx_capture]
    if capture_range == "hotkey":
        command += ["--hotkey-capture", hotkey_capture]
    if duration > 0:
        command += ["-d", str(duration)]
    command += [
        "-o",
        str(nsys_dir / "trace"),
        "--",
        str(exe),
        *app_args,
    ]

    subprocess.run(command, check=True, cwd=exe.parent)

    sqlite_path = nsys_dir / "trace.sqlite"
    subprocess.run(
        [
            nsys,
            "export",
            "--type=sqlite",
            "--force-overwrite=true",
            "-o",
            str(sqlite_path),
            str(nsys_dir / "trace.nsys-rep"),
        ],
        check=True,
        cwd=exe.parent,
    )
    return sqlite_path

# CUDA Performance Analytics

An automated profiling data pipeline for CUDA applications. 
Nsight Systems and Compute captures are exported to SQLite & CSV, stored in MySQL, and analyzed with SQL and visualized with Streamlit

![CUDA Performance Analytics dashboard](image.jpg)

## Requirements

- Windows, NVIDIA GPU, Nsight Systems on `PATH`
- Nsight Compute on `PATH` for `--compute-only` and Diagnostics
- Python 3.10+
- MySQL Server 8.0+

## Setup

1. Install dependencies:

   ```powershell
   pip install -r requirements.txt
   ```

2. Have a MySQL server running.
   The setup script uses `localhost:3306`, database `cuda_perf_analytics`, administrator `root`, and application user `perf` by default. 
    It asks only for the MySQL root password.

   ```powershell
   python python\init_db.py
   ```
   To verify an existing installation:

   ```powershell
   python python\init_db.py --check
   ```
   Administrator privileges are used only during initialization.

## Usage

```powershell
python python\run.py "C:\path\to\application.exe" --run-name "base"
```

or if you set your application on the PATH environment variable

```powershell
python python\run.py application_name --run-name "base"
```

`--run-name` is optional but ideal when comparing multiple runs and keeping track of build change performance

The application is launched under Nsight Systems. 
Default `config.json`, collection uses hotkey capture for up to 20 seconds: load the scene, start the simulation, press **F12** to begin, press **F12** again (or ideally wait out the duration) to stop. 
The run exports the capture and prints the top kernels by GPU time.

A Nsight Compute capture can be attached to an existing Systems session with `--compute-only <session_id>`. 
Nsight Compute is only required for that mode and for the Diagnostics dashboard page.

20 seconds is the default run duration, edit the `config.json` for your needs.

For applications using CUDA graphs, `--cuda-graph-trace=node` is always enabled so individual kernel nodes are recorded.

## Visualization

The streamlit dashboard runs locally against the SQL views

```powershell
streamlit run python/dashboard.py
```
It reads `.env` and provides three pages:

- **Session** - session totals, a treemap showing which kernels consume the most GPU time.
- **Trends** - per-kernel latency across cumulative runs.
- **Diagnostics** - Nsight Compute occupancy, memory, warp stalls, instructions, and local memory.
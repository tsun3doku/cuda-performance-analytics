# CUDA Performance Analytics

An automated profiling data pipeline for CUDA applications. 
Nsight Systems and Compute captures are exported to SQLite & CSV, stored in MySQL, and analyzed with SQL and visualized with Streamlit

## Requirements

- Windows, NVIDIA GPU, Nsight Systems & Compute on `PATH` 
- Python 
- MySQL Server 

## Setup

1. Install dependencies:

   ```powershell
   pip install -r requirements.txt
   ```

2. As an administrator, create the database and initialize the schema:

   ```sql
   CREATE DATABASE IF NOT EXISTS cuda_perf_analytics
     CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
   ```

   With `cuda_perf_analytics` selected, execute `sql\schema.sql` and then
   `sql\views.sql`. These scripts are never run automatically; ingestion
   refuses a database whose schema version or required objects are missing.

   For an existing database created before per-launch Compute report IDs,
   execute `sql\migrations\002_compute_report_identity.sql` once before
   re-running the schema and views scripts.

3. Create an application user:

   ```sql
   CREATE USER IF NOT EXISTS 'perf'@'localhost' IDENTIFIED BY 'your_password';
   GRANT SELECT, INSERT, UPDATE, DELETE ON cuda_perf_analytics.* TO 'perf'@'localhost';
   ```

4. Copy `.env.example` to `.env` and fill in the credentials.


## Usage

```powershell
python python\run.py your_application_name --run-name "base or whatever"
```

The application is launched under Nsight Systems. Default `config.json`, collection uses hotkey capture (F12) for up to 20 seconds: load the scene, start the simulation, press F12 to begin, press F12 again (or ideally wait out the duration) to stop. The run exports the capture and prints the top kernels by GPU time.

A Nsight Compute capture requires a separate run using --compute-only.

For applications using CUDA graphs, `--cuda-graph-trace=node` is always enabled so individual kernel nodes are recorded.

## Visualization

The streamlit dashboard runs locally against the SQL views

```powershell
streamlit run python/dashboard.py
```
It reads `.env` and provides three pages:

- **Session** - session totals, a treemap showing which kernels consume the most GPU time and the highest p95 latencies.
- **Trends** - per-kernel latency across cumulative runs on a numeric run axis, with log-scale option, baseline-relative mode, and a regression table comparing avg/p50/p95 against a baseline run.
- **Diagnostics** - Nsight Compute occupancy, memory, warp stalls, instructions, and local memory.
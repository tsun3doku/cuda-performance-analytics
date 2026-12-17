import json
from pathlib import Path

import altair as alt
import mysql.connector
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from ingest import connect

alt.data_transformers.disable_max_rows()

st.set_page_config(page_title="CUDA Performance Analytics", layout="wide")
st.markdown(
    """
<style>
.treemaplayer g.slice:hover > path.surface {
    stroke: #ffffff !important;
    stroke-width: 3px !important;
    filter: drop-shadow(0px 0px 1px #111111);
}
.js-plotly-plot .modebar {
    left: 8px !important;
    right: auto !important;
}
</style>
""",
    unsafe_allow_html=True,
)
st.title("CUDA Performance Analytics")


@st.cache_data(ttl=30, max_entries=32, show_spinner=False)
def query(sql: str, params: tuple | None = None) -> pd.DataFrame:
    database = connect()
    try:
        cursor = database.cursor()
        if params is None:
            cursor.execute(sql)
        else:
            cursor.execute(sql, params)
        columns = [column[0] for column in cursor.description]
        rows = cursor.fetchall()
    finally:
        database.close()
    return pd.DataFrame(rows, columns=columns)


def load_scope() -> str:
    path = Path(__file__).resolve().parents[1] / "config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
        scope = config.get("analysis", {}).get("scope", "graph")
    except (OSError, ValueError):
        scope = "graph"
    return scope if scope in ("graph", "all") else "graph"


def series_labels(
    frame: pd.DataFrame,
    id_column: str = "kernel_id",
    name_column: str = "short_name",
) -> dict:
    counts = frame.groupby(name_column)[id_column].nunique()
    labels = {}
    for group_id, name in frame.drop_duplicates(id_column)[
        [id_column, name_column]
    ].itertuples(index=False):
        base = name if name else f"kernel {group_id}"
        if counts.get(base, 0) > 1:
            base = f"{base} [{group_id}]"
        labels[group_id] = base
    return labels


def treemap_figure(frame: pd.DataFrame) -> go.Figure:
    background = "#F7F7F4"
    root_label = (
        f"Top {len(frame)} kernel time — {frame['total_ms'].sum():,.1f} ms"
    )
    figure = go.Figure(
        go.Treemap(
            ids=["root"] + frame["kernel_id"].astype(str).tolist(),
            labels=[root_label] + frame["series"].tolist(),
            parents=[""] + ["root"] * len(frame),
            values=[frame["total_ms"].sum()] + frame["total_ms"].tolist(),
            branchvalues="total",
            customdata=[[None, None, None, None]]
            + frame[["avg_ms", "share_pct", "calls", "kernel_id"]].values.tolist(),
            marker=dict(
                colors=[background] + frame["share_pct"].tolist(),
                colorscale="Viridis",
                showscale=True,
                colorbar=dict(
                    title="Share %",
                    thickness=12,
                    outlinewidth=0,
                ),
                line=dict(
                    color=background,
                    width=0.5,
                ),
                pad=dict(t=28, l=0, r=0, b=0),
            ),
            outsidetextfont=dict(
                color="#333333",
                size=14,
            ),
            texttemplate="%{label}<br>%{value:.1f} ms",
            textposition="top left",
            textfont=dict(size=18),
            tiling=dict(
                packing="squarify",
                pad=1,
            ),
            pathbar=dict(visible=True),
            hovertemplate=(
                "%{label}"
                "<br>Total: %{value:.1f} ms"
                "<br>Average: %{customdata[0]:.3f} ms"
                "<br>Share: %{customdata[1]:.2f}%"
                "<br>Calls: %{customdata[2]:,.0f}"
                "<extra></extra>"
            ),
        )
    )

    figure.update_layout(
        autosize=True,
        height=520,
        margin=dict(l=0, r=0, t=0, b=0),
        paper_bgcolor=background,
        plot_bgcolor=background,
        font=dict(color="#333333"),
        uniformtext=dict(
            minsize=10,
            mode="hide",
        ),
        hoverlabel=dict(
            bgcolor="#F7F7F4",
            bordercolor="#333333",
            font=dict(color="#333333", size=13),
        ),
    )

    return figure


def render_kernel_details(
    session_id: int,
    kernel_id: int,
    scope: str,
    stats: pd.DataFrame,
    session_seconds: float,
) -> None:
    row = stats[stats["kernel_id"].astype(int) == int(kernel_id)].iloc[0]
    st.divider()
    st.subheader(row["series"])

    calls = int(row["calls"])
    calls_per_sec = (
        calls / float(session_seconds)
        if float(session_seconds) > 0
        else float("nan")
    )
    metrics = st.columns(7)
    metrics[0].metric("GPU share", f"{float(row['share_pct']):.1f}%")
    metrics[1].metric("Calls", f"{calls:,}")
    metrics[2].metric("Calls/s", f"{calls_per_sec:,.2f}")
    metrics[3].metric("Mean", f"{float(row['avg_ms']):.3f} ms")
    metrics[4].metric("Median", f"{float(row['p50_ms']):.3f} ms")
    metrics[5].metric("P95", f"{float(row['p95_ms']):.3f} ms")
    metrics[6].metric("Max", f"{float(row['max_ms']):.3f} ms")

    graph_filter = " AND graph_id IS NOT NULL" if scope == "graph" else ""
    executions = query(
        f"""
        SELECT start_ns, duration_ns,
               grid_x, grid_y, grid_z, block_x, block_y, block_z,
               registers_per_thread, static_shared_memory_b,
               dynamic_shared_memory_b, local_memory_per_thread_b
        FROM kernel_executions
        WHERE session_id = {int(session_id)}
          AND kernel_id = {int(kernel_id)}
          {graph_filter}
        """
    )
    if executions.empty:
        st.info("No executions recorded for this kernel in the current scope.")
        return

    executions["duration_ms"] = (
        pd.to_numeric(executions["duration_ns"], errors="coerce") / 1e6
    )
    session_start = query(
        f"""
        SELECT MIN(start_ns) AS first_ns FROM kernel_executions
        WHERE session_id = {int(session_id)} {graph_filter}
        """
    )["first_ns"].iloc[0]
    executions["time_s"] = (
        pd.to_numeric(executions["start_ns"], errors="coerce")
        - float(session_start)
    ) / 1e9

    histogram = (
        alt.Chart(executions)
        .mark_bar(color="#2F6FBA")
        .encode(
            x=alt.X(
                "duration_ms:Q",
                bin=alt.Bin(maxbins=40),
                title="Duration (ms)",
            ),
            y=alt.Y("count():Q", title="Executions"),
        )
        .properties(height=220, title="Execution-time distribution")
        .configure_axis(
            labelColor="#333333",
            titleColor="#333333",
            gridColor="#E2E2DC",
        )
    )
    timeline = (
        alt.Chart(executions)
        .mark_point(size=12, opacity=0.45, color="#2F6FBA")
        .encode(
            x=alt.X("time_s:Q", title="Capture time (s)"),
            y=alt.Y("duration_ms:Q", title="Duration (ms)"),
            tooltip=[
                alt.Tooltip("time_s:Q", format=".2f", title="time (s)"),
                alt.Tooltip(
                    "duration_ms:Q", format=".3f", title="duration (ms)"
                ),
            ],
        )
        .properties(height=220, title="Latency over capture timeline")
        .configure_axis(
            labelColor="#333333",
            titleColor="#333333",
            gridColor="#E2E2DC",
        )
    )
    left, right = st.columns(2)
    with left:
        st.altair_chart(histogram, use_container_width=True)
    with right:
        st.altair_chart(timeline, use_container_width=True)

    config_columns = [
        "grid_x",
        "grid_y",
        "grid_z",
        "block_x",
        "block_y",
        "block_z",
        "registers_per_thread",
        "static_shared_memory_b",
        "dynamic_shared_memory_b",
        "local_memory_per_thread_b",
    ]
    config_source = executions.copy()
    for column in config_columns:
        config_source[column] = pd.to_numeric(
            config_source[column], errors="coerce"
        ).astype("Int64")
    configs = (
        config_source.groupby(config_columns, dropna=False)
        .size()
        .reset_index(name="Calls")
        .sort_values("Calls", ascending=False)
    )
    configs["Grid"] = configs[["grid_x", "grid_y", "grid_z"]].apply(
        lambda row: " × ".join(
            "?" if pd.isna(value) else str(int(value)) for value in row
        ),
        axis=1,
    )
    configs["Block"] = configs[["block_x", "block_y", "block_z"]].apply(
        lambda row: " × ".join(
            "?" if pd.isna(value) else str(int(value)) for value in row
        ),
        axis=1,
    )
    configs["Registers/thread"] = configs["registers_per_thread"]
    configs["Shared memory (B)"] = (
        configs["static_shared_memory_b"] + configs["dynamic_shared_memory_b"]
    )
    configs["Local memory/thread (B)"] = configs["local_memory_per_thread_b"]
    st.caption(f"{len(configs)} launch configuration(s)")
    st.dataframe(
        configs[
            [
                "Grid",
                "Block",
                "Registers/thread",
                "Shared memory (B)",
                "Local memory/thread (B)",
                "Calls",
            ]
        ],
        use_container_width=True,
        hide_index=True,
    )

    try:
        profile = query(
            f"""
            SELECT session_id FROM kernel_profiles
            WHERE systems_session_id = {int(session_id)}
              AND kernel_id = {int(kernel_id)}
            ORDER BY session_id DESC
            LIMIT 1
            """
        )
    except mysql.connector.Error:
        profile = pd.DataFrame()
    if not profile.empty:
        compute_session = int(profile["session_id"].iloc[0])
        if st.button("Open Diagnostics", key=f"diag_{kernel_id}"):
            st.session_state["diag_baseline"] = compute_session
            st.session_state["diag_kernel"] = int(kernel_id)
            st.session_state["goto_diagnostics"] = True
            st.rerun()


def render_session_page(scope: str) -> None:
    view = "v_kernel_graph_stats" if scope == "graph" else "v_kernel_session_stats"
    runs = query(
        "SELECT * FROM v_run_overview "
        "WHERE profiler = 'systems' "
        "ORDER BY started_at_utc DESC, session_id DESC"
    )
    if runs.empty:
        st.warning("No runs ingested yet.")
        return
    labels = {
        int(row.session_id): (
            f"{str(row.run_label or 'unnamed').strip()} | "
            f"{row.application} | {row.started_at_utc}"
        )
        for row in runs.itertuples()
    }
    session_id = st.sidebar.selectbox(
        "Session", list(labels), format_func=labels.get
    )
    run = runs[runs["session_id"] == session_id].iloc[0]

    first, second, third, fourth = st.columns(4)
    first.metric("Session duration", f"{float(run['session_seconds']):.1f} s")
    second.metric("Executions", f"{int(run['executions']):,}")
    third.metric("Kernel time", f"{float(run['total_kernel_ms']) / 1000:.2f} s")
    fourth.metric(
        "Graph kernel time", f"{float(run['graph_kernel_ms']) / 1000:.2f} s"
    )

    stats = query(
        f"""
        SELECT kernel_id, short_name, calls,
               total_ns / 1e6 AS total_ms,
               avg_ns / 1e6 AS avg_ms,
               p50_ns / 1e6 AS p50_ms,
               p95_ns / 1e6 AS p95_ms,
               max_ns / 1e6 AS max_ms,
               share_pct
        FROM {view}
        WHERE session_id = {int(session_id)}
        ORDER BY total_ns DESC
        """
    )
    if stats.empty:
        st.info("No kernel executions in the selected scope.")
        return
    labels_map = series_labels(stats)
    stats["series"] = stats["kernel_id"].map(labels_map).astype(str)
    for column in ("total_ms", "avg_ms", "p50_ms", "p95_ms", "max_ms"):
        stats[column] = pd.to_numeric(stats[column], errors="coerce")

    top = stats.head(15).copy()
    top["share_pct"] = top["share_pct"].astype(float)
    top["total_ms"] = top["total_ms"].astype(float)
    top["avg_ms"] = top["avg_ms"].astype(float)
    top["calls"] = top["calls"].astype(int)
    kernel_choices = {
        int(row.kernel_id) for row in stats.itertuples()
    }
    st.subheader("Kernel GPU time share")

    event = st.plotly_chart(
        treemap_figure(top),
        use_container_width=True,
        theme=None,
        on_select="rerun",
        selection_mode="points",
        key=f"treemap_{session_id}_{scope}",
    )

    selection = getattr(event, "selection", None)
    points = getattr(selection, "points", None)
    if points is None and isinstance(selection, dict):
        points = selection.get("points")
    points = points or []

    if points:
        point = points[0]
        node_id = (
            str(point.get("id", "")) if isinstance(point, dict) else ""
        )
        if node_id.isdigit() and int(node_id) in kernel_choices:
            render_kernel_details(
                int(session_id),
                int(node_id),
                scope,
                stats,
                float(run["session_seconds"]),
            )
        else:
            st.caption("Click a kernel tile to inspect it.")
    else:
        st.caption("Click a kernel tile to inspect it.")


def render_systems_trends(scope: str) -> None:
    view = "v_kernel_graph_stats" if scope == "graph" else "v_kernel_session_stats"
    st.subheader("Kernel metrics over runs")

    metric = st.sidebar.selectbox(
        "Metric",
        ("avg_ms", "p50_ms", "p95_ms", "total_ms", "calls_per_sec"),
    )
    window = st.sidebar.selectbox("Sessions", ("Last 10", "Last 25", "Last 50", "All"))
    same_duration = st.sidebar.checkbox("Only same capture duration", value=True)

    data = query(
        f"""
        SELECT p.id AS session_id, r.id AS run_id,
               r.label AS run_label, v.label AS variant_label,
               a.name AS application,
               p.started_at_utc,
               TIMESTAMPDIFF(
                   MICROSECOND, p.started_at_utc, p.ended_at_utc
               ) / 1e6 AS session_seconds,
               JSON_EXTRACT(p.capture_config, '$.RUN_DURATION_MS') AS duration_ms,
               r.parameters AS run_parameters,
               s.kernel_group_key, s.logical_kernel_name,
               s.kernel_id, s.short_name, s.calls, s.total_ns,
               s.avg_ns / 1e6 AS avg_ms,
               s.p50_ns / 1e6 AS p50_ms,
               s.p95_ns / 1e6 AS p95_ms,
               s.total_ns / 1e6 AS total_ms
        FROM {view} s
        JOIN profiling_sessions p ON p.id = s.session_id
        JOIN benchmark_runs r ON r.id = p.run_id
        JOIN variants v ON v.id = r.variant_id
        JOIN applications a ON a.id = r.application_id
        ORDER BY p.started_at_utc
        """
    )
    if data.empty:
        st.warning("No kernel data yet.")
        return

    data["duration_ms"] = pd.to_numeric(
        data["duration_ms"].astype(str).str.strip('"'), errors="coerce"
    )
    data["session_seconds"] = pd.to_numeric(
        data["session_seconds"], errors="coerce"
    )
    duration = data["session_seconds"].where(data["session_seconds"].gt(0))
    data["calls_per_sec"] = data["calls"] / duration
    application = st.sidebar.selectbox(
        "Application", sorted(data["application"].dropna().unique())
    )
    data = data[data["application"] == application]
    if data.empty:
        st.info("No kernel data for this application.")
        return
    sessions = data[
        [
            "session_id",
            "run_id",
            "run_label",
            "variant_label",
            "started_at_utc",
            "duration_ms",
        ]
    ].drop_duplicates().sort_values("started_at_utc")

    if window != "All":
        sessions = sessions.tail(int(window.split()[-1]))

    excluded = 0
    if same_duration and sessions["duration_ms"].notna().any():
        common = sessions["duration_ms"].mode().iloc[0]
        excluded = int((sessions["duration_ms"] != common).sum())
        sessions = sessions[sessions["duration_ms"] == common]

    if sessions.empty:
        st.info("No comparable sessions.")
        return

    sessions = sessions.reset_index(drop=True)
    sessions["display_run"] = range(1, len(sessions) + 1)
    run_labels = {
        int(row.session_id): (
            f"{row.run_label or 'unnamed'} [{row.session_id}]"
        )
        for row in sessions.itertuples()
    }
    sessions["run_short"] = sessions["session_id"].map(run_labels)
    session_ids = list(run_labels)

    display = st.sidebar.radio("Display", ("Absolute", "% vs baseline"))
    latest_session = int(sessions["session_id"].iloc[-1])
    baseline_id = st.sidebar.selectbox(
        "Baseline",
        session_ids,
        format_func=run_labels.get,
        index=max(0, len(session_ids) - 2),
        key=f"baseline_{latest_session}",
    )
    compare_id = st.sidebar.selectbox(
        "Compare run",
        session_ids,
        format_func=run_labels.get,
        index=len(session_ids) - 1,
        key=f"compare_{latest_session}",
    )
    log_scale = st.sidebar.checkbox(
        "Log scale (Y)",
        value=False,
        disabled=(display != "Absolute" or metric == "calls_per_sec"),
    )
    if display != "Absolute" or metric == "calls_per_sec":
        log_scale = False
    noise = st.sidebar.slider("Tolerance (%)", 0.0, 10.0, 2.0, 0.5)

    data = data[data["session_id"].isin(sessions["session_id"])].merge(
        sessions[["session_id", "run_short", "display_run"]],
        on="session_id",
        validate="many_to_one",
    )
    data["group_label"] = data["logical_kernel_name"].fillna(
        data["short_name"]
    )
    labels_map = series_labels(
        data, "kernel_group_key", "group_label"
    )
    name_counts = {}
    for name in labels_map.values():
        name_counts[name] = name_counts.get(name, 0) + 1
    labels_map = {
        key: (
            name
            if name_counts[name] == 1
            else f"{name} [{key}]"
        )
        for key, name in labels_map.items()
    }
    data["series"] = data["kernel_group_key"].map(labels_map).astype(str)
    all_data = data
    totals = all_data.groupby("kernel_group_key")["total_ns"].sum().sort_values(
        ascending=False
    )
    chosen_keys = st.multiselect(
        "Kernels",
        list(totals.index),
        default=list(totals.head(10).index),
        format_func=labels_map.get,
    )
    if not chosen_keys:
        st.info("Select at least one kernel.")
        return

    data = all_data[
        all_data["kernel_group_key"].isin(chosen_keys)
    ].copy()
    data["value"] = pd.to_numeric(data[metric], errors="coerce")
    metric_unit = "calls/s" if metric == "calls_per_sec" else "ms"

    if display == "% vs baseline" and baseline_id is not None:
        baseline_values = (
            data[data["session_id"] == baseline_id]
            .set_index("kernel_group_key")["value"]
        )
        data["baseline_value"] = data["kernel_group_key"].map(baseline_values)
        defined_baseline = data["baseline_value"].where(
            data["baseline_value"].ne(0)
        )
        data["plot_value"] = (
            data["value"] / defined_baseline - 1
        ) * 100
        y_title = f"% change vs {run_labels[baseline_id]}"
    else:
        data["plot_value"] = data["value"]
        y_title = f"{metric} ({metric_unit})"

    caption = f"{len(sessions)} session(s)"
    if excluded:
        caption += f", {excluded} excluded (different duration)"
    if len(sessions) == 1:
        caption += " | one run only, so each kernel is a single point"
    if display == "% vs baseline":
        caption += f" | values relative to {run_labels[baseline_id]}"
    if log_scale:
        caption += " | log scale"
    st.caption(caption)

    tooltip = [
        alt.Tooltip("display_run:Q", title="run", format=".0f"),
        alt.Tooltip("run_short:N", title="name"),
        alt.Tooltip("series:N", title="kernel"),
        alt.Tooltip(
            "kernel_group_key:N", title="kernel group"
        ),
        alt.Tooltip(
            "value:Q",
            format=".3f",
            title=(
                f"{metric} ({metric_unit})"
                if display == "Absolute"
                else "% vs baseline"
            ),
        ),
        alt.Tooltip("calls:Q", title="calls"),
        alt.Tooltip("calls_per_sec:Q", format=".3f", title="calls/s"),
        alt.Tooltip("run_parameters:N", title="parameters"),
    ]
    if display == "% vs baseline":
        tooltip.append(
            alt.Tooltip("plot_value:Q", format="+.1f", title="% vs baseline")
        )

    chart = (
        alt.Chart(data)
        .mark_line(point=True)
        .encode(
            x=alt.X(
                "display_run:Q",
                title="Run (chronological)",
                axis=alt.Axis(tickMinStep=1, format="d", grid=False),
                scale=alt.Scale(zero=False),
            ),
            y=alt.Y(
                "plot_value:Q",
                title=y_title,
                scale=alt.Scale(type="log") if log_scale else alt.Scale(),
            ),
            color=alt.Color(
                "series:N",
                title="kernel",
                legend=alt.Legend(columns=1, labelLimit=280),
            ),
            tooltip=tooltip,
        )
        .properties(height=460)
        .configure(background="transparent")
        .configure_axis(
            labelColor="#333333",
            titleColor="#333333",
            gridColor="#E2E2DC",
            domainColor="#B9B9B0",
        )
        .configure_legend(
            labelColor="#333333",
            titleColor="#333333",
        )
        .configure_view(stroke=None)
    )
    st.altair_chart(chart, use_container_width=True)

    pivot = data.pivot(
        index="session_id", columns="kernel_group_key", values="plot_value"
    ).reindex(session_ids)
    pivot.index = [run_labels[int(session_id)] for session_id in pivot.index]
    pivot.columns = [labels_map.get(key, key) for key in pivot.columns]
    with st.expander("Values per run"):
        st.dataframe(pivot, use_container_width=True)

    st.divider()
    st.subheader("Run Comparison")
    if len(session_ids) < 2:
        st.info("Add another run to enable run comparison.")
        return
    if compare_id == baseline_id:
        st.info("Select different baseline and comparison runs.")
        return
    st.caption(
        f"{run_labels[compare_id]} vs {run_labels[baseline_id]}"
    )

    both = all_data[
        all_data["session_id"].isin([baseline_id, compare_id])
    ].copy()
    current_rows = both[both["session_id"] == compare_id].set_index(
        "kernel_group_key"
    )
    baseline_rows = both[both["session_id"] == baseline_id].set_index(
        "kernel_group_key"
    )

    joined = current_rows.join(
        baseline_rows,
        how="inner",
        suffixes=("_current", "_baseline"),
        validate="one_to_one",
    )
    table = pd.DataFrame(index=joined.index)
    table["calls_baseline"] = joined["calls_baseline"].astype(int)
    table["calls"] = joined["calls_current"].astype(int)
    seconds_baseline = joined["session_seconds_baseline"].astype(float)
    seconds_current = joined["session_seconds_current"].astype(float)
    table["calls_per_sec_baseline"] = table["calls_baseline"] / (
        seconds_baseline.where(seconds_baseline.gt(0))
    )
    table["calls_per_sec_current"] = table["calls"] / (
        seconds_current.where(seconds_current.gt(0))
    )
    for column, label in (
        ("avg_ms", "avg"),
        ("p50_ms", "p50"),
        ("p95_ms", "p95"),
    ):
        base = joined[f"{column}_baseline"].astype(float)
        now = joined[f"{column}_current"].astype(float)
        table[f"{label}_baseline"] = base
        table[f"{label}_current"] = now
        table[f"{label} Δ%"] = (
            now / base.where(base.ne(0)) - 1
        ) * 100

    table["latency_impact_ms"] = (
        table["avg_current"] - table["avg_baseline"]
    ) * table["calls"]
    table["total_delta_ms"] = (
        joined["total_ns_current"].astype(float)
        - joined["total_ns_baseline"].astype(float)
    ) / 1e6
    table.insert(0, "kernel", joined["series_current"].astype(str))
    table = table.sort_values(
        "latency_impact_ms",
        key=lambda values: values.abs(),
        ascending=False,
    ).reset_index(drop=True)

    top = table[table["avg Δ%"].notna()].head(10).copy()
    top["change"] = top["avg Δ%"].astype(float)
    top["bucket"] = "Within tolerance"
    top.loc[top["change"] > noise, "bucket"] = "Slower"
    top.loc[top["change"] < -noise, "bucket"] = "Faster"
    spread = float(top["change"].abs().max())
    limit = max(1.0, spread * 1.15)
    order = top["kernel"].tolist()

    bars = (
        alt.Chart(top)
        .mark_bar()
        .encode(
            x=alt.X(
                "change:Q",
                title="Mean latency change vs baseline (%)",
                scale=alt.Scale(domain=[-limit, limit]),
            ),
            y=alt.Y(
                "kernel:N",
                sort=order,
                title=None,
                axis=alt.Axis(labelLimit=400, labelOverlap=False),
            ),
            color=alt.Color(
                "bucket:N",
                scale=alt.Scale(
                    domain=["Faster", "Within tolerance", "Slower"],
                    range=["#1b7f3b", "#9e9e9e", "#c62828"],
                ),
                legend=None,
            ),
            tooltip=[
                alt.Tooltip("kernel:N", title="kernel"),
                alt.Tooltip("change:Q", format="+.2f", title="mean Δ%"),
                alt.Tooltip(
                    "latency_impact_ms:Q",
                    format="+.1f",
                    title="latency impact (ms)",
                ),
                alt.Tooltip(
                    "total_delta_ms:Q",
                    format="+.1f",
                    title="total Δ (ms)",
                ),
            ],
        )
    )
    positive_labels = (
        alt.Chart(top[top["change"] >= 0])
        .mark_text(fontSize=10, color="#333333", align="left", dx=4)
        .encode(
            x=alt.X("change:Q"),
            y=alt.Y("kernel:N", sort=order),
            text=alt.Text("change:Q", format="+.1f"),
        )
    )
    negative_labels = (
        alt.Chart(top[top["change"] < 0])
        .mark_text(fontSize=10, color="#333333", align="right", dx=-4)
        .encode(
            x=alt.X("change:Q"),
            y=alt.Y("kernel:N", sort=order),
            text=alt.Text("change:Q", format="+.1f"),
        )
    )
    rule = (
        alt.Chart(pd.DataFrame({"x": [0]}))
        .mark_rule(color="#555555", strokeWidth=1)
        .encode(x="x:Q")
    )
    comparison = (
        (bars + rule + positive_labels + negative_labels)
        .properties(height=alt.Step(30))
        .configure(background="transparent")
        .configure_axis(
            labelColor="#333333",
            titleColor="#333333",
            gridColor="#E2E2DC",
            domainColor="#B9B9B0",
        )
        .configure_view(stroke=None)
    )
    if top.empty:
        st.info("No defined percentage changes to chart.")
    else:
        st.markdown("**Mean latency change vs baseline**")
        st.altair_chart(comparison, use_container_width=True)

    show_absolute = st.checkbox("Show absolute values", value=False)

    column_names = {
        "kernel": "Kernel",
        "calls_baseline": "Calls baseline",
        "calls": "Calls current",
        "calls_per_sec_baseline": "Calls/s baseline",
        "calls_per_sec_current": "Calls/s current",
        "avg_baseline": "Mean baseline (ms)",
        "avg_current": "Mean current (ms)",
        "avg Δ%": "Mean Δ%",
        "p50_baseline": "Median baseline (ms)",
        "p50_current": "Median current (ms)",
        "p50 Δ%": "Median Δ%",
        "p95_baseline": "P95 baseline (ms)",
        "p95_current": "P95 current (ms)",
        "p95 Δ%": "P95 Δ%",
        "latency_impact_ms": "Latency impact (ms)",
        "total_delta_ms": "Total Δ (ms)",
    }

    columns = (
        list(column_names)
        if show_absolute
        else [
            "kernel",
            "avg Δ%",
            "p50 Δ%",
            "p95 Δ%",
            "calls_per_sec_baseline",
            "calls_per_sec_current",
            "latency_impact_ms",
            "total_delta_ms",
        ]
    )
    shown = table[columns].rename(columns=column_names)

    delta_columns = ["Mean Δ%", "Median Δ%", "P95 Δ%"]
    impact_columns = ["Latency impact (ms)", "Total Δ (ms)"]
    rate_columns = ["Calls/s baseline", "Calls/s current"]

    def delta_color(value: float) -> str:
        if pd.isna(value):
            return ""
        if value > noise:
            return "color: #c62828; font-weight: 600"
        if value < -noise:
            return "color: #1b7f3b; font-weight: 600"
        return "color: #777777"

    styled = shown.style.map(delta_color, subset=delta_columns)
    styled = styled.format({column: "{:+.1f}" for column in delta_columns})
    styled = styled.format({column: "{:+.1f}" for column in impact_columns})
    styled = styled.format({column: "{:.2f}" for column in rate_columns})
    if show_absolute:
        millisecond_columns = [
            column
            for column in shown.columns
            if "(ms)" in column and column not in impact_columns
        ]
        if millisecond_columns:
            styled = styled.format(
                {column: "{:.3f}" for column in millisecond_columns}
            )
        styled = styled.format({
            "Calls baseline": "{:,}",
            "Calls current": "{:,}",
        })

    st.dataframe(styled, use_container_width=True, hide_index=True)


COMPUTE_TREND_METRICS = [
    (
        "sm__warps_active.avg.pct_of_peak_sustained_active",
        "Achieved occupancy",
        "%",
        1.0,
    ),
    (
        "sm__maximum_warps_per_active_cycle_pct",
        "Theoretical occupancy",
        "%",
        1.0,
    ),
    ("launch__registers_per_thread", "Registers/thread", "", 1.0),
    (
        "sm__throughput.avg.pct_of_peak_sustained_elapsed",
        "SM throughput",
        "%",
        1.0,
    ),
    (
        "gpu__dram_throughput.avg.pct_of_peak_sustained_elapsed",
        "DRAM throughput",
        "%",
        1.0,
    ),
    (
        "l1tex__throughput.avg.pct_of_peak_sustained_active",
        "L1TEX throughput",
        "%",
        1.0,
    ),
    (
        "lts__throughput.avg.pct_of_peak_sustained_elapsed",
        "L2 throughput",
        "%",
        1.0,
    ),
    (
        "sm__pipe_fp64_cycles_active.avg.pct_of_peak_sustained_elapsed",
        "FP64 pipe utilization",
        "%",
        1.0,
    ),
    (
        "sm__pipe_fma_cycles_active.avg.pct_of_peak_sustained_elapsed",
        "FMA pipe utilization",
        "%",
        1.0,
    ),
]


def render_trends_page() -> None:
    profiler = st.sidebar.radio("Profiler", ("Systems", "Compute"))
    if profiler == "Compute":
        render_compute_trends()
        return
    scope = st.sidebar.selectbox(
        "Kernel scope",
        ("graph", "all"),
        index=0 if load_scope() == "graph" else 1,
    )
    render_systems_trends(scope)


def render_compute_trends() -> None:
    st.subheader("Hardware counter trends")

    sessions = query(
        """
        SELECT p.id AS session_id, p.started_at_utc AS captured_at,
               r.id AS run_id, r.label AS run_label,
               a.name AS application
        FROM profiling_sessions p
        JOIN benchmark_runs r ON r.id = p.run_id
        JOIN applications a ON a.id = r.application_id
        WHERE p.profiler = 'compute'
        ORDER BY p.started_at_utc
        """
    )
    if sessions.empty:
        st.info("No Nsight Compute sessions yet.")
        return

    applications = sorted(sessions["application"].dropna().unique())
    application = st.sidebar.selectbox("Application", applications)
    sessions = sessions[sessions["application"] == application]
    if sessions.empty:
        st.info("No compute sessions for this application.")
        return

    window = st.sidebar.selectbox("Sessions", ("Last 10", "Last 25", "All"))
    if window != "All":
        sessions = sessions.tail(int(window.split()[-1]))

    sessions["label"] = (
        "run "
        + sessions["run_id"].astype(str)
        + " "
        + sessions["run_label"].fillna("").astype(str).str.strip()
        + " | compute "
        + sessions["session_id"].astype(str)
    )
    order = list(sessions["label"])

    metric_options = {
        entry[1]: entry for entry in COMPUTE_TREND_METRICS
    }
    metric_label = st.sidebar.selectbox(
        "Metric", list(metric_options)
    )
    name, label, unit, scale = metric_options[metric_label]

    session_ids = ", ".join(
        str(int(value)) for value in sessions["session_id"]
    )
    groups = query(
        f"""
        SELECT DISTINCT
            CASE
                WHEN gm.logical_kernel_id IS NOT NULL
                    THEN CONCAT('logical:', gm.logical_kernel_id)
                ELSE CONCAT('kernel:', k.id)
            END AS group_key,
            COALESCE(lk.name, k.short_name) AS label,
            p.session_id, p.kernel_id
        FROM kernel_profiles p
        JOIN kernels k ON k.id = p.kernel_id
        LEFT JOIN kernel_group_members gm ON gm.kernel_id = k.id
        LEFT JOIN logical_kernels lk ON lk.id = gm.logical_kernel_id
        WHERE p.session_id IN ({session_ids})
        """
    )
    if groups.empty:
        st.info("No kernels profiled in the selected sessions.")
        return

    labels_map = series_labels(groups, "group_key", "label")
    groups["series"] = groups["group_key"].map(labels_map)
    group_options = (
        groups.drop_duplicates("group_key")
        .set_index("group_key")["series"]
        .to_dict()
    )
    group_key = st.sidebar.selectbox(
        "Kernel", list(group_options), format_func=group_options.get
    )
    kernel_ids = sorted(
        {
            int(value)
            for value in groups.loc[
                groups["group_key"] == group_key, "kernel_id"
            ]
        }
    )
    kernel_list = ", ".join(str(value) for value in kernel_ids)

    metrics = query(
        f"""
        SELECT p.session_id, p.invocation, p.kernel_id,
               m.metric_value, m.metric_unit
        FROM kernel_profiles p
        JOIN kernel_metrics m ON m.profile_id = p.id
        WHERE p.session_id IN ({session_ids})
          AND p.kernel_id IN ({kernel_list})
          AND m.metric_name = %s
        ORDER BY p.session_id, p.invocation
        """,
        (name,),
    )
    if metrics.empty:
        st.info(f"{metric_label} is not available for this kernel.")
        return

    metrics["metric_value"] = pd.to_numeric(
        metrics["metric_value"], errors="coerce"
    )
    metrics = (
        metrics.dropna(subset=["metric_value"])
        .groupby("session_id", as_index=False)["metric_value"]
        .mean()
    )
    frame = (
        sessions[["session_id", "label"]]
        .merge(
            metrics,
            on="session_id",
            how="inner",
            validate="one_to_one",
        )
        .rename(columns={
            "label": "Session",
            "metric_value": "Value",
        })
    )
    if frame.empty:
        st.info(f"{metric_label} is not available for this kernel.")
        return
    frame["Value"] *= scale

    y_title = f"{label} ({unit})" if unit else label
    chart = (
        alt.Chart(frame)
        .mark_line(point=True, color="#2F6FBA")
        .encode(
            x=alt.X(
                "Session:N",
                sort=order,
                title=None,
                axis=alt.Axis(labelAngle=-20, labelLimit=200),
            ),
            y=alt.Y("Value:Q", title=y_title),
            tooltip=[
                alt.Tooltip("Session:N", title="session"),
                alt.Tooltip("Value:Q", format=".2f", title=label),
            ],
        )
        .properties(height=380)
        .configure(background="transparent")
        .configure_axis(
            labelColor="#333333",
            titleColor="#333333",
            gridColor="#E2E2DC",
            domainColor="#B9B9B0",
        )
        .configure_view(stroke=None)
    )
    st.altair_chart(chart, use_container_width=True)

    table = frame.rename(columns={"Value": y_title})
    st.dataframe(table, use_container_width=True, hide_index=True)


OVERVIEW_METRICS = [
    ("gpu__time_duration.sum", "Profiled duration", "ms", 1e-6),
    (
        "sm__warps_active.avg.pct_of_peak_sustained_active",
        "Achieved occupancy",
        "%",
        1.0,
    ),
    (
        "sm__maximum_warps_per_active_cycle_pct",
        "Theoretical occupancy",
        "%",
        1.0,
    ),
    ("launch__registers_per_thread", "Registers/thread", "", 1.0),
    ("launch__block_size", "Block size", "", 1.0),
]

THROUGHPUT_METRICS = [
    (
        "sm__throughput.avg.pct_of_peak_sustained_elapsed",
        "SM throughput",
        "%",
        1.0,
    ),
    (
        "gpu__dram_throughput.avg.pct_of_peak_sustained_elapsed",
        "DRAM throughput",
        "%",
        1.0,
    ),
    (
        "l1tex__throughput.avg.pct_of_peak_sustained_active",
        "L1TEX throughput",
        "%",
        1.0,
    ),
    (
        "lts__throughput.avg.pct_of_peak_sustained_elapsed",
        "L2 throughput",
        "%",
        1.0,
    ),
]

OCCUPANCY_CONSTRAINT_METRICS = [
    ("launch__occupancy_limit_registers", "Registers", "block", 1.0),
    ("launch__occupancy_limit_warps", "Warps", "block", 1.0),
    ("launch__occupancy_limit_blocks", "Hardware block limit", "block", 1.0),
    ("launch__occupancy_limit_shared_mem", "Shared memory", "block", 1.0),
]

SCHEDULER_METRICS = [
    (
        "sm__issue_active.avg.pct_of_peak_sustained_elapsed",
        "Issue active",
        "%",
        1.0,
    ),
    (
        "smsp__warps_eligible.avg.per_cycle_active",
        "Warps eligible",
        "warp",
        1.0,
    ),
    (
        "smsp__warps_issued.avg.per_cycle_active",
        "Warps issued",
        "warp",
        1.0,
    ),
]

MEMORY_METRICS = [
    ("l1tex__t_sector_hit_rate.pct", "L1/TEX hit rate", "%", 1.0),
    ("lts__t_sector_hit_rate.pct", "L2 hit rate", "%", 1.0),
    (
        "l1tex__average_t_sectors_per_request_pipe_lsu_mem_global_op_ld.ratio",
        "Global load sectors/request",
        "",
        1.0,
    ),
]

INSTRUCTION_METRICS = [
    (
        "sm__pipe_fma_cycles_active.avg.pct_of_peak_sustained_elapsed",
        "FMA pipe utilization",
        "%",
        1.0,
    ),
    (
        "sm__pipe_fp64_cycles_active.avg.pct_of_peak_sustained_elapsed",
        "FP64 pipe utilization",
        "%",
        1.0,
    ),
    (
        "sm__pipe_alu_cycles_active.avg.pct_of_peak_sustained_elapsed",
        "ALU pipe utilization",
        "%",
        1.0,
    ),
]


def _metric_values(metrics: pd.DataFrame) -> dict:
    return {
        row.metric_name: float(row.metric_value)
        for row in metrics.itertuples()
        if pd.notna(row.metric_value)
    }


def _format_metric(entry: tuple, values: dict) -> tuple[str, str]:
    name, label, unit, scale = entry
    if name not in values:
        return label, "unavailable"
    value = values[name] * scale
    if unit == "%":
        return label, f"{value:.2f}%"
    if unit == "ms":
        return label, f"{value:.3f} ms"
    if unit == "":
        return label, f"{value:,.4g}"
    return label, f"{value:,.4g} {unit}"


def render_summary_metrics(entries: list[tuple], values: dict) -> None:
    columns = st.columns(len(entries))
    for entry, column in zip(entries, columns):
        label, text = _format_metric(entry, values)
        column.metric(label, text)


def render_metric_bars(
    title: str | None,
    entries: list[tuple],
    values: dict,
    x_title: str,
    percent: bool = False,
) -> bool:
    rows = [
        {"Metric": label, "Value": values[name] * scale}
        for name, label, unit, scale in entries
        if name in values
    ]
    if not rows:
        return False

    frame = pd.DataFrame(rows)
    if percent:
        x_encoding = alt.X(
            "Value:Q",
            title=x_title,
            scale=alt.Scale(domain=[0, 100]),
            axis=alt.Axis(values=[0, 20, 40, 60, 80, 100]),
        )
    else:
        x_encoding = alt.X("Value:Q", title=x_title)
    chart = (
        alt.Chart(frame)
        .mark_bar(color="#2F6FBA")
        .encode(
            x=x_encoding,
            y=alt.Y(
                "Metric:N",
                sort=None,
                title=None,
                axis=alt.Axis(labelOverlap=False, labelLimit=200),
            ),
            tooltip=[
                alt.Tooltip("Metric:N", title="metric"),
                alt.Tooltip("Value:Q", format=".3f", title=x_title),
            ],
        )
        .properties(height=alt.Step(30))
    )
    if title:
        chart = chart.properties(title=title)
    chart = (
        chart.configure_view(stroke=None)
        .configure_axis(
            labelColor="#333333",
            titleColor="#333333",
            gridColor="#E2E2DC",
            domainColor="#B9B9B0",
        )
        .configure_title(color="#333333", fontSize=13, anchor="start")
    )
    st.altair_chart(chart, use_container_width=True)
    return True


def render_occupancy_constraints(values: dict) -> None:
    if not any(
        name in values for name, _, _, _ in OCCUPANCY_CONSTRAINT_METRICS
    ):
        st.info("Occupancy limit metrics unavailable.")
        return

    render_summary_metrics(OCCUPANCY_CONSTRAINT_METRICS, values)

    present = [
        (label, values[name])
        for name, label, _, _ in OCCUPANCY_CONSTRAINT_METRICS
        if name in values
    ]
    limiting_label, limiting_value = min(present, key=lambda item: item[1])
    parts = [
        f"Occupancy is limited by {limiting_label.lower()} "
        f"({limiting_value:.0f} blocks per SM)"
    ]
    active = values.get("sm__warps_active.avg.per_cycle_active")
    maximum = values.get("sm__maximum_warps_avg_per_active_cycle")
    shared = values.get("launch__shared_mem_per_block")
    if active is not None and maximum is not None:
        parts.append(f"Active warps: {active:.2f} of {maximum:.0f}")
    if shared is not None:
        parts.append(f"Shared memory: {shared:,.0f} B per block")
    st.caption(". ".join(parts) + ".")


def _stall_label(name: str) -> str:
    reason = name[len("smsp__average_warps_issue_stalled_") :]
    reason = reason.split("_per_issue_active")[0]
    return reason.replace("_", " ").capitalize()


def _stall_entries(metrics: pd.DataFrame) -> list[tuple]:
    names = sorted(
        name
        for name in metrics["metric_name"].unique()
        if name.startswith("smsp__average_warps_issue_stalled_")
        and name.endswith(".ratio")
    )
    return [(name, _stall_label(name), "cycles/issue", 1.0) for name in names]


def render_diagnostics_page() -> None:
    st.subheader("Nsight Compute diagnostics")

    sessions = query(
        """
        SELECT p.id AS session_id, p.started_at_utc AS captured_at,
               r.id AS run_id, r.label AS run_label,
               a.name AS application
        FROM profiling_sessions p
        JOIN benchmark_runs r ON r.id = p.run_id
        JOIN applications a ON a.id = r.application_id
        WHERE p.profiler = 'compute'
        ORDER BY p.started_at_utc
        """
    )
    if sessions.empty:
        st.info(
            "No Nsight Compute sessions yet. Use --compute-only on a Systems "
            "session to create one."
        )
        return

    applications = sorted(sessions["application"].dropna().unique())
    application = st.sidebar.selectbox("Application", applications)
    sessions = sessions[sessions["application"] == application]
    if sessions.empty:
        st.info("No compute sessions for this application.")
        return

    labels = {
        int(row.session_id): f"compute {int(row.session_id)}"
        for row in sessions.itertuples()
    }
    options = list(labels)
    preset = st.session_state.get("diag_baseline")
    baseline_index = options.index(preset) if preset in options else 0
    session_id = st.sidebar.selectbox(
        "Compute session",
        options,
        format_func=labels.get,
        index=baseline_index,
    )

    kernels = query(
        f"""
        SELECT DISTINCT p.kernel_id, k.short_name
        FROM kernel_profiles p
        JOIN kernels k ON k.id = p.kernel_id
        WHERE p.session_id = {int(session_id)}
        ORDER BY k.short_name
        """
    )
    if kernels.empty:
        st.info("No kernels were profiled in this compute session.")
        return
    kernel_labels = {
        int(row.kernel_id): row.short_name for row in kernels.itertuples()
    }
    kernel_options = list(kernel_labels)
    preset_kernel = st.session_state.get("diag_kernel")
    kernel_index = (
        kernel_options.index(preset_kernel)
        if preset_kernel in kernel_options
        else 0
    )
    kernel_id = st.sidebar.selectbox(
        "Kernel",
        kernel_options,
        format_func=kernel_labels.get,
        index=kernel_index,
    )

    profile_rows = query(
        f"""
        SELECT p.id AS profile_id, p.invocation, p.report_id
        FROM kernel_profiles p
        WHERE p.session_id = {int(session_id)}
          AND p.kernel_id = {int(kernel_id)}
        ORDER BY p.invocation, p.report_id
        """
    )
    if profile_rows.empty:
        st.info("No profiles recorded for this kernel.")
        return
    profile_labels = {
        int(row.profile_id): (
            f"invocation {int(row.invocation)} | report {int(row.report_id)}"
        )
        for row in profile_rows.itertuples()
    }
    if len(profile_labels) > 1:
        profile_id = st.sidebar.selectbox(
            "Profile", list(profile_labels), format_func=profile_labels.get
        )
    else:
        profile_id = next(iter(profile_labels))

    metrics = query(
        """
        SELECT p.id AS profile_id, p.invocation, p.report_id,
               m.section, m.metric_name, m.metric_value, m.metric_unit
        FROM kernel_profiles p
        JOIN kernel_metrics m ON m.profile_id = p.id
        WHERE p.id = %s
        """,
        (int(profile_id),),
    )
    if metrics.empty:
        st.info("No metrics recorded for this kernel.")
        return
    metrics["metric_value"] = pd.to_numeric(
        metrics["metric_value"], errors="coerce"
    )
    values = _metric_values(metrics)

    st.markdown(f"### {kernel_labels[int(kernel_id)]}")

    render_summary_metrics(OVERVIEW_METRICS, values)

    st.markdown("**Hardware throughput**")
    render_summary_metrics(THROUGHPUT_METRICS, values)

    st.markdown("**Occupancy constraints**")
    render_occupancy_constraints(values)

    scheduler_column, pipeline_column = st.columns(2)

    with scheduler_column:
        st.markdown("**Scheduler efficiency**")
        issue_rendered = render_metric_bars(
            None,
            [SCHEDULER_METRICS[0]],
            values,
            "% of peak",
            percent=True,
        )
        warp_rendered = render_metric_bars(
            None,
            SCHEDULER_METRICS[1:],
            values,
            "warps per cycle",
        )
        if not issue_rendered and not warp_rendered:
            st.info("Not collected (SchedulerStats).")

    with pipeline_column:
        if not render_metric_bars(
            "Pipeline utilization",
            INSTRUCTION_METRICS,
            values,
            "% of peak",
            percent=True,
        ):
            st.markdown("**Pipeline utilization**")
            st.info("Not collected (InstructionStats).")

    stall_column, memory_column = st.columns(2)

    with stall_column:
        st.markdown("**Warp stall analysis**")
        stall_entries = _stall_entries(metrics)
        if not stall_entries:
            st.info("Not collected (WarpStateStats).")
        else:
            render_metric_bars(
                None, stall_entries, values, "cycles per issue"
            )

    with memory_column:
        st.markdown("**Memory analysis**")
        cache_rendered = render_metric_bars(
            None, MEMORY_METRICS[:2], values, "%", percent=True
        )
        access_rendered = render_metric_bars(
            None,
            MEMORY_METRICS[2:],
            values,
            "sectors per request",
        )
        if not cache_rendered and not access_rendered:
            st.info("Not collected (MemoryWorkloadAnalysis).")

    with st.expander("Raw metrics"):
        raw = metrics[
            [
                "profile_id",
                "invocation",
                "report_id",
                "section",
                "metric_name",
                "metric_value",
                "metric_unit",
            ]
        ].sort_values("metric_name")
        search = st.text_input("Filter metrics", key="raw_metrics_filter")
        if search:
            raw = raw[
                raw["metric_name"].str.contains(
                    search, case=False, na=False, regex=False
                )
            ]
        st.dataframe(raw, use_container_width=True, hide_index=True)


def main() -> None:
    if st.session_state.pop("goto_diagnostics", False):
        st.session_state["page"] = "Diagnostics"
    page = st.sidebar.radio(
        "Page", ("Session", "Trends", "Diagnostics"), key="page"
    )
    try:
        if page == "Diagnostics":
            render_diagnostics_page()
        elif page == "Session":
            scope = st.sidebar.selectbox(
                "Kernel scope",
                ("graph", "all"),
                index=0 if load_scope() == "graph" else 1,
            )
            render_session_page(scope)
        else:
            render_trends_page()
    except mysql.connector.Error as exc:
        if exc.errno in (1044, 1045, 1698):
            st.error(
                "Cannot authenticate to MySQL. Check that MYSQL_USER and "
                "MYSQL_PASSWORD in .env match the MySQL account. "
                f"Details: {exc}"
            )
        else:
            st.error(
                "Database schema or views are missing or outdated. Run "
                "python python/init_db.py as an administrator, or "
                "python python/init_db.py --check to validate the installation. "
                f"Details: {exc}"
            )
        st.stop()


if __name__ == "__main__":
    main()

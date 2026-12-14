from ingest import connect


def rank_kernels(
    session_id: int, scope: str = "graph", limit: int = 10
) -> list[dict]:
    where = "e.session_id = %s"
    if scope == "graph":
        where += " AND e.graph_id IS NOT NULL"

    database = connect()
    try:
        cursor = database.cursor()
        cursor.execute(
            f"""
            SELECT k.id AS kernel_id,
                   k.short_name,
                   k.demangled_name,
                   k.mangled_name,
                   COUNT(*) AS calls,
                   SUM(e.duration_ns) AS total_ns,
                   AVG(e.duration_ns) AS avg_ns,
                   ROUND(100 * SUM(e.duration_ns)
                         / SUM(SUM(e.duration_ns)) OVER (), 2) AS share_pct
            FROM kernel_executions e
            JOIN kernels k ON k.id = e.kernel_id
            WHERE {where}
            GROUP BY k.id, k.short_name
            ORDER BY total_ns DESC
            LIMIT %s
            """,
            (session_id, limit),
        )
        rows = cursor.fetchall()
    finally:
        database.close()

    return [
        {
            "kernel_id": int(row[0]),
            "short_name": row[1],
            "demangled_name": row[2],
            "mangled_name": row[3],
            "calls": int(row[4]),
            "total_ns": int(row[5]),
            "avg_ns": float(row[6]),
            "share_pct": float(row[7]),
        }
        for row in rows
    ]


def print_ranking(kernels: list[dict], scope: str = "graph") -> None:
    label = "graph kernels" if scope == "graph" else "all kernels"
    print(f"top {len(kernels)} kernels by time ({label}):")
    for kernel in kernels:
        print(
            f"  {kernel['total_ns'] / 1e6:>10.2f} ms  "
            f"{kernel['share_pct']:>6.2f}%  "
            f"{kernel['avg_ns'] / 1e6:>7.3f} ms avg  "
            f"{kernel['calls']:>6}x  {kernel['short_name']}"
        )

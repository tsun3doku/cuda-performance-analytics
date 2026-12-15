import argparse

from dotenv import load_dotenv

from ingest import connect, save_logical_mapping, validate_schema


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", required=True)
    parser.add_argument("--logical", required=True)
    parser.add_argument(
        "--kernel-id", type=int, action="append", required=True
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    load_dotenv()
    kernel_ids = sorted(set(args.kernel_id))

    database = connect()
    problem = validate_schema(database)
    if problem is not None:
        print(f"error: database schema is not ready: {problem}")
        print("run python python/init_db.py as an administrator first")
        database.close()
        return 1
    cursor = database.cursor()
    cursor.execute(
        "SELECT id FROM applications WHERE name = %s", (args.app,)
    )
    row = cursor.fetchone()
    if row is None:
        print(f"error: application not found: {args.app}")
        database.close()
        return 1
    application_id = int(row[0])

    placeholders = ", ".join(["%s"] * len(kernel_ids))
    cursor.execute(
        "SELECT id, application_id, name_hash, mangled_name, short_name, "
        f"demangled_name FROM kernels WHERE id IN ({placeholders})",
        tuple(kernel_ids),
    )
    found = {
        int(row[0]): (
            int(row[1]), row[2], row[3], row[4], row[5]
        )
        for row in cursor.fetchall()
    }
    missing = [kernel_id for kernel_id in kernel_ids if kernel_id not in found]
    if missing:
        print(f"error: kernel IDs not found: {missing}")
        database.close()
        return 1
    foreign = [
        kernel_id
        for kernel_id in kernel_ids
        if found[kernel_id][0] != application_id
    ]
    if foreign:
        print(f"error: kernels belong to another application: {foreign}")
        database.close()
        return 1

    for kernel_id in kernel_ids:
        _, _, _, short_name, demangled_name = found[kernel_id]
        print(f"{kernel_id}: {short_name}")
        print(f"    {demangled_name}")

    if not args.apply:
        print("dry run; pass --apply to link these kernel IDs")
        database.close()
        return 0

    cursor.execute(
        "INSERT INTO logical_kernels (application_id, name) "
        "VALUES (%s, %s) "
        "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
        (application_id, args.logical),
    )
    logical_id = int(cursor.lastrowid)

    for kernel_id in kernel_ids:
        cursor.execute(
            "SELECT logical_kernel_id FROM kernel_group_members "
            "WHERE kernel_id = %s",
            (kernel_id,),
        )
        existing = cursor.fetchone()
        if existing is not None and int(existing[0]) != logical_id:
            print(
                f"error: kernel {kernel_id} is already linked to logical "
                f"kernel {int(existing[0])}"
            )
            database.rollback()
            database.close()
            return 1

    for kernel_id in kernel_ids:
        cursor.execute(
            "INSERT IGNORE INTO kernel_group_members "
            "(kernel_id, application_id, logical_kernel_id) "
            "VALUES (%s, %s, %s)",
            (kernel_id, application_id, logical_id),
        )

    cursor.execute(
        """
        SELECT e.session_id, COUNT(DISTINCT e.kernel_id) AS signatures
        FROM kernel_executions e
        JOIN kernel_group_members m ON m.kernel_id = e.kernel_id
        WHERE m.logical_kernel_id = %s
        GROUP BY e.session_id
        HAVING COUNT(DISTINCT e.kernel_id) > 1
        """,
        (logical_id,),
    )
    conflicts = cursor.fetchall()
    if conflicts:
        sessions = ", ".join(str(int(row[0])) for row in conflicts)
        print(
            "error: this mapping places multiple signatures in session(s) "
            f"{sessions}; resolve the captures or unlink the conflicting "
            "kernel IDs first"
        )
        database.rollback()
        database.close()
        return 1

    entries = [
        {
            "name_hash": found[kernel_id][1],
            "mangled_name": found[kernel_id][2],
            "short_name": found[kernel_id][3],
            "demangled_name": found[kernel_id][4],
        }
        for kernel_id in kernel_ids
    ]
    try:
        save_logical_mapping(args.app, args.logical, entries)
    except (OSError, ValueError) as exc:
        print(f"error: could not persist logical mapping: {exc}")
        database.rollback()
        database.close()
        return 1

    database.commit()
    database.close()
    print(
        f"linked {len(kernel_ids)} kernel(s) to logical kernel "
        f"'{args.logical}' ({logical_id})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

import argparse
import getpass
import os
import re
import secrets
import sys
from pathlib import Path

import mysql.connector
from dotenv import dotenv_values

from ingest import (
    SCHEMA_VERSION,
    backfill_session_stats,
    default_out_root,
    ingest_all,
    validate_schema,
)

ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"
SCHEMA_PATH = ROOT / "sql" / "schema.sql"
VIEWS_PATH = ROOT / "sql" / "views.sql"

DATABASE_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
USER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
ACCOUNT_HOST_RE = re.compile(r"^[A-Za-z0-9_.:%-]+$")


class SetupError(Exception):
    pass


def sql_literal(value: str) -> str:
    return (
        "'"
        + value.replace("\\", "\\\\")
        .replace("\0", "\\0")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("'", "''")
        .replace("\x1a", "\\Z")
        + "'"
    )


def env_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def parse_port(value: str) -> int:
    try:
        port = int(str(value).strip())
    except ValueError as exc:
        raise SetupError("MYSQL_PORT must be an integer") from exc
    if not 1 <= port <= 65535:
        raise SetupError("MYSQL_PORT must be between 1 and 65535")
    return port


def read_environment() -> dict:
    if not ENV_PATH.is_file():
        return {}
    return dotenv_values(ENV_PATH)


def load_settings(existing: dict, allow_generate: bool) -> dict:
    host = (existing.get("MYSQL_HOST") or "localhost").strip()
    if not host:
        raise SetupError("MYSQL_HOST cannot be empty")
    port = parse_port(existing.get("MYSQL_PORT") or "3306")

    database = (
        existing.get("MYSQL_DATABASE") or "cuda_perf_analytics"
    ).strip()
    if not DATABASE_RE.fullmatch(database):
        raise SetupError(
            "MYSQL_DATABASE may contain only letters, digits, and "
            "underscores (maximum 64 characters)"
        )

    admin_user = (existing.get("MYSQL_ADMIN_USER") or "root").strip()
    if not admin_user:
        raise SetupError("MYSQL_ADMIN_USER cannot be empty")

    app_user = (existing.get("MYSQL_USER") or "perf").strip()
    if not USER_RE.fullmatch(app_user):
        raise SetupError(
            "MYSQL_USER may contain only letters, digits, dot, underscore, "
            "or hyphen (maximum 32 characters)"
        )

    account_host = (
        existing.get("MYSQL_ACCOUNT_HOST") or "localhost"
    ).strip()
    if not ACCOUNT_HOST_RE.fullmatch(account_host):
        raise SetupError(
            "MYSQL_ACCOUNT_HOST contains unsupported characters"
        )

    stored_password = existing.get("MYSQL_PASSWORD") or ""
    if allow_generate:
        app_password = stored_password or secrets.token_urlsafe(32)
    else:
        if not stored_password:
            raise SetupError("MYSQL_PASSWORD is missing from .env")
        app_password = stored_password

    return {
        "host": host,
        "port": port,
        "database": database,
        "admin_user": admin_user,
        "app_user": app_user,
        "account_host": account_host,
        "app_password": app_password,
        "stored_password": stored_password,
        "existing": existing,
    }


def run_script(cursor, path: Path) -> None:
    if not path.is_file():
        raise SetupError(f"SQL script not found: {path}")
    statements = [
        statement.strip()
        for statement in path.read_text(encoding="utf-8").split(";")
        if statement.strip()
    ]
    for index, statement in enumerate(statements, start=1):
        try:
            cursor.execute(statement)
        except mysql.connector.Error as exc:
            raise SetupError(
                f"{path.name} failed at statement {index}: {exc}"
            ) from exc


def connect_admin(
    host: str, port: int, user: str, password: str
) -> mysql.connector.MySQLConnection:
    return mysql.connector.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        autocommit=True,
        connection_timeout=10,
    )


def connect_application(
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
) -> mysql.connector.MySQLConnection:
    return mysql.connector.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        connection_timeout=10,
    )


def existing_schema_version(cursor, database: str) -> int | None:
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_schema = %s AND table_name = 'schema_meta'",
        (database,),
    )
    if cursor.fetchone()[0] == 0:
        return None
    cursor.execute("SELECT version FROM schema_meta WHERE id = 1")
    row = cursor.fetchone()
    return int(row[0]) if row is not None else None


def application_account_exists(
    cursor, user: str, account_host: str
) -> bool:
    cursor.execute(
        "SELECT 1 FROM mysql.user WHERE User = %s AND Host = %s",
        (user, account_host),
    )
    return cursor.fetchone() is not None


def create_application_user(
    cursor,
    database: str,
    user: str,
    password: str,
    account_host: str,
) -> None:
    account = f"{sql_literal(user)}@{sql_literal(account_host)}"
    try:
        cursor.execute(
            f"CREATE USER IF NOT EXISTS {account} "
            f"IDENTIFIED BY {sql_literal(password)}"
        )
        cursor.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON "
            f"`{database}`.* TO {account}"
        )
    except mysql.connector.Error as exc:
        raise SetupError(
            f"could not configure application account: {exc}"
        ) from exc


def write_environment(settings: dict) -> None:
    lines = [
        f"MYSQL_HOST={settings['host']}",
        f"MYSQL_PORT={settings['port']}",
        f"MYSQL_USER={settings['app_user']}",
        f"MYSQL_PASSWORD={env_quote(settings['app_password'])}",
        f"MYSQL_DATABASE={settings['database']}",
        f"MYSQL_ACCOUNT_HOST={settings['account_host']}",
    ]
    if settings["existing"].get("MYSQL_ADMIN_USER"):
        lines.append(f"MYSQL_ADMIN_USER={settings['admin_user']}")
    content = "\n".join(lines) + "\n"
    temporary = ENV_PATH.with_name(ENV_PATH.name + ".tmp")
    try:
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(ENV_PATH)
    except OSError as exc:
        raise SetupError(f"could not write {ENV_PATH}: {exc}") from exc


def initialize() -> int:
    settings = load_settings(read_environment(), allow_generate=True)
    host = settings["host"]
    port = settings["port"]
    database = settings["database"]
    admin_user = settings["admin_user"]
    app_user = settings["app_user"]
    account_host = settings["account_host"]

    print("CUDA Performance Analytics - Database Setup\n")
    print(f"MySQL server: {host}:{port}")
    print(f"Database: {database}")
    print(f"Administrator: {admin_user}")
    print(f"Application user: {app_user} ({account_host})")
    print()
    admin_password = getpass.getpass(
        "MySQL root password: "
        if admin_user == "root"
        else f"MySQL password for {admin_user}: "
    )

    print("[1/6] Connecting to MySQL")
    try:
        admin = connect_admin(host, port, admin_user, admin_password)
    except mysql.connector.Error as exc:
        raise SetupError(f"cannot connect as MySQL administrator: {exc}")

    try:
        cursor = admin.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM information_schema.schemata "
            "WHERE schema_name = %s",
            (database,),
        )
        database_created = cursor.fetchone()[0] == 0
        cursor.execute(
            f"CREATE DATABASE IF NOT EXISTS `{database}` "
            "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )
        cursor.execute(f"USE `{database}`")

        version = existing_schema_version(cursor, database)
        if version not in (None, 3, SCHEMA_VERSION):
            raise SetupError(
                f"database '{database}' uses schema version {version}; "
                f"this release supports fresh databases and the version 3 "
                f"to {SCHEMA_VERSION} upgrade. Use a new database."
            )

        account_exists = application_account_exists(
            cursor, app_user, account_host
        )
        if account_exists and not settings["stored_password"]:
            raise SetupError(
                f"MySQL account '{app_user}'@'{account_host}' already exists, "
                "but MYSQL_PASSWORD is not set in .env. Add the existing "
                "password to .env or set a different MYSQL_USER; init_db.py "
                "will not reset it."
            )

        write_environment(settings)
        print("[2/6] Initializing database schema")
        run_script(cursor, SCHEMA_PATH)
        print("[3/6] Backfilling statistics and creating SQL views")
        backfilled = backfill_session_stats(admin)
        if backfilled:
            print(f"      backfilled {backfilled} session(s)")
        run_script(cursor, VIEWS_PATH)
        cursor.execute(
            "INSERT INTO schema_meta (id, version) VALUES (1, %s) "
            "ON DUPLICATE KEY UPDATE version = VALUES(version)",
            (SCHEMA_VERSION,),
        )
        print("[4/6] Creating application account")
        create_application_user(
            cursor, database, app_user, settings["app_password"], account_host
        )
    finally:
        admin.close()

    print("[5/6] Validating database")
    try:
        application = connect_application(
            host, port, app_user, settings["app_password"], database
        )
    except mysql.connector.Error as exc:
        if database_created:
            raise SetupError(
                "database was created but the application account cannot "
                f"connect: {exc}"
            ) from exc
        raise SetupError(
            f"application account cannot connect: {exc}"
        ) from exc

    try:
        problem = validate_schema(application)
    finally:
        application.close()
    if problem is not None:
        raise SetupError(f"database validation failed: {problem}")

    os.environ["MYSQL_HOST"] = host
    os.environ["MYSQL_PORT"] = str(port)
    os.environ["MYSQL_USER"] = app_user
    os.environ["MYSQL_PASSWORD"] = settings["app_password"]
    os.environ["MYSQL_DATABASE"] = database
    print("[6/6] Importing existing captures")
    if not ingest_all(default_out_root()):
        print(
            "\nerror: database initialized, but some capture imports failed"
        )
        return 1

    print("\nDatabase initialization successful.")
    print(f"Configuration written to {ENV_PATH}")
    return 0


def check() -> int:
    if not ENV_PATH.is_file():
        raise SetupError(
            f"{ENV_PATH} not found; run python python/init_db.py first"
        )
    settings = load_settings(read_environment(), allow_generate=False)
    try:
        connection = connect_application(
            settings["host"],
            settings["port"],
            settings["app_user"],
            settings["app_password"],
            settings["database"],
        )
    except mysql.connector.Error as exc:
        raise SetupError(f"cannot connect to MySQL: {exc}")
    try:
        problem = validate_schema(connection)
    finally:
        connection.close()
    if problem is not None:
        raise SetupError(f"database validation failed: {problem}")
    print("Database schema is valid.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Initialize the CUDA Performance Analytics database."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate the existing installation without changing it",
    )
    args = parser.parse_args()

    try:
        return check() if args.check else initialize()
    except SetupError as exc:
        print(f"\nerror: {exc}")
        return 1
    except mysql.connector.Error as exc:
        print(f"\nerror: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

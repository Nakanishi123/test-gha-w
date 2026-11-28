"""MySQL 9.7 LTS から SQLite への高速エクスポートと遅延インデックス構築。"""

from __future__ import annotations

import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from wiki_pipeline.mysql_ddl import (
    BINARY_BLOB_COLUMNS,
    BINARY_TYPES,
    FLOAT_TYPES,
    INTEGER_TYPES,
    create_sqlite_indexes,
    decode_utf8_or_bytes,
    map_mysql_type_to_sqlite,
    parse_mysql_tsv_row,
)
from wiki_pipeline.mysql_importer import (
    ColumnSchema,
    drop_mysql_database,
    fetch_mysql_columns,
    import_sql_gz_into_mysql,
    mysql_base_command,
    mysql_environment,
    prepare_mysql_database,
)

__all__ = ["MysqlConversionResult", "convert_sql_gz_via_mysql", "decode_utf8_or_bytes"]


@dataclass(frozen=True)
class MysqlConversionResult:
    """MySQL 変換パイプラインによる単一テーブル変換の計測結果。"""

    table: str
    rows: int
    import_seconds: float
    export_seconds: float
    total_seconds: float
    backend: str


def _duckdb_select_expression(column: ColumnSchema) -> str:
    quoted = f'"{column.name}"'
    if column.data_type in INTEGER_TYPES:
        return f"CAST({quoted} AS BIGINT) AS {quoted}"
    if column.data_type in FLOAT_TYPES:
        return f"CAST({quoted} AS DOUBLE) AS {quoted}"
    if column.data_type in BINARY_TYPES:
        return quoted if column.name in BINARY_BLOB_COLUMNS else f"decode({quoted}) AS {quoted}"
    return f"CAST({quoted} AS VARCHAR) AS {quoted}"


def _export_via_duckdb(
    table: str,
    columns: list[ColumnSchema],
    sqlite_path: Path,
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
) -> int:
    import duckdb  # type: ignore[import-not-found]

    sqlite_path.unlink(missing_ok=True)
    connection = duckdb.connect(":memory:")
    try:
        connection.execute("INSTALL mysql; LOAD mysql; INSTALL sqlite; LOAD sqlite;")
        mysql_dsn = f"host={host} port={port} user={user} password={password} database={database}"
        connection.execute(f"ATTACH '{mysql_dsn}' AS src_mysql (TYPE mysql);")
        sqlite_escaped = str(sqlite_path).replace("'", "''")
        connection.execute(f"ATTACH '{sqlite_escaped}' AS dst_sqlite (TYPE sqlite);")
        select_sql = ", ".join(_duckdb_select_expression(column) for column in columns)
        connection.execute(
            f'CREATE TABLE dst_sqlite."{table}" AS SELECT {select_sql} FROM src_mysql."{table}";'
        )
        row_count = connection.execute(f'SELECT COUNT(*) FROM dst_sqlite."{table}";').fetchone()
        return int(row_count[0]) if row_count else 0
    finally:
        connection.close()


def _export_via_mysql_tsv(
    table: str,
    columns: list[ColumnSchema],
    sqlite_path: Path,
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
    batch_size: int = 50_000,
) -> int:
    sqlite_path.unlink(missing_ok=True)
    connection = sqlite3.connect(sqlite_path)
    try:
        for pragma in (
            "page_size=32768",
            "journal_mode=OFF",
            "synchronous=OFF",
            "temp_store=MEMORY",
            "locking_mode=EXCLUSIVE",
        ):
            connection.execute(f"PRAGMA {pragma}")

        column_definitions: list[str] = []
        select_expressions: list[str] = []
        parsers: list[str] = []
        for column in columns:
            sqlite_type = map_mysql_type_to_sqlite(column.data_type, column.name)
            column_definitions.append(f'"{column.name}" {sqlite_type}')
            if sqlite_type in {"INTEGER", "REAL"}:
                select_expressions.append(f"`{column.name}`")
                parsers.append("int" if sqlite_type == "INTEGER" else "float")
            else:
                select_expressions.append(
                    f"IF(`{column.name}` IS NULL, '\\\\N', HEX(`{column.name}`))"
                )
                parsers.append("hex")

        connection.execute(f'CREATE TABLE "{table}" ({", ".join(column_definitions)})')
        insert_sql = f'INSERT INTO "{table}" VALUES ({", ".join("?" for _ in columns)})'
        select_sql = f"SELECT {', '.join(select_expressions)} FROM `{table}`;"
        command = [
            *mysql_base_command(host, port, user),
            "--quick",
            "--batch",
            "--skip-column-names",
            "--default-character-set=binary",
            database,
            "-e",
            select_sql,
        ]
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=mysql_environment(password)
        )
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("mysql TSV export pipes were not opened")

        total_rows = 0
        batch: list[tuple[object, ...]] = []
        connection.execute("BEGIN")
        try:
            for raw_line in process.stdout:
                fields = raw_line.rstrip(b"\r\n").decode("ascii").split("\t")
                batch.append(parse_mysql_tsv_row(fields, parsers))
                if len(batch) >= batch_size:
                    connection.executemany(insert_sql, batch)
                    total_rows += len(batch)
                    batch.clear()
            if batch:
                connection.executemany(insert_sql, batch)
                total_rows += len(batch)
            connection.commit()
        except BaseException:
            process.kill()
            process.wait()
            raise

        stderr_text = process.stderr.read().decode("utf-8", errors="replace").strip()
        return_code = process.wait()
        if return_code != 0:
            raise RuntimeError(f"mysql TSV export failed (exit {return_code}): {stderr_text}")
        return total_rows
    finally:
        connection.close()


def convert_sql_gz_via_mysql(
    sql_gz_path: Path,
    sqlite_path: Path,
    table: str,
    *,
    host: str = "127.0.0.1",
    port: int = 3306,
    user: str = "root",
    password: str = "root",
    database: str = "wikidb",
    backend: str = "auto",
) -> MysqlConversionResult:
    """`sql_gz_path` を MySQL 9.7 LTS へ投入し、SQLite (`sqlite_path`) へ変換する。"""
    start_time = time.monotonic()
    connection_kwargs = {"host": host, "port": port, "user": user, "password": password}
    prepare_mysql_database(**connection_kwargs, database=database)
    try:
        target_table, indexes, import_seconds = import_sql_gz_into_mysql(
            sql_gz_path, table, **connection_kwargs, database=database
        )
        export_start_time = time.monotonic()
        columns = fetch_mysql_columns(target_table, **connection_kwargs, database=database)
        export_kwargs = {**connection_kwargs, "database": database}
        backends = {"duckdb": _export_via_duckdb, "mysql-tsv": _export_via_mysql_tsv}

        if backend == "auto":
            try:
                rows = _export_via_duckdb(target_table, columns, sqlite_path, **export_kwargs)
                used_backend = "duckdb"
            except Exception:
                rows = _export_via_mysql_tsv(target_table, columns, sqlite_path, **export_kwargs)
                used_backend = "mysql-tsv"
        elif backend in backends:
            rows = backends[backend](target_table, columns, sqlite_path, **export_kwargs)
            used_backend = backend
        else:
            raise ValueError(f"Unknown MySQL export backend: {backend!r}")

        create_sqlite_indexes(sqlite_path, indexes)
        return MysqlConversionResult(
            table=target_table,
            rows=rows,
            import_seconds=import_seconds,
            export_seconds=time.monotonic() - export_start_time,
            total_seconds=time.monotonic() - start_time,
            backend=used_backend,
        )
    finally:
        drop_mysql_database(**connection_kwargs, database=database)

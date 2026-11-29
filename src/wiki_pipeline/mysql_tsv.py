"""MySQL からの TSV ストリーミング出力（`tsv2sqlite` パイプラインおよび Python フォールバック）。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

from wiki_pipeline.mysql_ddl import map_mysql_type_to_sqlite, parse_mysql_tsv_row
from wiki_pipeline.mysql_importer import ColumnSchema, mysql_base_command, mysql_environment
from wiki_pipeline.rust_converter import parse_dump2sqlite_output


def build_tsv_export_plan(
    table: str, columns: list[ColumnSchema]
) -> tuple[list[dict[str, str]], list[str], str]:
    """TSV エクスポート用の列スキーマ JSON、パーサ種別、および `SELECT` 文を構築する。"""
    schema_entries: list[dict[str, str]] = []
    select_expressions: list[str] = []
    parsers: list[str] = []
    for column in columns:
        sqlite_type = map_mysql_type_to_sqlite(column.data_type, column.name)
        if sqlite_type in {"INTEGER", "REAL"}:
            encoding = "raw"
            select_expressions.append(f"`{column.name}`")
            parsers.append("int" if sqlite_type == "INTEGER" else "float")
        else:
            encoding = "hex"
            # HEX(NULL) は SQL NULL となり `mysql --batch` が "NULL" として出力する。
            select_expressions.append(f"HEX(`{column.name}`)")
            parsers.append("hex")
        schema_entries.append(
            {"name": column.name, "sqlite_type": sqlite_type, "encoding": encoding}
        )
    select_sql = f"SELECT {', '.join(select_expressions)} FROM `{table}`;"
    return schema_entries, parsers, select_sql


def _build_mysql_tsv_command(
    host: str, port: int, user: str, database: str, select_sql: str
) -> list[str]:
    return [
        *mysql_base_command(host, port, user),
        "--quick",
        "--batch",
        "--skip-column-names",
        "--default-character-set=binary",
        database,
        "-e",
        select_sql,
    ]


def export_via_rust_tsv2sqlite(
    tsv2sqlite_binary: Path,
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
    """`mysql` の標準出力を OS パイプ経由で `tsv2sqlite` へ直接流し込み SQLite を生成する。"""
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite_path.unlink(missing_ok=True)
    schema_entries, _, select_sql = build_tsv_export_plan(table, columns)
    mysql_command = _build_mysql_tsv_command(host, port, user, database, select_sql)
    tsv2sqlite_command = [
        str(tsv2sqlite_binary),
        "--table",
        table,
        "--schema-json",
        json.dumps(schema_entries, separators=(",", ":")),
        "--output",
        str(sqlite_path),
    ]

    mysql_process = subprocess.Popen(
        mysql_command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=mysql_environment(password),
    )
    if mysql_process.stdout is None or mysql_process.stderr is None:
        raise RuntimeError("mysql TSV export pipes were not opened")

    tsv2sqlite_process = subprocess.Popen(
        tsv2sqlite_command,
        stdin=mysql_process.stdout,
        stdout=subprocess.PIPE,
        stderr=None,
        text=True,
    )
    # tsv2sqlite が早期終了した際に mysql へ SIGPIPE が届くよう親側のパイプ端を閉じる。
    mysql_process.stdout.close()

    try:
        tsv2sqlite_stdout, _ = tsv2sqlite_process.communicate()
    except BaseException:
        tsv2sqlite_process.kill()
        mysql_process.kill()
        tsv2sqlite_process.wait()
        mysql_process.wait()
        raise

    mysql_stderr = mysql_process.stderr.read().decode("utf-8", errors="replace").strip()
    mysql_process.stderr.close()
    mysql_return_code = mysql_process.wait()

    if tsv2sqlite_process.returncode != 0:
        raise RuntimeError(f"tsv2sqlite failed for {table} (exit {tsv2sqlite_process.returncode})")
    if mysql_return_code != 0:
        raise RuntimeError(f"mysql TSV export failed (exit {mysql_return_code}): {mysql_stderr}")

    _, rows = parse_dump2sqlite_output(tsv2sqlite_stdout, table)
    return rows


def export_via_mysql_tsv(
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
    """`tsv2sqlite` 不在時のフォールバックとして Python 側で TSV を読み取り SQLite へ挿入する。"""
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite_path.unlink(missing_ok=True)
    schema_entries, parsers, select_sql = build_tsv_export_plan(table, columns)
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

        column_definitions = [
            f'"{entry["name"]}" {entry["sqlite_type"]}' for entry in schema_entries
        ]
        connection.execute(f'CREATE TABLE "{table}" ({", ".join(column_definitions)})')
        insert_sql = f'INSERT INTO "{table}" VALUES ({", ".join("?" for _ in columns)})'
        command = _build_mysql_tsv_command(host, port, user, database, select_sql)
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

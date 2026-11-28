"""MySQL 9.7 LTS データベース準備、`.sql.gz` ストリームインポート、および列スキーマ取得。"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from wiki_pipeline.mysql_ddl import IndexDefinition, rewrite_sql_dump_binary_stream


@dataclass(frozen=True)
class ColumnSchema:
    """MySQL の `INFORMATION_SCHEMA.COLUMNS` から取得した列メタデータ。"""

    name: str
    data_type: str
    column_type: str


@dataclass(frozen=True)
class MysqlConnectionOptions:
    """MySQL 9.7 LTS 接続設定およびエクスポートバックエンド指定。"""

    host: str = "127.0.0.1"
    port: int = 3306
    user: str = "root"
    password: str = "root"
    database: str = "wikidb"
    backend: str = "auto"


def mysql_environment(password: str) -> dict[str, str]:
    """パスワードをコマンド引数に露出させないよう `MYSQL_PWD` を設定した環境変数辞書を返す。"""
    environment = os.environ.copy()
    environment["MYSQL_PWD"] = password
    return environment


def mysql_base_command(host: str, port: int, user: str) -> list[str]:
    """共通の `mysql` CLI 接続引数を組み立てる。"""
    return ["mysql", "-h", host, "-P", str(port), "-u", user]


def run_mysql_sql(
    sql: str,
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """`mysql` CLI 経由で SQL 文を実行する。"""
    command = mysql_base_command(host, port, user)
    if database:
        command.append(database)
    return subprocess.run(
        command,
        input=sql,
        text=True,
        capture_output=True,
        env=mysql_environment(password),
        check=check,
    )


def fetch_mysql_columns(
    table: str,
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
) -> list[ColumnSchema]:
    """`INFORMATION_SCHEMA.COLUMNS` から指定テーブルの列定義を定義順で取得する。"""
    query = (
        "SELECT COLUMN_NAME, DATA_TYPE, COLUMN_TYPE "
        "FROM INFORMATION_SCHEMA.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{database}' AND TABLE_NAME = '{table}' "
        "ORDER BY ORDINAL_POSITION;"
    )
    command = mysql_base_command(host, port, user) + [
        "--batch",
        "--skip-column-names",
        "-e",
        query,
    ]
    result = subprocess.run(
        command,
        text=True,
        capture_output=True,
        env=mysql_environment(password),
        check=True,
    )
    columns: list[ColumnSchema] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        columns.append(
            ColumnSchema(
                name=parts[0],
                data_type=parts[1].lower(),
                column_type=parts[2].lower(),
            )
        )
    if not columns:
        raise RuntimeError(f"No columns found in MySQL for {database}.{table}")
    return columns


def prepare_mysql_database(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
) -> None:
    """バルクインポート向けに InnoDB redo log を無効化し、対象データベースを再作成する。"""
    run_mysql_sql(
        "ALTER INSTANCE DISABLE INNODB REDO_LOG;",
        host=host,
        port=port,
        user=user,
        password=password,
        check=False,
    )
    run_mysql_sql(
        f"DROP DATABASE IF EXISTS `{database}`; CREATE DATABASE `{database}`;",
        host=host,
        port=port,
        user=user,
        password=password,
    )


def drop_mysql_database(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
) -> None:
    """一時的に使用した MySQL データベースを破棄する。"""
    run_mysql_sql(
        f"DROP DATABASE IF EXISTS `{database}`;",
        host=host,
        port=port,
        user=user,
        password=password,
        check=False,
    )


def import_sql_gz_into_mysql(
    sql_gz_path: Path,
    table: str,
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
) -> tuple[str, list[IndexDefinition], float]:
    """`gzip -dc` を前処理しつつ `mysql` へ投入し、テーブル名・索引・所要時間を返す。"""
    import_start_time = time.monotonic()
    gzip_process = subprocess.Popen(
        ["gzip", "-dc", str(sql_gz_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if gzip_process.stdout is None or gzip_process.stderr is None:
        raise RuntimeError("gzip subprocess pipes were not opened")

    mysql_process = subprocess.Popen(
        mysql_base_command(host, port, user) + ["--default-character-set=binary", database],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=mysql_environment(password),
    )
    if mysql_process.stdin is None or mysql_process.stderr is None:
        gzip_process.kill()
        gzip_process.wait()
        raise RuntimeError("mysql subprocess pipes were not opened")

    try:
        detected_table, indexes = rewrite_sql_dump_binary_stream(
            gzip_process.stdout, mysql_process.stdin
        )
        mysql_process.stdin.close()
    except BaseException:
        gzip_process.kill()
        mysql_process.kill()
        gzip_process.wait()
        mysql_process.wait()
        raise

    mysql_stderr = mysql_process.stderr.read().decode("utf-8", errors="replace")
    mysql_return_code = mysql_process.wait()
    gzip_stderr = gzip_process.stderr.read().decode("utf-8", errors="replace").strip()
    gzip_return_code = gzip_process.wait()

    if gzip_return_code != 0:
        raise RuntimeError(f"gzip -dc failed (exit {gzip_return_code}): {gzip_stderr}")
    if mysql_return_code != 0:
        raise RuntimeError(
            f"mysql import failed (exit {mysql_return_code}): {mysql_stderr.strip()}"
        )

    import_seconds = time.monotonic() - import_start_time
    return detected_table or table, indexes, import_seconds

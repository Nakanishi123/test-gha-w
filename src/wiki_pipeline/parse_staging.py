"""namespace=0 のテーブル単位ステージング処理 (`stage_table_for_parse`)。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

STAGED_TABLES = frozenset({"page", "redirect", "linktarget", "pagelinks"})


def table_columns(connection: sqlite3.Connection, schema: str, table: str) -> set[str]:
    """指定スキーマ・テーブルに存在する列名セットを返す。"""
    rows = connection.execute(f'PRAGMA {schema}.table_info("{table}")').fetchall()
    return {str(row[1]) for row in rows}


def configure_bulk_sqlite(connection: sqlite3.Connection, *, schema: str = "main") -> None:
    """構築専用の一時 SQLite データベース向けに省メモリ・高速書き込み用 PRAGMA を設定する。"""
    connection.execute(f"PRAGMA {schema}.journal_mode = OFF")
    connection.execute(f"PRAGMA {schema}.synchronous = OFF")
    connection.execute(f"PRAGMA {schema}.cache_size = -1000000")
    connection.execute(f"PRAGMA {schema}.mmap_size = 0")
    if schema == "main":
        # 巨大テーブルの外部ソートで OOM を防ぐため一時領域はディスクへ逃がし並列度を抑える。
        connection.execute("PRAGMA temp_store = FILE")
        connection.execute("PRAGMA threads = 2")


def _build_redirect_select_sql(columns: set[str]) -> str:
    conditions: list[str] = []
    if "rd_namespace" in columns:
        conditions.append("rd_namespace = 0")
    if "rd_interwiki" in columns:
        conditions.append("(rd_interwiki = '' OR rd_interwiki = X'')")
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    if "rd_title" in columns:
        target_column = "rd_title"
    elif "rd_target_id" in columns:
        target_column = "rd_target_id"
    else:
        raise RuntimeError(f"raw.redirect has neither rd_title nor rd_target_id: {sorted(columns)}")
    return f"SELECT rd_from, {target_column} FROM raw.redirect {where_clause}"


def stage_table_for_parse(
    raw_sqlite_path: Path,
    staging_database_path: Path,
    table: str,
) -> None:
    """`raw_sqlite_path` から namespace=0 の必要列のみを `staging_database_path` へ抽出する。"""
    if table not in STAGED_TABLES:
        return
    if not raw_sqlite_path.is_file():
        raise FileNotFoundError(f"Raw SQLite database not found: {raw_sqlite_path}")

    staging_database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(staging_database_path)
    try:
        configure_bulk_sqlite(connection)
        connection.execute("ATTACH DATABASE ? AS raw", (str(raw_sqlite_path),))
        try:
            available = [
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM raw.sqlite_master WHERE type = 'table' ORDER BY name"
                ).fetchall()
            ]
            if table not in available:
                found_tables = ", ".join(available) if available else "<none>"
                raise RuntimeError(
                    f"Expected table {table!r} in {raw_sqlite_path}, found: {found_tables}"
                )
            connection.execute(f'DROP TABLE IF EXISTS main."{table}"')
            if table == "page":
                connection.execute(
                    "CREATE TABLE main.page AS "
                    "SELECT page_id, page_title, page_is_redirect "
                    "FROM raw.page WHERE page_namespace = 0"
                )
            elif table == "redirect":
                redirect_columns = table_columns(connection, "raw", "redirect")
                select_sql = _build_redirect_select_sql(redirect_columns)
                connection.execute(f"CREATE TABLE main.redirect AS {select_sql}")
            elif table == "linktarget":
                connection.execute(
                    "CREATE TABLE main.linktarget AS "
                    "SELECT lt_id, lt_title FROM raw.linktarget WHERE lt_namespace = 0"
                )
            elif table == "pagelinks":
                connection.execute(
                    "CREATE TABLE main.pagelinks AS "
                    "SELECT pl_from, pl_target_id FROM raw.pagelinks WHERE pl_from_namespace = 0"
                )
            connection.commit()
        finally:
            connection.execute("DETACH DATABASE raw")
    finally:
        connection.close()

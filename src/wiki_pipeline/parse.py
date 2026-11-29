"""namespace=0 の段階的ステージングと解析済みグラフ SQLite (`{lang}-parsed.sqlite`) の構築。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

STAGED_TABLES = frozenset({"page", "redirect", "linktarget", "pagelinks"})


def _table_columns(connection: sqlite3.Connection, schema: str, table: str) -> set[str]:
    rows = connection.execute(f'PRAGMA {schema}.table_info("{table}")').fetchall()
    return {str(row[1]) for row in rows}


def _configure_bulk_sqlite(connection: sqlite3.Connection) -> None:
    """構築専用の一時 SQLite データベース向けに高速書き込み用 PRAGMA を設定する。"""
    connection.execute("PRAGMA journal_mode = OFF")
    connection.execute("PRAGMA synchronous = OFF")
    connection.execute("PRAGMA temp_store = MEMORY")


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
        _configure_bulk_sqlite(connection)
        connection.execute("ATTACH DATABASE ? AS raw", (str(raw_sqlite_path),))
        try:
            available_tables = [
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM raw.sqlite_master WHERE type = 'table' ORDER BY name"
                ).fetchall()
            ]
            if table not in available_tables:
                found_tables = ", ".join(available_tables) if available_tables else "<none>"
                raise RuntimeError(
                    f"Expected table {table!r} in {raw_sqlite_path}, found: {found_tables}"
                )
            connection.execute(f'DROP TABLE IF EXISTS main."{table}"')
            if table == "page":
                connection.execute(
                    """
                    CREATE TABLE main.page AS
                    SELECT page_id, page_title, page_is_redirect
                    FROM raw.page
                    WHERE page_namespace = 0
                    """
                )
            elif table == "redirect":
                columns = _table_columns(connection, "raw", "redirect")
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
                    raise RuntimeError(
                        f"raw.redirect has neither rd_title nor rd_target_id: {sorted(columns)}"
                    )
                connection.execute(
                    f"""
                    CREATE TABLE main.redirect AS
                    SELECT rd_from, {target_column}
                    FROM raw.redirect
                    {where_clause}
                    """
                )
            elif table == "linktarget":
                connection.execute(
                    """
                    CREATE TABLE main.linktarget AS
                    SELECT lt_id, lt_title
                    FROM raw.linktarget
                    WHERE lt_namespace = 0
                    """
                )
            elif table == "pagelinks":
                connection.execute(
                    """
                    CREATE TABLE main.pagelinks AS
                    SELECT pl_from, pl_target_id
                    FROM raw.pagelinks
                    WHERE pl_from_namespace = 0
                    """
                )
            connection.commit()
        finally:
            connection.execute("DETACH DATABASE raw")
    finally:
        connection.close()


def finalize_parsed_db(
    staging_database_path: Path,
    output_parsed_path: Path,
) -> dict[str, int]:
    """ステージング済みデータからグラフ用テーブルを構築し `{lang}-parsed.sqlite` を出力する。"""
    output_parsed_path.parent.mkdir(parents=True, exist_ok=True)
    if staging_database_path.resolve() != output_parsed_path.resolve():
        output_parsed_path.unlink(missing_ok=True)

    connection = sqlite3.connect(staging_database_path)
    try:
        _configure_bulk_sqlite(connection)

        existing = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        missing = sorted(STAGED_TABLES - existing)
        if missing:
            missing_list = ", ".join(missing)
            raise RuntimeError(
                f"Staging DB {staging_database_path} is missing required tables: {missing_list}"
            )

        for temp_table in ("redirect_id", "page_redirect", "linktarget_id", "pagelinks_id"):
            connection.execute(f"DROP TABLE IF EXISTS {temp_table}")

        connection.execute("CREATE INDEX IF NOT EXISTS idx_page_title ON page (page_title)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_lt_title ON linktarget (lt_title)")

        redirect_columns = _table_columns(connection, "main", "redirect")
        if "rd_title" in redirect_columns:
            connection.execute("CREATE INDEX IF NOT EXISTS idx_rd_title ON redirect (rd_title)")
            connection.execute(
                """
                CREATE TABLE redirect_id AS
                SELECT
                    rd_from AS rd_from_id,
                    page.page_id AS rd_to_id
                FROM redirect
                INNER JOIN page
                    ON redirect.rd_title = page.page_title
                """
            )
        else:
            connection.execute(
                """
                CREATE TABLE redirect_id AS
                SELECT
                    redirect.rd_from AS rd_from_id,
                    page.page_id AS rd_to_id
                FROM redirect
                INNER JOIN linktarget
                    ON redirect.rd_target_id = linktarget.lt_id
                INNER JOIN page
                    ON linktarget.lt_title = page.page_title
                """
            )

        connection.execute(
            """
            CREATE TABLE page_redirect AS
            SELECT
                page.page_id,
                page.page_title,
                page.page_is_redirect,
                redirect_id.rd_to_id AS page_redirect_id
            FROM page
            LEFT JOIN redirect_id
                ON page.page_id = redirect_id.rd_from_id
            WHERE page.page_is_redirect = 0
               OR (page.page_is_redirect = 1 AND redirect_id.rd_to_id IS NOT NULL)
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_page_id ON page_redirect (page_id)")

        connection.execute(
            """
            CREATE TABLE linktarget_id AS
            SELECT
                lt_id AS lt_from_id,
                page_redirect.page_id AS lt_to_id
            FROM linktarget
            INNER JOIN page_redirect
                ON linktarget.lt_title = page_redirect.page_title
            """
        )

        connection.execute(
            """
            CREATE TABLE pagelinks_id AS
            SELECT
                pl_from AS pl_from_id,
                linktarget_id.lt_to_id AS pl_to_id
            FROM pagelinks
            INNER JOIN linktarget_id
                ON pagelinks.pl_target_id = linktarget_id.lt_from_id
            INNER JOIN page_redirect parent_from
                ON pagelinks.pl_from = parent_from.page_id
            INNER JOIN page_redirect parent_to
                ON linktarget_id.lt_to_id = parent_to.page_id
            """
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_pl_to_id ON pagelinks_id (pl_to_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_pl_from_id ON pagelinks_id (pl_from_id)")

        for drop_table in (
            "redirect",
            "page",
            "redirect_id",
            "linktarget",
            "linktarget_id",
            "pagelinks",
        ):
            connection.execute(f"DROP TABLE {drop_table}")

        page_redirect_row = connection.execute("SELECT COUNT(*) FROM page_redirect").fetchone()
        pagelinks_id_row = connection.execute("SELECT COUNT(*) FROM pagelinks_id").fetchone()
        page_redirect_count = int(page_redirect_row[0]) if page_redirect_row else 0
        pagelinks_id_count = int(pagelinks_id_row[0]) if pagelinks_id_row else 0
        connection.commit()
        connection.execute("PRAGMA page_size = 32768")
        connection.execute("VACUUM")
    finally:
        connection.close()

    if staging_database_path.resolve() != output_parsed_path.resolve():
        staging_database_path.replace(output_parsed_path)

    return {
        "page_redirect": page_redirect_count,
        "pagelinks_id": pagelinks_id_count,
    }

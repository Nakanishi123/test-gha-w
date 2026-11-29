"""解析済みグラフ SQLite (`{lang}-parsed.sqlite`) の最終化構築処理。"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path

from wiki_pipeline.parse_staging import (
    STAGED_TABLES,
    configure_bulk_sqlite,
    stage_table_for_parse,
    table_columns,
)
from wiki_pipeline.progress import log_progress

__all__ = ["STAGED_TABLES", "finalize_parsed_db", "stage_table_for_parse"]


def _attach_split_staging_databases(
    connection: sqlite3.Connection,
    staging_databases: Mapping[str, Path],
) -> dict[str, str]:
    """テーブル別の `ns0` SQLite ファイル群を `ATTACH` し、スキーマ名マップを返す。"""
    missing = sorted(STAGED_TABLES - set(staging_databases.keys()))
    if missing:
        raise RuntimeError(f"Missing staged ns0 databases for tables: {', '.join(missing)}")
    schemas: dict[str, str] = {}
    for table in sorted(STAGED_TABLES):
        database_path = Path(staging_databases[table])
        if not database_path.is_file():
            raise FileNotFoundError(f"Staged ns0 SQLite database not found: {database_path}")
        schema_name = f"ns0_{table}"
        connection.execute(f"ATTACH DATABASE ? AS {schema_name}", (str(database_path),))
        row = connection.execute(
            f"SELECT 1 FROM {schema_name}.sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if row is None:
            raise RuntimeError(f"Expected table {table!r} in {database_path}")
        schemas[table] = schema_name
    return schemas


def _execute_parse_joins(
    connection: sqlite3.Connection,
    schemas: dict[str, str],
    work_dir: Path,
) -> tuple[int, int]:
    """`schemas` で指定された 4 テーブルから `page_redirect` と `pagelinks_id` を生成する。"""
    page_schema = schemas["page"]
    redirect_schema = schemas["redirect"]
    linktarget_schema = schemas["linktarget"]
    pagelinks_schema = schemas["pagelinks"]

    for temp_table in ("redirect_id", "page_redirect", "linktarget_id", "pagelinks_id"):
        connection.execute(f"DROP TABLE IF EXISTS main.{temp_table}")

    log_progress("[parse] Building idx_page_title and idx_lt_title...", work_dir=work_dir)
    connection.execute(
        f"CREATE INDEX IF NOT EXISTS {page_schema}.idx_page_title ON page (page_title)"
    )
    connection.execute(
        f"CREATE INDEX IF NOT EXISTS {linktarget_schema}.idx_lt_title ON linktarget (lt_title)"
    )

    log_progress("[parse] Building redirect_id...", work_dir=work_dir)
    if "rd_title" in table_columns(connection, redirect_schema, "redirect"):
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS {redirect_schema}.idx_rd_title ON redirect (rd_title)"
        )
        connection.execute(
            f"CREATE TABLE main.redirect_id AS "
            f"SELECT rd_from AS rd_from_id, page.page_id AS rd_to_id "
            f"FROM {redirect_schema}.redirect AS redirect "
            f"INNER JOIN {page_schema}.page AS page ON redirect.rd_title = page.page_title"
        )
    else:
        connection.execute(
            f"CREATE TABLE main.redirect_id AS "
            f"SELECT redirect.rd_from AS rd_from_id, page.page_id AS rd_to_id "
            f"FROM {redirect_schema}.redirect AS redirect "
            f"INNER JOIN {linktarget_schema}.linktarget AS linktarget "
            f"ON redirect.rd_target_id = linktarget.lt_id "
            f"INNER JOIN {page_schema}.page AS page ON linktarget.lt_title = page.page_title"
        )
    connection.execute("CREATE INDEX IF NOT EXISTS main.idx_rd_from ON redirect_id (rd_from_id)")

    log_progress("[parse] Building page_redirect...", work_dir=work_dir)
    connection.execute(
        f"CREATE TABLE main.page_redirect AS "
        f"SELECT page.page_id, page.page_title, page.page_is_redirect, "
        f"redirect_id.rd_to_id AS page_redirect_id "
        f"FROM {page_schema}.page AS page LEFT JOIN main.redirect_id AS redirect_id "
        f"ON page.page_id = redirect_id.rd_from_id "
        f"WHERE page.page_is_redirect = 0 "
        f"OR (page.page_is_redirect = 1 AND redirect_id.rd_to_id IS NOT NULL)"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS main.idx_page_id ON page_redirect (page_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS main.idx_pr_title ON page_redirect (page_title)")

    log_progress("[parse] Building linktarget_id and idx_lt_from_id...", work_dir=work_dir)
    connection.execute(
        f"CREATE TABLE main.linktarget_id AS "
        f"SELECT lt_id AS lt_from_id, page_redirect.page_id AS lt_to_id "
        f"FROM {linktarget_schema}.linktarget AS linktarget "
        f"INNER JOIN main.page_redirect AS page_redirect "
        f"ON linktarget.lt_title = page_redirect.page_title"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS main.idx_lt_from_id ON linktarget_id (lt_from_id)"
    )

    log_progress("[parse] Building pagelinks_id...", work_dir=work_dir)
    # linktarget_id.lt_to_id は既に page_redirect と INNER JOIN 済みのため再結合不要。
    connection.execute(
        f"CREATE TABLE main.pagelinks_id AS "
        f"SELECT pl_from AS pl_from_id, linktarget_id.lt_to_id AS pl_to_id "
        f"FROM {pagelinks_schema}.pagelinks AS pagelinks "
        f"INNER JOIN main.linktarget_id AS linktarget_id "
        f"ON pagelinks.pl_target_id = linktarget_id.lt_from_id "
        f"INNER JOIN main.page_redirect AS parent_from "
        f"ON pagelinks.pl_from = parent_from.page_id"
    )
    log_progress("[parse] Building idx_pl_to_id...", work_dir=work_dir)
    connection.execute("CREATE INDEX IF NOT EXISTS main.idx_pl_to_id ON pagelinks_id (pl_to_id)")
    log_progress("[parse] Building idx_pl_from_id...", work_dir=work_dir)
    connection.execute(
        "CREATE INDEX IF NOT EXISTS main.idx_pl_from_id ON pagelinks_id (pl_from_id)"
    )
    connection.execute("DROP INDEX IF EXISTS main.idx_pr_title")

    page_redirect_row = connection.execute("SELECT COUNT(*) FROM main.page_redirect").fetchone()
    pagelinks_id_row = connection.execute("SELECT COUNT(*) FROM main.pagelinks_id").fetchone()
    return (
        int(page_redirect_row[0]) if page_redirect_row else 0,
        int(pagelinks_id_row[0]) if pagelinks_id_row else 0,
    )


def finalize_parsed_db(
    staging_source: Path | Mapping[str, Path],
    output_parsed_path: Path,
) -> dict[str, int]:
    """単一またはテーブル分割済みのステージング DB から `{lang}-parsed.sqlite` を構築する。"""
    output_parsed_path.parent.mkdir(parents=True, exist_ok=True)
    work_parent = output_parsed_path.parent.resolve()
    os.environ["SQLITE_TMPDIR"] = str(work_parent)
    is_split_mode = isinstance(staging_source, Mapping)
    if is_split_mode:
        output_parsed_path.unlink(missing_ok=True)
        connection = sqlite3.connect(output_parsed_path)
    else:
        staging_database_path = Path(staging_source)
        if staging_database_path.resolve() != output_parsed_path.resolve():
            output_parsed_path.unlink(missing_ok=True)
        connection = sqlite3.connect(staging_database_path)

    attached_schemas: list[str] = []
    try:
        configure_bulk_sqlite(connection)
        if isinstance(staging_source, Mapping):
            schemas = _attach_split_staging_databases(connection, staging_source)
            attached_schemas = list(schemas.values())
        else:
            existing = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            missing = sorted(STAGED_TABLES - existing)
            if missing:
                raise RuntimeError(
                    f"Staging DB {staging_source} is missing required tables: {', '.join(missing)}"
                )
            schemas = {table: "main" for table in STAGED_TABLES}

        page_redirect_count, pagelinks_id_count = _execute_parse_joins(
            connection, schemas, work_parent
        )
        for drop_table in ("redirect_id", "linktarget_id"):
            connection.execute(f"DROP TABLE IF EXISTS main.{drop_table}")
        if not is_split_mode:
            for drop_table in ("redirect", "page", "linktarget", "pagelinks"):
                connection.execute(f"DROP TABLE IF EXISTS main.{drop_table}")
        connection.commit()
        for schema_name in attached_schemas:
            connection.execute(f"DETACH DATABASE {schema_name}")
        attached_schemas.clear()
        if isinstance(staging_source, Mapping):
            for attached_path in staging_source.values():
                Path(attached_path).unlink(missing_ok=True)
        log_progress("[parse] Running VACUUM (page_size=32768)...", work_dir=work_parent)
        connection.execute("PRAGMA page_size = 32768")
        connection.execute("VACUUM")
    finally:
        for schema_name in attached_schemas:
            connection.execute(f"DETACH DATABASE {schema_name}")
        connection.close()

    if not isinstance(staging_source, Mapping):
        staging_database_path = Path(staging_source)
        if staging_database_path.resolve() != output_parsed_path.resolve():
            staging_database_path.replace(output_parsed_path)

    return {"page_redirect": page_redirect_count, "pagelinks_id": pagelinks_id_count}

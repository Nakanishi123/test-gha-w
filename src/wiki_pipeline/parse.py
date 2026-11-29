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


def _attach_staging_sources(
    connection: sqlite3.Connection,
    staging_source: Path | Mapping[str, Path],
) -> tuple[dict[str, str], dict[str, Path]]:
    """単一または分割ステージング DB を `ATTACH` し、スキーマ名マップと削除対象パスを返す。"""
    if isinstance(staging_source, Mapping):
        missing = sorted(STAGED_TABLES - set(staging_source.keys()))
        if missing:
            raise RuntimeError(f"Missing staged ns0 databases for tables: {', '.join(missing)}")
        schemas: dict[str, str] = {}
        schema_files: dict[str, Path] = {}
        for table in sorted(STAGED_TABLES):
            database_path = Path(staging_source[table])
            if not database_path.is_file():
                raise FileNotFoundError(f"Staged ns0 SQLite database not found: {database_path}")
            schema_name = f"ns0_{table}"
            connection.execute(f"ATTACH DATABASE ? AS {schema_name}", (str(database_path),))
            configure_bulk_sqlite(connection, schema=schema_name)
            connection.execute(f"PRAGMA {schema_name}.cache_size = -250000")
            row = connection.execute(
                f"SELECT 1 FROM {schema_name}.sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"Expected table {table!r} in {database_path}")
            schemas[table] = schema_name
            schema_files[schema_name] = database_path
        return schemas, schema_files

    staging_path = Path(staging_source)
    if not staging_path.is_file():
        raise FileNotFoundError(f"Staging SQLite database not found: {staging_path}")
    connection.execute("ATTACH DATABASE ? AS stage_src", (str(staging_path),))
    configure_bulk_sqlite(connection, schema="stage_src")
    connection.execute("PRAGMA stage_src.cache_size = -250000")
    existing = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM stage_src.sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    missing = sorted(STAGED_TABLES - existing)
    if missing:
        raise RuntimeError(
            f"Staging DB {staging_path} is missing required tables: {', '.join(missing)}"
        )
    return {table: "stage_src" for table in STAGED_TABLES}, {"stage_src": staging_path}


def _detach_and_unlink_if_unused(
    connection: sqlite3.Connection,
    schema_name: str,
    remaining_schemas: dict[str, str],
    attached_files: dict[str, Path],
) -> None:
    """他テーブルから参照されなくなったステージング DB を即座にデタッチ・削除する。"""
    if schema_name in remaining_schemas.values() or schema_name not in attached_files:
        return
    connection.commit()
    connection.execute(f"DETACH DATABASE {schema_name}")
    file_path = attached_files.pop(schema_name)
    file_path.unlink(missing_ok=True)


def _execute_parse_joins(
    connection: sqlite3.Connection,
    schemas: dict[str, str],
    attached_files: dict[str, Path],
    scratch_path: Path,
    work_dir: Path,
) -> tuple[int, int]:
    """中間テーブルを `scratch` へ隔離し、`VACUUM` 不要な状態で `main` を構築する。"""
    remaining = dict(schemas)
    page_schema = remaining["page"]
    redirect_schema = remaining["redirect"]
    linktarget_schema = remaining["linktarget"]
    pagelinks_schema = remaining["pagelinks"]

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
            f"CREATE TABLE scratch.redirect_id AS "
            f"SELECT redirect.rd_from AS rd_from_id, page.page_id AS rd_to_id "
            f"FROM {redirect_schema}.redirect AS redirect "
            f"CROSS JOIN {page_schema}.page AS page ON redirect.rd_title = page.page_title"
        )
    else:
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS {linktarget_schema}.idx_lt_id ON linktarget (lt_id)"
        )
        connection.execute(
            f"CREATE TABLE scratch.redirect_id AS "
            f"SELECT redirect.rd_from AS rd_from_id, page.page_id AS rd_to_id "
            f"FROM {redirect_schema}.redirect AS redirect "
            f"CROSS JOIN {linktarget_schema}.linktarget AS linktarget "
            f"ON redirect.rd_target_id = linktarget.lt_id "
            f"CROSS JOIN {page_schema}.page AS page ON linktarget.lt_title = page.page_title"
        )
    connection.execute("CREATE INDEX scratch.idx_rd_from ON redirect_id (rd_from_id)")
    del remaining["redirect"]
    _detach_and_unlink_if_unused(connection, redirect_schema, remaining, attached_files)

    log_progress("[parse] Building page_redirect...", work_dir=work_dir)
    connection.execute(
        f"CREATE TABLE main.page_redirect AS "
        f"SELECT page.page_id, page.page_title, page.page_is_redirect, "
        f"redirect_id.rd_to_id AS page_redirect_id "
        f"FROM {page_schema}.page AS page LEFT JOIN scratch.redirect_id AS redirect_id "
        f"ON page.page_id = redirect_id.rd_from_id "
        f"WHERE page.page_is_redirect = 0 "
        f"OR (page.page_is_redirect = 1 AND redirect_id.rd_to_id IS NOT NULL)"
    )
    connection.execute("CREATE INDEX main.idx_page_id ON page_redirect (page_id)")
    del remaining["page"]
    _detach_and_unlink_if_unused(connection, page_schema, remaining, attached_files)

    log_progress("[parse] Building linktarget_id and idx_lt_from_id...", work_dir=work_dir)
    connection.execute(
        f"CREATE TABLE scratch.linktarget_id AS "
        f"SELECT linktarget.lt_id AS lt_from_id, page_redirect.page_id AS lt_to_id "
        f"FROM main.page_redirect AS page_redirect "
        f"CROSS JOIN {linktarget_schema}.linktarget AS linktarget "
        f"ON linktarget.lt_title = page_redirect.page_title"
    )
    connection.execute("CREATE INDEX scratch.idx_lt_from_id ON linktarget_id (lt_from_id)")
    del remaining["linktarget"]
    _detach_and_unlink_if_unused(connection, linktarget_schema, remaining, attached_files)

    log_progress("[parse] Building pagelinks_id...", work_dir=work_dir)
    # linktarget_id.lt_to_id は既に page_redirect と結合済みのため遷移先の再結合は不要。
    connection.execute(
        f"CREATE TABLE main.pagelinks_id AS "
        f"SELECT pagelinks.pl_from AS pl_from_id, linktarget_id.lt_to_id AS pl_to_id "
        f"FROM {pagelinks_schema}.pagelinks AS pagelinks "
        f"CROSS JOIN scratch.linktarget_id AS linktarget_id "
        f"ON pagelinks.pl_target_id = linktarget_id.lt_from_id "
        f"CROSS JOIN main.page_redirect AS parent_from "
        f"ON pagelinks.pl_from = parent_from.page_id"
    )
    del remaining["pagelinks"]
    _detach_and_unlink_if_unused(connection, pagelinks_schema, remaining, attached_files)
    connection.commit()
    connection.execute("DETACH DATABASE scratch")
    scratch_path.unlink(missing_ok=True)

    log_progress("[parse] Building idx_pl_to_id...", work_dir=work_dir)
    connection.execute("CREATE INDEX main.idx_pl_to_id ON pagelinks_id (pl_to_id)")
    log_progress("[parse] Building idx_pl_from_id...", work_dir=work_dir)
    connection.execute("CREATE INDEX main.idx_pl_from_id ON pagelinks_id (pl_from_id)")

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

    effective_source: Path | Mapping[str, Path] = staging_source
    if not isinstance(staging_source, Mapping):
        source_path = Path(staging_source)
        if source_path.resolve() == output_parsed_path.resolve():
            relocated_input = output_parsed_path.with_name(
                f"{output_parsed_path.stem}.input.sqlite"
            )
            relocated_input.unlink(missing_ok=True)
            source_path.replace(relocated_input)
            effective_source = relocated_input

    output_parsed_path.unlink(missing_ok=True)
    scratch_path = output_parsed_path.with_name(f"{output_parsed_path.stem}.scratch.sqlite")
    scratch_path.unlink(missing_ok=True)

    connection = sqlite3.connect(output_parsed_path)
    attached_files: dict[str, Path] = {}
    scratch_attached = False
    try:
        # 空データベース作成直後に page_size=32768 を設定し、末尾の巨大 VACUUM を不要化する。
        connection.execute("PRAGMA page_size = 32768")
        configure_bulk_sqlite(connection)
        connection.execute("ATTACH DATABASE ? AS scratch", (str(scratch_path),))
        scratch_attached = True
        configure_bulk_sqlite(connection, schema="scratch")
        connection.execute("PRAGMA scratch.cache_size = -500000")

        schemas, attached_files = _attach_staging_sources(connection, effective_source)
        page_redirect_count, pagelinks_id_count = _execute_parse_joins(
            connection, schemas, attached_files, scratch_path, work_parent
        )
        scratch_attached = False
        connection.commit()
    finally:
        for schema_name in list(attached_files.keys()):
            connection.execute(f"DETACH DATABASE {schema_name}")
        if scratch_attached:
            connection.execute("DETACH DATABASE scratch")
        connection.close()
        scratch_path.unlink(missing_ok=True)

    return {"page_redirect": page_redirect_count, "pagelinks_id": pagelinks_id_count}

"""MySQL 9.7 LTS から SQLite への高速ストリーミングエクスポートと遅延インデックス構築。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from wiki_pipeline.mysql_ddl import create_sqlite_indexes, decode_utf8_or_bytes
from wiki_pipeline.mysql_importer import (
    drop_mysql_database,
    fetch_mysql_columns,
    import_sql_gz_into_mysql,
    prepare_mysql_database,
)
from wiki_pipeline.mysql_tsv import (
    export_via_mysql_tsv as _export_via_mysql_tsv,
)
from wiki_pipeline.mysql_tsv import (
    export_via_rust_tsv2sqlite as _export_via_rust_tsv2sqlite,
)
from wiki_pipeline.progress import log_progress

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
    tsv2sqlite_binary: Path | None = None,
) -> MysqlConversionResult:
    """`sql_gz_path` を MySQL 9.7 LTS へ投入し、SQLite (`sqlite_path`) へ変換する。"""
    start_time = time.monotonic()
    connection_kwargs = {"host": host, "port": port, "user": user, "password": password}
    prepare_mysql_database(**connection_kwargs, database=database)
    try:
        log_progress(f"[{table}] Importing {sql_gz_path.name} into MySQL...")
        target_table, indexes, import_seconds = import_sql_gz_into_mysql(
            sql_gz_path, table, **connection_kwargs, database=database
        )
        log_progress(f"[{target_table}] Imported into MySQL in {import_seconds:.1f}s")

        export_start_time = time.monotonic()
        columns = fetch_mysql_columns(target_table, **connection_kwargs, database=database)
        export_kwargs = {**connection_kwargs, "database": database}
        has_rust_tsv = tsv2sqlite_binary is not None and tsv2sqlite_binary.is_file()

        if backend == "auto":
            used_backend = "tsv2sqlite" if has_rust_tsv else "mysql-tsv"
        elif backend in {"tsv2sqlite", "mysql-tsv"}:
            used_backend = backend
        else:
            raise ValueError(f"Unknown MySQL export backend: {backend!r}")

        log_progress(f"[{target_table}] Exporting MySQL table to SQLite via {used_backend}...")
        if used_backend == "tsv2sqlite":
            if tsv2sqlite_binary is None or not tsv2sqlite_binary.is_file():
                raise FileNotFoundError(
                    f"tsv2sqlite binary is required for backend='tsv2sqlite': {tsv2sqlite_binary}"
                )
            rows = _export_via_rust_tsv2sqlite(
                tsv2sqlite_binary, target_table, columns, sqlite_path, **export_kwargs
            )
        else:
            rows = _export_via_mysql_tsv(target_table, columns, sqlite_path, **export_kwargs)

        raw_export_seconds = time.monotonic() - export_start_time
        log_progress(
            f"[{target_table}] Exported {rows:,} rows via {used_backend} "
            f"in {raw_export_seconds:.1f}s"
        )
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

"""テーブル×エンジン単位の並列変換ジョブ (`wiki-pipeline convert-table`)。"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from wiki_pipeline.archive import compress_file_zst
from wiki_pipeline.config import PipelineConfig
from wiki_pipeline.mysql_exporter import convert_sql_gz_via_mysql
from wiki_pipeline.mysql_importer import MysqlConnectionOptions
from wiki_pipeline.parse import STAGED_TABLES, stage_table_for_parse
from wiki_pipeline.progress import log_progress, stage_group
from wiki_pipeline.rust_converter import convert_sql_gz_via_dump2sqlite
from wiki_pipeline.stage_common import compress_upload_and_delete
from wiki_pipeline.wikimedia import DumpFileInfo, download_with_fallback, resolve_latest_dump


def _write_metrics_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _convert_rust_table(
    config: PipelineConfig,
    *,
    lang: str,
    tag: str,
    table: str,
    file_info: DumpFileInfo,
    tools_dir: Path,
    lang_work_dir: Path,
    upload_dir: Path,
    artifacts_dir: Path,
    dry_run_release: bool,
) -> None:
    sql_gz_path = lang_work_dir / file_info.filename
    fragile_sqlite = lang_work_dir / f"{lang}-{table}_fragile.sqlite"
    metrics_path = artifacts_dir / f"metrics-{lang}-{table}-rust.json"

    try:
        dump2sqlite_binary = tools_dir / "dump2sqlite"
        if not dump2sqlite_binary.is_file():
            raise FileNotFoundError(
                f"Required tool binary 'dump2sqlite' not found at {dump2sqlite_binary}"
            )

        log_progress(f"[{lang}] Downloading {file_info.filename}...", work_dir=lang_work_dir)
        download_with_fallback(file_info.candidate_urls, sql_gz_path, expected_sha1=file_info.sha1)
        log_progress(
            f"[{lang}] Running dump2sqlite (_fragile) on {table}...", work_dir=lang_work_dir
        )
        rust_result = convert_sql_gz_via_dump2sqlite(
            dump2sqlite_binary, sql_gz_path, fragile_sqlite, table
        )
        if rust_result.table != table:
            raise RuntimeError(
                f"Expected dump2sqlite output table {table!r}, got {rust_result.table!r}"
            )
        uploaded_assets = compress_upload_and_delete(
            fragile_sqlite,
            upload_dir,
            f"{lang}-{table}_fragile.sqlite",
            repo=config.defaults.repo,
            tag=tag,
            zstd_level=config.defaults.zstd_level,
            split_bytes=config.defaults.split_bytes,
            dry_run_release=dry_run_release,
            remove_source=True,
        )
        _write_metrics_json(
            metrics_path,
            {
                "table": table,
                "sha1": file_info.sha1,
                "rows": rust_result.rows,
                "total_seconds": rust_result.total_seconds,
                "error": None,
                "uploaded_assets": [list(asset) for asset in uploaded_assets],
            },
        )
    except Exception as error:
        # Rust 直接変換 (_fragile) は実験的成果物のため、失敗時も終了コード 0 でメトリクスだけ残す。
        log_progress(
            f"[{lang}] WARNING: dump2sqlite (_fragile) failed on {table}: {error}",
            work_dir=lang_work_dir,
        )
        _write_metrics_json(
            metrics_path,
            {
                "table": table,
                "sha1": file_info.sha1,
                "rows": None,
                "total_seconds": None,
                "error": str(error),
                "uploaded_assets": [],
            },
        )
    finally:
        fragile_sqlite.unlink(missing_ok=True)
        sql_gz_path.unlink(missing_ok=True)


def _convert_mysql_table(
    config: PipelineConfig,
    *,
    lang: str,
    tag: str,
    table: str,
    file_info: DumpFileInfo,
    tools_dir: Path,
    lang_work_dir: Path,
    upload_dir: Path,
    artifacts_dir: Path,
    dry_run_release: bool,
    mysql_options: MysqlConnectionOptions,
) -> None:
    sql_gz_path = lang_work_dir / file_info.filename
    mysql_sqlite = lang_work_dir / f"{lang}-{table}.sqlite"
    ns0_sqlite = lang_work_dir / f"{lang}-{table}-ns0.sqlite"
    metrics_path = artifacts_dir / f"metrics-{lang}-{table}-mysql.json"
    tsv2sqlite_candidate = tools_dir / "tsv2sqlite"
    tsv2sqlite_binary = tsv2sqlite_candidate if tsv2sqlite_candidate.is_file() else None

    try:
        log_progress(f"[{lang}] Downloading {file_info.filename}...", work_dir=lang_work_dir)
        download_with_fallback(file_info.candidate_urls, sql_gz_path, expected_sha1=file_info.sha1)
        log_progress(
            f"[{lang}] Running MySQL 9.7 LTS conversion on {table}...", work_dir=lang_work_dir
        )
        mysql_result = convert_sql_gz_via_mysql(
            sql_gz_path,
            mysql_sqlite,
            table,
            tsv2sqlite_binary=tsv2sqlite_binary,
            **asdict(mysql_options),
        )
        if mysql_result.table != table:
            raise RuntimeError(
                f"Expected MySQL conversion table {table!r}, got {mysql_result.table!r}"
            )

        if table in STAGED_TABLES:
            ns0_sqlite.unlink(missing_ok=True)
            stage_table_for_parse(mysql_sqlite, ns0_sqlite, table)
            ns0_zst = artifacts_dir / f"ns0-{lang}-{table}.sqlite.zst"
            compress_file_zst(ns0_sqlite, ns0_zst, level=config.defaults.zstd_level)
            ns0_sqlite.unlink(missing_ok=True)

        uploaded_assets = compress_upload_and_delete(
            mysql_sqlite,
            upload_dir,
            f"{lang}-{table}.sqlite",
            repo=config.defaults.repo,
            tag=tag,
            zstd_level=config.defaults.zstd_level,
            split_bytes=config.defaults.split_bytes,
            dry_run_release=dry_run_release,
            remove_source=True,
        )
        _write_metrics_json(
            metrics_path,
            {
                "table": table,
                "sha1": file_info.sha1,
                "rows": mysql_result.rows,
                "import_seconds": mysql_result.import_seconds,
                "export_seconds": mysql_result.export_seconds,
                "total_seconds": mysql_result.total_seconds,
                "backend": mysql_result.backend,
                "uploaded_assets": [list(asset) for asset in uploaded_assets],
            },
        )
    finally:
        ns0_sqlite.unlink(missing_ok=True)
        mysql_sqlite.unlink(missing_ok=True)
        sql_gz_path.unlink(missing_ok=True)


def run_convert_table(
    config: PipelineConfig,
    *,
    lang: str,
    date: str | None,
    table: str,
    engine: str,
    tools_dir: Path,
    work_dir: Path,
    artifacts_dir: Path,
    dry_run_release: bool = False,
    mysql_options: MysqlConnectionOptions | None = None,
) -> int:
    """単一 `(lang, table, engine)` ジョブのダウンロード・変換・成果物アップロードを実行する。"""
    if lang not in config.languages:
        raise ValueError(f"Unknown language {lang!r}; available: {', '.join(config.languages)}")
    if table not in config.defaults.tables:
        raise ValueError(
            f"Unknown table {table!r}; configured: {', '.join(config.defaults.tables)}"
        )
    if engine not in {"mysql", "rust"}:
        raise ValueError(f"Unsupported engine {engine!r}; expected 'mysql' or 'rust'")

    language_config = config.languages[lang]
    resolution = resolve_latest_dump(language_config.wiki, config.defaults.tables, date=date)
    file_info = resolution.files[table]
    tag = f"{lang}-{resolution.date}"

    lang_work_dir = work_dir / lang
    upload_dir = lang_work_dir / "upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    with stage_group(f"[{lang}] Convert {table} ({engine})", work_dir=lang_work_dir):
        if engine == "rust":
            _convert_rust_table(
                config,
                lang=lang,
                tag=tag,
                table=table,
                file_info=file_info,
                tools_dir=tools_dir,
                lang_work_dir=lang_work_dir,
                upload_dir=upload_dir,
                artifacts_dir=artifacts_dir,
                dry_run_release=dry_run_release,
            )
        else:
            _convert_mysql_table(
                config,
                lang=lang,
                tag=tag,
                table=table,
                file_info=file_info,
                tools_dir=tools_dir,
                lang_work_dir=lang_work_dir,
                upload_dir=upload_dir,
                artifacts_dir=artifacts_dir,
                dry_run_release=dry_run_release,
                mysql_options=mysql_options or MysqlConnectionOptions(),
            )
    return 0

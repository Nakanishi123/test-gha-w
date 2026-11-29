"""単一 Wikipedia 言語版のダンプ取得・変換・検証・アセット公開を実行するオーケストレータ。"""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from wiki_pipeline.archive import compress_and_split_zst, compress_dir_tar_zst
from wiki_pipeline.config import PipelineConfig
from wiki_pipeline.github_release import (
    ensure_draft_release,
    publish_release,
    require_tool_binaries,
    upload_assets,
)
from wiki_pipeline.mysql_exporter import MysqlConversionResult, convert_sql_gz_via_mysql
from wiki_pipeline.mysql_importer import MysqlConnectionOptions
from wiki_pipeline.parse import finalize_parsed_db, stage_table_for_parse
from wiki_pipeline.progress import log_progress, stage_group
from wiki_pipeline.report import TableComparisonRow, format_release_notes
from wiki_pipeline.rust_converter import RustConversionResult, convert_sql_gz_via_dump2sqlite
from wiki_pipeline.wikimedia import DumpFileInfo, download_file, resolve_latest_dump


@dataclass
class _RunContext:
    config: PipelineConfig
    lang: str
    tool_binaries: dict[str, Path]
    lang_work_dir: Path
    upload_dir: Path
    staging_database: Path
    tag: str
    skip_mysql: bool
    dry_run_release: bool
    mysql_options: MysqlConnectionOptions
    uploaded_assets: list[tuple[str, int]] = field(default_factory=list)

    def log(self, message: str) -> None:
        log_progress(message, work_dir=self.lang_work_dir)


def _record_upload_and_delete(context: _RunContext, files: list[Path]) -> None:
    context.uploaded_assets.extend(
        (file_path.name, file_path.stat().st_size) for file_path in files
    )
    if not context.dry_run_release:
        upload_assets(context.config.defaults.repo, context.tag, files)
    for file_path in files:
        file_path.unlink(missing_ok=True)


def _compress_upload_and_delete(
    context: _RunContext, source_path: Path, base_name: str, *, remove_source: bool = False
) -> None:
    parts = compress_and_split_zst(
        source_path,
        context.upload_dir,
        base_name,
        level=context.config.defaults.zstd_level,
        split_bytes=context.config.defaults.split_bytes,
    )
    _record_upload_and_delete(context, parts)
    if remove_source:
        source_path.unlink(missing_ok=True)


def _process_table(context: _RunContext, table: str, file_info: DumpFileInfo) -> TableComparisonRow:
    lang = context.lang
    sql_gz_path = context.lang_work_dir / file_info.filename
    context.log(f"[{lang}] Downloading {file_info.filename}...")
    download_file(file_info.url, sql_gz_path, expected_sha1=file_info.sha1)

    # Rust 直接変換 (_fragile) は実験的成果物のため、失敗時も MySQL 正規公開を継続する。
    fragile_sqlite = context.lang_work_dir / f"{lang}-{table}_fragile.sqlite"
    context.log(f"[{lang}] Running dump2sqlite (_fragile) on {table}...")
    rust_result: RustConversionResult | None = None
    rust_error: str | None = None
    try:
        rust_result = convert_sql_gz_via_dump2sqlite(
            context.tool_binaries["dump2sqlite"], sql_gz_path, fragile_sqlite, table
        )
        if rust_result.table != table:
            raise RuntimeError(
                f"Expected dump2sqlite output table {table!r}, got {rust_result.table!r}"
            )
        if context.skip_mysql:
            stage_table_for_parse(fragile_sqlite, context.staging_database, table)
        _compress_upload_and_delete(context, fragile_sqlite, f"{lang}-{table}_fragile.sqlite")
    except Exception as error:
        if context.skip_mysql:
            raise
        rust_error = str(error)
        context.log(f"[{lang}] WARNING: dump2sqlite (_fragile) failed on {table}: {error}")
    finally:
        fragile_sqlite.unlink(missing_ok=True)

    mysql_result: MysqlConversionResult | None = None
    if not context.skip_mysql:
        mysql_sqlite = context.lang_work_dir / f"{lang}-{table}.sqlite"
        context.log(f"[{lang}] Running MySQL 9.7 LTS conversion on {table}...")
        mysql_result = convert_sql_gz_via_mysql(
            sql_gz_path,
            mysql_sqlite,
            table,
            tsv2sqlite_binary=context.tool_binaries.get("tsv2sqlite"),
            **asdict(context.mysql_options),
        )
        if mysql_result.table != table:
            raise RuntimeError(
                f"Expected MySQL conversion table {table!r}, got {mysql_result.table!r}"
            )
        stage_table_for_parse(mysql_sqlite, context.staging_database, table)
        _compress_upload_and_delete(
            context, mysql_sqlite, f"{lang}-{table}.sqlite", remove_source=True
        )
        if rust_result is not None and mysql_result.rows != rust_result.rows:
            context.log(
                f"[{lang}] WARNING: Row count mismatch for {table}: "
                f"MySQL={mysql_result.rows} != Rust={rust_result.rows}"
            )

    sql_gz_path.unlink(missing_ok=True)
    return TableComparisonRow(table, file_info.sha1, rust_result, mysql_result, rust_error)


def _run_timed_command(*command: str) -> float:
    start_time = time.monotonic()
    subprocess.run(list(command), check=True)
    return time.monotonic() - start_time


def run_language_pipeline(
    config: PipelineConfig,
    *,
    lang: str,
    date: str | None,
    tools_dir: Path,
    work_dir: Path,
    skip_mysql: bool = False,
    dry_run_release: bool = False,
    mysql_options: MysqlConnectionOptions | None = None,
) -> int:
    """指定された言語版の全工程（取得・変換・グラフ生成・Release 公開）を実行する。"""
    if lang not in config.languages:
        raise ValueError(f"Unknown language {lang!r}; available: {', '.join(config.languages)}")
    language_config = config.languages[lang]
    tool_binaries = require_tool_binaries(tools_dir)
    resolution = resolve_latest_dump(language_config.wiki, config.defaults.tables, date=date)
    tag = f"{lang}-{resolution.date}"
    release_title = tag

    if not dry_run_release:
        ensure_draft_release(
            config.defaults.repo,
            tag,
            release_title,
            f"In progress: building {lang} dump {resolution.date}",
        )

    lang_work_dir = work_dir / lang
    upload_dir = lang_work_dir / "upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    staging_database = lang_work_dir / f"{lang}-staging.sqlite"
    staging_database.unlink(missing_ok=True)

    context = _RunContext(
        config=config,
        lang=lang,
        tool_binaries=tool_binaries,
        lang_work_dir=lang_work_dir,
        upload_dir=upload_dir,
        staging_database=staging_database,
        tag=tag,
        skip_mysql=skip_mysql,
        dry_run_release=dry_run_release,
        mysql_options=mysql_options or MysqlConnectionOptions(),
    )
    total_tables = len(config.defaults.tables)
    table_rows: list[TableComparisonRow] = []
    for table_index, table in enumerate(config.defaults.tables, start=1):
        with stage_group(
            f"[{lang}] Table {table_index}/{total_tables}: {table}", work_dir=lang_work_dir
        ):
            table_rows.append(_process_table(context, table, resolution.files[table]))

    parsed_sqlite = lang_work_dir / f"{lang}-parsed.sqlite"
    with stage_group(f"[{lang}] Finalizing {parsed_sqlite.name}", work_dir=lang_work_dir):
        parse_start_time = time.monotonic()
        parse_counts = finalize_parsed_db(staging_database, parsed_sqlite)
        parse_seconds = time.monotonic() - parse_start_time

    graph_binary_path = lang_work_dir / f"{lang}-graph.vcs.bin"
    graph_binary_path.unlink(missing_ok=True)
    with stage_group(
        f"[{lang}] Running sql2bin -> {graph_binary_path.name}", work_dir=lang_work_dir
    ):
        sql2bin_seconds = _run_timed_command(
            str(tool_binaries["sql2bin"]),
            "--db-path",
            str(parsed_sqlite),
            "--output",
            str(graph_binary_path),
        )
        _compress_upload_and_delete(
            context, parsed_sqlite, f"{lang}-parsed.sqlite", remove_source=True
        )

    title_dir = lang_work_dir / "title_list"
    shutil.rmtree(title_dir, ignore_errors=True)
    title_dir.mkdir(parents=True, exist_ok=True)
    with stage_group(f"[{lang}] Running title_list", work_dir=lang_work_dir):
        title_list_seconds = _run_timed_command(
            str(tool_binaries["title_list"]),
            "--vcs-bin",
            str(graph_binary_path),
            "--output-folder",
            str(title_dir),
            "--file-num",
            str(config.defaults.title_list_files),
        )
        _compress_upload_and_delete(
            context, graph_binary_path, f"{lang}-graph.vcs.bin", remove_source=True
        )
        title_tar_zst = upload_dir / f"{lang}-title_list.tar.zst"
        compress_dir_tar_zst(title_dir, title_tar_zst, level=config.defaults.zstd_level)
        _record_upload_and_delete(context, [title_tar_zst])
        shutil.rmtree(title_dir, ignore_errors=True)

    notes = format_release_notes(
        lang=lang,
        resolution=resolution,
        table_rows=table_rows,
        parse_counts=parse_counts,
        parse_seconds=parse_seconds,
        sql2bin_seconds=sql2bin_seconds,
        title_list_seconds=title_list_seconds,
        uploaded_assets=context.uploaded_assets,
    )
    if dry_run_release:
        print(notes)
    else:
        publish_release(config.defaults.repo, tag, release_title, notes)
        context.log(f"Published release {config.defaults.repo}@{tag}")
    return 0

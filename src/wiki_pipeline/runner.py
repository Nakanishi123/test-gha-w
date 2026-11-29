"""単一 Wikipedia 言語版のダンプ取得・変換・検証・アセット公開を実行するオーケストレータ。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

from wiki_pipeline.config import PipelineConfig
from wiki_pipeline.github_release import (
    ensure_draft_release,
    publish_release,
    require_tool_binaries,
    upload_assets,
)
from wiki_pipeline.mysql_exporter import MysqlConversionResult, convert_sql_gz_via_mysql
from wiki_pipeline.mysql_importer import MysqlConnectionOptions
from wiki_pipeline.parse import stage_table_for_parse
from wiki_pipeline.progress import log_progress, stage_group
from wiki_pipeline.report import TableComparisonRow, format_release_notes
from wiki_pipeline.rust_converter import RustConversionResult, convert_sql_gz_via_dump2sqlite
from wiki_pipeline.stage_common import (
    build_and_upload_graph_artifacts,
    compress_upload_and_delete,
    run_timed_command,
)
from wiki_pipeline.wikimedia import DumpFileInfo, download_with_fallback, resolve_latest_dump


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


def _run_timed_command(*command: str) -> float:
    return run_timed_command(*command)


def _process_table(context: _RunContext, table: str, file_info: DumpFileInfo) -> TableComparisonRow:
    lang = context.lang
    sql_gz_path = context.lang_work_dir / file_info.filename
    context.log(f"[{lang}] Downloading {file_info.filename}...")
    download_with_fallback(file_info.candidate_urls, sql_gz_path, expected_sha1=file_info.sha1)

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
        context.uploaded_assets.extend(
            compress_upload_and_delete(
                fragile_sqlite,
                context.upload_dir,
                f"{lang}-{table}_fragile.sqlite",
                repo=context.config.defaults.repo,
                tag=context.tag,
                zstd_level=context.config.defaults.zstd_level,
                split_bytes=context.config.defaults.split_bytes,
                dry_run_release=context.dry_run_release,
                upload_function=upload_assets,
            )
        )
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
        context.uploaded_assets.extend(
            compress_upload_and_delete(
                mysql_sqlite,
                context.upload_dir,
                f"{lang}-{table}.sqlite",
                repo=context.config.defaults.repo,
                tag=context.tag,
                zstd_level=context.config.defaults.zstd_level,
                split_bytes=context.config.defaults.split_bytes,
                dry_run_release=context.dry_run_release,
                remove_source=True,
                upload_function=upload_assets,
            )
        )
        if rust_result is not None and mysql_result.rows != rust_result.rows:
            context.log(
                f"[{lang}] WARNING: Row count mismatch for {table}: "
                f"MySQL={mysql_result.rows} != Rust={rust_result.rows}"
            )

    sql_gz_path.unlink(missing_ok=True)
    return TableComparisonRow(table, file_info.sha1, rust_result, mysql_result, rust_error)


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

    if not dry_run_release:
        ensure_draft_release(
            config.defaults.repo,
            tag,
            tag,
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

    graph_result = build_and_upload_graph_artifacts(
        config,
        lang=lang,
        tag=tag,
        staging_source=staging_database,
        lang_work_dir=lang_work_dir,
        upload_dir=upload_dir,
        sql2bin_binary=tool_binaries["sql2bin"],
        title_list_binary=tool_binaries["title_list"],
        dry_run_release=dry_run_release,
        timed_runner=_run_timed_command,
        upload_function=upload_assets,
    )
    context.uploaded_assets.extend(graph_result.uploaded_assets)

    notes = format_release_notes(
        lang=lang,
        resolution=resolution,
        table_rows=table_rows,
        parse_counts=graph_result.parse_counts,
        parse_seconds=graph_result.parse_seconds,
        sql2bin_seconds=graph_result.sql2bin_seconds,
        title_list_seconds=graph_result.title_list_seconds,
        uploaded_assets=context.uploaded_assets,
    )
    if dry_run_release:
        print(notes)
    else:
        publish_release(config.defaults.repo, tag, tag, notes)
        context.log(f"Published release {config.defaults.repo}@{tag}")
    return 0

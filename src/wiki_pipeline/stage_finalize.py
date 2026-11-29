"""言語単位の最終化ジョブ (`wiki-pipeline finalize-lang`)。"""

from __future__ import annotations

import json
from pathlib import Path

from wiki_pipeline.archive import decompress_zst_parts
from wiki_pipeline.config import PipelineConfig
from wiki_pipeline.github_release import publish_release
from wiki_pipeline.mysql_exporter import MysqlConversionResult
from wiki_pipeline.parse import STAGED_TABLES
from wiki_pipeline.progress import log_progress, stage_group
from wiki_pipeline.report import TableComparisonRow, format_release_notes
from wiki_pipeline.rust_converter import RustConversionResult
from wiki_pipeline.stage_common import build_and_upload_graph_artifacts
from wiki_pipeline.wikimedia import resolve_latest_dump


def _parse_uploaded_assets(raw_assets: object) -> list[tuple[str, int]]:
    if not isinstance(raw_assets, list):
        return []
    assets: list[tuple[str, int]] = []
    for entry in raw_assets:
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            assets.append((str(entry[0]), int(entry[1])))
    return assets


def _load_stage_metrics(
    artifacts_dir: Path,
    lang: str,
    tables: list[str],
    expected_sha1_by_table: dict[str, str | None],
) -> tuple[list[TableComparisonRow], list[tuple[str, int]]]:
    table_rows: list[TableComparisonRow] = []
    uploaded_assets: list[tuple[str, int]] = []

    for table in tables:
        mysql_metrics_path = artifacts_dir / f"metrics-{lang}-{table}-mysql.json"
        if not mysql_metrics_path.is_file():
            raise RuntimeError(
                f"Missing required MySQL stage metrics for {lang}/{table}: {mysql_metrics_path}"
            )
        mysql_payload = json.loads(mysql_metrics_path.read_text(encoding="utf-8"))
        mysql_result = MysqlConversionResult(
            table=str(mysql_payload["table"]),
            rows=int(mysql_payload["rows"]),
            import_seconds=float(mysql_payload["import_seconds"]),
            export_seconds=float(mysql_payload["export_seconds"]),
            total_seconds=float(mysql_payload["total_seconds"]),
            backend=str(mysql_payload["backend"]),
        )
        uploaded_assets.extend(_parse_uploaded_assets(mysql_payload.get("uploaded_assets")))

        rust_result: RustConversionResult | None = None
        rust_error: str | None = None
        rust_metrics_path = artifacts_dir / f"metrics-{lang}-{table}-rust.json"
        if rust_metrics_path.is_file():
            rust_payload = json.loads(rust_metrics_path.read_text(encoding="utf-8"))
            uploaded_assets.extend(_parse_uploaded_assets(rust_payload.get("uploaded_assets")))
            raw_error = rust_payload.get("error")
            if raw_error is None and rust_payload.get("rows") is not None:
                rust_result = RustConversionResult(
                    table=str(rust_payload["table"]),
                    rows=int(rust_payload["rows"]),
                    total_seconds=float(rust_payload["total_seconds"]),
                )
            else:
                rust_error = str(raw_error or "dump2sqlite failed")
        else:
            rust_error = "metrics missing"

        sha1 = mysql_payload.get("sha1")
        if sha1 is None:
            sha1 = expected_sha1_by_table.get(table)
        table_rows.append(
            TableComparisonRow(
                table=table,
                sha1=str(sha1) if sha1 is not None else None,
                rust_result=rust_result,
                mysql_result=mysql_result,
                rust_error=rust_error,
            )
        )

    return table_rows, uploaded_assets


def _require_finalize_tools(tools_dir: Path) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for binary_name in ("sql2bin", "title_list"):
        tool_path = tools_dir / binary_name
        if not tool_path.is_file():
            raise FileNotFoundError(
                f"Required tool binary {binary_name!r} not found at {tool_path}"
            )
        paths[binary_name] = tool_path
    return paths


def run_finalize_language(
    config: PipelineConfig,
    *,
    lang: str,
    date: str | None,
    tools_dir: Path,
    work_dir: Path,
    artifacts_dir: Path,
    dry_run_release: bool = False,
) -> int:
    """各テーブル変換の成果物を統合し、グラフ生成と GitHub Release 公開を実行する。"""
    if lang not in config.languages:
        raise ValueError(f"Unknown language {lang!r}; available: {', '.join(config.languages)}")

    language_config = config.languages[lang]
    tool_binaries = _require_finalize_tools(tools_dir)
    resolution = resolve_latest_dump(language_config.wiki, config.defaults.tables, date=date)
    tag = f"{lang}-{resolution.date}"

    lang_work_dir = work_dir / lang
    upload_dir = lang_work_dir / "upload"
    upload_dir.mkdir(parents=True, exist_ok=True)

    expected_sha1 = {table: info.sha1 for table, info in resolution.files.items()}
    table_rows, uploaded_assets = _load_stage_metrics(
        artifacts_dir, lang, config.defaults.tables, expected_sha1
    )

    ns0_databases: dict[str, Path] = {}
    try:
        with stage_group(f"[{lang}] Decompressing ns0 staging databases", work_dir=lang_work_dir):
            for table in sorted(STAGED_TABLES):
                compressed_path = artifacts_dir / f"ns0-{lang}-{table}.sqlite.zst"
                if not compressed_path.is_file():
                    raise FileNotFoundError(
                        f"Missing required ns0 archive for {lang}/{table}: {compressed_path}"
                    )
                decompressed_path = lang_work_dir / f"{lang}-{table}-ns0.sqlite"
                decompressed_path.unlink(missing_ok=True)
                decompress_zst_parts([compressed_path], decompressed_path)
                compressed_path.unlink(missing_ok=True)
                ns0_databases[table] = decompressed_path

        graph_result = build_and_upload_graph_artifacts(
            config,
            lang=lang,
            tag=tag,
            staging_source=ns0_databases,
            lang_work_dir=lang_work_dir,
            upload_dir=upload_dir,
            sql2bin_binary=tool_binaries["sql2bin"],
            title_list_binary=tool_binaries["title_list"],
            dry_run_release=dry_run_release,
        )
    finally:
        for decompressed_path in ns0_databases.values():
            decompressed_path.unlink(missing_ok=True)

    all_assets = sorted(
        [*uploaded_assets, *graph_result.uploaded_assets],
        key=lambda item: item[0],
    )
    notes = format_release_notes(
        lang=lang,
        resolution=resolution,
        table_rows=table_rows,
        parse_counts=graph_result.parse_counts,
        parse_seconds=graph_result.parse_seconds,
        sql2bin_seconds=graph_result.sql2bin_seconds,
        title_list_seconds=graph_result.title_list_seconds,
        uploaded_assets=all_assets,
    )
    if dry_run_release:
        print(notes)
    else:
        publish_release(config.defaults.repo, tag, tag, notes)
        log_progress(f"Published release {config.defaults.repo}@{tag}", work_dir=lang_work_dir)
    return 0

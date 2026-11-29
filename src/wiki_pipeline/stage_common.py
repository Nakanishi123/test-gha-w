"""ステージ分割ジョブと単一言語ランナーで共有する圧縮・アップロード・グラフ構築ヘルパー。"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from wiki_pipeline.archive import compress_and_split_zst, compress_dir_tar_zst
from wiki_pipeline.config import PipelineConfig
from wiki_pipeline.github_release import upload_assets
from wiki_pipeline.parse import finalize_parsed_db
from wiki_pipeline.progress import stage_group

UploadFunction = Callable[[str, str, list[Path]], None]
TimedCommandRunner = Callable[..., float]


@dataclass(frozen=True)
class GraphBuildResult:
    """`finalize_parsed_db`・`sql2bin`・`title_list` の実行結果と公開アセット一覧。"""

    parse_counts: dict[str, int]
    parse_seconds: float
    sql2bin_seconds: float
    title_list_seconds: float
    uploaded_assets: list[tuple[str, int]]


def run_timed_command(*command: str) -> float:
    """外部コマンドを実行し、経過秒数を返す。"""
    start_time = time.monotonic()
    subprocess.run(list(command), check=True)
    return time.monotonic() - start_time


def record_upload_and_delete(
    files: list[Path],
    *,
    repo: str,
    tag: str,
    dry_run_release: bool,
    upload_function: UploadFunction | None = None,
) -> list[tuple[str, int]]:
    """ファイル一覧のサイズを記録して GitHub Release へ公開し、ローカルファイルを削除する。"""
    recorded = [(file_path.name, file_path.stat().st_size) for file_path in files]
    if not dry_run_release:
        (upload_function or upload_assets)(repo, tag, files)
    for file_path in files:
        file_path.unlink(missing_ok=True)
    return recorded


def compress_upload_and_delete(
    source_path: Path,
    upload_dir: Path,
    base_name: str,
    *,
    repo: str,
    tag: str,
    zstd_level: int,
    split_bytes: int,
    dry_run_release: bool,
    remove_source: bool = False,
    upload_function: UploadFunction | None = None,
) -> list[tuple[str, int]]:
    """`source_path` を zstd 分割圧縮してアップロードし、一時ファイルを削除する。"""
    parts = compress_and_split_zst(
        source_path,
        upload_dir,
        base_name,
        level=zstd_level,
        split_bytes=split_bytes,
    )
    recorded = record_upload_and_delete(
        parts,
        repo=repo,
        tag=tag,
        dry_run_release=dry_run_release,
        upload_function=upload_function,
    )
    if remove_source:
        source_path.unlink(missing_ok=True)
    return recorded


def build_and_upload_graph_artifacts(
    config: PipelineConfig,
    *,
    lang: str,
    tag: str,
    staging_source: Path | Mapping[str, Path],
    lang_work_dir: Path,
    upload_dir: Path,
    sql2bin_binary: Path,
    title_list_binary: Path,
    dry_run_release: bool,
    timed_runner: TimedCommandRunner | None = None,
    upload_function: UploadFunction | None = None,
) -> GraphBuildResult:
    """`parsed.sqlite`・`graph.vcs.bin`・`title_list.tar.zst` を生成しアップロードする。"""
    execute_timed = timed_runner or run_timed_command
    uploaded_assets: list[tuple[str, int]] = []
    parsed_sqlite = lang_work_dir / f"{lang}-parsed.sqlite"

    with stage_group(f"[{lang}] Finalizing {parsed_sqlite.name}", work_dir=lang_work_dir):
        parse_start_time = time.monotonic()
        parse_counts = finalize_parsed_db(staging_source, parsed_sqlite)
        parse_seconds = time.monotonic() - parse_start_time
        if isinstance(staging_source, Mapping):
            for staging_file in staging_source.values():
                Path(staging_file).unlink(missing_ok=True)

    graph_binary_path = lang_work_dir / f"{lang}-graph.vcs.bin"
    graph_binary_path.unlink(missing_ok=True)
    with stage_group(
        f"[{lang}] Running sql2bin -> {graph_binary_path.name}", work_dir=lang_work_dir
    ):
        sql2bin_seconds = execute_timed(
            str(sql2bin_binary),
            "--db-path",
            str(parsed_sqlite),
            "--output",
            str(graph_binary_path),
        )
        uploaded_assets.extend(
            compress_upload_and_delete(
                parsed_sqlite,
                upload_dir,
                f"{lang}-parsed.sqlite",
                repo=config.defaults.repo,
                tag=tag,
                zstd_level=config.defaults.zstd_level,
                split_bytes=config.defaults.split_bytes,
                dry_run_release=dry_run_release,
                remove_source=True,
                upload_function=upload_function,
            )
        )

    title_dir = lang_work_dir / "title_list"
    shutil.rmtree(title_dir, ignore_errors=True)
    title_dir.mkdir(parents=True, exist_ok=True)
    with stage_group(f"[{lang}] Running title_list", work_dir=lang_work_dir):
        title_list_seconds = execute_timed(
            str(title_list_binary),
            "--vcs-bin",
            str(graph_binary_path),
            "--output-folder",
            str(title_dir),
            "--file-num",
            str(config.defaults.title_list_files),
        )
        uploaded_assets.extend(
            compress_upload_and_delete(
                graph_binary_path,
                upload_dir,
                f"{lang}-graph.vcs.bin",
                repo=config.defaults.repo,
                tag=tag,
                zstd_level=config.defaults.zstd_level,
                split_bytes=config.defaults.split_bytes,
                dry_run_release=dry_run_release,
                remove_source=True,
                upload_function=upload_function,
            )
        )
        title_tar_zst = upload_dir / f"{lang}-title_list.tar.zst"
        compress_dir_tar_zst(title_dir, title_tar_zst, level=config.defaults.zstd_level)
        uploaded_assets.extend(
            record_upload_and_delete(
                [title_tar_zst],
                repo=config.defaults.repo,
                tag=tag,
                dry_run_release=dry_run_release,
                upload_function=upload_function,
            )
        )
        shutil.rmtree(title_dir, ignore_errors=True)

    return GraphBuildResult(
        parse_counts=parse_counts,
        parse_seconds=parse_seconds,
        sql2bin_seconds=sql2bin_seconds,
        title_list_seconds=title_list_seconds,
        uploaded_assets=uploaded_assets,
    )

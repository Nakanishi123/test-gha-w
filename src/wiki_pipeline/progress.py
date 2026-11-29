"""非バッファ標準出力設定およびタイムスタンプ付き進捗ログ出力ヘルパー。"""

from __future__ import annotations

import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


def configure_unbuffered_output() -> None:
    """非 TTY 環境でも即座に表示されるよう標準出力・標準エラーを行バッファリングへ設定する。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)


def _existing_ancestor(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def log_progress(message: str, *, work_dir: Path | None = None) -> None:
    """UTC タイムスタンプと任意で空きディスク容量を付与して進捗メッセージを出力する。"""
    timestamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    disk_suffix = ""
    if work_dir is not None:
        free_bytes = shutil.disk_usage(_existing_ancestor(work_dir)).free
        free_gib = free_bytes / (1024**3)
        disk_suffix = f" [disk_free: {free_gib:.1f} GiB]"
    print(f"[{timestamp}] {message}{disk_suffix}", flush=True)


def log_transfer_progress(
    label: str,
    transferred_bytes: int,
    total_bytes: int | None,
    elapsed_seconds: float,
) -> None:
    """転送済み容量（MiB）・全体容量・速度（MiB/s）を整形して進捗ログを出力する。"""
    transferred_mib = transferred_bytes / (1024 * 1024)
    rate = transferred_mib / elapsed_seconds if elapsed_seconds > 0 else 0.0
    if total_bytes is not None and total_bytes > 0:
        total_mib = total_bytes / (1024 * 1024)
        percent = min(100.0, (transferred_bytes / total_bytes) * 100.0)
        total_part = f" / {total_mib:.1f} MiB ({percent:.1f}%)"
    else:
        total_part = ""
    log_progress(f"{label}: {transferred_mib:.1f} MiB{total_part} ({rate:.1f} MiB/s)")


@contextmanager
def stage_group(title: str, *, work_dir: Path) -> Iterator[None]:
    """GitHub Actions の折りたたみグループと開始・終了ログを出力する。"""
    print(f"::group::{title}", flush=True)
    log_progress(f"Starting {title}", work_dir=work_dir)
    try:
        yield
    finally:
        log_progress(f"Finished {title}", work_dir=work_dir)
        print("::endgroup::", flush=True)

"""`gh` CLI を用いた GitHub Releases 管理（ドラフト作成、順次アップロード、ツール取得）。"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

DEFAULT_TOOL_BINARIES = ("dump2sqlite", "sql2bin", "title_list")


def _run_gh(
    command_args: list[str],
    *,
    retries: int = 3,
    base_delay: float = 2.0,
    sleep_function: Callable[[float], None] = time.sleep,
) -> subprocess.CompletedProcess[str]:
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        result = subprocess.run(
            ["gh", *command_args],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return result
        last_error = RuntimeError(
            f"gh {' '.join(command_args)} failed (exit {result.returncode}): "
            f"{result.stderr.strip()}"
        )
        if attempt >= retries:
            raise last_error
        sleep_function(base_delay * (2**attempt))
    raise RuntimeError(f"gh {' '.join(command_args)} failed") from last_error


def list_release_tags(repo: str, *, include_drafts: bool = False) -> set[str]:
    """`repo` に存在するリリースタグ名一覧を返す（既定ではドラフトを除外する）。"""
    result = _run_gh(
        [
            "release",
            "list",
            "--repo",
            repo,
            "--limit",
            "1000",
            "--json",
            "tagName,isDraft",
        ]
    )
    items = json.loads(result.stdout or "[]")
    tags: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        tag = item.get("tagName")
        is_draft = bool(item.get("isDraft", False))
        if isinstance(tag, str) and (include_drafts or not is_draft):
            tags.add(tag)
    return tags


def ensure_draft_release(repo: str, tag: str, title: str, notes: str) -> None:
    """`tag` 用のドラフトリリースを作成する（既に存在する場合は更新する）。"""
    view_result = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "tagName"],
        text=True,
        capture_output=True,
        check=False,
    )
    subcommand = "edit" if view_result.returncode == 0 else "create"
    _run_gh(
        [
            "release",
            subcommand,
            tag,
            "--repo",
            repo,
            "--title",
            title,
            "--notes",
            notes,
            "--draft",
        ]
    )


def upload_assets(repo: str, tag: str, files: list[Path]) -> None:
    """アセットファイル群を `--clobber` 付きで GitHub Release `tag` へアップロードする。"""
    if not files:
        return
    file_args = [str(file_path) for file_path in files]
    _run_gh(
        ["release", "upload", tag, *file_args, "--repo", repo, "--clobber"],
        retries=4,
    )


def publish_release(repo: str, tag: str, title: str, notes: str) -> None:
    """リリースノートを更新し、`tag` を公開状態（`--draft=false`）にする。"""
    _run_gh(
        [
            "release",
            "edit",
            tag,
            "--repo",
            repo,
            "--title",
            title,
            "--notes",
            notes,
            "--draft=false",
        ]
    )


def download_tools(
    repo: str,
    tools_tag: str,
    output_dir: Path,
    *,
    binaries: tuple[str, ...] = DEFAULT_TOOL_BINARIES,
) -> Path:
    """`tools_tag` から Rust CLI バイナリを取得し、`output_dir` へ保存して実行権限を付与する。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    if all((output_dir / name).is_file() for name in binaries):
        for name in binaries:
            (output_dir / name).chmod(0o755)
        return output_dir

    command_args = [
        "release",
        "download",
        tools_tag,
        "--repo",
        repo,
        "--dir",
        str(output_dir),
        "--clobber",
    ]
    for name in binaries:
        command_args.extend(["--pattern", name])
    _run_gh(command_args)

    for name in binaries:
        binary_path = output_dir / name
        if not binary_path.is_file():
            raise FileNotFoundError(
                f"Expected binary {name!r} in release {repo}@{tools_tag}, not found in {output_dir}"
            )
        binary_path.chmod(0o755)
    return output_dir


def require_tool_binaries(tools_dir: Path) -> dict[str, Path]:
    """`tools_dir` 配下に必須 Rust ツールバイナリがすべて存在することを検証してパス辞書を返す。"""
    paths = {name: tools_dir / name for name in DEFAULT_TOOL_BINARIES}
    for name, tool_path in paths.items():
        if not tool_path.is_file():
            raise FileNotFoundError(f"Required tool binary {name!r} not found at {tool_path}")
    return paths

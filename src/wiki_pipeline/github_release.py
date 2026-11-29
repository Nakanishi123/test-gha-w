"""`gh` CLI を用いた GitHub Releases 管理（ドラフト作成、順次アップロード、ツール取得）。"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from pathlib import Path

DEFAULT_TOOL_BINARIES = ("dump2sqlite", "tsv2sqlite", "sql2bin", "title_list")
REQUIRED_TOOL_BINARIES = ("dump2sqlite", "sql2bin", "title_list")


def _run_gh(
    command_arguments: list[str],
    *,
    retries: int = 3,
    base_delay: float = 2.0,
    sleep_function: Callable[[float], None] = time.sleep,
) -> subprocess.CompletedProcess[str]:
    if retries < 0:
        raise ValueError("retries must be non-negative")
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        result = subprocess.run(
            ["gh", *command_arguments],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return result
        last_error = RuntimeError(
            f"gh {' '.join(command_arguments)} failed (exit {result.returncode}): "
            f"{result.stderr.strip()}"
        )
        if attempt < retries:
            sleep_function(base_delay * (2**attempt))
    raise RuntimeError(
        f"gh {' '.join(command_arguments)} failed after {retries + 1} attempts"
    ) from last_error


def list_release_tags(repo: str, *, include_drafts: bool = False) -> set[str]:
    """`repo` に存在するリリースタグ名一覧を全ページ取得して返す（既定ではドラフトを除外する）。"""
    jq_filter = (
        '.[] | select(.tag_name != null and .tag_name != "") | .tag_name'
        if include_drafts
        else '.[] | select(.draft == false and .tag_name != null and .tag_name != "") | .tag_name'
    )
    result = _run_gh(
        [
            "api",
            "--paginate",
            f"repos/{repo}/releases?per_page=100",
            "--jq",
            jq_filter,
        ]
    )
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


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
    """`tools_dir` 配下の必須 Rust ツールバイナリを検証し、存在するツールパス辞書を返す。"""
    paths: dict[str, Path] = {}
    for name in REQUIRED_TOOL_BINARIES:
        tool_path = tools_dir / name
        if not tool_path.is_file():
            raise FileNotFoundError(f"Required tool binary {name!r} not found at {tool_path}")
        paths[name] = tool_path
    tsv2sqlite_path = tools_dir / "tsv2sqlite"
    if tsv2sqlite_path.is_file():
        paths["tsv2sqlite"] = tsv2sqlite_path
    return paths

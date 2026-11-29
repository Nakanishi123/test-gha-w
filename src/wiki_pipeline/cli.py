"""`wiki-pipeline` CLI エントリポイント（計画生成、ツール取得、言語別パイプライン実行）。"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

from wiki_pipeline.config import PipelineConfig, load_config
from wiki_pipeline.github_release import download_tools, list_release_tags
from wiki_pipeline.progress import configure_unbuffered_output
from wiki_pipeline.runner import MysqlConnectionOptions, run_language_pipeline
from wiki_pipeline.wikimedia import resolve_latest_dump


def _parse_bool_flag(raw_value: str) -> bool:
    """CLI 引数の真偽値文字列を `bool` へ変換する。"""
    normalized = raw_value.strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"", "false", "0", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"Invalid boolean value: {raw_value!r}")


def _write_github_outputs(output_path: Path, outputs: dict[str, str]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("a", encoding="utf-8") as output_file:
        for key, value in outputs.items():
            output_file.write(f"{key}={value}\n")


def command_plan(arguments: argparse.Namespace) -> int:
    """処理対象となる言語・ダンプ日付の GitHub Actions マトリックスを生成する。"""
    config: PipelineConfig = load_config(arguments.config)
    selected = config.selected_languages(arguments.langs)
    existing_tags = set() if arguments.force else list_release_tags(config.defaults.repo)

    targets: list[dict[str, str]] = []
    for language_config in selected:
        resolution = resolve_latest_dump(
            language_config.wiki,
            config.defaults.tables,
            date=arguments.date,
        )
        tag = f"{language_config.lang}-{resolution.date}"
        if arguments.force or tag not in existing_tags:
            targets.append(
                {
                    "lang": language_config.lang,
                    "wiki": language_config.wiki,
                    "date": resolution.date,
                }
            )

    matrix_json = json.dumps(targets, separators=(",", ":"))
    has_targets = "true" if targets else "false"
    print(matrix_json)

    if arguments.github_output:
        _write_github_outputs(
            arguments.github_output,
            {"matrix": matrix_json, "has_targets": has_targets},
        )
    return 0


def command_fetch_tools(arguments: argparse.Namespace) -> int:
    """`tools-latest` リリースからビルド済み Rust ツール群を取得する。"""
    config: PipelineConfig = load_config(arguments.config)
    repo = arguments.repo or config.defaults.repo
    tools_tag = arguments.tools_tag or config.defaults.tools_tag
    output_dir = download_tools(repo, tools_tag, arguments.out_dir)
    print(f"Tools ready in {output_dir}")
    return 0


def command_run_lang(arguments: argparse.Namespace) -> int:
    """指定された単一言語のパイプラインを実行する。"""
    config: PipelineConfig = load_config(arguments.config)
    mysql_options = MysqlConnectionOptions(
        host=arguments.mysql_host,
        port=arguments.mysql_port,
        user=arguments.mysql_user,
        password=arguments.mysql_password,
        database=arguments.mysql_database,
        backend=arguments.mysql_backend,
    )
    return run_language_pipeline(
        config,
        lang=arguments.lang,
        date=arguments.date,
        tools_dir=arguments.tools_dir,
        work_dir=arguments.work_dir,
        skip_mysql=arguments.skip_mysql,
        dry_run_release=arguments.dry_run_release,
        mysql_options=mysql_options,
    )


def build_parser() -> argparse.ArgumentParser:
    """サブコマンド付きの CLI 引数パーサを構築する。"""
    parser = argparse.ArgumentParser(
        prog="wiki-pipeline",
        description="Automated Wikimedia dump processing and GitHub Release pipeline",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    plan_parser = subparsers.add_parser("plan", help="Resolve pending language/date targets")
    plan_parser.add_argument("--config", type=Path, default=Path("languages.toml"))
    plan_parser.add_argument("--langs", default="all")
    plan_parser.add_argument("--date", default=None)
    plan_parser.add_argument(
        "--force",
        nargs="?",
        const=True,
        default=False,
        type=_parse_bool_flag,
    )
    plan_parser.add_argument("--github-output", type=Path, default=None)
    plan_parser.set_defaults(func=command_plan)

    tools_parser = subparsers.add_parser(
        "fetch-tools", help="Download prebuilt Rust binaries from tools release"
    )
    tools_parser.add_argument("--config", type=Path, default=Path("languages.toml"))
    tools_parser.add_argument("--repo", default=None)
    tools_parser.add_argument("--tools-tag", default=None)
    tools_parser.add_argument("--out-dir", type=Path, required=True)
    tools_parser.set_defaults(func=command_fetch_tools)

    run_parser = subparsers.add_parser(
        "run-lang", help="Run full pipeline for a single Wikipedia language"
    )
    run_parser.add_argument("--config", type=Path, default=Path("languages.toml"))
    run_parser.add_argument("--lang", required=True)
    run_parser.add_argument("--date", default=None)
    run_parser.add_argument("--tools-dir", type=Path, required=True)
    run_parser.add_argument("--work-dir", type=Path, required=True)
    run_parser.add_argument("--skip-mysql", action="store_true")
    run_parser.add_argument("--dry-run-release", action="store_true")
    run_parser.add_argument("--mysql-host", default="127.0.0.1")
    run_parser.add_argument("--mysql-port", type=int, default=3306)
    run_parser.add_argument("--mysql-user", default="root")
    run_parser.add_argument("--mysql-password", default="root")
    run_parser.add_argument("--mysql-database", default="wikidb")
    run_parser.add_argument(
        "--mysql-backend",
        choices=("auto", "tsv2sqlite", "mysql-tsv"),
        default="auto",
    )
    run_parser.set_defaults(func=command_run_lang)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """`wiki-pipeline` コマンドのメインエントリポイント。"""
    configure_unbuffered_output()
    parser = build_parser()
    arguments = parser.parse_args(argv)
    return int(arguments.func(arguments))


if __name__ == "__main__":
    raise SystemExit(main())

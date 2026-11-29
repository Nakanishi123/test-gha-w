"""`wiki-pipeline` CLI エントリポイント（計画生成、ツール取得、並列変換、最終化、単一言語実行）。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from wiki_pipeline.config import PipelineConfig, load_config
from wiki_pipeline.github_release import download_tools
from wiki_pipeline.progress import configure_unbuffered_output
from wiki_pipeline.runner import MysqlConnectionOptions, run_language_pipeline
from wiki_pipeline.stage_convert import run_convert_table
from wiki_pipeline.stage_finalize import run_finalize_language
from wiki_pipeline.stage_plan import run_plan


def _parse_bool_flag(raw_value: str) -> bool:
    """CLI 引数の真偽値文字列を `bool` へ変換する。"""
    normalized = raw_value.strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"", "false", "0", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"Invalid boolean value: {raw_value!r}")


def _mysql_options_from_args(arguments: argparse.Namespace) -> MysqlConnectionOptions:
    return MysqlConnectionOptions(
        host=arguments.mysql_host,
        port=arguments.mysql_port,
        user=arguments.mysql_user,
        password=arguments.mysql_password,
        database=arguments.mysql_database,
        backend=arguments.mysql_backend,
    )


def _add_mysql_arguments(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--mysql-host", default="127.0.0.1")
    subparser.add_argument("--mysql-port", type=int, default=3306)
    subparser.add_argument("--mysql-user", default="root")
    subparser.add_argument("--mysql-password", default="root")
    subparser.add_argument("--mysql-database", default="wikidb")
    subparser.add_argument(
        "--mysql-backend",
        choices=("auto", "tsv2sqlite", "mysql-tsv"),
        default="auto",
    )


def command_plan(arguments: argparse.Namespace) -> int:
    """処理対象となる言語・テーブル×エンジン別の GitHub Actions マトリックスを生成する。"""
    config: PipelineConfig = load_config(arguments.config)
    return run_plan(
        config,
        langs=arguments.langs,
        date=arguments.date,
        force=arguments.force,
        github_output=arguments.github_output,
        dry_run_release=arguments.dry_run_release,
    )


def command_fetch_tools(arguments: argparse.Namespace) -> int:
    """`tools-latest` リリースからビルド済み Rust ツール群を取得する。"""
    config: PipelineConfig = load_config(arguments.config)
    repo = arguments.repo or config.defaults.repo
    tools_tag = arguments.tools_tag or config.defaults.tools_tag
    output_dir = download_tools(repo, tools_tag, arguments.out_dir)
    print(f"Tools ready in {output_dir}")
    return 0


def command_convert_table(arguments: argparse.Namespace) -> int:
    """単一 `(lang, table, engine)` の変換ジョブを実行する。"""
    config: PipelineConfig = load_config(arguments.config)
    return run_convert_table(
        config,
        lang=arguments.lang,
        date=arguments.date,
        table=arguments.table,
        engine=arguments.engine,
        tools_dir=arguments.tools_dir,
        work_dir=arguments.work_dir,
        artifacts_dir=arguments.artifacts_dir,
        dry_run_release=arguments.dry_run_release,
        mysql_options=_mysql_options_from_args(arguments),
    )


def command_finalize_lang(arguments: argparse.Namespace) -> int:
    """単一言語の変換済み成果物を統合し、グラフ生成と Release 公開を実行する。"""
    config: PipelineConfig = load_config(arguments.config)
    return run_finalize_language(
        config,
        lang=arguments.lang,
        date=arguments.date,
        tools_dir=arguments.tools_dir,
        work_dir=arguments.work_dir,
        artifacts_dir=arguments.artifacts_dir,
        dry_run_release=arguments.dry_run_release,
    )


def command_run_lang(arguments: argparse.Namespace) -> int:
    """指定された単一言語の全パイプラインをローカル/単一ジョブで実行する。"""
    config: PipelineConfig = load_config(arguments.config)
    return run_language_pipeline(
        config,
        lang=arguments.lang,
        date=arguments.date,
        tools_dir=arguments.tools_dir,
        work_dir=arguments.work_dir,
        skip_mysql=arguments.skip_mysql,
        dry_run_release=arguments.dry_run_release,
        mysql_options=_mysql_options_from_args(arguments),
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
    plan_parser.add_argument("--force", nargs="?", const=True, default=False, type=_parse_bool_flag)
    plan_parser.add_argument("--github-output", type=Path, default=None)
    plan_parser.add_argument("--dry-run-release", action="store_true")
    plan_parser.set_defaults(func=command_plan)

    tools_parser = subparsers.add_parser(
        "fetch-tools", help="Download prebuilt Rust binaries from tools release"
    )
    tools_parser.add_argument("--config", type=Path, default=Path("languages.toml"))
    tools_parser.add_argument("--repo", default=None)
    tools_parser.add_argument("--tools-tag", default=None)
    tools_parser.add_argument("--out-dir", type=Path, required=True)
    tools_parser.set_defaults(func=command_fetch_tools)

    convert_parser = subparsers.add_parser(
        "convert-table", help="Convert one table for one language using mysql or rust"
    )
    convert_parser.add_argument("--config", type=Path, default=Path("languages.toml"))
    convert_parser.add_argument("--lang", required=True)
    convert_parser.add_argument("--date", default=None)
    convert_parser.add_argument("--table", required=True)
    convert_parser.add_argument("--engine", choices=("mysql", "rust"), required=True)
    convert_parser.add_argument("--tools-dir", type=Path, required=True)
    convert_parser.add_argument("--work-dir", type=Path, required=True)
    convert_parser.add_argument("--artifacts-dir", type=Path, default=Path("./job-artifacts"))
    convert_parser.add_argument("--dry-run-release", action="store_true")
    _add_mysql_arguments(convert_parser)
    convert_parser.set_defaults(func=command_convert_table)

    finalize_parser = subparsers.add_parser(
        "finalize-lang", help="Finalize graph artifacts and publish release for one language"
    )
    finalize_parser.add_argument("--config", type=Path, default=Path("languages.toml"))
    finalize_parser.add_argument("--lang", required=True)
    finalize_parser.add_argument("--date", default=None)
    finalize_parser.add_argument("--tools-dir", type=Path, required=True)
    finalize_parser.add_argument("--work-dir", type=Path, required=True)
    finalize_parser.add_argument("--artifacts-dir", type=Path, default=Path("./all-artifacts"))
    finalize_parser.add_argument("--dry-run-release", action="store_true")
    finalize_parser.set_defaults(func=command_finalize_lang)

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
    _add_mysql_arguments(run_parser)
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

"""`wiki-pipeline plan` 向けの対象言語・変換マトリックス生成とドラフトリリース準備。"""

from __future__ import annotations

import json
from pathlib import Path

from wiki_pipeline.config import PipelineConfig
from wiki_pipeline.github_release import ensure_draft_release, list_release_tags
from wiki_pipeline.wikimedia import resolve_latest_dump


def write_github_outputs(output_path: Path, outputs: dict[str, str]) -> None:
    """GitHub Actions の `GITHUB_OUTPUT` ファイルへキーと値を追記する。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("a", encoding="utf-8") as output_file:
        for key, value in outputs.items():
            output_file.write(f"{key}={value}\n")


def run_plan(
    config: PipelineConfig,
    *,
    langs: str,
    date: str | None,
    force: bool,
    github_output: Path | None,
    dry_run_release: bool = False,
) -> int:
    """未処理言語を解決してドラフトリリースを作成し、並列ジョブ用マトリックスを出力する。"""
    selected = config.selected_languages(langs)
    existing_tags = set() if force else list_release_tags(config.defaults.repo)

    lang_targets: list[dict[str, str]] = []
    for language_config in selected:
        resolution = resolve_latest_dump(
            language_config.wiki,
            config.defaults.tables,
            date=date,
        )
        tag = f"{language_config.lang}-{resolution.date}"
        if force or tag not in existing_tags:
            if not dry_run_release:
                # 並列ジョブの同時アップロード競合を防ぐため、事前にドラフトを作成する。
                ensure_draft_release(
                    config.defaults.repo,
                    tag,
                    tag,
                    f"In progress: building {language_config.lang} dump {resolution.date}",
                )
            lang_targets.append(
                {
                    "lang": language_config.lang,
                    "wiki": language_config.wiki,
                    "date": resolution.date,
                }
            )

    convert_targets = [
        {
            "lang": target["lang"],
            "wiki": target["wiki"],
            "date": target["date"],
            "table": table,
            "engine": engine,
        }
        for target in lang_targets
        for table in config.defaults.tables
        for engine in ("mysql", "rust")
    ]
    lang_matrix_json = json.dumps(lang_targets, separators=(",", ":"))
    convert_matrix_json = json.dumps(convert_targets, separators=(",", ":"))
    has_targets = "true" if lang_targets else "false"
    print(lang_matrix_json)

    if github_output:
        write_github_outputs(
            github_output,
            {
                "has_targets": has_targets,
                "lang_matrix": lang_matrix_json,
                "convert_matrix": convert_matrix_json,
                "matrix": lang_matrix_json,
            },
        )
    return 0

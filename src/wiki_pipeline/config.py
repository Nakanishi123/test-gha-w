"""`languages.toml` の読み込みおよび設定バリデーション。"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

MAX_SPLIT_BYTES = 2_000_000_000


@dataclass(frozen=True)
class DefaultsConfig:
    """`[defaults]` セクションから読み込む全体共通設定。"""

    repo: str
    tools_tag: str
    tables: list[str]
    zstd_level: int = 3
    split_bytes: int = 1_500_000_000
    title_list_files: int = 2999


@dataclass(frozen=True)
class LanguageConfig:
    """単一の Wikipedia 言語版に対する設定。"""

    lang: str
    wiki: str
    enabled: bool = True


@dataclass(frozen=True)
class PipelineConfig:
    """検証済みのパイプライン全体設定。"""

    defaults: DefaultsConfig
    languages: dict[str, LanguageConfig]

    def selected_languages(
        self,
        languages_arg: str = "all",
        *,
        include_disabled: bool = False,
    ) -> list[LanguageConfig]:
        """`languages_arg` に一致する `LanguageConfig` 一覧を定義順で返す。"""
        normalized = languages_arg.strip()
        if not normalized or normalized.lower() == "all":
            return [
                language_config
                for language_config in self.languages.values()
                if include_disabled or language_config.enabled
            ]

        selected: list[LanguageConfig] = []
        seen_codes: set[str] = set()
        for raw_code in normalized.split(","):
            language_code = raw_code.strip()
            if not language_code:
                continue
            if language_code not in self.languages:
                available = ", ".join(self.languages.keys())
                raise ValueError(f"Unknown language code {language_code!r}; available: {available}")
            if language_code in seen_codes:
                continue
            seen_codes.add(language_code)
            language_config = self.languages[language_code]
            if include_disabled or language_config.enabled:
                selected.append(language_config)
        return selected


def _require_non_empty_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _require_positive_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field_name} must be a positive integer")
    return value


def load_config(path: Path | str = Path("languages.toml")) -> PipelineConfig:
    """TOML ファイルからパイプライン設定を読み込み検証する。"""
    config_path = Path(path)
    with config_path.open("rb") as config_file:
        raw_config = tomllib.load(config_file)

    raw_defaults = raw_config.get("defaults")
    if not isinstance(raw_defaults, dict):
        raise ValueError("[defaults] table is required in languages.toml")

    repo = _require_non_empty_str(raw_defaults.get("repo"), "defaults.repo")
    tools_tag = _require_non_empty_str(
        raw_defaults.get("tools_tag", "tools-latest"), "defaults.tools_tag"
    )
    raw_tables = raw_defaults.get("tables")
    if (
        not isinstance(raw_tables, list)
        or not raw_tables
        or not all(isinstance(table_name, str) and table_name.strip() for table_name in raw_tables)
    ):
        raise ValueError("defaults.tables must be a non-empty list of table names")
    tables = [table_name.strip() for table_name in raw_tables]

    zstd_level = _require_positive_int(raw_defaults.get("zstd_level", 3), "defaults.zstd_level")
    if zstd_level > 22:
        raise ValueError("defaults.zstd_level must be between 1 and 22")

    # GitHub Releases の 2 GiB (2,147,483,648 バイト) 上限に対して十分な余裕を持たせる。
    split_bytes = _require_positive_int(
        raw_defaults.get("split_bytes", 1_500_000_000), "defaults.split_bytes"
    )
    if split_bytes > MAX_SPLIT_BYTES:
        raise ValueError(f"defaults.split_bytes must be at most {MAX_SPLIT_BYTES}")
    title_list_files = _require_positive_int(
        raw_defaults.get("title_list_files", 2999), "defaults.title_list_files"
    )

    defaults = DefaultsConfig(
        repo=repo,
        tools_tag=tools_tag,
        tables=tables,
        zstd_level=zstd_level,
        split_bytes=split_bytes,
        title_list_files=title_list_files,
    )

    raw_languages = raw_config.get("languages")
    if not isinstance(raw_languages, dict) or not raw_languages:
        raise ValueError("[languages] table must define at least one language")

    languages: dict[str, LanguageConfig] = {}
    for raw_language_code, entry in raw_languages.items():
        language_code = _require_non_empty_str(raw_language_code, "languages.<key>")
        if not isinstance(entry, dict):
            raise ValueError(f"languages.{language_code} must be a table")
        wiki = _require_non_empty_str(entry.get("wiki"), f"languages.{language_code}.wiki")
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"languages.{language_code}.enabled must be a boolean")
        languages[language_code] = LanguageConfig(lang=language_code, wiki=wiki, enabled=enabled)

    return PipelineConfig(defaults=defaults, languages=languages)

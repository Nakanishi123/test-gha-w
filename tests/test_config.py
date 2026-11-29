"""`wiki_pipeline.config` のユニットテスト。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from wiki_pipeline.config import load_config

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_LANGUAGES = [
    "en",
    "de",
    "fr",
    "sv",
    "nl",
    "es",
    "ru",
    "it",
    "pl",
    "zh",
    "ja",
    "uk",
    "ar",
    "vi",
    "pt",
    "fa",
]


class TestConfig(unittest.TestCase):
    def test_loads_repo_languages_toml_with_all_16_languages(self) -> None:
        config = load_config(REPO_ROOT / "languages.toml")

        self.assertEqual(config.defaults.repo, "Nakanishi123/test-gha-w")
        self.assertEqual(config.defaults.tools_tag, "tools-latest")
        self.assertEqual(
            config.defaults.tables,
            ["page", "redirect", "pagelinks", "linktarget", "categorylinks"],
        )
        self.assertEqual(config.defaults.zstd_level, 3)
        self.assertEqual(config.defaults.split_bytes, 1_900_000_000)
        self.assertEqual(config.defaults.title_list_files, 2999)

        self.assertEqual(list(config.languages.keys()), EXPECTED_LANGUAGES)
        for language_code in EXPECTED_LANGUAGES:
            entry = config.languages[language_code]
            self.assertEqual(entry.lang, language_code)
            self.assertEqual(entry.wiki, f"{language_code}wiki")
            self.assertTrue(entry.enabled)

    def test_selected_languages_subset_and_errors(self) -> None:
        config = load_config(REPO_ROOT / "languages.toml")
        subset = config.selected_languages("ja, fr, ja")
        self.assertEqual([entry.lang for entry in subset], ["ja", "fr"])

        with self.assertRaises(ValueError):
            config.selected_languages("xx")

    def test_disabled_language_skipped_unless_included(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            toml_path = Path(temp_dir) / "languages.toml"
            toml_path.write_text(
                """
[defaults]
repo = "owner/repo"
tools_tag = "tools-latest"
tables = ["page"]

[languages.ja]
wiki = "jawiki"
enabled = true

[languages.en]
wiki = "enwiki"
enabled = false
""".strip(),
                encoding="utf-8",
            )
            config = load_config(toml_path)
            self.assertEqual([entry.lang for entry in config.selected_languages("all")], ["ja"])
            self.assertEqual(
                [entry.lang for entry in config.selected_languages("all", include_disabled=True)],
                ["ja", "en"],
            )

    def test_split_bytes_enforces_github_release_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            toml_path = Path(temp_dir) / "languages.toml"
            toml_path.write_text(
                """
[defaults]
repo = "owner/repo"
tools_tag = "tools-latest"
tables = ["page"]
split_bytes = 2000000000

[languages.ja]
wiki = "jawiki"
""".strip(),
                encoding="utf-8",
            )
            config = load_config(toml_path)
            self.assertEqual(config.defaults.split_bytes, 2_000_000_000)

            toml_path.write_text(
                """
[defaults]
repo = "owner/repo"
tools_tag = "tools-latest"
tables = ["page"]
split_bytes = 2000000001

[languages.ja]
wiki = "jawiki"
""".strip(),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(toml_path)


if __name__ == "__main__":
    unittest.main()

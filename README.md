# test-gha-w

Wikimedia SQL ダンプ（Wikipedia 16 言語版）を自動取得し、MySQL 9.7 LTS 変換パイプライン（正規成果物）と Rust `dump2sqlite` 直接変換パイプライン（`_fragile` 検証用）の両方で SQLite 化・件数比較を行ったうえで、グラフ SQLite (`parsed.sqlite`)・`WGVC0001` バイナリグラフ (`sql2bin`)・補完用 JSON 群 (`title_list`) を構築して GitHub Releases へ公開する自動パイプラインです。

## 設定 (`languages.toml`)

全体の既定値は `[defaults]` セクションで定義します。

- `repo = "Nakanishi123/test-gha-w"`
- `tools_tag = "tools-latest"`
- `tables = ["page", "redirect", "pagelinks", "linktarget", "categorylinks"]`
- `zstd_level = 3`
- `split_bytes = 1900000000`（GitHub Releases の 2 GiB 上限に対して約 247 MB の余裕を持たせた 1.9 GB 分割上限）
- `title_list_files = 2999`

対象言語（16 言語）:

`en`, `de`, `fr`, `sv`, `nl`, `es`, `ru`, `it`, `pl`, `zh`, `ja`, `uk`, `ar`, `vi`, `pt`, `fa`

各 `[languages.<lang>]` エントリで `wiki = "<lang>wiki"` と `enabled = true` を指定します。

## リリースタグとアセット構成

- **ツールリリース**: `tools-latest`
  - `dump2sqlite`
  - `tsv2sqlite`
  - `sql2bin`
  - `title_list`
- **言語別データリリース**: `{lang}-{YYYYMMDD}`（例: `ja-20261120`, `en-20261120`）
  - 生テーブル（MySQL 変換パイプライン、正規成果物）: `{lang}-{table}.sqlite.zst`（分割時は `.zst.001`, `.zst.002`, ...）
  - 生テーブル（Rust 直接変換パイプライン、`dump2sqlite`）: `{lang}-{table}_fragile.sqlite.zst`（分割時は `.zst.001`, `.zst.002`, ...）
  - 解析済みグラフ SQLite: `{lang}-parsed.sqlite.zst`（または `.zst.001`, ...）
  - `WGVC0001` フラットバイナリグラフ: `{lang}-graph.vcs.bin.zst`（または `.zst.001`, ...）
  - オートコンプリート JSON アーカイブ: `{lang}-title_list.tar.zst`

## ダウンロードしたアセットの展開方法

単一 `.zst` ファイル:

```bash
zstd -d ja-graph.vcs.bin.zst -o ja-graph.vcs.bin
```

分割された `.zst.001`, `.zst.002`, ... ファイル（連結した単一の zstd ストリーム）:

```bash
cat en-pagelinks.sqlite.zst.* | zstd -d -o en-pagelinks.sqlite
```

（Windows 環境では 7-Zip v24 以降、または Git Bash / WSL 上の `zstd` で連結展開できます。）

オートコンプリート JSON アーカイブ（`0.json`, `title_list.json` などを指定ディレクトリ直下へ展開）:

```bash
mkdir -p public/autocomplete
tar -I zstd -xf ja-title_list.tar.zst -C public/autocomplete
```

## `tools-latest` バイナリの更新

`wikipedia-golf` から Linux `x86_64` リリースビルドのバイナリ（`dump2sqlite`, `tsv2sqlite`, `sql2bin`, `title_list`）を作成し、`tools-latest` リリースタグへアップロードします。

```bash
gh release upload tools-latest dump2sqlite tsv2sqlite sql2bin title_list --repo Nakanishi123/test-gha-w --clobber
```

## ローカル開発とテスト

Python 3.14 以上（GitHub Actions は Python 3.15）と `uv` / `just` を利用します。コーディング規約は [AGENTS.md](AGENTS.md) に従います。

```bash
just lint
just format
just test
just check
```

標準ライブラリのみでユニットテストを実行する場合:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

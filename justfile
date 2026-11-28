set dotenv-load := false

# 静的解析（lint とフォーマット検証）を実行する
lint:
    uv run --group ci ruff check .
    uv run --group ci ruff format --check .

# コードを自動フォーマットする
format:
    uv run --group ci ruff format .

# テストスイートを実行する
test:
    uv run --group ci pytest -v

# lint とテストをまとめて実行する
check: lint test

# 未処理の Wikimedia ダンプ対象を解決する
plan langs="all" *extra_args:
    uv run wiki-pipeline plan --config languages.toml --langs {{langs}} {{extra_args}}

# 事前ビルド済み Rust ツール群をダウンロードする
fetch-tools out_dir="./tools":
    uv run --with duckdb wiki-pipeline fetch-tools --config languages.toml --out-dir {{out_dir}}

# 指定した言語のダンプ処理パイプラインを実行する
run-lang lang date="" tools_dir="./tools" work_dir="./work" *extra_args:
    uv run --with duckdb wiki-pipeline run-lang --config languages.toml --lang {{lang}} {{ if date != "" { "--date " + date } else { "" } }} --tools-dir {{tools_dir}} --work-dir {{work_dir}} {{extra_args}}

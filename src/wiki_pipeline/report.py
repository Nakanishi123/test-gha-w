"""GitHub Release 向けの Markdown 比較レポート・検証サマリー生成。"""

from __future__ import annotations

from dataclasses import dataclass

from wiki_pipeline.mysql_exporter import MysqlConversionResult
from wiki_pipeline.rust_converter import RustConversionResult
from wiki_pipeline.wikimedia import DumpResolution


@dataclass(frozen=True)
class TableComparisonRow:
    """MySQL 変換パイプラインと Rust 直接変換パイプライン (`_fragile`) のテーブル別比較結果。"""

    table: str
    sha1: str | None
    rust_result: RustConversionResult | None
    mysql_result: MysqlConversionResult | None
    rust_error: str | None = None


def _format_bytes(byte_count: int) -> str:
    if byte_count < 1024:
        return f"{byte_count} B"
    value = float(byte_count) / 1024.0
    for unit in ("KiB", "MiB"):
        if value < 1024.0:
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} GiB"


def _format_comparison_row(row: TableComparisonRow) -> str:
    rust_result = row.rust_result
    mysql_result = row.mysql_result
    if rust_result is None:
        mysql_rows_text = f"{mysql_result.rows:,}" if mysql_result else "skipped"
        mysql_seconds_text = f"{mysql_result.total_seconds:.2f}" if mysql_result else "skipped"
        mysql_backend_text = f"`{mysql_result.backend}`" if mysql_result else "skipped"
        error_summary = (row.rust_error or "error").replace("|", "/")[:80]
        return (
            f"| `{row.table}` | {mysql_rows_text} | ERROR (`{error_summary}`) | NO | "
            f"{mysql_seconds_text} | n/a | n/a | {mysql_backend_text} |"
        )
    if mysql_result is None:
        return (
            f"| `{row.table}` | skipped | {rust_result.rows:,} | n/a | "
            f"skipped | {rust_result.total_seconds:.2f} | n/a | skipped |"
        )
    matched = "YES" if mysql_result.rows == rust_result.rows else "MISMATCH"
    speedup_text = (
        f"{mysql_result.total_seconds / rust_result.total_seconds:.2f}x"
        if rust_result.total_seconds > 0
        else "n/a"
    )
    return (
        f"| `{row.table}` | {mysql_result.rows:,} | {rust_result.rows:,} | {matched} | "
        f"{mysql_result.total_seconds:.2f} | {rust_result.total_seconds:.2f} | "
        f"{speedup_text} | `{mysql_result.backend}` |"
    )


def format_release_notes(
    *,
    lang: str,
    resolution: DumpResolution,
    table_rows: list[TableComparisonRow],
    parse_counts: dict[str, int],
    parse_seconds: float,
    sql2bin_seconds: float,
    title_list_seconds: float,
    uploaded_assets: list[tuple[str, int]],
) -> str:
    """ベンチマーク・検証結果・公開アセット一覧を含む Markdown リリースノートを生成する。"""
    lines: list[str] = [
        f"## Wikipedia Dump `{lang}` (`{resolution.wiki}` / `{resolution.date}`)",
        "",
        "### MySQL 9.7 LTS vs Rust `dump2sqlite` (`_fragile`)",
        "",
        (
            "| Table | MySQL Rows | Rust (`_fragile`) Rows | Match | "
            "MySQL (s) | Rust (s) | Speedup (MySQL/Rust) | MySQL Backend |"
        ),
        "| --- | ---: | ---: | :---: | ---: | ---: | ---: | --- |",
    ]
    lines.extend(_format_comparison_row(row) for row in table_rows)

    lines.extend(
        [
            "",
            "### Derived Graph Artifacts",
            "",
            f"- `page_redirect` nodes: **{parse_counts['page_redirect']:,}**",
            f"- `pagelinks_id` edges: **{parse_counts['pagelinks_id']:,}**",
            f"- `parse` duration: **{parse_seconds:.2f}s**",
            f"- `sql2bin` duration: **{sql2bin_seconds:.2f}s**",
            f"- `title_list` duration: **{title_list_seconds:.2f}s**",
            "",
            "### Source Dump SHA1 Checksums",
            "",
            "| Table | Filename | SHA1 |",
            "| --- | --- | --- |",
        ]
    )
    for row in table_rows:
        file_info = resolution.files[row.table]
        lines.append(f"| `{row.table}` | `{file_info.filename}` | `{row.sha1 or 'n/a'}` |")

    if uploaded_assets:
        lines.extend(["", "### Release Assets", "", "| Asset | Size |", "| --- | ---: |"])
        for asset_name, asset_size in uploaded_assets:
            lines.append(f"| `{asset_name}` | {_format_bytes(asset_size)} |")

    return "\n".join(lines) + "\n"

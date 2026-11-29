"""MySQL ダンプ DDL のインデックス除去・前処理および型マッピング。"""

from __future__ import annotations

import io
import re
from collections.abc import Iterable
from typing import BinaryIO, TextIO

from wiki_pipeline.progress import log_progress

SQL_PIPE_PROGRESS_STEP_BYTES = 512 * 1024 * 1024
BULK_IMPORT_SESSION_HEADER = (
    b"SET autocommit=0; SET unique_checks=0; SET foreign_key_checks=0; SET sql_log_bin=0;\n"
)

# MediaWiki のバイナリソートキー等は UTF-8 文字列ではなく BLOB として保持する。
BINARY_BLOB_COLUMNS = frozenset({"cl_sortkey", "pp_value"})
INTEGER_TYPES = frozenset({"int", "integer", "bigint", "tinyint", "smallint", "mediumint"})
FLOAT_TYPES = frozenset({"float", "double", "decimal", "numeric", "real"})
BINARY_TYPES = frozenset({"varbinary", "binary", "blob", "tinyblob", "mediumblob", "longblob"})

_CREATE_TABLE_PATTERN = re.compile(
    r"^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"]?([A-Za-z0-9_]+)[`\"]?\s*\(\s*$",
    re.IGNORECASE,
)
_KEY_OR_INDEX_LINE_PATTERN = re.compile(
    r"^\s*(?:PRIMARY\s+KEY|(?:UNIQUE|FULLTEXT|SPATIAL)\s+(?:KEY|INDEX)|UNIQUE\s*\(|(?:KEY|INDEX)\s+)",
    re.IGNORECASE,
)
_AUTO_INCREMENT_PATTERN = re.compile(r"[ \t]*\bAUTO_INCREMENT\b", re.IGNORECASE)
_LOCK_TABLES_PATTERN = re.compile(r"^\s*LOCK\s+TABLES\b", re.IGNORECASE)
_DISABLE_KEYS_PATTERN = re.compile(
    r"^\s*(?:/\*!\d+\s+)?ALTER\s+TABLE\b.*\bDISABLE\s+KEYS\b",
    re.IGNORECASE,
)


def map_mysql_type_to_sqlite(data_type: str, column_name: str = "") -> str:
    """MySQL の `DATA_TYPE` と列名から対応する SQLite 型アフィニティを返す。"""
    lowered = data_type.lower().strip()
    if lowered in INTEGER_TYPES:
        return "INTEGER"
    if lowered in FLOAT_TYPES:
        return "REAL"
    blob_types = {"blob", "tinyblob", "mediumblob", "longblob"}
    if column_name in BINARY_BLOB_COLUMNS or lowered in blob_types:
        return "BLOB"
    return "TEXT"


def _strip_trailing_comma(line: str) -> str:
    stripped = line.rstrip("\r\n")
    ending = line[len(stripped) :]
    stripped_whitespace = stripped.rstrip()
    if stripped_whitespace.endswith(","):
        return stripped_whitespace[:-1] + ending
    return line


def rewrite_sql_dump_binary_stream(
    in_stream: BinaryIO,
    out_stream: BinaryIO,
    *,
    chunk_size: int = 8 * 1024 * 1024,
) -> str | None:
    """DDL から全キー・`AUTO_INCREMENT`・`LOCK TABLES` を除去し、8 MiB チャンクで転送する。"""
    table_name: str | None = None
    in_create_table = False
    create_header_line = b""
    kept_body_lines: list[bytes] = []

    while True:
        raw_line = in_stream.readline()
        if not raw_line:
            break
        line_text = raw_line.decode("latin1")

        if not in_create_table:
            if line_text.lstrip().upper().startswith("INSERT INTO"):
                # LOCK TABLES の暗黙コミットを避けるため、最初の INSERT 直前で設定を流す。
                out_stream.write(BULK_IMPORT_SESSION_HEADER)
                out_stream.write(raw_line)
                break
            create_match = _CREATE_TABLE_PATTERN.match(line_text)
            if create_match:
                table_name = create_match.group(1)
                in_create_table = True
                create_header_line = raw_line
                kept_body_lines = []
                continue
            if _LOCK_TABLES_PATTERN.match(line_text) or _DISABLE_KEYS_PATTERN.match(line_text):
                continue
            out_stream.write(raw_line)
            continue

        # CREATE TABLE 終端に達したら末尾カンマを整え、INSERT 出現まで行単位の走査を続ける。
        if line_text.lstrip().startswith(")"):
            out_stream.write(create_header_line)
            if kept_body_lines:
                for body_line in kept_body_lines[:-1]:
                    out_stream.write(body_line)
                last_line = _strip_trailing_comma(kept_body_lines[-1].decode("latin1"))
                out_stream.write(last_line.encode("latin1"))
            out_stream.write(raw_line)
            in_create_table = False
            continue

        if _KEY_OR_INDEX_LINE_PATTERN.match(line_text):
            continue

        # キー無しテーブルでは AUTO_INCREMENT 列が MySQL エラーになるため定義から除去する。
        cleaned_line = _AUTO_INCREMENT_PATTERN.sub("", line_text)
        kept_body_lines.append(cleaned_line.encode("latin1"))

    if in_create_table:
        raise ValueError("Unterminated CREATE TABLE block in SQL dump")

    piped_bytes = 0
    next_log_bytes = SQL_PIPE_PROGRESS_STEP_BYTES
    table_label = f"[{table_name}] " if table_name else ""
    while True:
        chunk = in_stream.read(chunk_size)
        if not chunk:
            break
        out_stream.write(chunk)
        piped_bytes += len(chunk)
        while piped_bytes >= next_log_bytes:
            piped_mib = next_log_bytes // (1024 * 1024)
            log_progress(f"{table_label}Piped {piped_mib} MiB of uncompressed SQL into MySQL...")
            next_log_bytes += SQL_PIPE_PROGRESS_STEP_BYTES

    out_stream.write(b"\nCOMMIT;\n")
    return table_name


def rewrite_sql_dump_stream(
    in_lines: Iterable[str],
    out_writer: TextIO,
) -> str | None:
    """テストや文字列ストリーム向けに `rewrite_sql_dump_binary_stream` をラップする。"""
    raw_input = io.BytesIO("".join(in_lines).encode("utf-8", errors="surrogateescape"))
    raw_output = io.BytesIO()
    table_name = rewrite_sql_dump_binary_stream(raw_input, raw_output)
    out_writer.write(raw_output.getvalue().decode("utf-8", errors="surrogateescape"))
    return table_name


def decode_utf8_or_bytes(raw: bytes) -> str | bytes:
    """有効な UTF-8 なら `str`（SQLite TEXT）、そうでなければ生 `bytes`（SQLite BLOB）を返す。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def parse_mysql_tsv_row(fields: list[str], parsers: list[str]) -> tuple[object, ...]:
    """`mysql --batch` の 1 行分フィールドを SQLite 格納用の型付きタプルへ変換する。"""
    parsed_row: list[object] = []
    for value, parser_kind in zip(fields, parsers, strict=True):
        if parser_kind == "int":
            parsed_row.append(None if value == "NULL" else int(value))
        elif parser_kind == "float":
            parsed_row.append(None if value == "NULL" else float(value))
        elif value in {"NULL", "\\N"}:
            parsed_row.append(None)
        else:
            parsed_row.append(decode_utf8_or_bytes(bytes.fromhex(value)))
    return tuple(parsed_row)

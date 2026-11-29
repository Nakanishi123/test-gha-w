"""実 `zstd` / `tar` バイナリを用いた `wiki_pipeline.archive` のユニットテスト。"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from wiki_pipeline.archive import (
    compress_and_split_zst,
    compress_dir_tar_zst,
    decompress_zst_parts,
)


class TestArchive(unittest.TestCase):
    def test_single_file_zst_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_path = root / "sample.sqlite"
            payload = b"wikimedia-dump-sample-data-" * 5000
            source_path.write_bytes(payload)

            output_dir = root / "out"
            parts = compress_and_split_zst(
                source_path, output_dir, "ja-page.sqlite", level=3, split_bytes=10_000_000
            )
            self.assertEqual(parts, [output_dir / "ja-page.sqlite.zst"])
            self.assertTrue(parts[0].is_file())

            restored_path = root / "restored.sqlite"
            decompress_zst_parts(parts, restored_path)
            self.assertEqual(restored_path.read_bytes(), payload)

    def test_split_multipart_zst_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_path = root / "random.bin"
            # 非圧縮性ランダムデータにより split_bytes=65536 を超えて分割されることを検証する。
            payload = os.urandom(220_000)
            source_path.write_bytes(payload)

            output_dir = root / "out"
            split_limit = 65_536
            parts = compress_and_split_zst(
                source_path,
                output_dir,
                "en-pagelinks.sqlite",
                level=1,
                split_bytes=split_limit,
                chunk_read_size=16_384,
            )
            self.assertGreaterEqual(len(parts), 3)
            for part_index, part in enumerate(parts, start=1):
                self.assertEqual(part.name, f"en-pagelinks.sqlite.zst.{part_index:03d}")
                self.assertLessEqual(part.stat().st_size, split_limit)
            self.assertFalse((output_dir / "en-pagelinks.sqlite.zst").exists())

            restored_path = root / "restored.bin"
            decompress_zst_parts(parts, restored_path)
            self.assertEqual(restored_path.read_bytes(), payload)

    def test_compress_dir_tar_zst_extracts_at_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_dir = root / "title_list"
            source_dir.mkdir()
            (source_dir / "0.json").write_text('[{"page_id": 1}]', encoding="utf-8")
            (source_dir / "title_list.json").write_text('{"files": 1}', encoding="utf-8")

            archive_path = root / "ja-title_list.tar.zst"
            compress_dir_tar_zst(source_dir, archive_path, level=3)
            self.assertTrue(archive_path.is_file())

            extract_dir = root / "extracted"
            extract_dir.mkdir()
            subprocess.run(
                ["tar", "-I", "zstd", "-xf", str(archive_path), "-C", str(extract_dir)],
                check=True,
            )
            self.assertEqual(
                (extract_dir / "0.json").read_text(encoding="utf-8"),
                '[{"page_id": 1}]',
            )
            self.assertEqual(
                (extract_dir / "title_list.json").read_text(encoding="utf-8"),
                '{"files": 1}',
            )


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
from pathlib import Path

from check_translation_source import (
    malformed_sources, missing_local_images, punctuation_bold_sources, visible_bold_sources,
)


class TranslationSourceTests(unittest.TestCase):
    def test_only_reader_headings_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "guide.md").write_text("#\u00a0Broken heading\n\n```text\n#\u00a0Code comment\n```\n")
            self.assertEqual(malformed_sources(root), [(root / "guide.md", 1)])

    def test_visible_bold_markers_are_reported_outside_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guide = root / "guide.md"
            guide.write_text("Open [**guide**](guide.md)** :**.\n\n```text\n** code **\n```\n")
            self.assertEqual(visible_bold_sources(root), [(guide, 2)])

    def test_punctuation_only_bold_is_reported_outside_code(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            guide = root / "guide.md"
            guide.write_text(
                "Use [**objection**](o.md)**:** `run`.\n\nKeep **bold:** and `**:**`.\n\n```text\n**:**\n```\n"
            )
            self.assertEqual(punctuation_bold_sources(root), [(guide, 1)])

    def test_missing_local_image_is_reported_without_flagging_existing_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory, "src")
            images = root / "images"
            images.mkdir(parents=True)
            (images / "image (107).png").write_bytes(b"image")
            chapter = root / "guide.md"
            chapter.write_text(
                "![existing](<images/image (107).png>)\n"
                "![missing](images/old-diagram.png)\n",
                encoding="utf-8",
            )
            self.assertEqual(
                missing_local_images(root),
                [(chapter, "images/old-diagram.png")],
            )


if __name__ == "__main__":
    unittest.main()

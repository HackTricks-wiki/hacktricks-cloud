import tempfile
import unittest
from pathlib import Path

from check_translation_source import malformed_sources, visible_bold_sources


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


if __name__ == "__main__":
    unittest.main()

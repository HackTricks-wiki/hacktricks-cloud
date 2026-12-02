import tempfile
import unittest
from pathlib import Path

from check_translation_source import malformed_sources


class TranslationSourceTests(unittest.TestCase):
    def test_only_reader_headings_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "guide.md").write_text("#\u00a0Broken heading\n\n```text\n#\u00a0Code comment\n```\n")
            self.assertEqual(malformed_sources(root), [(root / "guide.md", 1)])


if __name__ == "__main__":
    unittest.main()

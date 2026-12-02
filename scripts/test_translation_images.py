import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import translator


class ChapterImageTests(unittest.TestCase):
    def test_retry_stages_only_images_missing_from_localized_branch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            dest = root / "dest"
            (source / "src/images").mkdir(parents=True)
            (source / "src/guide.md").write_text(
                "![new](images/new.png) ![existing](images/existing.png)\n",
                encoding="utf-8",
            )
            (source / "src/images/new.png").write_bytes(b"new image")
            with patch.object(translator, "tracked_image_paths", return_value={"images/existing.png"}):
                copied = translator.stage_missing_chapter_images(
                    source, dest, ["src/guide.md"], "fr"
                )
            self.assertEqual(copied, {"src/images/new.png"})
            self.assertEqual((dest / "src/images/new.png").read_bytes(), b"new image")
            self.assertFalse((dest / "src/images/existing.png").exists())


if __name__ == "__main__":
    unittest.main()

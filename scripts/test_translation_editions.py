"""Verify edition reports use pinned Git revisions without modifying the checkout."""

from pathlib import Path
import os
import subprocess
import tempfile
import unittest

from audit_translation_editions import audit_editions


class AuditTranslationEditionsTests(unittest.TestCase):
    def test_distinguishes_missing_english_images_from_localized_paths_and_assets(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(temporary.name)

        def git(*args):
            return subprocess.check_output(["git", *args], text=True).strip()

        git("init", "-b", "master")
        git("config", "user.name", "Translation audit")
        git("config", "user.email", "audit@example.org")
        Path("src/images").mkdir(parents=True)
        guide = Path("src/guide.md")
        guide.write_text(
            "# Library\n\n![Map](images/map.png)\n\n![Floor plan](images/plan.png)\n",
            encoding="utf-8",
        )
        Path("src/images/plan.png").write_bytes(b"fixture image")
        git("add", "src")
        git("commit", "-m", "Commit the English guide and one image")
        master = git("rev-parse", "HEAD")
        git("checkout", "-b", "fr")
        guide.write_text(
            "# Bibliothèque\n\n![Carte](/images/map.png)\n\n![Plan](images/plan.png)\n\n"
            "![Salle](images/room.png)\n",
            encoding="utf-8",
        )
        git("rm", "src/images/plan.png")
        git("commit", "-am", "Localize the guide without committing the image")
        git("update-ref", "refs/remotes/origin/fr", git("rev-parse", "HEAD"))

        report = audit_editions("master", ("fr",), workers=1, initial_ref=master)
        self.assertEqual(report["missing_local_image_sources"], {
            "src/guide.md": {
                "same_missing_reference_in_english": ["images/map.png"],
                "asset_exists_in_english": ["images/plan.png"],
                "absent_from_current_english_page": ["images/room.png"],
            },
        })

    def test_reports_both_locales_at_their_remote_tracking_revisions(self):
        with tempfile.TemporaryDirectory() as directory:
            original_directory = Path.cwd()
            try:
                os.chdir(directory)

                def git(*args):
                    return subprocess.check_output(["git", *args], text=True).strip()

                git("init", "-b", "master")
                git("config", "user.name", "Translation audit")
                git("config", "user.email", "audit@example.org")
                Path("src").mkdir()
                page = Path("src/guide.md")
                page.write_text(
                    "# Requirements\n\nThis is the first version of the guide and it will help you with the forms.\n\n"
                    "Read the [instructions](instructions.md) before continuing.\n",
                )
                git("add", "src")
                git("commit", "-m", "English guide")
                baseline = git("rev-parse", "HEAD")
                git("update-ref", "refs/remotes/origin/pt", baseline)
                git("checkout", "-b", "fr")
                page.write_text(
                    "# Requirements\n\nLa première version du guide explique comment remplir les formulaires.\n\n"
                    "[Les instructions](instructions.md)\n",
                )
                git("commit", "-am", "French guide")
                french = git("rev-parse", "HEAD")
                git("update-ref", "refs/remotes/origin/fr", french)
                git("checkout", "master")

                report = audit_editions("master", ("fr", "pt"), workers=1, initial_ref=baseline)
                self.assertEqual(report["english_source_commit"], baseline)
                self.assertEqual(report["english_markdown_files"], 1)
                self.assertEqual(set(report["languages"]), {"fr", "pt"})
                self.assertEqual(report["languages"]["fr"]["commit"], french)
                self.assertEqual(report["languages"]["fr"]["legacy_baseline_commit"], baseline)
                omission = report["languages"]["fr"]["findings"]["missing_block_details"]["src/guide.md"]
                self.assertEqual(omission["comparison_source"], "current_english")
                self.assertEqual(omission["legacy_baseline_blob"], omission["source_blob"])
                self.assertEqual(omission["missing"], {"emptied_paragraphs": 1})
                self.assertEqual(report["languages"]["fr"]["findings"]["untranslated"], [])
                self.assertEqual(report["languages"]["fr"]["planned_markdown_files"], 0)
                self.assertEqual(report["languages"]["fr"]["findings"]["outside_translation_plan"], {
                    "src/guide.md": {
                        "checkpoint": "legacy_baseline",
                        "findings": ["untranslated_headings", "structural_review"],
                    },
                })
                portuguese = report["languages"]["pt"]
                self.assertEqual(portuguese["commit"], baseline)
                self.assertEqual(portuguese["counts"]["untranslated"], 1)
                self.assertEqual(portuguese["findings"]["untranslated"], ["src/guide.md"])
                self.assertEqual(portuguese["planned_markdown_files"], 1)
                self.assertEqual(portuguese["findings"]["outside_translation_plan"], {})
                self.assertEqual(git("status", "--porcelain"), "")
                self.assertEqual(git("rev-parse", "HEAD"), baseline)

                page.write_text(page.read_text().replace("before continuing", "before visiting the library"))
                git("commit", "-am", "Update English instructions")
                updated = audit_editions("master", ("fr",), workers=1, initial_ref=baseline)["languages"]["fr"]
                changed = updated["findings"]["missing_block_details"]["src/guide.md"]
                self.assertEqual(changed["legacy_baseline_blob"], omission["source_blob"])
                self.assertNotEqual(changed["source_blob"], changed["legacy_baseline_blob"])
                self.assertIn("src/guide.md", updated["findings"]["checkpoint_unverified"])
            finally:
                os.chdir(original_directory)


if __name__ == "__main__":
    unittest.main()

"""Verify edition reports use pinned Git revisions without modifying the checkout."""

from contextlib import redirect_stderr, redirect_stdout
import json
from io import StringIO
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from audit_translation_editions import audit_editions, main
from translation_matrix import LANGUAGES


class AuditTranslationEditionsTests(unittest.TestCase):
    def test_cli_audit_selects_languages_and_writes_the_report(self):
        all_locales = tuple(locale for _, locale in LANGUAGES)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "audit.json")
            args = ["audit_translation_editions.py", "--output", str(output)]
            for options, locales in (([], all_locales), (["--only", ""], all_locales),
                                     (["--only", "pt, fr, pt"], ("fr", "pt"))):
                with self.subTest(options=options):
                    report = {"english_source_commit": "pinned", "languages": dict.fromkeys(locales, {})}
                    with patch("sys.argv", args + options), patch("audit_translation_editions.audit_editions") as audit:
                        audit.return_value = report
                        with redirect_stdout(StringIO()):
                            main()
                    audit.assert_called_once_with("refs/remotes/origin/master", locales, initial_ref=None, paths=None)
                    self.assertEqual(json.loads(output.read_text(encoding="utf-8")), report)

    def test_cli_passes_only_unique_requested_chapters(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "audit.json")
            args = ["audit_translation_editions.py", "--only", "fr", "--files",
                    " src/guide.md,src/SUMMARY.md\nsrc/guide.md ", "--output", str(output)]
            with patch("sys.argv", args), patch("audit_translation_editions.audit_editions") as audit:
                audit.return_value = {"english_source_commit": "pinned", "languages": {"fr": {}}}
                with redirect_stdout(StringIO()):
                    main()
            audit.assert_called_once_with("refs/remotes/origin/master", ("fr",), initial_ref=None,
                                          paths={"src/guide.md", "src/SUMMARY.md"})

    def test_scoped_cli_audit_rejects_an_invalid_language_before_reading_git(self):
        args = ["audit_translation_editions.py", "--output", "audit.json", "--only", "fr,invalid"]
        with patch("sys.argv", args), patch("audit_translation_editions.audit_editions") as audit:
            with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as exc:
                main()
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("unknown language in --only: 'invalid'", stderr.getvalue())
        audit.assert_not_called()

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

                Path("src/policy.md").write_text("# Policy\n\nRead the library policy before borrowing a book.\n")
                git("add", "src/policy.md")
                git("commit", "-m", "Add a page missing from the localized edition")
                scoped = audit_editions("master", ("fr",), workers=1, initial_ref=baseline, paths={"src/policy.md"})
                self.assertEqual(scoped["audited_markdown_paths"], ["src/policy.md"])
                self.assertEqual(scoped["english_markdown_files"], 1)
                self.assertEqual(scoped["languages"]["fr"]["markdown_files"], 0)
                self.assertEqual(scoped["languages"]["fr"]["findings"]["missing"], ["src/policy.md"])
                self.assertEqual(scoped["languages"]["fr"]["findings"]["structural_review"], {})
                self.assertEqual(scoped["languages"]["fr"]["planned_markdown_files"], 1)
                full = audit_editions("master", ("fr",), workers=1, initial_ref=baseline)
                self.assertEqual(full["english_markdown_files"], 2)
                self.assertIn("src/guide.md", full["languages"]["fr"]["findings"]["structural_review"])
                with self.assertRaisesRegex(ValueError, "at least one Markdown path"):
                    audit_editions("master", ("fr",), paths=set())
                with self.assertRaisesRegex(ValueError, "src/typo.md"):
                    audit_editions("master", ("fr",), paths={"src/typo.md"})
            finally:
                os.chdir(original_directory)


if __name__ == "__main__":
    unittest.main()

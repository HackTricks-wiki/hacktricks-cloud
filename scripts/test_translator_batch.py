import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import translator
from translation_quality import (
    chapter_headings, check_rendered_sidebar, copied_english_prose_locations, copied_heading_count, copied_html_table_cells, copied_reader_labels, copied_sentence, fenced_reader_label_deficit, markdown_problems, preserve_source_heading_anchors,
    localize_reference_heading, malformed_heading_lines, missing_markdown_blocks, repair_cjk_bold_boundaries, suspected_english_blocks,
    introduces_foreign_prose, introduces_spanish_prose, preserve_legacy_heading_anchors, suspected_spanish_blocks,
)

# The main book CI copies these shared tests to a temporary folder and runs
# them from its checkout. Look for the theme there, and also next to this
# file for this repository's CI. Resolve it now, because some tests change
# the working directory.
THEME_TEMPLATE = next((
    path for path in (Path.cwd() / "theme" / "index.hbs",
                      Path(__file__).resolve().parents[1] / "theme" / "index.hbs")
    if path.is_file()
), None)


class FailingClient:
    class chat:
        class completions:
            @staticmethod
            def create(**_kwargs):
                raise RuntimeError("temporary translation error")


class FreshRetryTests(unittest.TestCase):
    def test_single_retry_of_a_rejected_page_skips_translation_memory(self):
        # Every cached segment of a rejected page passed segment validation, so
        # reusing them would rebuild the same rejected page on the retry.
        seen = []

        def fake_translate_page(content, language, model, client, **options):
            seen.append(options["memory"])
            raise RuntimeError("stop after recording the memory option")

        memory = object()
        env = {"TRANSLATOR_MODE": "segment", "TRANSLATION_PRIOR_REJECTS": "src/a.md,src/b.md"}
        with tempfile.TemporaryDirectory() as root, chdir(root):
            Path("src").mkdir()
            Path("src/a.md").write_text("# A\n", encoding="utf-8")
            Path("src/c.md").write_text("# C\n", encoding="utf-8")
            with patch("segment_translator.translate_page", fake_translate_page):
                for generation, path in (("1", "src/a.md"), ("1", "src/c.md"), ("0", "src/a.md")):
                    with patch.dict(os.environ, {**env, "TRANSLATION_RETRY_GENERATION": generation}), \
                            self.assertRaises(RuntimeError), patch("builtins.print"):
                        translator.translate_file("Italian", path, os.path.join(root, "out", path), "model", None,
                                                  branch="it", memory=memory)
        self.assertEqual(seen, [None, memory, memory])


    def test_cached_leaves_that_fail_page_validation_are_translated_again(self):
        source = ("# Guide\n\nAttackers can read every secret stored in the vault when the access policy "
                  "grants list permissions to the whole tenant.\n")
        italian = ("# Guida\n\nGli attaccanti possono leggere ogni segreto archiviato nel vault quando la "
                   "policy di accesso concede permessi di elenco all'intero tenant.\n")
        calls = []

        class Memory:
            forgotten = set()

            def forget(self, keys):
                self.forgotten |= set(keys)

            def record_updates(self, updates):
                pass

        def fake_translate_page(content, language, model, client, **options):
            calls.append(options["memory"])
            if options["memory"] is not None:
                # Every leaf comes from the cache and the page is still English.
                return content, {"cache_hits": 2}
            return italian, {"cache_hits": 0}

        memory = Memory()
        with tempfile.TemporaryDirectory() as root, chdir(root):
            Path("src").mkdir()
            Path("src/a.md").write_text(source, encoding="utf-8")
            output = Path(root, "out/src/a.md")
            with patch("segment_translator.translate_page", fake_translate_page), \
                    patch.dict(os.environ, {"TRANSLATOR_MODE": "segment"}), patch("builtins.print"):
                translator.translate_file("Italian", "src/a.md", str(output), "model", None,
                                          branch="it", memory=memory)
            self.assertIn("Gli attaccanti", output.read_text(encoding="utf-8"))
        self.assertEqual(calls, [memory, None])
        self.assertEqual(len(memory.forgotten), 2)

        # Without cached leaves, the failing page is rejected, not published.
        calls.clear()
        with tempfile.TemporaryDirectory() as root, chdir(root):
            Path("src").mkdir()
            Path("src/a.md").write_text(source, encoding="utf-8")
            with patch("segment_translator.translate_page", lambda content, *a, **o: (content, {"cache_hits": 0})), \
                    patch.dict(os.environ, {"TRANSLATOR_MODE": "segment"}), patch("builtins.print"), \
                    self.assertRaisesRegex(RuntimeError, "untranslated"):
                translator.translate_file("Italian", "src/a.md", os.path.join(root, "out/src/a.md"), "model", None,
                                          branch="it", memory=memory)


class TranslationBatchTests(unittest.TestCase):
    def test_reject_summary_omits_source_prose_and_marks_second_attempt(self):
        error = RuntimeError(
            "Segment 0033 failed after targeted retries: changed inline or indented code; "
            "source='private source text'; attempts=[('changed inline code', 'model output')]"
        )
        row = translator.translation_reject_record("ja", "src/chapter.md", error, {"src/chapter.md"})
        self.assertEqual(row, {"language": "ja", "path": "src/chapter.md", "leaf": "0033",
                               "reason": "changed inline or indented code", "repeat": True})
        self.assertNotIn("private source text", json.dumps(row))

    def test_rejected_candidate_is_saved_for_ci_diagnosis(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"TRANSLATION_DIAGNOSTIC_DIR": directory}
        ):
            translator.save_failed_translation_candidate("src/guide.md", "Rejected **markup**\n", "ko")
            self.assertEqual((Path(directory) / "ko/src/guide.md").read_text(), "Rejected **markup**\n")
            translator.save_failed_translation_candidate(
                "src/guide.md", "Copied English label\n", "ko", fragment="chunk-1234",
            )
            self.assertEqual(
                (Path(directory) / "ko/src/guide.chunk-1234.md").read_text(), "Copied English label\n",
            )
            translator.save_failed_translation_candidate("../outside.md", "ignored", "ko")
            self.assertFalse((Path(directory) / "outside.md").exists())

    def test_publish_preserves_unrelated_updates_and_aborts_on_conflicts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(repo, *args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

            remote, local, editor = (root / name for name in ("remote.git", "local", "editor"))
            git(root, "init", "--bare", "--initial-branch=fr", str(remote))
            git(root, "clone", str(remote), str(local))
            for name in ("guide.md", "notes.md"):
                (local / name).write_text("Original\n", encoding="utf-8")
            git(local, "config", "user.name", "Translator Fixture")
            git(local, "config", "user.email", "translation@example.org")
            git(local, "add", "-A")
            git(local, "commit", "-m", "Original files")
            git(local, "push", "origin", "fr")
            git(root, "clone", str(remote), str(editor))
            git(editor, "config", "user.name", "Editor Fixture")
            git(editor, "config", "user.email", "editor@example.org")
            (editor / "notes.md").write_text("Editorial change\n", encoding="utf-8")
            git(editor, "commit", "-am", "Concurrent notes update")
            git(editor, "push", "origin", "fr")

            previous = Path.cwd()
            try:
                os.chdir(local)
                (local / "guide.md").write_text("Traduction\n", encoding="utf-8")
                translator.commit_and_push(["guide.md"], "fr")
                self.assertEqual(git(remote, "show", "fr:notes.md"), "Editorial change")
                self.assertEqual(git(remote, "show", "fr:guide.md"), "Traduction")

                git(editor, "pull", "--ff-only")
                (editor / "guide.md").write_text("Révision\n", encoding="utf-8")
                git(editor, "commit", "-am", "Concurrent chapter update")
                git(editor, "push", "origin", "fr")
                (local / "guide.md").write_text("Nouvelle traduction\n", encoding="utf-8")
                with self.assertRaises(subprocess.CalledProcessError):
                    translator.commit_and_push(["guide.md"], "fr")
                self.assertEqual(git(remote, "show", "fr:guide.md"), "Révision")
                self.assertEqual(git(local, "status", "--porcelain"), "")
                self.assertEqual(git(local, "branch", "--show-current"), "fr")
            finally:
                os.chdir(previous)

    def test_deferred_chapter_commits_wait_for_validation_and_refuse_to_rebase(self):
        push = Path(translator.__file__).with_name("push_branch_with_retry.sh").resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            remote = root / "remote.git"
            local = root / "local"

            def git(repo, *args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

            git(root, "init", "--bare", "--initial-branch=fr", str(remote))
            git(root, "clone", str(remote), str(local))
            git(local, "config", "user.name", "Translator Fixture")
            git(local, "config", "user.email", "translation@example.org")
            page = local / "guide.md"
            page.write_text("Original\n", encoding="utf-8")
            git(local, "add", "guide.md")
            git(local, "commit", "-m", "Original")
            git(local, "push", "origin", "fr")
            base = git(local, "rev-parse", "HEAD")

            previous = Path.cwd()
            try:
                os.chdir(local)
                page.write_text("Traduction\n", encoding="utf-8")
                translator.commit_and_push(["guide.md"], "fr", defer_push=True)
                self.assertEqual(git(remote, "rev-parse", "fr"), base)
                built = git(local, "rev-parse", "HEAD")
                subprocess.run(["bash", str(push), "fr", "--validated-base", base], check=True)
                self.assertEqual(git(remote, "rev-parse", "fr"), built)

                page.write_text("Révision\n", encoding="utf-8")
                translator.commit_and_push(["guide.md"], "fr", defer_push=True)
                candidate = git(local, "rev-parse", "HEAD")
                editor_tip = git(local, "commit-tree", f"{built}^{{tree}}", "-p", built, "-m", "Editorial update")
                git(local, "push", "origin", f"{editor_tip}:refs/heads/fr")
                with self.assertRaises(subprocess.CalledProcessError):
                    subprocess.run(["bash", str(push), "fr", "--validated-base", built], check=True)
                with self.assertRaises(subprocess.CalledProcessError):
                    subprocess.run(["bash", str(push), "fr", "--validated-base", editor_tip], check=True)
                self.assertEqual(git(local, "rev-parse", "HEAD"), candidate)
                self.assertEqual(git(remote, "rev-parse", "fr"), editor_tip)
            finally:
                os.chdir(previous)

    @unittest.skipUnless(shutil.which("mdbook"), "mdBook is required for the translation integration test")
    def test_git_and_mdbook_integration_blocks_swapped_links_then_publishes_valid_output(self):
        cli = str(Path(translator.__file__).resolve())
        source = (
            "# Reading guide\n\nOpen the [library](https://example.org/library).\n\n"
            "Read the [catalog](https://example.org/catalog).\n\nReceipts\n--------\n"
        )
        localized = (
            "# Guide de lecture\n\nOuvrez la [bibliothèque](https://example.org/library).\n\n"
            "Consultez le [catalogue](https://example.org/catalog).\n\nReçus\n-----\n"
        )
        summary = "# Summary\n\n# Welcome!\n\n- [Reading guide](guide.md)\n"
        swapped = localized.replace(
            "https://example.org/library", "https://example.org/temporary"
        ).replace(
            "https://example.org/catalog", "https://example.org/library"
        ).replace("https://example.org/temporary", "https://example.org/catalog")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

            git("init", "--bare", str(root / "remote.git"))
            git("init", "-b", "master")
            git("config", "user.name", "Translation Fixture")
            git("config", "user.email", "fixture@example.com")
            git("remote", "add", "origin", str(root / "remote.git"))
            for folder in ("src", "src/images", "theme"):
                (repo / folder).mkdir()
            for name in (".gitignore", "src/robots.txt", "src/images/.keep", "theme/.keep",
                         "hacktricks-preprocessor.py"):
                (repo / name).touch()
            (repo / "book.toml").write_text('[book]\ntitle = "Guide"\nlanguage = "fr"\n', encoding="utf-8")
            (repo / "src/guide.md").write_text(source, encoding="utf-8")
            (repo / "src/SUMMARY.md").write_text(summary, encoding="utf-8")
            git("add", "-A")
            git("commit", "-m", "English fixture")
            revision = git("rev-parse", "HEAD")
            git("branch", "fr")
            git("push", "origin", "fr")
            args = [
                cli, "--language", "French", "--branch", "fr", "--model", "gpt-4o", "--api-key", "fixture",
                "--source-ref", revision, "--initial-source-ref", revision, "--record-source",
                "--file-paths", "src/guide.md,src/SUMMARY.md",
            ]

            def run(result, files="src/guide.md,src/SUMMARY.md"):
                def complete(**kwargs):
                    text = kwargs["messages"][-1]["content"]
                    if text == source:
                        output = result
                    else:
                        self.assertIn("src/SUMMARY.md", files)
                        output = "# 1. Bienvenue !\n# 2. Guide de lecture"
                    return SimpleNamespace(choices=[
                        SimpleNamespace(message=SimpleNamespace(content=output), finish_reason="stop")
                    ])

                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
                with patch("openai.OpenAI", return_value=client), patch.object(sys, "argv", [*args[:-1], files]):
                    runpy.run_path(cli, run_name="__main__")

            previous = Path.cwd()
            try:
                os.chdir(repo)
                with self.assertRaisesRegex(RuntimeError, "moved Markdown links"):
                    run(swapped)
                self.assertEqual(git("rev-parse", "fr"), revision)
                self.assertFalse((repo / ".translation-source-blobs.json").exists())
                with tempfile.TemporaryDirectory() as stage:
                    staged = Path(stage, "src", "SUMMARY.md")
                    staged.parent.mkdir()
                    with self.assertRaisesRegex(RuntimeError, "missing from the staged translation"):
                        translator.cp_translation_to_repo_dir_and_check_gh_branch(
                            "fr", stage, ["src/SUMMARY.md"], revision, {},
                        )
                    with self.assertRaisesRegex(
                        RuntimeError, "Selected src/guide.md is missing from the staged translation",
                    ):
                        translator.cp_translation_to_repo_dir_and_check_gh_branch(
                            "fr", stage, ["src/guide.md"], revision, {},
                        )
                    self.assertEqual(git("branch", "--show-current"), "master")
                    self.assertEqual(git("rev-parse", "fr"), revision)
                    self.assertEqual(git("rev-parse", "origin/fr"), revision)
                    self.assertEqual(git("status", "--porcelain"), "")
                    self.assertFalse((repo / ".translation-source-blobs.json").exists())
                    staged.write_text(summary, encoding="utf-8")
                    with self.assertRaisesRegex(RuntimeError, "unexpectedly staged SUMMARY.md"):
                        translator.cp_translation_to_repo_dir_and_check_gh_branch(
                            "fr", stage, [], revision, {},
                        )
                    with self.assertRaisesRegex(RuntimeError, "sidebar check \\(untranslated\\)"):
                        translator.cp_translation_to_repo_dir_and_check_gh_branch(
                            "fr", stage, ["src/SUMMARY.md"], revision, {},
                        )
                    self.assertEqual(git("branch", "--show-current"), "master")
                    self.assertEqual(git("rev-parse", "origin/fr"), revision)
                    self.assertEqual(git("status", "--porcelain"), "")
                run(localized)
                self.assertEqual(git("rev-parse", "fr"), git("rev-parse", "origin/fr"))
                self.assertEqual(set(git("diff-tree", "-r", "--no-commit-id", "--name-only", "fr").splitlines()), {
                    "src/guide.md", "src/SUMMARY.md", ".translation-source-blobs.json",
                })
                published_summary = git("rev-parse", "origin/fr:src/SUMMARY.md")
                self.assertNotEqual(published_summary, git("rev-parse", f"{revision}:src/SUMMARY.md"))
                git("checkout", "--detach", revision)
                run(localized.replace("Consultez", "Parcourez"), files="src/guide.md")
                self.assertIn("Parcourez", git("show", "origin/fr:src/guide.md"))
                self.assertEqual(git("rev-parse", "origin/fr:src/SUMMARY.md"), published_summary)
                subprocess.run(["mdbook", "build"], cwd=repo, check=True, capture_output=True)
                localized_summary = (repo / "src/SUMMARY.md").read_text(encoding="utf-8")
                toc = (repo / "book/toc.html").read_text(encoding="utf-8")
                check_rendered_sidebar(localized_summary, toc, "fr")
                chapter = (repo / "book/guide.html").read_text(encoding="utf-8")
                self.assertIn('<h2 id="reçus">', chapter)
                self.assertIn('class="translation-source-anchor" id="receipts"', chapter)
            finally:
                os.chdir(previous)

    def test_api_failure_does_not_publish_english_source(self):
        with self.assertRaisesRegex(RuntimeError, "could not be translated after retries"):
            translator.translate_text("French", "English content", "src/page.md", "gpt-4o", client=FailingClient())

    def test_truncated_model_response_is_retried(self):
        def response(text, reason):
            return SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=reason)
            ])

        with patch.object(FailingClient.chat.completions, "create", side_effect=[
            response("Esta", "length"),
            response("Esta é a mensagem.", "stop"),
        ]) as create:
            self.assertEqual(
                translator.translate_text("Brazilian Portuguese", "This is the message.", "src/page.md", "gpt-4o", client=FailingClient()),
                "Esta é a mensagem.",
            )
        self.assertEqual(create.call_count, 2)

    def test_model_output_keeps_literal_names_and_link_destinations(self):
        source = "See [the guide](reading-privec.md) for the `Bypassy` example.\n"
        localized = "Zobacz [poradnik](reading-privec.md) z przykładem `Bypassy`.\n"
        response = SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content=localized), finish_reason="stop",
        )])
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / "source.md"
            output = Path(directory) / "output.md"
            original.write_text(source, encoding="utf-8")
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                FailingClient.chat.completions, "create", return_value=response,
            ):
                translator.translate_file("Polish", original, output, "gpt-4o", FailingClient(), "pl")
            self.assertEqual(output.read_text(encoding="utf-8"), localized)

    def test_summary_keeps_verified_product_name_with_english_connective(self):
        source = "# Summary\n\n- [Az - Defender for Cloud](guide.md)\n"
        with patch.object(translator, "translate_text") as translate:
            for language, code in (("Japanese", "ja"), ("Simplified Chinese", "zh")):
                localized = translator.translate_summary(language, source, None, "fixture", None, code)
                self.assertEqual(localized, source)
        translate.assert_not_called()
        with patch.object(translator, "translate_text", return_value="# 1. Az - Defender para Nuvem"):
            portuguese = translator.translate_summary("Brazilian Portuguese", source, None, "fixture", None, "pt")
        self.assertIn("Defender para Nuvem", portuguese)

    def test_summary_uses_verified_turkish_product_name(self):
        source = "# Summary\n\n- [Az - Defender for Cloud](guide.md)\n"
        with patch.object(translator, "translate_text") as translate:
            localized = translator.translate_summary("Turkish", source, None, "fixture", None, "tr")
        self.assertIn("[Az - Bulut için Microsoft Defender](guide.md)", localized)
        translate.assert_not_called()

    def test_french_summary_accepts_shared_french_vocabulary(self):
        source = "# Summary\n\n# Introduction\n"
        with patch.object(translator, "translate_text", return_value="# 1. Introduction") as translate:
            localized = translator.translate_summary("French", source, None, "fixture", None, "fr")
        self.assertEqual(localized, source)
        translate.assert_called_once()

    def test_summary_tries_quality_model_for_only_the_stubborn_label(self):
        source = "# Summary\n\n# Welcome!\n- [About the author](guide.md)\n"
        cheap = "# 1. Welcome!"
        with patch.object(translator, "translate_text", side_effect=[
            "# 1. Welcome!\n# 2. Sobre o autor", cheap, cheap, "# 1. Boas-vindas!",
        ]) as translate:
            localized = translator.translate_summary(
                "Brazilian Portuguese", source, None, "fast-model", None, "pt",
                fallback_model=lambda: "quality-model",
            )
        args = translate.call_args.args
        self.assertEqual((args[1], args[3]), ("# 1. Welcome!", "quality-model"))
        self.assertIn("- [Sobre o autor](guide.md)", localized)

    def test_summary_retries_only_missing_or_unchanged_labels(self):
        source = "# Summary\n\n# Welcome!\n- [About the author](guide.md)\n"
        with patch.object(translator, "translate_text", side_effect=[
            "# 2. Sobre o autor\n# 1. Welcome!",
            "# 1. Boas-vindas!",
        ]) as translate:
            localized = translator.translate_summary("Brazilian Portuguese", source, None, "fixture", None, "pt")
        self.assertEqual(translate.call_args.args[1], "# 1. Welcome!")
        self.assertIn("# Boas-vindas!", localized)
        self.assertIn("- [Sobre o autor](guide.md)", localized)

    def test_summary_translates_labels_and_keeps_structure_and_previous_labels(self):
        old_source = "# Summary\n\n# Welcome!\n- [About the author](old.md)\n"
        old_target = "# Summary\n\n# Bem-vindo!\n- [Sobre o autor](old.md)\n"
        source = (
            "# Summary\n\n# Welcome!\n- [About the author](changed.md)\n"
            "  - [How to get started](loc(al).md#start) <!-- editorial (note) -->\n\n[External Guide]()\n"
        )
        with patch.object(translator, "translate_text", return_value=(
            "# 1. Como começar\n# 2. Guia externo"
        )) as translate:
            translated = translator.translate_summary(
                "Brazilian Portuguese", source, (old_source, old_target), "gpt-4o", None
            )
        self.assertEqual(translate.call_args.args[1], "# 1. How to get started\n# 2. External Guide")
        self.assertEqual(translated, (
            "# Summary\n\n# Bem-vindo!\n- [Sobre o autor](changed.md)\n"
            "  - [Como começar](loc(al).md#start) <!-- editorial (note) -->\n\n[Guia externo]()\n"
        ))

    def test_scoped_sidebar_reorders_existing_chapters_and_translates_only_the_renamed_label(self):
        old_source = (
            "# Summary\n\n- [Welcome](README.md)\n"
            "- [About the author](author.md)\n- [Reading room](room.md)\n"
            "- [Visit the library$$external:https://example.org/library$$]()\n"
        )
        old_target = (
            "# Summary\n\n- [Bienvenue](README.md)\n"
            "- [À propos de l’auteur](author.md)\n- [Salle de lecture](room.md)\n"
            "- [Visiter la bibliothèque$$external:https://example.org/library$$]()\n"
        )
        source = (
            "# Summary\n\n- [Welcome](README.md)\n"
            "- [Reading room hours](room.md)\n- [About the author](author.md)\n"
            "- [Visit the library$$external:https://example.org/library$$]()\n"
        )
        self.assertTrue(translator.same_summary_targets(old_target, source))
        for proposed in (
            source + "- [New chapter](new.md)\n",
            source.replace("- [About the author](author.md)\n", ""),
            source.replace("https://example.org/library", "https://example.org/other"),
            source.replace("- [Welcome](README.md)\n- [Reading room hours](room.md)\n",
                           "- [Reading room hours](room.md)\n- [Welcome](README.md)\n"),
        ):
            with self.subTest(proposed=proposed):
                self.assertFalse(translator.same_summary_targets(old_target, proposed))
        with patch.object(translator, "translate_text", return_value="# 1. Horaires de la salle de lecture") as translate:
            result = translator.translate_summary(
                "French", source, (old_source, old_target), "fixture", None, "fr",
            )
        self.assertEqual(translate.call_args.args[1], "# 1. Reading room hours")
        self.assertIn("- [Horaires de la salle de lecture](room.md)\n- [À propos de l’auteur](author.md)", result)
        self.assertTrue(translator.same_summary_targets(old_target, result))

    def test_summary_translates_only_remaining_labels_when_current_title_is_reusable(self):
        source = "# Summary\n\n# Welcome!\n- [Read the guide](guide.md)\n"
        with patch.object(translator, "translate_text", return_value="# 1. Bienvenue !") as translate:
            localized = translator.translate_summary(
                "French", source, None, "fixture", None, "fr", {"Read the guide": "Lire le guide"}
            )
        self.assertEqual(translate.call_args.args[1], "# 1. Welcome!")
        self.assertIn("- [Lire le guide](guide.md)", localized)

    def test_summary_translates_only_the_visible_external_link_label(self):
        source = "# Summary\n\n- [About the author$$external:https://example.org/author?from=toc$$]()\n"
        with patch.object(translator, "translate_text", return_value="# 1. Sobre o autor") as translate:
            localized = translator.translate_summary("Brazilian Portuguese", source, None, "fixture", None, "pt")
        self.assertEqual(translate.call_args.args[1], "# 1. About the author")
        self.assertEqual(localized, source.replace("About the author", "Sobre o autor"))

    def test_summary_repairs_wrong_language_checkpoint(self):
        source = "# Summary\n\n# Welcome!\n"
        previous = "# Summary\n\n# Willkommen!\n"
        with patch.object(translator, "wrong_language", side_effect=[True, False]), patch.object(
            translator, "translate_text", return_value="# 1. Bem-vindo!"
        ) as translate:
            self.assertEqual(
                translator.translate_summary("Brazilian Portuguese", source, (source, previous), "gpt-4o", None, "pt"),
                "# Summary\n\n# Bem-vindo!\n",
            )
        translate.assert_called_once()

    def test_markdown_chunking_keeps_reference_block_and_arguments_intact(self):
        ref = "{{#ref}}\n`../guide.md`\n{{#endref}}\n"
        source = "Introduction to our guide.\n" + ref + "Read the documentation.\n"
        with patch.object(translator, "MAX_TOKENS", 24), patch.object(
            translator, "reportTokens", side_effect=lambda text, _model: len(text)
        ):
            chunks = translator.split_text(source, "gpt-4o")
        self.assertEqual(sum(ref in chunk for chunk in chunks), 1)
        self.assertEqual("".join(chunks), source)

    def test_chunking_never_splits_a_markdown_table_or_nested_list(self):
        intro = "# Guide\n\nIntroductory paragraph.\n"
        table = "\n| Name | Value |\n| --- | --- |\n| First | One |\n| Second | Two |\n"
        items = "\n- Pack the parcel.\n  - Include the receipt.\n  - Add a label.\n"
        end = "\nRead the shipping guide.\n"
        source = intro + table + items + end
        with patch.object(translator, "MAX_TOKENS", 22), patch.object(
            translator, "reportTokens", side_effect=lambda text, _model: len(text)
        ):
            chunks = translator.split_text(source, "gpt-4o")
        self.assertEqual("".join(chunks), source)
        self.assertTrue(any(table.lstrip("\n") in chunk for chunk in chunks))
        self.assertTrue(any(items.lstrip("\n") in chunk for chunk in chunks))

    def test_context_error_splits_complete_blocks_and_preserves_spacing(self):
        source = "First paragraph with one line.\n\nSecond paragraph with one line.\n"
        left = "Premier paragraphe sur une ligne."
        right = "Deuxième paragraphe sur une ligne."
        def choice(value):
            return SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content=value), finish_reason="stop")
            ])
        create = Mock(side_effect=[RuntimeError("maximum context length"), choice(left), choice(right)])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        result = translator.translate_text("French", source, "src/guide.md", "test-model", client=client)
        self.assertEqual(result, left + "\n\n" + right + "\n")
        self.assertEqual(create.call_count, 3)

    def test_context_error_splits_a_long_plain_paragraph_at_a_sentence_boundary(self):
        source = "The library opens at noon.  The reading room closes at six."
        left, right = "La bibliothèque ouvre à midi.", "La salle de lecture ferme à six heures."
        create = Mock(side_effect=[
            RuntimeError("maximum context length"),
            *(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])
              for text in (left, right)),
        ])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        result = translator.translate_text("French", source, "src/guide.md", "test-model", client=client)
        self.assertEqual(result, left + "  " + right)
        self.assertEqual(create.call_count, 3)

    def test_context_error_keeps_an_indivisible_formatted_paragraph(self):
        source = "Consult [the library](library.md). The reading room is upstairs."
        create = Mock(side_effect=RuntimeError("maximum context length"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with self.assertRaisesRegex(RuntimeError, "no safe Markdown boundary"):
            translator.translate_text("French", source, "src/guide.md", "test-model", client=client)
        create.assert_called_once()

    def test_oversized_indivisible_table_is_not_retried_as_broken_rows(self):
        source = "| Name | Value |\n| --- | --- |\n| First | One |\n| Second | Two |\n"
        create = Mock(side_effect=RuntimeError("maximum context length"))
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with self.assertRaisesRegex(RuntimeError, "no safe Markdown boundary"):
            translator.translate_text("French", source, "src/guide.md", "test-model", client=client)
        create.assert_called_once()

    def test_truncated_output_retries_as_smaller_markdown_blocks(self):
        source = "First paragraph.\n\nSecond paragraph.\n"
        def choice(value, reason):
            return SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content=value), finish_reason=reason)
            ])
        create = Mock(side_effect=[
            choice("Premier", "length"),
            choice("Premier paragraphe.", "stop"),
            choice("Deuxième paragraphe.", "stop"),
        ])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        result = translator.translate_text("French", source, "src/guide.md", "test-model", client=client)
        self.assertEqual(result, "Premier paragraphe.\n\nDeuxième paragraphe.\n")
        self.assertEqual(create.call_count, 3)

    def test_empty_or_incomplete_model_responses_use_the_existing_retry_budget(self):
        valid = SimpleNamespace(choices=[
            SimpleNamespace(message=SimpleNamespace(content="Consultez le guide."), finish_reason="stop"),
        ])
        for incomplete in (
            SimpleNamespace(choices=[]),
            SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")]),
            SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content=[]), finish_reason="stop"),
            ]),
        ):
            with self.subTest(incomplete=incomplete):
                create = Mock(side_effect=[incomplete, valid])
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
                result = translator.translate_text("French", "Read the guide.", "src/guide.md", "fixture", client=client)
                self.assertEqual(result, "Consultez le guide.")
                self.assertEqual(create.call_count, 2)

    def test_reported_api_usage_includes_discarded_responses(self):
        usage = SimpleNamespace(
            prompt_tokens=40,
            completion_tokens=20,
            total_tokens=60,
            prompt_tokens_details=SimpleNamespace(cached_tokens=10),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=3),
        )
        incomplete = SimpleNamespace(model="fixture-snapshot", usage=usage, choices=[])
        valid = SimpleNamespace(model="fixture-snapshot", usage=usage, choices=[
            SimpleNamespace(message=SimpleNamespace(content="Consultez le guide."), finish_reason="stop"),
        ])
        create = Mock(side_effect=[incomplete, valid])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with patch("builtins.print") as output:
            result = translator.translate_text("French", "Read the guide.", "src/guide.md", "fixture", client=client)
        self.assertEqual(result, "Consultez le guide.")
        expected = {
            "language": "French", "path": "src/guide.md", "model": "fixture-snapshot",
            "prompt_tokens": 40, "completion_tokens": 20, "total_tokens": 60,
            "cached_prompt_tokens": 10, "reasoning_tokens": 3,
        }
        records = [json.loads(call.args[0].removeprefix("Translation API usage "))
                   for call in output.call_args_list]
        self.assertEqual(records, [expected, expected])

    def test_persistent_empty_output_or_refusal_leaves_the_previous_translation_intact(self):
        for response, attempts, problem in (
            (SimpleNamespace(choices=[]), 3, "incomplete translation after retries"),
            (SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content="Partial output", refusal="declined"), finish_reason="stop"),
            ]), 1, "declined by the translation model"),
            (SimpleNamespace(choices=[
                SimpleNamespace(message=SimpleNamespace(content="Partial output"), finish_reason="content_filter"),
            ]), 1, "declined by the translation model"),
        ):
            with self.subTest(problem=problem), tempfile.TemporaryDirectory() as directory:
                origin = Path(directory) / "source.md"
                localized = Path(directory) / "translated.md"
                origin.write_bytes(b"Read the library guide.\n")
                previous = b"Version precedente\n"
                localized.write_bytes(previous)
                create = Mock(return_value=response)
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
                with patch.object(translator, "reportTokens", return_value=1):
                    with self.assertRaisesRegex(RuntimeError, problem):
                        translator.translate_file("French", origin, localized, "fixture", client, branch="fr")
                self.assertEqual(localized.read_bytes(), previous)
                self.assertEqual(create.call_count, attempts)

    def test_summary_refuses_copied_labels_even_if_punctuation_changes(self):
        with patch.object(translator, "translate_text", return_value="# 1. WELCOME.") as translate:
            with self.assertRaisesRegex(RuntimeError, "untranslated navigation labels"):
                translator.translate_summary("French", "# Summary\n\n# Welcome!\n", None, "gpt-4o", None)
        self.assertEqual(translate.call_count, 3)

    def test_same_language_does_not_require_rewriting_code_or_proper_names(self):
        english = "This is the original message. The report shows how to update your account. " * 10
        french = "Ce document explique comment consulter votre compte et mettre à jour vos coordonnées. " * 10
        code = "\n\n```text\n" + english + "\n```"
        self.assertFalse(translator.copied_prose(french + code, french + code))
        self.assertFalse(translator.wrong_language(french + code, "fr"))
        self.assertTrue(translator.wrong_language(french, "pt"))

    def test_mixed_prose_detects_english_sentence_inside_a_translated_paragraph(self):
        copied = "This guide contains the information that you need before you can finish the setup."
        source = f"Welcome to our guide. {copied}"
        localized = f"Bienvenue dans notre guide. {copied}"
        self.assertFalse(translator.copied_prose(source, localized))
        self.assertTrue(copied_sentence(source, localized))
        self.assertFalse(copied_sentence(source, "Bienvenue.\n\n```text\n" + copied + "\n```"))

    def test_language_checks_distinguish_identifier_lists_from_prose(self):
        names = "\\\n".join((
            "activity_by_account_and_region",
            r"x$summary\_of\_active\_sessions",
            "last_message_for_each_user",
            "jobs_created_in_the_last_hour",
        ))
        english = "Open the report to see which account owns the activity_by_account_and_region table."
        french = "Ouvrez le rapport pour voir quel compte possède la table activity_by_account_and_region."
        source = f"{english}\n\n{names}\n"
        translated = f"{french}\n\n{names}\n"
        self.assertFalse(translator.copied_prose(source, translated))
        self.assertFalse(copied_sentence(source, translated))
        self.assertFalse(translator.copied_prose(names, names))
        self.assertTrue(translator.copied_prose(source, source))
        self.assertTrue(copied_sentence(source, source))

    def test_copied_prose_skips_wrapped_paragraphs_containing_only_inline_code(self):
        sample = ('``Write the original message to the output file, and then reopen the\n'
                  'configuration file to confirm that the data has not changed.``')
        source = f"Open the report.\n\n{sample}\n"
        localized = f"Ouvrez le rapport.\n\n{sample}\n"
        self.assertFalse(translator.copied_prose(source, localized))
        self.assertFalse(copied_sentence(source, localized))
        self.assertFalse(markdown_problems(source, localized))
        changed_code = localized.replace("the output file", "an empty file")
        self.assertIn(translator.CHANGED_INLINE_CODE, markdown_problems(source, changed_code))

        copied = "The report is in the archive and it must be reviewed before the next meeting.\n"
        self.assertTrue(translator.copied_prose(source + "\n" + copied, localized + "\n" + copied))
        self.assertTrue(copied_sentence(source + "\n" + copied, localized + "\n" + copied))

    def test_plain_query_example_is_preserved_and_excluded_from_reader_prose(self):
        query = "- category=in=(fiction,history) and (author=='Nella Larsen' or editor==*Lee) and year>=1990"
        prose = "Read the library notice before you send the collection back to the main desk."
        source = f"{query}\n\n{prose}\n"
        localized = f"{query}\n\nLisez le règlement avant de rapporter les livres à l’accueil.\n"
        self.assertFalse(translator.copied_prose(source, localized))
        self.assertFalse(copied_sentence(source, localized))
        self.assertEqual(copied_english_prose_locations(source, localized), [])
        self.assertEqual(copied_english_prose_locations(source, source), [{"line": 3, "end_line": 3}])
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertIn(translator.CHANGED_INLINE_CODE, markdown_problems(source, localized.replace(">=1990", ">=2000")))

    def test_prose_containing_a_query_is_still_reader_text(self):
        source = "- category=in=(fiction,history) and year>=1990 and read the notice before you return the books.\n"
        self.assertTrue(copied_english_prose_locations(source, source))

    def test_formal_grammar_can_be_preserved_beside_translated_prose(self):
        grammar = "\\\n".join((
            "**Expression** = left and right / left or right",
            "**Left** = ( symbol )",
            "**Right** = argument / item",
            "**Symbol** = name",
        )) + "\\\n"
        english = "Read these examples to learn which values you can use in your report."
        french = "Lisez ces exemples pour savoir quelles valeurs utiliser dans votre rapport."
        for eol in ("\n", "\r\n"):
            for separator in ("\n", "\n\n"):
                with self.subTest(eol=repr(eol), separator=repr(separator)):
                    source = (grammar + separator + english).replace("\n", eol)
                    localized = (grammar + separator + french).replace("\n", eol)
                    self.assertFalse(translator.copied_prose(source, localized))
                    self.assertFalse(copied_sentence(source, localized))
                    self.assertFalse(copied_english_prose_locations(source, localized))
                    self.assertTrue(copied_english_prose_locations(source, source))

    def test_labeled_sentences_with_hard_breaks_still_count_as_prose(self):
        text = "\\\n".join((
            "**Account** = Sign in to your account.",
            "**Address** = Update the address where you receive this notice.",
            "**Report** = Keep your report where you can find it.",
        )) + "\\\n"
        self.assertTrue(translator.copied_prose(text, text))
        self.assertTrue(copied_english_prose_locations(text, text))
        lowercase = text.lower().replace(".", "")
        self.assertTrue(translator.copied_prose(lowercase, lowercase))
        self.assertTrue(copied_english_prose_locations(lowercase, lowercase))

    def test_language_checks_preserve_exact_standalone_bibliography_titles(self):
        title = "How you can renew the books you borrowed from your local library"
        link = f"[{title}](https://example.test/reading-guide)"
        footnote = "<sup>[[3]](#references)</sup>"
        citation = f"- {link} {footnote}\n"
        references = f"\n## References\n\n- [3] {link}\n"
        english = "Read these resources before returning the book to your local library."
        french = "Consultez ces ressources avant de rapporter le livre à votre bibliothèque locale."

        def outcomes(line, footer):
            source = f"{english}\n\n{line}{footer}"
            localized = f"{french}\n\n{line}{footer}"
            return translator.copied_prose(source, localized), copied_sentence(source, localized)

        self.assertEqual(outcomes(citation, references), (False, False))
        self.assertEqual(outcomes(citation, references.replace("[3]", "[4]")), (True, True))
        self.assertEqual(outcomes(citation, references.replace("reading-guide", "another-guide")), (True, True))
        self.assertEqual(outcomes(citation, references.replace(title, "Library information")), (True, True))
        self.assertEqual(outcomes(f"- Read {link} for more details. {footnote}\n", references), (True, True))

    def test_mixed_prose_detects_a_short_complete_english_sentence(self):
        copied = "You can return the guide to the front desk."
        rest = "Fill out the form if you need another copy of your library card."
        localized = "Remplissez le formulaire pour demander un autre exemplaire de votre carte de bibliothèque."
        source = f"{copied}\n\n{rest}\n"
        target = f"{copied}\n\n{localized}\n"
        self.assertFalse(translator.copied_prose(source, target))
        self.assertTrue(copied_sentence(source, target))
        for preserved in (f"> {copied}\n", f"```text\n{copied}\n```\n"):
            self.assertFalse(copied_sentence(source, f"{preserved}\n{localized}\n"))
        name = "National Association for the Library Archive and Reading Room"
        self.assertFalse(copied_sentence(f"{name}\n{rest}", f"{name}\n{localized}"))

    def test_mixed_prose_detects_copied_english_between_local_sentence_marks(self):
        copied = "You can find the reading guide in your local library"
        source = f"{copied}."
        for output in (
            f"这是引言。{copied}。请开始阅读。",
            f"यह परिचय है।{copied}।इसका उपयोग करें।",
        ):
            with self.subTest(output=output):
                self.assertTrue(copied_sentence(source, output))
        localized = "这是引言。您可以在当地的图书馆找到阅读指南。请开始阅读。"
        self.assertFalse(copied_sentence(source, localized))

    def test_mixed_prose_detects_a_copied_sentence_across_soft_wrapping(self):
        first = "This guide contains the information that"
        last = "you need before you can finish the setup."
        plain_source = f"Welcome to our guide. {first} {last}"
        wrapped_source = f"Welcome to our guide. {first}\n{last}"
        plain_translation = f"Bienvenue. {first} {last}"
        wrapped_translation = f"Bienvenue. {first}\n{last}"
        for source, translated in (
            (plain_source, wrapped_translation),
            (wrapped_source, plain_translation),
            (wrapped_source, wrapped_translation),
        ):
            with self.subTest(source=source, translated=translated):
                self.assertFalse(translator.copied_prose(source, translated))
                self.assertTrue(copied_sentence(source, translated))

        self.assertFalse(copied_sentence(plain_source, f"- {first}\n- {last}"))
        self.assertFalse(copied_sentence(plain_source, f"> {first}\n> {last}"))
        another = f"Bienvenue. {first}  \n{last}\nSuite du guide."
        self.assertFalse(copied_sentence(plain_source, another))

    def test_language_checks_ignore_indented_code_and_quotation_continuations(self):
        english = (
            "The library has a reading room where you can sit while you review the book. "
            "When you have finished, you should return the book to the shelf and ask the staff "
            "for help if you are uncertain about where it belongs."
        )
        code = f"    {english}\n"
        self.assertFalse(translator.copied_prose(f"Library\n\n{code}", f"Bibliothèque\n\n{code}"))
        self.assertFalse(copied_sentence(english, f"Bibliothèque\n\n{code}"))
        self.assertEqual(suspected_english_blocks(f"Bibliothèque\n\n{english}"), 1)
        for quote in (f"> Original quotation\n{english}", f"<blockquote>{english}</blockquote>"):
            with self.subTest(quote=quote):
                self.assertFalse(copied_sentence(english, quote))
                self.assertEqual(suspected_english_blocks(f"Bibliothèque\n\n{quote}"), 0)

    def test_markdown_checks_accept_localized_text_and_flag_structural_regressions(self):
        source = (
            "## Your receipt {#receipt .section}\n\n"
            "View the [instructions](guide(v2).md#steps) using `--help`.\n\n"
            "Open [the receipt][receipt].\n\n[receipt]: receipt.pdf\n"
        )
        localized = (
            "## Votre reçu {#receipt .section}\n\n"
            "Consultez le [guide](guide(v2).md#steps) avec `--help`.\n\n"
            "Ouvrez [le reçu][receipt].\n\n[receipt]: receipt.pdf\n"
        )
        self.assertEqual(markdown_problems(source, localized), [])
        for old, new, expected in [
            ("#receipt .section", "#recu .section", "changed link, image, or HTML anchor targets"),
            ("guide(v2).md#steps", "guide(v3).md#steps", "changed link, image, or HTML anchor targets"),
            ("receipt.pdf", "recu.pdf", "changed link, image, or HTML anchor targets"),
            ("`--help`", "`--aide`", "changed inline or indented code"),
            ("Ouvrez [le reçu][receipt].\n\n", "", "missing Markdown sections, paragraphs, list entries, or table cells"),
        ]:
            with self.subTest(old=old):
                self.assertIn(expected, markdown_problems(source, localized.replace(old, new)))

    def test_markdown_footnotes_keep_targets_when_translating_link_labels(self):
        source = "Read the documentation[^1].\n\n[^1]: [Service agents](https://example.com/agents)\n"
        localized = "Lies die Dokumentation[^1].\n\n[^1]: [Dienst-Agenten](https://example.com/agents)\n"
        self.assertEqual(markdown_problems(source, localized), [])
        for broken in (
            localized.replace("https://example.com/agents", "https://example.com/other"),
            localized.replace("[^1]", "[^2]"),
            localized.replace("Dokumentation[^1]", "Dokumentation"),
        ):
            with self.subTest(broken=broken):
                self.assertIn("changed link, image, or HTML anchor targets", markdown_problems(source, broken))

    def test_markdown_checks_detect_swapped_inline_elements_with_equal_counts(self):
        source = (
            "# Forms\n\n"
            "Fetch the [application](apply.pdf) with `fetch`.\n\n"
            "Send the [receipt](receipt.pdf) with `send`.\n"
        )
        translated = (
            "# Formulaires\n\n"
            "Téléchargez la [demande](apply.pdf) avec `fetch`.\n\n"
            "Envoyez le [reçu](receipt.pdf) avec `send`.\n"
        )
        self.assertEqual(markdown_problems(source, translated), [])
        links_swapped = translated.replace("apply.pdf", "TEMP").replace("receipt.pdf", "apply.pdf").replace("TEMP", "receipt.pdf")
        code_swapped = translated.replace("`fetch`", "TEMP").replace("`send`", "`fetch`").replace("TEMP", "`send`")
        for variant in (links_swapped, code_swapped):
            self.assertEqual(markdown_problems(source, variant), ["moved Markdown links, images, or inline code"])

    def test_markdown_checks_preserve_raw_html_content_positions(self):
        source = (
            '## Forms\n\n'
            '<div><a href="form.pdf" id="form">Get the form</a></div>\n\n'
            'Download with <code>fetch</code>.\n\n'
            '## Receipts\n\n'
            '<div><a href="receipt.pdf" id="receipt">Get the receipt</a></div>\n\n'
            'Submit with <code>send</code>.\n'
        )
        translated = (source.replace("Forms", "Formulaires").replace("Receipts", "Reçus")
                      .replace("Get the form", "Obtenir le formulaire").replace("Get the receipt", "Obtenir le reçu")
                      .replace("Download with", "Téléchargez avec").replace("Submit with", "Envoyez avec")
                      .replace('href="form.pdf" id="form"', 'id="form" href="form.pdf"'))
        self.assertEqual(markdown_problems(source, translated), [])
        with_alias = translated.replace(
            "## Formulaires", '## Formulaires\n\n<span class="translation-source-anchor" id="forms"></span>',
        )
        self.assertEqual(markdown_problems(source, with_alias, allow_source_aliases=True), [])
        for old, new in (("form.pdf", "receipt.pdf"), ("fetch", "send")):
            with self.subTest(old=old):
                swapped = translated.replace(old, "TEMP").replace(new, old).replace("TEMP", new)
                self.assertEqual(markdown_problems(source, swapped), ["moved HTML links, images, anchors, or code"])
        moved = translated.replace(
            "Téléchargez avec <code>fetch</code>.\n\n## Reçus",
            "## Reçus\n\nTéléchargez avec <code>fetch</code>.",
        )
        self.assertIn("moved HTML links, images, anchors, or code", markdown_problems(source, moved))

    def test_markdown_checks_detect_missing_prose_inside_raw_html(self):
        source = (
            '<details><summary>Library hours</summary>\n'
            '<p>Check your local branch for updated hours.</p>\n'
            '<ul><li>Use <code>hours.log</code> for last week.</li></ul>\n'
            '<p><code>hours.csv</code></p>\n'
            '</details>\n'
        )
        translated = (source.replace("Library hours", "Horaires de la bibliothèque")
                      .replace("Check your local branch for updated hours.", "Vérifiez les horaires de votre bibliothèque.")
                      .replace("Use ", "Utilisez ").replace(" for last week.", " pour la semaine dernière."))
        self.assertEqual(markdown_problems(source, translated), [])
        for broken in (
            translated.replace("Vérifiez les horaires de votre bibliothèque.", "…"),
            translated.replace("<p>Vérifiez les horaires de votre bibliothèque.</p>\n", ""),
            translated.replace("Utilisez ", "").replace(" pour la semaine dernière.", ""),
        ):
            self.assertEqual(markdown_problems(source, broken), ["missing prose in HTML paragraphs or list items"])

    def test_copied_action_link_labels_are_detected_in_raw_html_and_markdown(self):
        source = (
            '<div><a href="guide.html"><strong>Read</strong> more</a></div>\n\n'
            'See <a href="details.html">Continue reading</a> or [back to top](#top).\n\n'
            '<a href="sample.html"><code>Read more</code></a> and '
            '<a href="literal.html">`Read more`</a>.\n'
        )
        localized = (source.replace('>Read</strong> more', '>En savoir</strong> plus')
                     .replace('>Continue reading<', '>Continuer la lecture<')
                     .replace('[back to top]', '[Retour en haut]'))
        self.assertEqual(copied_reader_labels(source, source, "fr"), {"link_labels": 3})
        self.assertEqual(copied_reader_labels(source, localized, "fr"), {})
        self.assertEqual(markdown_problems(source, localized), [])

    def test_short_english_table_headers_are_detected_without_flagging_names_or_code(self):
        source = ('| **Shared Resources** | Billing Information | `event type` | CloudTrail |\n'
                  '| --- | --- | --- | --- |\n| Read only | No access | Name | AWS |\n')
        mixed = source.replace('Read only', 'केवल पठन').replace('No access', 'पहुँच नहीं')
        localized = mixed.replace('Shared Resources', 'साझा संसाधन').replace('Billing Information', 'बिलिंग जानकारी')
        self.assertEqual(copied_reader_labels(source, mixed, "hi"), {"table_headers": 2})
        self.assertEqual(copied_reader_labels(source, localized, "hi"), {})
        self.assertEqual(markdown_problems(source, localized), [])

    def test_copied_raw_html_table_cells_are_found_inside_nested_tags(self):
        source = (
            '<table><tr><th>Name</th><th>Description</th></tr>\n'
            '<tr><td>kAuthorizationComment</td><td><p>Specify some <em>extra</em> comments on the right</p></td></tr>\n'
            '<tr><td>Marshal (Ruby)</td><td><code>Marshal.load(data)</code> runs the gadget chain</td></tr>\n'
            '<tr><td>lorem</td><td>"Lorem", "ipsum", "dolor", "sit", "amet", "elit."</td></tr>\n'
            '</table>\n\n'
            '<!-- <table><tr><td>A comment that readers never see on the page</td></tr></table> -->\n\n'
            '```html\n<table><tr><td>Sample markup that stays the same in every language</td></tr></table>\n```\n'
        )
        localized = source.replace('Specify some <em>extra</em> comments on the right',
                                   'Indiquez des commentaires <em>supplémentaires</em> sur le droit')
        localized = localized.replace('runs the gadget chain', 'exécute la chaîne de gadgets')
        self.assertEqual(copied_html_table_cells(source, source), {"cells": 2, "lines": [2, 3]})
        self.assertEqual(copied_html_table_cells(source, localized), {})
        partial = source.replace('runs the gadget chain', 'exécute la chaîne de gadgets')
        self.assertEqual(copied_html_table_cells(source, partial), {"cells": 1, "lines": [2]})

    def test_audit_table_reports_untranslated_logging_headers(self):
        source = (
            "| Action | Audit service/method | Logged by default? | `Log type` |\n"
            "| --- | --- | --- | --- |\n"
            "| Open guide | Library | Yes | `library.read` |\n"
        )
        mixed = source.replace("Open guide", "Ouvrir le guide").replace("Library", "Bibliothèque").replace("Yes", "Oui")
        localized = (mixed.replace("Audit service/method", "Service ou méthode d’audit")
                     .replace("Logged by default?", "Journalisé par défaut ?"))
        self.assertEqual(copied_reader_labels(source, mixed, "fr"), {"table_headers": 2})
        self.assertEqual(copied_reader_labels(source, localized, "fr"), {})
        self.assertEqual(markdown_problems(source, localized), [])

    def test_runtime_defaults_table_catches_partly_translated_headers(self):
        source = (
            "| Runtime / platform | Default state | Default behavior | Common manual weakening |\n"
            "| --- | --- | --- | --- |\n"
            "| Platform | Enabled | Runs normally | None |\n"
        )
        mixed = (source.replace("Default state", "既定の状態").replace("Default behavior", "既定の動作")
                 .replace("| Platform | Enabled | Runs normally | None |", "| プラットフォーム | 有効 | 通常動作 | なし |"))
        localized = (mixed.replace("Runtime / platform", "ランタイム／プラットフォーム")
                     .replace("Common manual weakening", "保護を弱める一般的な手動設定"))
        self.assertEqual(copied_reader_labels(source, mixed, "ja"), {"table_headers": 2})
        self.assertEqual(copied_reader_labels(source, localized, "ja"), {})
        self.assertEqual(markdown_problems(source, localized), [])

    def test_short_english_table_permissions_are_detected_without_flagging_literals(self):
        source = (
            "| Role | Permissions | Example value |\n"
            "| --- | --- | --- |\n"
            "| Owner | Full access | `No access` |\n"
            "| Viewer | **Read only** | `Full access` |\n"
        )
        mixed = source.replace("Role | Permissions | Example value", "Rôle | Autorisations | Valeur d’exemple")
        mixed = mixed.replace("**Read only**", "**Read-only**")
        self.assertEqual(copied_reader_labels(source, mixed, "fr"), {"table_permissions": 2})
        localized = mixed.replace(" | Full access |", " | Accès complet |").replace("**Read-only**", "**Lecture seule**")
        self.assertEqual(copied_reader_labels(source, localized, "fr"), {})
        self.assertEqual(markdown_problems(source, localized), [])

    def test_markdown_allows_inline_code_to_follow_translated_word_order(self):
        source = "Use `small` instead of `large` for the [preview](preview.md).\n"
        localized = "À la place de `large`, utilisez `small` pour l’[aperçu](preview.md).\n"
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(markdown_problems(source, localized.replace("`small`", "`medium`")), [
            "changed inline or indented code",
        ])
        for source, localized in (
            (source, "Pour l’[aperçu](preview.md), utilisez `small` à la place de `large`.\n"),
            ("See [`small`](preview.md) and `large`.\n", "Voir [`large`](preview.md) et `small`.\n"),
            ("`small`, `large`\n", "`large`, `small`\n"),
        ):
            self.assertEqual(markdown_problems(source, localized), ["moved Markdown links, images, or inline code"])

    def test_markdown_allows_translated_word_order_inside_prose_table_cells(self):
        source = (
            "| Action | Arguments |\n| --- | --- |\n"
            "| Use `small` instead of `large` | `preview`, `draft` |\n"
        )
        localized = (
            "| Action | Arguments |\n| --- | --- |\n"
            "| À la place de `large`, utilisez `small` | `preview`, `draft` |\n"
        )
        self.assertEqual(markdown_problems(source, localized), [])
        for invalid in (
            localized.replace("`preview`, `draft`", "`draft`, `preview`"),
            localized.replace("`small` | `preview`", "`preview` | `small`"),
        ):
            self.assertEqual(markdown_problems(source, invalid), ["moved Markdown links, images, or inline code"])

    def test_markdown_checks_preserve_translated_alternative_text_tooltips_and_labels(self):
        source = (
            '![Map of the building](map.png "View the map") and [directions](guide.md "Open the guide").\n\n'
            '![A waiting room][room]\n\n[room]: room.png "Room preview"\n\n'
            '<img src="door.png" alt="Front entrance">\n\n'
            '<a href="rooms.html" aria-label="List of rooms">Rooms</a>\n\n![](decoration.png)\n'
        )
        localized = (
            '![Plan du bâtiment](map.png "Voir le plan") et [itinéraire](guide.md "Ouvrir le guide").\n\n'
            '![Une salle d’attente][room]\n\n[room]: room.png "Aperçu de la salle"\n\n'
            '<img src="door.png" alt="Entrée principale">\n\n'
            '<a href="rooms.html" aria-label="Liste des salles">Salles</a>\n\n![](decoration.png)\n'
        )
        self.assertEqual(markdown_problems(source, localized), [])
        for removed in (
            'Plan du bâtiment', 'Voir le plan', ' "Ouvrir le guide"', 'Une salle d’attente',
            ' "Aperçu de la salle"', 'Entrée principale', ' aria-label="Liste des salles"',
        ):
            with self.subTest(removed=removed):
                self.assertEqual(
                    markdown_problems(source, localized.replace(removed, "")),
                    ["missing image alternative text, tooltip, or accessible label"],
                )

    def test_copied_labels_flag_descriptions_and_preserve_product_names(self):
        original = (
            '![Library logo](logo.svg) ![BookStack](wordmark.svg)\n\n'
            '<a href="rooms.html" aria-label="See the list of available rooms">Rooms</a>\n\n'
            '[Map][map] and `![Library logo](sample.svg)`\n\n'
            '[map]: rooms.png "Open the map of the building"\n'
        )
        mixed = original.replace('>Rooms<', '>열람실<').replace('[Map]', '[지도]')
        self.assertEqual(copied_reader_labels(original, mixed, "ko"), {
            "image_alternative_text": 1, "accessible_labels": 1, "tooltips": 1,
        })
        self.assertEqual(copied_reader_labels(original, mixed, "fr"), {"accessible_labels": 1, "tooltips": 1})
        localized = (mixed.replace('Library logo](logo.svg)', '도서관 로고](logo.svg)')
                     .replace('See the list of available rooms', '이용할 수 있는 열람실 목록')
                     .replace('Open the map of the building', '건물 지도 열기'))
        self.assertEqual(copied_reader_labels(original, localized, "ko"), {})
        self.assertEqual(markdown_problems(original, localized), [])

    def test_url_only_image_alternative_text_is_not_english_prose(self):
        source = (
            "![https://example.org/how-to-read-the-status-of-the-service.png](status.png)\n"
            "![Diagram of the status of the service](diagram.png)\n"
        )
        self.assertEqual(copied_reader_labels(source, source, "vi"), {"image_alternative_text": 1})
        localized = source.replace("Diagram of the status of the service", "Sơ đồ trạng thái dịch vụ")
        self.assertEqual(copied_reader_labels(source, localized, "vi"), {})
        self.assertEqual(markdown_problems(source, localized), [])

    def test_markdown_checks_preserve_disclosure_labels_and_figure_captions(self):
        source = (
            '<details><summary>Support <strong>HackTricks</strong></summary></details>\n\n'
            '<figure><figcaption>Open the <em>map of the building</em></figcaption></figure>\n'
        )
        localized = source.replace('Support ', 'Soutenir ').replace(
            'Open the <em>map of the building</em>', 'Consultez le <em>plan du bâtiment</em>'
        )
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(copied_reader_labels(source, source, "fr"), {"disclosure_labels": 1, "figure_captions": 1})
        self.assertEqual(copied_reader_labels(source, localized, "fr"), {})
        hindi = '<details><summary>HackTricks को support करें</summary></details>'
        self.assertEqual(copied_reader_labels(source, hindi, "hi"), {"disclosure_labels": 1})
        self.assertIn("missing figure caption or disclosure label", markdown_problems(
            source, localized.replace('Consultez le <em>plan du bâtiment</em>', ' '),
        ))
        self.assertIn("missing figure caption or disclosure label", markdown_problems(
            source, localized.replace('Soutenir <strong>HackTricks</strong>', ''),
        ))

    def test_copied_example_disclosure_prefix_and_short_headings(self):
        source = (
            "# Unsupervised Learning Algorithms\n\n## Assumptions and Limitations\n\n"
            "<details><summary>Example -- Reading room</summary></details>\n"
        )
        mixed = source.replace("Example -- Reading room", "Example : Salle de lecture")
        self.assertEqual(copied_heading_count(source, mixed, "fr"), 2)
        self.assertEqual(copied_reader_labels(source, mixed, "fr"), {"disclosure_labels": 1})
        localized = (mixed.replace("Unsupervised Learning Algorithms", "Algorithmes d’apprentissage non supervisé")
                     .replace("Assumptions and Limitations", "Hypothèses et limites")
                     .replace("Example :", "Exemple :"))
        self.assertEqual(copied_reader_labels(source, localized, "fr"), {})
        self.assertEqual(copied_heading_count(source, localized, "fr"), 0)

    def test_path_headings_stay_unchanged(self):
        source = "# Tomcat\n\n### /examples\n\nText.\n\n### Examples\n\nMore.\n"
        localized = "# Tomcat\n\n### /examples\n\nTexte.\n\n### Exemples\n\nPlus.\n"
        self.assertEqual(copied_heading_count(source, localized, "fr"), 0)
        self.assertEqual(copied_heading_count(source, localized.replace("Exemples", "Examples"), "fr"), 1)

    def test_copied_technical_example_headings_require_translation(self):
        source = (
            "# Neural Networks\n\n## PyTorch\n\n### CNN Code training example\n\n"
            "### Transformer Architecture <sup>[[1]](#references)</sup>\n"
        )
        copied = source.replace("Neural Networks", "Réseaux de neurones")
        self.assertEqual(copied_heading_count(source, copied, "fr"), 2)
        localized = copied.replace("CNN Code training example", "Exemple d’entraînement d’un CNN").replace(
            "Transformer Architecture", "Architecture Transformer",
        )
        self.assertEqual(copied_heading_count(source, localized, "fr"), 0)
        self.assertEqual(markdown_problems(source, localized), [])

    def test_url_path_headings_stay_unchanged(self):
        # Tomcat chapter: "### /examples" is the path of the example apps. Every
        # locale keeps it, so it must not count as an untranslated heading.
        source = "# Tomcat\n\n### /examples\n\nText.\n\n### /manager/html\n\n### Examples\n"
        localized = source.replace("Text.", "Texto.").replace("### Examples", "### Ejemplos")
        self.assertEqual(copied_heading_count(source, localized, "es"), 0)
        self.assertEqual(copied_heading_count(source, localized.replace("Ejemplos", "Examples"), "es"), 1)
        # Only a whole path is a literal. English after a symbol still counts.
        for heading in ("(Examples)", '"Examples"', "→ Examples", "🔥 Examples"):
            copied = f"# Tomcat\n\n### {heading}\n\nTexto.\n"
            self.assertEqual(copied_heading_count(copied, copied, "es"), 1, heading)

    def test_source_heading_check_ignores_protected_examples(self):
        source = (
            "# Valid heading\r\n\r\n###\u00a0Reading room\r\n\r\n"
            "> ####\u202fLibrary hours\r\n\r\n"
            "```md\r\n###\u00a0Fenced example\r\n```\r\n\r\n"
            "    ###\u00a0Indented example\r\n\r\n"
            "`Multiline sample:\r\n###\u00a0Inline code example`\r\n"
        )
        self.assertEqual(malformed_heading_lines(source), [3, 5])
        self.assertEqual(malformed_heading_lines(source.replace("###\u00a0Reading", "### Reading")
                                                .replace("####\u202fLibrary", "#### Library")), [])

    def test_markdown_preserves_disclosure_wrappers_and_settings(self):
        source = (
            '<details open name="rooms">\n<summary>Reading room</summary>\n\n'
            'Open on Saturdays.\n\n</details>\n'
        )
        localized = (
            '<details name=rooms open="">\n<summary>Salle de lecture</summary>\n\n'
            'Ouverte le samedi.\n\n</details>\n'
        )
        self.assertEqual(markdown_problems(source, localized), [])
        for changed in (
            localized.replace(' open=""', ''),
            localized.replace('name=rooms', 'name=hours'),
            localized.replace('<details name=rooms open="">\n', '').replace('</details>\n', ''),
        ):
            with self.subTest(changed=changed):
                self.assertIn("changed HTML disclosure structure or settings", markdown_problems(source, changed))

    def test_markdown_rejects_a_literal_fence_that_stops_rendering_as_code(self):
        source = '<details>\n<summary>Reading room</summary>\n\n```text\nSaturday\n```\n</details>\n'
        translated = source.replace('Reading room', 'Salle de lecture')
        broken = translated.replace('</summary>\n\n', '</summary>\n', 1)
        self.assertEqual(translator.fenced_code_blocks(source), translator.fenced_code_blocks(broken))
        self.assertEqual(markdown_problems(source, translated), [])
        self.assertEqual(markdown_problems(source, broken), ["changed rendered Markdown code fences"])

    def test_markdown_rejects_fences_moved_between_list_items_quotes_or_sections(self):
        for before, after, fence in (
            ("- Read on site.\n", "- Borrow a copy.\n", "  ```text\n  Saturday\n  ```\n"),
            ("> Read on site.\n", "> Borrow a copy.\n", "> ```text\n> Saturday\n> ```\n"),
            ("## Reading room\n", "## Borrowing\n", "```text\nSaturday\n```\n"),
        ):
            with self.subTest(before=before):
                # A prefixed blank line keeps a fenced block inside its quote.
                separator = ">\n" if before.startswith(">") else "\n"
                source = f"{before}{separator}{fence}\n{after}"
                localized = source.replace("Read on site.", "Consultez sur place.").replace(
                    "Borrow a copy.", "Empruntez un exemplaire."
                ).replace("Reading room", "Salle de lecture").replace("Borrowing", "Emprunt")
                broken = localized.replace(separator + fence + "\n", "\n") + separator + fence
                self.assertEqual(translator.fenced_code_blocks(source), translator.fenced_code_blocks(broken))
                self.assertEqual(markdown_problems(source, localized), [])
                self.assertEqual(markdown_problems(source, broken), ["moved rendered Markdown code fences"])

    def test_markdown_attributes_shifted_fence_ordinals_to_changed_structure(self):
        section = "## Horaires\n\n"
        item = "- Ouverture\n\n  ```text\n  Saturday\n  ```\n"
        source = section + item
        for addition, expected in (
            ("## Informations\n\n", "changed Markdown heading order or nesting"),
            ("- Fermeture\n\n", "changed Markdown lists, block quotes, tables, or thematic breaks"),
        ):
            with self.subTest(addition=addition):
                localized = section + addition + item
                self.assertEqual(translator.fenced_code_blocks(source), translator.fenced_code_blocks(localized))
                problems = markdown_problems(source, localized)
                self.assertIn(expected, problems)
                self.assertNotIn("moved rendered Markdown code fences", problems)
                self.assertNotIn("changed rendered Markdown code fences", problems)

    def test_markdown_identifies_disclosures_swallowed_by_a_misparsed_fence(self):
        source = (
            '<details>\n<summary>Reading room</summary>\n\n```text\nSaturday\n\n```\n\n</details>\n\n'
            '<details>\n<summary>Borrowing</summary>\n\nBring your library card.\n\n</details>\n'
        )
        translated = source.replace('Reading room', 'Salle de lecture').replace('Borrowing', 'Emprunt')
        broken = translated.replace('</summary>\n\n```text', '</summary>\n```text', 1)
        self.assertEqual(fenced_reader_label_deficit(source, translated), {})
        self.assertEqual(fenced_reader_label_deficit(source, broken), {"summary": 1})
        self.assertIn("figure caption or disclosure label moved into a code fence", markdown_problems(source, broken))
        example = '```html\n<summary>Sample HTML</summary>\n```\n'
        self.assertEqual(fenced_reader_label_deficit(source, translated + example), {})

    def test_markdown_allows_adjacent_emphasis_to_merge_without_losing_formatting(self):
        source = "Give the **ORIGINAL** **AUTHORS** all the **credit**.\n\n*Read* *more*.\n"
        localized = "Attribuez tout le **mérite** aux **AUTEURS ORIGINAUX**.\n\n*En savoir plus*.\n"
        self.assertEqual(markdown_problems(source, localized), [])
        reordered = localized.replace("**AUTEURS ORIGINAUX**", "**AUTEURS** et **ORIGINAUX**")
        self.assertEqual(markdown_problems(source, reordered), [])
        self.assertEqual(markdown_problems(source, localized.replace("**mérite**", "mérite")), [
            "changed Markdown emphasis, strikethrough, or hard line breaks",
        ])
        separate = source.replace("**ORIGINAL** **AUTHORS**", "**ORIGINAL** and **AUTHORS**")
        self.assertEqual(markdown_problems(separate, localized), [
            "changed Markdown emphasis, strikethrough, or hard line breaks",
        ])

    def test_markdown_checks_detect_reordered_heading_levels_with_equal_counts(self):
        original = "# Handbook\n\n## Reading\n\n### Examples\n\n## Writing\n"
        localized = "# Manuel\n\n## Lecture\n\n## Rédaction\n\n### Exemples\n"
        self.assertEqual(markdown_problems(original, localized), ["changed Markdown heading order or nesting"])

    def test_markdown_checks_preserve_inline_formatting_without_restricting_word_order(self):
        source = "This is **important** and *current*.  \nAsk for ~~paper~~ digital copies.\n\nThank you.\n"
        localized = "Statut _actuel_ et __important__.\\\nDemandez une copie numérique ~~papier~~.\n\nMerci.\n"
        self.assertEqual(markdown_problems(source, localized), [])
        for old, new in (
            ("_actuel_", "actuel"),
            ("__important__", "_important_"),
            ("~~papier~~", "papier"),
            ("\\\n", "\n"),
            ("~~papier~~.\n\nMerci", "papier.\n\n~~Merci~~"),
        ):
            with self.subTest(old=old, new=new):
                self.assertEqual(
                    markdown_problems(source, localized.replace(old, new)),
                    ["changed Markdown emphasis, strikethrough, or hard line breaks"],
                )

    def test_markdown_checks_find_visible_bold_delimiters_with_equal_formatting_counts(self):
        source = "Follow [the library](https://example.org) **for updates**. Use \\*\\* in examples.\n"
        localized = (
            "Suivez [la bibliothèque](https://example.org) pour les **nouveautés**. "
            "Utilisez \\*\\* dans les exemples.\n"
        )
        broken = localized.replace("pour les **nouveautés**", "** pour les nouvelles** et les **nouveautés**")
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(markdown_problems(source, broken), ["introduced visible Markdown bold markers"])
        self.assertEqual(markdown_problems(source, localized.replace("dans les exemples", "avec `**` dans les exemples")), [
            "changed inline or indented code",
        ])

    def test_markdown_checks_find_visible_bold_italic_delimiters(self):
        source = "This is ***important***. The symbol is `***`. Use \\*\\*\\* in examples.\n"
        localized = "C'est ***important***. Le symbole est `***`. Utilisez \\*\\*\\* dans les exemples.\n"
        broken = localized.replace("C'est ***important***.", "Le **texte** est *actuel*. Voici *** un exemple ***.")
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(markdown_problems(source, broken), ["introduced visible Markdown bold markers"])

    def test_visible_punctuation_can_move_out_of_bold_without_losing_emphasis(self):
        source = "**Read** [the guide](guide.md)**.**"
        localized = "**Consultez** [le guide](guide.md)."
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(markdown_problems(source, localized.replace("**Consultez**", "Consultez")),
                         ["changed Markdown emphasis, strikethrough, or hard line breaks"])

    def test_bold_ampersand_can_translate_to_a_bold_conjunction(self):
        source = "## [**Library**](library.md) **&** [**Catalog**](catalog.md)\n"
        localized = "## [**Bibliothèque**](library.md) **et** [**Catalogue**](catalog.md)\n"
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(markdown_problems(source, localized.replace("**et**", "et")), [
            "changed Markdown emphasis, strikethrough, or hard line breaks",
        ])

    def test_cjk_bold_repair_preserves_punctuation_and_protected_text(self):
        text = "请先**打开指南。**然后开始。\n\n用途是**「読書」**です。\n"
        sample = "请先**打开指南。**然后开始。"
        code = f"\n示例：`{sample}`\n\n```text\n{sample}\n```\n"
        escaped = "\n请先\\*\\*打开指南。\\*\\*然后开始。\n"
        original = text + code + escaped
        expected = "请先**打开指南**。然后开始。\n\n用途是「**読書**」です。\n" + code + escaped
        self.assertEqual(repair_cjk_bold_boundaries(original), expected)
        self.assertEqual(repair_cjk_bold_boundaries(expected), expected)
        ambiguous = f"\\*\\*打开指南。\\*\\* 或 `**打开指南。**`\n"
        self.assertEqual(repair_cjk_bold_boundaries(ambiguous), ambiguous)

    def test_cjk_bold_repair_moves_outer_spaces_without_changing_text(self):
        examples = (
            ("공지의** 안내서 **를 읽으세요.", "공지의 **안내서** 를 읽으세요."),
            ("준비는**(안내서)**부터 시작합니다.", "준비는(**안내서**)부터 시작합니다."),
            ("데이터의 **70%**를 사용합니다.", "데이터의 **70**%를 사용합니다."),
            ("請** 読書。 **後に確認。", "請 **読書**。 後に確認。"),
        )
        for original, expected in examples:
            with self.subTest(original=original):
                self.assertEqual(repair_cjk_bold_boundaries(original), expected)
                self.assertEqual(expected.replace("**", ""), original.replace("**", ""))
                self.assertEqual(repair_cjk_bold_boundaries(expected), expected)

    def test_cjk_bold_repair_keeps_the_link_destination_and_code(self):
        source = "The library is **available at [its home page](https://example.org/library)**.\n"
        broken = "자료는 **[도서관](https://example.org/library)**에서 볼 수 있습니다.\n"
        fixed = "자료는 [**도서관**](https://example.org/library)에서 볼 수 있습니다.\n"
        self.assertEqual(repair_cjk_bold_boundaries(broken), fixed)
        self.assertEqual(markdown_problems(source, fixed), [])
        self.assertEqual(repair_cjk_bold_boundaries(fixed), fixed)
        code = "`**[도서관](https://example.org/library)**에서`\n"
        self.assertEqual(repair_cjk_bold_boundaries(code), code)

    def test_cjk_bold_repair_handles_english_technical_labels(self):
        source = "**Query (Q)**: The input vector is computed for each token.\n"
        japanese = "**Query (Q):**各トークンの入力ベクトルを計算します。\n"
        repaired = "**Query (Q)**:各トークンの入力ベクトルを計算します。\n"
        self.assertEqual(repair_cjk_bold_boundaries(japanese), repaired)
        self.assertEqual(markdown_problems(source, repaired), [])
        self.assertEqual(repair_cjk_bold_boundaries("**Query (Q):** example\n"), "**Query (Q):** example\n")
        korean = "kubelet은 **Container Runtime Interface (CRI)**를 호출합니다.\n"
        fixed = "kubelet은 **Container Runtime Interface (CRI)** 를 호출합니다.\n"
        self.assertEqual(repair_cjk_bold_boundaries(korean), fixed)
        self.assertEqual(markdown_problems("Call the **Container Runtime Interface (CRI)**.\n", fixed), [])
        chinese = "**容器网络接口（CNI）**定义插件的行为。\n"
        self.assertEqual(repair_cjk_bold_boundaries(chinese), "**容器网络接口（CNI）** 定义插件的行为。\n")

    def test_page_repair_restores_italic_ui_labels_next_to_cjk_text(self):
        source = "Choose _File → Open_ or _Browse_ again and inspect `draft_name`.\n"
        localized = "_File → Open_을 선택하거나 _Browse_를 다시 선택한 다음 `draft_name`을 확인합니다.\n"
        expected = "_File → Open_ 을 선택하거나 _Browse_ 를 다시 선택한 다음 `draft_name`을 확인합니다.\n"
        self.assertEqual(translator.check_page_structure(source, localized, "ko"), (expected, []))
        self.assertEqual(translator.check_page_structure(source, expected, "ko"), (expected, []))
        with_an_extra_label = localized.replace("다시", "_Other_를")
        unchanged, problems = translator.check_page_structure(source, with_an_extra_label, "ko")
        self.assertEqual(unchanged, with_an_extra_label)
        self.assertIn("changed Markdown emphasis, strikethrough, or hard line breaks", problems)

    def test_cjk_bold_repair_keeps_the_slash_in_prefixed_labels(self):
        source = "Choose the **/Help** option and continue.\n"
        for before, expected in (
            ("次に**/Help**を選択して続行します。\n", "次に **/Help**を選択して続行します。\n"),
            ("선택은**/Help**에서 계속합니다.\n", "선택은 **/Help**에서 계속합니다.\n"),
            ("选择**/Help**选项并继续。\n", "选择 **/Help**选项并继续。\n"),
        ):
            with self.subTest(before=before):
                self.assertEqual(repair_cjk_bold_boundaries(before), expected)
                self.assertEqual(markdown_problems(source, expected), [])
                self.assertEqual(repair_cjk_bold_boundaries(expected), expected)
        directory = "打开**/docs/**目录。\n"
        self.assertEqual(repair_cjk_bold_boundaries(directory), "打开 **/docs/** 目录。\n")
        sample = "`选择**/Help**选项`\n"
        self.assertEqual(repair_cjk_bold_boundaries(sample), sample)

    def test_cjk_bold_repair_keeps_balanced_parentheticals_in_labels(self):
        source = "**The reading room (open for 15 minutes)** is available.\n"
        korean = "**열람실(최대 15분)**은 이용 가능합니다.\n"
        expected = "**열람실(최대 15분)** 은 이용 가능합니다.\n"
        self.assertEqual(repair_cjk_bold_boundaries(korean), expected)
        self.assertEqual(repair_cjk_bold_boundaries(expected), expected)
        self.assertEqual(markdown_problems(source, expected), [])
        japanese = "**閲覧室（利用時間を含む）:**詳細を確認します。\n"
        self.assertEqual(repair_cjk_bold_boundaries(japanese), "**閲覧室（利用時間を含む）**:詳細を確認します。\n")

    def test_cjk_bold_repair_handles_quoted_ascii_words_before_particles(self):
        source = 'Use **"Hello shiny sun!"** as the example.\n'
        korean = '예시로 **"Hello shiny sun!"**을 사용합니다.\n'
        repaired = '예시로 "**Hello shiny sun!**"을 사용합니다.\n'
        self.assertEqual(repair_cjk_bold_boundaries(korean), repaired)
        self.assertEqual(markdown_problems(source, repaired), [])
        self.assertEqual(repair_cjk_bold_boundaries(f'`{korean.strip()}`\n'), f'`{korean.strip()}`\n')

    def test_cjk_bold_repair_keeps_inline_code_inside_emphasis(self):
        source = "Use the **`softmax`** function.\n"
        broken = "ここでは **`softmax`**関数を使用します。\n"
        fixed = "ここでは **`softmax`** 関数を使用します。\n"
        self.assertEqual(repair_cjk_bold_boundaries(broken), fixed)
        self.assertEqual(markdown_problems(source, fixed), [])
        example = "``text **`softmax`**関数``\n"
        self.assertEqual(repair_cjk_bold_boundaries(example), example)

    def test_cjk_bold_repair_spaces_inline_code_next_to_cjk_words(self):
        source = "Use the **`softmax`** function.\n"
        fixed = "ここでは **`softmax`** 関数を使用します。\n"
        for broken in (
            "ここでは**`softmax`** 関数を使用します。\n",
            "ここでは **`softmax`**関数を使用します。\n",
            "ここでは**`softmax`**関数を使用します。\n",
        ):
            with self.subTest(broken=broken):
                self.assertEqual(repair_cjk_bold_boundaries(broken), fixed)
        self.assertEqual(repair_cjk_bold_boundaries(fixed), fixed)
        self.assertEqual(markdown_problems(source, fixed), [])

    def test_cjk_bold_repair_keeps_multiple_inline_code_spans_separate(self):
        source = "Use **`first`** here and **`second`** there.\n"
        broken = "이곳에서는 **`first`**를 사용하고 저곳에서는 **`second`**를 사용합니다.\n"
        fixed = "이곳에서는 **`first`** 를 사용하고 저곳에서는 **`second`** 를 사용합니다.\n"
        self.assertEqual(repair_cjk_bold_boundaries(broken), fixed)
        self.assertEqual(repair_cjk_bold_boundaries(fixed), fixed)
        self.assertEqual(markdown_problems(source, fixed), [])

    def test_cjk_bold_repair_keeps_the_particle_outside_adjacent_code_spans(self):
        source = "The **`scheduler`** is managed by the **`policy`**.\n"
        fixed = "여기서는 **`scheduler`** 를 **`policy`** 가 관리합니다.\n"
        for broken in (
            "여기서는 **`scheduler`**를**`policy`**가 관리합니다.\n",
            "여기서는 **`scheduler`**를 **`policy`**가 관리합니다.\n",
        ):
            with self.subTest(broken=broken):
                self.assertEqual(repair_cjk_bold_boundaries(broken), fixed)
                self.assertEqual(repair_cjk_bold_boundaries(fixed), fixed)
                self.assertEqual(markdown_problems(source, fixed), [])
                self.assertEqual(translator.restore_chapter_emphasis(source, broken, "ko"), fixed)
        literal = "``여기서는 **`scheduler`**를**`policy`**가 관리합니다.``\n"
        self.assertEqual(repair_cjk_bold_boundaries(literal), literal)

    def test_page_retries_invalid_markdown_with_the_quality_model(self):
        source = "See **[the guide](guide.md)** and bring your library card.\n"
        broken = "Consultez **[le guide](other.md)** et apportez votre carte.\n"
        localized = "Consultez **[le guide](guide.md)** et apportez votre carte.\n"
        with tempfile.TemporaryDirectory() as directory:
            english = Path(directory) / "source.md"
            output = Path(directory) / "translated.md"
            english.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", side_effect=(broken, localized)) as translate:
                translator.translate_file("French", english, output, "gpt-4o", None, "fr",
                                          fallback_model=lambda: "gpt-4.1")
            self.assertEqual([call.args[3] for call in translate.call_args_list], ["gpt-4o", "gpt-4.1"])
            self.assertEqual([call.kwargs["protect_inline"] for call in translate.call_args_list], [False, True])
            self.assertEqual(output.read_text(encoding="utf-8"), localized)

    def test_page_uses_protected_retry_when_html_links_are_exchanged(self):
        source = ('Open <a href="guide.md">the guide</a>.\n\n'
                  'Fill out <a href="form.md">the form</a>.\n')
        localized = ('Consultez <a href="guide.md">le guide</a>.\n\n'
                     'Remplissez <a href="form.md">le formulaire</a>.\n')
        swapped = localized.replace("guide.md", "TEMP").replace("form.md", "guide.md").replace("TEMP", "form.md")
        with tempfile.TemporaryDirectory() as directory:
            english = Path(directory) / "source.md"
            output = Path(directory) / "translated.md"
            english.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", side_effect=(swapped, localized)) as translate:
                translator.translate_file("French", english, output, "gpt-4o", None, "fr",
                                          fallback_model=lambda: "gpt-4.1")
            self.assertEqual([call.kwargs["protect_inline"] for call in translate.call_args_list], [False, True])
            self.assertEqual(output.read_text(encoding="utf-8"), localized)

    def test_quality_model_with_new_inline_error_gets_one_protected_retry(self):
        source = "See **[the guide](guide.md)** and bring your library card.\n"
        localized = "Consultez **[le guide](guide.md)** et apportez votre carte.\n"
        unformatted = localized.replace("**", "")
        wrong_link = localized.replace("guide.md", "elsewhere.md")
        with tempfile.TemporaryDirectory() as directory:
            english = Path(directory) / "source.md"
            output = Path(directory) / "translated.md"
            english.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", side_effect=(unformatted, wrong_link, localized)) as translate:
                translator.translate_file("French", english, output, "gpt-4o", None, "fr",
                                          fallback_model=lambda: "gpt-4.1")
            self.assertEqual([call.args[3] for call in translate.call_args_list], ["gpt-4o", "gpt-4.1", "gpt-4.1"])
            self.assertEqual([call.kwargs["protect_inline"] for call in translate.call_args_list], [False, False, True])
            self.assertEqual(output.read_text(encoding="utf-8"), localized)

    def test_inline_retry_masks_literals_and_destinations_without_masking_labels(self):
        source = "Read [the guide](guide(v2).md), then open `draft.json`.<sup>[[1]](#references)</sup>\n"
        expected = source.replace("Read [the guide", "Consultez [le guide").replace(", then open", ", puis ouvrez")

        def translate(language, text, file_path, model, *, client, masked, retry_problems=()):
            self.assertTrue(masked)
            self.assertIn("Read [the guide", text)
            self.assertNotIn("guide(v2).md", text)
            self.assertNotIn("draft.json", text)
            self.assertNotIn("#references", text)
            return text.replace("Read [the guide", "Consultez [le guide").replace(", then open", ", puis ouvrez")

        with patch.object(translator, "translate_text", side_effect=translate):
            result = translator.translate_page_chunks("French", "src/page.md", [source], "gpt-4o", None, "fr",
                                                      protect_inline=True)
        self.assertEqual(result, expected)
        self.assertEqual(markdown_problems(source, result), [])

    def test_mixed_chunk_keeps_fenced_commands_out_of_model_request(self):
        source = (
            "Read the procedure before running the command.\n\n"
            "```bash\n# List managed instances\naws ssm describe-instance-information\n```\n\n"
            "Continue with the next step.\n"
        )

        def translate(language, text, file_path, model, *, client, masked, retry_problems=()):
            self.assertTrue(masked)
            self.assertNotIn("List managed instances", text)
            self.assertNotIn("aws ssm describe-instance-information", text)
            return text.replace("Read the procedure before running the command.",
                                "Lisez la procédure avant d'exécuter la commande.").replace(
                "Continue with the next step.", "Passez à l'étape suivante."
            )

        with patch.object(translator, "translate_text", side_effect=translate):
            result = translator.translate_page_chunks("French", "src/page.md", [source], "gpt-4o", None, "fr")
        self.assertIn("# List managed instances\naws ssm describe-instance-information", result)
        self.assertIn("Lisez la procédure", result)
        self.assertIn("Passez à l'étape suivante", result)

    def test_inline_retry_preserves_html_targets_and_translates_html_labels(self):
        source = (
            '<figure><a href="https://example.org/original" id=diagram title="Original view">'
            "<img src='diagram (v2).png' alt=\"Original chart\"></a>"
            "<figcaption>Original caption</figcaption></figure>\n"
        )
        replacements = {"Original view": "Vue originale", "Original chart": "Graphique original",
                        "Original caption": "Légende originale"}

        def localize(text):
            for english, french in replacements.items():
                self.assertIn(english, text)
                text = text.replace(english, french)
            return text

        def translate(language, text, file_path, model, *, client, masked, retry_problems=()):
            self.assertTrue(masked)
            for target in ("https://example.org/original", "id=diagram", "diagram (v2).png"):
                self.assertNotIn(target, text)
            return localize(text)

        with patch.object(translator, "translate_text", side_effect=translate):
            result = translator.translate_page_chunks("French", "src/page.md", [source], "gpt-4o", None, "fr",
                                                      protect_inline=True)
        self.assertEqual(result, localize(source))
        self.assertEqual(markdown_problems(source, result), [])

    def test_page_retry_preserves_emphasized_punctuation_after_a_link(self):
        source = "Start by consulting [the guide](guide.md)_._\n"
        localized = "Commencez par consulter [le guide](guide.md)_._\n"

        def translate(language, text, path, model, *, client, masked=False, retry_problems=()):
            if not masked:
                return localized.replace("_._", ".")
            self.assertNotIn("_._", text)
            self.assertNotIn("guide.md", text)
            return text.replace("Start by consulting [the guide", "Commencez par consulter [le guide")

        with tempfile.TemporaryDirectory() as directory:
            english = Path(directory) / "source.md"
            output = Path(directory) / "translated.md"
            english.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_text", side_effect=translate):
                translator.translate_file("French", english, output, "gpt-4o", None, "fr",
                                          fallback_model=lambda: "gpt-4.1")
            self.assertEqual(output.read_text(encoding="utf-8"), localized)

    def test_page_retry_reports_formatting_failure_to_the_alternate_model(self):
        english = "Please **open the guide** before your visit.\n"
        rejected = "방문하기 전에 안내서를 열어 주세요."
        accepted = "방문하기 전에 **안내서를 열어** 주세요."
        requests = []

        def complete(*, model, messages, **_kwargs):
            requests.append((model, messages))
            result = accepted if model == "alternate" else rejected
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "translated.md"
            source.write_text(english, encoding="utf-8")
            with patch.object(translator, "reportTokens", return_value=1):
                translator.translate_file("Korean", source, target, "primary", client, "ko",
                                          fallback_model=lambda: "alternate")
            self.assertEqual(target.read_text(encoding="utf-8"), accepted + "\n")

        self.assertEqual([model for model, _ in requests], ["primary", "alternate"])
        self.assertNotIn("previous draft failed", requests[0][1][-2]["content"])
        failure = requests[1][1][-2]
        self.assertEqual(failure["role"], "system")
        self.assertIn("changed Markdown emphasis, strikethrough, or hard line breaks", failure["content"])
        self.assertEqual(requests[1][1][-1]["content"], english)

    def test_page_retries_only_malformed_inline_blocks_before_publishing(self):
        first = "Ask at the library desk before your visit."
        broken_block = "- Ouvrez le guide dans `reader`."
        fixed_block = "- Ouvrez **le guide** dans `reader`."
        source_block = "- Open **the guide** in `reader`."
        fence = "\n\n```text\n  leave this line intact\n```\n"
        english = first + "\n\n" + source_block + fence
        draft = "Demandez conseil à l’accueil.\n\n" + broken_block + fence
        expected = draft.replace(broken_block, fixed_block)

        def translate(_language, _path, chunks, _model, _client, _branch, **kwargs):
            if chunks == [source_block + "\n"]:
                self.assertEqual(kwargs["retry_problems"], (translator.CHANGED_INLINE_FORMATTING,))
                return fixed_block + "\n"
            self.assertEqual("".join(chunks), english)
            return draft

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "translated.md"
            source.write_text(english, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", side_effect=translate) as requests:
                translator.translate_file("French", source, target, "gpt-4o", None, "fr",
                                          fallback_model=lambda: "gpt-4.1")
            self.assertEqual(target.read_text(encoding="utf-8"), expected)
        self.assertEqual(requests.call_count, 3)

    def test_page_retries_only_blocks_with_mixed_inline_code_and_emphasis_damage(self):
        source_block = "Open **the guide** with `reader`.\n"
        english = source_block + "\nBring your library card.\n"
        draft_block = "Ouvrez le guide avec `other`.\n"
        fixed_block = "Ouvrez **le guide** avec `reader`.\n"
        rest = "\nApportez votre carte de bibliothèque.\n"
        draft = draft_block + rest

        def translate(_lang, _path, chunks, _model, _client, _branch, **kwargs):
            if chunks == [source_block]:
                self.assertTrue(kwargs["protect_inline"])
                self.assertIn(translator.CHANGED_INLINE_CODE, kwargs["retry_problems"])
                return fixed_block
            self.assertEqual("".join(chunks), english)
            return draft

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "translated.md"
            source.write_text(english, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", side_effect=translate) as calls:
                translator.translate_file("French", source, target, "gpt-4o", None, "fr",
                                          fallback_model=lambda: "gpt-4.1")
            self.assertEqual(target.read_text(encoding="utf-8"), fixed_block + rest)
        self.assertEqual(calls.call_count, 3)

    def test_inline_formatting_retry_uses_validation_feedback_for_a_second_block_draft(self):
        source = "Read **the guide** in `reader`.  \nContinue to the index.\n"
        draft = "Lisez le guide dans `reader`.\nPassez à l’index.\n"
        first = "Lisez **le guide** dans `other`.\nPassez à l’index.\n"
        accepted = "Lisez **le guide** dans `reader`.  \nPassez à l’index.\n"
        with patch.object(translator, "translate_page_chunks", side_effect=(first, accepted)) as calls:
            result = translator.retry_inline_blocks(
                "French", "src/page.md", source, draft, "gpt-4o", None, "fr",
                [translator.CHANGED_INLINE_FORMATTING],
            )
        self.assertEqual(result, accepted)
        self.assertFalse(calls.call_args_list[0].kwargs["protect_inline"])
        self.assertTrue(calls.call_args_list[1].kwargs["protect_inline"])
        feedback = calls.call_args_list[1].kwargs["retry_problems"]
        self.assertIn("changed inline or indented code", feedback)
        self.assertIn("explicit line breaks 1", feedback[-1])

    def test_inline_formatting_retry_refuses_to_change_inline_code(self):
        source = "Open **the guide** in `reader`.\n"
        draft = "Ouvrez le guide dans `reader`.\n"
        altered = "Ouvrez **le guide** dans `other`.\n"
        with patch.object(translator, "translate_page_chunks", return_value=altered):
            result = translator.retry_inline_blocks(
                "French", "src/page.md", source, draft, "gpt-4o", None, "fr",
                [translator.CHANGED_INLINE_FORMATTING],
            )
        self.assertEqual(result, draft)

    def test_page_repairs_url_separator_drift_without_retrying(self):
        target = "https://docs.example.test/service-log-categories?version=2#overview"
        drifted = "https://docs.example.test/service.log.categories?version=2#overview"
        source = f"# Logs\n\nView the [service logs]({target}) and keep `log_id` intact.\n"
        localized = f"# Journaux\n\nConsultez les [journaux du service]({drifted}) et conservez `log_id`.\n"
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory, "logs.md")
            output = Path(directory, "fr", "logs.md")
            original.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", return_value=localized) as translate:
                translator.translate_file("French", str(original), str(output), "gpt-4o", None, "fr")
            translate.assert_called_once()
            anchored = localized.replace("# Journaux", '# <span class="translation-source-anchor" id="logs"></span>Journaux')
            self.assertEqual(output.read_text(encoding="utf-8"), anchored.replace(drifted, target))

    def test_page_composes_link_separator_and_bold_repairs(self):
        link = "https://docs.example.test/reading-room?version=2#hours"
        drifted = link.replace("reading-room", "reading.room")
        source = f"Open the **main guide**, read the [hours]({link}), and keep `room_id`.\n"
        draft = f"Ouvrez le ** guide principal **, consultez les [horaires]({drifted}) et gardez `room_id`.\n"
        expected = draft.replace(drifted, link).replace("** guide principal **", "**guide principal**")
        self.assertEqual(translator.check_page_structure(source, draft, "fr"), (expected, []))
        self.assertEqual(translator.restore_chapter_emphasis(source, draft, "fr"), expected)
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory, "source.md")
            target = Path(directory, "localized.md")
            original.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", return_value=draft) as translate:
                translator.translate_file("French", original, target, "gpt-4o", None, "fr")
            translate.assert_called_once()
            self.assertEqual(target.read_text(encoding="utf-8"), expected)
        for candidate in (draft.replace("version=2", "version=3"), draft.replace("`room_id`", "`other_id`")):
            with self.subTest(candidate=candidate):
                self.assertIsNone(translator.restore_chapter_emphasis(source, candidate, "fr"))
                self.assertTrue(translator.check_page_structure(source, candidate, "fr")[1])

    def test_url_separator_repair_rejects_other_changes_or_ambiguous_targets(self):
        original = "https://docs.example.test/service-log-categories?version=2#overview"
        drifted = original.replace("service-log", "service.log")
        source = f"View the [logs]({original}) and keep `log_id`.\n"
        localized = f"Consultez les [journaux]({drifted}) et conservez `log_id`.\n"
        self.assertEqual(translator.restore_link_target_separators(source, localized),
                         localized.replace(drifted, original))
        for candidate in (
            localized.replace("docs.example.test", "other.example.test"),
            localized.replace("version=2", "version=3"),
            localized.replace("#overview", "#details"),
            localized.replace("service.log", "audit.log"),
            localized.replace("`log_id`", "`other_id`"),
            localized + localized,
        ):
            with self.subTest(candidate=candidate):
                self.assertIsNone(translator.restore_link_target_separators(source, candidate))

    def test_page_restores_shortened_local_image_filename_without_retry(self):
        filename, shortened = "chart (1) (1) (1) (1).png", "chart (1) (1) (1).png"
        source = f"View the diagram.\n\n![Diagram of a book](<../images/{filename}>)\n"
        draft = f"Consultez le schéma.\n\n![Schéma d'un livre](<../images/{shortened}>)\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory, "src")
            original = root / "docs" / "catalog.md"
            output = Path(directory, "fr", "catalog.md")
            original.parent.mkdir(parents=True)
            asset = root / "images" / filename
            asset.parent.mkdir()
            asset.touch()
            original.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", return_value=draft) as translate:
                translator.translate_file("French", str(original), str(output), "gpt-4o", None, "fr")
            translate.assert_called_once()
            self.assertEqual(output.read_text(encoding="utf-8"), draft.replace(shortened, filename))
            extended = draft.replace(shortened, "chart (1) (1) (1) (1) (1).png")
            self.assertEqual(translator.restore_image_filename_suffixes(source, extended, original),
                             output.read_text(encoding="utf-8"))
            too_long = draft.replace(shortened, "chart" + " (1)" * 100 + ".png")
            self.assertEqual(translator.restore_image_filename_suffixes(source, too_long, original),
                             output.read_text(encoding="utf-8"))

    def test_image_filename_repair_rejects_missing_sources_and_real_localized_assets(self):
        filename, shortened = "chart (1) (1) (1) (1).png", "chart (1) (1) (1).png"
        source = f"![Diagram of a book](<../images/{filename}>)\n"
        draft = f"![Schéma d'un livre](<../images/{shortened}>)\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory, "src")
            chapter = root / "docs" / "catalog.md"
            images = root / "images"
            images.mkdir(parents=True)
            self.assertIsNone(translator.restore_image_filename_suffixes(source, draft, chapter))
            (images / filename).touch()
            for candidate in (
                draft.replace("chart", "different"),
                draft.replace("(1).png", "(2).png"),
                draft.replace("../images/", "https://example.test/images/"),
                draft + draft,
            ):
                with self.subTest(candidate=candidate):
                    self.assertIsNone(translator.restore_image_filename_suffixes(source, candidate, chapter))
            (images / shortened).touch()
            self.assertIsNone(translator.restore_image_filename_suffixes(source, draft, chapter))

    def test_page_restores_inline_field_layout_without_retry(self):
        layout = "`length (2 bytes) | fields | CRC (4 bytes)`"
        altered = "`longueur (2 octets) | champs | CRC (4 octets)`"
        source = f"Use this record layout: {layout}. Then verify `CRC`.\n"
        localized = f"Utilisez cette structure : {altered}. Vérifiez ensuite le `CRC`.\n"
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory, "records.md")
            output = Path(directory, "fr", "records.md")
            original.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", return_value=localized) as translate:
                translator.translate_file("French", str(original), str(output), "gpt-4o", None, "fr")
            translate.assert_called_once()
            self.assertEqual(output.read_text(encoding="utf-8"), localized.replace(altered, layout))

    def test_inline_layout_repair_rejects_commands_and_unmatched_boundaries(self):
        layout = "`length (2 bytes) | fields | CRC (4 bytes)`"
        altered = "`longueur (2 octets) | champs | CRC (4 octets)`"
        source = f"Use {layout}. Verify `CRC`.\n"
        localized = f"Utilisez {altered}. Vérifiez le `CRC`.\n"
        for candidate in (
            localized.replace("2 octets", "3 octets"),
            localized.replace(" | champs", ""),
            localized.replace("`CRC`", "`type`"),
            localized.replace(altered, f"{altered} {altered}"),
            localized.replace(altered, f"\n{altered}"),
        ):
            with self.subTest(candidate=candidate):
                self.assertIsNone(translator.restore_inline_field_layout(source, candidate))
        command = source.replace(layout, "`cat records | sort | head`")
        translated_command = localized.replace(altered, "`cat données | trier | head`")
        self.assertIsNone(translator.restore_inline_field_layout(command, translated_command))

    def test_page_repairs_cjk_bold_only_after_full_structure_validation(self):
        english = "First, **open the guide**. Then begin.\n"
        chinese = "请先**打开指南。**然后开始。\n"
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            output = Path(directory) / "output.md"
            source.write_text(english, encoding="utf-8")
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                translator, "translate_text", return_value=chinese,
            ):
                translator.translate_file("Chinese", source, output, "gpt-4o", None, "zh")
            self.assertEqual(output.read_text(encoding="utf-8"), "请先**打开指南**。然后开始。\n")

    def test_page_repairs_cjk_emphasis_next_to_code_and_particles(self):
        source = (
            "Members of the **Print Operators** group use **`SeLoadDriverPrivilege`** on a "
            "**Domain Controller**.\n\nUse *type or usage* for allocations.\n"
        )
        korean = (
            "**Print Operators** 그룹 구성원은 **`SeLoadDriverPrivilege`**를 "
            "**Domain Controller**에서 사용합니다.\n\n할당에 *타입 또는 용도*를 사용합니다.\n"
        )
        repaired, problems = translator.check_page_structure(source, korean, "ko")
        self.assertEqual(problems, [])
        self.assertIn("**`SeLoadDriverPrivilege`** 를", repaired)

    def test_page_repairs_cjk_italic_parenthetical_next_to_particle(self):
        source = "Group allocations by *type or usage (pointer vs data)* to prevent confusion.\n"
        korean = "*타입 또는 용도(포인터와 데이터)*에 따라 할당을 그룹화하여 혼동을 방지합니다.\n"
        repaired, problems = translator.check_page_structure(source, korean, "ko")
        self.assertEqual(problems, [])
        self.assertIn("*타입 또는 용도(포인터와 데이터)* 에", repaired)

    def test_page_repairs_cjk_bold_labels_with_brackets(self):
        source = "Each page has **AP[2:1]** and **UXN / PXN** bits.\n"
        korean = "각 페이지에는 **AP[2:1]**과 **UXN / PXN** 비트가 있습니다.\n"
        repaired, problems = translator.check_page_structure(source, korean, "ko")
        self.assertEqual(problems, [])
        self.assertIn("**AP[2:1]** 과", repaired)

    def test_page_restores_collapsed_table_separator_and_rows(self):
        source = (
            "| Event | Type | Logged? |\n| --- | --- | --- |\n"
            "| `UpdateTrail` | Management | Yes |\n| `GetTrail` | Read | No |\n"
        )
        collapsed = (
            "| Evento | Tipo | Registrado? |\n"
            "| --- | --- | --- | `UpdateTrail` | Gerenciamento | Sim | `GetTrail` | Leitura | Não |\n"
        )
        repaired, problems = translator.check_page_structure(source, collapsed, "pt")
        self.assertEqual(problems, [])
        self.assertIn("| --- | --- | --- |\n| `UpdateTrail` |", repaired)
        self.assertIn("| Sim |\n| `GetTrail` |", repaired)
        self.assertEqual(translator.restore_collapsed_table_rows(source, source), source)

    def test_page_restores_multiple_joined_rows_in_one_table(self):
        source = (
            "| Event | Type | Logged? |\n| --- | --- | --- |\n"
            "| ``A`` | Management | Yes |\n| ``B`` | Read | No |\n"
            "| ``C`` | Read | Yes |\n| ``D`` | Read | No |\n"
        )
        collapsed = (
            "| 事件 | 类型 | 记录？ |\n"
            "| --- | --- | --- | ``A`` | 管理 | 是 |\n| ``B`` | 读取 | 否 |\n"
            "| ``C`` | 读取 | 是 | ``D`` | 读取 | 否 |\n"
        )
        repaired, problems = translator.check_page_structure(source, collapsed, "zh")
        self.assertEqual(problems, [])
        self.assertEqual(repaired.count("\n| ``"), 4)
        self.assertEqual(translator.restore_collapsed_table_rows(source, repaired), repaired)

    def test_page_repairs_spaces_inside_plain_bold_markers(self):
        source = "Open the **main guide** and keep the label `** draft **` unchanged.\n"
        draft = "Ouvrez le ** guide principal ** et conservez le libellé `** draft **`.\n"
        expected = draft.replace("** guide principal **", "**guide principal**")
        self.assertIn(translator.VISIBLE_BOLD_DELIMITERS, markdown_problems(source, draft))
        self.assertEqual(translator.check_page_structure(source, draft, "fr"), (expected, []))
        self.assertEqual(translator.restore_chapter_emphasis(source, draft, "fr"), expected)
        changed_code = draft.replace("`** draft **`", "`** brouillon **`")
        self.assertIsNone(translator.restore_chapter_emphasis(source, changed_code, "fr"))
        self.assertTrue(translator.check_page_structure(source, changed_code, "fr")[1])
        literal_example = "** literal example **\n\n"
        self.assertIsNone(translator.restore_chapter_emphasis(literal_example + source, literal_example + draft, "fr"))

        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory, "source.md")
            target = Path(directory, "localized.md")
            original.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", return_value=draft) as translate:
                translator.translate_file("French", original, target, "gpt-4o", None, "fr")
            translate.assert_called_once()
            self.assertEqual(target.read_text(encoding="utf-8"), expected)


    def test_page_retries_an_english_sentence_inside_a_partially_translated_callout(self):
        sentence = "Before you visit the library, make sure that you\n> bring the card that we sent."
        source_text = f"> [!NOTE]\n> The reading room closes on Fridays. {sentence}\n"
        partial = source_text.replace("The reading room closes on Fridays.", "La salle de lecture ferme le vendredi.")
        complete = partial.replace(
            sentence, "Avant de venir à la bibliothèque, pensez à apporter la carte que nous vous avons envoyée.",
        )
        self.assertFalse(translator.copied_prose(source_text, partial))
        self.assertTrue(copied_sentence(source_text, partial))
        self.assertFalse(copied_sentence(source_text, complete))

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            source.write_text(source_text, encoding="utf-8")
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                translator, "translate_text", side_effect=[partial, complete],
            ) as translate:
                translator.translate_file("French", source, target, "gpt-4o", None, "fr")
            self.assertEqual(translate.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), complete)

    def test_copied_sentence_excludes_plain_quotes_and_code_inside_callouts(self):
        sentence = "Before you visit the library, make sure that you bring the card that we sent."
        for example in (
            f"> {sentence}\n",
            f"> [!WARNING]\n> Introduction.\n>\n> > {sentence}\n",
            f"> [!TIP]\n> Introduction.\n>\n> ```text\n> {sentence}\n> ```\n",
        ):
            with self.subTest(example=example):
                self.assertFalse(copied_sentence(example, example))

    def test_markdown_checks_preserve_callout_type_and_position(self):
        source = (
            "> [!NOTE]\n> The reading room is inside.\n\n"
            "> [!WARNING]\n> The stairs are steep.\n\n"
            "- Accessibility\n\n  > [!TIP]\n  > Ask about the lift.\n"
        )
        localized = (
            "> [!note]\n> La salle de lecture est à l’intérieur.\n\n"
            "> [!WARNING]\n> L’escalier est raide.\n\n"
            "- Accessibilité\n\n  > [!TIP]\n  > Renseignez-vous sur l’ascenseur.\n"
        )
        self.assertEqual(markdown_problems(source, localized), [])
        for marker in ("[!NOTE]", "[!REMARQUE]", "[!WARNING] Autre titre", ""):
            with self.subTest(marker=marker):
                broken = localized.replace("[!WARNING]", marker)
                self.assertIn("changed Markdown callout types or positions", markdown_problems(source, broken))
        swapped = localized.replace("[!WARNING]", "[!NOTE]").replace("[!note]", "[!WARNING]")
        self.assertIn("changed Markdown callout types or positions", markdown_problems(source, swapped))

    def test_markdown_checks_preserve_list_quote_table_and_rule_structure(self):
        original = (
            "> Read this first.\n\n---\n\n"
            "3. Get the forms\n   - [x] Application\n   - [ ] Receipt\n\n"
            "| Form | Price |\n| :--- | ---: |\n| Receipt | 0 |\n"
        )
        localized = (
            "> À lire en premier.\n\n***\n\n"
            "3. Récupérez les formulaires\n   * [X] Demande\n   * [ ] Reçu\n\n"
            "| Formulaire | Prix |\n| :--- | ---: |\n| Reçu | 0 |\n"
        )
        self.assertEqual(markdown_problems(original, localized), [])
        for old, new in (
            ("> À lire", "À lire"),
            ("\n***\n", ""),
            ("3. Récupérez", "1. Récupérez"),
            ("3. Récupérez", "- Récupérez"),
            ("   * [ ]", "* [ ]"),
            ("[X] Demande", "[ ] Demande"),
            ("| :--- | ---: |", "| ---: | :--- |"),
        ):
            with self.subTest(old=old, new=new):
                self.assertIn(
                    "changed Markdown lists, block quotes, tables, or thematic breaks",
                    markdown_problems(original, localized.replace(old, new)),
                )

    def test_markdown_rejects_altered_html_code_with_surrounding_prose(self):
        source = (
            "Open <code>list &amp; sort</code> to check the catalog.\n\n"
            "<pre><code>Catalog example: Saturday</code></pre> Read the guide.\n"
        )
        localized = (
            "Ouvrez <code>list &amp; sort</code> pour consulter le catalogue.\n\n"
            "<pre><code>Catalog example: Saturday</code></pre> Consultez le guide.\n"
        )
        self.assertEqual(markdown_problems(source, localized), [])
        for original, replacement in (("list &amp; sort", "list only"), ("Saturday", "Sunday")):
            with self.subTest(original=original):
                self.assertEqual(
                    markdown_problems(source, localized.replace(original, replacement)),
                    ["changed HTML code"],
                )

    def test_markdown_rejects_emptying_link_labels_while_preserving_targets(self):
        source = (
            "Consult the [library guide](guide.md \"Read the guide\") at the desk.\n\n"
            "[](#optional-anchor)\n\n"
            "[![Library icon](library.svg)](guide.md) and [`catalog`](catalog.md).\n"
        )
        localized = source.replace("library guide", "guide de la bibliothèque").replace("Library icon", "Icône")
        self.assertEqual(markdown_problems(source, localized), [])
        for replacement in ("", "&nbsp;", "<!-- empty -->", "<br>"):
            with self.subTest(replacement=replacement):
                broken = localized.replace("guide de la bibliothèque", replacement)
                self.assertEqual(markdown_problems(source, broken), ["emptied Markdown link labels"])
                self.assertEqual(missing_markdown_blocks(source, broken), {"emptied_links": 1})

    def test_markdown_rejects_losing_prose_around_a_link_or_code(self):
        source = (
            "> [!NOTE]\n> Read [the guide](guide.md) at the library.\n\n"
            "Use `catalog` to look up a title.\n\n"
            "[Map](map.md)\n\n"
            "{{#include ./banner.md}}\n"
        )
        localized = (
            "> [!NOTE]\n> Consultez [le guide](guide.md) à la bibliothèque.\n\n"
            "Utilisez `catalog` pour rechercher un titre.\n\n"
            "[Plan](map.md)\n\n"
            "{{#include ./banner.md}}\n"
        )
        self.assertEqual(markdown_problems(source, localized), [])
        for before, after in (
            ("Consultez [le guide](guide.md) à la bibliothèque.", "[le guide](guide.md)"),
            ("Utilisez `catalog` pour rechercher un titre.", "`catalog`"),
        ):
            with self.subTest(before=before):
                broken = localized.replace(before, after)
                self.assertEqual(markdown_problems(source, broken), ["emptied prose in Markdown paragraphs"])
                self.assertEqual(missing_markdown_blocks(source, broken), {"emptied_paragraphs": 1})

    def test_paragraph_prose_allows_commas_to_replace_a_list_conjunction(self):
        source = "`catalog`, [Hours](hours.md), and `map`."
        localized = "`catalog`、[開館時間](hours.md)、`map`。"
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(missing_markdown_blocks(source, localized), {})
        for source_text, translated_text in (
            (source, localized.replace("、", " ")),
            (source.replace("and", "or"), localized),
            ("Find " + source, localized),
        ):
            with self.subTest(source=source_text):
                self.assertEqual(markdown_problems(source_text, translated_text),
                                 ["emptied prose in Markdown paragraphs"])

    def test_paragraph_prose_allows_omitting_an_article_before_a_preserved_link(self):
        source = "The [Guide](guide.md). The [Schedule](schedule.md)."
        localized = "[안내서](guide.md). [일정](schedule.md)."
        self.assertEqual(markdown_problems(source, localized), [])
        self.assertEqual(missing_markdown_blocks(source, localized), {})
        for words in ("Read the", "The new", "Do not read the"):
            with self.subTest(words=words):
                updated = source.replace("The [Guide]", f"{words} [Guide]")
                self.assertEqual(markdown_problems(updated, localized),
                                 ["emptied prose in Markdown paragraphs"])

    def test_markdown_rejects_emptying_a_heading_while_preserving_its_bookmark(self):
        source = (
            "## Opening hours {#opening-hours}\n\n"
            "## {#intentionally-empty}\n\n"
            "## `schedule`\n\n"
            "## ![Library icon](library.svg)\n"
        )
        localized = source.replace("Opening hours", "Horaires").replace("Library icon", "Icône de la bibliothèque")
        self.assertEqual(markdown_problems(source, localized), [])
        for replacement in ("", "&nbsp;", "<!-- empty -->", "<br>"):
            with self.subTest(replacement=replacement):
                broken = localized.replace("Horaires ", f"{replacement} " if replacement else "")
                self.assertEqual(markdown_problems(source, broken), ["emptied Markdown headings"])
                self.assertEqual(missing_markdown_blocks(source, broken), {"emptied_headings": 1})

    def test_markdown_rejects_emptying_a_populated_table_cell(self):
        source = (
            "| Room | Availability |\n| --- | --- |\n"
            "| Lending room | Open |\n| Archive | |\n"
            "| Map | <img src='map.svg'> |\n"
        )
        translated = (
            "| Salle | Disponibilité |\n| --- | --- |\n"
            "| Permanence | Ouverte |\n| Archives | &nbsp; |\n"
            "| Plan | <img src='map.svg'> |\n"
        )
        self.assertEqual(markdown_problems(source, translated), [])
        for blank in ("", "&nbsp;", "<!-- no translation -->", "<br>"):
            with self.subTest(blank=blank):
                broken = translated.replace("Ouverte", blank)
                self.assertEqual(markdown_problems(source, broken), ["emptied Markdown table cells"])
        self.assertEqual(markdown_problems(source, translated.replace(
            "| Permanence | Ouverte |", "| Permanence |",
        )), ["emptied Markdown table cells"])

    def test_translation_preserves_distinct_source_and_localized_heading_ids(self):
        source = (
            "# Reader guide\n\n## Find your receipt\n\n## Find your receipt\n\n"
            "## About {#explicit}\n\n```markdown\n## Ignored heading\n```\n"
        )
        localized = (
            "# Guide du lecteur\n\n## Trouver un reçu\n\n## Trouver un reçu\n\n"
            "## À propos {#explicit}\n\n```markdown\n## Ignored heading\n```\n"
        )
        preserved = preserve_source_heading_anchors(source, localized)
        for anchor in ["reader-guide", "find-your-receipt", "find-your-receipt-1"]:
            self.assertIn(f'id="{anchor}"', preserved)
        self.assertNotIn('id="explicit"', preserved)
        self.assertNotIn('id="ignored-heading"', preserved)
        self.assertEqual(preserve_source_heading_anchors(source, preserved), preserved)
        self.assertEqual(markdown_problems(source, preserved, allow_source_aliases=True), [])

    def test_existing_bookmarks_follow_headings_when_new_section_is_inserted(self):
        previous = "# Old guide\n\n## First section\n\n### Old detail\n\n## Last section\n"
        localized = "# New guide\n\n## Start\n\n### New detail\n\n### Added detail\n\n## Finish\n"
        restored = preserve_source_heading_anchors(previous, localized, carry_aliases=True)
        self.assertIn('id="old-guide"', restored)
        self.assertIn('id="first-section"', restored)
        self.assertIn('id="old-detail"', restored)
        self.assertIn('id="last-section"', restored.split("## Finish")[0])
        self.assertNotIn('id="last-section"', restored.split("### Added detail")[0])
        self.assertEqual(preserve_source_heading_anchors(previous, localized), localized)

    def test_existing_bookmark_follows_heading_with_html_code(self):
        previous = (
            '## <span class="translation-source-anchor" id="backdoor-bashrc"></span>'
            'Backdoor <code>.bashrc</code>\n'
        )
        localized = "## Κερκόπορτα <code>.bashrc</code>\n"
        restored = preserve_source_heading_anchors(previous, localized, carry_aliases=True)
        self.assertIn('id="backdoor-bashrc"', restored)
        self.assertEqual(preserve_source_heading_anchors(previous, restored, carry_aliases=True), restored)

    def test_chapter_retry_carries_prior_bookmarks_when_source_advanced(self):
        path = "src/guide.md"
        code = "\n```sh\necho first\n```\n\n```sh\necho second\n```\n"
        source = "# Guide\n\n## First section\n\n### Added detail\n\n## Last section\n" + code
        previous = "# Old guide\n\n## First section\n\n## Last section\n" + code
        localized = "# New guide\n\n## First section\n\n### Added detail\n\n## Finish\n" + code
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as stage:
            root = Path(directory)
            chapter = root / path
            chapter.parent.mkdir(parents=True)
            chapter.write_text(previous, encoding="utf-8")
            staged = Path(stage, path)
            staged.parent.mkdir(parents=True)
            staged.write_text(localized, encoding="utf-8")
            with chdir(root), patch.object(translator, "markdown_blobs", return_value={path: "new"}), patch.object(
                translator, "read_blobs", return_value={"new": source}
            ), patch.object(
                translator, "record_translations"
            ), patch.object(translator, "commit_and_push"), patch.object(
                translator.subprocess, "run", return_value=SimpleNamespace(returncode=0)
            ):
                translator.cp_translation_to_repo_dir_and_check_gh_branch(
                    "tr", stage, [path], "master", {path: "old"}, chapters_only=True, defer_push=True,
                )
            result = chapter.read_text(encoding="utf-8")
            self.assertIn('id="old-guide"', result)
            self.assertIn('id="last-section"', result)

    def test_chapter_retry_carries_bookmarks_with_stable_outline_and_no_code_fences(self):
        path = "src/guide.md"
        source = "# Guide\n\n## First section\n\n## Last section\n"
        previous = (
            '# <span class="translation-source-anchor" id="old-guide"></span>Ancien guide\n\n'
            "## Première section\n\n## Dernière section\n"
        )
        localized = "# Nouveau guide\n\n## Première section\n\n## Dernière section\n"
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as stage:
            root = Path(directory)
            chapter = root / path
            chapter.parent.mkdir(parents=True)
            chapter.write_text(previous, encoding="utf-8")
            staged = Path(stage, path)
            staged.parent.mkdir(parents=True)
            staged.write_text(localized, encoding="utf-8")
            with chdir(root), patch.object(translator, "markdown_blobs", return_value={path: "new"}), patch.object(
                translator, "read_blobs", return_value={"new": source}
            ), patch.object(translator, "record_translations"), patch.object(
                translator, "commit_and_push"
            ), patch.object(translator.subprocess, "run", return_value=SimpleNamespace(returncode=0)):
                translator.cp_translation_to_repo_dir_and_check_gh_branch(
                    "fr", stage, [path], "master", {path: "new"}, chapters_only=True, defer_push=True,
                )
            result = chapter.read_text(encoding="utf-8")
            self.assertIn('id="old-guide"', result)
            self.assertIn('id="ancien-guide"', result)

    def test_chapter_retry_carries_bookmarks_past_inserted_sections_with_shared_code(self):
        path = "src/guide.md"
        code = "\n```sh\necho same chapter\n```\n"
        source = "# Guide\n\n## First section\n\n## Added section\n\n## Last section\n" + code
        previous = (
            "# Ancien guide\n\n## Première section\n\n"
            '## <span class="translation-source-anchor" id="legacy-last"></span>Dernière section\n'
        ) + code
        localized = "# Nouveau guide\n\n## Première section\n\n## Section ajoutée\n\n## Dernière section\n" + code
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as stage:
            root = Path(directory)
            chapter = root / path
            chapter.parent.mkdir(parents=True)
            chapter.write_text(previous, encoding="utf-8")
            staged = Path(stage, path)
            staged.parent.mkdir(parents=True)
            staged.write_text(localized, encoding="utf-8")
            with chdir(root), patch.object(translator, "markdown_blobs", return_value={path: "new"}), patch.object(
                translator, "read_blobs", return_value={"new": source}
            ), patch.object(translator, "record_translations"), patch.object(
                translator, "commit_and_push"
            ), patch.object(translator.subprocess, "run", return_value=SimpleNamespace(returncode=0)):
                translator.cp_translation_to_repo_dir_and_check_gh_branch(
                    "fr", stage, [path], "master", {path: "old"}, chapters_only=True, defer_push=True,
                )
            result = chapter.read_text(encoding="utf-8")
            self.assertIn('id="ancien-guide"', result)
            self.assertIn('id="legacy-last"', result.split("Dernière section")[0])
            self.assertNotIn('id="legacy-last"', result.split("Section ajoutée")[0])

    def test_fence_repair_keeps_localized_prose_and_bookmarks(self):
        english = (
            "Before you visit the library, remember to bring the card that we sent you "
            "because the front desk will ask to see it before you can borrow books."
        )
        french = (
            "Avant votre visite à la bibliothèque, pensez à apporter la carte que nous vous avons envoyée. "
            "Vous devrez la présenter à l’accueil pour emprunter des livres."
        )
        original = f"# Library guide\n\n{english}\n\n```text\nreader --open\n```\n"
        localized = (
            '# <span class="translation-source-anchor" id="library-guide"></span>Guide de la bibliothèque\n\n'
            f"{french}\n\n```text\nlecteur --ouvrir\n```\n"
        )
        expected = localized.replace("lecteur --ouvrir", "reader --open")
        self.assertEqual(translator.restore_chapter_fences(original, localized, "fr"), expected)

        copied = localized.replace(french, english)
        self.assertIsNone(translator.restore_chapter_fences(original, copied, "fr"))
        moved = localized.replace("\n```text", "\n## Table des matières\n\n```text")
        self.assertIsNone(translator.restore_chapter_fences(original + "\n## Index\n", moved, "fr"))

    def test_fence_repair_restores_blank_lines_around_mdbook_tabs(self):
        source = (
            "# Example\n\n{{#tabs}}\n{{#tab name=\"example.c\"}}\n\n"
            "```c\nreturn 1;\n```\n\n{{#endtab}}\n{{#endtabs}}\n"
        )
        localized = (
            "# Exemple\n\n{{#tabs}}\n{{#tab name=\"example.c\"}}\n"
            "```c\nretourner 1;\n```\n{{#endtab}}\n{{#endtabs}}\n"
        )
        expected = localized.replace(
            "}}\n```c\nretourner 1;\n```\n{{#endtab}}",
            "}}\n\n```c\nreturn 1;\n```\n\n{{#endtab}}",
        )
        self.assertEqual(translator.restore_chapter_fences(source, localized, "fr"), expected)

    def test_fence_repair_restores_fence_hidden_by_html_block(self):
        source = (
            "# Guide\n\n<details>\n<summary>Code</summary>\n\n"
            "```text\nscan --help\n```\n\n</details>\n"
        )
        localized = (
            "# Guía\n\n<details>\n<summary>Código</summary>\n"
            "```text\nscan --aide\n```\n\n</details>\n"
        )
        expected = localized.replace(
            "</summary>\n```text\nscan --aide",
            "</summary>\n\n```text\nscan --help",
        )
        self.assertEqual(translator.restore_chapter_fences(source, localized, "es"), expected)
        self.assertIsNone(translator.restore_chapter_fences(
            source, localized, "es", require_chapter_valid=False,
        ))

    def test_list_indentation_repair_changes_only_leading_spaces(self):
        source = "# Guide\n\n- Books\n  - Fiction\n  - Nonfiction\n- Periodicals\n"
        previous = "# Guide de lecture\n\n- Livres\n- Romans\n- Essais\n- Revues\n"
        expected = "# Guide de lecture\n\n- Livres\n  - Romans\n  - Essais\n- Revues\n"
        self.assertEqual(translator.restore_chapter_list_indentation(source, previous, "fr"), expected)
        self.assertIsNone(translator.restore_chapter_list_indentation(source, previous.replace("- Essais\n", ""), "fr"))
        different_marker = previous.replace("- Romans\n", "* Romans\n")
        self.assertIsNone(translator.restore_chapter_list_indentation(source, different_marker, "fr"))

    def test_list_indentation_repair_preserves_ordered_markers(self):
        source = "# Guide\n\n1. Books\n   1. Fiction\n   2. Nonfiction\n2. Periodicals\n"
        previous = "# Guide de lecture\n\n1. Livres\n1. Romans\n2. Essais\n2. Revues\n"
        expected = "# Guide de lecture\n\n1. Livres\n   1. Romans\n   2. Essais\n2. Revues\n"
        self.assertEqual(translator.restore_chapter_list_indentation(source, previous, "fr"), expected)
        for marker in ("3.", "1)"):
            with self.subTest(marker=marker):
                changed = previous.replace("1. Romans", f"{marker} Romans")
                self.assertIsNone(translator.restore_chapter_list_indentation(source, changed, "fr"))

    def test_inline_delimiter_repair_preserves_prose_and_fences(self):
        fence = "\n```text\nnamespace: backend\n```\n"
        source = "# Guide\n\nRead the `namespace: backend` setting.\n\nReview the selector.\n" + fence
        previous = "# Guide de lecture\n\nLisez le paramètre namespace: backend.\n\nVérifiez le `selector`.\n" + fence
        expected = previous.replace("paramètre namespace: backend", "paramètre `namespace: backend`")
        expected = expected.replace("`selector`", "selector")
        self.assertEqual(translator.restore_chapter_inline_delimiters(source, previous, "fr"), expected)

    def test_inline_delimiter_repair_leaves_ambiguous_or_changed_literals_for_review(self):
        source = "# Guide\n\nRead the `selector` setting.\n"
        for prose in (
            "Lisez le paramètre exemple.",
            "Lisez le paramètre `exemple`.",
            "Lisez selector ou selector selon le contexte.",
            "Lisez la valeur [selector](https://example.com).",
            "Lisez le paramètre\nselector.",
        ):
            with self.subTest(prose=prose):
                previous = f"# Guide de lecture\n\n{prose}\n"
                self.assertIsNone(translator.restore_chapter_inline_delimiters(source, previous, "fr"))

    def test_inline_delimiter_repair_preserves_list_markers_and_source_literals(self):
        source = "- Review (offset + length).\n- Compare with `0x41`.\n"
        draft = "- Vérifiez `(offset + length)`.\n- Comparez avec 0x41.\n"
        expected = "- Vérifiez (offset + length).\n- Comparez avec `0x41`.\n"
        self.assertEqual(translator.restore_chapter_inline_delimiters(source, draft, "fr"), expected)
        self.assertIsNone(translator.restore_chapter_inline_delimiters(
            source, draft.replace("offset + length", "offset + record"), "fr",
        ))

    def test_page_restores_inline_markers_in_a_list_without_retry(self):
        source = "Instructions:\n\n- Compare the value to `0x41`.\n"
        draft = "Étapes à suivre :\n\n- Comparez la valeur à 0x41.\n"
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory, "records.md")
            output = Path(directory, "fr", "records.md")
            original.write_text(source, encoding="utf-8")
            with patch.object(translator, "translate_page_chunks", return_value=draft) as translate:
                translator.translate_file("French", str(original), str(output), "gpt-4o", None, "fr")
            translate.assert_called_once()
            self.assertEqual(output.read_text(encoding="utf-8"), draft.replace("0x41", "`0x41`"))

    def test_chapter_cjk_emphasis_repair_preserves_code_and_reader_text(self):
        source = "# Station\n\nThis device is called a **station (STA)**.\n\nRun `iw list`.\n"
        previous = "# 무선 단말 안내\n\n이 장치는 **station (STA)**이라고 부릅니다.\n\n`iw list`를 실행하세요.\n"
        expected = previous.replace("(STA)**이라고", "(STA)** 이라고")
        self.assertEqual(translator.restore_chapter_emphasis(source, previous, "ko"), expected)
        changed_code = previous.replace("`iw list`", "`ip list`")
        self.assertIsNone(translator.restore_chapter_emphasis(source, changed_code, "ko"))

    def test_staging_repairs_combine_audit_headings_and_cjk_emphasis(self):
        path = "src/audit.md"
        source = (
            "# Wireless station\n\nThis device is called a **station (STA)**.\n\n"
            "| Method or signal | Log class |\n| --- | --- |\n| Update | Administrative |\n"
        )
        previous = (
            "# 무선 단말 안내\n\n이 장치는 **station (STA)**이라고 부릅니다.\n\n"
            "| Method or signal | Log class |\n| --- | --- |\n| 업데이트 | 관리 활동 |\n"
        )
        expected = previous.replace("(STA)**이라고", "(STA)** 이라고").replace(
            "| Method or signal | Log class |", "| 메서드 또는 신호 | 로그 분류 |",
        )
        with tempfile.TemporaryDirectory() as dest:
            with patch.object(translator, "markdown_blobs", return_value={path: "localized"}), patch.object(
                translator, "read_blobs", return_value={"localized": previous},
            ), patch.object(Path, "read_bytes", return_value=source.encode("utf-8")):
                pending = translator.stage_markup_repairs([path], dest, {path: "source"}, {path: "source"}, None, "ko")
            self.assertEqual(pending, [])
            self.assertEqual(Path(dest, path).read_text(encoding="utf-8"), expected)

    def test_staging_restores_code_fence_and_audit_headers_together(self):
        path = "src/audit.md"
        source = (
            "# Audit activity\n\nReview the event.\n\n"
            "```bash\naws event \\\n  --type TEST\n```\n\n"
            "| CloudTrail event | Event type |\n| --- | --- |\n"
            "| `PutAlternateContact` | Management |\n"
        )
        previous = (
            "# ऑडिट गतिविधि\n\nघटना देखें।\n\n"
            "```bash\naws event \\\n--type TEST\n```\n\n"
            "| CloudTrail event | Event type |\n| --- | --- |\n"
            "| `PutAlternateContact` | प्रबंधन |\n"
        )
        with tempfile.TemporaryDirectory() as dest:
            with patch.object(translator, "markdown_blobs", return_value={path: "localized"}), patch.object(
                translator, "read_blobs", return_value={"localized": previous},
            ), patch.object(Path, "read_bytes", return_value=source.encode("utf-8")):
                pending = translator.stage_markup_repairs(
                    [path], dest, {path: "source"}, {path: "source"}, None, "hi"
                )
            self.assertEqual(pending, [])
            repaired = Path(dest, path).read_text(encoding="utf-8")
            self.assertIn("  --type TEST", repaired)
            self.assertIn("| CloudTrail इवेंट | इवेंट का प्रकार |", repaired)
            self.assertEqual(translator.chapter_validation_problems(source, repaired, "hi"), [])

    def test_staging_markup_repairs_requires_a_current_source_checkpoint(self):
        current, advanced = "src/current.md", "src/advanced.md"
        previous = {current: "localized-current", advanced: "localized-advanced"}
        source_files = {current: "source-current", advanced: "source-advanced"}
        checkpoint = {current: "source-current", advanced: "source-old"}
        with tempfile.TemporaryDirectory() as dest:
            with patch.object(translator, "markdown_blobs", return_value=previous), patch.object(
                translator, "read_blobs", return_value={"localized-current": "existing prose"},
            ) as read, patch.object(Path, "read_bytes", return_value=b"current source"), patch.object(
                translator, "restore_chapter_fences", return_value="repaired prose",
            ) as restore:
                pending = translator.stage_markup_repairs(
                    [current, advanced], dest, source_files, checkpoint, None, "fr",
                )
            self.assertEqual(pending, [advanced])
            self.assertEqual(list(read.call_args.args[0]), ["localized-current"])
            restore.assert_called_once_with("current source", "existing prose", "fr")
            self.assertEqual(Path(dest, current).read_text(encoding="utf-8"), "repaired prose")
            self.assertFalse(Path(dest, advanced).exists())

    def test_staging_url_separator_repair_preserves_existing_translation(self):
        path = "src/logs.md"
        target = "https://docs.example.test/service-log-categories"
        drifted = "https://docs.example.test/service.log.categories"
        source = f"View the [service logs]({target}).\n"
        existing = f"Consultez les [journaux du service]({drifted}).\n"
        with tempfile.TemporaryDirectory() as dest:
            with patch.object(translator, "markdown_blobs", return_value={path: "localized"}), patch.object(
                translator, "read_blobs", return_value={"localized": existing},
            ), patch.object(Path, "read_bytes", return_value=source.encode("utf-8")):
                pending = translator.stage_markup_repairs([path], dest, {path: "source"}, {path: "source"}, None, "fr")
            self.assertEqual(pending, [])
            self.assertEqual(Path(dest, path).read_text(encoding="utf-8"), existing.replace(drifted, target))

    def test_markup_only_retries_never_create_an_openai_client(self):
        cli = str(Path(translator.__file__).resolve())
        guide, missing = "src/guide.md", "src/missing.md"
        english = "# Desk\n\nCompare the number on the desk label with `0x41`.\n"
        draft = "# Bureau\n\nComparez le numéro indiqué sur le bureau avec 0x41.\n"
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            def git(*args):
                return subprocess.check_output(["git", *args], text=True).strip()

            git("init", "--initial-branch=master")
            git("config", "user.name", "Translation test")
            git("config", "user.email", "translation@example.org")
            Path("src").mkdir()
            for path in (guide, missing):
                Path(path).write_text(english, encoding="utf-8")
            git("add", "src")
            git("commit", "-m", "English source")
            revision = git("rev-parse", "HEAD")
            git("checkout", "-b", "fr")
            Path(guide).write_text(draft, encoding="utf-8")
            git("commit", "-am", "Existing French text")
            original = git("rev-parse", "HEAD")
            git("checkout", "--detach", revision)

            args = [cli, "--language", "French", "--branch", "fr", "--api-key", "",
                    "--source-ref", revision, "--initial-source-ref", revision, "--record-source",
                    "--chapters-only", "--defer-push", "--repair-markup-only", "--file-paths"]
            with patch("openai.OpenAI") as client:
                with patch.object(sys, "argv", [*args, f"{guide},{missing}"]):
                    with self.assertRaisesRegex(SystemExit, "Markup-only repair could not validate: src/missing.md"):
                        runpy.run_path(cli, run_name="__main__")
                self.assertEqual(git("rev-parse", "fr"), original)
                with patch.object(sys, "argv", [*args, guide]):
                    runpy.run_path(cli, run_name="__main__")
                    repaired = git("rev-parse", "fr")
                    git("checkout", "--detach", revision)
                    runpy.run_path(cli, run_name="__main__")
                client.assert_not_called()

            self.assertEqual(git("rev-parse", "fr"), repaired)
            self.assertIn("avec `0x41`.", git("show", f"fr:{guide}"))

    def test_staging_inline_layout_repair_preserves_existing_translation(self):
        path = "src/records.md"
        original = "`length (2 bytes) | fields | CRC (4 bytes)`"
        altered = "`longueur (2 octets) | champs | CRC (4 octets)`"
        source = f"Use this record layout: {original}.\n"
        existing = f"Utilisez cette structure : {altered}.\n"
        with tempfile.TemporaryDirectory() as dest:
            with patch.object(translator, "markdown_blobs", return_value={path: "localized"}), patch.object(
                translator, "read_blobs", return_value={"localized": existing},
            ), patch.object(Path, "read_bytes", return_value=source.encode("utf-8")):
                pending = translator.stage_markup_repairs([path], dest, {path: "source"}, {path: "source"}, None, "fr")
            self.assertEqual(pending, [])
            self.assertEqual(Path(dest, path).read_text(encoding="utf-8"), existing.replace(altered, original))

    def test_legacy_bookmarks_survive_fixed_inline_formatting(self):
        source = "# Guide\n\nUse **the catalog**.\n\n## Books\n"
        previous = "# Guía práctica\n\nConsulte el catálogo.\n\n## Libros\n"
        localized = "# Guía de consulta\n\nConsulte **el catálogo**.\n\n## Los libros\n"
        updated = preserve_legacy_heading_anchors(source, previous, localized)
        self.assertIn('id="guía-práctica"', updated)
        self.assertIn('id="libros"', updated)
        self.assertEqual(markdown_problems(source, updated, allow_source_aliases=True), [])

    def test_legacy_bookmarks_survive_list_and_inline_code_damage_with_stable_fences(self):
        source = (
            "# Guide\n\n## Open a book\n\nOpen `reader`.\n\n"
            "```text\nfirst block\n```\n\n## Return a book\n\n"
            "```text\nsecond block\n```\n"
        )
        previous = (
            "# Guía práctica\n\n## Apertura\n\n- Abra `lector`.\n\n"
            "```text\nfirst block\n```\n\n## Devolución\n\n"
            "```text\nsecond block\n```\n"
        )
        localized = previous.replace("Apertura", "Cómo abrir").replace("Devolución", "Cómo devolver")
        localized = localized.replace("- Abra `lector`.", "Abra `reader`.")
        updated = preserve_legacy_heading_anchors(source, previous, localized)
        self.assertIn('id="apertura"', updated)
        self.assertIn('id="devolución"', updated)
        self.assertEqual(markdown_problems(source, updated, allow_source_aliases=True), [])

        broken_bold = previous.replace("Abra ", "Abra **")
        self.assertIn(translator.VISIBLE_BOLD_DELIMITERS, markdown_problems(source, broken_bold))
        self.assertEqual(preserve_legacy_heading_anchors(source, broken_bold, localized), updated)

        swapped = previous.replace("first block", "placeholder").replace("second block", "first block")
        swapped = swapped.replace("placeholder", "second block")
        self.assertEqual(preserve_legacy_heading_anchors(source, swapped, localized), localized)
        uncorroborated = previous.replace("second block", "changed block")
        self.assertEqual(preserve_legacy_heading_anchors(source, uncorroborated, localized), localized)

    def test_legacy_bookmarks_survive_an_added_references_footer(self):
        source = (
            '# Guide\n\n## Next section\n\nRead the instructions.<sup>[[1]](#references)</sup>\n\n'
            '## References\n\n- [1] [Library](https://example.org)\n'
        )
        previous = '# Guide pratique\n\n## Suite du guide\n\nLisez les instructions.\n'
        localized = (
            '# Guide de lecture\n\n## Lire ensuite\n\nSuivez les instructions.<sup>[[1]](#references)</sup>\n\n'
            '## <span class="translation-source-anchor" id="references"></span>Références\n\n'
            '- [1] [Bibliothèque](https://example.org)\n'
        )
        updated = preserve_legacy_heading_anchors(source, previous, localized)
        self.assertIn('id="guide-pratique"', updated)
        self.assertIn('id="suite-du-guide"', updated)
        self.assertEqual(updated.count('id="references"'), 1)
        self.assertEqual(markdown_problems(source, updated, allow_source_aliases=True), [])
        changed = previous.replace("Lisez les instructions.", "- Lisez les instructions.")
        self.assertEqual(preserve_legacy_heading_anchors(source, changed, localized), localized)

    def test_translation_does_not_add_an_anchor_with_an_existing_id(self):
        source = "# Introduction\n\n## Details\n"
        localized = "# Bienvenue\n\n## Introduction\n"
        preserved = preserve_source_heading_anchors(source, localized)
        self.assertNotIn('id="introduction"', preserved)
        self.assertIn('id="details"', preserved)

    def test_translation_does_not_add_a_bookmark_that_repeats_a_page_layout_id(self):
        # Cloud Translate All 47119416254 (pt) translated "## container" to
        # "## contêiner"; the bookmark "container" repeated the theme's
        # <div id="container"> and the rendered-page check failed.
        import re
        from translation_quality import PAGE_TEMPLATE_IDS, check_rendered_anchor_collisions
        source = "# GCP - Container Privesc\n\n## container\n\n## Reading room\n"
        localized = "# GCP - Container Privesc\n\n## contêiner\n\n## Sala de leitura\n"
        preserved = preserve_source_heading_anchors(source, localized)
        self.assertNotIn('id="container"', preserved)
        self.assertIn('<span class="translation-source-anchor" id="reading-room"></span>Sala de leitura', preserved)
        with tempfile.TemporaryDirectory() as directory:
            page = Path(directory, "guide.html")
            layout = '<div id="container" class="container"><main>{}</main></div>'
            heading = '<h2 id="contêiner">{}contêiner</h2>'
            page.write_text(layout.format(heading.format(
                '<span class="translation-source-anchor" id="container"></span>')), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "bookmark 'container' duplicates a rendered ID"):
                check_rendered_anchor_collisions(Path(directory))
            page.write_text(layout.format(heading.format("")), encoding="utf-8")
            check_rendered_anchor_collisions(Path(directory))

        self.assertIsNotNone(THEME_TEMPLATE, "Run the tests from the repository root, next to theme/index.hbs")
        rendered = set(re.findall(r'\sid="([^"{}]+)"', THEME_TEMPLATE.read_text(encoding="utf-8")))
        missing = {ident for ident in rendered - PAGE_TEMPLATE_IDS if not ident.startswith("bsa-zone_")}
        self.assertEqual(missing, set(), "Add new theme/index.hbs IDs to PAGE_TEMPLATE_IDS")

    @unittest.skipUnless(shutil.which("mdbook"), "mdBook is required to verify heading IDs")
    def test_translation_matches_mdbook_ids_with_unicode_alphabetic_marks(self):
        source = "# कतब\n\n## Reading room\n\n## Reading area\n\n## Reading area again\n"
        localized = "# किताब\n\n## पढ़ने की जगह\n\n## पढ़ने की जगह\n\n## A\u0301Z\n"
        preserved = preserve_source_heading_anchors(source, localized)
        self.assertIn('id="कतब"', preserved)

        class HeadingIDs(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = []

            def handle_starttag(self, tag, attrs):
                if tag in {"h1", "h2"}:
                    self.ids.append(dict(attrs).get("id"))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "src"
            src.mkdir()
            (root / "book.toml").write_text('[book]\ntitle = "Guide"\n', encoding="utf-8")
            (src / "SUMMARY.md").write_text("# Summary\n\n- [Guide](guide.md)\n", encoding="utf-8")
            (src / "guide.md").write_text(preserved, encoding="utf-8")
            subprocess.run(["mdbook", "build", directory], check=True, capture_output=True)
            html = (root / "book/guide.html").read_text(encoding="utf-8")
            rendered = HeadingIDs()
            rendered.feed(html.split("<main>", 1)[1])
            self.assertEqual([heading.anchor for heading in chapter_headings(localized)], rendered.ids)
            self.assertEqual(rendered.ids, ["किताब", "पढने-की-जगह", "पढने-की-जगह-1", "az"])
            self.assertIn('id="कतब"', html)

    def test_translation_preserves_setext_bookmarks_and_line_endings(self):
        source = "Reader guide\n============\n\nWhere to find receipts\n----------------------\n"
        localized = "Guide du lecteur\r\n================\r\n\r\nOù trouver les reçus\r\n--------------------\r\n"
        preserved = preserve_source_heading_anchors(source, localized)
        self.assertIn('id="reader-guide"></span>Guide du lecteur\r\n', preserved)
        self.assertIn('id="where-to-find-receipts"></span>Où trouver les reçus\r\n', preserved)
        self.assertEqual(preserved.count("\r\n"), localized.count("\r\n"))
        self.assertEqual(preserve_source_heading_anchors(source, preserved), preserved)
        self.assertEqual(markdown_problems(source, preserved, allow_source_aliases=True), [])

    def test_translation_restores_heading_that_contains_a_legacy_bookmark(self):
        source = '# <a href="#legacy-id" id="legacy-id"></a>Reader guide\n'
        localized = '# <a href="#legacy-id" id="legacy-id"></a>Guide du lecteur\n'
        restored = preserve_source_heading_anchors(source, localized)
        self.assertIn('id="reader-guide"', restored)
        self.assertEqual(restored.count('id="legacy-id"'), 1)

    def test_translation_restores_bookmarks_for_headings_with_references(self):
        citations = " <sup>[[1]](#references)[[2]](#references)</sup>"
        source = "# Reading room" + citations + "\n\n## References\n"
        localized = "# Salle de lecture" + citations + "\n\n## References\n"
        preserved = preserve_source_heading_anchors(source, localized)
        self.assertIn('id="reading-room-12"></span>Salle de lecture' + citations, preserved)
        self.assertEqual(preserve_source_heading_anchors(source, preserved), preserved)
        self.assertEqual(markdown_problems(source, preserved, allow_source_aliases=True), [])
        arbitrary = " <sup>2</sup>"
        self.assertEqual(
            preserve_source_heading_anchors(source.replace(citations, arbitrary), localized.replace(citations, arbitrary)),
            localized.replace(citations, arbitrary),
        )

    def test_translation_leaves_ambiguous_heading_structure_alone(self):
        source = "# Overview\n\n## Summary\n"
        localized = "# Présentation\n\n### Synthèse\n"
        self.assertEqual(preserve_source_heading_anchors(source, localized), localized)

    def test_html_check_rejects_the_stray_closing_tag_that_broke_mdbook(self):
        source = "Read <strong>the guide</strong>.\n"
        translated = "Lisez <strong>le guide</strong>.\n"
        self.assertEqual(markdown_problems(source, translated), [])
        self.assertIn("introduced unmatched HTML tags",
                      markdown_problems(source, translated + "</strong>\n"))
        self.assertIn("introduced unmatched HTML tags",
                      markdown_problems(source, translated.replace("</strong>", "")))

    def test_html_check_tolerates_a_legacy_imbalance_and_ignores_code(self):
        source = "<strong>Reminder\n\n```html\n</strong>\n```\n"
        translated = source.replace("Reminder", "Rappel")
        self.assertEqual(markdown_problems(source, translated), [])
        self.assertEqual(markdown_problems(source, translated.replace("<strong>", "")), [])

    def test_html_check_rejects_crossed_tags_even_when_all_tags_are_closed(self):
        source = (
            "<details>\n<summary><strong><em>Guide</em></strong></summary>\n\n"
            "Read <em><strong>this guide</strong></em>.\n\n</details>\n"
        )
        translated = source.replace("Read", "Lisez").replace("this guide", "ce guide")
        self.assertEqual(markdown_problems(source, translated), [])
        for first, second in (("em", "strong"), ("strong", "em")):
            with self.subTest(first=first, second=second):
                broken = translated.replace(f"</{first}></{second}>", f"</{second}></{first}>")
                self.assertEqual(
                    markdown_problems(source, broken), ["introduced incorrectly nested HTML tags"],
                )
                self.assertEqual(markdown_problems(broken, broken.replace("Lisez", "Consultez")), [])

    def test_structurally_incomplete_page_never_writes_a_translation(self):
        source = "# Receipts\n\nFirst paragraph.\n\nSecond paragraph.\n"
        incomplete = "# Reçus\n\nPremier paragraphe.\n"
        with tempfile.TemporaryDirectory() as directory:
            origin = directory + "/source.md"
            target = directory + "/target.md"
            with open(origin, "w") as stream:
                stream.write(source)
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                translator, "translate_text", return_value=incomplete
            ):
                with self.assertRaisesRegex(RuntimeError, "missing Markdown"):
                    translator.translate_file("French", origin, target, "gpt-4o", None, "fr")
            self.assertFalse(translator.os.path.exists(target))

    def test_page_restores_the_blank_line_before_the_training_footer(self):
        english = (
            "The library opens early on weekdays.\n\n## References\n\n"
            "- [1] [Schedule](https://example.org/hours)\n\n{{#include ./banners/hacktricks-training.md}}\n"
        )
        french = english.replace("The library opens early on weekdays.", "La bibliothèque ouvre tôt en semaine.")
        french = french.replace("[Schedule]", "[Horaires]")
        without_separator = french.replace("\n\n{{#include", "\n{{#include")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            source.write_text(english, encoding="utf-8")
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                translator, "translate_text", return_value=without_separator
            ):
                translator.translate_file("French", source, target, "gpt-4o", None, "fr")
            self.assertEqual(target.read_text(encoding="utf-8"), localize_reference_heading(french, "Références"))

    def test_reference_heading_keeps_the_citation_anchor_and_ignores_code(self):
        code = "```markdown\r\n## References\r\n```\r\n"
        references = "## References\r\n\r\n- [1] [Library](https://example.org/library)\r\n"
        opening = "A guide.<sup>[[1]](#references)</sup>\r\n\r\n"
        original = opening + code + "\r\n" + references
        expected = opening + code + "\r\n" + references.replace(
            "## References", '## <span class="translation-source-anchor" id="references"></span>Referências',
        )
        transformed = localize_reference_heading(original, "Referências")
        self.assertEqual(transformed, expected)
        self.assertEqual(markdown_problems(original, transformed, allow_source_aliases=True), [])
        self.assertEqual(localize_reference_heading(transformed, "Referências"), transformed)
        self.assertEqual(localize_reference_heading(code, "Referências"), code)
        conflict = original + "\r\n## Referências\r\n"
        self.assertEqual(localize_reference_heading(conflict, "Referências"), conflict)

    def test_page_structure_accepts_localized_references_heading_alias(self):
        source = (
            "Read it.<sup>[[1]](#references)</sup>\n\n"
            "## References\n\n- [1] [Library](https://example.org/library)\n"
        )
        translated = (
            "参照してください。<sup>[[1]](#references)</sup>\n\n"
            "## References\n\n- [1] [ライブラリ](https://example.org/library)\n"
        )
        translated = localize_reference_heading(translated, "参考資料")

        normalized, problems = translator.check_page_structure(source, translated, "ja")

        self.assertEqual(problems, [])
        self.assertIn('id="references"></span>参考資料', normalized)

    def test_reference_heading_localization_preserves_the_heading_level(self):
        source = "### References\n\n- [1] [Library](https://example.org/library)\n"
        expected = '### <span class="translation-source-anchor" id="references"></span>Referencias'
        localized = localize_reference_heading(source, "Referencias")
        self.assertTrue(localized.startswith(expected))
        self.assertEqual(markdown_problems(source, localized, allow_source_aliases=True), [])

    def test_copied_permission_labels_are_detected_as_reader_prose(self):
        inventory = "can read on Holds, can edit on Notices, can delete on Requests.\n"
        french = "lire Holds, modifier Notices, supprimer Requests.\n"
        self.assertTrue(translator.copied_prose(inventory, inventory))
        self.assertTrue(translator.copied_prose(inventory.replace(" on ", "\nON "), inventory))
        self.assertFalse(translator.copied_prose(inventory, french))
        self.assertFalse(translator.copied_prose(inventory, inventory, majority=True))
        for protected in (f"```text\n{inventory}```\n", f"> {inventory}"):
            self.assertFalse(translator.copied_prose(protected, protected))
        with patch.object(translator, "translate_text", side_effect=(inventory, french)) as translate:
            self.assertEqual(translator.translate_page_chunks("French", "src/page.md", [inventory],
                                                             "gpt-4o", None, "fr"), french)
        self.assertEqual(translate.call_count, 2)

    def test_known_audit_headers_are_localized_without_retrying_model_output(self):
        header = "| Event source | Log type | Logged by default? | Default visibility |"
        table = header + "\r\n| --- | --- | --- | --- |\r\n"
        example = f"\r\n```markdown\r\n{table}```\r\n"
        source = table + "| Example source | Administrative | Yes | Private |\r\n" + example
        draft = table + "| Source d’exemple | Administratif | Oui | Privée |\r\n" + example
        expected = draft.replace(
            header, "| Source de l’événement | Type de journal | Journalisé par défaut? | Visibilité par défaut |", 1,
        )
        self.assertEqual(markdown_problems(source, expected), [])
        self.assertEqual(translator.localize_audit_table_headers(source, draft, "fr"), expected)
        self.assertEqual(translator.localize_audit_table_headers(source, expected, "fr"), expected)

        def translate(_language, text, _file_path, _model, *, client, masked, retry_problems=()):
            self.assertTrue(masked)
            return text.replace("| Example source | Administrative | Yes | Private |",
                                "| Source d’exemple | Administratif | Oui | Privée |")

        with patch.object(translator, "translate_text", side_effect=translate) as translate:
            self.assertEqual(translator.translate_page_chunks("French", "src/audit.md", [source],
                                                             "gpt-4o", None, "fr"), expected)
        translate.assert_called_once()

    def test_new_audit_labels_are_detected_and_translated_in_the_matching_table(self):
        heading = "| Method or signal | Log class | Operation boundary | CloudTrail event or signal |"
        localized_heading = (
            "| Méthode ou signal | Catégorie de journal | Périmètre de l’opération | Événement ou signal CloudTrail |"
        )
        table = heading + "\n| --- | --- | --- | --- |\n"
        example = f"\n```markdown\n{table}```\n"
        source = table + "| Update | Administrative | Resource | Recorded |\n" + example
        draft = table + "| Mise à jour | Administratif | Ressource | Enregistré |\n" + example
        expected = draft.replace(heading, localized_heading, 1)
        self.assertEqual(copied_reader_labels(source, draft, "fr"), {"table_headers": 4})
        def translate(_language, text, _file_path, _model, *, client, masked, retry_problems=()):
            self.assertTrue(masked)
            return text.replace("| Update | Administrative | Resource | Recorded |",
                                "| Mise à jour | Administratif | Ressource | Enregistré |")

        with patch.object(translator, "translate_text", side_effect=translate) as translate:
            self.assertEqual(translator.translate_page_chunks(
                "French", "src/audit.md", [source], "gpt-4o", None, "fr",
            ), expected)
        translate.assert_called_once()
        self.assertEqual(copied_reader_labels(source, expected, "fr"), {})
        self.assertEqual(markdown_problems(source, expected), [])
        self.assertEqual(translator.localize_audit_table_headers(source, expected, "fr"), expected)

    def test_localizes_plain_audit_heading_punctuation_variants(self):
        separator = "| --- | --- | --- | --- |\n"
        source = "| CloudTrail event | Audit service method | Logged by default? | **Event type** |\n" + separator
        draft = "| CloudTrail-Event | Audit service/method | ¿Logged by default? | **Event type** |\n" + separator
        expected = (
            "| Evento de CloudTrail | Método del servicio de auditoría | "
            "¿Se registra de forma predeterminada? | **Event type** |\n" + separator
        )
        self.assertEqual(translator.localize_audit_table_headers(source, draft, "es"), expected)

    def test_localizes_compound_audit_heading_without_a_plain_label_in_the_page(self):
        source = "| CloudTrail event |\n| --- |\n| `sample` |\n"
        draft = source.replace("CloudTrail event", "CloudTrail-Event")
        expected = source.replace("CloudTrail event", "CloudTrail-Ereignis")
        self.assertEqual(translator.localize_audit_table_headers(source, draft, "de"), expected)
        self.assertEqual(markdown_problems(source, expected), [])

    def test_audit_header_glossary_requires_matching_source_cells(self):
        source = "| Operation | Log type | Audit log method |\n| --- | --- | --- |\n"
        draft = "| Log type | Type de journal | `Audit log method` |\n| --- | --- | --- |\n"
        self.assertEqual(translator.localize_audit_table_headers(source, draft, "fr"), draft)

    def test_page_retries_copied_prose_before_writing_output(self):
        english = "This is the original text and it should be translated before publication.\n"
        french = "Ce texte doit être traduit avant sa publication.\n"
        with tempfile.TemporaryDirectory() as directory:
            source = directory + "/source.md"
            target = directory + "/output.md"
            with open(source, "w") as stream:
                stream.write(english)
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                translator, "translate_text", side_effect=[english, french]
            ) as translate:
                translator.translate_file("French", source, target, "gpt-4o", None, "fr")
            with open(target) as stream:
                self.assertEqual(stream.read(), french)
        self.assertEqual(translate.call_count, 2)

    def test_page_uses_quality_model_after_chunk_language_retries_are_exhausted(self):
        english = "This is the original text and it should be translated before publication.\n"
        french = "Ce texte doit être traduit avant sa publication.\n"
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            output = Path(directory) / "output.md"
            source.write_text(english, encoding="utf-8")
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                translator, "translate_text", side_effect=(english, english, english, french),
            ) as translate:
                translator.translate_file("French", source, output, "gpt-4o", None, "fr",
                                          fallback_model=lambda: "gpt-4.1")
            self.assertEqual([call.args[3] for call in translate.call_args_list],
                             ["gpt-4o", "gpt-4o", "gpt-4o", "gpt-4.1"])
            self.assertEqual(output.read_text(encoding="utf-8"), french)

    def test_chunk_language_fallback_keeps_only_a_structurally_valid_prefix(self):
        first = "Start by reading the [library guide](guide.md) and checking your account.\n\n"
        second = "This is the original text and it should be translated before publication.\n"
        localized_first = "Consultez le [guide](guide.md) et vérifiez votre compte.\n\n"
        localized_second = "Ce texte doit être traduit avant sa publication.\n"

        for prefix, reused in ((localized_first, True), (localized_first.replace("guide.md", "other.md"), False)):
            with self.subTest(reused=reused), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "source.md"
                output = Path(directory) / "output.md"
                source.write_text(first + second, encoding="utf-8")
                responses = [prefix, second, second, second]
                if not reused:
                    responses.append(localized_first)
                responses.append(localized_second)
                with (patch.object(translator, "split_text", return_value=[first, second]),
                      patch.object(translator, "translate_text", side_effect=responses) as translate):
                    translator.translate_file("French", source, output, "gpt-4o", None, "fr",
                                              fallback_model=lambda: "gpt-4.1")
                expected = [(first, "gpt-4o")] + [(second, "gpt-4o")] * 3
                if not reused:
                    expected.append((first, "gpt-4.1"))
                expected.append((second, "gpt-4.1"))
                self.assertEqual([(call.args[1], call.args[3]) for call in translate.call_args_list], expected)
                self.assertEqual(output.read_text(encoding="utf-8"), localized_first + localized_second)

    def test_page_discards_reused_chunks_if_the_reassembled_page_fails_validation(self):
        first = "Open the guide and read the notice before visiting the library.\n\n"
        second = "This is the original text and it should be translated before publication.\n"
        english = first + second
        draft = "Ouvrez le guide et lisez l’avis avant votre visite.\n\n"
        revised = "Consultez le guide et l’avis avant de visiter la bibliothèque.\n\n"
        final = "Ce texte doit être traduit avant sa publication.\n"
        check = translator.check_page_structure

        def check_reassembled_page(source, localized, branch):
            if source == english and localized == draft + final:
                return localized, ["emptied prose in Markdown paragraphs"]
            return check(source, localized, branch)

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            output = Path(directory) / "output.md"
            source.write_text(english, encoding="utf-8")
            with (patch.object(translator, "split_text", return_value=[first, second]),
                  patch.object(translator, "check_page_structure", side_effect=check_reassembled_page),
                  patch.object(translator, "translate_text", side_effect=[
                      draft, second, second, second, final, revised, final,
                  ]) as translate):
                translator.translate_file("French", source, output, "gpt-4o", None, "fr",
                                          fallback_model=lambda: "gpt-4.1")
            self.assertEqual([call.args[1] for call in translate.call_args_list[-3:]], [second, first, second])
            self.assertEqual(output.read_text(encoding="utf-8"), revised + final)

    def test_retry_rejects_a_request_for_source_in_place_of_a_short_label(self):
        source = "**Output:**\n"
        request = "**Veuillez fournir le contenu du fichier à traduire.**\n"
        localized = "**Résultat :**\n"
        self.assertEqual(markdown_problems(source, request), [])
        self.assertEqual(translator.translation_request_locations(source, request), [{"line": 1, "end_line": 1}])
        self.assertFalse(translator.translation_request_locations(request, request))
        self.assertFalse(translator.translation_request_locations(source, f"```text\n{request}```\n> {request}"))
        swahili = "Tafadhali tuma maudhui ya faili `src/guide.md` ili niyatafsiri.\n"
        self.assertTrue(translator.translation_request_locations(source, swahili))
        with patch.object(translator, "translate_text", side_effect=(request, localized)) as translate:
            result = translator.translate_page_chunks("French", "src/guide.md", [source], "gpt-4o", None, "fr")
        self.assertEqual(result, localized)
        self.assertEqual(translate.call_count, 2)

    def test_standalone_korean_request_for_markdown_is_rejected(self):
        source = "### Screenshot\n"
        request = "번역할 원문이 제공되지 않았습니다. Markdown 내용을 붙여 넣거나 스크린샷을 업로드해 주세요.\n"
        self.assertEqual(translator.translation_request_locations(source, request), [{"line": 1, "end_line": 1}])
        self.assertFalse(translator.translation_request_locations(request, request))
        self.assertFalse(translator.translation_request_locations(source, f"```text\n{request}```\n> {request}"))
        self.assertFalse(translator.translation_request_locations(source, "스크린샷을 업로드해 주세요.\n"))

    def test_standalone_requests_to_send_a_screenshot_are_rejected(self):
        source = "### Screenshot\n"
        requests = (
            "Please provide the screenshot or source text to translate.",
            "Bitte lade den Screenshot hoch oder füge den Markdown-Inhalt hier ein, damit ich ihn übersetzen kann.",
            "翻訳するテキストまたはスクリーンショットが提供されていません。翻訳対象の内容を送ってください。",
        )
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(translator.translation_request_locations(source, request), [
                    {"line": 1, "end_line": 1},
                ])
                self.assertFalse(translator.translation_request_locations(source, f"> {request}\n"))
        self.assertFalse(translator.translation_request_locations(source, "Bitte lade den Screenshot hoch.\n"))

    def test_page_retries_copied_section_headings_and_preserves_bookmarks(self):
        source_text = "# BookStack\n\n## **Requirements** {#requirements}\n\n## References\n"
        localized = source_text.replace("**Requirements**", "**Prérequis**")
        self.assertEqual(copied_heading_count(source_text, source_text, "fr"), 1)
        self.assertEqual(copied_heading_count(source_text, localized, "fr"), 0)
        code = "# `Requirements`\n"
        self.assertEqual(copied_heading_count(code, code, "fr"), 0)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            source.write_text(source_text, encoding="utf-8")
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                translator, "translate_text", side_effect=[source_text, localized],
            ) as translate:
                translator.translate_file("French", source, target, "gpt-4o", None, "fr")
            self.assertEqual(translate.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), localize_reference_heading(localized, "Références"))

    def test_linked_sponsor_headings_keep_brands_but_translate_descriptions(self):
        source = (
            "### [Beaki — Food that fits you](https://example.org/food)\n"
            "### [8kSec Academy – In-Depth Mobile & AI Security Courses](https://example.org/courses)\n"
            "### [STM Cyber](https://example.org/partner)\n"
        )
        localized = source.replace("Food that fits you", "Chakula kinachokufaa").replace(
            "In-Depth Mobile & AI Security Courses", "Kozi za kina za usalama wa vifaa vya mkononi na akili bandia"
        )
        self.assertEqual(copied_heading_count(source, source, "sw"), 2)
        self.assertEqual(copied_heading_count(source, localized, "sw"), 0)
        self.assertEqual(markdown_problems(source, localized), [])

    def test_copied_welcome_link_labels_are_distinct_from_brand_names(self):
        english = (
            "[HackTricks Cloud repository](https://github.com/HackTricks-wiki/hacktricks-cloud)\n\n"
            "- [1] [**HackTricks-wiki/hacktricks** — GitHub repository](https://github.com/HackTricks-wiki/hacktricks)\n"
            "- [2] [GitHub Sponsors — Carlos Polop](https://github.com/sponsors/carlospolop)\n"
        )
        localized = english.replace("HackTricks Cloud repository", "HackTricks Cloudのリポジトリ").replace(
            "GitHub repository", "GitHubリポジトリ",
        )
        self.assertEqual(copied_reader_labels(english, english, "ja"), {"link_labels": 2})
        self.assertEqual(copied_reader_labels(english, localized, "ja"), {})
        self.assertEqual(markdown_problems(english, localized), [])
        german = english.replace("HackTricks Cloud repository", "HackTricks-Cloud-Repository").replace(
            "GitHub repository", "GitHub-Repository",
        )
        self.assertEqual(copied_reader_labels(english, english, "de"), {"link_labels": 2})
        self.assertEqual(copied_reader_labels(english, german, "de"), {})
        self.assertEqual(markdown_problems(english, german), [])

    def test_reader_action_link_labels_are_checked_without_flagging_names_or_code(self):
        source = (
            "[**Learn more**](guide.md)\n\n"
            "[Read the guide to getting started with the example project](start.md)\n\n"
            "[Read the Docs](https://readthedocs.org/)\n\n"
            "[`read more`](command.md)\n\n"
            "[https://example.org](https://example.org)\n"
        )
        localized = source.replace("Learn more", "En savoir plus").replace(
            "Read the guide to getting started with the example project",
            "Lisez le guide de prise en main du projet d’exemple",
        )
        self.assertEqual(copied_reader_labels(source, source, "fr"), {"link_labels": 2})
        self.assertEqual(copied_reader_labels(source, localized, "fr"), {})
        self.assertEqual(markdown_problems(source, localized), [])

    def test_generic_navigation_headings_are_checked_without_treating_cognates_as_english(self):
        original = "# Introduction\n\n## **Overview**\n\n## Further reading\n\n## See also\n\n## Examples\n"
        localized = (
            original.replace("Overview", "Présentation").replace("Further reading", "Pour aller plus loin")
            .replace("See also", "Voir aussi").replace("Examples", "Exemples")
        )
        self.assertEqual(copied_heading_count(original, original, "fr"), 4)
        self.assertEqual(copied_heading_count(original, localized, "fr"), 0)

    def test_copied_headings_are_reported_alongside_missing_sections(self):
        source = "# Introduction\n\n## Overview\n\n### Code Example\n\n## Further reading\n"
        localized = "# Introduction\n\n## Further reading\n\n## Présentation\n"
        self.assertTrue(markdown_problems(source, localized))
        self.assertEqual(copied_heading_count(source, localized, "fr"), 1)
        self.assertEqual(copied_heading_count(source, localized.replace("Further reading", "À lire aussi"), "fr"), 0)

    def test_common_section_headings_must_be_localized_unless_shared(self):
        source = ("## Background\n\n## Introduction\n\n## Limitations\n\n## Summary\n\n## Conclusion\n"
                  "\n## Setter & Getter\n\n## Protocols\n")
        french = (source.replace("Background", "Contexte").replace("Summary", "Résumé")
                  .replace("Setter & Getter", "Accesseurs en lecture et en écriture").replace("Protocols", "Protocoles"))
        self.assertEqual(copied_heading_count(source, source, "de"), 7)
        self.assertEqual(copied_heading_count(source, source, "fr"), 4)
        self.assertEqual(copied_heading_count(source, french, "fr"), 0)
        source = "## Code Example\n\n## Classification head\n\n## Loss functions\n\n## GPTModel\n"
        vietnamese = "## Ví dụ mã\n\n## Đầu phân loại\n\n## Hàm mất mát\n\n## GPTModel\n"
        self.assertEqual(copied_heading_count(source, source, "vi"), 3)
        self.assertEqual(copied_heading_count(source, vietnamese, "vi"), 0)

    def test_spanish_generic_headings_are_rejected_in_other_locales(self):
        source = "## Basic Information\n\n### Security perspective\n\n## Enumerate resources\n"
        spanish = "## Información básica\n\n### Perspectiva de seguridad\n\n## Enumerar recursos\n"
        portuguese = "## Informação básica\n\n### Perspectiva de segurança\n\n## Enumerar recursos\n"
        self.assertEqual(copied_heading_count(source, spanish, "es"), 0)
        self.assertEqual(copied_heading_count(source, spanish, "de"), 3)
        self.assertEqual(copied_heading_count(source, portuguese, "pt"), 0)

    def test_page_retries_spanish_prose_in_an_otherwise_localized_chapter(self):
        spanish = (
            "La biblioteca ofrece una colección que los lectores pueden consultar con una tarjeta. "
            "También pueden pedir más información cuando visiten el mostrador de la entrada.",
            "Los lectores que necesitan una sala pueden pedir una reserva con el formulario. "
            "Las solicitudes se revisan desde el mostrador y también pueden enviarse por correo.",
        )
        self.assertEqual(suspected_spanish_blocks("\n\n".join(spanish), "fr"), 2)
        self.assertEqual(suspected_spanish_blocks("\n\n".join(spanish), "es"), 0)
        self.assertEqual(suspected_spanish_blocks("\n\n".join("> " + text for text in spanish), "fr"), 0)
        self.assertEqual(suspected_spanish_blocks("```text\n" + "\n\n".join(spanish) + "\n```\n", "fr"), 0)
        source = (
            "The library opens at noon.\n\nAll readers need a card to use the collection.\n\n"
            "Groups can request a room by sending the form to the library.\n\nAsk for help at the desk.\n"
        )
        mixed = "La bibliothèque ouvre à midi.\n\n" + "\n\n".join(spanish) + "\n\nDemandez de l'aide à l'accueil.\n"
        complete = (
            "La bibliothèque ouvre à midi.\n\nIl faut une carte pour consulter les collections.\n\n"
            "Les groupes peuvent réserver une salle en envoyant le formulaire à la bibliothèque.\n\n"
            "Demandez de l'aide à l'accueil.\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            original.write_text(source, encoding="utf-8")
            with (patch.object(translator, "split_text", return_value=[source]),
                  patch.object(translator, "wrong_language", return_value=False),
                  patch.object(translator, "translate_text", side_effect=[mixed, complete]) as request):
                translator.translate_file("French", original, target, "gpt-4o", None, "fr")
            self.assertEqual(request.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), complete)

    def test_protected_markup_failure_retries_smaller_markdown_chunks(self):
        source = "# Guide\n\nRead the chapter.\n\n<sup>[[1]](#references)</sup>\n"
        localized = "# Guide\n\nLisez le chapitre.\n\n<sup>[[1]](#references)</sup>\n"
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            original.write_text(source, encoding="utf-8")
            with (patch.object(translator, "split_text", side_effect=[[source], [source[:9], source[9:]]]) as split,
                  patch.object(translator, "translate_page_chunks", side_effect=[
                      RuntimeError("Page source.md changed protected markup after retries"), localized,
                  ]) as translate):
                translator.translate_file("French", original, target, "gpt-4o", None, "fr")
            self.assertEqual(split.call_args_list[-1].kwargs["max_tokens"], 700)
            self.assertEqual(translate.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), localized)

    def test_one_paragraph_in_a_third_language_fails_the_page(self):
        english = (
            "The service records every command.\n\n"
            "The audit trail shows that an operator opened a shell in a specific container, but not what "
            "the operator did there, including reading the task role credentials from the metadata endpoint.\n"
        )
        finnish = (
            "Kirjausketju näyttää, että operaattori avasi komentotulkin tietyssä säilössä, mutta ei sitä, "
            "mitä operaattori siellä teki, mukaan lukien tehtäväroolin tunnistetietojen lukeminen "
            "metatietojen päätepisteestä ja niiden käyttäminen myöhemmin muualla."
        )
        italian = (
            "Il registro di controllo mostra che un operatore ha aperto una shell in un container specifico, "
            "ma non cosa abbia fatto lì, inclusa la lettura delle credenziali del ruolo dell'attività "
            "dall'endpoint dei metadati."
        )
        self.assertTrue(introduces_foreign_prose(english, f"Il servizio registra ogni comando.\n\n{finnish}\n", "it"))
        self.assertFalse(introduces_foreign_prose(english, f"Il servizio registra ogni comando.\n\n{italian}\n", "it"))
        # English left in the page and a third language quoted by the source are other checks' business.
        self.assertFalse(introduces_foreign_prose(english, english, "it"))
        self.assertFalse(introduces_foreign_prose(f"{english}\n{finnish}\n", f"{italian}\n\n{finnish}\n", "it"))

    def test_page_retries_one_spanish_paragraph_in_german_prose(self):
        english = (
            "The library opens at noon.\n\n"
            "Readers can reserve a room by filling out the form at the front desk. "
            "They can ask about opening hours and available dates at the same desk.\n"
        )
        spanish = (
            "Los lectores que necesitan una sala pueden pedir una reserva con el formulario del mostrador, "
            "donde también pueden consultar las solicitudes pendientes y obtener más información sobre "
            "los horarios de la biblioteca."
        )
        mixed = f"Die Bibliothek öffnet um zwölf Uhr.\n\n{spanish}\n"
        german = (
            "Die Bibliothek öffnet um zwölf Uhr.\n\n"
            "Leser können am Empfang ein Formular ausfüllen, um einen Raum zu reservieren. "
            "Dort erfahren sie auch die Öffnungszeiten und die verfügbaren Termine.\n"
        )
        self.assertTrue(introduces_spanish_prose(english, mixed, "de"))
        self.assertFalse(introduces_spanish_prose(english, mixed, "es"))
        self.assertFalse(introduces_spanish_prose(f"{english}\n{spanish}", mixed, "de"))
        # One Spanish paragraph is enough in closely related languages too.
        for language, text in (("it", "La biblioteca apre a mezzogiorno."), ("fr", "La bibliothèque ouvre à midi.")):
            self.assertTrue(introduces_spanish_prose(english, f"{text}\n\n{spanish}\n", language))

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "translated.md"
            source.write_text(english, encoding="utf-8")
            with (patch.object(translator, "split_text", return_value=[english]),
                  patch.object(translator, "wrong_language", return_value=False),
                  patch.object(translator, "translate_text", side_effect=[mixed, german]) as request):
                translator.translate_file("German", source, target, "primary", None, "de")
            self.assertEqual(request.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), german)

    def test_spanish_sentence_inside_localized_paragraph_is_visible_in_review(self):
        french = (
            "La bibliothèque ouvre à midi du lundi au vendredi. Les visiteurs peuvent consulter les livres "
            "sur place ou les emprunter avec leur carte. Le personnel accueille les groupes dans une salle "
            "réservée et donne des renseignements sur les collections. "
        )
        spanish = (
            "Los lectores que necesitan una sala pueden pedir una reserva con el formulario del mostrador, "
            "donde también pueden consultar las solicitudes pendientes y obtener más información sobre "
            "los horarios de la biblioteca."
        )
        mixed = french + spanish
        self.assertEqual(suspected_spanish_blocks(mixed, "fr"), 0)
        self.assertEqual(suspected_spanish_blocks(mixed, "fr", include_mixed_sentences=True), 1)
        self.assertEqual(suspected_spanish_blocks("> " + mixed, "fr", include_mixed_sentences=True), 0)

    def test_page_retries_unfamiliar_cyrillic_words_in_chinese_prose(self):
        source = "Before starting, finish preparing and follow the library guide.\n"
        mixed = "开始前请完成 подготовка，然后按图书馆指南操作。"
        localized = "开始前请完成准备工作，然后按图书馆指南操作。"
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            original.write_text(source, encoding="utf-8")
            with (patch.object(translator, "split_text", return_value=[source]),
                  patch.object(translator, "translate_text", side_effect=[mixed, localized]) as request):
                translator.translate_file("Chinese", original, target, "gpt-4o", None, "zh")
            self.assertEqual(request.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), localized + "\n")

    def test_page_retries_short_copied_image_descriptions(self):
        english = '![Library logo](library.svg)\n'
        korean = '![도서관 로고](library.svg)\n'
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            source.write_text(english, encoding="utf-8")
            with patch.object(translator, "reportTokens", return_value=1), patch.object(
                translator, "translate_text", side_effect=[english, korean],
            ) as translate:
                translator.translate_file("Korean", source, target, "gpt-4o", None, "ko")
            self.assertEqual(translate.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), korean)

    def test_page_rejects_a_copied_tooltip_defined_in_a_separate_chunk(self):
        link = '[Map][room]\n\n'
        definition = '[room]: rooms.png "View the map of the building"\n'
        translated_link = '[Plan][room]\n\n'
        translated_definition = '[room]: rooms.png "Voir le plan du bâtiment"\n'
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            source.write_text(link + definition, encoding="utf-8")
            with patch.object(translator, "split_text", return_value=[link, definition]):
                with patch.object(translator, "translate_text", side_effect=[translated_link, definition] * 2):
                    with self.assertRaisesRegex(RuntimeError, "untranslated reader labels"):
                        translator.translate_file("French", source, target, "gpt-4o", None, "fr")
                self.assertFalse(target.exists())
                with patch.object(translator, "translate_text", side_effect=[
                    translated_link, definition, translated_link, translated_definition,
                ]):
                    translator.translate_file("French", source, target, "gpt-4o", None, "fr")
            self.assertEqual(target.read_text(encoding="utf-8"), translated_link + translated_definition)

    def test_page_retries_an_english_sentence_copied_from_a_different_chunk(self):
        first = (
            "The branch library has reopened after the renovations and is open to all visitors.\n\n"
            "Groups can reserve the meeting room by filling in the form at reception.\n\n"
        )
        second = "The library will send you a confirmation email when your request has been approved.\n"
        translated_first = (
            "La bibliothèque de quartier a rouvert ses portes après les travaux. "
            "Elle accueille de nouveau toutes les personnes qui souhaitent consulter les collections.\n\n"
            "Les groupes peuvent réserver la salle de réunion en remplissant le formulaire à l’accueil.\n\n"
        )
        mixed_first = translated_first.rstrip() + " " + second.strip() + "\n\n"
        translated_second = "La bibliothèque vous enverra un courriel de confirmation après validation de votre demande.\n"

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "output.md"
            source.write_text(first + second, encoding="utf-8")
            with (patch.object(translator, "split_text", return_value=[first, second]),
                  patch.object(translator, "translate_text", side_effect=[
                      mixed_first, translated_second, translated_first, translated_second,
                  ]) as request):
                translator.translate_file("French", source, target, "gpt-4o", None, "fr")
            self.assertEqual(request.call_count, 4)
            self.assertIn("returned untranslated or wrong-language reader prose", request.call_args.kwargs["retry_problems"])
            self.assertEqual(target.read_text(encoding="utf-8"), translated_first + translated_second)

    def test_failed_page_fails_the_entire_batch(self):
        calls = []

        def translate(_language, path, _destination, _model, _client):
            calls.append(path)
            if path == "src/broken.md":
                raise RuntimeError("API failed")

        with tempfile.TemporaryDirectory() as destination:
            with patch.object(translator, "_get_encoding_for_model"), patch.object(translator, "translate_file", side_effect=translate):
                with self.assertRaisesRegex(RuntimeError, "1 pages failed translation.*src/broken.md: API failed") as failure:
                    translator.translate_selected_files(
                        "French", ["src/okay.md", "src/broken.md"], destination, "gpt-4o", None, 2
                    )
                self.assertEqual(str(failure.exception.__cause__), "API failed")
        self.assertCountEqual(calls, ["src/okay.md", "src/broken.md"])

    def test_failed_batch_reuses_only_validated_chapter_drafts(self):
        source = "# Room\n\nUse the lamp when the room is too dark to read the directions.\n\n```text\non\n```\n"
        localized = "# Salle\n\nAllumez la lampe si la pièce est trop sombre pour lire les consignes.\n\n```text\non\n```\n"
        good, broken, corrupt = ("src/complete.md", "src/failed.md", "src/stale.md")
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            Path("src").mkdir()
            for path in (good, broken, corrupt):
                Path(path).write_text(source, encoding="utf-8")
            drafts = {path: Path("cache", path) for path in (good, broken, corrupt)}

            def translate(_language, path, destination, _model, _client, *, branch):
                if path == broken:
                    raise RuntimeError("API failed")
                output = Path(destination)
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(localized, encoding="utf-8")

            with tempfile.TemporaryDirectory() as destination:
                with (
                    patch.object(translator, "_get_encoding_for_model"),
                    patch.object(translator, "translate_file", side_effect=translate),
                    self.assertRaisesRegex(RuntimeError, "1 pages failed translation"),
                ):
                    translator.translate_selected_files(
                        "French", [good, broken], destination, "gpt-4o", None, 2, "fr", drafts=drafts,
                    )

            self.assertFalse(drafts[broken].exists())
            drafts[corrupt].write_text(localized.replace("\non\n", "\noff\n"), encoding="utf-8")
            with tempfile.TemporaryDirectory() as retry:
                self.assertEqual(translator.restore_translation_drafts(drafts, retry, "fr"), {good})
                self.assertEqual(Path(retry, good).read_text(encoding="utf-8"), localized)
                self.assertFalse(Path(retry, corrupt).exists())
                self.assertEqual(translator.restore_translation_drafts(drafts, retry, "ja"), set())

    def test_keep_going_returns_failed_pages_and_removes_their_staged_files(self):
        def translate(_language, path, destination, _model, _client):
            Path(destination).parent.mkdir(parents=True, exist_ok=True)
            Path(destination).write_text("partial output", encoding="utf-8")
            if path == "src/broken.md":
                raise RuntimeError("copied English prose")

        with tempfile.TemporaryDirectory() as destination:
            with patch.object(translator, "_get_encoding_for_model"), patch.object(translator, "translate_file", side_effect=translate):
                failed = translator.translate_selected_files(
                    "French", ["src/okay.md", "src/broken.md"], destination, "gpt-4o", None, 2, keep_going=True,
                )
            self.assertEqual(failed, ["src/broken.md"])
            self.assertTrue(Path(destination, "src/okay.md").is_file())
            self.assertFalse(Path(destination, "src/broken.md").exists())

    def test_rejected_page_does_not_block_the_validated_pages_of_its_batch(self):
        cli = str(Path(translator.__file__).resolve())
        good, bad = "src/guide.md", "src/desk.md"
        guide = "# Reading guide\n\nOpen the [library](https://example.org/library) before you read the catalog.\n"
        guide_fr = "# Guide de lecture\n\nOuvrez la [bibliothèque](https://example.org/library) avant de lire le catalogue.\n"
        desk = "# Desk\n\nCompare the number on the desk label before you leave the reading room.\n"
        desk_fr = "# Bureau\n\nComparez le numéro de l'étiquette du bureau avant de quitter la salle de lecture.\n"
        old_desk = "# Bureau\n\nAncienne traduction du bureau.\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

            git("init", "--bare", str(root / "remote.git"))
            git("init", "-b", "master")
            git("config", "user.name", "Translation Fixture")
            git("config", "user.email", "fixture@example.com")
            git("remote", "add", "origin", str(root / "remote.git"))
            for folder in ("src", "src/images", "theme"):
                (repo / folder).mkdir()
            for name in (".gitignore", "src/robots.txt", "src/images/.keep", "theme/.keep",
                         "hacktricks-preprocessor.py", "book.toml"):
                (repo / name).touch()
            (repo / good).write_text(guide, encoding="utf-8")
            (repo / bad).write_text(desk.replace("reading room", "room"), encoding="utf-8")
            git("add", "-A")
            git("commit", "-m", "English v1")
            initial = git("rev-parse", "HEAD")
            git("checkout", "-b", "fr")
            (repo / bad).write_text(old_desk, encoding="utf-8")
            git("commit", "-am", "Existing French desk page")
            git("push", "origin", "fr")
            git("checkout", "master")
            (repo / bad).write_text(desk, encoding="utf-8")
            git("commit", "-am", "English v2")
            revision = git("rev-parse", "HEAD")
            rejected = root / "rejected.txt"
            drafts = root / "drafts"
            requests = []

            def run(answers):
                def complete(**kwargs):
                    text = kwargs["messages"][-1]["content"]
                    requests.append(text)
                    output = next((answer for source, answer in answers.items() if source in text), text)
                    return SimpleNamespace(choices=[
                        SimpleNamespace(message=SimpleNamespace(content=output), finish_reason="stop")
                    ])

                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=complete)))
                git("checkout", "--detach", revision)
                argv = [cli, "--language", "French", "--branch", "fr", "--model", "gpt-4o", "--api-key", "fixture",
                        "--source-ref", revision, "--initial-source-ref", initial, "--record-source",
                        "--file-paths", f"{good},{bad}", "--draft-dir", str(drafts), "--rejected-file", str(rejected)]
                with patch("openai.OpenAI", return_value=client), patch.object(sys, "argv", argv):
                    runpy.run_path(cli, run_name="__main__")

            def recorded():
                return json.loads(git("show", "fr:.translation-source-blobs.json"))["sources"]

            with chdir(repo):
                # The model copies the English desk page, so only the guide passes validation.
                for _ in range(2):
                    with self.assertRaises(SystemExit) as stopped:
                        run({guide: guide_fr})
                    self.assertEqual(stopped.exception.code, 3)
                    self.assertEqual(rejected.read_text(encoding="utf-8"), f"{bad}\n")
                    self.assertEqual(git("rev-parse", "fr"), git("rev-parse", "origin/fr"))
                    self.assertIn("Ouvrez la [bibliothèque]", git("show", f"origin/fr:{good}"))
                    self.assertEqual(git("show", f"origin/fr:{bad}"), old_desk.strip())
                    self.assertIn(good, recorded())
                    self.assertNotIn(bad, recorded())
                    self.assertEqual(git("status", "--porcelain"), "")
                # English v1, the existing French page, and one partial publish: the rerun adds nothing.
                self.assertEqual(len(git("rev-list", "fr").splitlines()), 3)
                published_guide = git("show", f"fr:{good}")

                # The retry reuses the guide draft and records the repaired desk page.
                requests.clear()
                run({desk: desk_fr})
                self.assertFalse(any(guide in request for request in requests))
                self.assertIn("Comparez le numéro", git("show", f"origin/fr:{bad}"))
                self.assertEqual(git("show", f"origin/fr:{good}"), published_guide)
                self.assertEqual(recorded()[bad], git("rev-parse", f"{revision}:{bad}"))

    def test_broken_directives_retry_with_exact_source_markup(self):
        source = "Read this.\n{{#ref}}\n../README.md\n{{#endref}}\nMore details."

        class Client:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kwargs):
                        content = kwargs["messages"][-1]["content"]
                        if "__HTC_STRUCT_" in content:
                            result = content.replace("Read this.", "Lee esto.").replace("More details.", "Más detalles.")
                        else:
                            result = "Lee esto. Más detalles."  # Model dropped the ref block.
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        translated = translator.translate_text("Spanish", source, "src/page.md", "gpt-4o", client=Client())
        self.assertIn("Lee esto.", translated)
        self.assertIn("Más detalles.", translated)
        self.assertIn("{{#ref}}\n../README.md\n{{#endref}}", translated)

    def test_ref_path_is_restored_without_losing_translated_prose(self):
        source = "Read this.\n{{#ref}}\n../gcp-cloudfunctions-privesc.md\n{{#endref}}\nMore details."

        class Client:
            class chat:
                class completions:
                    @staticmethod
                    def create(**_kwargs):
                        result = "Lee esto.\n{{#ref}}\n../gcp-cloud-functions-privesc.md\n{{#endref}}\nMás detalles."
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        translated = translator.translate_text("Spanish", source, "src/page.md", "gpt-4o", client=Client())
        self.assertEqual(
            translated,
            "Lee esto.\n{{#ref}}\n../gcp-cloudfunctions-privesc.md\n{{#endref}}\nMás detalles.",
        )

    def test_broken_references_retry_with_exact_source_citations(self):
        source = "Read this.<sup>[[1]](#references)</sup>\n\n## References\n\n- [1] [AWS API](https://example.com/api)"

        class Client:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kwargs):
                        content = kwargs["messages"][-1]["content"]
                        if "__HTC_STRUCT_" in content:
                            result = content.replace("Read this.", "Lee esto.")
                        else:
                            result = "Lee esto.\n\n## Referencias"  # Model dropped citations.
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        translated = translator.translate_text("Spanish", source, "src/page.md", "gpt-4o", client=Client())
        self.assertIn("Lee esto.<sup>[[1]](#references)</sup>", translated)
        self.assertIn("## References", translated)
        self.assertIn("- [1] [AWS API](https://example.com/api)", translated)

    def test_placeholder_loss_translates_prose_around_protected_spans(self):
        source = "Read this.\n{{#include ./banner.md}}\nMore details."

        class Client:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kwargs):
                        content = kwargs["messages"][-1]["content"]
                        if "__HTC_STRUCT_" in content:
                            result = "El modelo omitió el marcador"
                        elif "{{#include" in content:
                            result = "El modelo omitió la directiva"
                        else:
                            result = content.replace("Read this.", "Lee esto.").replace("More details.", "Más detalles.")
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        translated = translator.translate_text("Spanish", source, "src/page.md", "gpt-4o", client=Client())
        self.assertIn("Lee esto.\n{{#include ./banner.md}}\nMás detalles.", translated)

    def test_recovery_does_not_reuse_a_literal_placeholder_in_the_source(self):
        source = "Read the label `__HTC_STRUCT_0000__`.\n{{#include ./banner.md}}\nMore details."
        expected = "Lee la etiqueta `__HTC_STRUCT_0000__`.\n{{#include ./banner.md}}\nMás detalles."

        def create(**kwargs):
            original = kwargs["messages"][-1]["content"]
            result = original.replace("Read the label", "Lee la etiqueta").replace("More details.", "Más detalles.")
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        with patch.object(FailingClient.chat.completions, "create", side_effect=create) as request:
            result = translator.translate_around_protected_markup("Spanish", source, "src/page.md", "gpt-4o", FailingClient())
        self.assertEqual(result, expected)
        request.assert_called_once()

    def test_literal_placeholder_cannot_skip_protected_markup_validation(self):
        source = "Read the label `__HTC_STRUCT_0000__`."
        expected = "Lee la etiqueta `__HTC_STRUCT_0000__`."
        responses = [SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])
                     for text in (expected + "<sup>[[9]](#references)</sup>", expected)]
        with patch.object(FailingClient.chat.completions, "create", side_effect=responses) as request:
            result = translator.translate_text("Spanish", source, "src/page.md", "gpt-4o", client=FailingClient())
        self.assertEqual(result, expected)
        self.assertEqual(request.call_count, 2)

    def test_reference_recovery_translates_titles_and_preserves_destinations(self):
        source = (
            "Read this.<sup>[[1]](#references)</sup>\n\n## References\n\n"
            "- [1] [Library opening hours](https://example.org/library?view=all)"
        )
        expected = (
            "Lee esto.<sup>[[1]](#references)</sup>\n\n## References\n\n"
            "- [1] [Horario de la biblioteca](https://example.org/library?view=all)"
        )
        for drop_markers in (False, True):
            with self.subTest(drop_markers=drop_markers):
                def create(**kwargs):
                    content = kwargs["messages"][-1]["content"]
                    if content == source or drop_markers and "__HTC_STRUCT_" in content:
                        content = "Lee esto."
                    else:
                        content = content.replace("Read this.", "Lee esto.").replace(
                            "Library opening hours", "Horario de la biblioteca",
                        )
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

                with patch.object(FailingClient.chat.completions, "create", side_effect=create):
                    result = translator.translate_text("Spanish", source, "src/page.md", "gpt-4o", client=FailingClient())
                self.assertEqual(result, expected)

    def test_extra_citation_outside_preserved_markers_retries_prose(self):
        source = "Read this.<sup>[[1]](#references)</sup>\n\n## References\n\n- [1] [API](https://example.com)"

        class Client:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kwargs):
                        content = kwargs["messages"][-1]["content"]
                        if "__HTC_STRUCT_" in content:
                            result = content.replace("Read this.", "Lee esto.")
                            result += "\n<sup>[[99]](#references)</sup>"
                        elif "<sup>" in content:
                            result = "Lee esto.\n\n## Referencias"
                        else:
                            result = content.replace("Read this.", "Lee esto.")
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        translated = translator.translate_text("Spanish", source, "src/page.md", "gpt-4o", client=Client())
        self.assertTrue(translator.protected_markup_is_intact(source, translated))
        self.assertIn("Lee esto.<sup>[[1]](#references)</sup>", translated)
        self.assertNotIn("[[99]]", translated)

    def test_model_added_citation_to_source_without_references_is_retried(self):
        calls = []

        class Client:
            class chat:
                class completions:
                    @staticmethod
                    def create(**_kwargs):
                        calls.append(1)
                        result = "Lee esto."
                        if len(calls) == 1:
                            result += "<sup>[[9]](#references)</sup>"
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        translated = translator.translate_text("Spanish", "Read this.", "src/page.md", "gpt-4o", client=Client())
        self.assertEqual(translated, "Lee esto.")
        self.assertEqual(len(calls), 2)

    def test_bare_source_citation_is_restored_after_model_wraps_it(self):
        source = "Read this.[[1]](#references)\n\n## References\n\n- [1] [API](https://example.com)"

        class Client:
            class chat:
                class completions:
                    @staticmethod
                    def create(**_kwargs):
                        result = source.replace("Read this.", "Lee esto.").replace(
                            "[[1]](#references)", "<sup>[[1]](#references)</sup>"
                        )
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        translated = translator.translate_text("Spanish", source, "src/page.md", "gpt-4o", client=Client())
        self.assertIn("Lee esto.[[1]](#references)", translated)
        self.assertTrue(translator.protected_markup_is_intact(source, translated))
        self.assertNotIn("<sup>", translated)

    def test_persistently_added_citation_fails_closed(self):
        class Client:
            class chat:
                class completions:
                    @staticmethod
                    def create(**_kwargs):
                        result = "Lee esto.<sup>[[9]](#references)</sup>"
                        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=result))])

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"TRANSLATION_DIAGNOSTIC_DIR": directory}
        ):
            with self.assertRaisesRegex(RuntimeError, "changed protected markup after retries"):
                translator.translate_text("Spanish", "Read this.", "src/page.md", "gpt-4o", client=Client())
            candidates = list(Path(directory).glob("Spanish/src/page.chunk-*-protected.md"))
            self.assertEqual(len(candidates), 1)
            self.assertIn("<sup>[[9]]", candidates[0].read_text(encoding="utf-8"))

    def test_page_level_validation_rejects_structural_drift_before_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = f"{tmp}/source.md"
            target = f"{tmp}/target.md"
            with open(source, "w") as f:
                f.write("# Title\n\nPlain text.\n")
            with patch.object(translator, "split_text", return_value=["# Title", "Plain text."]):
                with patch.object(translator, "translate_text",
                                  side_effect=["# Titre", "Texte.<sup>[[1]](#references)</sup>"] * 2) as translate:
                    with self.assertRaisesRegex(RuntimeError, "changed protected markup"):
                        translator.translate_file("French", source, target, "gpt-4o", None)
                self.assertEqual(translate.call_count, 4)
            self.assertFalse(__import__("os").path.exists(target))

    def test_page_retries_a_changed_markdown_destination_before_writing(self):
        source_text = "Read [the guide](guide.md) before the visit.\n"
        accepted = "Lisez [le guide](guide.md) avant la visite.\n"
        rejected = accepted.replace("(guide.md)", "(other.md)")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.md"
            target = Path(directory) / "localized.md"
            source.write_text(source_text, encoding="utf-8")
            target.write_text("Existing translation\n", encoding="utf-8")
            with patch.object(translator, "split_text", return_value=[source_text]), patch.object(
                translator, "translate_text", side_effect=[rejected, accepted],
            ) as translate:
                translator.translate_file("French", source, target, "gpt-4o", None, "fr")
            self.assertEqual(translate.call_count, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), accepted)


if __name__ == "__main__":
    unittest.main()


class CitationOrderTests(unittest.TestCase):
    # Cloud waves 47293211238 and 47296597168 rejected ja
    # control-plane-components.md on every run: Japanese puts "based on
    # kubesectips[1]" before "contributed by Jorge[19]".
    SOURCE = ("# Examples\n\nExamples were contributed by Jorge<sup>[[19]](#references)</sup>, "
              "based on kubesectips<sup>[[1]](#references)</sup>.\n\n"
              "Read more<sup>[[2]](#references)</sup>.\n\n## References\n\n"
              "- [1] [kubesectips](https://example.com/1)\n- [2] [Guide](https://example.com/2)\n"
              "- [19] [Jorge](https://example.com/19)\n")
    JAPANESE = ("# 例\n\nこの例は kubesectips<sup>[[1]](#references)</sup> に基づいて "
                "Jorge<sup>[[19]](#references)</sup> が提供しました。\n\n"
                "詳細<sup>[[2]](#references)</sup>。\n\n## References\n\n"
                "- [1] [kubesectips](https://example.com/1)\n- [2] [ガイド](https://example.com/2)\n"
                "- [19] [Jorge](https://example.com/19)\n")

    def test_segment_output_may_reorder_citations_inside_one_block(self):
        self.assertTrue(translator.protected_markup_is_intact(self.SOURCE, self.JAPANESE, allow_inline_reorder=True))
        self.assertFalse(translator.protected_markup_is_intact(self.SOURCE, self.JAPANESE))

    def test_a_citation_moved_to_another_block_is_still_rejected(self):
        moved = self.JAPANESE.replace("Jorge<sup>[[19]](#references)</sup>", "Jorge").replace(
            "詳細<sup>[[2]](#references)</sup>", "詳細<sup>[[2]](#references)</sup><sup>[[19]](#references)</sup>")
        self.assertFalse(translator.protected_markup_is_intact(self.SOURCE, moved, allow_inline_reorder=True))
        dropped = self.JAPANESE.replace("Jorge<sup>[[19]](#references)</sup>", "Jorge")
        self.assertFalse(translator.protected_markup_is_intact(self.SOURCE, dropped, allow_inline_reorder=True))

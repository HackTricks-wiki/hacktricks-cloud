import io
import json
import re
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from html import escape
from pathlib import Path
from unittest.mock import patch

import translation_backlog as backlog
import compare_and_fix_refs
import translator


class TranslationBacklogTests(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root).decode().strip()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.original_dir = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.original_dir)
        self.git("init", "-b", "master")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        (self.root / "src").mkdir()
        (self.root / "src" / "old.md").write_text("English v1\n")
        (self.root / "src" / "SUMMARY.md").write_text("# Summary\n\n# Welcome!\n\n- [About the author](old.md)\n")
        self.git("add", "src")
        self.git("commit", "-m", "baseline")
        self.baseline = self.git("rev-parse", "HEAD")
        self.git("checkout", "-b", "af")
        (self.root / "src" / "old.md").write_text("Afrikaans v1\n")
        self.git("add", "src")
        self.git("commit", "-m", "translated baseline")
        self.git("checkout", "master")
        (self.root / "src" / "old.md").write_text("English v2\n")
        (self.root / "src" / "new.md").write_text("New English page\n")
        self.git("add", "src")
        self.git("commit", "-m", "update English pages")
        self.initial_ref = patch.object(backlog, "INITIAL_SOURCE_REF", self.baseline)
        self.initial_ref.start()
        self.addCleanup(self.initial_ref.stop)

    def test_markdown_blobs_do_not_depend_on_the_working_directory(self):
        # An audit started from scripts/ once listed no pages and reported success.
        expected = backlog.markdown_blobs("master")
        self.assertEqual(set(expected), {"src/SUMMARY.md", "src/old.md", "src/new.md"})
        os.chdir(self.root / "src")
        self.assertEqual(backlog.markdown_blobs("master"), expected)

    def test_rendered_code_requires_each_expected_inline_literal(self):
        source = "Review `a&b` on the first page and `a&b` on the next page."
        rendered = (
            "<p>Review <code>a&amp;b</code> on the first page and "
            "<code>a&amp;b</code> on the next page.</p>"
        )
        backlog.check_rendered_code(source, rendered)
        missing = rendered.replace("<code>a&amp;b</code>", "a&amp;b", 1)
        with self.assertRaisesRegex(ValueError, "1 inline code spans are missing or changed"):
            backlog.check_rendered_code(source, missing + "<pre><code>a&amp;b</code></pre>")

    def test_rendered_code_preserves_powershell_fence_indentation(self):
        body = 'if ($ready) {\n    Write-Output "ready"\n}\n'
        source = f"```powershell\n{body}```\n"
        rendered = f'<pre><code class="language-powershell">{body}</code></pre>'
        backlog.check_rendered_code(source, rendered)
        with self.assertRaisesRegex(ValueError, "1 fenced code examples are missing or changed"):
            backlog.check_rendered_code(source, rendered.replace("    Write-Output", "Write-Output"))

    def test_rendered_code_checks_explicit_fence_languages(self):
        body = 'first line\n  second line & more\n'
        rendered = '<pre><code>first line\n  second line &amp; more\n</code></pre>'
        for language in ('http', 'cmd', 'objectivec', 'regex', 'Dockerfile', 'unknown-language'):
            with self.subTest(language=language):
                source = f"```{language}\n{body}```\n"
                backlog.check_rendered_code(source, rendered)
                with self.assertRaisesRegex(ValueError, "1 fenced code examples are missing or changed"):
                    backlog.check_rendered_code(source, rendered.replace("  second", "second"))

    def test_rendered_code_matches_renderer_options_and_rust_wrappers(self):
        examples = (
            ("bash:example.sh", "  read value\n", "<pre><code>  read value\n</code></pre>"),
            (
                "text,hidelines=~",
                "  ~hide this\nvisible\n",
                '<pre><code><span class="boring">  hide this\n</span>visible\n</code></pre>',
            ),
            (
                "rust",
                "let value = 1;\n",
                '<pre><code><span class="boring">#![allow(unused)]\n</span>'
                '<span class="boring">fn main() {\n</span>let value = 1;\n'
                '<span class="boring">}</span></code></pre>',
            ),
            (
                "rust,noplayground",
                "# let value = 1;\nprintln!(\"{}\", value);\n",
                '<pre><code><span class="boring">let value = 1;\n</span>'
                'println!("{}", value);</code></pre>',
            ),
        )
        for info, body, rendered in examples:
            with self.subTest(info=info):
                source = f"```{info}\n{body}```\n"
                backlog.check_rendered_code(source, rendered)
                with self.assertRaisesRegex(ValueError, "1 fenced code examples are missing or changed"):
                    backlog.check_rendered_code(source, rendered.replace("value", "different", 1)
                                                 .replace("visible", "changed", 1))

    def test_rendered_code_checks_unlabeled_fences(self):
        source = "# Example\n\n```\n# Comment\n  first & second\n```\n"
        rendered = "<pre><code># Comment\n  first &amp; second\n</code></pre>"
        backlog.check_rendered_code(source, rendered)
        with self.assertRaisesRegex(ValueError, "1 fenced code examples are missing or changed"):
            backlog.check_rendered_code(source, rendered.replace("# Comment\n", ""))

    def test_rendered_code_checks_indented_blocks_even_when_fences_match(self):
        source = "```text\nstart\n  finish & save\n```\n\n    start\n      finish & save\n"
        block = "<pre><code>start\n  finish &amp; save\n</code></pre>"
        backlog.check_rendered_code(source, block + block)
        with self.assertRaisesRegex(ValueError, "1 indented code examples are missing or changed"):
            backlog.check_rendered_code(source, block)
        with self.assertRaisesRegex(ValueError, "1 indented code examples are missing or changed"):
            backlog.check_rendered_code(source, block + block.replace("  finish", "finish"))

    def test_rendered_code_counts_markdown_and_raw_html_examples_separately(self):
        example = "first & second"
        escaped = escape(example)
        source = f"Use `{example}` and <code>{escaped}</code>.\n\n<pre><code>  {escaped}</code></pre>\n"
        inline_example = f"<code>{escaped}</code>"
        raw_block = f"<pre><code>  {escaped}</code></pre>"
        complete = f"<p>Use {inline_example} and {inline_example}.</p>{raw_block}"
        backlog.check_rendered_code(source, complete)
        with self.assertRaisesRegex(ValueError, "1 raw HTML code examples are missing or changed"):
            backlog.check_rendered_code(source, complete.replace(inline_example, escaped, 1))
        with self.assertRaisesRegex(ValueError, "1 raw HTML code examples are missing or changed"):
            backlog.check_rendered_code(source, complete.replace("  first", "first"))

    def test_rendered_code_checks_plain_language_fences(self):
        for language in (
            "c", "cpp", "csharp", "cs", "css", "dockerfile", "go", "html", "ini", "java",
            "javascript", "js", "kotlin", "perl", "php", "plaintext", "rb", "ruby", "sql",
            "swift", "ts", "typescript", "xml",
        ):
            with self.subTest(language=language):
                body = 'if (left < right) {\n    return left & right;\n}\n'
                source = f"```{language}\n{body}```\n"
                rendered = f'<pre><code class="language-{language}">{escape(body)}</code></pre>'
                backlog.check_rendered_code(source, rendered)
                with self.assertRaisesRegex(ValueError, "1 fenced code examples are missing or changed"):
                    backlog.check_rendered_code(source, rendered.replace("    return", "return"))

    def test_changed_and_added_pages_resume_from_recorded_blobs(self):
        self.assertEqual(
            backlog.pending("af", "master", set()),
            ["src/new.md", "src/old.md", backlog.SUMMARY_PATH],
        )
        self.git("checkout", "af")
        (self.root / "src" / "new.md").write_text("Nuwe bladsy\n")
        (self.root / "src" / "old.md").write_text("Afrikaans v2\n")
        (self.root / backlog.SUMMARY_PATH).write_text(
            "# Summary\n\n# Welkom!\n\n- [Oor die skrywer](old.md)\n"
        )
        self.git("add", "src")
        self.git("commit", "-m", "translate batch")
        batch = self.root / "batch.txt"
        batch.write_text("src/new.md\nsrc/old.md\nsrc/SUMMARY.md\n")
        with patch.object(sys, "argv", ["translation_backlog.py", "mark", "--language", "af", "--file-list", str(batch)]):
            backlog.main()
        state = json.loads(backlog.STATE_PATH.read_text())
        self.assertEqual(state["sources"]["src/new.md"], backlog.markdown_blobs("master")["src/new.md"])
        self.git("add", ".translation-source-blobs.json")
        self.git("commit", "-m", "record source blobs")
        self.assertEqual(backlog.pending("af", "master", set()), [])
        self.assertEqual(backlog.pending("af", "master", {"src/old.md"}), ["src/old.md"])

    def record_current_afrikaans_pages(self, pages):
        """Commit Afrikaans pages and record the current English source of every page."""
        self.git("checkout", "af")
        for path, text in pages.items():
            (self.root / path).write_text(text, encoding="utf-8")
        (self.root / "src" / "new.md").write_text("Nuwe bladsy\n")
        (self.root / "src" / "old.md").write_text("Afrikaans v2\n")
        (self.root / backlog.SUMMARY_PATH).write_text("# Summary\n\n# Welkom!\n\n- [Oor die skrywer](old.md)\n")
        batch = self.root / "batch.txt"
        batch.write_text("".join(f"{path}\n" for path in ["src/new.md", "src/old.md", backlog.SUMMARY_PATH, *pages]))
        with patch.object(sys, "argv", ["translation_backlog.py", "mark", "--language", "af", "--file-list", str(batch)]):
            backlog.main()
        self.git("add", "src", ".translation-source-blobs.json")
        self.git("commit", "-m", "translate and record")

    def test_plan_repairs_a_limited_number_of_current_chapters_that_fail_validation(self):
        # Earlier runs published translations that today's chapter checks reject,
        # for example with dropped bold text. Their English source did not change,
        # so the normal plan never translated them again.
        english = "# Request logs\n\nThe service **does not** keep request logs after the instance stops.\n"
        valid = "# Versoeklogboeke\n\nDie diens hou **nie** versoeklogboeke nadat die instansie stop nie.\n"
        dropped_bold = valid.replace("**", "")
        for name in ("first", "second"):
            (self.root / "src" / f"{name}.md").write_text(english, encoding="utf-8")
        self.git("add", "src")
        self.git("commit", "-m", "add pages with bold text")
        self.record_current_afrikaans_pages({"src/first.md": dropped_bold, "src/second.md": dropped_bold})

        self.assertEqual(backlog.pending("af", "master", set()), [])
        repairs = {}
        self.assertEqual(backlog.pending("af", "master", set(), repair_limit=1, repairs=repairs), ["src/first.md"])
        self.assertEqual(list(repairs["selected"]), ["src/first.md"])
        self.assertEqual(repairs["deferred"], {"src/second.md": [backlog.CHANGED_INLINE_FORMATTING]})

        report = self.root / "validation-backlog.json"
        output = self.root / "pending.txt"
        summary = self.root / "summary.md"
        plan = ["backlog", "plan", "--language", "af", "--output", str(output),
                "--repair-limit", "1", "--repair-file", str(report)]
        stdout = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), patch.object(sys, "argv", plan), \
                redirect_stdout(stdout):
            backlog.main()
        self.assertEqual(output.read_text(), "src/first.md\n")
        self.assertIn("::warning::af: 2 current translated pages fail chapter validation; "
                      "1 are planned for repair in this run and 1 wait for a later run", stdout.getvalue())
        self.assertIn("validation-backlog artifact", summary.read_text())
        rows = json.loads(report.read_text())
        self.assertEqual((rows["selected"], rows["deferred"]), (1, 1))
        self.assertEqual([(row["path"], row["repair"]) for row in rows["pages"]],
                         [("src/first.md", "this run"), ("src/second.md", "deferred")])

        # Verify fails closed when the plan did not leave its repair report.
        missing = ["backlog", "verify", "--language", "af", "--repair-file", str(self.root / "missing.json")]
        with patch.object(sys, "argv", missing):
            with self.assertRaisesRegex(SystemExit, "repair report .*missing.json is missing"):
                backlog.main()
        # A planned repair that still fails validation fails the job.
        verify = ["backlog", "verify", "--language", "af", "--repair-file", str(report)]
        with patch.object(sys, "argv", verify):
            with self.assertRaisesRegex(SystemExit, "src/first.md failed chapter validation: changed Markdown emphasis"):
                backlog.main()
        # A repair the translator rejected in this run keeps its old translation and
        # is reported after the other chapters publish; it must not block verify.
        rejects = self.root / "rejected.txt"
        rejects.write_text("src/first.md\n", encoding="utf-8")
        with patch.object(sys, "argv", [*verify, "--known-rejects", str(rejects)]):
            backlog.main()
        # Once it passes, the deferred chapter does not fail the job.
        (self.root / "src" / "first.md").write_text(valid, encoding="utf-8")
        self.git("commit", "-am", "repair the first page")
        with patch.object(sys, "argv", verify):
            backlog.main()
        # The next run plans the deferred chapter.
        self.assertEqual(backlog.pending("af", "master", set(), repair_limit=1), ["src/second.md"])

    def test_verify_allows_only_this_runs_rejected_pages_to_stay_pending(self):
        rejects = self.root / "rejected.txt"
        verify = ["backlog", "verify", "--language", "af", "--known-rejects", str(rejects)]
        # The plan scheduled both pages. The translator published neither of them.
        stale = patch.object(backlog, "pending", return_value=["src/new.md", "src/old.md"])
        stale.start()
        self.addCleanup(stale.stop)
        # Without a reject list, or with a list that misses a pending page, verify fails.
        with patch.object(sys, "argv", verify[:-2]):
            with self.assertRaisesRegex(SystemExit, "2 pages still pending"):
                backlog.main()
        rejects.write_text("src/old.md\n", encoding="utf-8")
        with patch.object(sys, "argv", verify):
            with self.assertRaisesRegex(SystemExit, r"1 pages still pending; first: \['src/new.md'\]"):
                backlog.main()
        rejects.write_text("src/old.md\nsrc/new.md\n", encoding="utf-8")
        stdout = io.StringIO()
        with patch.object(sys, "argv", verify), redirect_stdout(stdout):
            backlog.main()
        self.assertIn("af: 2 rejected pages stay pending", stdout.getvalue())
        # A rejected new page has no translation to fall back on, so the sidebar cannot link it.
        self.git("checkout", "af")
        summary = self.root / "src" / "SUMMARY.md"
        summary.write_text(summary.read_text() + "- [New](new.md)\n", encoding="utf-8")
        self.git("commit", "-am", "link the new page")
        self.git("checkout", "master")
        with patch.object(sys, "argv", verify):
            with self.assertRaisesRegex(SystemExit, "sidebar requires chapters unavailable.*\nsrc/new.md"):
                backlog.main()
        # The reject list is only for the final checks, never for planning.
        with patch.object(sys, "argv", ["backlog", "plan", "--language", "af", "--output", "p.txt",
                                        "--known-rejects", str(rejects)]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                backlog.main()

    def test_push_plan_repairs_invalid_chapters_outside_the_pushed_range(self):
        english = "# Request logs\n\nThe service **does not** keep request logs after the instance stops.\n"
        (self.root / "src" / "first.md").write_text(english, encoding="utf-8")
        self.git("add", "src")
        self.git("commit", "-m", "add a page with bold text")
        self.record_current_afrikaans_pages({"src/first.md": "# Versoeklogboeke\n\nDie diens hou nie versoeklogboeke nadat die instansie stop nie.\n"})
        self.git("checkout", "master")
        before = self.git("rev-parse", "HEAD")
        (self.root / "src" / "new.md").write_text("A newer English page\n")
        self.git("commit", "-am", "push an unrelated change")
        after = self.git("rev-parse", "HEAD")
        self.assertEqual(backlog.pending("af", "master", set(), push_range=(before, after)), ["src/new.md"])
        self.assertEqual(backlog.pending("af", "master", set(), push_range=(before, after), repair_limit=5),
                         ["src/first.md", "src/new.md"])

    def test_push_plan_catches_up_chapters_left_behind_by_an_earlier_push(self):
        # The push that changed first.md rejected or cancelled its translation,
        # so the next push must still retranslate it, and verify must notice
        # when that repair does not update it.
        (self.root / "src" / "first.md").write_text("# Request logs\n\nThe service keeps request logs.\n")
        self.git("add", "src")
        self.git("commit", "-m", "add a page")
        self.record_current_afrikaans_pages({"src/first.md": "# Versoeklogboeke\n\nDie diens hou versoeklogboeke.\n"})
        self.git("checkout", "master")
        (self.root / "src" / "first.md").write_text("# Request logs\n\nThe service keeps request logs for a day.\n")
        self.git("commit", "-am", "push whose translation was rejected")
        before = self.git("rev-parse", "HEAD")
        (self.root / "src" / "new.md").write_text("A newer English page\n")
        self.git("commit", "-am", "push an unrelated change")
        after = self.git("rev-parse", "HEAD")
        self.assertEqual(backlog.pending("af", "master", set(), push_range=(before, after)), ["src/new.md"])
        repairs = {}
        self.assertEqual(backlog.pending("af", "master", set(), push_range=(before, after), repair_limit=5,
                                         repairs=repairs), ["src/first.md", "src/new.md"])
        self.assertEqual(repairs["selected"], {"src/first.md": [backlog.OUTDATED_TRANSLATION]})

        report = self.root / "report.json"
        backlog.write_repair_report(report, "af", repairs["selected"], repairs["deferred"])
        with self.assertRaisesRegex(SystemExit, "first.md failed chapter validation: English source changed"):
            backlog.verify_planned_repairs("af", "master", self.baseline, report)
        backlog.verify_planned_repairs("af", "master", self.baseline, report, rejected={"src/first.md"})

    def test_repeated_failed_repairs_rotate_and_validation_results_are_cached(self):
        # Selection by priority alone would pick a repair that keeps failing
        # in every run, and the deferred chapters would never be repaired.
        english = "# Request logs\n\nThe service **does not** keep request logs after the instance stops.\n"
        dropped_bold = "# Versoeklogboeke\n\nDie diens hou nie versoeklogboeke nadat die instansie stop nie.\n"
        pages = {f"src/page{index}.md": dropped_bold for index in range(3)}
        for path in pages:
            (self.root / path).write_text(english, encoding="utf-8")
        self.git("add", "src")
        self.git("commit", "-m", "add pages with bold text")
        self.record_current_afrikaans_pages(pages)

        history_file = self.root / "repair-history.json"
        plan = ["backlog", "plan", "--language", "af", "--output", str(self.root / "pending.txt"),
                "--repair-limit", "2", "--repair-file", str(self.root / "report.json"),
                "--repair-history", str(history_file)]
        waves = []
        for _ in range(3):
            # Each repair fails: the chapters stay invalid on the branch.
            with patch.object(sys, "argv", plan), redirect_stdout(io.StringIO()), \
                    patch.object(backlog, "chapter_validation_problems",
                                 wraps=backlog.chapter_validation_problems) as check:
                backlog.main()
            waves.append(((self.root / "pending.txt").read_text().split(), check.call_count))
        self.assertEqual([wave for wave, _ in waves], [
            ["src/page0.md", "src/page1.md"], ["src/page0.md", "src/page2.md"], ["src/page1.md", "src/page2.md"],
        ])
        # The first wave checks all five current chapters; later waves reuse the results.
        self.assertEqual([calls for _, calls in waves], [5, 0, 0])
        history = json.loads(history_file.read_text())
        self.assertEqual(history["attempts"], {"src/page0.md": 2, "src/page1.md": 2, "src/page2.md": 2})

        # A change to the chapter checks clears the cached results.
        with patch.object(backlog, "validation_checker_id", return_value="changed"):
            self.assertEqual(backlog.load_repair_history(history_file)["checked"], {})
        self.assertEqual(backlog.load_repair_history(self.root / "missing.json"), {"attempts": {}, "checked": {}})
        # A damaged history stops the plan instead of starting the rotation over.
        for text in ("{not json", '{"schema": 2}', "[]"):
            damaged = self.root / "damaged.json"
            damaged.write_text(text, encoding="utf-8")
            with self.subTest(text=text), self.assertRaisesRegex(SystemExit, "repair history"):
                backlog.load_repair_history(damaged)

        # A repaired chapter leaves the history.
        (self.root / "src" / "page0.md").write_text(dropped_bold.replace("hou nie", "hou **nie**"), encoding="utf-8")
        self.git("commit", "-am", "repair page0")
        with patch.object(sys, "argv", plan), redirect_stdout(io.StringIO()):
            backlog.main()
        self.assertNotIn("src/page0.md", json.loads(history_file.read_text())["attempts"])

    def test_repairs_wrong_language_text_before_structure_and_emphasis(self):
        invalid = {
            "src/a.md": [backlog.CHANGED_INLINE_FORMATTING],
            "src/b.md": ["changed Markdown code blocks or mdBook directives"],
            "src/c.md": [backlog.CHANGED_INLINE_FORMATTING, backlog.UNTRANSLATED_READER_TEXT],
            "src/d.md": [backlog.VISIBLE_BOLD_DELIMITERS],
            "src/e.md": [backlog.CHANGED_INLINE_FORMATTING, "changed link targets"],
        }
        selected, deferred = backlog.select_repairs(invalid, {"src/b.md"}, 2)
        self.assertEqual(list(selected), ["src/c.md", "src/e.md"])
        self.assertEqual(list(deferred), ["src/a.md", "src/d.md"])

    def test_repair_options_are_limited_to_the_full_plan(self):
        for argv in (
            ["plan", "--language", "af", "--output", "out.txt", "--repair-limit", "1"],
            ["verify", "--language", "af", "--repair-limit", "1", "--repair-file", "r.json"],
            ["plan", "--language", "af", "--output", "out.txt", "--only-requested", "--repair-file", "r.json"],
            ["plan", "--language", "af", "--output", "out.txt", "--repair-limit", "-1", "--repair-file", "r.json"],
        ):
            with self.subTest(argv=argv), patch.object(sys, "argv", ["backlog", *argv]), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                backlog.main()

    def test_publish_revision_detects_a_remote_update_after_build(self):
        remote = self.root / "remote.git"
        self.git("init", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "origin", "af")
        self.git("checkout", "af")
        built = self.git("rev-parse", "HEAD")
        with patch.object(sys, "argv", ["backlog", "verify-publish-revision", "--language", "af"]):
            backlog.main()
            self.git("--git-dir", str(remote), "update-ref", "refs/heads/af", self.baseline)
            self.assertEqual(self.git("rev-parse", "origin/af"), built)
            with self.assertRaisesRegex(SystemExit, "language branch changed after checkout"):
                backlog.main()
            self.assertEqual(self.git("rev-parse", "HEAD"), built)

    def test_automatic_push_plans_and_verifies_only_its_changed_chapters(self):
        before = self.git("rev-parse", "HEAD")
        (self.root / "src" / "old.md").write_text("English v3\n")
        self.git("add", "src")
        self.git("commit", "-m", "automatic push")
        after = self.git("rev-parse", "HEAD")
        (self.root / "src" / "later.md").write_text("A later push\n")
        self.git("add", "src")
        self.git("commit", "-m", "later push")

        extras = self.root / "reference-repairs.txt"
        extras.write_text("src/new.md\n")
        output = self.root / "pending.txt"
        scope = ["--language", "af", "--push-range", before, after]
        with patch.object(backlog, "audit", wraps=backlog.audit) as audit:
            with patch.object(sys, "argv", ["backlog", "plan", *scope, "--extras", str(extras), "--output", str(output)]):
                backlog.main()
            self.assertEqual(output.read_text(), "src/old.md\n")
            with patch.object(sys, "argv", ["backlog", "verify", *scope]):
                with self.assertRaisesRegex(SystemExit, r"1 pages still pending; first: \['src/old.md'\]"):
                    backlog.main()
            self.assertEqual([set(call.args[1]) for call in audit.call_args_list], [{"src/old.md"}, {"src/old.md"}])
        self.assertIn("src/new.md", backlog.pending("af", "master", set()))
        self.assertIn("src/later.md", backlog.pending("af", "master", set()))

    def test_push_plan_repairs_missing_sidebar_chapters_outside_the_push(self):
        self.git("checkout", "af")
        self.git("rm", "src/old.md")
        self.git("commit", "-m", "Remove a linked chapter from the localized edition")
        self.git("checkout", "master")
        before = self.git("rev-parse", "HEAD")
        Path("src/new.md").write_text("Edited unrelated English page\n")
        self.git("commit", "-am", "Update a different chapter")
        after = self.git("rev-parse", "HEAD")
        output = self.root / "pending.txt"
        command = ["backlog", "plan", "--language", "af", "--output", str(output), "--push-range"]
        with patch.object(sys, "argv", [*command, before, after]):
            backlog.main()
        self.assertIn("src/old.md", output.read_text().splitlines())

        with patch.object(sys, "argv", [*command, self.baseline, after]):
            backlog.main()
        self.assertIn("src/old.md", output.read_text().splitlines())

    def test_push_plan_catches_sidebar_change_from_an_earlier_push(self):
        summary = Path(backlog.SUMMARY_PATH)
        summary.write_text(summary.read_text() + "- [New chapter](new.md)\n")
        self.git("commit", "-am", "Earlier push whose sidebar translation was interrupted")
        before = self.git("rev-parse", "HEAD")
        Path("src/old.md").write_text("Edited unrelated English prose\n")
        self.git("commit", "-am", "Later push does not change the sidebar")
        after = self.git("rev-parse", "HEAD")
        planned = backlog.pending("af", "master", set(), push_range=(before, after))
        self.assertIn(backlog.SUMMARY_PATH, planned)
        self.assertIn("src/new.md", planned)

    def test_push_plan_catches_sidebar_reorder_without_missing_destinations(self):
        summary = Path(backlog.SUMMARY_PATH)
        summary.write_text(summary.read_text() + "- [New chapter](new.md)\n")
        self.git("commit", "-am", "Add another sidebar link")
        self.git("checkout", "af")
        summary.write_text("# Summary\n\n# Welkom!\n\n- [Nuwe hoofstuk](new.md)\n- [Oor die skrywer](old.md)\n")
        self.git("commit", "-am", "Publish sidebar links in stale order")
        self.git("checkout", "master")
        before = self.git("rev-parse", "HEAD")
        Path("src/old.md").write_text("Edited unrelated English prose\n")
        self.git("commit", "-am", "Later prose-only push")
        after = self.git("rev-parse", "HEAD")
        self.assertIn(backlog.SUMMARY_PATH,
                      backlog.pending("af", "master", set(), push_range=(before, after)))

    def test_push_plan_checks_planned_sidebar_and_chapter_together(self):
        before = self.git("rev-parse", "HEAD")
        summary = Path(backlog.SUMMARY_PATH)
        summary.write_text(summary.read_text() + "- [New chapter](new.md)\n")
        self.git("commit", "-am", "Link the existing untranslated chapter")
        after = self.git("rev-parse", "HEAD")
        output = self.root / "pending.txt"
        command = ["backlog", "plan", "--language", "af", "--output", str(output), "--push-range"]
        with patch.object(sys, "argv", [*command, before, after]):
            backlog.main()
        self.assertIn("src/new.md", output.read_text().splitlines())
        self.assertIn(backlog.SUMMARY_PATH, output.read_text().splitlines())

        with patch.object(sys, "argv", [*command, self.baseline, after]):
            backlog.main()
        self.assertIn("src/new.md", output.read_text().splitlines())
        self.assertIn(backlog.SUMMARY_PATH, output.read_text().splitlines())

    def test_renamed_chapter_schedules_changed_referring_page(self):
        referring = Path("src/referring.md")
        referring.write_text("Read [the old chapter](old.md) for details.\n")
        self.git("add", "src/referring.md")
        self.git("commit", "-m", "Add English referring page")
        before = self.git("rev-parse", "HEAD")
        source_blob = backlog.markdown_blobs(before)["src/referring.md"]
        self.git("checkout", "af")
        referring.write_text("Lees [die ou hoofstuk](old.md) vir besonderhede.\n")
        backlog.STATE_PATH.write_text(json.dumps({
            "schema": 1, "sources": {"src/referring.md": source_blob},
        }))
        self.git("add", "src/referring.md", str(backlog.STATE_PATH))
        self.git("commit", "-m", "Record translated referring page")
        self.git("checkout", "master")
        self.git("mv", "src/old.md", "src/moved.md")
        referring.write_text("Read [the old chapter](moved.md) for details.\n")
        summary = Path(backlog.SUMMARY_PATH)
        summary.write_text(summary.read_text().replace("old.md", "moved.md"))
        self.git("add", "src")
        self.git("commit", "-m", "Rename linked English chapter")
        after = self.git("rev-parse", "HEAD")
        output = self.root / "pending.txt"
        with patch.object(sys, "argv", [
            "backlog", "plan", "--language", "af", "--output", str(output),
            "--push-range", before, after,
        ]):
            backlog.main()
        planned = set(output.read_text().splitlines())
        self.assertIn("src/referring.md", planned)
        self.assertIn("src/moved.md", planned)
        self.assertIn(backlog.SUMMARY_PATH, planned)

    def test_cyrillic_prose_locations_exclude_known_names_code_and_quotes(self):
        source = "The project is named библиотека. Read the library guide before starting.\n"
        chinese = (
            "这个项目名为 библиотека，启动前请先阅读指南。\n\n"
            "开始之前请先完成 подготовка\n然后按照图书馆指南操作。\n\n"
            "这段文字保留示例中的标识符 `подготовка`。\n\n"
            "> 引用文字中的 подготовка 无须翻译。\n\n"
            "```text\n这里的 подготовка 来自参考示例。\n```\n"
        )
        self.assertEqual(backlog.cyrillic_prose_locations(source, chinese, "zh"), [{"line": 3, "end_line": 4}])
        # Ukrainian prose is native on uk, but Chinese prose there is a leak.
        self.assertEqual(backlog.cyrillic_prose_locations(source, "Проєкт називається бібліотека. Спочатку прочитайте посібник.\n", "uk"), [])
        self.assertEqual(backlog.cyrillic_prose_locations(source, chinese, "uk")[0], {"line": 1, "end_line": 1})

    def test_foreign_script_prose_is_flagged_in_every_branch_that_does_not_write_it(self):
        # Real Cloud leaks from production: the it branch got Ukrainian and
        # Russian paragraphs (aws-gamelift, aws-ecs, aws-iam, aws-iot-core), a
        # Hebrew paragraph (aws-sagemaker) and the tr branch a Russian
        # "Logs generated" label. A few mixed paragraphs are too short for
        # whole-page language identification.
        source = (
            "# AWS - GameLift Servers Post Exploitation\n\n"
            "For more information about GameLift Servers access:\n\n"
            "The action can create the credential that is used to impersonate a process.\n\n"
            "<details>\n<summary>Logs generated</summary>\n\n| Event | Logged |\n| --- | --- |\n| `Run` | Yes |\n\n</details>\n"
        )
        italian = (
            "# AWS - GameLift Servers після експлуатації\n\n"
            "Докладніше про доступ до GameLift Servers:\n\n"
            "L'azione può creare la credenziale usata per spacciarsi per un processo.\n\n"
            "<details>\n<summary>Log generati</summary>\n\n| Evento | Registrato |\n| --- | --- |\n| `Run` | Sì |\n\n</details>\n"
        )
        cases = {
            "it": (italian, [1, 3]),
            "pl": (italian.replace("Докладніше", "Подробнее, полностью"), [1, 3]),
            "tr": (italian.replace("Докладніше про доступ до GameLift Servers:", "Daha fazla bilgi:")
                   .replace("# AWS - GameLift Servers після експлуатації", "# AWS - GameLift Servers")
                   .replace("<summary>Log generati</summary>", "<summary>Создаваемые журналы</summary>"), [7]),
            "de": ("# GameLift\n\nMehr Informationen:\n\nDie Aktion kann die Anmeldedaten erzeugen.黑大战\n", [5]),
            "fr": ("# GameLift\n\nהרשאת הביצוע הקיימת של SageMaker עבור נקודת הקצה\n", [3]),
            "ko": ("# GameLift\n\n이벤트는 いいえ — S3 データイベントが有効な場合のみ 기록됩니다\n", [3]),
        }
        for branch, (localized, lines) in cases.items():
            with self.subTest(branch=branch):
                found = backlog.cyrillic_prose_locations(source, localized, branch)
                self.assertEqual([item["line"] for item in found], lines)
                self.assertIn("unfamiliar Cyrillic or other foreign-script text in reader prose",
                              backlog.chapter_validation_problems(source, localized, branch))
        # The branches that write these scripts keep them.
        self.assertEqual(backlog.cyrillic_prose_locations(source, italian, "uk"), [])
        self.assertEqual(backlog.cyrillic_prose_locations(source, "# Γενικά\n\nΠερισσότερες πληροφορίες για πρόσβαση\n", "el"), [])
        self.assertEqual(backlog.cyrillic_prose_locations(source, "# 概要\n\n詳細については、アクセスの説明を参照してください\n", "ja"), [])

    def test_cyrillic_outside_the_edition_alphabet_is_flagged(self):
        # Cloud wave 47296597168 published sr networking-objects.md segments
        # with Russian sentences of 19 words, too short to identify, and the
        # uk branch carries Russian words such as "скрытність" and "гемы".
        source = "# Routes\n\nTCPRoute attaches a TCP listener to backend references.\n\nRead the guide.\n"
        serbian = ("# Rute\n\nTCPRoute povezuje TCP listener sa referencama ka backend servisima.\n\n"
                   "При сквозной передаче TLS завершается на бэкенде.\n")
        ukrainian = "# Маршрути\n\nTCPRoute приєднує TCP listener до бекендів.\n\nПрочитайте гайд про скрытність.\n"
        for branch, localized in (("sr", serbian), ("uk", ukrainian)):
            with self.subTest(branch=branch):
                self.assertEqual(backlog.cyrillic_prose_locations(source, localized, branch), [{"line": 5, "end_line": 5}])
                self.assertIn("unfamiliar Cyrillic or other foreign-script text in reader prose",
                              backlog.chapter_validation_problems(source, localized, branch))
        # Serbian Cyrillic and Ukrainian prose use only their own letters.
        native = {
            "sr": "# Руте\n\nTCPRoute повезује TCP listener са референцама ка бекенд сервисима.\n\nПрочитајте водич.\n",
            "uk": "# Маршрути\n\nTCPRoute приєднує TCP listener до посилань на бекенди.\n\nПрочитайте посібник.\n",
        }
        for branch, localized in native.items():
            with self.subTest(branch=branch, native=True):
                self.assertEqual(backlog.cyrillic_prose_locations(source, localized, branch), [])
        # A Russian name that the English source cites is kept.
        cited = "The tool is named Разведка. Read the guide.\n"
        self.assertEqual(backlog.cyrillic_prose_locations(cited, "Alat se zove Разведка. Pročitajte vodič.\n", "sr"), [])

    def test_chinese_han_text_is_flagged_on_japanese_and_korean_pages(self):
        # Production ja gcp-logging-post-exploitation: a heading came back in
        # Chinese. Han is native in ja and ko, so only missing kana or Hangul
        # plus Chinese-only characters can reveal it.
        source = ("# Logging\n\n### Poison defaults to affect future projects and folders\n\n"
                  "Read the settings before you change them.\n")
        japanese = ("# ログ\n\n### 将默认值投毒以影响未来的 project 和 folder\n\n"
                    "変更する前に設定を読み取ります。\n")
        self.assertEqual(backlog.cyrillic_prose_locations(source, japanese, "ja"), [{"line": 3, "end_line": 3}])
        korean = "# 로깅\n\n### 将默认值投毒以影响未来的项目和文件夹\n\n변경하기 전에 설정을 읽습니다.\n"
        self.assertEqual(backlog.cyrillic_prose_locations(source, korean, "ko"), [{"line": 3, "end_line": 3}])
        # Valid Japanese kanji headings and Korean Hanja inside Hangul prose stay valid.
        valid_japanese = "# ログ\n\n### 権限昇格手法概要\n\n変更する前に設定を読み取ります。\n"
        valid_korean = "# 로깅\n\n### 권한 상승(權限上昇) 기법\n\n변경하기 전에 설정을 읽습니다.\n"
        self.assertEqual(backlog.cyrillic_prose_locations(source, valid_japanese, "ja"), [])
        self.assertEqual(backlog.cyrillic_prose_locations(source, valid_korean, "ko"), [])
        # Chinese is native on zh.
        chinese = "# 日志\n\n### 将默认值投毒以影响未来的 project 和 folder\n\n更改之前请先读取设置。\n"
        self.assertEqual(backlog.cyrillic_prose_locations(source, chinese, "zh"), [])
        # Japanese kana on a zh page is a foreign script.
        self.assertEqual(backlog.cyrillic_prose_locations(source, japanese.replace("ログ", "日志"), "zh"), [{"line": 5, "end_line": 5}])

    def test_foreign_script_words_in_code_quotes_or_the_source_are_allowed(self):
        source = ("The Ukrainian group calls the tool Шпигунство. A Greek letter λ is a symbol.\n\n"
                  "> Цитата из отчёта остаётся без перевода.\n")
        italian = ("Il gruppo ucraino chiama lo strumento Шпигунство. La lettera greca λ è un simbolo.\n\n"
                   "> Цитата из отчёта остаётся без перевода.\n\n"
                   "Esegui `echo Привеееет` per provare.\n\n```text\nВідповідь сервера\n```\n")
        self.assertEqual(backlog.cyrillic_prose_locations(source, italian, "it"), [])
        self.assertNotIn("unfamiliar Cyrillic or other foreign-script text in reader prose",
                         backlog.chapter_validation_problems(source, italian, "it"))

    def test_reviewed_chapter_cannot_publish_unfamiliar_cyrillic_prose(self):
        self.git("checkout", "-b", "zh", "master")
        chapter = Path("src/old.md")
        chapter.write_text("开始前请完成 подготовка，然后按图书馆指南操作。\n", encoding="utf-8")
        backlog.record_translations("master", [str(chapter)], {})
        self.git("add", "src", str(backlog.STATE_PATH))
        self.git("commit", "-m", "Stage a reviewed Chinese chapter")
        localized = chapter.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as diagnostics, \
                patch.dict(os.environ, {"TRANSLATION_DIAGNOSTIC_DIR": diagnostics}):
            with self.assertRaisesRegex(SystemExit, "unfamiliar Cyrillic or other foreign-script text in reader prose"):
                backlog.verify_requested_translations("zh", "master", {str(chapter)})
            # The artifact keeps the rejected translation, not the English source.
            saved = Path(diagnostics, "zh", "src", "old.md")
            self.assertEqual(saved.read_text(encoding="utf-8"), localized)

    def test_detailed_audit_resolves_local_images_against_the_language_commit(self):
        self.git("checkout", "-b", "fr")
        self.git("checkout", "master")
        source_page = Path("src/new.md")
        source_page.write_text("New English page.\n\n![Map](images/map.png)\n", encoding="utf-8")
        Path("src/images").mkdir()
        image = Path("src/images/map.png")
        image.write_bytes(b"committed image")
        self.git("add", "src")
        self.git("commit", "-m", "Add the English image")
        self.git("checkout", "fr")
        source_page.write_text("Nouvelle page.\n\n![Carte](/images/map.png?size=2#view)\n", encoding="utf-8")
        self.git("add", str(source_page))
        self.git("commit", "-m", "Localize the page")
        Path("src/images").mkdir(exist_ok=True)
        image.write_bytes(b"untracked local image")
        source = backlog.markdown_blobs("master")
        history = backlog.english_history("master")
        report = backlog.audit("fr", source, backlog.markdown_blobs("fr"), history, detailed=True)
        self.assertEqual(report["missing_local_images"], {"src/new.md": ["images/map.png"]})

        self.git("add", str(image))
        self.git("commit", "-m", "Add the image to the localized branch")
        report = backlog.audit("fr", source, backlog.markdown_blobs("fr"), history, detailed=True)
        self.assertEqual(report["missing_local_images"], {})

    def test_reference_report_schedules_mismatches_without_writing_markdown(self):
        chapter = self.root / "src" / "old.md"
        content = b"Read the guide.\r\n\r\n{{#ref}}\r\nold-guide.md\r\n{{#endref}}\r\n"
        chapter.write_bytes(content)
        refs = self.root / "refs.json"
        refs.write_text(json.dumps({"old.md": ["new-guide.md"], "new.md": []}), encoding="utf-8")
        report = self.root / "ref-mismatches.txt"
        with (patch.object(compare_and_fix_refs, "REFS_JSON", refs),
              patch.object(sys, "argv", ["compare_and_fix_refs", "--report-only", "--files-unmatched-paths", str(report)])):
            compare_and_fix_refs.main()
        self.assertEqual(chapter.read_bytes(), content)
        self.assertEqual(report.read_text(encoding="utf-8"), "src/old.md\n")

    def test_manual_retry_paths_are_checked_against_the_pinned_source(self):
        output = self.root / "pending.txt"
        discovered = self.root / "ref-mismatches.txt"
        discovered.write_text("src/removed.md,src/old.md\n", encoding="utf-8")
        arguments = ["--language", "af", "--source-ref", self.baseline, "--extra-env", "RETRY_FILES"]
        for action, options in (("check-retry-paths", []), ("plan", ["--output", str(output)])):
            with (self.subTest(action=action), patch.object(sys, "argv", ["backlog", action, *arguments, *options]),
                  patch.dict(os.environ, {"RETRY_FILES": " src/old.md, src/new.md\n"})):
                with self.assertRaisesRegex(SystemExit, "pinned English source: src/new.md"):
                    backlog.main()
                self.assertFalse(output.exists())
        with (patch.object(sys, "argv", ["backlog", "plan", *arguments, "--output", str(output),
                                        "--extras", str(discovered)]),
              patch.dict(os.environ, {"RETRY_FILES": "src/old.md,\nsrc/old.md"})):
            backlog.main()
        paths = output.read_text(encoding="utf-8").splitlines()
        self.assertEqual(paths.count("src/old.md"), 1)
        self.assertNotIn("src/removed.md", paths)

    def test_chapter_only_retry_does_not_plan_or_verify_the_unrelated_backlog(self):
        output = self.root / "pending.txt"
        scope = ["--language", "af", "--only-requested", "--extra-env", "RETRY_FILES"]
        for value, error in (("", "requires explicit chapter paths"), (backlog.SUMMARY_PATH, "navigation_only"),
                             ("src/new.md", "must be linked in the localized sidebar")):
            with (self.subTest(value=value), patch.dict(os.environ, {"RETRY_FILES": value}),
                  patch.object(sys, "argv", ["backlog", "plan", *scope, "--output", str(output)])):
                with self.assertRaisesRegex(SystemExit, error):
                    backlog.main()
                self.assertFalse(output.exists())
        with patch.dict(os.environ, {"RETRY_FILES": "src/old.md"}):
            with patch.object(sys, "argv", ["backlog", "plan", *scope, "--output", str(output)]):
                backlog.main()
            self.assertEqual(output.read_text(), "src/old.md\n")
            with patch.object(sys, "argv", ["backlog", "verify", *scope]):
                with self.assertRaisesRegex(SystemExit, "src/old.md"):
                    backlog.main()
                self.git("checkout", "af")
                (self.root / "src/old.md").write_text("Die opgedateerde bladsy.\n")
                backlog.record_translations("master", ["src/old.md"], {})
                self.git("add", "src/old.md", str(backlog.STATE_PATH))
                self.git("commit", "-m", "Record only the requested chapter")
                backlog.main()
                (self.root / "src/old.md").write_text("Die [opgedateerde bladsy](other.md).\n")
                self.git("commit", "-am", "Corrupt a committed translation without changing its checkpoint")
                with self.assertRaisesRegex(SystemExit, "failed chapter validation: changed link"):
                    backlog.main()
            self.assertIn("src/new.md", backlog.pending("af", "master", set()))

    def test_chapter_retry_checks_the_localized_sidebar_before_translation(self):
        self.git("checkout", "af")
        summary = Path(backlog.SUMMARY_PATH)
        summary.write_text(summary.read_text() + "- [Nuwe hoofstuk](new.md)\n")
        self.git("commit", "-am", "Link a chapter missing from the localized edition")
        self.git("checkout", "master")
        output = self.root / "pending.txt"
        command = ["backlog", "plan", "--language", "af", "--output", str(output),
                   "--only-requested", "--extra-env", "RETRY_FILES"]
        with patch.object(sys, "argv", command), patch.dict(os.environ, {"RETRY_FILES": "src/old.md"}):
            with self.assertRaisesRegex(SystemExit, r"after this translation plan:\nsrc/new\.md"):
                backlog.main()
        self.assertFalse(output.exists())

        with patch.object(sys, "argv", command), patch.dict(os.environ, {"RETRY_FILES": "src/new.md"}):
            backlog.main()
        self.assertEqual(output.read_text(), "src/new.md\n")

    def test_plans_check_tab_boundaries_in_pinned_source_before_translation(self):
        page = Path("src/old.md")
        source = (
            '{{#tabs }}\n\n{{#tab name="First" }}\n\n'
            '```text\n{{#endtabs }}\n```\n\n'
            '{{#tab name="Second" }}\n\nDescription.\n\n{{#endtab }}\n\n{{#endtabs }}\n'
        )
        page.write_text(source, encoding="utf-8")
        self.git("commit", "-am", "Add an unclosed tab")
        invalid_source = self.git("rev-parse", "master")

        nested = '{{#tabs }}\n\n{{#tab name="Nested" }}\n\nContent.\n\n{{#endtab }}\n\n{{#endtabs }}'
        page.write_text(source.replace('{{#tab name="Second" }}', nested + '\n\n{{#endtab }}\n\n'
                                        '{{#tab name="Second" }}'), encoding="utf-8")
        self.git("commit", "-am", "Close the first tab after a nested tab group")

        output = self.root / "pending.txt"
        args = ["backlog", "plan", "--language", "af", "--output", str(output)]
        modes = ([], ["--only-requested", "--extra-env", "RETRY_FILES"])
        with patch.dict(os.environ, {"RETRY_FILES": str(page)}):
            for mode in modes:
                with self.subTest(mode=mode):
                    output.unlink(missing_ok=True)
                    with patch.object(sys, "argv", [*args, *mode, "--source-ref", invalid_source]):
                        with self.assertRaisesRegex(SystemExit, r"src/old\.md: line 9: missing .*endtab.* line 3"):
                            backlog.main()
                    self.assertFalse(output.exists())
                    with patch.object(sys, "argv", [*args, *mode, "--source-ref", "master"]):
                        backlog.main()
                    self.assertIn("src/old.md", output.read_text().splitlines())

    def test_chapter_retry_accepts_pinned_images_absent_from_localized_branch(self):
        image = Path("src/images/site map.png")
        image.parent.mkdir()
        image.write_bytes(b"diagram fixture")
        page = Path("src/old.md")
        page.write_text(
            "![Map](<images/site map.png>)\n\n![External](https://example.org/image.png)\n"
            "\n```text\n![Example](images/snippet.png)\n```\n",
            encoding="utf-8",
        )
        self.git("add", "src")
        self.git("commit", "-m", "Add a map to the source chapter")
        output = self.root / "pending.txt"
        command = ["backlog", "plan", "--language", "af", "--source-ref", "master",
                   "--only-requested", "--extra-env", "RETRY_FILES", "--output", str(output)]
        with patch.dict(os.environ, {"RETRY_FILES": str(page)}), patch.object(sys, "argv", command):
            backlog.main()
            self.assertEqual(output.read_text(), "src/old.md\n")
            listing = io.StringIO()
            with patch.object(sys, "argv", ["backlog", "list-requested-local-images", "--language", "af",
                                            "--source-ref", "master", "--extra-env", "RETRY_FILES"]), patch("sys.stdout", listing):
                backlog.main()
            self.assertEqual(listing.getvalue(), "images/site map.png\n")

    def test_regular_plan_checks_linked_chapter_images_against_pinned_english_assets(self):
        Path("src/old.md").write_text("![Map](images/map.png)\n", encoding="utf-8")
        Path("src/new.md").write_text("![Draft diagram](images/draft.png)\n", encoding="utf-8")
        self.git("commit", "-am", "Add an image to the chapter and to an unlinked draft")
        no_asset = self.git("rev-parse", "master")
        self.git("checkout", "af")
        image = Path("src/images/map.png")
        image.parent.mkdir()
        image.write_bytes(b"localized asset")
        self.git("add", str(image))
        self.git("commit", "-m", "Commit an image only to the localized edition")
        self.git("checkout", "master")
        image.parent.mkdir(exist_ok=True)
        image.write_bytes(b"English asset")
        self.git("add", str(image))
        self.git("commit", "-m", "Restore the English image")

        output = self.root / "pending.txt"
        command = ["backlog", "plan", "--language", "af", "--output", str(output)]
        with patch.object(sys, "argv", [*command, "--source-ref", no_asset]):
            with self.assertRaisesRegex(SystemExit, r"src/old\.md: images/map\.png"):
                backlog.main()
        self.assertFalse(output.exists())

        with patch.object(sys, "argv", [*command, "--source-ref", "master"]):
            backlog.main()
        self.assertIn("src/old.md", output.read_text().splitlines())
        self.assertIn("src/new.md", output.read_text().splitlines())

    def test_requested_rendered_paths_reject_missing_pages_and_validate_selected_bookmarks(self):
        book = self.root / "book"
        (book / "guide").mkdir(parents=True)
        (self.root / "src/guide").mkdir()
        (self.root / "src/guide/README.md").write_text("Guide\n")
        (self.root / "src/guide/chapter.md").write_text("Chapter\n")
        index = book / "guide/index.html"
        chapter = book / "guide/chapter.html"
        index.write_text('<html lang="af"><main>Guide</main></html>')
        chapter.write_text('<html lang="af"><main>Chapter</main></html>')
        (book / "unrelated.html").write_text(
            '<h2 id="topic"><span class="translation-source-anchor" id="topic"></span>Topic</h2>'
        )
        self.assertEqual(backlog.rendered_chapter_paths(["src/guide/chapter.md", "src/guide/README.md"], book, "af"),
                         [Path("guide/chapter.html"), Path("guide/index.html")])
        with self.assertRaisesRegex(SystemExit, "nonempty, unique rendered page"):
            backlog.rendered_chapter_paths(["src/guide/README.md", "src/guide/index.md"], book, "af")
        with self.assertRaisesRegex(SystemExit, "duplicates a rendered ID"):
            backlog.rendered_chapter_paths(["src/unrelated.md"], book, "af")
        chapter.unlink()
        with self.assertRaisesRegex(SystemExit, "src/guide/chapter.md"):
            backlog.rendered_chapter_paths(["src/guide/README.md", "src/guide/chapter.md"], book, "af")

    def test_regular_render_checks_the_pushed_chapters_and_the_translation_plan(self):
        after = self.git("rev-parse", "master")
        self.git("checkout", "af")
        Path("src/SUMMARY.md").write_text("# Summary\n\n- [Oor die skrywer](old.md)\n- [Gids](guide.md)\n")
        Path("src/old.md").write_text("Gebruik `date`.\n")
        Path("src/guide.md").write_text("Gebruik `help`.\n")
        plan = Path("pending.txt")
        plan.write_text("src/guide.md\nsrc/SUMMARY.md\n")
        Path("book").mkdir()
        Path("book/toc.html").write_text(
            '<html lang="af"><span class="chapter-link-wrapper"><a href="old.html">Oor die skrywer</a></span>'
            '<span class="chapter-link-wrapper"><a href="guide.html">Gids</a></span></html>',
        )
        old = Path("book/old.html")
        guide = Path("book/guide.html")
        rendered = '<html lang="af"><main><p>Gebruik <code>{}</code>.</p></main></html>'
        old.write_text(rendered.format("date"))
        guide.write_text(rendered.format("help"))

        # old.md has already been translated and is absent from the plan.
        # new.md appeared in the push but is not a chapter linked in the sidebar.
        with patch.object(sys, "argv", [
            "backlog", "verify-render", "--language", "af", "--toc", "book/toc.html",
            "--file-list", str(plan), "--push-range", self.baseline, after,
        ]):
            backlog.main()
            old.write_text(rendered.format("wrong"))
            with self.assertRaisesRegex(SystemExit, "old.html: .*inline code spans"):
                backlog.main()
            old.write_text(rendered.format("date"))
            guide.write_text(rendered.format("wrong"))
            with self.assertRaisesRegex(SystemExit, "guide.html: .*inline code spans"):
                backlog.main()

    def test_requested_chapter_render_rejects_redirects_empty_pages_and_wrong_language(self):
        book = self.root / "book"
        book.mkdir()
        chapter = book / "guide.html"
        (self.root / "src/guide.md").write_text("![Map](map.png)\n")
        for page, error in (
            ('<html lang="pt"><meta http-equiv="refresh" content="0; url=other.html"></html>', "no main content"),
            ('<html lang="pt"><main> </main></html>', "no main content"),
            ('<html lang="en"><main>Guide</main></html>', "expected rendered chapter language pt"),
        ):
            with self.subTest(page=page):
                chapter.write_text(page)
                with self.assertRaisesRegex(SystemExit, error):
                    backlog.rendered_chapter_paths(["src/guide.md"], book, "pt")
        chapter.write_text('<html lang="pt-BR"><main><img src="map.png"></main></html>')
        self.assertEqual(backlog.rendered_chapter_paths(["src/guide.md"], book, "pt"), [Path("guide.html")])

    def test_requested_render_rejects_a_different_chapter_in_the_correct_language(self):
        book = self.root / "book"
        book.mkdir()
        path = book / "guide.html"
        (self.root / "src/guide.md").write_text('# <span class="translation-source-anchor" id="guide"></span>Guia de **leitura** &amp; notas\n')
        path.write_text('<html lang="pt"><main><h1>Acervo da biblioteca</h1></main></html>')
        with self.assertRaisesRegex(SystemExit, "rendered heading does not match src/guide.md"):
            backlog.rendered_chapter_paths(["src/guide.md"], book, "pt")
        path.write_text('<html lang="pt"><main><h1><a href="#acervo">Guia de <strong>leitura</strong> &amp; notas</a></h1></main></html>')
        self.assertEqual(backlog.rendered_chapter_paths(["src/guide.md"], book, "pt"), [Path("guide.html")])

    def test_requested_render_rejects_changed_or_missing_literal_code_examples(self):
        book = self.root / "book"
        book.mkdir()
        path = book / "guide.html"
        chapter = "src/guide.md"
        sample = "settings:\n  label: A & B\n"
        fence = f"```yaml\n{sample}```\n"
        Path(chapter).write_text("# Guide\n\n" + fence + "\n" + fence, encoding="utf-8")
        example = '<pre><code class="language-yaml">settings:\n  label: A &amp; B\n</code></pre>'
        for content in (example, 2 * example.replace("  label", "label"),
                        2 * example.replace("<pre>", "<div>").replace("</pre>", "</div>")):
            path.write_text(f'<html lang="fr"><main><h1>Guide</h1>{content}</main></html>', encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "fenced code examples are missing or changed"):
                backlog.rendered_chapter_paths([chapter], book, "fr")
        path.write_text(f'<html lang="fr"><main><h1>Guide</h1>{example * 2}</main></html>', encoding="utf-8")
        self.assertEqual(backlog.rendered_chapter_paths([chapter], book, "fr"), [Path("guide.html")])

    def test_retry_render_isolates_a_chapter_with_changed_code(self):
        book = self.root / "book"
        book.mkdir()
        fence = "```bash\naws sts get-caller-identity\n```\n"
        code = '<pre><code class="language-bash">aws sts get-caller-identity\n</code></pre>'
        for name, rendered in (("old", code), ("new", code.replace("caller", "user"))):
            Path(f"src/{name}.md").write_text(f"# {name.title()}\n\n{fence}", encoding="utf-8")
            (book / f"{name}.html").write_text(
                f'<html lang="af"><main><h1>{name.title()}</h1>{rendered}</main></html>', encoding="utf-8")
        chapters = ["src/new.md", "src/old.md"]
        with self.assertRaisesRegex(SystemExit, "new.html: 1 fenced code examples are missing or changed"):
            backlog.rendered_chapter_paths(chapters, book, "af")
        rejected = []
        with patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.assertEqual(backlog.rendered_chapter_paths(chapters, book, "af", rejected), [Path("old.html")])
        self.assertEqual(rejected, ["src/new.md"])
        self.assertIn("new.html: 1 fenced code examples are missing or changed", errors.getvalue())

        report = self.root / "rejected.txt"
        report.write_text("src/earlier.md\n", encoding="utf-8")
        argv = ["backlog", "list-rendered-chapters", "--language", "af", "--source-ref", "master",
                "--extra-env", "REQUESTED_FILES", "--book-dir", str(book), "--rejected-file", str(report)]
        for _ in range(2):  # The SEO and publish steps both list the requested pages.
            with (patch.dict(os.environ, {"REQUESTED_FILES": "src/old.md,src/new.md"}),
                  patch.object(sys, "argv", argv),
                  patch("sys.stdout", new_callable=io.StringIO) as output,
                  patch("sys.stderr", new_callable=io.StringIO)):
                backlog.main()
            self.assertEqual(output.getvalue(), "old.html\n")
        self.assertEqual(report.read_text(encoding="utf-8"), "src/earlier.md\nsrc/new.md\n")

    def test_requested_render_requires_local_images_and_their_built_files(self):
        book = self.root / "book"
        (book / "guides").mkdir(parents=True)
        (book / "images").mkdir()
        Path("src/guides").mkdir()
        chapter = "src/guides/guide.md"
        filename = f"diagram {'detail ' * 16}(1).png"
        Path(chapter).write_text(
            f"# Guide\n\n![Bibliothèque](<../images/{filename}>)\n\n"
            '<img src="/images/map.png" alt="Carte">\n\n'
            '![Example](https://example.org/image.png)\n',
            encoding="utf-8",
        )
        page = book / "guides/guide.html"
        diagram = f'<img src="../images/{filename.replace(" ", "%20")}" alt="Bibliothèque">'
        correct = f'<html lang="fr"><main><h1>Guide</h1>{diagram}<img src="/images/map.png"></main></html>'
        page.write_text(correct.replace("%20(1)", "%20(2)"), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "local image references are missing or changed"):
            backlog.rendered_chapter_paths([chapter], book, "fr")

        page.write_text(correct, encoding="utf-8")
        (book / "images" / "map.png").write_bytes(b"map fixture")
        with self.assertRaisesRegex(SystemExit, "local images are missing from the rendered book"):
            backlog.rendered_chapter_paths([chapter], book, "fr")

        (book / "images" / filename).write_bytes(b"diagram fixture")
        self.assertEqual(backlog.rendered_chapter_paths([chapter], book, "fr"), [Path("guides/guide.html")])

        oversized_name = "diagram-" + "a" * 256 + ".png"
        source = Path(chapter).read_text(encoding="utf-8").replace(filename, oversized_name)
        Path(chapter).write_text(source, encoding="utf-8")
        page.write_text(correct.replace(filename.replace(" ", "%20"), oversized_name), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "local images are missing from the rendered book"):
            backlog.rendered_chapter_paths([chapter], book, "fr")

    def test_requested_render_accepts_typographic_apostrophes_in_a_heading(self):
        book = self.root / "book"
        book.mkdir()
        (self.root / "src/guide.md").write_text("# Guide d'apprentissage\n", encoding="utf-8")
        (book / "guide.html").write_text(
            '<html lang="fr"><main><h1>Guide d&rsquo;apprentissage</h1></main></html>', encoding="utf-8",
        )
        self.assertEqual(backlog.rendered_chapter_paths(["src/guide.md"], book, "fr"), [Path("guide.html")])

    def test_requested_render_accepts_typographic_dashes_in_a_heading(self):
        book = self.root / "book"
        book.mkdir()
        (self.root / "src/guide.md").write_text("# Library <--> Archive --- overview\n", encoding="utf-8")
        page = book / "guide.html"
        rendered = '<html lang="sr"><main><h1>Library &lt;&ndash;&gt; Archive &mdash; overview</h1></main></html>'
        page.write_text(rendered, encoding="utf-8")
        self.assertEqual(backlog.rendered_chapter_paths(["src/guide.md"], book, "sr"), [Path("guide.html")])
        page.write_text(rendered.replace("Archive", "Annex"), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "rendered heading does not match src/guide.md"):
            backlog.rendered_chapter_paths(["src/guide.md"], book, "sr")

    def test_requested_render_accepts_smart_quotes_and_ellipsis_but_checks_inline_code(self):
        book = self.root / "book"
        book.mkdir()
        (self.root / "src/guide.md").write_text(
            "# \"Library\" notes on 'Archive'... `\"literal\"`\n", encoding="utf-8",
        )
        page = book / "guide.html"
        rendered = (
            '<html lang="sr"><main><h1>&ldquo;Library&rdquo; notes on &lsquo;Archive&rsquo;'
            '&hellip; <code>&quot;literal&quot;</code></h1></main></html>'
        )
        page.write_text(rendered, encoding="utf-8")
        self.assertEqual(backlog.rendered_chapter_paths(["src/guide.md"], book, "sr"), [Path("guide.html")])
        page.write_text(rendered.replace("&quot;literal&quot;", "&ldquo;literal&rdquo;"), encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "inline code spans are missing or changed"):
            backlog.rendered_chapter_paths(["src/guide.md"], book, "sr")

    def test_chapter_only_translation_preserves_existing_files_and_checkpoint_entries(self):
        self.git("checkout", "af")
        (self.root / "src/archived.md").write_text("Archived chapter.\n")
        self.git("add", "src/archived.md")
        self.git("commit", "-m", "Preserve unrelated chapter")
        archived = self.git("rev-parse", "HEAD:src/archived.md")
        self.git("checkout", "master")
        with tempfile.TemporaryDirectory() as staging:
            candidate = Path(staging, "src/old.md")
            candidate.parent.mkdir()
            candidate.write_text("Die opgedateerde bladsy.\n")
            unexpected = Path(staging, "other.txt")
            unexpected.write_text("Unrelated file\n")
            with (patch.object(translator, "commit_and_push") as publish,
                  self.assertRaisesRegex(RuntimeError, "outside the retry list")):
                translator.cp_translation_to_repo_dir_and_check_gh_branch(
                    "af", staging, ["src/old.md"], "master", {}, chapters_only=True,
                )
            publish.assert_not_called()
            unexpected.unlink()
            with patch.object(translator, "commit_and_push") as publish:
                translator.cp_translation_to_repo_dir_and_check_gh_branch(
                    "af", staging, ["src/old.md"], "master", {"src/archived.md": archived}, chapters_only=True,
                )
            publish.assert_called_once_with(["src/old.md"], "af", defer_push=False)
        self.assertEqual(self.git("status", "--porcelain").splitlines(),
                         ["M src/old.md", "?? .translation-source-blobs.json"])
        sources = json.loads(backlog.STATE_PATH.read_text())["sources"]
        self.assertEqual(sources, {"src/archived.md": archived, "src/old.md": self.git("rev-parse", "master:src/old.md")})

    def test_same_source_chapter_retry_preserves_previous_heading_bookmarks(self):
        page = Path("src/old.md")
        page.write_text("# Reader guide\n\n## Reading room\n", encoding="utf-8")
        self.git("commit", "-am", "Add the English reader guide")
        self.git("checkout", "af")
        page.write_text(
            '# <span class="translation-source-anchor" id="reader-guide"></span>'
            '<span class="translation-source-anchor" id="lesershandleiding"></span>Lesersgids\n'
            '\n## Leeskamer\n',
            encoding="utf-8",
        )
        backlog.record_translations("master", [str(page)], {})
        self.git("add", str(page), str(backlog.STATE_PATH))
        self.git("commit", "-m", "Publish the previous reader guide")

        with tempfile.TemporaryDirectory() as directory:
            staged = Path(directory, page)
            staged.parent.mkdir()
            staged.write_text(
                '# <span class="translation-source-anchor" id="reader-guide"></span>Gids vir lesers\n'
                '\n## Leeslokaal\n',
                encoding="utf-8",
            )
            state = backlog.recorded_sources("af")
            with patch.object(translator, "commit_and_push"):
                translator.cp_translation_to_repo_dir_and_check_gh_branch(
                    "af", directory, [str(page)], "master", state, chapters_only=True,
                )

        localized = page.read_text(encoding="utf-8")
        self.assertEqual(localized.count('id="reader-guide"'), 1)
        for bookmark in ("lesersgids", "lesershandleiding", "leeskamer"):
            self.assertIn(f'id="{bookmark}"', localized)
        self.assertEqual(backlog.chapter_title(localized), "Gids vir lesers")

    def test_legacy_retry_preserves_bookmarks_only_with_matching_source_and_layout(self):
        page = Path("src/old.md")
        english = "# Reader guide\n\n## Reading room\n\n```text\nOriginal command\n```\n"
        page.write_text(english, encoding="utf-8")
        self.git("commit", "-am", "Add the English reader guide")
        current_source = self.git("rev-parse", "master")
        self.git("checkout", "af")
        localized = "# Gids vir lesers\n\n## Leeslokaal\n\n```text\nOriginal command\n```\n"
        old_fence = "```text\nOu opdrag\n```\n"
        legacy = "# Lesersgids\n\n## Leeskamer\n\n" + old_fence
        moved_fence = "# Lesersgids\n\n" + old_fence + "\n## Leeskamer\n"
        moved_shared_fence = "# Lesersgids\n\n```text\nOriginal command\n```\n\n## Leeskamer\n"
        cases = (
            ("same_source", current_source, legacy, {}, True),
            ("changed_source", self.baseline, legacy, {}, False),
            ("moved_fence", current_source, moved_fence, {}, False),
            ("moved_shared_fence", current_source, moved_shared_fence, {}, True),
            ("different_recorded_source", current_source, legacy,
             {str(page): self.git("rev-parse", f"{self.baseline}:{page}")}, False),
        )
        for case, baseline, previous, state, should_preserve in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                page.write_text(previous, encoding="utf-8")
                self.git("commit", "--allow-empty", "-am", f"Publish {case}")
                staged = Path(directory, page)
                staged.parent.mkdir()
                staged.write_text(localized, encoding="utf-8")
                with patch.object(translator, "commit_and_push"):
                    translator.cp_translation_to_repo_dir_and_check_gh_branch(
                        "af", directory, [str(page)], "master", state,
                        assumed_baseline=baseline, chapters_only=True,
                    )
                result = page.read_text(encoding="utf-8")
                self.assertEqual('id="lesersgids"' in result, should_preserve)
                self.assertEqual('id="leeskamer"' in result, should_preserve)
                self.assertIn("```text\nOriginal command\n```", result)
                if Path(backlog.STATE_PATH).exists():
                    Path(backlog.STATE_PATH).unlink()

    def test_historical_english_copy_is_pending_despite_checkpoint(self):
        path = self.root / "src/old.md"
        english = "This is the original text and it should be translated before publication.\n"
        path.write_text(english)
        self.git("commit", "-am", "Add English prose")
        path.write_text("Here is a new version with different wording for the reader to review.\n")
        self.git("commit", "-am", "Revise English prose")
        self.git("checkout", "af")
        path.write_text(english)
        self.git("commit", "-am", "Accidentally copy original English")
        backlog.record_translations("master", ["src/old.md"], {})
        self.git("add", str(backlog.STATE_PATH))
        self.git("commit", "-m", "Record incorrect checkpoint")

        report = backlog.audit("af", backlog.markdown_blobs("master"), backlog.markdown_blobs("af"),
                               backlog.english_history("master"))
        self.assertEqual(report["untranslated"], [backlog.SUMMARY_PATH, "src/old.md"])
        self.assertIn("src/old.md", backlog.pending("af", "master", set()))

    def test_sidebar_gate_checks_the_working_copy_before_building(self):
        summary = Path(backlog.SUMMARY_PATH)
        english = summary.read_text(encoding="utf-8")
        localized = "# Summary\n\n# Welkom!\n\n- [Oor die skrywer](old.md)\n"
        argv = ["translation_backlog.py", "verify-navigation", "--language", "af", "--source-ref", self.baseline]
        with patch.object(sys, "argv", argv):
            summary.write_text(localized, encoding="utf-8")
            backlog.main()
            summary.write_text(english, encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "sidebar check \\(untranslated\\)"):
                backlog.main()
            summary.write_text(localized.replace("old.md", "new.md"), encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "sidebar check \\(navigation_structure\\)"):
                backlog.main()

    def test_landing_gate_requires_the_landing_page_as_the_first_chapter(self):
        summary = Path(backlog.SUMMARY_PATH)
        english = summary.read_text(encoding="utf-8")
        localized = "# Summary\n\n# Welkom!\n\n- [Oor die skrywer](old.md)\n"
        argv = ["translation_backlog.py", "verify-navigation", "--language", "af", "--landing"]
        with patch.object(sys, "argv", argv):
            summary.write_text(localized, encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "landing page must be the first chapter"):
                backlog.main()
            summary.write_text(english.replace("old.md", "README.md"), encoding="utf-8")
            self.git("commit", "-am", "Use the README as the first chapter")
            summary.write_text(localized.replace("old.md", "README.md"), encoding="utf-8")
            backlog.main()

    def test_detailed_audit_flags_paraphrased_english_without_scheduling_a_rewrite(self):
        page = self.root / "src/old.md"
        english = (
            "The reading room staff can help you after you arrive at the library. "
            "Before you leave, ask whether any of the books can be borrowed and where "
            "the return box is located for the end of the day."
        )
        paraphrase = (
            "When you enter the library, there will be someone at the desk who can answer "
            "your questions. If you want to take a book with you, check which books may be "
            "borrowed and how they should be returned to the building."
        )
        french = (
            "La bibliothèque municipale accueille les visiteurs du lundi au samedi. "
            "Les personnes qui souhaitent consulter des ouvrages peuvent réserver une place "
            "dans la salle de lecture auprès du personnel de l’accueil."
        )
        page.write_text(english, encoding="utf-8")
        self.git("commit", "-am", "Write the source guide")
        self.git("checkout", "-b", "fr")
        french_context = (french + "\n\n") * 9
        page.write_text(
            f"{french_context}{paraphrase}\n\n"
            f"> {paraphrase}\n\n```text\n{paraphrase}\n```\n\n{french_context}",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Add guide translation")
        source = backlog.markdown_blobs("master")
        localized = backlog.markdown_blobs("fr")
        history = backlog.english_history("master")
        basic = backlog.audit("fr", source, localized, history)
        report = backlog.audit("fr", source, localized, history, detailed=True)
        self.assertNotIn("english_prose_review", basic)
        self.assertNotIn("src/old.md", report["partly_untranslated"])
        self.assertEqual(report["english_prose_review"], {"src/old.md": 1})

    def test_detailed_audit_reports_a_single_spanish_passage_for_review(self):
        path = "src/old.md"
        chapter = Path(path)
        chapter.write_text(
            "The library opens at noon.\n\nReaders can consult the collection with a library card. "
            "They can also ask for more information at the front desk.\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Write the English guide")
        source_ref = self.git("rev-parse", "HEAD")
        self.git("checkout", "-b", "fr")
        chapter.write_text(
            "La bibliothèque ouvre à midi.\n\nLa biblioteca ofrece una colección que los lectores pueden consultar "
            "con una tarjeta.\nTambién pueden pedir más información cuando visiten el mostrador de la entrada.\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Localize the guide with one Spanish paragraph")
        report = backlog.audit(
            "fr", backlog.markdown_blobs(source_ref), backlog.markdown_blobs("fr"),
            backlog.english_history(source_ref), detailed=True,
        )
        self.assertEqual(report["spanish_prose_review"], {path: 1})
        self.assertEqual(report["spanish_prose_locations"], {path: [{"line": 3, "end_line": 4}]})
        self.assertNotIn(path, report["wrong_language"])
        self.assertNotIn(path, backlog.pending("fr", source_ref, set(), source_ref))

    def test_detailed_audit_reports_copied_raw_html_table_cells(self):
        path = "src/old.md"
        chapter = Path(path)
        row = ('<tr><td><code>read</code></td><td><strong>Readers</strong> can borrow '
               '<a href="loans.html">up to five books</a> at the desk.</td></tr>')
        chapter.write_text(
            "The library opens at noon.\n\n<table>\n<tr><th>Name</th><th>Meaning</th></tr>\n"
            f"{row}\n</table>\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Write the English library table")
        source_ref = self.git("rev-parse", "HEAD")
        self.git("checkout", "-b", "fr")
        chapter.write_text(
            "La bibliothèque ouvre à midi.\n\n<table>\n<tr><th>Nom</th><th>Sens</th></tr>\n"
            f"{row}\n</table>\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Localize the guide but keep the table cell")
        report = backlog.audit(
            "fr", backlog.markdown_blobs(source_ref), backlog.markdown_blobs("fr"),
            backlog.english_history(source_ref), detailed=True,
        )
        self.assertEqual(report["copied_html_table_cells"], {path: {"cells": 1, "lines": [5]}})

    def test_detailed_audit_locates_copied_prose_only_in_visible_paragraphs(self):
        path = "src/old.md"
        chapter = Path(path)
        copied = "The library keeps printed records which members can consult at the main desk."
        chapter.write_text(
            "The city library offers a reading room that is open to visitors most afternoons.\n\n"
            f"{copied}\n\n"
            "The staff can help readers find a place to sit and answer questions about the collection.\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Write the English library guide")
        self.git("checkout", "-b", "fr")
        chapter.write_text(
            "La bibliothèque municipale propose une salle de lecture ouverte chaque après-midi.\n\n"
            "Les lecteurs peuvent demander conseil au personnel. The library keeps printed records\n"
            "which members can consult at the main desk.\n\n"
            f"> {copied}\n\n```text\n{copied}\n```\n\n"
            "Le personnel peut également répondre aux questions concernant les collections.\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Translate the guide with one copied sentence")
        source, localized = (backlog.markdown_blobs(ref) for ref in ("master", "fr"))
        history = backlog.english_history("master")
        report = backlog.audit("fr", source, localized, history, detailed=True)
        self.assertEqual(report["partly_untranslated"], [path])
        self.assertEqual(report["partly_untranslated_locations"], {path: [{"line": 3, "end_line": 4}]})
        scoped = backlog.audit("fr", source, localized, history, include_partial=True)
        self.assertEqual(scoped["partly_untranslated"], [path])
        self.assertIn(path, backlog.planned_paths(source, source, scoped))
        self.assertIn(path, backlog.planned_paths(source, source, {"untranslated_headings": {path: 1}}))
        self.assertNotIn("partly_untranslated_locations", backlog.audit("fr", source, localized, history))

    def test_detailed_audit_locates_a_copied_english_fragment_in_mixed_prose(self):
        path = "src/old.md"
        chapter = Path(path)
        chapter.write_text(
            "# Library\n\nThe reader asks the desk for a catalog **lookup for the book** title before borrowing it.\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Write the English library guide")
        self.git("checkout", "-b", "ja")
        chapter.write_text(
            "# 図書館\n\n利用者は借りる前に、本のタイトルについて catalog **lookup for the book** を受付に依頼します。\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Translate the guide with one copied phrase")
        source, localized = (backlog.markdown_blobs(ref) for ref in ("master", "ja"))
        history = backlog.english_history("master")
        report = backlog.audit("ja", source, localized, history, detailed=True)
        self.assertEqual(report["partly_untranslated"], [path])
        self.assertEqual(report["partly_untranslated_locations"], {path: [{"line": 3, "end_line": 3}]})
        scoped = backlog.audit("ja", source, localized, history, include_partial=True)
        self.assertIn(path, backlog.planned_paths(source, source, scoped))

    def test_copied_table_headers_plan_the_chapter_again(self):
        # Cloud ja/hi/ko kept "Event type" and "Log type" headers; the final
        # check rejects them, so the backlog must plan the chapter again.
        path = "src/old.md"
        chapter = Path(path)
        chapter.write_text(
            "The service writes an audit record for each request it accepts.\n\n"
            "| Event type | Log type |\n| --- | --- |\n| `CreateUser` | `ADMIN_WRITE` |\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Write the English audit table")
        self.git("checkout", "-b", "fr")
        chapter.write_text(
            "Le service écrit un enregistrement d'audit pour chaque requête acceptée.\n\n"
            "| Event type | Log type |\n| --- | --- |\n| `CreateUser` | `ADMIN_WRITE` |\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Translate the prose but keep the table headers")
        source, localized = (backlog.markdown_blobs(ref) for ref in ("master", "fr"))
        scoped = backlog.audit("fr", source, localized, backlog.english_history("master"), include_partial=True)
        self.assertEqual(scoped["untranslated_reader_labels"], {path: {"table_headers": 2}})
        self.assertIn(path, backlog.planned_paths(source, source, scoped))
        chapter.write_text(
            "Le service écrit un enregistrement d'audit pour chaque requête acceptée.\n\n"
            "| Type d'événement | Type de journal |\n| --- | --- |\n| `CreateUser` | `ADMIN_WRITE` |\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Translate the table headers")
        localized = backlog.markdown_blobs("fr")
        scoped = backlog.audit("fr", source, localized, backlog.english_history("master"), include_partial=True)
        self.assertEqual(scoped["untranslated_reader_labels"], {})
        self.assertNotIn(path, backlog.planned_paths(source, source, scoped))

    def test_copy_locations_report_authored_callouts_and_omit_quotes(self):
        copied = "You can return the books that you borrowed to the desk by the front door."
        source = f"# Library\n\n> [!NOTE]\n> {copied}\n"
        localized = (
            f"# Bibliothèque\n\n> {copied}\n\n"
            f"> [!NOTE]\n> {copied}\n> Ceci est une note de la bibliothèque.\n"
            f">\n> > {copied}\n\n"
            f"```markdown\n> [!NOTE]\n> {copied}\n```\n"
        )
        locations = backlog.copied_english_prose_locations
        self.assertEqual(locations(source, localized), [{"line": 6, "end_line": 7}])
        self.assertEqual(locations(source, f"> [!NOTE]\n>\n> {copied}\n"), [
            {"line": 3, "end_line": 3},
        ])
        self.assertEqual(locations(source, "> [!NOTE]\n"), [])
        self.assertEqual(locations(source, f"> {copied}\n"), [])
        self.assertEqual(locations(f"> {copied}\n", localized), [])

    def test_copy_locations_include_headings_and_omit_protected_examples(self):
        heading = "Where you can find the books that are available in the library"
        source = f"# Library\n\n## {heading}\n"
        localized = (
            f"# Bibliothèque\n\n## {heading}\n\n"
            f"> ## {heading}\n\n"
            f"```markdown\n## {heading}\n```\n"
        )
        self.assertEqual(backlog.copied_english_prose_locations(source, localized), [
            {"line": 3, "end_line": 3},
        ])

    def test_copy_locations_include_rendered_html_labels(self):
        copied = "Where you can find the books that are available in the library"
        summary = f"<details>\n<summary>{copied}</summary>\n</details>\n"
        caption = f"<figure>\n<figcaption>{copied}</figcaption>\n</figure>\n"
        for label in (summary, caption):
            with self.subTest(label=label):
                source = f"# Library\n\n{label}"
                quoted = "".join(f"> {line}\n" for line in label.splitlines())
                localized = (
                    f"# Bibliothèque\n\n{label}\n{quoted}\n"
                    f"```html\n{label}```\n\n<pre>\n{label}</pre>\n"
                )
                self.assertEqual(backlog.copied_english_prose_locations(source, localized), [
                    {"line": 3, "end_line": 5},
                ])

    def test_copied_prose_ignores_an_exact_quoted_browser_diagnostic(self):
        diagnostic = (
            "Refused to execute script from 'https://example.test/script.js' because its MIME type "
            "('text/plain') is not executable, and strict MIME type checking is enabled."
        )
        source = "Read the examples in the browser developer guide before running the demo.\n\n"
        translated = "Lisez les exemples du guide de développement du navigateur avant de lancer la démonstration.\n\n"
        quoted = f"> {diagnostic}\n"
        self.assertFalse(backlog.copied_prose(source + quoted, translated + quoted))
        self.assertTrue(backlog.copied_prose(source + quoted, source + quoted))
        self.assertTrue(backlog.copied_prose(source + diagnostic, translated + diagnostic))
        authored = f"> {diagnostic} Review the application server settings for further details.\n"
        self.assertTrue(backlog.copied_prose(source + authored, translated + authored))

    def test_copy_locations_include_complete_table_rows(self):
        row = "| Print | You can use your library card at the reception desk on every weekday. |"
        source = "| Action | Result |\n| --- | --- |\n" + row + "\n"
        table = source.replace("| Action | Result |", "| Action | Résultat |")
        quoted = "".join(f"> {line}\n" for line in table.splitlines())
        fenced = f"```text\n{table}```\n"
        locations = backlog.copied_english_prose_locations
        self.assertEqual(locations(source, table + "\n" + quoted + "\n" + fenced), [
            {"line": 3, "end_line": 3},
        ])
        self.assertEqual(locations(source, quoted + "\n" + fenced), [])

    def test_detailed_audit_distinguishes_footer_spacing_from_missing_paragraphs(self):
        intro = "Use the form to request a copy.\n\nKeep the receipt for your records.\n\n"
        french_intro = "Utilisez le formulaire pour demander une copie.\n\nConservez le reçu.\n\n"
        reference = "## References\n\n- [1] [Guide](https://example.org/guide)\n"
        footer = "{{#include ../banners/hacktricks-training.md}}\n"
        sources = ("src/old.md", "src/new.md")
        for path in sources:
            Path(path).write_text(intro + reference + "\n" + footer, encoding="utf-8")
        self.git("commit", "-am", "Write source pages with their own reference footer")
        self.git("checkout", "-b", "fr")
        Path(sources[0]).write_text(french_intro + reference + footer, encoding="utf-8")
        Path(sources[1]).write_text(french_intro.split("\n\n")[0] + "\n\n" + reference + footer, encoding="utf-8")
        self.git("commit", "-am", "Translate pages without the footer separator")
        report = backlog.audit(
            "fr", backlog.markdown_blobs("master"), backlog.markdown_blobs("fr"),
            backlog.english_history("master"), detailed=True,
        )
        self.assertEqual(report["reference_footer_spacing"], sorted(sources))
        self.assertNotIn(sources[0], report["structural_review"])
        self.assertIn("missing Markdown sections, paragraphs, list entries, or table cells",
                      report["structural_review"][sources[1]])
        self.assertEqual(report["missing_block_details"], {
            sources[1]: {
                "comparison_source": "current_english",
                "source_blob": backlog.markdown_blobs("master")[sources[1]],
                "missing": {"paragraphs": 1},
            },
        })
        self.assertNotIn("\n\n" + footer, Path(sources[0]).read_text(encoding="utf-8"))

    def test_footer_normalization_preserves_line_endings_and_ignores_code(self):
        ref = "- [1] [Guide](https://example.org/guide)\r\n"
        footer = "{{#include ../banners/hacktricks-training.md}}\r\n"
        source = ref + "\r\n" + footer
        localized = ref + footer
        self.assertEqual(backlog.normalize_reference_footer(source, localized), source)
        code = "```markdown\r\n" + localized
        self.assertEqual(backlog.normalize_reference_footer(source, code), code)
        other = localized.replace("banners/hacktricks-training.md", "banners/other.md")
        self.assertEqual(backlog.normalize_reference_footer(source, other), other)

    def test_detailed_audit_reports_lost_table_cell_content(self):
        page = "src/old.md"
        path = self.root / page
        path.write_text(
            "| Room | Availability |\n| --- | --- |\n| Reading room | Open |\n| Archive | |\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Document the reading room schedule")
        source = backlog.markdown_blobs("master")
        history = backlog.english_history("master")
        self.git("checkout", "-b", "fr")
        path.write_text(
            "| Salle | Disponibilité |\n| --- | --- |\n| Salle de lecture | |\n| Archives | |\n",
            encoding="utf-8",
        )
        backlog.record_translations("master", [page], {})
        self.git("add", page, str(backlog.STATE_PATH))
        self.git("commit", "-m", "Record a translation that omitted one table entry")

        result = backlog.audit("fr", source, backlog.markdown_blobs("fr"), history, detailed=True)
        self.assertEqual(result["structural_review"][page], ["emptied Markdown table cells"])
        self.assertEqual(result["missing_block_details"][page], {
            "comparison_source": "recorded_english", "source_blob": source[page],
            "missing": {"emptied_table_cells": 1},
        })

    def test_detailed_audit_checks_structure_against_recorded_source(self):
        path = self.root / "src/old.md"
        path.write_text("Read [the guide](guide.md).\n\n## Checklist\n\n- Date\n")
        self.git("commit", "-am", "Add source link")
        recorded = self.git("rev-parse", "HEAD")
        path.write_text("Read [the updated guide](guide-v2.md).\n\nNew paragraph.\n")
        self.git("commit", "-am", "Revise source link and add a paragraph")
        self.git("checkout", "af")
        path.write_text("Lees [die gids](guide.md).\n\n## Kontrolelys\n\n- Datum\n")
        backlog.record_translations(recorded, ["src/old.md"], {})
        self.git("add", str(backlog.STATE_PATH), "src/old.md")
        self.git("commit", "-m", "Publish translation of the first guide")
        source = backlog.markdown_blobs("master")
        history = backlog.english_history("master")

        report = backlog.audit("af", source, backlog.markdown_blobs("af"), history, detailed=True)
        self.assertEqual(report["source_advanced"], ["src/old.md"])
        self.assertEqual(report["checkpoint_unverified"], [backlog.SUMMARY_PATH])
        self.assertEqual(report["structural_review"], {})

        path.write_text("Lees [die gids](verkeerd.md).\n")
        self.git("commit", "-am", "Break a link in the localized copy")
        report = backlog.audit("af", source, backlog.markdown_blobs("af"), history, detailed=True)
        self.assertIn("src/old.md", report["structural_review"])
        self.assertEqual(report["missing_block_details"], {
            "src/old.md": {
                "comparison_source": "recorded_english",
                "source_blob": backlog.markdown_blobs(recorded)["src/old.md"],
                "missing": {"h2_headings": 1, "list_entries": 1, "paragraphs": 1},
            },
        })

    def test_audit_distinguishes_source_drift_from_fence_rendering_changes(self):
        page = "src/old.md"
        path = self.root / page
        original = '<details>\n<summary>Reading room</summary>\n\n```text\nSaturday\n```\n</details>\n'
        path.write_text(original, encoding="utf-8")
        self.git("commit", "-am", "Document Saturday hours")
        baseline = self.git("rev-parse", "HEAD")
        old_source = backlog.markdown_blobs(baseline)
        path.write_text(original.replace("Saturday", "Sunday"), encoding="utf-8")
        self.git("commit", "-am", "Change reading room hours")
        self.git("checkout", "af")
        localized = original.replace("Reading room", "Leeskamer")
        path.write_text(localized, encoding="utf-8")
        self.git("commit", "-am", "Publish the translated Saturday hours")
        source = backlog.markdown_blobs("master")
        history = backlog.english_history("master")

        result = backlog.audit("af", source, backlog.markdown_blobs("af"), history, detailed=True)
        self.assertEqual(result["rendered_fence_details"][page], {
            "comparison_source": "current_english", "source_blob": source[page],
            "literal_fences_match": False,
        })

        backlog.record_translations(baseline, [page], {})
        self.git("add", str(backlog.STATE_PATH))
        self.git("commit", "-m", "Record the exact source revision")
        result = backlog.audit("af", source, backlog.markdown_blobs("af"), history, detailed=True)
        self.assertEqual(result["rendered_fence_details"], {})
        self.assertIn(page, result["source_advanced"])

        path.write_text(localized.replace("</summary>\n\n", "</summary>\n"), encoding="utf-8")
        self.git("commit", "-am", "Break the localized fence")
        result = backlog.audit("af", source, backlog.markdown_blobs("af"), history, detailed=True)
        self.assertEqual(result["rendered_fence_details"][page], {
            "comparison_source": "recorded_english", "source_blob": old_source[page],
            "literal_fences_match": True,
        })

    def test_only_unchanged_segment_output_keeps_a_grammatical_link_order(self):
        page = "src/old.md"
        Path(page).write_text("Check [the summary](https://example.test/lfi), written by "
                              "[Phith0n](https://example.test/phith0n).\n", encoding="utf-8")
        self.git("commit", "-am", "Credit the summary author")
        source = backlog.markdown_blobs("master")
        self.git("checkout", "-b", "ko")
        korean = ("[Phith0n](https://example.test/phith0n)가 작성한 "
                  "[요약](https://example.test/lfi)을 확인하세요.\n")
        Path(page).write_text(korean, encoding="utf-8")
        # A blob that is not the page on disk is never recorded.
        backlog.record_translations("master", [page], {}, segment_outputs={page: "0" * 40})
        self.assertEqual({}, json.loads(backlog.STATE_PATH.read_text()).get("segment_outputs", {}))
        backlog.record_translations("master", [page], {}, segment_outputs={page: backlog.localized_blob_id(korean)})
        self.git("add", page, str(backlog.STATE_PATH))
        self.git("commit", "-m", "Record a segment translation")

        def invalid():
            return backlog.invalid_current_chapters("ko", source, backlog.markdown_blobs("ko"),
                                                    backlog.recorded_sources("ko"),
                                                    segment_outputs=backlog.recorded_segment_outputs("ko"))

        self.assertEqual({page: backlog.markdown_blobs("ko")[page]}, backlog.recorded_segment_outputs("ko"))
        self.assertEqual({}, invalid())
        backlog.verify_requested_translations("ko", "master", [page])

        # Any later edit, for example a whole-page repair, makes the strict check apply.
        Path(page).write_text(korean.replace("확인하세요", "읽으세요"), encoding="utf-8")
        self.git("commit", "-am", "Edit the translation by hand")
        self.assertEqual({page: ["moved Markdown links, images, or inline code"]}, invalid())
        with self.assertRaisesRegex(SystemExit, "moved Markdown links"):
            backlog.verify_requested_translations("ko", "master", [page])

        # Translating the page again without segment output drops its entry.
        backlog.record_translations("master", [page], backlog.recorded_sources("ko"))
        self.assertNotIn("segment_outputs", json.loads(backlog.STATE_PATH.read_text()))

    def test_audit_reports_a_fence_moved_between_unchanged_sections(self):
        page = "src/old.md"
        path = self.root / page
        fence = "```text\nSaturday\n```\n"
        path.write_text(f"## Reading room\n\n{fence}\n## Borrowing\n", encoding="utf-8")
        self.git("commit", "-am", "Document the reading room hours")
        source = backlog.markdown_blobs("master")
        history = backlog.english_history("master")
        self.git("checkout", "-b", "fr")
        path.write_text(f"## Salle de lecture\n\n## Emprunt\n\n{fence}", encoding="utf-8")
        backlog.record_translations("master", [page], {})
        self.git("add", page, str(backlog.STATE_PATH))
        self.git("commit", "-m", "Record a translation that moved the fence")

        result = backlog.audit("fr", source, backlog.markdown_blobs("fr"), history, detailed=True)
        self.assertEqual(result["structural_review"][page], ["moved rendered Markdown code fences"])
        self.assertEqual(result["rendered_fence_details"][page], {
            "comparison_source": "recorded_english", "source_blob": source[page],
            "literal_fences_match": True,
        })

    def test_html_code_audit_distinguishes_matching_content_from_changed_examples(self):
        page = "src/old.md"
        path = Path(page)
        path.write_text(
            "Read `library catalog` and keep <code>your receipt</code>.\n\n"
            "<pre>Saturday</pre>\n",
            encoding="utf-8",
        )
        self.git("commit", "-am", "Document the library schedule")
        recorded = self.git("rev-parse", "HEAD")
        baseline = backlog.markdown_blobs(recorded)
        path.write_text("The reading room now opens on Sunday.\n", encoding="utf-8")
        self.git("commit", "-am", "Update the English schedule")
        self.git("checkout", "-b", "fr")
        path.write_text(
            "Consultez <code>library catalog</code> et conservez <code>the note</code>.\n\n"
            "```text\nSaturday\n```\n",
            encoding="utf-8",
        )
        backlog.record_translations(recorded, [page], {})
        self.git("add", page, str(backlog.STATE_PATH))
        self.git("commit", "-m", "Mix markup changes and changed code in the translation")

        result = backlog.audit(
            "fr", backlog.markdown_blobs("master"), backlog.markdown_blobs("fr"),
            backlog.english_history("master"), detailed=True,
        )
        self.assertIn("changed HTML code", result["structural_review"][page])
        self.assertEqual(result["html_code_details"][page], {
            "comparison_source": "recorded_english", "source_blob": baseline[page],
            "source_only_html": {"inline": 1, "block": 1},
            "localized_only_html": {"inline": 2},
            "matching_markup_changes": {"html_to_markdown": {"block": 1}, "markdown_to_html": {"inline": 1}},
        })

    def test_checkpoint_does_not_record_the_inferred_legacy_baseline_as_translated(self):
        self.git("checkout", "af")
        state, baseline = backlog.checkpoint_for_update("af")
        self.assertEqual((state, baseline), ({}, self.baseline))
        (self.root / backlog.SUMMARY_PATH).write_text("# Summary\n\n# Welkom!\n")
        backlog.record_translations("master", [backlog.SUMMARY_PATH], state, assumed_baseline=baseline)
        self.git("add", "src", str(backlog.STATE_PATH))
        self.git("commit", "-m", "Record one verified localization")

        recorded = backlog.recorded_sources("af")
        self.assertEqual(set(recorded), {backlog.SUMMARY_PATH})
        plan = backlog.load_state("af", backlog.markdown_blobs("af").keys())
        self.assertEqual(plan["src/old.md"], backlog.markdown_blobs(self.baseline)["src/old.md"])
        result = backlog.audit("af", backlog.markdown_blobs("master"), backlog.markdown_blobs("af"),
                               backlog.english_history("master"), detailed=True)
        self.assertIn("src/old.md", result["checkpoint_unverified"])

    def test_unavailable_revision_is_not_a_legacy_checkpoint(self):
        self.assertIsNone(backlog.read_checkpoint("af"))
        with self.assertRaises(subprocess.CalledProcessError):
            backlog.checkpoint_for_update("refs/remotes/origin/not-fetched")

    def test_reuse_navigation_requires_the_current_exact_chapter_title(self):
        page = self.root / "src/old.md"
        page.write_text("# Read the guide\n")
        self.git("commit", "-am", "Add English chapter title")
        english = self.git("rev-parse", "HEAD")
        self.git("checkout", "af")
        page.write_text(
            '# <span class="translation-source-anchor" id="read-the-guide"></span>Lees die gids\n'
        )
        backlog.record_translations(english, ["src/old.md"], {})
        self.git("add", "src", str(backlog.STATE_PATH))
        self.git("commit", "-m", "Translate the current chapter title")

        files = backlog.markdown_blobs(english)
        summary = (
            "# Summary\n\n- [Read the guide](old.md)\n"
            "- [Short guide](old.md)\n- [About the guide](old.md#appendix)\n"
            "- [Read the guide](https://example.org/old.md)\n"
        )
        self.assertEqual(backlog.reusable_chapter_labels(summary, files, "af"), {"Read the guide": "Lees die gids"})
        self.git("checkout", "master")
        page.write_text("# Read the updated guide\n")
        self.git("commit", "-am", "Advance the English source")
        self.assertEqual(backlog.reusable_chapter_labels(summary, backlog.markdown_blobs("master"), "af"), {})

    def test_restore_anchors_uses_only_real_checkpoints_from_english_history(self):
        page = self.root / "src" / "old.md"
        page.write_text("# Read the guide\n")
        self.git("commit", "-am", "English heading")
        revision = self.git("rev-parse", "HEAD")
        page.write_text("# Read the revised guide\n")
        self.git("commit", "-am", "Change the source heading after translation")
        self.git("checkout", "af")
        page.write_text("# Lees die gids\n")
        (self.root / "src" / "new.md").write_text("# Nuwe bladsy\n")
        backlog.record_translations(revision, ["src/old.md"], {})
        before = self.git("rev-parse", "HEAD")
        self.git("add", "src", str(backlog.STATE_PATH))
        self.git("commit", "-m", "Translated guide plus an untracked revision")
        published = self.git("rev-parse", "HEAD")

        self.assertEqual(backlog.restore_anchors("af", "master"), (["src/old.md"], 1))
        self.assertIn('id="read-the-guide"', page.read_text())
        self.assertNotIn("read-the-revised-guide", page.read_text())
        self.assertEqual((self.root / "src" / "new.md").read_text(), "# Nuwe bladsy\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), published)
        self.assertNotEqual(published, before)

    def test_build_restores_reference_footer_spacing_using_the_right_english_source(self):
        recorded = Path("src/old.md")
        legacy = Path("src/new.md")
        footer = "{{#include ./banners/hacktricks-training.md}}\n"
        reference = "- [1] [Library guide](https://example.org/guide)\n"
        for page in (recorded, legacy):
            page.write_text(f"# Reading room\n\n## References\n\n{reference}\n{footer}", encoding="utf-8")
        self.git("commit", "-am", "Add standalone footer after references")
        original = self.git("rev-parse", "HEAD")
        recorded.write_text("# Revised reading room\n", encoding="utf-8")
        self.git("commit", "-am", "Revise English page and remove its footer")
        self.git("checkout", "af")
        translated_reference = reference.replace("Library guide", "Biblioteekgids")
        localized = f"# Leeskamer\n\n## References\n\n{translated_reference}{footer}"
        for page in (recorded, legacy):
            page.write_text(localized, encoding="utf-8")
        backlog.record_translations(original, [str(recorded)], {})
        self.git("add", "src", str(backlog.STATE_PATH))
        self.git("commit", "-m", "Translate pages with connected footers")
        revision = self.git("rev-parse", "HEAD")
        checkpoint = backlog.STATE_PATH.read_bytes()

        repaired = localized.replace(footer, "\n" + footer)
        self.assertEqual(backlog.restore_anchors(
            "af", "master", normalize_footers=True, requested={str(recorded)},
        ), (["src/old.md"], 1))
        self.assertIn('id="reading-room"', recorded.read_text())
        self.assertEqual(legacy.read_text(), localized)
        self.git("restore", "--", "src")

        self.assertEqual(backlog.restore_anchors("af", "master", normalize_footers=True),
                         (["src/new.md", "src/old.md"], 1))
        self.assertEqual(legacy.read_text(), repaired)
        self.assertEqual(recorded.read_text(), repaired.replace(
            "# Leeskamer", '# <span class="translation-source-anchor" id="reading-room"></span>Leeskamer',
        ))
        self.assertEqual(backlog.STATE_PATH.read_bytes(), checkpoint)
        self.assertEqual(self.git("rev-parse", "HEAD"), revision)

    def test_restore_anchors_leaves_dirty_working_source_alone(self):
        self.git("checkout", "af")
        page = self.root / "src" / "old.md"
        page.write_text("Unsaved derivative edit\n")
        with self.assertRaisesRegex(ValueError, "must be clean"):
            backlog.restore_anchors("af", "master")
        self.assertEqual(page.read_text(), "Unsaved derivative edit\n")

    def test_rendered_bookmarks_do_not_shadow_an_existing_section(self):
        path = self.root / "guide.html"
        markup = '<h2 id="source">Section</h2><span class="translation-source-anchor" id="source"></span>'
        path.write_text(markup)
        with self.assertRaisesRegex(ValueError, "bookmark 'source' duplicates a rendered ID in guide.html"):
            backlog.check_rendered_anchor_collisions(self.root)
        path.write_text(markup.replace('<h2 id="source">', '<h2 id="localized">'))
        (self.root / "print.html").write_text(markup)
        backlog.check_rendered_anchor_collisions(self.root)

    def test_restoring_existing_source_bookmark_is_idempotent(self):
        source = "## References\n"
        localized = '## <span class="translation-source-anchor" id="references"></span>참고 자료\n'
        self.assertEqual(backlog.preserve_source_heading_anchors(source, localized), localized)

    def test_scoped_publish_restores_missing_bookmarks_in_source_and_rendered_page(self):
        page = Path("guide.html")
        (self.root / page).write_text('<main><h2 id="beispiel">Beispiel</h2></main>')
        source = self.root / "src" / "guide.md"
        source.write_text("## Beispiel\n", encoding="utf-8")

        def get_object(args, **_kwargs):
            self.assertEqual(args[2:7], ["get-object", "--bucket", "fixture", "--key", "de/guide.html"])
            Path(args[-1]).write_text('<nav id="old-menu"></nav><main><h2 id="example">Example</h2></main>')
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(backlog.subprocess, "run", side_effect=get_object):
            mapping = {page: "src/guide.md"}
            backlog.check_published_chapter_bookmarks(self.root, [page], "fixture", "de", mapping)
            rendered = (self.root / page).read_text()
            markdown = source.read_text()
            self.assertIn('id="example"', rendered)
            self.assertIn('id="example"', markdown)
            backlog.check_published_chapter_bookmarks(self.root, [page], "fixture", "de", mapping)
            self.assertEqual((self.root / page).read_text(), rendered)
            self.assertEqual(source.read_text(), markdown)

    def test_scoped_publish_repairs_one_page_and_keeps_other_pages(self):
        invalid = Path("invalid.html")
        valid = Path("valid.html")
        (self.root / invalid).write_text('<main><h2 id="neu">Neu</h2></main>')
        (self.root / valid).write_text('<main><h2 id="valid">Valid</h2></main>')
        (self.root / "src" / "invalid.md").write_text("## Neu\n")
        (self.root / "src" / "valid.md").write_text("## Valid\n")
        report = self.root / "rejected.txt"

        def get_object(args, **_kwargs):
            name = Path(args[-1])
            bookmark = "old" if args[6] == "de/invalid.html" else "valid"
            name.write_text(f'<main><h2 id="{bookmark}">Before</h2></main>')
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(backlog.subprocess, "run", side_effect=get_object):
            accepted = backlog.publishable_chapter_paths(
                self.root, ["src/invalid.md", "src/valid.md"], [invalid, valid],
                "fixture", "de", report,
            )
        self.assertEqual(accepted, [invalid, valid])
        self.assertFalse(report.exists())
        self.assertIn('id="old"', (self.root / "src" / "invalid.md").read_text())

    def test_missing_bookmark_without_matching_heading_falls_back_to_chapter_top(self):
        before = '<main><h2 id="old">Old</h2></main>'
        after = '<main><h1 id="neu">Neu</h1></main>'
        source, rendered = backlog.repair_missing_published_bookmarks(before, after, "# Neu\n")
        self.assertIn('id="old"', source.splitlines()[0])
        self.assertIn('id="old"', rendered)
        self.assertEqual(backlog.repair_missing_published_bookmarks(before, rendered, source), (source, rendered))

    def test_included_heading_disables_ordinal_alignment(self):
        before = '<main><h2 id="old">Old</h2></main>'
        after = '<main><h2 id="banner">Included banner</h2><h2 id="neu">Neu</h2></main>'
        source, rendered = backlog.repair_missing_published_bookmarks(before, after, "## Neu\n")
        self.assertTrue(source.startswith('<span class="translation-source-anchor" id="old"></span>'))
        self.assertIn('<main><span class="translation-source-anchor" id="old"></span><h2 id="banner">', rendered)

    def test_current_heading_id_does_not_accumulate_an_alias(self):
        before = '<main><h2 id="same">Old</h2></main>'
        after = '<main><h2 id="same">New</h2></main>'
        self.assertEqual(backlog.repair_missing_published_bookmarks(before, after, "## New\n"), ("## New\n", after))

    def test_scoped_publish_rejects_new_broken_same_page_links(self):
        page = Path("guide.html")
        before = ('<header id="outside-main"></header><nav><a href="#missing-theme-target">Menu</a></nav>'
                  '<main><h2 id="étape">Étape</h2><a name="legacy"></a>'
                  '<span class="translation-source-anchor" id="source"></span>'
                  '<a href="#%C3%A9tape">Étape</a><a href="#legacy">Legacy</a>'
                  '<a href="#source">Source</a><a href="#outside-main">Header</a>'
                  '<a href="#%74op">Top</a><a href="#">Start</a><a href="#:~:text=mots">Texte</a>'
                  '<a href="other.html#other">Other chapter</a><a href="#already-broken">Old link</a></main>')

        def get_object(args, **_kwargs):
            Path(args[-1]).write_text(before, encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(backlog.subprocess, "run", side_effect=get_object):
            with self.subTest("preserve existing links and valid bookmarks"):
                (self.root / page).write_text(before, encoding="utf-8")
                backlog.check_published_chapter_bookmarks(self.root, [page], "fixture", "fr")
            with self.subTest("changed destination while the bookmark still exists"):
                (self.root / page).write_text(before.replace("#%C3%A9tape", "#new-broken"), encoding="utf-8")
                with self.assertRaisesRegex(SystemExit, "new broken links to same-page bookmarks: 'new-broken'"):
                    backlog.check_published_chapter_bookmarks(self.root, [page], "fixture", "fr")
            with self.subTest("another broken link to the same missing bookmark"):
                (self.root / page).write_text(before.replace("#%C3%A9tape", "#already-broken"), encoding="utf-8")
                with self.assertRaisesRegex(SystemExit, "new broken links to same-page bookmarks: 'already-broken'"):
                    backlog.check_published_chapter_bookmarks(self.root, [page], "fixture", "fr")

    def test_scoped_publish_checks_new_images_in_the_published_bucket(self):
        page = Path("docs/guide.html")
        other = Path("other.html")
        (self.root / page.parent).mkdir()
        original = '<main><img src="/images/old.png"></main>'
        edited = (original.replace("</main>", '<img src="../images/new%20chart.png?size=2">'
                                   '<img src="/images/common.png"><img src="https://example.test/other.png"></main>'))
        (self.root / page).write_text(edited, encoding="utf-8")
        (self.root / other).write_text('<main><img src="images/new%20chart.png"></main>', encoding="utf-8")
        probes = []

        def storage(args, **_kwargs):
            if args[2] == "get-object":
                Path(args[-1]).write_text(original, encoding="utf-8")
                return subprocess.CompletedProcess(args, 0, "", "")
            self.assertEqual(args[2], "head-object")
            probes.append(args[6])
            return subprocess.CompletedProcess(args, 0, "123\n", "")

        with patch.object(backlog.subprocess, "run", side_effect=storage):
            backlog.check_published_chapter_bookmarks(self.root, [page, other], "fixture", "de")
        self.assertCountEqual(probes, ["de/images/new chart.png", "images/common.png"])

    def test_scoped_publish_rejects_missing_or_empty_published_image(self):
        page = Path("new.html")
        (self.root / page).write_text('<main><img src="images/chart.png"></main>', encoding="utf-8")
        for response, message in (
            (subprocess.CompletedProcess([], 254, "", "404 Not Found"), "could not verify published image"),
            (subprocess.CompletedProcess([], 0, "0\n", ""), "has no content"),
        ):
            with self.subTest(message=message), patch.object(backlog.subprocess, "run") as read:
                read.side_effect = [subprocess.CompletedProcess([], 254, "", "(NoSuchKey)"), response]
                with self.assertRaisesRegex(SystemExit, message):
                    backlog.check_published_chapter_bookmarks(self.root, [page], "fixture", "de")

    def test_scoped_publish_distinguishes_new_chapters_from_storage_errors(self):
        pages = [Path("new.html")]
        page = self.root / pages[0]
        page.write_text('<main><h2 id="start">Start</h2><a href="#start">Start</a></main>', encoding="utf-8")
        with patch.object(backlog.subprocess, "run") as read:
            read.return_value = subprocess.CompletedProcess([], 254, "", "An error occurred (NoSuchKey)")
            backlog.check_published_chapter_bookmarks(self.root, pages, "fixture", "de")
            page.write_text('<main><a href="#unknown">Unknown</a></main>', encoding="utf-8")
            with self.assertRaisesRegex(SystemExit, "new broken links to same-page bookmarks: 'unknown'"):
                backlog.check_published_chapter_bookmarks(self.root, pages, "fixture", "de")
            read.return_value = subprocess.CompletedProcess([], 254, "", "An error occurred (AccessDenied)")
            with self.assertRaisesRegex(SystemExit, "de/new.html: could not read the published chapter"):
                backlog.check_published_chapter_bookmarks(self.root, pages, "fixture", "de")

    def test_sidebar_script_rejects_stale_embedded_labels(self):
        localized = "# Summary\n\n# Bienvenue !\n\n- [À propos de l'auteur](author.md)\n"
        markup = (
            '<li class="part-title">Bienvenue !</li>'
            '<span class="chapter-link-wrapper"><a href="author.html">À propos de l’auteur</a></span>'
        )
        script = "var toc = '" + markup + "';\n"
        backlog.check_sidebar_script(localized, script, "fr")
        with self.assertRaisesRegex(ValueError, "chapter 1 differs"):
            backlog.check_sidebar_script(localized, script.replace("À propos de l’auteur", "About the author"), "fr")
        with self.assertRaisesRegex(ValueError, "Cannot find the embedded sidebar"):
            backlog.check_sidebar_script(localized, "const toc = null;", "fr")

    def test_rendered_sidebar_rejects_english_fallback_with_correct_lang_tag(self):
        summary = "# Summary\n\n# Boas-vindas!\n"
        rendered = '<html lang="pt"><li class="part-title">Boas-vindas!</li></html>'
        backlog.check_rendered_sidebar(summary, rendered, "pt")
        with self.assertRaisesRegex(ValueError, "section 1 differs"):
            backlog.check_rendered_sidebar(summary, rendered.replace("Boas-vindas!", "Welcome!"), "pt")
        with self.assertRaisesRegex(ValueError, "language pt, got en"):
            backlog.check_rendered_sidebar(summary, rendered.replace('lang="pt"', 'lang="en"'), "pt")

    def test_rendered_sidebar_rejects_untranslated_chapter_or_changed_destination(self):
        summary = (
            "# Summary\n\n# Boas-vindas!\n\n"
            "- [Guia de leitura](guide/README.md)\n"
            "  - [Sobre o autor$$external:https://example.org/author?from=toc$$]()\n"
        )
        rendered = (
            '<html lang="pt"><li class="part-title">Boas-vindas!</li>'
            '<span class="chapter-link-wrapper"><a href="guide/index.html"><strong aria-hidden="true">1.</strong> Guia de leitura</a>'
            '<a class="chapter-fold-toggle"><div>❱</div></a></span>'
            '<span class="chapter-link-wrapper">'
            '<span>Sobre o autor$$external:https://example.org/author?from=toc$$</span></span></html>'
        )
        backlog.check_rendered_sidebar(summary, rendered, "pt")
        for previous, replacement, failure in (
            ("Guia de leitura", "Reading guide", "chapter 1 differs"),
            ("guide/index.html", "guide/other.html", "chapter 1 destination differs"),
            ("example.org/author?from=toc", "example.org/author/from=toc", "chapter 2 external destination differs"),
        ):
            with self.subTest(previous=previous):
                with self.assertRaisesRegex(ValueError, failure):
                    backlog.check_rendered_sidebar(summary, rendered.replace(previous, replacement), "pt")

    def test_cloud_welcome_links_use_the_current_locale_and_preserve_other_links(self):
        base = "https://book.hacktricks.wiki/en/welcome/"
        author = f"$$external:{base}about-the-author.html$$"
        values = f"$$external:{base}hacktricks-values-and-faq.html$$"
        summary = (
            f"<!-- {author} -->\r\n"
            f"- [Sobre o autor{author}]()\r\n"
            f"- [Valores e perguntas frequentes{values}]()\r\n"
            f"- [Política de cookies$$external:{base}cookies-policy.html$$]()\r\n"
            "- [Guia](guide.html)\r\n"
        )
        expected = summary.replace(f"autor{author}", f"autor{author.replace('/en/', '/pt/')}").replace(
            f"frequentes{values}", f"frequentes{values.replace('/en/', '/pt/')}",
        )
        self.assertEqual(backlog.localize_cloud_welcome_links(summary, "pt"), expected)
        self.assertEqual(backlog.localize_cloud_welcome_links(expected, "pt"), expected)
        with self.assertRaisesRegex(ValueError, "Unsupported translated edition"):
            backlog.localize_cloud_welcome_links(summary, "../pt")

    def test_cloud_landing_faq_uses_the_matching_translation_outside_code(self):
        old = "https://app.gitbook.com/s/-L_2uGJGU7AVNRcqRvEi/welcome/hacktricks-values-and-faq"
        english = "https://book.hacktricks.wiki/en/welcome/hacktricks-values-and-faq.html"
        portuguese = english.replace("/en/", "/pt/")
        link = f"[Valores e perguntas frequentes]({old})\r\n"
        citation = f"- [13] [Valores e perguntas frequentes]({english})\r\n"
        code = f"```markdown\r\n{link}```\r\n"
        unrelated = "[Guia](https://example.org/hacktricks-values-and-faq)\r\n"
        source = link + "\r\n" + citation + "\r\n" + code + "\r\n" + unrelated
        expected = (
            link.replace(old, portuguese) + "\r\n" + citation.replace(english, portuguese)
            + "\r\n" + code + "\r\n" + unrelated
        )
        self.assertEqual(backlog.localize_cloud_landing_faq(source, "pt"), expected)
        self.assertEqual(backlog.localize_cloud_landing_faq(expected, "pt"), expected)

        summary = f"- [Valores e perguntas frequentes$$external:{english}$$]()\r\n".encode()
        Path("src/SUMMARY.md").write_bytes(summary)
        Path("src/README.md").write_bytes(source.encode())
        with patch.object(sys, "argv", ["translation_backlog.py", "localize-welcome-links", "--language", "pt", "--landing"]):
            backlog.main()
        self.assertEqual(Path("src/README.md").read_bytes(), expected.encode())
        self.assertEqual(Path("src/SUMMARY.md").read_bytes(), summary)

    def test_landing_installation_localizes_only_instructional_comments(self):
        code = (
            '```bash\r\n# Download latest version of hacktricks cloud\r\n'
            'git clone https://github.com/HackTricks-wiki/hacktricks-cloud\r\n\r\n'
            '# Select the language you want to use\r\nexport HT_LANG="master" # Leave master for English\r\n'
            '# "de" for German\r\n# "pt" for Portuguese\r\n\r\n'
            '# Run the docker container indicating the path to the hacktricks-cloud folder\r\n'
            'echo "# This is a quoted argument"\r\n```\r\n'
        )
        unrelated = code.replace("https://github.com/HackTricks-wiki/hacktricks-cloud", "https://example.org/guide")
        expected = (
            code.replace("Download latest version of hacktricks cloud", "Baixe a versão mais recente")
            .replace("Select the language you want to use", "Escolha seu idioma")
            .replace("Leave master for English", "Mantenha master para usar o inglês")
            .replace('"de" for German', '"de" — Deutsch')
            .replace('"pt" for Portuguese', '"pt" — Português (Brasil)')
            .replace("Run the docker container indicating the path to the hacktricks-cloud folder",
                     "Inicie o contêiner informando o caminho do repositório")
        )
        localized = backlog.localize_landing_installation(unrelated + "\r\n" + code, "pt")
        self.assertEqual(localized, unrelated + "\r\n" + expected)
        self.assertEqual(backlog.localize_landing_installation(localized, "pt"), localized)

    def test_missing_language_page_is_pending_even_if_english_is_unchanged(self):
        self.git("checkout", "af")
        self.git("rm", "src/old.md")
        self.git("commit", "-m", "remove translation")
        self.assertIn("src/old.md", backlog.pending("af", self.baseline, set()))

    def test_chapter_validation_allows_code_reorder_inside_one_link_label(self):
        # zh macos-apps-inspecting-debugging-and-fuzzing reference [11] in main wave 47147961975.
        moved = "moved Markdown links, images, or inline code"
        source = ("## References\n\n- [11] [Apple XNU `ptrace` implementation in `mach_process.c`]"
                  "(https://example.test/mach_process.c)\n- [12] [`lldb` and `debugserver`](https://example.test/lldb)\n")
        localized = ("## 参考资料\n\n- [11] [Apple XNU 在 `mach_process.c` 中的 `ptrace` 实现]"
                     "(https://example.test/mach_process.c)\n- [12] [`lldb` 和 `debugserver`](https://example.test/lldb)\n")
        self.assertNotIn(moved, translator.chapter_validation_problems(source, localized, "zh"))
        inline = ("Use [`a` with `x`](https://example.test/1) and [`b`](https://example.test/2).\n")
        swapped_between_links = ("使用 [`b` 与 `x`](https://example.test/1) 和 [`a`](https://example.test/2)。\n")
        self.assertIn(moved, translator.chapter_validation_problems(inline, swapped_between_links, "zh"))

    def test_chapter_validation_allows_inline_code_reorder_only_inside_its_block(self):
        moved = "moved Markdown links, images, or inline code"
        source = (
            "# Driver\n\n"
            "Open `/dev/vpu` with `mmap()` and read the [driver notes](https://example.test/driver) "
            "before you map the shared job memory.\n\n"
            "The kernel then frees the job object while the timeout handler still uses it.\n"
        )
        localized = (
            "# Treiber\n\n"
            "Rufe `mmap()` auf `/dev/vpu` auf und lies die [Treiberhinweise](https://example.test/driver), "
            "bevor du den gemeinsamen Speicher des Auftrags einbindest.\n\n"
            "Der Kernel gibt danach das Auftragsobjekt frei, während der Timeout-Handler es noch verwendet.\n"
        )
        self.assertNotIn(moved, translator.chapter_validation_problems(source, localized, "de"))
        # Code may also move past a link in the same block, but the link stays in place relative to other links.
        code_before_link = localized.replace(
            "Rufe `mmap()` auf `/dev/vpu` auf und lies die [Treiberhinweise](https://example.test/driver)",
            "Lies die [Treiberhinweise](https://example.test/driver) und rufe `mmap()` auf `/dev/vpu` auf",
        )
        self.assertNotIn(moved, translator.chapter_validation_problems(source, code_before_link, "de"))

        cross_block = localized.replace("Rufe `mmap()` auf `/dev/vpu` auf", "Rufe die Funktion auf `/dev/vpu` auf").replace(
            "Der Kernel gibt", "Der Kernel (`mmap()`) gibt")
        self.assertIn(moved, translator.chapter_validation_problems(source, cross_block, "de"))
        changed_target = localized.replace("https://example.test/driver", "https://example.test/other")
        self.assertIn("changed link, image, or HTML anchor targets",
                      translator.chapter_validation_problems(source, changed_target, "de"))

        # A whole-page translation can move a label to another link without
        # changing the link counts, so link order stays fixed by default.
        two_links = (
            "Read the [setup guide](https://example.test/setup) and the "
            "[cleanup guide](https://example.test/cleanup) before you start the lab.\n"
        )
        swapped_labels = (
            "Lies die [Einrichtungsanleitung](https://example.test/cleanup) und die "
            "[Aufräumanleitung](https://example.test/setup), bevor du mit der Übung beginnst.\n"
        )
        self.assertIn(moved, translator.chapter_validation_problems(two_links, swapped_labels, "de"))

    def test_segment_output_may_reorder_links_only_inside_their_block(self):
        moved = "moved Markdown links, images, or inline code"
        source = (
            "# Apache\n\n"
            "Check [**Docker PHP LFI Summary**](https://example.test/lfi), written by "
            "[Phith0n](https://example.test/phith0n), and run `pearcmd.php`.\n\n"
            "See [CGI](cgi.md) and the ![diagram](diagram.png) below.\n\n"
            "Read the [`ptrace` notes](https://example.test/ptrace) and [the docs](https://example.test/docs).\n\n"
            "Two footnotes follow[^1] and here[^2].\n\n"
            "[^1]: First.\n[^2]: Second.\n"
        )
        localized = (
            "# Apache\n\n"
            "[Phith0n](https://example.test/phith0n)가 작성한 "
            "[**Docker PHP LFI 요약**](https://example.test/lfi)을 확인하고 `pearcmd.php`를 실행하세요.\n\n"
            "아래 ![다이어그램](diagram.png)과 [CGI](cgi.md)를 참조하세요.\n\n"
            "[문서](https://example.test/docs)와 [`ptrace` 노트](https://example.test/ptrace)를 읽으세요.\n\n"
            "두 각주가 이어집니다[^1] 그리고 여기[^2].\n\n"
            "[^1]: 첫째.\n[^2]: 둘째.\n"
        )
        def check(text):
            return translator.chapter_validation_problems(source, text, "ko", segment_output=True)

        # Korean puts the author before the work, and the image before the link.
        self.assertEqual([], [problem for problem in check(localized) if "Markdown" in problem or "link" in problem])
        # Only pages that the segment translator assembled get this rule.
        self.assertIn(moved, translator.chapter_validation_problems(source, localized, "ko"))

        to_other_block = localized.replace("[Phith0n](https://example.test/phith0n)가 작성한 ", "").replace(
            "아래 ![다이어그램]", "[Phith0n](https://example.test/phith0n) 아래 ![다이어그램]")
        self.assertIn(moved, check(to_other_block))
        code_left_its_link = localized.replace("[`ptrace` 노트](https://example.test/ptrace)",
                                               "`ptrace` [노트](https://example.test/ptrace)")
        self.assertTrue(check(code_left_its_link))
        footnotes_swapped = localized.replace("이어집니다[^1] 그리고 여기[^2]", "이어집니다[^2] 그리고 여기[^1]")
        self.assertIn(moved, check(footnotes_swapped))
        duplicated = localized.replace("[CGI](cgi.md)", "[CGI](diagram.png)")
        self.assertTrue(check(duplicated))
        missing = localized.replace("[문서](https://example.test/docs)와 ", "")
        self.assertTrue(check(missing))
        changed = localized.replace("https://example.test/docs", "https://example.test/other")
        self.assertIn("changed link, image, or HTML anchor targets",
                      check(changed))


# The main book CI copies these shared tests to a temporary folder and runs
# them from its checkout, so check that book's workflow there. This
# repository's CI finds its own workflow next to this file. Resolve it now,
# because some tests change the working directory.
TRANSLATE_WORKFLOW = next((
    path for path in (Path.cwd() / ".github" / "workflows" / "translate_all.yml",
                      Path(__file__).resolve().parents[1] / ".github" / "workflows" / "translate_all.yml")
    if path.is_file()
), None)


class PartialBatchWorkflowTests(unittest.TestCase):
    """The workflow publishes validated pages and stays red for rejected ones."""

    def setUp(self):
        self.assertIsNotNone(TRANSLATE_WORKFLOW, "translate_all.yml not found in the checkout or next to the tests")
        self.text = TRANSLATE_WORKFLOW.read_text(encoding="utf-8")

    def step(self, name):
        start = self.text.index(f"      - name: {name}\n")
        end = self.text.find("\n      - name: ", start + 1)
        return self.text[start:end]

    def test_normal_batches_keep_going_and_verify_only_skips_their_rejects(self):
        translate = self.step("Translate and verify pending pages")
        self.assertIn('options+=(--rejected-file "$RUNNER_TEMP/failed-translation-pages.txt")', translate)
        # Status 3 means "validated pages published, some rejected"; any other failure stops the job.
        self.assertIn("elif (( translate_status != 3 )); then\n              exit \"$translate_status\"", translate)
        self.assertIn('verify_options+=(--known-rejects "$RUNNER_TEMP/failed-translation-pages.txt")', translate)
        build = self.step("Build mdBook")
        self.assertIn('render_options+=(--known-rejects "$RUNNER_TEMP/failed-translation-pages.txt")', build)

    def test_rejected_pages_fail_the_job_after_publishing_and_keep_their_diagnostics(self):
        report = self.step("Report rejected chapters after publishing validated chapters")
        self.assertNotIn("if:", report.split("run:", 1)[0])
        self.assertIn("exit 1", report)
        self.assertLess(self.text.index("      - name: Sync to S3\n"), self.text.index(report))
        upload = self.step("Upload rejected chapter list")
        self.assertIn("if: ${{ always() }}", upload)
        history = self.step("Save validation repair history")
        self.assertIn("always()", history)
        self.assertNotIn("continue-on-error", history)


    def test_chapter_retries_republish_the_language_search_index(self):
        """A retry that only uploaded pages left searchindex-cloud-<lang> with the old text.

        Cloud it/vi/af/fr retries 47256876728-47256906843 replaced Spanish and
        English paragraphs, but the search index kept them until the next full wave.
        """
        build = self.step("Build mdBook")
        retry_build = build.split('if [[ "$RETRY_ONLY" == true ]]; then', 1)[1].split("\n          fi\n", 1)[0]
        reviewed = retry_build.split('if [[ "$PUBLISH_REVIEWED" == true ]]; then', 1)[1].split("\n            fi\n", 1)[0]
        self.assertIn("SEARCH__CHAPTER", reviewed)
        self.assertEqual(retry_build.count("SEARCH__CHAPTER"), 1)
        index = self.step("Push search index to hacktricks-searchindex repo")
        condition = index.split("if: ", 1)[1].split("\n", 1)[0]
        self.assertIn("!(inputs.retry_only && inputs.publish_reviewed)", condition)
        self.assertNotIn("!inputs.retry_only", condition)
        self.assertLess(self.text.index("      - name: Publish only the requested localized chapters\n"), self.text.index(index))


class SourceRawCodeBlockTests(unittest.TestCase):
    # Inline tags a raw <pre> code block may use for formatting.
    FORMATTING_TAGS = frozenset("a b br code em i kbd mark pre s samp span strong sub sup u".split())

    def test_raw_html_code_blocks_have_no_unescaped_placeholders(self):
        """mdbook-tabs reads <name> inside raw <pre> as a tag and breaks later code fences.

        aws-sts-persistence used <mfa-device-name> inside <pre><code>; mdBook 0.5.3
        then dropped three later fences, and every translation of the page failed.
        Use a normal Markdown fence, or write the placeholder as &lt;name&gt;.
        """
        problems = []
        for path in sorted((Path(__file__).resolve().parents[1] / "src").rglob("*.md")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for block in re.finditer(r"<pre\b[^>]*>(.*?)</pre\s*>", text, re.S | re.I):
                tags = {tag for tag in re.findall(r"</?([A-Za-z][\w-]*)", block[1])
                        if tag.lower() not in self.FORMATTING_TAGS}
                if tags:
                    line = text.count("\n", 0, block.start()) + 1
                    problems.append(f"{path.name}:{line}: {sorted(tags)}")
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()

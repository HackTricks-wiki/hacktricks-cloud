"""Opt-in full-corpus invariant for source identity through model post-processing.

Run with HT_TRANSLATION_CORPUS_ROOTS=/path/to/hacktricks:/path/to/hacktricks-cloud
python -m unittest scripts.test_translation_roundtrip_corpus
"""

import os
import re
import subprocess
import unittest
from pathlib import Path

from segment_translator import (
    MARKER, TAG_TOKEN, WINDOWS_PATH_PATTERN, escape_new_block_marker, normalize_edge_whitespace, plan_page,
    restore_tag_boundary_spaces, unmask_inline, validate_segment,
)
from translation_quality import parsed_markdown


def pseudo_translate(segment, *, shorten=False):
    """Change visible letters while leaving protected tags and whitespace in place."""
    syntax = TAG_TOKEN if segment.tagged else MARKER
    pieces = []
    cursor = 0
    def transform(text):
        if shorten:
            return re.sub(r"[A-Za-z]+", lambda match: "译" * (len(match[0]) // 2 + 1), text)
        return re.sub(r"[A-Za-z]", "译", text)
    for token in syntax.finditer(segment.masked):
        pieces.append(transform(segment.masked[cursor:token.start()]))
        pieces.append(token[0])
        cursor = token.end()
    pieces.append(transform(segment.masked[cursor:]))
    return "".join(pieces)


def markdown_structure(text):
    kinds = {"em_open", "em_close", "strong_open", "strong_close", "s_open", "s_close",
             "code_inline", "link_open", "link_close", "image"}
    return [((child.type, child.content) if child.type == "code_inline" else (child.type,))
            for block in parsed_markdown(text).tokens if block.type == "inline"
            for child in block.children or () if child.type in kinds]


# Spans the model never sees: anything that is not markup, code, a link
# destination, a citation or a directive is reader prose that would publish
# untranslated in every language.
HIDDEN_NON_PROSE = re.compile(
    r"\{\{#(ref|file)\}\}[\s\S]*?\{\{#end\1\}\}|\{\{[/#][^{}]*\}\}|\{#[^}]*\}"
    r"|<sup\b[^>]*>.*?</sup>|<code\b[^>]*>.*?</code\s*>"
    r"|(`+).*?\2|\]\((?:\\.|[^()\\]|\([^()]*\))*\)|\]\[[^\]]*\]|\]\(<[^>]*>\)"
    r"|<!--[\s\S]*?-->|</?[A-Za-z][^<>]*>|https?://\S+"
    # Windows registry, file and account paths, such as C:\users\desktop\client.exe.
    rf"|{WINDOWS_PATH_PATTERN}",
    re.S,
)


def protected_prose_words(span):
    return re.findall(r"\b[a-z]{3,}\b", HIDDEN_NON_PROSE.sub(" ", span))


class TranslationRoundtripCorpusTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("HT_TRANSLATION_CORPUS_ROOTS"), "Set HT_TRANSLATION_CORPUS_ROOTS")
    def test_stripped_identity_roundtrips_every_page(self):
        failures = []
        page_count = segment_count = 0
        for root_name in os.environ["HT_TRANSLATION_CORPUS_ROOTS"].split(os.pathsep):
            root = Path(root_name)
            paths = subprocess.check_output(
                ["git", "-C", str(root), "ls-tree", "-r", "--name-only", "origin/master", "src"], text=True,
            ).splitlines()
            for path in paths:
                if not path.endswith(".md"):
                    continue
                source = subprocess.check_output(
                    ["git", "-C", str(root), "show", "origin/master:" + path], text=True,
                )
                page_count += 1
                try:
                    plan = plan_page(source)
                    replacements = {}
                    pseudo_replacements = [dict(), dict()]
                    for segment in plan.segments:
                        for span in segment.protected:
                            if len(protected_prose_words(span)) >= 3:
                                failures.append((root.name, path, segment.ident, "prose hidden in protected span"))
                        candidate = normalize_edge_whitespace(segment, segment.masked.strip())
                        candidate = restore_tag_boundary_spaces(segment, candidate)
                        candidate = escape_new_block_marker(segment, candidate)
                        valid, reason = validate_segment(segment, candidate, "es")
                        if not valid and "English" not in reason:
                            failures.append((root.name, path, segment.ident, reason))
                        replacements[segment.ident] = unmask_inline(segment, candidate)
                        for shortened, replacement in zip((False, True), pseudo_replacements):
                            pseudo = pseudo_translate(segment, shorten=shortened).strip()
                            pseudo = normalize_edge_whitespace(segment, pseudo)
                            pseudo = restore_tag_boundary_spaces(segment, pseudo)
                            pseudo = escape_new_block_marker(segment, pseudo)
                            valid, reason = validate_segment(segment, pseudo, "zh")
                            if not valid:
                                failures.append((root.name, path, segment.ident, "pseudo-short" if shortened else "pseudo", reason))
                            replacement[segment.ident] = unmask_inline(segment, pseudo)
                    segment_count += len(plan.segments)
                    if plan.assemble(replacements)[0] != source:
                        failures.append((root.name, path, "page", "identity roundtrip changed source"))
                    for shortened, replacement in zip((False, True), pseudo_replacements):
                        pseudo_page = plan.assemble(replacement)[0]
                        if markdown_structure(pseudo_page) != markdown_structure(source):
                            failures.append((root.name, path, "page", "pseudo-short" if shortened else "pseudo", "Markdown structure changed"))
                except Exception as error:
                    failures.append((root.name, path, "page", repr(error)))
        self.assertFalse(failures, f"pages={page_count} segments={segment_count} failures={len(failures)}: {failures[:20]}")

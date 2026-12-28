"""Check Markdown translations for common coverage and structure regressions."""

import ast
import difflib
import posixpath
import re
import unicodedata
from collections import Counter, defaultdict
from functools import lru_cache
from html.parser import HTMLParser
from itertools import groupby, takewhile
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

import regex
from markdown_it import MarkdownIt
from mdit_py_plugins.footnote import footnote_plugin
from markdown_it.token import Token


def markdown_line_offsets(text):
    offsets = [0, *(match.end() for match in re.finditer(r"\r\n?|\n", text))]
    if offsets[-1] != len(text):
        offsets.append(len(text))
    return offsets


HTML_PRE = re.compile(r"""^[ \t]*<pre\b(?:[^>"']|"[^"]*"|'[^']*')*>.*?</pre\s*>""", re.I | re.S)


def standalone_html_pre(content):
    match = HTML_PRE.match(content)
    return match is not None and not content[match.end():].strip()


def fenced_code_spans(text, *, tokens=None, include_unfenced=False):
    """Locate code fences and optionally include indented and raw HTML blocks."""
    if not include_unfenced and "```" not in text and "~~~" not in text:
        return []
    offsets = markdown_line_offsets(text)
    if tokens is None:
        tokens = parsed_markdown(text).tokens
    native = [
        (offsets[token.map[0]], offsets[token.map[1]]) for token in tokens
        if token.type == "fence" or (include_unfenced and (
            token.type == "code_block" or (token.type == "html_block" and standalone_html_pre(token.content))
        ))
    ]
    spans = []
    cursor = 0
    for start, end in [*native, (len(text), len(text))]:
        # Some mdBook HTML preprocessors expose fences inside raw Markdown
        # that the CommonMark parser treats as a single HTML block.
        spans.extend((cursor + a, cursor + b) for a, b in fallback_fence_spans(text[cursor:start]))
        if start != end:
            spans.append((start, end))
        cursor = end
    return spans


def fallback_fence_spans(text):
    """Locate fences that were not exposed by the CommonMark parser."""
    spans = []
    opened = None
    offset = 0
    for line in text.splitlines(keepends=True):
        logical = line.rstrip("\r\n")
        quote = re.match(r"^[ ]{0,3}((?:> ?)+)", logical)
        depth = quote.group(1).count(">") if quote else 0
        if quote:
            logical = logical[quote.end():]
        if opened is None:
            marker = re.match(r"^([ \t]*)(`{3,}|~{3,})(.*)$", logical)
            if marker and not (marker.group(2)[0] == "`" and "`" in marker.group(3)):
                indent = len(marker.group(1).expandtabs(4))
                opened = (offset, marker.group(2)[0], len(marker.group(2)), depth, indent // 4 * 4)
        else:
            begin, character, length, quote_depth, base_indent = opened
            closing = re.fullmatch(r"([ \t]*)" + re.escape(character) + "{" + str(length) + r",}[ \t]*", logical)
            if (depth == quote_depth and closing and
                    base_indent <= len(closing.group(1).expandtabs(4)) <= base_indent + 3):
                spans.append((begin, offset + len(line)))
                opened = None
            elif quote_depth and depth < quote_depth and logical.strip():
                # An unclosed fence in a quote ends with that blockquote.
                spans.append((begin, offset))
                opened = None
        offset += len(line)
    if opened is not None:
        spans.append((opened[0], len(text)))
    return spans


def fenced_code_blocks(text):
    return [text[start:end].rstrip("\r\n") for start, end in fenced_code_spans(text)]


SUMMARY_LINE = re.compile(
    r"(?P<prefix>^[ \t]*(?:(?:[-*+] |[0-9]+\. )?\[))(?P<label>.+?)"
    r"(?P<suffix>\]\(.*\)[ \t]*(?:<!--.*-->[ \t]*)?)$|"
    r"(?P<heading>^[ \t]*#{1,6}[ \t]+)(?P<title>\S.*?)"
    r"(?P<heading_suffix>[ \t]*(?:<!--.*-->[ \t]*)?)$"
)
SUMMARY_EXTERNAL = re.compile(r"(\$\$external:([^$<>]+)\$\$)$")
ENGLISH_FUNCTION_WORDS = frozenset(
    "the this these those is are was were be been has have had you your their them which "
    "who what when where how each from with without into between through before after "
    "for and or but if can could would should will must only also".split()
)
ENGLISH_SHORT_SENTENCE_MARKERS = frozenset("the this these those you your their them which was were".split())
ENGLISH_PERMISSION_ENTRY = re.compile(r"\bcan (?:read|edit|delete|create|get|list|update|view) on\b", re.I)
NAVIGATION_WORDS = frozenset(
    {"welcome", "introduction", "overview", "about", "getting started", "table of contents"}
)
FIXED_SUMMARY_NAMES = frozenset({
    "defender for cloud", "microsoft defender for cloud", "az defender for cloud",
})
SHARED_SUMMARY_WORDS = {"fr": {("introduction",)}, "french": {("introduction",)}}
LANGUAGE_CODES = frozenset("af de el es fr hi it ja ko pl pt sr sw tr uk vi zh".split())
SCRIPTS = {
    "el": ("GREEK",), "hi": ("DEVANAGARI",), "ja": ("HIRAGANA", "KATAKANA", "CJK"),
    "ko": ("HANGUL",), "uk": ("CYRILLIC",), "zh": ("CJK",),
}


def summary_parts(text):
    """Return one (prefix, label, suffix) tuple per line, including fixed lines."""
    parts = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        eol = line[len(body):]
        match = SUMMARY_LINE.fullmatch(body)
        if match and body.strip() not in {"# Summary", "# SUMMARY.md"}:
            if match["heading"]:
                parts.append((match["heading"], match["title"], match["heading_suffix"] + eol))
            else:
                label, suffix = match["label"], match["suffix"]
                external = SUMMARY_EXTERNAL.search(label)
                if external:
                    label, suffix = label[:external.start()], external[1] + suffix
                parts.append((match["prefix"], label, suffix + eol))
        else:
            parts.append((line, None, ""))
    return parts


def summary_structure(parts):
    return [(prefix, label is None, suffix) for prefix, label, suffix in parts]


def same_summary_targets(published, proposed):
    """Check that a sidebar-only update preserves its landing page and destinations."""
    def targets(summary):
        return [suffix.rstrip() for _, label, suffix in summary_parts(summary)
                if label is not None and suffix.startswith(("](", "$$external:"))]

    old_links = targets(published)
    new_links = targets(proposed)
    return old_links[:1] == new_links[:1] and Counter(old_links) == Counter(new_links)


def verified_summary_name(label, language):
    words = " ".join(re.findall(r"[a-z]+", label.lower()))
    if words not in FIXED_SUMMARY_NAMES:
        return None
    locale = language.lower()
    if locale in {"ja", "japanese", "zh", "chinese", "simplified chinese"}:
        return label
    if locale in {"tr", "turkish"}:
        prefix = "Az - " if words.startswith("az ") else ""
        return prefix + "Bulut için Microsoft Defender"
    return None

def needs_summary_translation(label):
    words = re.findall(r"[a-z]+", label.lower())
    return (
        " ".join(words) in NAVIGATION_WORDS
        or (len(words) >= 3 and bool(ENGLISH_FUNCTION_WORDS.intersection(words)))
    )


def unchanged_summary_label(source, translated, language=""):
    if not needs_summary_translation(source) or verified_summary_name(source, language) == source:
        return False
    original = tuple(re.findall(r"[^\W\d_]+", source.casefold()))
    if original in SHARED_SUMMARY_WORDS.get(language.lower(), ()):
        return False
    return original == tuple(re.findall(r"[^\W\d_]+", translated.casefold()))


def summary_language_text(source_parts, target_parts):
    return " ".join(localized for (_, source, _), (_, localized, _) in zip(source_parts, target_parts)
                    if source is not None and localized and needs_summary_translation(source))


# Some older chapters print a query on its own list line without code markup.
# Require a complete expression with an RSQL set predicate and boolean operators.
RSQL_FIELD = r"[A-Za-z_][A-Za-z_0-9.]*"
RSQL_VALUE = r"""(?:'[^'\r\n]+'|"[^"\r\n]+"|[*A-Za-z_0-9.:-]+)"""
RSQL_SET_VALUES = rf"\({RSQL_VALUE}(?:,{RSQL_VALUE})+\)"
RSQL_PREDICATE = (rf"{RSQL_FIELD}(?:(?:==|!=|>=|<=|>|<|=gt=|=lt=|=ge=|=le=){RSQL_VALUE}"
                  rf"|=(?:in|out)={RSQL_SET_VALUES})")
RSQL_BOOLEAN_JOIN = r" +(?:and|or) +"
RSQL_QUERY_EXAMPLE = re.compile(
    rf"{RSQL_FIELD}=in={RSQL_SET_VALUES}"
    rf"(?:{RSQL_BOOLEAN_JOIN}(?:{RSQL_PREDICATE}"
    rf"|\({RSQL_PREDICATE}(?:{RSQL_BOOLEAN_JOIN}{RSQL_PREDICATE})+\)))+"
)


def unfenced_query_example(tokens, index):
    return (index >= 2 and tokens[index - 2].type == "list_item_open"
            and tokens[index - 1].type == "paragraph_open"
            and RSQL_QUERY_EXAMPLE.fullmatch(tokens[index].content) is not None)


@lru_cache(maxsize=128)
def ignored_prose_spans(text):
    tokens = parsed_markdown(text).tokens
    offsets = markdown_line_offsets(text)
    code = fenced_code_spans(text, tokens=tokens)
    quotes = []
    for index, token in enumerate(tokens):
        if token.type == "blockquote_open":
            start, end = token.map
            quotes.append((offsets[start], offsets[end]))
        elif token.type == "code_block" or (
            token.type == "inline" and token.map and index > 0
            and tokens[index - 1].type == "paragraph_open"
            and ([child.type for child in token.children or ()] == ["code_inline"]
                 or unfenced_query_example(tokens, index))
        ):
            # Standalone code may be wrapped or written as an unformatted query.
            start, end = token.map
            code.append((offsets[start], offsets[end]))
    return tuple(code), tuple(quotes)


# Legacy reference lists sometimes put one unformatted identifier on each line.
# Treat those as names so the words separated by underscores cannot look like a sentence.
TECHNICAL_IDENTIFIER_LINE = re.compile(
    r"(?m)^[ \t]*(?:[A-Za-z][A-Za-z0-9]*\$)?[A-Za-z][A-Za-z0-9]*(?:\\?_[A-Za-z0-9]+)+\\?[ \t]*\r?$"
)

# Legacy grammar tables may use bold production names and Markdown hard
# breaks instead of a code block. A single assignment is not enough to
# distinguish a production from an ordinary sentence using a bold label.
FORMAL_GRAMMAR_BLOCK = re.compile(
    r'''(?m)(?:^[ \t]*\*\*[A-Za-z][A-Za-z0-9_]*\*\*[ \t]*=[ \t]*'''
    r'''(?![^a-z\r\n]*[a-z]+(?:[^a-z\r\n]+[a-z]+){6})'''
    r'''[a-z0-9_()[\]/*+?&|!~<>=\\'"“” \t-]+(?:\\| {2,})[ \t]*\r?\n){3,}'''
)


REFERENCE_TITLE_LINK = r"\[(?:\\[^\n]|[^\]\\\n])+\]\(https?://[^\s)]+\)"
NUMBERED_REFERENCE_ENTRY = re.compile(
    rf"(?m)^[ \t]*-[ \t]+\[(\d+)\][ \t]+({REFERENCE_TITLE_LINK})[ \t]*\r?$"
)
STANDALONE_CITED_LINK = re.compile(
    rf"(?m)^[ \t]*-[ \t]+({REFERENCE_TITLE_LINK})[ \t]*<sup>\[\[(\d+)\]\]\(#references\)</sup>[ \t]*\r?$"
)


# This exact browser diagnostic is useful as a searchable quotation.
QUOTED_BROWSER_MIME_DIAGNOSTIC = re.compile(
    r"(?m)^[ \t]*>[ \t]*Refused to execute script from [^\r\n]+ because its MIME type "
    r"[^\r\n]+ is not executable, and strict MIME type checking is enabled\.[ \t]*\r?$"
)


@lru_cache(maxsize=128)
def reader_text(text, *, include_quotes=True):
    """Keep prose while removing code, reference syntax, and optional quoted text."""
    code, quotes = ignored_prose_spans(text)
    spans = sorted(code if include_quotes else code + quotes)
    fragments = []
    cursor = 0
    for start, end in spans:
        if start > cursor:
            fragments.append(text[cursor:start])
        cursor = max(cursor, end)
    fragments.append(text[cursor:])
    text = "\n\n".join(fragments)
    text = re.sub(r"<!--.*?-->|<(?:pre|code)\b[^>]*>.*?</(?:pre|code)>", "", text, flags=re.S | re.I)
    text = re.sub(
        r"\{\{#(?P<directive>ref|file)\}\}.*?\{\{#end(?P=directive)\}\}|\{\{#[^{}]*\}\}",
        "", text, flags=re.S,
    )
    if "(#references)</sup>" in text:
        # A standalone link with the same title, URL, and number as its
        # bibliography entry is a citation. Preserve surrounding reader prose.
        references = set(NUMBERED_REFERENCE_ENTRY.findall(text))
        text = STANDALONE_CITED_LINK.sub(
            lambda match: "" if (match[2], match[1]) in references else match[0], text,
        )
    text = re.sub(r"(?m)^\s*## References[ \t]*$|^- \[\d+\] .*?$", "", text)
    text = QUOTED_BROWSER_MIME_DIAGNOSTIC.sub("", text)
    if not include_quotes:
        text = re.sub(r"<blockquote\b[^>]*>.*?</blockquote\s*>", "", text, flags=re.S | re.I)
        text = re.sub(r"(?m)^[ \t]*>.*$", "", text)
    if "**" in text:
        text = FORMAL_GRAMMAR_BLOCK.sub("\n\n", text)
    if "_" in text:
        text = TECHNICAL_IDENTIFIER_LINE.sub("", text)
    return re.sub(r"`+[^`\n]+`+|\]\([^\n)]*\)|<!--[\s\S]*?-->|</?[A-Za-z][A-Za-z0-9_.:-]*(?:\s[^<>]*)?/?>|<[A-Za-z][A-Za-z0-9.+-]{1,31}:[^\s<>]*>|https?://\S+", " ", text)


def prose_text_segments(text, *, include_quotes=True):
    prose = reader_text(text, include_quotes=include_quotes)
    for block in re.split(r"\n[ \t]*\n", prose):
        # Separate headings, list items and table rows even without blank lines.
        yield from re.split(r"\n(?=[ \t]*(?:#{1,6} |[-*+] |\d+\. |\|))", block)


def prose_segments(text, *, include_quotes=True):
    for segment in prose_text_segments(text, include_quotes=include_quotes):
        words = re.findall(r"[^\W\d_]+", segment.lower(), flags=re.UNICODE)
        if words:
            yield tuple(words)


def english_segments(text):
    return [
        words for words in prose_segments(text)
        if len(words) >= 8 and len(ENGLISH_FUNCTION_WORDS.intersection(words)) >= 2
    ]


def copied_prose(source, translated, *, majority=False):
    """Detect English passages carried over verbatim, ignoring Markdown punctuation."""
    english = english_segments(source)
    # Repeated permission labels can contain only one distinct function word.
    if not majority and source.lower().count("can") >= 3:
        english.extend(
            words for words in prose_segments(source, include_quotes=False)
            if len(ENGLISH_PERMISSION_ENTRY.findall(" ".join(words))) >= 3
        )
    if not english:
        return False
    output = set(prose_segments(translated))
    copied = [words for words in english if words in output]
    if majority:
        return bool(copied) and sum(map(len, copied)) >= 0.75 * sum(map(len, english))
    return any(len(words) >= 12 for words in copied) or (bool(copied) and len(copied) == len(english))


def english_sentences(prose):
    terminators = (".", "!", "?", "。", "！", "？", "।", "॥")
    for sentence in re.split(r"(?<=[.!?])\s+|(?<=[。！？।॥])|\n", prose):
        words = tuple(re.findall(r"[^\W\d_]+", sentence.casefold()))
        if len(words) < 8 or len(ENGLISH_FUNCTION_WORDS.intersection(words)) < 3:
            continue
        if len(words) >= 12 or (
            sentence.rstrip().endswith(terminators)
            and not ENGLISH_SHORT_SENTENCE_MARKERS.isdisjoint(words)
        ):
            yield words


def copied_sentence(source, translated):
    """Find substantial English sentences embedded inside otherwise translated prose."""
    english = set(english_sentences(reader_text(source, include_quotes=False)))
    localized = set(english_sentences(reader_text(translated, include_quotes=False)))
    if not english.isdisjoint(localized):
        return True
    english.update(english_sentences(soft_wrapped_prose(source)))
    localized.update(english_sentences(soft_wrapped_prose(translated)))
    if not english.isdisjoint(localized):
        return True
    return not set(english_sentences(authored_callout_text(source))).isdisjoint(
        english_sentences(authored_callout_text(translated)),
    )


def expected_script(text, branch):
    """Catch clear wrong-script output for languages with distinctive scripts."""
    scripts = SCRIPTS.get(branch)
    if not scripts:
        return True
    letters = [char for words in prose_segments(text) for word in words for char in word]
    if len(letters) < 40:
        return True
    return sum(unicodedata.name(char, "").startswith(scripts) for char in letters) >= 0.1 * len(letters)


@lru_cache(maxsize=1)
def language_identifier():
    from py3langid.langid import LanguageIdentifier, MODEL_FILE

    return LanguageIdentifier.from_model_file(MODEL_FILE, norm_probs=True)


def suspected_english_blocks(text):
    """Count substantial English prose blocks for review, even if paraphrased."""
    count = 0
    for words in prose_segments(text, include_quotes=False):
        if len(words) < 30 or len(ENGLISH_FUNCTION_WORDS.intersection(words)) < 5:
            continue
        language, confidence = language_identifier().classify(" ".join(words[:180]))
        if language == "en" and confidence >= 0.995:
            count += 1
    return count


SPANISH_PROSE_MARKERS = frozenset({
    "con", "cuando", "cuenta", "del", "desde", "el", "esta", "estas", "hace",
    "las", "los", "más", "pero", "puede", "pueden", "que", "también", "una", "unos",
})


def spanish_blocks(text, *, include_mixed_sentences=False):
    def classify(words, minimum_length, minimum_confidence):
        if len(words) < minimum_length or len(SPANISH_PROSE_MARKERS.intersection(words)) < 3:
            return False
        language, confidence = language_identifier().classify(" ".join(words[:180]))
        return language == "es" and confidence >= minimum_confidence

    suspected = set()
    for segment in prose_text_segments(text, include_quotes=False):
        words = tuple(re.findall(r"[^\W\d_]+", segment.lower()))
        if len(SPANISH_PROSE_MARKERS.intersection(words)) < 3:
            continue
        if classify(words, 20, 0.995):
            suspected.add(words[:180])
        elif include_mixed_sentences and len(words) >= 30:
            for sentence in re.split(r"(?<=[.!?])\s+", segment):
                if classify(re.findall(r"[^\W\d_]+", sentence.lower()), 30, 0.98):
                    suspected.add(words[:180])
                    break
    return suspected


def suspected_spanish_blocks(text, branch, *, include_mixed_sentences=False):
    """Count distinct Spanish prose blocks in a non-Spanish edition."""
    if branch not in LANGUAGE_CODES or branch == "es":
        return 0
    return len(spanish_blocks(text, include_mixed_sentences=include_mixed_sentences))


def introduces_spanish_prose(source, localized, branch):
    """Detect Spanish paragraphs added during translation into another language."""
    if branch not in LANGUAGE_CODES or branch == "es":
        return False
    localized_blocks = spanish_blocks(localized)
    if not localized_blocks:
        return False
    return bool(localized_blocks - spanish_blocks(source))


def unexpected_reader_script(source, localized, branch):
    """Reject new Georgian/Armenian prose, never source examples or code.

    Neither script belongs to a configured edition. Short foreign headings
    evade statistical paragraph checks, so inspect reader-visible words.
    Require a phrase rather than one foreign product/person name.
    """
    if branch not in LANGUAGE_CODES:
        return False
    words = re.compile(r"[ა-ჿԱ-Ֆա-և]+")
    known = set(words.findall(source))
    for block in prose_text_segments(localized, include_quotes=False):
        introduced = [word for word in words.findall(block) if word not in known]
        if len(introduced) >= 2 and sum(map(len, introduced)) >= 12:
            return True
    return False


def foreign_prose_blocks(text, branch):
    """Return the prose blocks written in a language other than the edition's or English.

    A model sometimes answers one block in another language: an Italian page
    got a Finnish paragraph, and German pages got French ones. The page-wide
    language check cannot see one such block, so each long block is checked
    on its own. English is left to the untranslated-prose checks.
    """
    acceptable = {branch, "en", "zxx"} | ({"hr", "bs"} if branch == "sr" else set())
    blocks = set()
    for segment in prose_text_segments(text, include_quotes=False):
        words = tuple(re.findall(r"[^\W\d_]+", segment.lower()))
        if len(words) < 20:
            continue
        language, confidence = language_identifier().classify(" ".join(words[:180]))
        if language not in acceptable and confidence >= 0.995:
            blocks.add(words[:180])
    return blocks


def introduces_foreign_prose(source, localized, branch):
    """Detect prose blocks in a third language added during translation."""
    if branch not in LANGUAGE_CODES:
        return False
    localized_blocks = foreign_prose_blocks(localized, branch)
    return bool(localized_blocks and localized_blocks - foreign_prose_blocks(source, branch))


def prose_locations(text, flagged, *, include_headings=False, include_table_rows=False, include_html_labels=False):
    """Locate flagged reader prose without returning its contents."""
    ranges = set()
    prose_parents = {"paragraph_open", "th_open", "td_open"}
    if include_headings:
        prose_parents.add("heading_open")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if include_table_rows else None
    quotes = 0
    previous = None
    for token in parsed_markdown(text).tokens:
        if token.type == "blockquote_open":
            quotes += 1
        elif token.type == "blockquote_close":
            quotes -= 1
        elif (not quotes and token.type == "inline" and token.map
              and previous in prose_parents
              and flagged(token.content)):
            start, end = token.map
            ranges.add((start + 1, end))
        elif lines is not None and not quotes and token.type == "tr_open" and token.map:
            start, end = token.map
            if flagged("\n".join(lines[start:end])):
                ranges.add((start + 1, end))
        elif (include_html_labels and not quotes and token.type == "html_block" and token.map
              and HTML_TEXT_LABEL_OPEN.search(token.content) and flagged(token.content)):
            html = ChapterHTML()
            html.feed(token.content)
            html.close()
            if any(flagged(label) for key, labels in html.reader_labels.items()
                   if key[2] in HTML_TEXT_LABEL_TAGS for label in labels):
                start, end = token.map
                ranges.add((start + 1, end))
        previous = token.type
    return [{"line": start, "end_line": end} for start, end in sorted(ranges)]


def spanish_prose_locations(text, branch):
    return prose_locations(text, lambda prose: suspected_spanish_blocks(prose, branch, include_mixed_sentences=True))


def copied_english_prose_locations(source, localized):
    """Locate copied English in visible Markdown prose and HTML disclosure or caption labels."""
    def sentences(text):
        return set(english_sentences(reader_text(text, include_quotes=False))) | set(
            english_sentences(soft_wrapped_prose(text)),
        )

    # Intersect whole-page reader text first so a standalone citation cannot
    # become a match when its paragraph is examined without its bibliography.
    copied_blocks = set(english_segments(source)).intersection(prose_segments(localized, include_quotes=False))
    copied_sentences = sentences(source) & sentences(localized)

    def matches(block):
        return not (copied_blocks.isdisjoint(prose_segments(block, include_quotes=False))
                    and copied_sentences.isdisjoint(sentences(block)))

    # A match can contain several cells and only occur in the complete Markdown row.
    locations = (prose_locations(localized, matches, include_headings=True, include_table_rows=True, include_html_labels=True)
                 if copied_blocks or copied_sentences else [])
    copied_callouts = set(english_sentences(authored_callout_text(source))) & set(
        english_sentences(authored_callout_text(localized)),
    )
    if not copied_callouts:
        return locations
    ranges = {(item["line"], item["end_line"]) for item in locations}
    for lines, block in authored_callout_blocks(localized):
        if lines and not copied_callouts.isdisjoint(english_sentences(reader_text(block, include_quotes=False))):
            start, end = lines
            ranges.add((start + 1, end))
    return [{"line": start, "end_line": end} for start, end in sorted(ranges)]


# Copied English fragments
#
# A model sometimes leaves part of a sentence in English inside a translated
# paragraph, for example "サービス名に対する bootstrap **lookup for the service**
# を実行します" or "The Airgeddon equivalents are the interactive ... entries in
# its WPS 菜单；...". The sentence checks above compare whole English sentences,
# so a copied clause next to translated words is not found.
#
# This check compares runs of English words instead. A run is a sequence of
# ASCII words separated only by spaces, emphasis, brackets, commas, hyphens or
# slashes, so translated words, code and sentence punctuation end it.
# A localized run is copied when it repeats a run from the English source
# prose and that shared part reads as English prose: it contains English
# function words ("the", "for", "are") and lower-case English words. Product
# names and titles ("Microsoft Defender for Cloud", "Bring Your Own Key") are
# written in Title Case and identifiers (iCloud, WPS, bootstrap_lookup) are not
# plain lower-case words, so neither counts as prose.
#
# Some English text is kept on purpose, so it is not checked:
# - link text, which is usually the title of a cited article or a page;
# - quoted text in any common quote style ("", “”, „“, «», 「」, 『』);
# - bold or italic text that starts with a capital letter, which is a name,
#   a UI setting or a cited title ("**Stop sharing after files have been
#   sent** enabled", "*The Worm Is in the Root* study"). It is still checked
#   when it reads as a clause (a comma or semicolon inside, sentence
#   punctuation at its end, or a last word such as "is" that leaves it open)
#   or when it is a bold paragraph on its own, which is a heading;
# - a label at the start of a block followed by a colon and more text,
#   such as "Restrict users from recovering BitLocker keys: ...".
# - bold or italic text that the English source marks as a UI label: it
#   starts with a lower-case letter, but the source puts a UI element word
#   right after it ("the **pointer must end with specific offsets** filter").
#   Only that place in the source is exempt, and in a translation only bold
#   or italic text whose words are exactly that label, so the same words used
#   as prose are still checked. A verb before the text ("click
#   **...**") is not enough, because a whole copied clause can follow it.
# Other bold or italic text that starts with a lower-case letter is
# emphasized prose, so it is still checked, as in "bootstrap **lookup for the
# service**" or "the **attributes that each user can have and modify** (like
# email)".
#
# A capitalized first word of a sentence counts as a prose word when a
# lower-case function word follows it ("Repeat with Contacts Only and ...").
#
# Languages written in another script rarely contain English words by chance,
# so four words with two function words are enough. Latin-script languages
# share some short words with English ("is", "was", "die"), so they need six
# words with three function words, except in a heading or table cell that is
# only copied English, where the shorter limit applies.
FRAGMENT_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:['’.-][A-Za-z0-9]+)*")
FRAGMENT_EMPHASIS_OPEN = "\1"
FRAGMENT_EMPHASIS_CLOSE = "\2"
FRAGMENT_GAP = re.compile(r"[ \t\r\n*_()\[\],/\1\2-]*")
FRAGMENT_QUOTED = re.compile(r"\"[^\"\n]*\"|“[^”\n]*”|„[^“”\n]*[“”]|«[^»\n]*»|‹[^›\n]*›|「[^」\n]*」|『[^』\n]*』")
FRAGMENT_DIRECTIVE = re.compile(r"\{\{#(?P<d>ref|file)\}\}.*?\{\{#end(?P=d)\}\}|\{\{#[^{}]*\}\}|\[![A-Za-z]+\]", re.S)
FRAGMENT_LABEL_END = re.compile(r"[ \t*_\2]*[:：][^\0]*?\w")
FRAGMENT_BREAK = "\0"
FRAGMENT_SENTENCE_LEAD = " \t\r\n*_([\1\2"
FRAGMENT_SENTENCE_END = ".!?:;。！？：；"
FRAGMENT_EMPHASIS = frozenset({"strong_open", "strong_close", "em_open", "em_close", "s_open", "s_close"})
# UI element words that, right after bold or italic text, show it is the element's name.
UI_LABEL_AFTER = frozenset({"filter", "option", "options", "button", "setting", "settings", "menu", "tab",
                            "checkbox", "check-box", "box", "field", "toggle", "switch", "entry", "dialog", "pane",
                            "panel", "column", "window", "item", "command", "action", "link"})
# A name or title does not end with one of these words; a cut-off clause does.
CLAUSE_OPEN_END = ENGLISH_FUNCTION_WORDS | {"a", "an", "and", "of", "that", "to"}
NON_LATIN_BRANCHES = frozenset({"el", "hi", "ja", "ko", "uk", "zh"})
MAXIMUM_FRAGMENT_WORDS = 16


class FragmentWord(NamedTuple):
    lower: str
    original: str
    sentence_start: bool


def fragment_runs(content):
    """Split one block of reader text into runs of FragmentWord."""
    content = FRAGMENT_DIRECTIVE.sub(FRAGMENT_BREAK, content)
    content = FRAGMENT_QUOTED.sub(FRAGMENT_BREAK, content)
    runs, current, previous_end, first_run_end = [], [], 0, None
    for word in FRAGMENT_WORD.finditer(content):
        gap = content[previous_end:word.start()]
        if current and not FRAGMENT_GAP.fullmatch(gap):
            runs.append(tuple(current))
            current = []
        before = word.start()
        while before and content[before - 1] in FRAGMENT_SENTENCE_LEAD:
            before -= 1
        current.append(FragmentWord(word[0].casefold(), word[0],
                                    not before or content[before - 1] in FRAGMENT_SENTENCE_END))
        if not runs:
            first_run_end = word.end()
        previous_end = word.end()
    if current:
        runs.append(tuple(current))
    # Drop a label that starts the block and is followed by a colon and more text.
    first_word = FRAGMENT_WORD.search(content)
    if (runs and FRAGMENT_GAP.fullmatch(content, 0, first_word.start())
            and FRAGMENT_LABEL_END.match(content, first_run_end)):
        runs = runs[1:]
    return runs


def emphasized_name(children, index):
    """Return True when the emphasis opened at children[index] is a name, a UI setting or a title.

    It must start with a capital letter and must not read as a clause: a
    comma or semicolon inside it, sentence punctuation at its end, or a last
    word that leaves the clause open ("**The original post is** [link]") show
    that it is a copied sentence written in bold, as in "**Without this
    permission, IAM policies ... are ineffective**". A bold paragraph on its
    own is a heading, which is checked like other headings; see
    inline_fragment_text.
    """
    capital = False
    for child in children[index + 1:]:
        if child.type == "text":
            letters = re.search(r"[^\W\d_]", child.content)
            if letters:
                capital = letters[0].isupper()
                break
        elif child.type not in FRAGMENT_EMPHASIS:
            return False
    close = emphasis_close(children, index)
    if not capital or close is None:
        return capital
    text = "".join(child.content for child in children[index + 1:close] if child.type == "text").strip()
    words = FRAGMENT_WORD.findall(text)
    return not (re.search(r"[,;，；]", text) or text.endswith((".", "!", "?", ":", "。"))
                or (words and words[-1].casefold() in CLAUSE_OPEN_END))


def emphasis_close(children, index):
    """Return the index of the token that closes the emphasis opened at children[index], or None."""
    depth = 0
    for position in range(index, len(children)):
        kind = children[position].type
        if kind in FRAGMENT_EMPHASIS:
            depth += 1 if kind.endswith("_open") else -1
            if not depth:
                return position
    return None


def emphasis_words(children, index, close):
    text = "".join(child.content for child in children[index + 1:close] if child.type == "text")
    return tuple(word.casefold() for word in FRAGMENT_WORD.findall(text))


def emphasized_ui_label(children, index):
    """Return True when the emphasis opened at children[index] is followed by a UI element word.

    For example "the **pointer must end with specific offsets** filter".
    """
    close = emphasis_close(children, index)
    if close is None or close + 1 >= len(children) or children[close + 1].type != "text":
        return False
    next_word = re.match(r"\s+([A-Za-z-]+)", children[close + 1].content)
    return bool(next_word) and next_word[1].casefold() in UI_LABEL_AFTER


def source_ui_labels(source):
    """Return the words of each emphasized UI label in the English source."""
    labels = set()
    for token in parsed_markdown(source).tokens:
        children = token.children or []
        for index, child in enumerate(children):
            if (child.type in FRAGMENT_EMPHASIS and child.type.endswith("_open")
                    and not emphasized_name(children, index) and emphasized_ui_label(children, index)):
                words = emphasis_words(children, index, emphasis_close(children, index))
                if words:
                    labels.add(words)
    return labels


def whole_emphasis(children):
    """Return True when emphasis wraps all of an inline token's text."""
    children = [child for child in children if not (child.type == "text" and not child.content.strip())]
    return (len(children) > 2 and children[0].type in FRAGMENT_EMPHASIS
            and emphasis_close(children, 0) == len(children) - 1)


def inline_fragment_text(token, ui_labels=False, known_labels=frozenset(), heading=False):
    """Join an inline token's visible text.

    Code, images, raw HTML, link text and emphasized names become a break.
    UI labels become a break too: with ui_labels, every emphasized UI label
    in the English source; with known_labels, an emphasized span in a
    translation whose words are exactly one of those source labels. Other
    emphasis is kept as markers, so a label that closes before a colon is
    still found. With heading, the paragraph is a bold or italic line on its
    own ("**Run an inline query through API 4.0**"), which is a heading and
    not a name, so its emphasis is not left out as a name.
    """
    children = token.children or []
    heading = heading and whole_emphasis(children)
    parts, in_link, name_depth, depth = [], 0, None, 0
    for index, child in enumerate(children):
        if child.type == "link_open":
            in_link += 1
            parts.append(FRAGMENT_BREAK)
        elif child.type == "link_close":
            in_link = max(0, in_link - 1)
            parts.append(FRAGMENT_BREAK)
        elif child.type in FRAGMENT_EMPHASIS:
            if child.type.endswith("_open"):
                depth += 1
                close = emphasis_close(children, index)
                if name_depth is None and (
                        (emphasized_name(children, index) and not heading)
                        or (ui_labels and emphasized_ui_label(children, index))
                        or (close is not None and emphasis_words(children, index, close) in known_labels)):
                    name_depth = depth
                    parts.append(FRAGMENT_BREAK)
                parts.append(FRAGMENT_EMPHASIS_OPEN)
            else:
                parts.append(FRAGMENT_EMPHASIS_CLOSE)
                if name_depth == depth:
                    name_depth = None
                    parts.append(FRAGMENT_BREAK)
                depth = max(0, depth - 1)
        elif in_link or name_depth is not None:
            continue
        elif child.type == "text":
            parts.append(child.content)
        elif child.type == "softbreak":
            parts.append(" ")
        else:
            parts.append(FRAGMENT_BREAK)
    return "".join(parts)


def fragment_blocks(text, ui_labels=False, known_labels=frozenset()):
    """Yield (line range, runs, short block) for reader prose, including callouts but not quotations.

    A short block is a heading or table cell. ui_labels leaves out
    emphasized UI labels, which only the English source can mark;
    known_labels leaves out a translation's emphasized copy of such a label.
    """
    tokens = parsed_markdown(text).tokens
    prose_parents = {"paragraph_open", "heading_open", "th_open", "td_open"}
    scopes = []
    for index, token in enumerate(tokens):
        if token.type == "blockquote_open":
            scopes.append(bool(callout_start(tokens, index)))
        elif token.type == "blockquote_close":
            scopes.pop()
        elif (token.type == "inline" and token.map and index and tokens[index - 1].type in prose_parents
              and all(scopes)):
            # A bold paragraph on its own, outside a list, is a heading.
            heading = tokens[index - 1].type == "paragraph_open" and (index < 2 or tokens[index - 2].type != "list_item_open")
            runs = fragment_runs(inline_fragment_text(token, ui_labels, known_labels, heading))
            if runs:
                yield token.map, runs, tokens[index - 1].type != "paragraph_open"


def fragment_content_words(words):
    """Return (lower-case content words, capitalized sentence-start words) in a run.

    Content words are English words that are not function words. A capitalized
    first word of a sentence ("Repeat with ...") is returned apart when a
    lower-case function word follows it: the capital may come from the
    sentence, but it may also start a name ("Pass the Hash").
    """
    lower, sentence_start = [], []
    for position, word in enumerate(words):
        if word.lower in ENGLISH_FUNCTION_WORDS or not word.original.isalpha() or len(word.original) < 2:
            continue
        following = words[position + 1] if position + 1 < len(words) else None
        if word.original.islower():
            lower.append(word.original)
        elif (word.sentence_start and word.original[1:].islower() and following
              and following.original.islower() and following.lower in ENGLISH_FUNCTION_WORDS):
            sentence_start.append(word.original)
    return lower, sentence_start


def english_fragment(words, language, whole_short_block=False):
    """Return True when a shared run of FragmentWord reads as English prose.

    A heading or table cell made only of copied English uses the shorter
    limits in every edition, because untranslated headings and table headers
    are often short ("How the link is established"). When the only prose word
    is a capitalized sentence start, one more function word is needed, so
    "Repeat with Contacts Only and ..." counts and "Pass the Hash with
    Mimikatz" does not.
    """
    function_words = {word.lower for word in words if word.lower in ENGLISH_FUNCTION_WORDS}
    lower, sentence_start = fragment_content_words(words)
    if language in NON_LATIN_BRANCHES or whole_short_block:
        minimum_words, minimum_function_words, minimum_content_words = 4, 2, 1
    else:
        minimum_words, minimum_function_words, minimum_content_words = 6, 3, 2
    if len(lower) < minimum_content_words:
        minimum_function_words += 1
    return (len(words) >= minimum_words and len(function_words) >= minimum_function_words
            and len(lower) + len(sentence_start) >= minimum_content_words)


def source_fragment_windows(source):
    """Return the English word windows a translation must not copy.

    UI labels in the source are left out where they are used as labels; the
    same words used as prose elsewhere on the page still count.
    """
    windows = set()
    for _, runs, _ in fragment_blocks(source, ui_labels=True):
        for run in runs:
            words = tuple(word.lower for word in run)
            for start in range(len(words)):
                for end in range(start + 4, min(len(words), start + MAXIMUM_FRAGMENT_WORDS) + 1):
                    windows.add(words[start:end])
    return windows


def copied_fragments_in_runs(runs, windows, language, short_block=False):
    fragments = []
    for run in runs:
        words = tuple(word.lower for word in run)
        start = 0
        while start < len(run):
            for end in range(min(len(run), start + MAXIMUM_FRAGMENT_WORDS), start + 3, -1):
                whole = short_block and len(runs) == 1 and start == 0 and end == len(run)
                if words[start:end] in windows and english_fragment(run[start:end], language, whole):
                    fragments.append(" ".join(word.original for word in run[start:end]))
                    start = end - 1
                    break
            start += 1
    return fragments


def copied_english_fragments(source, localized, language):
    """Return English source fragments that a translation kept inside its reader prose."""
    if language not in LANGUAGE_CODES:
        return []
    windows = source_fragment_windows(source)
    if not windows:
        return []
    labels = source_ui_labels(source)
    return [fragment for _, runs, short_block in fragment_blocks(localized, known_labels=labels)
            for fragment in copied_fragments_in_runs(runs, windows, language, short_block)]


def copied_english_fragment_locations(source, localized, language):
    """Locate reader prose blocks that keep a copied English fragment, without their contents."""
    if language not in LANGUAGE_CODES:
        return []
    windows = source_fragment_windows(source)
    if not windows:
        return []
    labels = source_ui_labels(source)
    return [{"line": start + 1, "end_line": end}
            for (start, end), runs, short_block in fragment_blocks(localized, known_labels=labels)
            if copied_fragments_in_runs(runs, windows, language, short_block)]


def english_callout(block):
    """Return True when a callout paragraph is English prose.

    An older translation can keep a NOTE or CAUTION block in English. When the
    English page later changes its wording, the old text no longer matches the
    source, so the copy checks cannot find it. A callout is the author's own
    text, not a quotation, so it should always be translated. Quoted strings
    are removed, and short labels such as "iCloud Keychain" are too short to count.
    """
    prose = FRAGMENT_QUOTED.sub(" ", reader_text(block, include_quotes=False))
    words = re.findall(r"[^\W\d_]+", prose.casefold())
    if len(words) < 12 or len(ENGLISH_FUNCTION_WORDS.intersection(words)) < 3:
        return False
    letters = "".join(words)
    if sum(not character.isascii() for character in letters) > 0.05 * len(letters):
        return False
    language, confidence = language_identifier().classify(" ".join(words))
    return language == "en" and confidence >= 0.99


def english_callout_locations(localized, language):
    """Locate callout paragraphs left in English in a non-English edition."""
    if language not in LANGUAGE_CODES:
        return []
    ranges = set()
    for lines, block in authored_callout_blocks(localized):
        if lines and english_callout(block):
            start, end = lines
            ranges.add((start + 1, end))
    return [{"line": start, "end_line": end} for start, end in sorted(ranges)]


def mixed_english_prose(source, localized, language):
    """Detect copied English fragments or English callouts in translated prose."""
    return bool(copied_english_fragments(source, localized, language) or english_callout_locations(localized, language))


def mixed_english_prose_locations(source, localized, language):
    """Locate both kinds of mixed English prose, merging ranges that overlap."""
    ranges = sorted({(item["line"], item["end_line"])
                     for item in (*copied_english_fragment_locations(source, localized, language),
                                  *english_callout_locations(localized, language))})
    merged = []
    for start, end in ranges:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return [{"line": start, "end_line": end} for start, end in merged]


# Words in a script that a branch does not write. A run must be long enough to
# be a word, so one Greek letter used as a symbol (λ, μ) is not counted. Each
# script lists the branches that write it; Korean may use Han characters.
FOREIGN_SCRIPT_WORDS = (
    ("Cyrillic", re.compile(r"[\u0400-\u052f]{7,}"), frozenset({"uk", "sr"})),
    ("Greek", re.compile(r"[\u0370-\u03ff\u1f00-\u1fff]{7,}"), frozenset({"el"})),
    ("Devanagari", re.compile(r"[\u0900-\u097f]{5,}"), frozenset({"hi"})),
    ("Hangul", re.compile(r"[\uac00-\ud7af]{3,}"), frozenset({"ko"})),
    ("Japanese kana", re.compile(r"[\u3040-\u30ff]{3,}"), frozenset({"ja"})),
    ("Han", re.compile(r"[\u3400-\u9fff]{3,}"), frozenset({"ja", "ko", "zh"})),
    ("Arabic", re.compile(r"[\u0600-\u06ff]{5,}"), frozenset()),
    ("Hebrew", re.compile(r"[\u0590-\u05ff]{5,}"), frozenset()),
    ("Thai", re.compile(r"[\u0e00-\u0e7f]{5,}"), frozenset()),
)
CYRILLIC_BRANCHES = FOREIGN_SCRIPT_WORDS[0][2]
# The letters each Cyrillic edition writes. Serbian has no я, ю, ь, й, ы, э,
# ъ, щ or ё, and Ukrainian has no ы, э, ъ or ё, so a word that uses one of
# them is Russian, Bulgarian or another language, even in a leaf too short
# for language identification.
CYRILLIC_ALPHABETS = {
    "sr": frozenset("абвгдђежзијклљмнњопрстћуфхцчџш"),
    "uk": frozenset("абвгґдеєжзиіїйклмнопрстуфхцчшщьюя"),
}
CYRILLIC_ALPHABET_WORD = re.compile(r"[\u0400-\u052f]{4,}")


def foreign_script_words(text, branch, known=frozenset()):
    """Return words in scripts that the branch does not write and the source does not contain."""
    if branch not in LANGUAGE_CODES:
        return set()
    words = set()
    for _name, pattern, branches in FOREIGN_SCRIPT_WORDS:
        if branch not in branches:
            words.update(word for word in pattern.findall(text.casefold()) if word not in known)
    if alphabet := CYRILLIC_ALPHABETS.get(branch):
        words.update(word for word in CYRILLIC_ALPHABET_WORD.findall(text.casefold())
                     if word not in known and not alphabet.issuperset(word))
    return words


# Simplified Chinese characters (and Chinese function characters) that Japanese
# does not write. Japanese prose almost always contains kana, and modern Korean
# prose contains Hangul, so Han text without them is a Chinese answer.
CHINESE_ONLY_HAN = re.compile(r"[这们说为时对从该请吗么个认设让应进过还开关发现实务权访问储户证书钥览创删读录项详则规类络错误给见默响将的]")
HAN_CHARACTER = re.compile(r"[\u3400-\u9fff]")
KANA_CHARACTER = re.compile(r"[\u3040-\u30ff]")
HANGUL_CHARACTER = re.compile(r"[\uac00-\ud7af]")


def chinese_han_text(text, branch, source=""):
    """Han text without kana (ja) or Hangul (ko) that the source does not contain.

    Han characters are native in Japanese and Korean, so a per-word script check
    cannot see a Chinese paragraph there. Japanese text also needs two
    simplified or Chinese function characters, so a kanji-only heading such
    as "権限昇格手法" stays valid.
    """
    if branch not in {"ja", "ko"} or HAN_CHARACTER.search(source):
        return False
    han = len(HAN_CHARACTER.findall(text))
    if branch == "ja":
        return han >= 6 and not KANA_CHARACTER.search(text) and len(CHINESE_ONLY_HAN.findall(text)) >= 2
    return han >= 8 and not HANGUL_CHARACTER.search(text)


def source_script_words(source):
    """All foreign-script words of the English source, so names and quotations it cites stay allowed."""
    return frozenset(word for pattern in (*(item[1] for item in FOREIGN_SCRIPT_WORDS), CYRILLIC_ALPHABET_WORD)
                     for word in pattern.findall(source.casefold()))


def cyrillic_prose_locations(source, text, branch):
    """Flag reader prose written in a script that the branch does not use.

    The model sometimes answers an Italian or Polish request in Ukrainian or
    Russian, or adds Chinese to a Korean page. A few such paragraphs are too
    short for language identification on the whole page, so any word in a
    foreign script that the English source does not contain marks its block.
    Code, quotations and identifiers the source already uses are not counted.
    In an East Asian translation a Cyrillic block must also contain East Asian
    text, so a block made only of a copied source name is not counted twice.
    (The name is kept because reports and audits group results under it.)
    """
    known = source_script_words(source)
    source_han = "".join(HAN_CHARACTER.findall(source))
    if not foreign_script_words(text, branch, known) and not (branch in {"ja", "ko"} and not source_han):
        return []
    east_asian = branch in {"ja", "ko", "zh"}

    def unfamiliar_word(block):
        prose = reader_text(block, include_quotes=False)
        words = foreign_script_words(prose, branch, known)
        if east_asian and len(CJK_TEXT.findall(prose)) < 8:
            words = {word for word in words if not CYRILLIC_WORD.fullmatch(word)}
        return bool(words) or chinese_han_text(prose, branch, source_han)

    return prose_locations(text, unfamiliar_word, include_headings=True, include_table_rows=True, include_html_labels=True)


TRANSLATION_REQUESTS = frozenset(phrase.casefold() for phrase in (
    "Please provide the Markdown content to translate",
    "Please provide the English Markdown content to translate",
    "Δεν παρασχέθηκε κείμενο προς μετάφραση",
    "Veuillez fournir le contenu du fichier à traduire",
    "कृपया अनुवाद के लिए मूल अंग्रेज़ी सामग्री साझा करें",
    "翻訳する本文がありません",
    "번역할 원문이 제공되지 않았습니다. Markdown 내용을 붙여 넣거나 스크린샷을 업로드해 주세요",
    "Brak treści do przetłumaczenia",
    "Nenhum conteúdo em inglês foi fornecido para tradução",
    "Pošaljite sadržaj fajla za prevođenje",
    "Tafadhali tuma maudhui ya faili ili niyatafsiri",
    "Çevrilecek İngilizce metni paylaşın",
    "Немає тексту для перекладу",
    "未提供待翻译的英文内容",
    # Standalone replies observed where the source had a short screenshot heading.
    "Please provide the screenshot or source text to translate",
    "Laai asseblief die screenshot op of verskaf die teks wat vertaal moet word",
    "Bitte lade den Screenshot hoch oder füge den Markdown-Inhalt hier ein, damit ich ihn übersetzen kann",
    "Δεν παρέχεται εικόνα ή κείμενο προς μετάφραση",
    "No se ha adjuntado ningún contenido ni imagen para traducir",
    "कृपया अनुवाद के लिए screenshot अपलोड करें या उसका टेक्स्ट साझा करें",
    "Non è stata fornita alcuna immagine o testo da tradurre",
    "翻訳するテキストまたはスクリーンショットが提供されていません。翻訳対象の内容を送ってください",
    "Nie otrzymałem obrazu ani tekstu do przetłumaczenia. Prześlij screenshot lub wklej treść Markdown",
    "Não foi possível acessar o conteúdo da captura de tela",
    "Nije dostavljen sadržaj za prevođenje. Molimo pošaljite tekst ili sliku",
    "Lütfen çevrilecek içeriğin ekran görüntüsünü veya metnini paylaşın",
    "Будь ласка, надішліть зображення або текст, який потрібно перекласти",
    "请上传截图或粘贴需要翻译的 Markdown 内容",
))


def translation_request_locations(source, text):
    """Locate standalone model requests for source text found in older editions."""
    compact = " ".join(text.casefold().split())
    if not any(phrase in compact for phrase in TRANSLATION_REQUESTS) and "tafadhali tuma maudhui ya faili" not in compact:
        return []

    def normalized(prose):
        return " ".join(reader_text(prose).casefold().split()).strip(" *_。।.!?")

    candidate = normalized(text)
    matches = {phrase for phrase in TRANSLATION_REQUESTS if phrase in candidate}
    if not matches:
        return []
    original = normalized(source)
    return prose_locations(text, lambda block: (phrase := normalized(block)) in matches and phrase not in original)


def wrong_language(text, branch):
    """Flag consistent, high-confidence evidence of a different language."""
    if branch not in LANGUAGE_CODES:
        return False
    if not expected_script(text, branch):
        return True
    sample = " ".join(
        " ".join(words) for words in prose_segments(text)
        if len(words) >= 8 or any(len(word) >= 20 and not word.isascii() for word in words)
    )
    if len(sample) < 500:
        return False

    # Closely related Serbian/Bosnian/Croatian varieties are difficult to
    # distinguish from short stretches of Serbian in the Latin script.
    acceptable = {"sr", "hr", "bs"} if branch == "sr" else {branch}
    identifier = language_identifier()
    start, end = sample[:len(sample) // 2], sample[len(sample) // 2:]
    first, certainty = identifier.classify(start[:1600])
    if first in acceptable or certainty < 0.995 or first == "zxx":
        return False
    second, certainty = identifier.classify(end[-1600:])
    return second == first and certainty >= 0.995


SOURCE_ANCHOR_CLASS = "translation-source-anchor"


PAIRED_HTML_TAGS = frozenset({
    "a", "b", "blockquote", "code", "details", "div", "em", "figure", "figcaption",
    "i", "kbd", "pre", "s", "span", "strong", "sub", "summary", "sup",
})
HTML_TEXT_LABEL_TAGS = frozenset({"figcaption", "summary"})
HTML_TEXT_LABEL_OPEN = re.compile(r"<(?:figcaption|summary)\b", re.I)
HTML_CODE_TAGS = frozenset({"code", "pre"})
HTML_DISCLOSURE_TAGS = frozenset({"details", "summary"})
HTML_PROSE_TAGS = frozenset({"p", "li"})


class ChapterHTML(HTMLParser):
    def __init__(self, *, capture_code=False):
        super().__init__(convert_charrefs=True)
        self.targets = Counter()
        self.reader_labels = defaultdict(list)
        self.unmatched_closing = Counter()
        self.crossed_tags = Counter()
        self.tag_stack = []
        self.language = None
        self.text_labels = []
        self.code_tags = []
        self.code_text = []
        self.code_literals = Counter()
        self.capture_code = capture_code
        self.disclosures = []
        self.section = 0
        self.protected_positions = []
        self.prose_elements = []
        self.open_prose_elements = []

    def handle_starttag(self, tag, attrs):
        if tag in PAIRED_HTML_TAGS:
            self.tag_stack.append(tag)
        attributes = dict(attrs)
        if self.capture_code and tag in HTML_PROSE_TAGS and not self.code_tags:
            self.open_prose_elements.append((tag, len(self.prose_elements)))
            self.prose_elements.append((self.section, tag, False))
        if tag in HTML_DISCLOSURE_TAGS and not self.code_tags:
            options = ("open" in attributes, attributes.get("name") or "") if tag == "details" else ()
            self.disclosures.append((tag, options))
        if tag == "html" and self.language is None:
            self.language = attributes.get("lang", "")
        if tag in HTML_TEXT_LABEL_TAGS:
            self.text_labels.append((tag, attributes.get("id"), []))
        elif tag == "a" and attributes.get("href"):
            self.text_labels.append((tag, attributes["href"], []))
        if self.capture_code and tag in HTML_CODE_TAGS:
            self.code_tags.append(tag)
        generated_alias = tag == "span" and attributes.get("class") == SOURCE_ANCHOR_CLASS
        destination = attributes.get("src") or attributes.get("href")
        protected = []
        for name, value in attrs:
            if value and value.strip() and (name in {"title", "aria-label"} or (name == "alt" and tag == "img")):
                self.reader_labels[(tag, destination, name)].append(value)
            if generated_alias and name == "id":
                self.targets[(tag, "translation alias", value)] += 1
            elif value is not None and (name in {"href", "src", "id"} or (tag == "a" and name == "name")):
                self.targets[(tag, name, value)] += 1
                if self.capture_code:
                    protected.append((name, value))
        if protected:
            self.protected_positions.append((self.section, tag, tuple(sorted(protected))))

    def handle_data(self, data, *, literal_code=False):
        if self.open_prose_elements and not (literal_code or self.code_tags):
            _, index = self.open_prose_elements[-1]
            section, tag, populated = self.prose_elements[index]
            if not populated and any(character.isalpha() for character in data):
                self.prose_elements[index] = (section, tag, True)
        for tag, _, parts in self.text_labels:
            if tag != "a" or not (literal_code or self.code_tags):
                parts.append(data)
        if self.code_tags:
            self.code_text.append(data)

    def handle_endtag(self, tag):
        if self.open_prose_elements and self.open_prose_elements[-1][0] == tag and not self.code_tags:
            self.open_prose_elements.pop()
        if tag in HTML_DISCLOSURE_TAGS and not self.code_tags:
            self.disclosures.append((tag, None))
        if self.code_tags and self.code_tags[-1] == tag:
            self.code_tags.pop()
            if not self.code_tags:
                payload = "".join(self.code_text)
                self.code_literals[(tag, payload)] += 1
                self.protected_positions.append((self.section, tag, payload))
                self.code_text.clear()
        if self.text_labels and self.text_labels[-1][0] == tag:
            label_tag, destination, parts = self.text_labels.pop()
            label = "".join(parts).strip()
            attribute = "link_label" if label_tag == "a" else label_tag
            if label and (label_tag != "a" or not label.startswith(("http://", "https://"))):
                self.reader_labels[(label_tag, destination, attribute)].append(label)
        if tag not in PAIRED_HTML_TAGS:
            return
        if self.tag_stack and self.tag_stack[-1] == tag:
            self.tag_stack.pop()
            return
        try:
            index = len(self.tag_stack) - self.tag_stack[::-1].index(tag) - 1
        except ValueError:
            self.unmatched_closing[tag] += 1
            return
        self.crossed_tags[(tag, tuple(self.tag_stack[index + 1:]))] += 1
        del self.tag_stack[index]


MARKDOWN = (MarkdownIt("commonmark").enable(["table", "strikethrough"])
            .use(footnote_plugin, inline=False, move_to_end=False))

# mdurl exposes its URL caches while populating them. Initialize both on import
# before translator workers can normalize Markdown links or autolink labels.
MARKDOWN.normalizeLink("")
MARKDOWN.normalizeLinkText("")


class ParsedMarkdown(NamedTuple):
    tokens: tuple[Token, ...]
    references: tuple[dict, ...]


@lru_cache(maxsize=32)
def parsed_markdown(text):
    """Reuse a read-only parse across the checks on the current chapter."""
    env = {}
    tokens = tuple(MARKDOWN.parse(text, env))
    return ParsedMarkdown(tokens, tuple(env.get("references", {}).values()))


NONBREAKING_HEADING_DELIMITER = re.compile(r"^[ \t]{0,3}#{1,6}[\u00a0\u2007\u202f](?=[^\S\r\n]*\S)")


def malformed_heading_lines(text):
    """Return the line numbers of heading markers parsed as ordinary paragraph text."""
    tokens = parsed_markdown(text).tokens
    return [
        token.map[0] + 1 for previous, token in zip(tokens, tokens[1:])
        if previous.type == "paragraph_open" and token.map
        and NONBREAKING_HEADING_DELIMITER.match(token.content)
    ]


HEADING_ATTRIBUTES = re.compile(r"(?:^|\s+)\{([^{}]+)\}\s*$")
TASK_LIST_MARKER = re.compile(r"^\[([ xX])\](?:\s|$)")
CALLOUT_MARKER = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*(?:\n|$)", re.I)
TAB_DIRECTIVE_LINE = re.compile(
    r"^[ \t]*(\{\{#(tabs?|endtabs?)(?:[ \t]+[^{}\r\n]*)?\}\})[ \t]*$", re.M,
)


def malformed_tab_directive(text):
    """Find an unmatched mdBook tab boundary in reader prose."""
    if "{{#tab" not in text and "{{#endtab" not in text:
        return None

    stack = []
    for token in parsed_markdown(text).tokens:
        if token.type != "inline" or not token.map:
            continue
        for match in TAB_DIRECTIVE_LINE.finditer(token.content):
            kind = match[2]
            line = token.map[0] + token.content.count("\n", 0, match.start()) + 1
            if kind == "tabs" or (kind == "tab" and stack and stack[-1][0] == "endtabs"):
                stack.append(("end" + kind, line))
            elif stack and kind == stack[-1][0]:
                stack.pop()
            elif stack:
                expected, opening = stack[-1]
                return f"line {line}: missing {{{{#{expected}}}}} for the directive on line {opening}"
            else:
                return f"line {line}: {{{{#{kind}}}}} outside a tab group"
    if stack:
        expected, opening = stack[-1]
        return f"line {opening}: missing {{{{#{expected}}}}}"
    return None


NESTED_BLOCK_TYPES = frozenset({
    "blockquote_open", "blockquote_close", "bullet_list_open", "bullet_list_close",
    "ordered_list_open", "ordered_list_close", "list_item_open", "list_item_close",
    "table_open", "table_close", "thead_open", "thead_close", "tbody_open", "tbody_close",
    "tr_open", "tr_close", "th_open", "td_open", "hr",
})
FENCE_CONTAINER_TYPES = frozenset({"blockquote", "bullet_list", "ordered_list", "list_item"})
CHANGED_RENDERED_FENCES = "changed rendered Markdown code fences"
VISIBLE_BOLD_DELIMITERS = "introduced visible Markdown bold markers"
CHANGED_LINK_TARGETS = "changed link, image, or HTML anchor targets"
CHANGED_NESTED_MARKDOWN = "changed Markdown lists, block quotes, tables, or thematic breaks"
CHANGED_INLINE_CODE = "changed inline or indented code"
CHANGED_INLINE_FORMATTING = "changed Markdown emphasis, strikethrough, or hard line breaks"
MOVED_RENDERED_FENCES = "moved rendered Markdown code fences"
CHANGED_HTML_CODE = "changed HTML code"
MOVED_HTML_CONTENT = "moved HTML links, images, anchors, or code"
INLINE_FORMAT_TYPES = frozenset({"em_open", "strong_open", "s_open", "hardbreak"})
LOCALIZED_HEADING_LABELS = frozenset({
    "additional resources", "basic information", "examples", "further reading", "overview",
    "assumptions and limitations", "unsupervised learning", "unsupervised learning algorithms",
    "related reading", "related resources", "resources", "see also", "useful links",
    "background", "conclusion", "introduction", "limitations", "summary", "protocols", "setter getter",
    "disclaimer", "getting started", "github stats", "hacktricks friends", "hacktricks partners",
    "how to contribute", "license", "license disclaimer", "prerequisites", "requirements", "troubleshooting",
    "classification head", "code example", "code representation", "entry length", "key components",
    "key concepts", "mathematical definition", "parameters to tune",
    "activation functions", "cnn code example", "cnn code training example", "example defining a cnn",
    "neural networks", "transformer architecture",
    "generate text functions", "loss functions", "pre train example", "text evaluation", "text generation", "training functions",
    "naxusai autonomous offensive security", "modern security ai application security training platform",
    "ksec academy in depth mobile ai security courses", "beaki food that fits you",
})
SHARED_HEADING_LABELS = {"fr": {"conclusion", "introduction", "limitations"}}
SPANISH_SECTION_LABELS = {
    "basic information": ("información básica", {"es"}),
    "enumerate resources": ("enumerar recursos", {"es", "pt"}),
    "security perspective": ("perspectiva de seguridad", {"es"}),
}
WELCOME_LINK_LABELS = {
    "https://github.com/HackTricks-wiki/hacktricks": {
        "hacktricks repository", "hacktricks-wiki/hacktricks — github repository",
    },
    "https://github.com/HackTricks-wiki/hacktricks-cloud": {
        "hacktricks cloud repository", "hacktricks-wiki/hacktricks-cloud — github repository",
    },
    "https://github.com/HackTricks-wiki/hacktricks/blob/master/src/LICENSE.md": {"hacktricks license"},
    "https://creativecommons.org/licenses/by-nc/4.0/": {"creative commons cc by-nc 4.0 deed"},
}
GERMAN_REPOSITORY_LABEL = re.compile(
    r"(?:HackTricks(?:-Cloud)?-Repository|HackTricks-wiki/hacktricks(?:-cloud)? — GitHub-Repository)",
    re.IGNORECASE,
)
READER_ACTION_LINKS = frozenset({
    "back to top", "click here", "continue reading", "learn more", "read more", "view on github",
})
AUDIT_TABLE_COLUMNS = (
    'audit log method', 'audit service method', 'cloudtrail event', 'event source',
    'event type', 'log type', 'logged by default', 'default visibility',
    'method or signal', 'log class', 'operation boundary', 'cloudtrail event or signal',
)
AUDIT_TABLE_LABELS = {
    'af': (
        'Ouditlogmetode',
        'Ouditdiensmetode',
        'CloudTrail-gebeurtenis',
        'Gebeurtenisbron',
        'Gebeurtenistipe',
        'Logtipe',
        'By verstek gelog',
        'Versteksigbaarheid',
        'Metode of sein',
        'Logklas',
        'Omvang van die bewerking',
        'CloudTrail-gebeurtenis of -sein',
    ),
    'de': (
        'Auditprotokoll-Methode',
        'Auditdienst-Methode',
        'CloudTrail-Ereignis',
        'Ereignisquelle',
        'Ereignistyp',
        'Protokolltyp',
        'Standardmäßig protokolliert',
        'Standardsichtbarkeit',
        'Methode oder Signal',
        'Protokollklasse',
        'Umfang des Vorgangs',
        'CloudTrail-Ereignis oder -Signal',
    ),
    'el': (
        'Μέθοδος αρχείου καταγραφής ελέγχου',
        'Μέθοδος υπηρεσίας ελέγχου',
        'Συμβάν CloudTrail',
        'Προέλευση συμβάντος',
        'Τύπος συμβάντος',
        'Τύπος καταγραφής',
        'Καταγράφεται από προεπιλογή',
        'Προεπιλεγμένη ορατότητα',
        'Μέθοδος ή σήμα',
        'Κατηγορία καταγραφής',
        'Πεδίο της λειτουργίας',
        'Συμβάν ή σήμα CloudTrail',
    ),
    'es': (
        'Método de registro de auditoría',
        'Método del servicio de auditoría',
        'Evento de CloudTrail',
        'Origen del evento',
        'Tipo de evento',
        'Tipo de registro',
        'Se registra de forma predeterminada',
        'Visibilidad predeterminada',
        'Método o señal',
        'Clase de registro',
        'Alcance de la operación',
        'Evento o señal de CloudTrail',
    ),
    'fr': (
        'Méthode de journalisation d’audit',
        'Méthode du service d’audit',
        'Événement CloudTrail',
        'Source de l’événement',
        'Type d’événement',
        'Type de journal',
        'Journalisé par défaut',
        'Visibilité par défaut',
        'Méthode ou signal',
        'Catégorie de journal',
        'Périmètre de l’opération',
        'Événement ou signal CloudTrail',
    ),
    'hi': (
        'ऑडिट लॉग विधि',
        'ऑडिट सेवा विधि',
        'CloudTrail इवेंट',
        'इवेंट का स्रोत',
        'इवेंट का प्रकार',
        'लॉग का प्रकार',
        'डिफ़ॉल्ट रूप से दर्ज होता है',
        'डिफ़ॉल्ट दृश्यता',
        'मेथड या संकेत',
        'लॉग श्रेणी',
        'ऑपरेशन की सीमा',
        'CloudTrail इवेंट या संकेत',
    ),
    'it': (
        'Metodo del log di audit',
        'Metodo del servizio di audit',
        'Evento CloudTrail',
        'Origine dell’evento',
        'Tipo di evento',
        'Tipo di log',
        'Registrato per impostazione predefinita',
        'Visibilità predefinita',
        'Metodo o segnale',
        'Categoria del log',
        'Ambito dell’operazione',
        'Evento o segnale CloudTrail',
    ),
    'ja': (
        '監査ログのメソッド',
        '監査サービスのメソッド',
        'CloudTrail イベント',
        'イベントソース',
        'イベントタイプ',
        'ログの種類',
        'デフォルトで記録されるか',
        'デフォルトの可視性',
        'メソッドまたはシグナル',
        'ログの分類',
        '操作の範囲',
        'CloudTrail イベントまたはシグナル',
    ),
    'ko': (
        '감사 로그 메서드',
        '감사 서비스 메서드',
        'CloudTrail 이벤트',
        '이벤트 소스',
        '이벤트 유형',
        '로그 유형',
        '기본적으로 기록됨',
        '기본 가시성',
        '메서드 또는 신호',
        '로그 분류',
        '작업 범위',
        'CloudTrail 이벤트 또는 신호',
    ),
    'pl': (
        'Metoda dziennika audytu',
        'Metoda usługi audytu',
        'Zdarzenie CloudTrail',
        'Źródło zdarzenia',
        'Typ zdarzenia',
        'Typ dziennika',
        'Rejestrowane domyślnie',
        'Domyślna widoczność',
        'Metoda lub sygnał',
        'Klasa dziennika',
        'Zakres operacji',
        'Zdarzenie lub sygnał CloudTrail',
    ),
    'pt': (
        'Método de log de auditoria',
        'Método do serviço de auditoria',
        'Evento do CloudTrail',
        'Origem do evento',
        'Tipo de evento',
        'Tipo de log',
        'Registrado por padrão',
        'Visibilidade padrão',
        'Método ou sinal',
        'Classe do log',
        'Escopo da operação',
        'Evento ou sinal do CloudTrail',
    ),
    'sr': (
        'Metod evidencije revizije',
        'Metod usluge revizije',
        'CloudTrail događaj',
        'Izvor događaja',
        'Tip događaja',
        'Tip evidencije',
        'Podrazumevano se evidentira',
        'Podrazumevana vidljivost',
        'Metod ili signal',
        'Klasa evidencije',
        'Obim operacije',
        'CloudTrail događaj ili signal',
    ),
    'sw': (
        'Mbinu ya kumbukumbu za ukaguzi',
        'Mbinu ya huduma ya ukaguzi',
        'Tukio la CloudTrail',
        'Chanzo cha tukio',
        'Aina ya tukio',
        'Aina ya kumbukumbu',
        'Huwekwa kwenye kumbukumbu kwa chaguo-msingi',
        'Mwonekano chaguo-msingi',
        'Mbinu au ishara',
        'Aina ya kumbukumbu',
        'Upeo wa operesheni',
        'Tukio au ishara ya CloudTrail',
    ),
    'tr': (
        'Denetim günlüğü yöntemi',
        'Denetim hizmeti yöntemi',
        'CloudTrail olayı',
        'Olay kaynağı',
        'Olay türü',
        'Günlük türü',
        'Varsayılan olarak günlüğe kaydedilir',
        'Varsayılan görünürlük',
        'Yöntem veya sinyal',
        'Günlük sınıfı',
        'İşlem sınırı',
        'CloudTrail olayı veya sinyali',
    ),
    'uk': (
        'Метод журналу аудиту',
        'Метод служби аудиту',
        'Подія CloudTrail',
        'Джерело події',
        'Тип події',
        'Тип журналу',
        'Типово реєструється',
        'Типова видимість',
        'Метод або сигнал',
        'Клас журналу',
        'Межі операції',
        'Подія або сигнал CloudTrail',
    ),
    'vi': (
        'Phương thức nhật ký kiểm toán',
        'Phương thức dịch vụ kiểm toán',
        'Sự kiện CloudTrail',
        'Nguồn sự kiện',
        'Loại sự kiện',
        'Loại nhật ký',
        'Được ghi theo mặc định',
        'Khả năng hiển thị mặc định',
        'Phương thức hoặc tín hiệu',
        'Loại nhật ký',
        'Phạm vi thao tác',
        'Sự kiện hoặc tín hiệu CloudTrail',
    ),
    'zh': (
        '审计日志方法',
        '审计服务方法',
        'CloudTrail 事件',
        '事件源',
        '事件类型',
        '日志类型',
        '默认记录',
        '默认可见性',
        '方法或信号',
        '日志类别',
        '操作范围',
        'CloudTrail 事件或信号',
    ),
}
READER_TABLE_HEADERS = frozenset({
    *AUDIT_TABLE_COLUMNS, "billing information", "common manual weakening", "default behavior",
    "default state", "expected result", "failure means", "main use",
    "runtime platform", "shared resources", "team settings", "why it matters",
})
READER_TABLE_PERMISSIONS = frozenset({
    "full access", "full access except delete", "limited read only", "no access", "read only",
})
EXAMPLE_DISCLOSURE_PREFIX = re.compile(r"^examples?\s*[:：–—-]", re.I)
VISIBLE_BOLD_MARKER = re.compile(r"(?<!\*)\*{2,3}(?!\*)")
MARKDOWN_BLOCK_NAMES = {
    "paragraph_open": "paragraphs",
    "list_item_open": "list_entries",
    "tr_open": "table_rows",
    "th_open": "table_header_cells",
    "td_open": "table_data_cells",
}
TABLE_CELL_TYPES = frozenset({"th_open", "td_open"})
VISIBLE_INLINE_HTML = re.compile(r"<(?:img|input|svg|video|audio|iframe|canvas|math)\b", re.I)
PARAGRAPH_DIRECTIVES = re.compile(
    r"\{\{#ref\}\}.*?\{\{#endref\}\}|\{\{#[^{}]*\}\}|"
    r"<(?:pre|code)\b[^>]*>.*?</(?:pre|code)>|<!--.*?-->",
    re.I | re.S,
)
ADDITIVE_LIST_SEPARATOR = re.compile(r"\s*(?:[,、，،](?:\s*and)?|and)\s*", re.I)
ARTICLE_BEFORE_INLINE_ELEMENT = re.compile(r"\bthe[ \t]+(?=\x00)", re.I)
CJK_TEXT = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
CYRILLIC_WORD = re.compile(r"[\u0400-\u052f]{7,}")
CJK_BOLD_BOUNDARIES = " \t\u00a0\u3000.,!?;:%()。！？、；：，％…（）「」『』《》【】〈〉〔〕［］“”‘’"
CJK_BOLD_LABEL_END = " \t\u00a0\u3000.,!?;:%。！？、；：，％…"
CJK_PARENTHETICAL_END = re.compile(r".+(?:\([^()\r\n]+\)|（[^（）\r\n]+）)$")
SLASH_PREFIXED_LABEL = re.compile(r"/[A-Za-z][A-Za-z0-9_./-]*")
PLAIN_BOLD_SPAN = re.compile(r"(?<![\\*])\*\*(?!\*)([^*\\`<>\[\]\r\n]+)\*\*(?!\*)")
CJK_BOLD_LINK = re.compile(r"(?<![\\*])\*\*\[([^\[\]\\*\r\n]+)\]\(([^()\s]+)\)\*\*(?!\*)")
CJK_SPACED_BOLD = re.compile(r"(?<![\\*])\*\*(?!\*)(?:`[^`\n]+`|[^*\n]+?)\*\*(?!\*)")
CJK_SPACED_ITALIC = re.compile(r"(?<![\\*])\*(?!\*)([^*\n]+?)\*(?!\*)")


def repair_spaced_bold_boundaries(text):
    """Move whitespace outside visible bold markers in plain Markdown prose."""
    offsets = markdown_line_offsets(text)
    edits = {}
    whitespace = " \t\u00a0\u202f\u3000"
    for block in parsed_markdown(text).tokens:
        if block.type != "inline" or not block.map:
            continue
        start, end = (offsets[index] for index in block.map)
        raw = text[start:end]
        for token in block.children or ():
            if token.type != "text" or "**" not in token.content:
                continue
            for match in PLAIN_BOLD_SPAN.finditer(token.content):
                original, phrase = match[0], match[1]
                body = phrase.strip(whitespace)
                if body == phrase or not any(char.isalnum() for char in body) or raw.count(original) != 1:
                    continue
                at = raw.index(original)
                before = raw[at - 1:at] if at else ""
                after = raw[at + len(original):at + len(original) + 1]
                if before in ("\\", "*") or after == "*":
                    continue
                prefix = " " if phrase[0] in whitespace and before.isalnum() else ""
                suffix = " " if phrase[-1] in whitespace and after.isalnum() else ""
                edits[start + at] = (len(original), f"{prefix}**{body}**{suffix}")
    for at, (length, replacement) in sorted(edits.items(), reverse=True):
        text = text[:at] + replacement + text[at + length:]
    return text


def repair_cjk_bold_boundaries(text):
    """Repair visible CJK bold delimiters around prose, links, and inline code."""
    offsets = markdown_line_offsets(text)
    markup_changes = {}
    prose_changes = {}
    for block in parsed_markdown(text).tokens:
        if block.type != "inline" or not block.map:
            continue
        start, end = (offsets[index] for index in block.map)
        raw_block = text[start:end]
        children = block.children or ()
        for token in children:
            if token.type != "text" or "**" not in token.content:
                continue
            for match in PLAIN_BOLD_SPAN.finditer(token.content):
                original, phrase = match[0], match[1]
                if raw_block.count(original) != 1:
                    continue
                location = raw_block.index(original)
                followed_by_cjk = CJK_TEXT.match(raw_block, location + len(original)) is not None
                boundaries = CJK_BOLD_BOUNDARIES
                if followed_by_cjk and CJK_PARENTHETICAL_END.fullmatch(phrase.strip(CJK_BOLD_LABEL_END)):
                    boundaries = CJK_BOLD_LABEL_END
                if SLASH_PREFIXED_LABEL.fullmatch(phrase):
                    # Preserve the punctuation of a path or menu label inside the bold span.
                    prefix = " " if location and CJK_TEXT.fullmatch(raw_block[location - 1]) else ""
                    suffix = " " if followed_by_cjk and phrase.endswith((".", "/", "-", "_")) else ""
                    if prefix or suffix:
                        prose_changes[start + location] = (original, prefix + original + suffix)
                        continue
                if not CJK_TEXT.search(phrase):
                    # Keep punctuation such as the closing parenthesis in "Query (Q)".
                    if not followed_by_cjk:
                        continue
                    if phrase[0] == phrase[-1] and phrase[0] in "\"'":
                        boundaries = phrase[0]
                    else:
                        boundaries = CJK_BOLD_LABEL_END
                body = phrase.strip(boundaries)
                if not body:
                    continue
                if body != phrase:
                    prefix_length = len(phrase) - len(phrase.lstrip(boundaries))
                    replacement = f"{phrase[:prefix_length]}**{body}**{phrase[prefix_length + len(body):]}"
                elif followed_by_cjk and phrase.endswith((")", "）")):
                    replacement = original + " "
                else:
                    continue
                position = start + location
                if position > 0 and text[position - 1] in {"\\", "*"}:
                    continue
                if text.startswith("*", position + len(original)):
                    continue
                prose_changes[position] = (original, replacement)
        for previous, code, suffix in zip(children, children[1:], children[2:]):
            if ((previous.type, code.type, suffix.type) != ("text", "code_inline", "text")
                    or not previous.content.endswith("**") or not suffix.content.startswith("**")):
                continue
            original = f"**{code.markup}{code.content}{code.markup}**"
            if raw_block.count(original) != 1:
                continue
            location = raw_block.index(original)
            if location and raw_block[location - 1] in {"\\", "*"}:
                continue
            prefix = " " if location and CJK_TEXT.fullmatch(raw_block[location - 1]) else ""
            trailing = " " if CJK_TEXT.match(raw_block, location + len(original)) else ""
            if prefix or trailing:
                markup_changes[start + location] = (original, prefix + original + trailing)
        # Markdown may pair the inner delimiters around a CJK particle
        # while leaving the two surrounding code spans without emphasis.
        inline = [child for child in children if child.type != "text" or child.content]
        for index in range(len(inline) - 6):
            prefix, left, opening, particle, closing, right, suffix = inline[index:index + 7]
            if ((prefix.type, left.type, opening.type, particle.type, closing.type, right.type, suffix.type)
                    != ("text", "code_inline", "strong_open", "text", "strong_close", "code_inline", "text")
                    or not prefix.content.endswith("**") or not suffix.content.startswith("**")
                    or opening.markup != "**" or closing.markup != "**"
                    or not all(CJK_TEXT.fullmatch(char) for char in particle.content)):
                continue
            left_span = f"**{left.markup}{left.content}{left.markup}**"
            right_span = f"**{right.markup}{right.content}{right.markup}**"
            original = left_span + particle.content + right_span
            if raw_block.count(original) != 1:
                continue
            location = raw_block.index(original)
            end_location = location + len(original)
            preceding = raw_block[location - 1:location] if location else ""
            if preceding in {"\\", "*"} or raw_block.startswith("*", end_location):
                continue
            leading_space = " " if CJK_TEXT.fullmatch(preceding) else ""
            trailing_space = " " if CJK_TEXT.match(raw_block, end_location) else ""
            replacement = f"{leading_space}{left_span} {particle.content} {right_span}{trailing_space}"
            markup_changes[start + location] = (original, replacement)
        for previous, link, label, close, suffix in zip(children, children[1:], children[2:], children[3:], children[4:]):
            if (
                (previous.type, link.type, label.type, close.type, suffix.type)
                != ("text", "link_open", "text", "link_close", "text")
                or not previous.content.endswith("**")
                or not suffix.content.startswith("**")
                or not CJK_TEXT.match(suffix.content[2:])
            ):
                continue
            matches = [match for match in CJK_BOLD_LINK.finditer(raw_block)
                       if match.groups() == (label.content, link.attrGet("href"))
                       and CJK_TEXT.match(raw_block, match.end())]
            if len(matches) == 1:
                match = matches[0]
                markup_changes[start + match.start()] = (match[0], f"[**{match[1]}**]({match[2]})")
    # The text between two unparsed bold code spans can resemble a bold
    # phrase. Keep the code or link repair when it owns either delimiter.
    changes = markup_changes.copy()
    for position, (original, replacement) in prose_changes.items():
        if any(
            start < position + len(original) and position < start + len(markup)
            for start, (markup, _) in markup_changes.items()
        ):
            continue
        changes[position] = (original, replacement)
    if not changes:
        return text
    before = markdown_inventory(text)
    repaired = text
    for position, (original, replacement) in sorted(changes.items(), reverse=True):
        repaired = repaired[:position] + replacement + repaired[position + len(original):]
    after = markdown_inventory(repaired)
    if after.visible_bold_markers >= before.visible_bold_markers or after.literals != before.literals:
        return text
    if after.targets != before.targets:
        return text
    return repaired


ITALIC_LABEL = re.compile(r"(?<![\w\\])_[A-Za-z][A-Za-z0-9 .()/→-]*_(?!_)")


def repair_cjk_italic_boundaries(text):
    """Restore an italic UI label when the following CJK text obscures its closing delimiter."""
    offsets = markdown_line_offsets(text)
    insertions = set()
    for token in parsed_markdown(text).tokens:
        if token.type != "inline" or not token.map:
            continue
        start, end = (offsets[line] for line in token.map)
        raw = text[start:end]
        visible = {match[0] for child in token.children or () if child.type == "text"
                   for match in ITALIC_LABEL.finditer(child.content)}
        for match in ITALIC_LABEL.finditer(raw):
            if match[0] in visible and raw.count(match[0]) == 1 and CJK_TEXT.match(raw, match.end()):
                insertions.add(start + match.end())
    for position in sorted(insertions, reverse=True):
        text = text[:position] + " " + text[position:]
    return text


def repair_cjk_emphasis_spacing(text):
    """Separate CJK prose from emphasis delimiters hidden by adjacent text."""
    original = markdown_inventory(text)
    repaired = text
    for pattern in (CJK_SPACED_BOLD, CJK_SPACED_ITALIC):
        code = fenced_code_spans(repaired, include_unfenced=True)
        edits = []
        for match in pattern.finditer(repaired):
            if any(start <= match.start() < end for start, end in code):
                continue
            before = repaired[match.start() - 1:match.start()]
            after = repaired[match.end():match.end() + 1]
            leading = CJK_TEXT.fullmatch(before) is not None
            trailing = CJK_TEXT.fullmatch(after) is not None
            if leading or trailing:
                edits.append((match.start(), match.end(),
                              (" " if leading else "") + match[0] + (" " if trailing else "")))
        for start, end, value in reversed(edits):
            repaired = repaired[:start] + value + repaired[end:]
    if repaired == text:
        return text
    updated = markdown_inventory(repaired)
    if (updated.visible_bold_markers > original.visible_bold_markers
            or updated.literals != original.literals or updated.targets != original.targets):
        return text
    return repaired


class RenderedFence(NamedTuple):
    payload: tuple[str, str]
    section: int
    containers: tuple[tuple[str, int], ...]


class ParagraphProse(NamedTuple):
    has_letters: bool
    additive_list: bool


class MarkdownInventory(NamedTuple):
    blocks: Counter
    table_cells: tuple[tuple[tuple[bool, ...], ...], ...]
    heading_levels: tuple[str, ...]
    heading_labels: tuple[str, ...]
    populated_headings: tuple[bool, ...]
    paragraph_prose: tuple[ParagraphProse, ...]
    nested_blocks: tuple[tuple[str, str | None], ...]
    callouts: tuple[tuple[int, str], ...]
    tab_positions: tuple[tuple[int, bool, str], ...]
    targets: Counter
    empty_links: Counter
    literals: Counter
    html_code: Counter
    html_positions: tuple[tuple[int, str, str | tuple[tuple[str, str], ...]], ...]
    html_prose: tuple[tuple[int, str, bool], ...]
    inline_positions: tuple[tuple[int, str, str], ...]
    prose_blocks: frozenset[int]
    inline_formatting: Counter
    adjacent_emphasis: Counter
    visible_bold_markers: int
    reader_labels: dict
    rendered_fences: tuple[RenderedFence, ...]
    fenced_reader_labels: Counter
    disclosures: tuple[tuple[str, tuple[bool, str] | tuple[()] | None], ...]
    open_tags: Counter
    unmatched_closing: Counter
    crossed_tags: Counter


def callout_start(tokens, index):
    if tokens[index + 1].type == "paragraph_open":
        return CALLOUT_MARKER.match(tokens[index + 2].content)
    return None


def soft_wrapped_prose(text):
    """Join Markdown soft breaks inside paragraphs for sentence matching."""
    content = text.rstrip()
    if "\n" not in content and "\r" not in content:
        return ""
    tokens = parsed_markdown(text).tokens
    quote_depth = 0
    paragraphs = []
    separators = {"hardbreak": "\n", "softbreak": " ", "code_inline": " ", "image": " "}
    for index, token in enumerate(tokens):
        if token.type == "blockquote_open":
            quote_depth += 1
        elif token.type == "blockquote_close":
            quote_depth -= 1
        elif token.type == "inline" and not quote_depth and tokens[index - 1].type == "paragraph_open":
            parts = token.children or ()
            if any(part.type == "softbreak" for part in parts):
                paragraphs.append("".join(
                    part.content if part.type in {"text", "html_inline"}
                    else separators.get(part.type, "")
                    for part in parts
                ))
    return reader_text("\n\n".join(paragraphs), include_quotes=False)


def authored_callout_blocks(text):
    """Yield line ranges and content inside callouts, excluding ordinary quotations."""
    if "[!" not in text:
        return
    tokens = parsed_markdown(text).tokens
    scopes = []
    for index, token in enumerate(tokens):
        if token.type == "blockquote_open":
            scopes.append(bool(callout_start(tokens, index)))
        elif token.type == "blockquote_close":
            scopes.pop()
        elif token.type == "inline" and scopes and all(scopes):
            marker = CALLOUT_MARKER.match(token.content)
            if marker is None:
                yield token.map, token.content.replace("\n", " ")
                continue
            content = token.content[marker.end():]
            if content and token.map:
                start, end = token.map
                yield (start + 1, end), content.replace("\n", " ")


def authored_callout_text(text):
    return reader_text("\n\n".join(block for _, block in authored_callout_blocks(text)), include_quotes=False)


def visible_inline_content(children):
    return any(
        child.type == "image"
        or child.type in {"text", "code_inline"} and child.content.strip()
        or child.type == "html_inline" and VISIBLE_INLINE_HTML.match(child.content)
        for child in children
    )


def paragraph_prose(children):
    fragments = []
    in_link = False
    for child in children:
        if child.type == "link_open":
            in_link = True
            fragments.append("\0")
        elif child.type == "link_close":
            in_link = False
        elif not in_link and child.type in {"code_inline", "image"}:
            fragments.append("\0")
        elif not in_link and child.type in {"text", "html_inline"}:
            fragments.append(child.content)
        elif not in_link and child.type in {"softbreak", "hardbreak"}:
            fragments.append("\n")
    rendered = PARAGRAPH_DIRECTIVES.sub("", "".join(fragments))
    rendered = TASK_LIST_MARKER.sub("", CALLOUT_MARKER.sub("", rendered))
    rendered = re.sub(r"<[^>]*>", "", rendered)
    rendered = ARTICLE_BEFORE_INLINE_ELEMENT.sub("", rendered)
    parts = rendered.split("\0")
    # A translated enumeration may use commas for every separator, including English "and".
    additive_list = (
        len(parts) > 2 and not any(character.isalnum() for character in parts[0] + parts[-1])
        and all(ADDITIVE_LIST_SEPARATOR.fullmatch(separator) for separator in parts[1:-1])
    )
    return ParagraphProse(any(character.isalpha() for character in rendered), additive_list)


@lru_cache(maxsize=128)
def markdown_inventory(text):
    """Inventory structural blocks and protected content with a CommonMark parser."""
    blocks, targets, literals = Counter(), Counter(), Counter()
    empty_links = Counter()
    table_cells = []
    heading_levels = []
    heading_labels = []
    populated_headings = []
    paragraphs = []
    nested_blocks = []
    callouts = []
    tab_positions = []
    quote_number = 0
    inline_positions = []
    prose_blocks = set()
    inline_formatting = Counter()
    adjacent_emphasis = Counter()
    visible_bold_markers = 0
    reader_labels = defaultdict(list)
    rendered_fences = []
    fence_containers = []
    container_counts = Counter()
    fenced_reader_labels = Counter()
    inline_block = 0
    html = ChapterHTML(capture_code=True)
    tokens, references = parsed_markdown(text)
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            blocks[token.tag] += 1
            heading_levels.append(token.tag)
            html.section = len(heading_levels)
            heading = tokens[index + 1]
            attributes = HEADING_ATTRIBUTES.search(heading.content)
            children = heading.children or ()
            if attributes:
                children = MARKDOWN.parseInline(heading.content[:attributes.start()])[0].children or ()
            populated_headings.append(visible_inline_content(children))
            text = "".join(child.content if child.type == "text" else " "
                           for child in children if child.type in {"text", "softbreak", "hardbreak"})
            heading_labels.append(text if not any(child.type in {"code_inline", "image"} for child in children) else "")
            if attributes:
                for attribute in attributes[1].split():
                    if attribute.startswith("#") and len(attribute) > 1:
                        targets[("heading id", attribute[1:])] += 1
        elif token.type in {"paragraph_open", "list_item_open", "tr_open", "th_open", "td_open"}:
            blocks[token.type] += 1
        elif token.type == "footnote_reference_open":
            targets[("footnote definition", token.meta["label"])] += 1
        elif token.type == "code_block":
            literals[("indented code", token.content)] += 1
        elif token.type == "html_block":
            html.feed(token.content)
        elif token.type == "fence":
            rendered_fences.append(RenderedFence(
                (token.info, token.content), len(heading_levels), tuple(fence_containers),
            ))
            if HTML_TEXT_LABEL_OPEN.search(token.content):
                fenced_html = ChapterHTML()
                fenced_html.feed(token.content)
                fenced_html.close()
                fenced_reader_labels.update({key: len(labels) for key, labels in fenced_html.reader_labels.items()
                                             if key[2] in HTML_TEXT_LABEL_TAGS})

        if token.type == "table_open":
            table_cells.append([])
        elif token.type == "tr_open":
            table_cells[-1].append([])
        elif token.type in TABLE_CELL_TYPES:
            children = tokens[index + 1].children or ()
            table_cells[-1][-1].append(visible_inline_content(children))
            if not any(
                child.type in {"code_inline", "image", "html_inline"} for child in children
            ):
                label = "".join(child.content for child in children if child.type == "text").strip()
                if token.type == "th_open" and label:
                    location = (len(table_cells), len(table_cells[-1][-1]))
                    reader_labels[("Markdown table", location, "table_header")].append(label)
                elif " ".join(label.casefold().replace("-", " ").split()) in READER_TABLE_PERMISSIONS:
                    location = (len(table_cells), len(table_cells[-1]), len(table_cells[-1][-1]))
                    reader_labels[("Markdown table", location, "table_permission")].append(label)

        if token.type == "blockquote_open":
            quote_number += 1
            if marker := callout_start(tokens, index):
                callouts.append((quote_number, marker[1].lower()))
        if token.type in NESTED_BLOCK_TYPES:
            attribute = token.attrGet("start") if token.type == "ordered_list_open" else token.attrGet("style")
            nested_blocks.append((token.type, attribute))
            container, _, boundary = token.type.rpartition("_")
            if container in FENCE_CONTAINER_TYPES:
                if boundary == "open":
                    container_counts[container] += 1
                    fence_containers.append((container, container_counts[container]))
                else:
                    fence_containers.pop()
        if token.type == "inline":
            inline_block += 1
            if unfenced_query_example(tokens, index):
                literals[("query example", token.content)] += 1
            cursor = 0
            for directive in TAB_DIRECTIVE_LINE.finditer(token.content):
                follows_prose = bool(token.content[cursor:directive.start()].strip())
                tab_positions.append((inline_block, follows_prose, directive[1]))
                cursor = directive.end()
            parent_type = tokens[index - 1].type
            if parent_type == "paragraph_open" or parent_type in TABLE_CELL_TYPES:
                prose = paragraph_prose(token.children or ())
                if parent_type == "paragraph_open":
                    paragraphs.append(prose)
                if prose.has_letters:
                    prose_blocks.add(inline_block)
            if index >= 2 and tokens[index - 2].type == "list_item_open" and tokens[index - 1].type == "paragraph_open":
                marker = TASK_LIST_MARKER.match(token.content)
                if marker:
                    nested_blocks.append(("task list item", marker[1].lower()))
        in_link = False
        inline_tokens = token.children or ()
        punctuation_bold_closings = set()
        for position, inline in enumerate(inline_tokens):
            if inline.type == "text":
                visible_bold_markers += len(VISIBLE_BOLD_MARKER.findall(inline.content))
                html.handle_data(inline.content)
            elif inline.type in INLINE_FORMAT_TYPES:
                if inline.type == "hardbreak":
                    html.handle_data(" ")
                if inline.type == "strong_open" and position + 2 < len(inline_tokens):
                    data, closing = inline_tokens[position + 1:position + 3]
                    # An ampersand can become a translated word such as "and".
                    if (data.type == "text" and closing.type == "strong_close" and "&" not in data.content
                            and all(char.isspace() or unicodedata.category(char).startswith("P") for char in data.content)):
                        punctuation_bold_closings.add(position + 2)
                        continue
                # Adjacent emphasis on words in the same phrase can merge when
                # the word order changes. Whitespace between them has no text
                # that needs to remain outside the emphasis.
                if inline.type in {"em_open", "strong_open"} and position >= 2:
                    previous, separator = inline_tokens[position - 2:position]
                    if (position - 2 not in punctuation_bold_closings
                            and previous.type == inline.type.replace("_open", "_close")
                            and previous.level == separator.level == inline.level
                            and separator.type == "text" and not separator.content.strip()):
                        adjacent_emphasis[(inline_block, inline.type)] += 1
                inline_formatting[(inline_block, inline.type)] += 1
            elif inline.type == "code_inline":
                html.handle_data(inline.content, literal_code=True)
                literals[("inline code", inline.content)] += 1
                kind = "linked inline code" if in_link else "inline code"
                inline_positions.append((inline_block, kind, inline.content))
            elif inline.type == "footnote_ref":
                label = inline.meta["label"]
                targets[("footnote reference", label)] += 1
                inline_positions.append((inline_block, "footnote reference", label))
            elif inline.type == "link_open":
                in_link = True
                href = inline.attrGet("href")
                targets[("link", href)] += 1
                inline_positions.append((inline_block, "link", href))
                label_parts = list(takewhile(
                    lambda part: part.type != "link_close", inline_tokens[position + 1:],
                ))
                if not visible_inline_content(label_parts):
                    empty_links[href] += 1
                if (inline.attrGet("title") or "").strip():
                    reader_labels[("Markdown link", href, "title")].append(inline.attrGet("title"))
                if href in WELCOME_LINK_LABELS or all(part.type != "code_inline" for part in label_parts):
                    label = "".join(part.content for part in label_parts if part.type in {"text", "code_inline"})
                    if label.strip() and not label.lstrip().startswith(("http://", "https://")):
                        reader_labels[("Markdown link", href, "link_label")].append(label)
            elif inline.type == "link_close":
                in_link = False
            elif inline.type == "image":
                src = inline.attrGet("src")
                targets[("image", src)] += 1
                inline_positions.append((inline_block, "image", src))
                if inline.content.strip():
                    reader_labels[("Markdown image", src, "alt")].append(inline.content)
                if (inline.attrGet("title") or "").strip():
                    reader_labels[("Markdown image", src, "title")].append(inline.attrGet("title"))
            elif inline.type == "html_inline":
                html.feed(inline.content)
            elif inline.type == "softbreak":
                html.handle_data(" ")
    html.close()
    for definition in references:
        targets[("reference definition", definition["href"])] += 1
        if (definition.get("title") or "").strip():
            reader_labels[("Markdown reference", definition["href"], "title")].append(definition["title"])
    targets.update(html.targets)
    reader_labels.update(html.reader_labels)
    return MarkdownInventory(
        blocks, tuple(tuple(tuple(row) for row in table) for table in table_cells),
        tuple(heading_levels), tuple(heading_labels), tuple(populated_headings), tuple(paragraphs),
        tuple(nested_blocks), tuple(callouts), tuple(tab_positions), targets, empty_links, literals, html.code_literals,
        tuple(html.protected_positions), tuple(html.prose_elements), tuple(inline_positions), frozenset(prose_blocks),
        inline_formatting, adjacent_emphasis, visible_bold_markers, reader_labels,
        tuple(rendered_fences), fenced_reader_labels, tuple(html.disclosures), Counter(html.tag_stack),
        html.unmatched_closing, html.crossed_tags,
    )


def emptied_table_cells(original, localized):
    if original.table_cells == localized.table_cells or len(original.table_cells) != len(localized.table_cells):
        return 0
    return sum(
        before and not after
        for old_table, new_table in zip(original.table_cells, localized.table_cells)
        if tuple(map(len, old_table)) == tuple(map(len, new_table))
        for old_row, new_row in zip(old_table, new_table)
        for before, after in zip(old_row, new_row)
    )


def emptied_headings(original, localized):
    if original.heading_levels != localized.heading_levels:
        return 0
    return sum(before and not after for before, after in zip(original.populated_headings, localized.populated_headings))


def emptied_paragraph_prose(original, localized):
    if (len(original.paragraph_prose) != len(localized.paragraph_prose)
            or original.nested_blocks != localized.nested_blocks or original.inline_positions != localized.inline_positions):
        return 0
    return sum(before.has_letters and not after.has_letters and not (before.additive_list and after.additive_list)
               for before, after in zip(original.paragraph_prose, localized.paragraph_prose))


def emptied_links(original, localized):
    return sum(
        count for href, count in (localized.empty_links - original.empty_links).items()
        if original.targets[("link", href)] == localized.targets[("link", href)]
    )


def emptied_html_prose(original, localized):
    original_shape = [(section, tag) for section, tag, _ in original.html_prose]
    localized_shape = [(section, tag) for section, tag, _ in localized.html_prose]
    if original_shape == localized_shape:
        return any(old[2] and not new[2] for old, new in zip(original.html_prose, localized.html_prose))
    original_populated = Counter((section, tag) for section, tag, populated in original.html_prose if populated)
    localized_populated = Counter((section, tag) for section, tag, populated in localized.html_prose if populated)
    return bool(original_populated - localized_populated)


def inline_positions_changed(original, localized, *, allow_inline_reorder=False, allow_code_reorder=False,
                             allow_link_reorder=False):
    if original.inline_positions == localized.inline_positions:
        return False
    if allow_inline_reorder:
        # Segment translations restore every protected span by its source ID.
        # Target grammar may reorder spans within one Markdown block, while
        # their block, kind, literal, and link destination stay unchanged.
        return Counter(original.inline_positions) != Counter(localized.inline_positions)
    if allow_code_reorder and not allow_link_reorder:
        # Final chapters can come from whole-page model output, where a label
        # can move to another link without changing the link counts. Only
        # inline code may change order, and only inside its own block (German
        # may write "`mmap()` auf `/dev/vpu`" for "`/dev/vpu` with `mmap()`").
        # Links, images, and footnotes keep their source order. Code inside
        # one link label may change order too ("Apple XNU `ptrace`
        # implementation in `mach_process.c`" becomes "在 `mach_process.c`
        # 中的 `ptrace` 实现"): its entries directly follow their own link, so
        # sorting each consecutive run never moves code to another link.
        def anchored(positions):
            entries = [entry for entry in positions if entry[1] != "inline code"]
            ordered = []
            for linked, run in groupby(entries, key=lambda entry: (entry[0], entry[1] == "linked inline code")):
                ordered.extend(sorted(run) if linked[1] else run)
            return ordered

        return (Counter(original.inline_positions) != Counter(localized.inline_positions)
                or anchored(original.inline_positions) != anchored(localized.inline_positions))
    if allow_code_reorder:
        # Only for a page that the segment translator assembled: it restores
        # every link, image and code span by its source ID, so each label
        # keeps its own destination, and target grammar may change their
        # order inside one block. Korean writes "[Phith0n]가 작성한 [Docker PHP
        # LFI Summary]" for "[Docker PHP LFI Summary], written by [Phith0n]".
        # Code inside a link label moves with its link. Nothing may move to
        # another block. Footnote references and links that share a
        # destination with another link in the block keep their source
        # order, because only their labels tell them apart.
        def anchored(positions):
            units = []
            for entry in positions:
                if entry[1] == "inline code":
                    continue
                if entry[1] == "linked inline code" and units and units[-1][0][0] == entry[0]:
                    units[-1][1].append(entry)
                else:
                    units.append((entry, []))
            blocks = []
            for block, run in groupby(((head, tuple(sorted(code))) for head, code in units),
                                      key=lambda unit: unit[0][0]):
                run = list(run)
                shared = Counter(head[1:] for head, _ in run)

                def movable(unit):
                    head = unit[0]
                    return head[1] in {"link", "image"} and shared[head[1:]] == 1

                blocks.append((block, sorted(unit for unit in run if movable(unit)),
                               [unit for unit in run if not movable(unit)]))
            return blocks

        return (Counter(original.inline_positions) != Counter(localized.inline_positions)
                or anchored(original.inline_positions) != anchored(localized.inline_positions))
    shared_prose = original.prose_blocks & localized.prose_blocks

    def normalize(positions):
        # Allow word order changes within prose while keeping each literal in
        # its own paragraph and on the same side of every link and image.
        normalized = []
        for (block, kind), entries in groupby(positions, key=lambda entry: entry[:2]):
            normalized.extend(sorted(entries) if block in shared_prose and kind == "inline code" else entries)
        return normalized

    return normalize(original.inline_positions) != normalize(localized.inline_positions)


def inline_code_mismatches(original, localized):
    """Identify the inline blocks that gained, lost, or changed code spans."""
    def code_spans(inventory):
        return Counter(entry for entry in inventory.inline_positions if entry[1] in {"inline code", "linked inline code"})

    old, new = map(code_spans, (original, localized))
    return {entry[0] for entry in old.keys() | new.keys() if old[entry] != new[entry]}


def inline_formatting_mismatches(original, localized):
    """Identify the one-based ordinals of inline blocks with changed formatting."""
    old_runs = original.inline_formatting - original.adjacent_emphasis
    new_runs = localized.inline_formatting - localized.adjacent_emphasis
    return {
        key[0] for key in original.inline_formatting.keys() | localized.inline_formatting.keys()
        if original.inline_formatting[key] != localized.inline_formatting[key] and old_runs[key] != new_runs[key]
    }


def shifted_emphasis_on_identical_text(source, translated):
    """Catch emphasis moved onto different words when visible text is unchanged."""
    if source == translated or len(source) != len(translated) or not any(
        marker in source for marker in ("*", "_", "~")
    ):
        return False
    def spans(text):
        blocks = []
        for token in parsed_markdown(text).tokens:
            if token.type != "inline":
                continue
            plain = []
            active = []
            ranges = []
            offset = 0
            for child in token.children or ():
                if child.type in {"text", "code_inline", "html_inline"}:
                    plain.append(child.content)
                    offset += len(child.content)
                elif child.type in {"softbreak", "hardbreak"}:
                    plain.append("\n")
                    offset += 1
                elif child.type in {"em_open", "strong_open", "s_open"}:
                    active.append((child.type, offset))
                elif child.type in {"em_close", "strong_close", "s_close"} and active:
                    opened, start = active.pop()
                    ranges.append((opened, start, offset))
            blocks.append(("".join(plain), Counter(ranges)))
        return blocks

    before, after = spans(source), spans(translated)
    return any(old_text == new_text and old_ranges != new_ranges
               for (old_text, old_ranges), (new_text, new_ranges) in zip(before, after))


def emphasis_nesting_changed(source, translated, *, allow_inline_reorder=False):
    """Compare rendered emphasis ancestry without depending on translated words.

    Sibling emphasis may merge or split during translation, so only nested
    ancestry is fixed. Punctuation-only spans have no reader words and are
    deliberately omitted, matching the existing symbol-bold policy.
    """
    types = {"em", "strong", "s"}

    def signatures(text):
        blocks = []
        for token in parsed_markdown(text).tokens:
            if token.type != "inline":
                continue
            tree = []
            stack = [tree]
            plain = []
            offset = 0
            for child in token.children or ():
                if child.type in {"text", "code_inline", "html_inline"}:
                    plain.append(child.content)
                    offset += len(child.content)
                elif child.type in {"softbreak", "hardbreak"}:
                    plain.append("\n")
                    offset += 1
                if child.type.endswith("_open") and child.type[:-5] in types:
                    node = [child.type[:-5], [], offset, None]
                    stack[-1].append(node)
                    stack.append(node[1])
                elif child.type.endswith("_close") and child.type[:-6] in types and len(stack) > 1:
                    stack[-2][-1][3] = offset
                    stack.pop()
            visible = "".join(plain)
            ancestry = Counter()

            def walk(nodes, parents=()):
                for kind, children, start, end in nodes:
                    content = visible[start:end] if end is not None else visible[start:]
                    if content and all(char.isspace() or unicodedata.category(char)[0] in {"P", "S"}
                                       for char in content):
                        walk(children, parents)
                        continue
                    path = parents + (kind,)
                    if len(path) > 1:
                        ancestry[path] += 1
                    walk(children, path)

            walk(tree)
            blocks.append(ancestry)
        return blocks

    before, after = signatures(source), signatures(translated)
    if len(before) == len(after):
        return any(old != new for old, new in zip(before, after))
    return sum(before, Counter()) != sum(after, Counter())


def markdown_problems(source, translated, *, allow_source_aliases=False, allow_inline_reorder=False,
                      allow_code_reorder=False, allow_link_reorder=False):
    """Return actionable diagnostics without including any prose or code in logs."""
    if allow_source_aliases:
        # Publishing preserves orphaned historical bookmarks in a leading block.
        # That invisible block is not reader prose: counting it as a paragraph
        # shifts every later link/emphasis ordinal and rejects unchanged pages.
        # Only the exact generated empty spans at the document start are ignored;
        # never remove arbitrary HTML, anchors in code, or text-bearing spans.
        aliases = re.compile(
            r'\A(?:<span class="translation-source-anchor" id="[^"<>\r\n]+"></span>\r?\n)+\r?\n'
        )
        source = aliases.sub("", source, count=1)
        translated = aliases.sub("", translated, count=1)
    original = markdown_inventory(source)
    localized = markdown_inventory(translated)
    problems = []
    if original.blocks - localized.blocks:
        problems.append("missing Markdown sections, paragraphs, list entries, or table cells")
    if emptied_table_cells(original, localized):
        problems.append("emptied Markdown table cells")
    if emptied_headings(original, localized):
        problems.append("emptied Markdown headings")
    if emptied_paragraph_prose(original, localized):
        problems.append("emptied prose in Markdown paragraphs")
    if original.heading_levels == localized.heading_levels and emptied_html_prose(original, localized):
        problems.append("missing prose in HTML paragraphs or list items")
    if emptied_links(original, localized):
        problems.append("emptied Markdown link labels")
    if original.heading_levels != localized.heading_levels:
        problems.append("changed Markdown heading order or nesting")
    if original.nested_blocks != localized.nested_blocks:
        problems.append(CHANGED_NESTED_MARKDOWN)
    if original.callouts != localized.callouts:
        problems.append("changed Markdown callout types or positions")
    if original.tab_positions != localized.tab_positions:
        problems.append("changed mdBook tab boundaries or selectors")
    if original.disclosures != localized.disclosures:
        problems.append("changed HTML disclosure structure or settings")
    old_targets, new_targets = original.targets, localized.targets
    if allow_source_aliases:
        old_targets = {key: count for key, count in old_targets.items() if key[1] != "translation alias"}
        new_targets = {key: count for key, count in new_targets.items() if key[1] != "translation alias"}
    if old_targets != new_targets:
        problems.append(CHANGED_LINK_TARGETS)
    if original.literals != localized.literals:
        problems.append(CHANGED_INLINE_CODE)
    if original.html_code != localized.html_code:
        problems.append(CHANGED_HTML_CODE)
    if (old_targets == new_targets and original.html_code == localized.html_code
            and original.heading_levels == localized.heading_levels
            and original.html_positions != localized.html_positions):
        problems.append(MOVED_HTML_CONTENT)
    if original.rendered_fences != localized.rendered_fences:
        if [fence.payload for fence in original.rendered_fences] != [
            fence.payload for fence in localized.rendered_fences
        ]:
            problems.append(CHANGED_RENDERED_FENCES)
        # Section and container ordinals only identify the same positions
        # when their respective document structures agree.
        elif any(
            (original.heading_levels == localized.heading_levels and old.section != new.section)
            or (original.nested_blocks == localized.nested_blocks and old.containers != new.containers)
            for old, new in zip(original.rendered_fences, localized.rendered_fences)
        ):
            problems.append(MOVED_RENDERED_FENCES)
    if (old_targets == new_targets and original.literals == localized.literals
            and inline_positions_changed(original, localized, allow_inline_reorder=allow_inline_reorder,
                                         allow_code_reorder=allow_code_reorder,
                                         allow_link_reorder=allow_link_reorder)):
        problems.append("moved Markdown links, images, or inline code")
    if (inline_formatting_mismatches(original, localized)
            or (localized.visible_bold_markers <= original.visible_bold_markers
                and emphasis_nesting_changed(source, translated, allow_inline_reorder=allow_inline_reorder))
            or shifted_emphasis_on_identical_text(source, translated)):
        problems.append(CHANGED_INLINE_FORMATTING)
    if localized.visible_bold_markers > original.visible_bold_markers:
        problems.append(VISIBLE_BOLD_DELIMITERS)
    missing_labels = {key[2] for key, labels in original.reader_labels.items()
                      if key[2] not in {"link_label", "table_header", "table_permission"}
                      and len(localized.reader_labels.get(key, ())) < len(labels)}
    if missing_labels - HTML_TEXT_LABEL_TAGS:
        problems.append("missing image alternative text, tooltip, or accessible label")
    if missing_labels & HTML_TEXT_LABEL_TAGS:
        problems.append("missing figure caption or disclosure label")
        if fenced_reader_label_deficit(source, translated):
            problems.append("figure caption or disclosure label moved into a code fence")
    if localized.open_tags - original.open_tags or localized.unmatched_closing - original.unmatched_closing:
        problems.append("introduced unmatched HTML tags")
    if localized.crossed_tags - original.crossed_tags:
        problems.append("introduced incorrectly nested HTML tags")
    return problems


def html_code_differences(source, localized):
    """Count changed HTML code and matching Markdown code without exposing text."""
    def block_text(text):
        return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")

    def html_text(literals):
        counts = Counter()
        for (tag, text), count in literals.items():
            key = ("inline", text) if tag == "code" else ("block", block_text(text))
            counts[key] += count
        return counts

    def markdown_text(inventory):
        counts = Counter()
        for (kind, text), count in inventory.literals.items():
            key = ("inline", text) if kind == "inline code" else ("block", block_text(text))
            counts[key] += count
        counts.update(("block", block_text(fence.payload[1])) for fence in inventory.rendered_fences)
        return counts

    def by_kind(entries):
        counts = Counter()
        for (kind, _), count in entries.items():
            counts[kind] += count
        return dict(counts)

    original = markdown_inventory(source)
    translated = markdown_inventory(localized)
    old_html = html_text(original.html_code - translated.html_code)
    new_html = html_text(translated.html_code - original.html_code)
    old_markdown, new_markdown = map(markdown_text, (original, translated))
    return {
        "source_only_html": by_kind(old_html),
        "localized_only_html": by_kind(new_html),
        "matching_markup_changes": {
            "html_to_markdown": by_kind(old_html & (new_markdown - old_markdown)),
            "markdown_to_html": by_kind(new_html & (old_markdown - new_markdown)),
        },
    }


def fenced_reader_label_deficit(source, localized):
    """Count missing rendered labels with corresponding new labels inside code fences."""
    original = markdown_inventory(source)
    translated = markdown_inventory(localized)
    new_fenced = translated.fenced_reader_labels - original.fenced_reader_labels
    counts = Counter()
    for key, count in new_fenced.items():
        missing = len(original.reader_labels.get(key, ())) - len(translated.reader_labels.get(key, ()))
        if missing > 0:
            counts[key[2]] += min(count, missing)
    return dict(counts)


def localize_audit_table_headers(source, localized, language):
    """Translate known plain audit labels in matching Markdown header cells."""
    if language not in AUDIT_TABLE_LABELS or "|" not in source or "|" not in localized:
        return localized
    labels = dict(zip(AUDIT_TABLE_COLUMNS, AUDIT_TABLE_LABELS[language], strict=True))

    def label_key(text):
        # Also recognize literal heading variants such as "CloudTrail-Event",
        # without stripping inline Markdown or changing surrounding cells.
        plain = text.strip().lstrip("¿").rstrip("?？").casefold()
        return " ".join(plain.replace("-", " ").replace("/", " ").split())

    def header_indices(text):
        return [token.map[0] for token in parsed_markdown(text).tokens
                if token.type == "thead_open" and token.map and token.map[1] == token.map[0] + 1]

    original_indices = header_indices(source)
    localized_indices = header_indices(localized)
    if len(original_indices) != len(localized_indices):
        return localized
    original_offsets = markdown_line_offsets(source)
    localized_offsets = markdown_line_offsets(localized)
    edits = []
    question_mark = "？" if language in {"ja", "zh"} else "?"
    for original_index, localized_index in zip(original_indices, localized_indices, strict=True):
        original_line = source[original_offsets[original_index]:original_offsets[original_index + 1]]
        start, end = localized_offsets[localized_index:localized_index + 2]
        localized_line = localized[start:end]
        if r"\|" in original_line or r"\|" in localized_line:
            continue
        original_cells = original_line.split("|")
        localized_cells = localized_line.split("|")
        if len(original_cells) != len(localized_cells):
            continue
        for index, (original_cell, localized_cell) in enumerate(zip(original_cells, localized_cells, strict=True)):
            text = localized_cell.strip()
            label = label_key(text)
            if label in labels and label == label_key(original_cell):
                prefix = "¿" if text.startswith("¿") else ""
                suffix = question_mark if text.endswith(("?", "？")) else ""
                replacement = prefix + labels[label] + suffix
                localized_cells[index] = localized_cell.replace(text, replacement, 1)
        if (updated := "|".join(localized_cells)) != localized_line:
            edits.append((start, end, updated))
    for start, end, updated in reversed(edits):
        localized = localized[:start] + updated + localized[end:]
    return localized


HTML_TABLE_CELL = re.compile(r"<(t[dh])\b[^>]*>((?:(?!<(?:table|t[dh])\b).)*?)</\1\s*>", re.I | re.S)
HTML_HIDDEN_ELEMENT = re.compile(r"<!--.*?(?:-->|\Z)|<(pre|code|script|style)\b.*?</\1\s*>", re.I | re.S)


def html_table_cell_texts(text):
    """Yield (offset, reader text) for raw HTML table cells outside code and comments.

    Inline tags such as <strong>, <a> or <p> are removed and <code> spans are
    dropped, so only words a reader sees as prose remain.
    """
    hidden = [match.span() for match in HTML_HIDDEN_ELEMENT.finditer(text)]
    hidden += list(fenced_code_spans(text, include_unfenced=True))
    for match in HTML_TABLE_CELL.finditer(text):
        if any(left <= match.start() < right for left, right in hidden):
            continue
        reader = HTML_HIDDEN_ELEMENT.sub(" ", match[2])
        yield match.start(), " ".join(re.sub(r"<[^>]*>", " ", reader).split())


def copied_html_table_cells(source, localized):
    """Find English prose in raw HTML table cells that a translation kept unchanged.

    Markdown reader-label checks do not see raw <td>/<th> text, so a page whose
    HTML table stayed English passed the audit while final chapter validation
    rejected it. A cell counts when its words look like English prose: at least
    three words, including an English function word such as "the" or "on".
    Names, commands and sample data such as "Marshal (Ruby)" or Lorem ipsum
    word lists stay English correctly.
    """
    english = set()
    for _offset, cell in html_table_cell_texts(source):
        words = re.findall(r"[^\W\d_]+", cell.casefold())
        if len(words) >= 3 and ENGLISH_FUNCTION_WORDS.intersection(words):
            english.add(cell)
    if not english:
        return {}
    lines = sorted({localized.count("\n", 0, offset) + 1
                    for offset, cell in html_table_cell_texts(localized) if cell in english})
    copied = sum(cell in english for _offset, cell in html_table_cell_texts(localized))
    return {"cells": copied, "lines": lines} if copied else {}


def copied_reader_labels(source, localized, language):
    """Count copied English labels on the same rendered elements, without exposing their text."""
    if language not in LANGUAGE_CODES:
        return {}
    categories = {
        "alt": "image_alternative_text", "title": "tooltips", "aria-label": "accessible_labels",
        "figcaption": "figure_captions", "summary": "disclosure_labels", "table_header": "table_headers",
    }
    label_starts = {"diagram", "download", "image", "list", "map", "open", "photo", "see", "show", "view"}
    counts = Counter()
    original = markdown_inventory(source).reader_labels
    translated = markdown_inventory(localized).reader_labels

    def words(labels, attribute):
        values = Counter()
        for label in labels:
            # Older images sometimes use their original source URL as alt text.
            # URL slugs are identifiers and must survive localization verbatim.
            if attribute == "alt" and re.fullmatch(r"https?://[^/\s]+(?:/[^\s]*)?", label.strip(), re.I):
                continue
            phrase = tuple(re.findall(r"[^\W\d_]+", label.casefold()))
            if attribute == "summary":
                if EXAMPLE_DISCLOSURE_PREFIX.match(label):
                    phrase = ("example",)
                elif language in SCRIPTS and {"support", "hacktricks"}.issubset(phrase):
                    phrase = ("support", "hacktricks", "cloud") if "cloud" in phrase else ("support", "hacktricks")
            values[phrase] += 1
        return values

    for key, labels in original.items():
        tag, destination, attribute = key
        if tag == "Markdown reference" or key not in translated:
            continue
        localized_labels = translated[key]
        if language == "de" and attribute == "link_label" and destination in WELCOME_LINK_LABELS:
            localized_labels = [label for label in localized_labels if not GERMAN_REPOSITORY_LABEL.fullmatch(label)]
        for phrase, count in (words(labels, attribute) & words(localized_labels, attribute)).items():
            if attribute == "table_permission":
                counts["table_permissions"] += count
                continue
            if attribute == "table_header":
                if " ".join(phrase) in READER_TABLE_HEADERS:
                    counts["table_headers"] += count
                continue
            substantial_english = (
                len(phrase) >= 5 and (len(phrase) >= 8 or phrase[0] in label_starts)
                and len((ENGLISH_FUNCTION_WORDS | {"of"}).intersection(phrase)) >= 2
            )
            english_image_description = (
                attribute == "alt" and (language in SCRIPTS or language == "sr")
                and "".join(phrase).isascii()
                and (phrase[-1:] in {("logo",), ("screenshot",), ("diagram",)} or phrase[-2:] == ("github", "stats"))
            )
            english_disclosure_label = attribute == "summary" and phrase in {
                ("example",), ("support", "hacktricks"), ("support", "hacktricks", "cloud"),
            }
            if attribute == "link_label":
                text = " ".join(phrase)
                welcome_labels = WELCOME_LINK_LABELS.get(destination, ())
                if (text in READER_ACTION_LINKS
                        or any(text == " ".join(re.findall(r"[^\W\d_]+", label)) for label in welcome_labels)
                        or (substantial_english and phrase[0] in {"check", "follow", "learn", "read", "see", "view"})):
                    counts["link_labels"] += count
            elif substantial_english or english_image_description or english_disclosure_label:
                counts[categories[attribute]] += count
    return dict(counts)


HEADING_PATH_LITERAL = re.compile(r"[~.]?(?:/[\w.*{}:-]+)+/?")


def copied_heading_count(source, localized, language):
    """Count untranslated headings even when sections have moved or been lost."""
    if language not in LANGUAGE_CODES:
        return 0

    def headings(text):
        # A heading such as "### /examples" names a URL path. The page must
        # keep it unchanged, so it is not the English word "Examples". Only a
        # whole path counts: "(Examples)" is still English.
        inventory = markdown_inventory(text)
        return Counter(
            (level, " ".join(re.findall(r"[^\W\d_]+", label.casefold())))
            for level, label in zip(inventory.heading_levels, inventory.heading_labels)
            if not HEADING_PATH_LITERAL.fullmatch(label.strip())
        )

    original = headings(source)
    translated = headings(localized)
    english_labels = LOCALIZED_HEADING_LABELS - SHARED_HEADING_LABELS.get(language, set())
    copied = Counter()
    for (level, label), count in original.items():
        if label in english_labels:
            copied[level, label] += count
        spanish, accepted = SPANISH_SECTION_LABELS.get(label, (None, ()))
        if spanish and language not in accepted:
            copied[level, spanish] += count
    return (copied & translated).total()


def missing_markdown_blocks(source, translated):
    """Return counts of missing Markdown blocks and cell contents without exposing the text."""
    original = markdown_inventory(source)
    localized = markdown_inventory(translated)
    deficit = original.blocks - localized.blocks
    missing = {
        MARKDOWN_BLOCK_NAMES.get(kind, f"{kind}_headings"): count
        for kind, count in sorted(deficit.items())
    }
    if emptied := emptied_table_cells(original, localized):
        missing["emptied_table_cells"] = emptied
    if emptied := emptied_headings(original, localized):
        missing["emptied_headings"] = emptied
    if emptied := emptied_paragraph_prose(original, localized):
        missing["emptied_paragraphs"] = emptied
    if emptied := emptied_links(original, localized):
        missing["emptied_links"] = emptied
    return missing


class RenderedSidebar(HTMLParser):
    """Read the language, sections, and chapter links in mdBook's sidebar."""

    def __init__(self):
        super().__init__()
        self.language = None
        self.sections = []
        self.chapters = []
        self.in_section = False
        self.wrapper_depth = 0
        self.chapter_number = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "html":
            self.language = attrs.get("lang")
        elif tag == "li" and "part-title" in classes:
            self.sections.append("")
            self.in_section = True
        elif tag == "span" and "chapter-link-wrapper" in classes:
            self.chapters.append(["", ""])
            self.wrapper_depth = 1
        elif self.wrapper_depth and tag == "strong" and attrs.get("aria-hidden") == "true":
            self.chapter_number = True
        elif self.wrapper_depth and tag in {"a", "span"}:
            self.wrapper_depth += 1
            if tag == "a" and "href" in attrs and "chapter-fold-toggle" not in classes:
                self.chapters[-1][1] = attrs["href"]

    def handle_endtag(self, tag):
        if tag == "li":
            self.in_section = False
        elif tag == "strong":
            self.chapter_number = False
        elif self.wrapper_depth and tag in {"a", "span"}:
            self.wrapper_depth -= 1

    def handle_data(self, data):
        if self.in_section:
            self.sections[-1] += data
        elif self.wrapper_depth and not self.chapter_number:
            self.chapters[-1][0] += data


def sidebar_destination(url, *, source=False):
    # Relative Markdown links are rendered as HTML links, with README.md
    # becoming index.html. Compare decoded paths and keep the fragment.
    if not url:
        return ""
    link = urlsplit(url)
    if link.scheme or link.netloc:
        return url
    path = unquote(link.path)
    if path:
        path = posixpath.normpath(path)
        if source and path.lower().endswith(".md"):
            root, name = posixpath.split(path)
            path = posixpath.join(root, "index.html" if name.lower() == "readme.md" else name[:-3] + ".html")
    return path, link.query, unquote(link.fragment)


def check_rendered_sidebar(summary, html, language):
    sidebar = RenderedSidebar()
    sidebar.feed(html)
    sidebar.close()
    if sidebar.language != language:
        raise ValueError(f"Expected rendered sidebar language {language}, got {sidebar.language}")
    sections, chapters = [], []
    for prefix, label, suffix in summary_parts(summary):
        if label is None:
            continue
        if prefix.lstrip().startswith("#"):
            sections.append((label, "", ""))
        else:
            inline = MARKDOWN.parseInline("[chapter" + suffix)[0].children or ()
            href = next((token.attrGet("href") for token in inline if token.type == "link_open"), "")
            # The theme converts the marker in a draft label to an external link.
            # toc.html retains that marker, which must be identical before conversion.
            external = suffix.split("](", 1)[0]
            chapters.append((label, sidebar_destination(href, source=True), external))

    if len(sections) != len(sidebar.sections):
        raise ValueError("Rendered sidebar section count differs from SUMMARY.md")
    if len(chapters) != len(sidebar.chapters):
        raise ValueError("Rendered sidebar chapter count differs from SUMMARY.md")

    def meaningful(text):
        return "".join(char for char in unicodedata.normalize("NFC", text) if char.isalnum())

    for kind, expected, rendered in (
        ("section", sections, [(label, "") for label in sidebar.sections]),
        ("chapter", chapters, sidebar.chapters),
    ):
        for index, ((label, destination, external), entry) in enumerate(zip(expected, rendered), start=1):
            rendered_label, rendered_href = entry
            marker = SUMMARY_EXTERNAL.search(rendered_label.rstrip())
            rendered_external = marker[1] if marker else ""
            if external != rendered_external:
                raise ValueError(f"Rendered sidebar {kind} {index} external destination differs from SUMMARY.md")
            if marker:
                rendered_label = rendered_label[:marker.start()]
            inline = MARKDOWN.parseInline(label)[0].children or ()
            expected_text = "".join(token.content for token in inline if token.type in {"text", "code_inline"})
            if meaningful(expected_text) != meaningful(rendered_label):
                raise ValueError(f"Rendered sidebar {kind} {index} differs from SUMMARY.md")
            if destination != sidebar_destination(rendered_href):
                raise ValueError(f"Rendered sidebar {kind} {index} destination differs from SUMMARY.md")


def check_sidebar_script(summary, script, language):
    """Verify the sidebar HTML embedded in the JavaScript loaded by book pages."""
    literal = re.search(r"^\s*var toc = ('[^\r\n]*');$", script, re.MULTILINE)
    if literal is None:
        raise ValueError("Cannot find the embedded sidebar in toc.js")
    try:
        markup = ast.literal_eval(literal[1])
    except (SyntaxError, ValueError) as exc:
        raise ValueError("The embedded sidebar in toc.js is not a valid string") from exc
    check_rendered_sidebar(summary, f'<html lang="{language}">{markup}</html>', language)


def check_rendered_anchor_collisions(book_dir, pages=None):
    # The print page intentionally combines IDs from different chapters.
    chapters = book_dir.rglob("*.html") if pages is None else (book_dir / page for page in pages)
    for chapter in chapters:
        if chapter.name == "print.html":
            continue
        markup = chapter.read_text(encoding="utf-8")
        if SOURCE_ANCHOR_CLASS not in markup:
            continue
        html = ChapterHTML()
        html.feed(markup)
        html.close()
        ids = Counter()
        aliases = set()
        for (_, kind, ident), count in html.targets.items():
            if kind in {"id", "name", "translation alias"} and ident:
                ids[ident] += count
                if kind == "translation alias":
                    aliases.add(ident)
        if duplicate := next((alias for alias in sorted(aliases) if ids[alias] > 1), None):
            raise ValueError(
                f"Generated source bookmark {duplicate!r} duplicates a rendered ID in "
                f"{chapter.relative_to(book_dir)}"
            )


def rendered_chapter_main(markup):
    main = re.search(r"<main\b[^>]*>(.*?)</main\s*>", markup, re.I | re.S)
    if not main:
        raise ValueError("Rendered chapter has no main content")
    return main[1]


def rendered_chapter_bookmarks(markup):
    """Extract addressable bookmarks from the chapter, excluding theme controls."""
    html = ChapterHTML()
    html.feed(rendered_chapter_main(markup))
    html.close()
    return {ident for _, kind, ident in html.targets if kind in {"id", "name", "translation alias"} and ident}


ATX_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+")
SETEXT_HEADING_INDENT = re.compile(r"^ {0,3}")
HEADING_ALIAS = re.compile(rf'<span class="{SOURCE_ANCHOR_CLASS}" id="([^"]+)"></span>')
# IDs that theme/index.hbs renders on every page. mdBook does not know about
# them, so an English heading slug such as "container" can already repeat one
# of them. A source bookmark added to a translated heading must not repeat them:
# the rendered-page check rejects the duplicate, and the bookmark would point
# at the page layout instead of the heading anyway.
PAGE_TEMPLATE_IDS = frozenset({
    "body-container", "container", "content", "default_theme", "git-edit-button",
    "git-repository-button", "hacktricks-dark", "hacktricks-light", "menu-bar",
    "menu-bar-hover-placeholder", "menubar-collapse", "menubar-collapse-popup",
    "menubar-collapse-toggle", "menubar-languages-popup", "menubar-languages-toggle",
    "mobile-toc-toggle", "page-wrapper", "print-button", "search-modal", "search-toggle",
    "search-wrapper", "searchbar", "searchbar-outer", "searchresults", "searchresults-header",
    "searchresults-outer", "sidebar", "sidebar-float-toggle", "sidebar-toggle",
    "sidebar-toggle-anchor", "sidetoc-toggle", "sidetoc-wrapper", "theme-btns", "theme-wrapper",
    "af", "de", "el", "en", "es", "fr", "hi", "it", "ja", "ko", "pl", "pt", "sr", "sw", "tr",
    "uk", "vi", "zh",
})
HEADING_SAFE_TAGS = re.compile(
    r"""(?:(?:<a(?:\s+(?:id|name|href)=(?:"[^"]*"|'[^']*'))+\s*></a>)|(?:<code></code>))*""",
    re.I,
)
HEADING_CITATION_SUFFIX = re.compile(r"(?:[ \t]*<sup>(?:\[\[\d+\]\]\(#references\))+</sup>)+[ \t]*\Z")
# mdBook uses Rust's Unicode Alphabetic, Numeric, and White_Space properties.
HEADING_EDGE_SPACES = regex.compile(r"\A\p{White_Space}+|\p{White_Space}+\Z")
HEADING_ID_EXCLUDED = regex.compile(r"[^\p{Alphabetic}\p{Number}\p{White_Space}_-]")
HEADING_ID_SPACES = regex.compile(r"\p{White_Space}")


class ChapterHeading(NamedTuple):
    line: int
    level: str
    anchor: str
    alias_offset: int | None


def chapter_headings(text):
    """Return mdBook heading IDs and safe positions for source aliases."""
    tokens = parsed_markdown(text).tokens
    lines = re.split(r"\r\n?|\n", text)
    generated = set()
    for index, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        inline = tokens[index + 1]
        attributes = HEADING_ATTRIBUTES.search(inline.content)
        attributes_list = attributes[1].split() if attributes else ()
        explicit = next((value[1:] for value in attributes_list
                         if value.startswith("#") and len(value) > 1), None)
        line = token.map[0]
        if explicit:
            yield ChapterHeading(line, token.tag, explicit, None)
            continue

        children = inline.children or ()
        if attributes:
            children = MARKDOWN.parseInline(inline.content[:attributes.start()])[0].children or ()
        # The numeric citation labels contribute to the mdBook ID. Ignore only
        # their known trailing HTML wrappers when deciding whether to add an alias.
        citation = HEADING_CITATION_SUFFIX.search(inline.content)
        markup_children = (MARKDOWN.parseInline(inline.content[:citation.start()])[0].children or ()
                           if citation else children)
        markup = "".join(child.content for child in markup_children if child.type == "html_inline")
        text_parts = []
        for child in children:
            if child.type in {"text", "code_inline"}:
                text_parts.append(child.content)
            elif child.type in {"softbreak", "hardbreak"}:
                text_parts.append(" ")
        plain = HEADING_EDGE_SPACES.sub("", "".join(text_parts)).lower()
        base = HEADING_ID_SPACES.sub("-", HEADING_ID_EXCLUDED.sub("", plain))
        anchor = base
        suffix = 1
        while anchor in generated:
            anchor = f"{base}-{suffix}"
            suffix += 1
        generated.add(anchor)
        supported = (
            bool(base) and not attributes and HEADING_SAFE_TAGS.fullmatch(HEADING_ALIAS.sub("", markup)) is not None
            and not any(child.type == "image" for child in children)
        )
        prefix = None
        if supported and token.level == 0:
            if token.markup.startswith("#"):
                prefix = ATX_HEADING.match(lines[line])
            elif token.markup in {"=", "-"} and token.map[1] - line == 2:
                prefix = SETEXT_HEADING_INDENT.match(lines[line])
        yield ChapterHeading(line, token.tag, anchor, prefix.end() if prefix is not None else None)


REFERENCE_HEADING_LINE = re.compile(r"(#{2,6} )References(?=[ \t]*$)")


def localize_reference_heading(text, label):
    """Translate the visible bibliography label and retain the citation bookmark."""
    if not label or label == "References" or "## References" not in text:
        return text
    lines = re.split(r"(\r\n?|\n)", text)
    original = list(chapter_headings(text))
    selected = [
        index for index, heading in enumerate(original)
        if heading.anchor == "references" and heading.alias_offset is not None
        and REFERENCE_HEADING_LINE.match(lines[heading.line * 2])
    ]
    if len(selected) != 1:
        return text
    targets = markdown_inventory(text).targets
    if any(key[1] in {"id", "name", "translation alias"} and key[-1] == "references" for key in targets):
        return text
    index = selected[0]
    line_number = original[index].line * 2
    lines[line_number] = REFERENCE_HEADING_LINE.sub(
        lambda match: match[1] + f'<span class="{SOURCE_ANCHOR_CLASS}" id="references"></span>{label}',
        lines[line_number], count=1,
    )
    updated = "".join(lines)
    headings = list(chapter_headings(updated))
    if (headings[:index] != original[:index] or headings[index + 1:] != original[index + 1:]
            or len(headings) != len(original) or any(heading.anchor == "references" for heading in headings)):
        return text
    return updated


def legacy_heading_layout_matches(source, previous):
    """Check whether an uncheckpointed chapter can keep its localized heading IDs."""
    problems = markdown_problems(source, previous, allow_source_aliases=True)
    # Old inline styling can be damaged without changing heading placement.
    drift = set(problems) - {CHANGED_RENDERED_FENCES, CHANGED_INLINE_FORMATTING}
    if drift - {CHANGED_NESTED_MARKDOWN, CHANGED_INLINE_CODE, VISIBLE_BOLD_DELIMITERS}:
        return False

    original = markdown_inventory(source)
    localized = markdown_inventory(previous)
    old_fences, new_fences = original.rendered_fences, localized.rendered_fences
    if [(fence.section, fence.containers) for fence in old_fences] != [
        (fence.section, fence.containers) for fence in new_fences
    ]:
        return False
    if not drift:
        return True

    # Stable code in multiple sections helps verify heading positions when
    # an older draft damaged inline literals or formatted adjacent lists.
    if original.heading_levels != localized.heading_levels:
        return False

    def unique_code_positions(fences):
        counts = Counter(fence.payload for fence in fences)
        return {fence.payload: fence.section for fence in fences if counts[fence.payload] == 1}

    old_positions, new_positions = map(unique_code_positions, (old_fences, new_fences))
    shared_code = old_positions.keys() & new_positions.keys()
    return (
        len(shared_code) > len(old_fences) / 2
        and len({old_positions[payload] for payload in shared_code}) >= 2
        and all(old_positions[payload] == new_positions[payload] for payload in shared_code)
    )


def safe_heading_extension(source, previous, localized):
    """Trust old bookmarks after added headings only when code payloads prove page identity."""
    original, old, updated = map(markdown_inventory, (source, previous, localized))
    if original.heading_levels != updated.heading_levels:
        return False
    code = [fence.payload for fence in original.rendered_fences]
    if len(code) < 2 or Counter(code) != Counter(fence.payload for fence in old.rendered_fences):
        return False
    operations = difflib.SequenceMatcher(
        None, old.heading_levels, original.heading_levels, autojunk=False,
    ).get_opcodes()
    return all(tag in {"equal", "insert"} for tag, *_ in operations)


def preserve_source_heading_anchors(source, localized, *, carry_aliases=False, trailing_footer=False):
    """Keep heading IDs and optionally existing translation aliases."""
    source_lines = re.split(r"\r\n?|\n", source) if carry_aliases else ()
    source_headings = list(chapter_headings(source))
    target_headings = list(chapter_headings(localized))
    matched = target_headings[:-1] if trailing_footer else target_headings
    original_levels = [heading.level for heading in source_headings]
    target_levels = [heading.level for heading in matched]
    if original_levels == target_levels:
        aligned = list(zip(source_headings, matched))
    elif carry_aliases:
        exact = difflib.SequenceMatcher(
            None,
            [(heading.level, heading.anchor) for heading in source_headings],
            [(heading.level, heading.anchor) for heading in matched],
            autojunk=False,
        )
        exact_operations = exact.get_opcodes()
        # A renamed heading can be aligned inside otherwise exact matches.
        # Falling back to levels here can attach a prior bookmark to a newly
        # inserted sibling when several headings share the same level.
        exact_safe = all(
            tag in {"equal", "insert"} or (
                tag == "replace" and old_end - old_start == new_end - new_start
                and original_levels[old_start:old_end] == target_levels[new_start:new_end]
            )
            for tag, old_start, old_end, new_start, new_end in exact_operations
        )
        operations = exact_operations if exact_safe else difflib.SequenceMatcher(
            None, original_levels, target_levels, autojunk=False,
        ).get_opcodes()
        if any(tag not in {"equal", "insert"} and not (tag == "replace" and exact_safe)
               for tag, *_ in operations):
            return localized
        aligned = [
            (source_headings[old], matched[new])
            for tag, start, end, target_start, _ in operations if tag in {"equal", "replace"}
            for old, new in zip(range(start, end), range(target_start, target_start + end - start))
        ]
    else:
        return localized

    used = {heading.anchor for heading in target_headings} | PAGE_TEMPLATE_IDS
    # Markdown inventory tracks link destinations, but generated heading spans
    # are HTML targets. Include them so a second restore does not duplicate IDs.
    used.update(HEADING_ALIAS.findall(localized))
    raw_targets = markdown_inventory(localized).targets
    used.update(target[-1] for target in raw_targets
                if len(target) == 3 and target[1] in {"id", "name", "translation alias"})
    lines = re.split(r"(\r\n?|\n)", localized)
    for original, target in aligned:
        if original.alias_offset is None or target.alias_offset is None:
            continue
        anchors = [original.anchor]
        if carry_aliases:
            source_line = source_lines[original.line]
            offset = original.alias_offset
            while alias := HEADING_ALIAS.match(source_line, offset):
                anchors.append(alias[1])
                offset = alias.end()
        line_index = target.line * 2
        line = lines[line_index]
        index = target.alias_offset
        aliases = []
        for anchor in anchors:
            if anchor not in used:
                aliases.append(f'<span class="{SOURCE_ANCHOR_CLASS}" id="{anchor}"></span>')
                used.add(anchor)
        lines[line_index] = line[:index] + "".join(aliases) + line[index:]
    return "".join(lines)


def preserve_legacy_heading_anchors(source, previous, localized):
    """Carry bookmarks when an older chapter's usable layout can be verified."""
    if legacy_heading_layout_matches(source, previous):
        return preserve_source_heading_anchors(previous, localized, carry_aliases=True)

    source_headings = list(chapter_headings(source))
    localized_headings = list(chapter_headings(localized))
    if (not source_headings or source_headings[-1].anchor != "references"
            or [heading.level for heading in source_headings] != [heading.level for heading in localized_headings]):
        return localized

    source_end = markdown_line_offsets(source)[source_headings[-1].line]
    localized_lines = markdown_line_offsets(localized)
    footer = localized_headings[-1]
    localized_end = localized_lines[footer.line]
    footer_heading = localized[localized_end:localized_lines[footer.line + 1]]
    if footer.anchor != "references" and "references" not in HEADING_ALIAS.findall(footer_heading):
        return localized

    # Some old translations have the original body but predate the references
    # section and numbered citations. Compare the body without those additions.
    source_body = re.sub(r"<sup>(?:\[\[\d+\]\]\(#references\))+</sup>", "", source[:source_end])
    if not legacy_heading_layout_matches(source_body, previous):
        return localized

    return preserve_source_heading_anchors(previous, localized, carry_aliases=True, trailing_footer=True)


def chapter_title(text):
    """Extract a reusable chapter title without carrying generated bookmarks into the sidebar."""
    tokens = parsed_markdown(text).tokens
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.tag != "h1":
            continue
        title = tokens[index + 1].content
        offset = 0
        while alias := HEADING_ALIAS.match(title, offset):
            offset = alias.end()
        title = title[offset:].strip()
        content = MARKDOWN.parseInline(title)[0].children or ()
        if title and "\n" not in title and all(
            item.type not in {"html_inline", "image", "link_open"} for item in content
        ):
            return title
        break
    return None

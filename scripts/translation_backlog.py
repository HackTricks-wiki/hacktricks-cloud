#!/usr/bin/env python3
"""Track which English source blobs have been translated on a language branch.

The language branches do not share ancestry with master, so comparing their
Markdown contents cannot tell whether translated prose is current. Each branch
instead records the Git blob ID of every English page it has translated.
"""

import argparse
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
from collections import Counter
from errno import ENAMETOOLONG
from html import escape, unescape
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urljoin, urlsplit

from translation_matrix import MENU_LABELS, MENU_LANGUAGE_TAGS
from translation_quality import (
    CHANGED_HTML_CODE, CHANGED_INLINE_FORMATTING, CHANGED_RENDERED_FENCES, MOVED_RENDERED_FENCES, VISIBLE_BOLD_DELIMITERS,
    LANGUAGE_CODES, MARKDOWN, chapter_headings, chapter_title, check_rendered_anchor_collisions, check_rendered_sidebar, check_sidebar_script, copied_prose, copied_sentence, english_segments, ignored_prose_spans, markdown_inventory, markdown_problems, preserve_source_heading_anchors, summary_language_text, summary_parts, summary_structure,
    copied_heading_count, copied_html_table_cells, copied_reader_labels, fenced_code_blocks, fenced_code_spans, fenced_reader_label_deficit, html_code_differences, missing_markdown_blocks, suspected_english_blocks, unchanged_summary_label, wrong_language,
    PARAGRAPH_DIRECTIVES, copied_english_prose_locations, mixed_english_prose, mixed_english_prose_locations, cyrillic_prose_locations, introduces_foreign_prose, introduces_spanish_prose, spanish_prose_locations, suspected_spanish_blocks,
    ChapterHTML, malformed_tab_directive, parsed_markdown, rendered_chapter_bookmarks, rendered_chapter_main,
    translation_request_locations, unexpected_reader_script,
)

INSTALLATION_COMMENTS = {
    "af": ("Laai die jongste weergawe af", "Kies jou taal", "Behou master vir Engels",
           "Begin die houer met die pad na die bewaarplek"),
    "de": ("Lade die neueste Version herunter", "Wähle deine Sprache", "Lass master für Englisch unverändert",
           "Starte den Container mit dem Pfad zum Repository"),
    "el": ("Κατέβασε την τελευταία έκδοση", "Επίλεξε τη γλώσσα σου", "Διατήρησε το master για τα αγγλικά",
           "Εκτέλεσε το κοντέινερ με τη διαδρομή προς το αποθετήριο"),
    "es": ("Descarga la última versión", "Elige tu idioma", "Deja master para usar el inglés",
           "Inicia el contenedor con la ruta al repositorio"),
    "fr": ("Téléchargez la dernière version", "Choisissez votre langue", "Gardez master pour l’anglais",
           "Démarrez le conteneur en indiquant le chemin du dépôt"),
    "hi": ("नवीनतम संस्करण डाउनलोड करें", "अपनी भाषा चुनें", "अंग्रेज़ी के लिए master रहने दें",
           "रिपॉज़िटरी का पथ देकर कंटेनर शुरू करें"),
    "it": ("Scarica l’ultima versione", "Scegli la tua lingua", "Lascia master per l’inglese",
           "Avvia il contenitore specificando il percorso del repository"),
    "ja": ("最新版をダウンロードする", "使用する言語を選ぶ", "英語を使う場合は master のままにする",
           "リポジトリへのパスを指定してコンテナを起動する"),
    "ko": ("최신 버전 다운로드", "사용할 언어 선택", "영어를 사용하려면 master를 그대로 둡니다",
           "저장소 경로를 지정해 컨테이너를 실행합니다"),
    "pl": ("Pobierz najnowszą wersję", "Wybierz język", "Pozostaw master, aby używać angielskiego",
           "Uruchom kontener, podając ścieżkę do repozytorium"),
    "pt": ("Baixe a versão mais recente", "Escolha seu idioma", "Mantenha master para usar o inglês",
           "Inicie o contêiner informando o caminho do repositório"),
    "sr": ("Преузмите најновију верзију", "Изаберите језик", "За енглески оставите master",
           "Покрените контејнер и наведите путању до репозиторијума"),
    "sw": ("Pakua toleo jipya zaidi", "Chagua lugha yako", "Acha master ili kutumia Kiingereza",
           "Anzisha kontena kwa kutaja njia ya hazina ya msimbo"),
    "tr": ("En son sürümü indirin", "Dilinizi seçin", "İngilizce için master değerini koruyun",
           "Depo yolunu belirterek kapsayıcıyı başlatın"),
    "uk": ("Завантажте останню версію", "Виберіть мову", "Для англійської залиште master",
           "Запустіть контейнер, указавши шлях до репозиторію"),
    "vi": ("Tải phiên bản mới nhất", "Chọn ngôn ngữ", "Giữ nguyên master để dùng tiếng Anh",
           "Khởi động vùng chứa và chỉ định đường dẫn đến kho mã"),
    "zh": ("下载最新版本", "选择要使用的语言", "使用英语时保留 master",
           "指定仓库路径并启动容器"),
}
LANDING_CLONE_COMMAND = re.compile(
    r"^git clone https://github\.com/HackTricks-wiki/hacktricks(?:-cloud)?\r?$", re.M,
)
LANDING_LANGUAGE_COMMENT = re.compile(r'^# "(?P<locale>[a-z]{2})" for [^\r\n]+', re.M)
INSTALLATION_COMMENT = re.compile(
    r'^(?:# (?:(?P<download>Download latest version of hacktricks(?: cloud)?)'
    r'|(?P<choose>Select the language you want to use)'
    r'|(?P<start>Run the docker container indicating the path to the hacktricks(?:-cloud)? folder))'
    r'|(?P<export>export HT_LANG="master"[ \t]+# )Leave master for English)(?=\r?$)',
    re.M,
)


SUMMARY_PATH = "src/SUMMARY.md"
STATE_PATH = Path(".translation-source-blobs.json")
# The last Translate All run that succeeded for every language, before the
# large AWS/Azure/GCP technique PRs were merged.
INITIAL_SOURCE_REF = "b9b85d019e2997ee1ca34fea60ec38d780aa3d9b"

CLOUD_WELCOME_LINK = re.compile(
    r"\$\$external:https://book\.hacktricks\.wiki/en/welcome/"
    r"(?P<page>about-the-author|hacktricks-values-and-faq)\.html\$\$"
)
CLOUD_LANDING_FAQ = re.compile(
    r"^(?P<label>(?:- \[\d+\] )?\[[^\]\r\n]+\]\()"
    r"https://(?:app\.gitbook\.com/s/-L_2uGJGU7AVNRcqRvEi|book\.hacktricks\.wiki/en)"
    r"/welcome/hacktricks-values-and-faq(?:\.html)?\)",
    flags=re.MULTILINE,
)
REFERENCE_FOOTER = re.compile(
    r"^- \[\d+\] \[[^\]\r\n]+\]\([^\r\n]+\)[ \t]*(?P<newline>\r?\n)"
    r"(?P<gap>(?:[ \t]*\r?\n)*)(?P<include>\{\{#include (?:\./|(?:\.\./)*)banners/hacktricks-training\.md\}\})"
    r"[ \t]*(?:\r?\n[ \t]*)*\Z",
    flags=re.MULTILINE,
)


def normalize_reference_footer(source, localized):
    """Restore the blank line before a standalone training banner include."""
    original = REFERENCE_FOOTER.search(source)
    translated = REFERENCE_FOOTER.search(localized)
    if not original or not translated or not original["gap"] or translated["gap"]:
        return localized
    if original["include"] != translated["include"]:
        return localized
    for text, match in ((source, original), (localized, translated)):
        code_spans, _ = ignored_prose_spans(text)
        if any(start <= match.start("include") < end for start, end in code_spans):
            return localized
    include_start = translated.start("include")
    return localized[:include_start] + translated["newline"] + localized[include_start:]


def localize_cloud_welcome_links(summary: str, branch: str) -> str:
    """Use the translated editions of both standing Cloud welcome links."""
    if branch not in LANGUAGE_CODES:
        raise ValueError(f"Unsupported translated edition: {branch}")
    destination = rf"$$external:https://book.hacktricks.wiki/{branch}/welcome/\g<page>.html$$"
    return "".join(
        prefix + label + CLOUD_WELCOME_LINK.sub(destination, suffix, count=1) if label is not None else prefix
        for prefix, label, suffix in summary_parts(summary)
    )


def localize_cloud_landing_faq(landing: str, branch: str) -> str:
    """Point the Cloud landing page and its citation at the matching FAQ."""
    if branch not in LANGUAGE_CODES:
        raise ValueError(f"Unsupported translated edition: {branch}")
    code, _ = ignored_prose_spans(landing)
    destination = f"https://book.hacktricks.wiki/{branch}/welcome/hacktricks-values-and-faq.html"
    return CLOUD_LANDING_FAQ.sub(
        lambda match: match[0] if any(start <= match.start() < end for start, end in code)
        else f"{match['label']}{destination})",
        landing,
    )


def localize_landing_installation(landing: str, branch: str) -> str:
    """Translate comments in the landing page's own installation example."""
    comments = dict(zip(("download", "choose", "export", "start"), INSTALLATION_COMMENTS[branch]))

    def comment(match):
        return (match["export"] or "# ") + comments[match.lastgroup]

    def language_name(match):
        locale = match["locale"]
        return f'# "{locale}" — {MENU_LABELS[locale]}' if locale in LANGUAGE_CODES else match[0]

    for begin, end in fenced_code_spans(landing):
        code = landing[begin:end]
        if re.match(r"^```bash\r?\n", code) and LANDING_CLONE_COMMAND.search(code):
            translated = LANDING_LANGUAGE_COMMENT.sub(language_name, INSTALLATION_COMMENT.sub(comment, code))
            return landing[:begin] + translated + landing[end:]
    return landing


def summary_issue(source, localized, language):
    source_parts = summary_parts(source)
    localized_parts = summary_parts(localized)
    if summary_structure(source_parts) != summary_structure(localized_parts):
        return "navigation_structure"
    if any(label is not None and unchanged_summary_label(label, translation, language)
           for (_, label, _), (_, translation, _) in zip(source_parts, localized_parts)):
        return "untranslated"
    if wrong_language(summary_language_text(source_parts, localized_parts), language):
        return "wrong_language"
    return None


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def markdown_blobs(ref: str) -> dict[str, str]:
    result = {}
    for entry in git("ls-tree", "--full-tree", "-rz", ref, "--", "src").split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        path = raw_path.decode("utf-8")
        if path.endswith(".md"):
            result[path] = metadata.split()[2].decode("ascii")
    return result


def read_checkpoint(branch):
    if not git("ls-tree", "--full-tree", branch, "--", str(STATE_PATH)):
        return None
    state = json.loads(git("show", f"{branch}:{STATE_PATH}").decode("utf-8"))
    if (not isinstance(state, dict) or state.get("schema") != 1 or not isinstance(state.get("sources"), dict)
            or not isinstance(state.get("segment_outputs", {}), dict)):
        raise ValueError(f"Invalid translation state on {branch}")
    return state


def recorded_segment_outputs(branch):
    """Return {path: localized blob} for pages the segment translator wrote.

    A page counts as segment output only while its blob on the branch is
    still this one. Any later change makes the strict chapter check apply.
    """
    checkpoint = read_checkpoint(branch)
    return dict(checkpoint.get("segment_outputs", {})) if checkpoint is not None else {}


def is_segment_output(segment_outputs, path, blob):
    return bool(blob) and segment_outputs.get(path) == blob


def recorded_sources(branch: str) -> dict[str, str] | None:
    checkpoint = read_checkpoint(branch)
    return checkpoint["sources"] if checkpoint is not None else None


def checkpoint_for_update(branch, initial_ref=None):
    checkpoint = read_checkpoint(branch)
    if checkpoint is not None:
        return checkpoint["sources"], checkpoint.get("assumed_baseline")
    baseline = git("rev-parse", "--verify", f"{initial_ref or INITIAL_SOURCE_REF}^{{commit}}").decode().strip()
    return {}, baseline


def load_state(branch: str, existing_files: set[str], initial_ref=None) -> dict[str, str]:
    recorded, baseline = checkpoint_for_update(branch, initial_ref)
    # An inferred legacy baseline is sufficient for planning, but stays
    # separate from the recorded source blobs used for audits and repairs.
    legacy = {
        path: blob for path, blob in markdown_blobs(baseline).items()
        if path in existing_files and path != SUMMARY_PATH
    } if baseline else {}
    return legacy | recorded


def retry_paths(value: str) -> set[str]:
    return {path.strip() for path in re.split(r"[,\n]", value) if path.strip()}


def validate_retry_paths(source, requested):
    missing = sorted(requested - source.keys())
    if missing:
        raise SystemExit(f"Retry paths must name Markdown files in the pinned English source: {', '.join(missing)}")


def requested_chapter_paths(source, requested):
    validate_retry_paths(source, requested)
    if not requested or SUMMARY_PATH in requested:
        raise SystemExit("A chapter-only retry requires explicit chapter paths. Use navigation_only for src/SUMMARY.md.")
    return sorted(requested)


def localized_blob_id(text):
    """Return the Git blob ID that a localized page with this text has."""
    data = text.encode("utf-8") if isinstance(text, str) else text
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def merged_locations(*groups):
    """Combine {"line", "end_line"} location lists without duplicates."""
    ranges = {(item["line"], item["end_line"]) for group in groups for item in group}
    return [{"line": start, "end_line": end} for start, end in sorted(ranges)]


def chapter_validation_problems(original, localized, language, *, segment_output=False):
    """Check final localized Markdown against its current English source.

    segment_output is True only for a page that the segment translator
    assembled, unchanged since then. It restores every link by its source ID,
    so links may change order inside one block. Any other page, such as an
    older whole-page translation, keeps the English link order.
    """
    def protected_sections(text):
        return ([text[start:end] for start, end in fenced_code_spans(text, include_unfenced=True)],
                [part for part in PARAGRAPH_DIRECTIVES.findall(text) if part.startswith("{{#")])

    problems = markdown_problems(original, localized, allow_source_aliases=True, allow_code_reorder=True,
                                 allow_link_reorder=segment_output)
    if protected_sections(original) != protected_sections(localized):
        problems.append("changed Markdown code blocks or mdBook directives")
    if (copied_prose(original, localized) or copied_sentence(original, localized)
            or mixed_english_prose(original, localized, language)
            or copied_reader_labels(original, localized, language) or copied_heading_count(original, localized, language)
            or wrong_language(localized, language) or introduces_spanish_prose(original, localized, language)
            or introduces_foreign_prose(original, localized, language)
            or unexpected_reader_script(original, localized, language)):
        problems.append("untranslated or wrong-language reader text")
    if translation_request_locations(original, localized):
        problems.append("model request for source text in reader prose")
    if cyrillic_prose_locations(original, localized, language):
        problems.append("unfamiliar Cyrillic or other foreign-script text in reader prose")
    return problems


def save_rejected_chapter(language, path, localized):
    """Keep the localized chapter that failed validation for the diagnostic artifact.

    A later workflow step copies each rejected path from the checked-out
    English source when nothing was saved, so without this the artifact shows
    the English page instead of the rejected translation.
    """
    directory = os.environ.get("TRANSLATION_DIAGNOSTIC_DIR")
    parts = PurePosixPath(path).parts
    if not directory or not parts or parts[0] != "src" or ".." in parts:
        return
    try:
        target = Path(directory, language, *parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(localized, encoding="utf-8")
    except OSError as error:
        print(f"Could not save rejected chapter {path}: {error}")


def verify_requested_translations(branch, source_ref, requested):
    source = markdown_blobs(source_ref)
    chapters = requested_chapter_paths(source, requested)
    verify_requested_chapters_in_summary(chapters, branch)
    existing = markdown_blobs(branch)
    state = recorded_sources(branch) or {}
    missing = [path for path in chapters if path not in existing or state.get(path) != source[path]]
    if missing:
        raise SystemExit(f"{branch}: requested pages still pending: {', '.join(missing)}")
    texts = read_blobs(blob for path in chapters for blob in (source[path], existing[path]))
    language = branch.rsplit("/", 1)[-1]
    segment_outputs = recorded_segment_outputs(branch)
    for path in chapters:
        original, localized = texts[source[path]], texts[existing[path]]
        problems = chapter_validation_problems(
            original, localized, language,
            segment_output=is_segment_output(segment_outputs, path, existing[path]))
        if problems:
            save_rejected_chapter(language, path, localized)
            raise SystemExit(f"{branch}: {path} failed chapter validation: {', '.join(problems)}")
    print(f"{branch}: verified {len(chapters)} requested translations for {source_ref}")


def summary_chapter_path(suffix):
    if not suffix.startswith("]("):
        return None
    tokens = MARKDOWN.parseInline("[chapter" + suffix)[0].children or ()
    href = next((token.attrGet("href") for token in tokens if token.type == "link_open"), "")
    destination = urlsplit(href)
    if destination.path and not (destination.scheme or destination.netloc or destination.query or destination.fragment):
        return posixpath.normpath(posixpath.join("src", unquote(destination.path)))
    return None


def sidebar_chapters(summary):
    return [path for _, label, suffix in summary_parts(summary)
            if label is not None and (path := summary_chapter_path(suffix)) is not None
            and path.startswith("src/") and path.endswith(".md")]


def verify_planned_repairs(branch, source_ref, initial_ref, repair_file, rejected=frozenset()):
    """Fail when a chapter planned for repair still fails chapter validation.

    Deferred chapters are only reported. They are not translated in this run,
    so they cannot fail it. Rejected chapters failed translation in this run
    and kept their old translation; the workflow reports them after
    publishing the other chapters.
    """
    report = json.loads(repair_file.read_text(encoding="utf-8"))
    planned = {row["path"] for row in report["pages"] if row["repair"] == "this run"} - set(rejected)
    if not planned:
        return
    source = markdown_blobs(source_ref)
    existing = markdown_blobs(branch)
    state = load_state(branch, existing.keys(), initial_ref)
    scope = {path: blob for path, blob in source.items() if path in planned}
    failures = outdated_chapters(scope, existing, state)
    failures.update(invalid_current_chapters(branch, scope, existing, state,
                                             segment_outputs=recorded_segment_outputs(branch)))
    for path, problems in failures.items():
        raise SystemExit(f"{branch}: {path} failed chapter validation: {', '.join(problems)}")
    print(f"{branch}: {len(planned)} repaired chapters pass chapter validation")


def known_rejects(path):
    """Read the chapters the translator rejected in this run, if any."""
    return set(file_list(str(path))) if path and Path(path).is_file() else set()


def verify_pending_after_rejects(branch, paths, rejected):
    """Allow only the rejected chapters to stay pending after a batch.

    A rejected chapter keeps its current translation on the branch. A new
    chapter has no translation yet, so the sidebar cannot link to it.
    """
    if remaining := [path for path in paths if path not in rejected]:
        raise SystemExit(f"{branch}: {len(remaining)} pages still pending; first: {remaining[:10]}")
    if rejected:
        summary = git("show", f"{branch}:{SUMMARY_PATH}").decode("utf-8")
        verify_sidebar_files(branch, set(sidebar_chapters(summary)), markdown_blobs(branch).keys())
        print(f"{branch}: {len(rejected)} rejected pages stay pending; the job reports them after publishing")


def verify_full_sidebar_plan(branch, source, english_sidebar_chapters, planned):
    """Check the files mdBook will open after a full translation plan."""
    scheduled = set(planned)
    if SUMMARY_PATH in scheduled:
        linked = english_sidebar_chapters
    else:
        summary = git("show", f"{branch}:{SUMMARY_PATH}").decode("utf-8")
        linked = set(sidebar_chapters(summary))
    # The last batch removes files no longer present in the pinned source tree.
    available = source.keys() & (markdown_blobs(branch).keys() | scheduled)
    verify_sidebar_files(branch, linked, available)


def verify_sidebar_files(branch, linked, available):
    if missing := sorted(set(linked) - available):
        raise SystemExit(
            f"{branch}: mdBook sidebar requires chapters unavailable after this translation plan:\n"
            + "\n".join(missing)
        )


def verify_requested_chapters_in_summary(chapters, branch, *, check_build=False):
    summary = git("show", f"{branch}:{SUMMARY_PATH}").decode("utf-8")
    linked = sidebar_chapters(summary)
    orphaned = set(chapters).difference(linked)
    if orphaned:
        raise SystemExit(f"Requested chapters must be linked in the localized sidebar: {', '.join(sorted(orphaned))}")
    destinations = Counter(chapter_html_path(path) for path in linked)
    if any(destinations[chapter_html_path(path)] != 1 for path in chapters):
        raise SystemExit("Requested chapters must have unique rendered paths in the localized sidebar")
    if check_build:
        # Chapter retries add the requested files and retain the rest of the language tree.
        verify_sidebar_files(branch, linked, markdown_blobs(branch).keys() | set(chapters))


def chapter_html_path(chapter):
    relative = Path(chapter).relative_to("src")
    return (relative.with_name("index.html") if relative.name == "README.md"
            else relative.with_suffix(".html"))


RUST_PLAYGROUND_EXCLUSIONS = frozenset({"ignore", "noplayground", "noplaypen"})
RUST_INNER_ATTRIBUTES = re.compile(r"(?:^[ \t]*#!\[.*(?:\n|$)|^\s*)*", re.M)
RUST_HIDDEN_PREFIX = re.compile(r"^([^\S\n]*)#(?: |(?=#|$))", re.M)


def rendered_fence_code(info, text):
    """Return the literal mdBook 0.5.3 renders with the books' code settings."""
    classes = re.findall(r"[^ \t,]+", info)
    if classes[:1] == ["rust"] and text:
        options = set(classes[1:])
        runnable = not options & RUST_PLAYGROUND_EXCLUSIONS or "mdbook-runnable" in options
        if runnable and "fn main" not in text and "quick_main!" not in text:
            attributes = RUST_INNER_ATTRIBUTES.match(text)[0]
            if not attributes.strip():
                attributes = ""
            body = text[len(attributes):]
            if body and not body.endswith("\n"):
                body += "\n"
            text = f"#![allow(unused)]\n{attributes}fn main() {{\n{body}}}"
        text = RUST_HIDDEN_PREFIX.sub(r"\1", text)
    else:
        prefix = next((option[len("hidelines="):] for option in classes[1:]
                       if option.startswith("hidelines=")), None)
        if prefix:
            lines = []
            for line in text.split("\n"):
                body = line.lstrip()
                lines.append(line[:len(line)-len(body)] + body.removeprefix(prefix))
            text = "\n".join(lines)
    return text.rstrip("\n")


def code_literal_counts(literals):
    counts = Counter()
    for (tag, text), count in literals.items():
        counts[(tag, text.rstrip("\n") if tag == "pre" else text)] += count
    return counts


def check_rendered_code(source, main):
    tokens = parsed_markdown(source).tokens
    expected_fences = Counter(("pre", rendered_fence_code(token.info, token.content))
                              for token in tokens if token.type == "fence")
    expected_indented = Counter(("pre", token.content.rstrip("\n")) for token in tokens
                                if token.type == "code_block")
    expected_inline = Counter(("code", child.content) for token in tokens for child in token.children or ()
                              if child.type == "code_inline")
    expected_html = code_literal_counts(markdown_inventory(source).html_code) if re.search(
        r"<(?:code|pre)\b", source, re.I,
    ) else Counter()
    if not (expected_fences or expected_indented or expected_inline or expected_html):
        return

    parser = ChapterHTML(capture_code=True)
    parser.feed(main)
    parser.close()
    rendered = code_literal_counts(parser.code_literals)
    if missing := expected_fences - rendered:
        raise ValueError(f"{sum(missing.values())} fenced code examples are missing or changed in rendered HTML")
    remaining = rendered - expected_fences
    if missing := expected_indented - remaining:
        raise ValueError(f"{sum(missing.values())} indented code examples are missing or changed in rendered HTML")
    remaining -= expected_indented
    if missing := expected_inline - remaining:
        raise ValueError(f"{sum(missing.values())} inline code spans are missing or changed in rendered HTML")
    if missing := expected_html - (remaining - expected_inline):
        raise ValueError(f"{sum(missing.values())} raw HTML code examples are missing or changed in rendered HTML")


def rendered_image_path(src, page):
    if not src:
        return None
    try:
        url = urlsplit(src)
    except ValueError:
        return None
    if url.scheme or url.netloc or not url.path:
        return None
    path = unquote(url.path)
    if path.startswith("/"):
        path = path.lstrip("/")
    else:
        path = posixpath.join(page.parent.as_posix(), path)
    path = posixpath.normpath(path)
    return path if path.startswith("images/") else None


def tracked_image_paths(ref):
    tree = git("ls-tree", "--full-tree", "-r", "--name-only", "-z", ref, "--", "src/images")
    return {path.removeprefix("src/") for path in tree.decode("utf-8").split("\0") if path}


def local_image_references(source, page):
    references = Counter()
    if "![" not in source and not re.search(r"<img\b", source, re.I):
        return references
    for key, count in markdown_inventory(source).targets.items():
        if (key[0] == "image" or key[:2] == ("img", "src")) and (path := rendered_image_path(key[-1], page)):
            references[path] += count
    return references


def verify_planned_source(branch, source, chapters, *, source_ref=None):
    # Chapter retries copy newly referenced English images into the localized branch.
    texts = read_blobs(source[path] for path in chapters)
    invalid_tabs = [
        f"{path}: {problem}"
        for path in chapters
        if (problem := malformed_tab_directive(texts[source[path]]))
    ]
    if invalid_tabs:
        raise SystemExit(f"{branch}: fix unbalanced mdBook tabs in the English source before translation.\n"
                         + "\n".join(invalid_tabs))

    references = {
        path: local_image_references(texts[source[path]], chapter_html_path(path))
        for path in chapters
    }
    if not any(references.values()):
        return
    assets = tracked_image_paths(source_ref or branch)
    missing = [
        f"{chapter}: {image}"
        for chapter, images in references.items()
        for image in sorted(images.keys() - assets)
    ]
    if missing:
        guidance = "Fix the image references or commit their assets to the English source."
        raise SystemExit(f"{branch}: cannot publish with missing local images. {guidance}\n" + "\n".join(missing))


def check_rendered_images(source, main, page, book_dir):
    expected = local_image_references(source, page)
    if not expected:
        return

    parser = ChapterHTML()
    parser.feed(main)
    parser.close()
    rendered = Counter()
    for key, count in parser.targets.items():
        if key[:2] == ("img", "src") and (path := rendered_image_path(key[-1], page)):
            rendered[path] += count
    if missing := expected - rendered:
        raise ValueError(f"{sum(missing.values())} local image references are missing or changed in rendered HTML")
    missing_files = 0
    for path in expected:
        try:
            missing_files += not (book_dir / path).is_file()
        except OSError as exc:
            if exc.errno != ENAMETOOLONG:
                raise
            missing_files += 1
    if missing_files:
        raise ValueError(f"{missing_files} local images are missing from the rendered book")


class RejectedRenderedChapter(SystemExit):
    """One rendered chapter does not match its Markdown source."""


def check_rendered_chapter(page, chapter, book_dir, language):
    markup = (book_dir / page).read_text(encoding="utf-8")
    try:
        main = rendered_chapter_main(markup)
    except ValueError as exc:
        raise RejectedRenderedChapter(f"{page}: {exc}") from exc
    if not main.strip():
        raise RejectedRenderedChapter(f"{page}: rendered chapter has no main content")
    html = ChapterHTML()
    html.feed(markup)
    html.close()
    if html.language not in {language, MENU_LANGUAGE_TAGS.get(language, language)}:
        raise RejectedRenderedChapter(f"{page}: expected rendered chapter language {language}, got {html.language!r}")
    source = Path(chapter).read_text(encoding="utf-8")
    try:
        check_rendered_code(source, main)
        check_rendered_images(source, main, page, book_dir)
    except ValueError as exc:
        raise RejectedRenderedChapter(f"{page}: {exc}") from exc
    title = chapter_title(source)
    if title:
        heading = re.search(r"<h1\b[^>]*>(.*?)</h1\s*>", main, re.I | re.S)
        if not heading or heading_text(heading[1]) != heading_text(MARKDOWN.renderInline(title)):
            raise RejectedRenderedChapter(f"{page}: rendered heading does not match {chapter}")


def rendered_chapter_paths(chapters, book_dir, branch, rejected=None):
    """Check rendered chapters against their Markdown.

    Without ``rejected``, the first bad chapter stops the run. With a list,
    each chapter whose own rendered page is wrong is added to it and left out
    of the result, so a retry can publish the other chapters. Missing or
    duplicate pages and anchor collisions between pages still stop the run.
    """
    paths = {}
    for chapter in chapters:
        page = chapter_html_path(chapter)
        rendered = book_dir / page
        if not rendered.is_file() or rendered.stat().st_size == 0 or page in paths:
            raise SystemExit(f"Requested chapter must have a nonempty, unique rendered page: {chapter}")
        paths[page] = chapter
    try:
        check_rendered_anchor_collisions(book_dir, paths)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    language = branch.rsplit("/", 1)[-1]
    accepted = []
    for page, chapter in paths.items():
        try:
            check_rendered_chapter(page, chapter, book_dir, language)
        except RejectedRenderedChapter as exc:
            if rejected is None:
                raise
            print(exc, file=sys.stderr)
            rejected.append(chapter)
        else:
            accepted.append(page)
    return accepted


def record_rejected_chapters(rejected_file, chapters):
    """Append rejected chapter paths once, keeping earlier entries."""
    existing = rejected_file.read_text(encoding="utf-8").splitlines() if rejected_file.is_file() else []
    new = [chapter for chapter in dict.fromkeys(chapters) if chapter not in existing]
    if new:
        with rejected_file.open("a", encoding="utf-8") as report:
            for chapter in new:
                report.write(chapter + "\n")


def heading_text(fragment):
    text = unescape(re.sub(r"<[^>]+>", "", fragment))
    # mdBook applies smart punctuation to reader text. Code is checked separately.
    punctuation = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "--", "—": "---", "…": "..."})
    return " ".join(text.translate(punctuation).split())


def broken_chapter_fragments(markup):
    """Count unresolved fragment-only links in the chapter's reader content."""
    chapter = ChapterHTML()
    chapter.feed(rendered_chapter_main(markup))
    chapter.close()
    page = ChapterHTML()
    page.feed(markup)
    page.close()
    targets = {ident for _, kind, ident in page.targets if kind in {"id", "name", "translation alias"}}
    broken = Counter()
    for (tag, attribute, href), count in chapter.targets.items():
        href = href.strip()
        if tag != "a" or attribute != "href" or not href.startswith("#"):
            continue
        fragment = href[1:]
        # Text-fragment directives are resolved against the rendered text by the browser.
        if not fragment or ":~:" in fragment:
            continue
        decoded = unquote(fragment)
        if decoded.lower() != "top" and fragment not in targets and decoded not in targets:
            broken[decoded] += count
    return broken


def rendered_chapter_image_keys(markup, page, language):
    """Resolve in-book image URLs to the keys used by the production bucket."""
    html = ChapterHTML()
    html.feed(rendered_chapter_main(markup))
    html.close()
    chapter_url = f"/{language}/{page.as_posix()}"
    prefixes = ("images/", f"{language}/images/")
    keys = set()
    for tag, kind, src in html.targets:
        if tag != "img" or kind != "src" or not src:
            continue
        try:
            url = urlsplit(urljoin(chapter_url, src))
        except ValueError:
            continue
        if not (url.scheme or url.netloc):
            key = posixpath.normpath(unquote(url.path)).lstrip("/")
            if key.startswith(prefixes):
                keys.add(key)
    return keys


RENDERED_HEADING = re.compile(r"<(?P<tag>h[1-6])\b[^>]*>.*?</(?P=tag)\s*>", re.I | re.S)


def rendered_heading_locations(markup):
    """Map each heading's level and ordinal to its insertion point and IDs."""
    main = re.search(r"<main\b[^>]*>(.*?)</main\s*>", markup, re.I | re.S)
    if main is None:
        raise ValueError("Rendered chapter has no main content")
    counts = Counter()
    locations = {}
    identifiers = {}
    for heading in RENDERED_HEADING.finditer(main[1]):
        level = heading["tag"].lower()
        counts[level] += 1
        key = level, counts[level]
        locations[key] = main.start(1) + heading.start() + heading[0].index(">") + 1
        parsed = ChapterHTML()
        parsed.feed(heading[0])
        parsed.close()
        for _, kind, ident in parsed.targets:
            if kind in {"id", "name", "translation alias"} and ident:
                identifiers[ident] = key
    return locations, identifiers, main.start(1)


def repair_missing_published_bookmarks(before, after, source):
    """Carry published IDs into the Markdown and this run's rendered page."""
    missing = rendered_chapter_bookmarks(before) - rendered_chapter_bookmarks(after)
    if not missing:
        return source, after
    _, old_ids, _ = rendered_heading_locations(before)
    rendered_positions, _, main_start = rendered_heading_locations(after)
    counts = Counter()
    source_positions = {}
    for heading in chapter_headings(source):
        counts[heading.level] += 1
        if heading.alias_offset is not None:
            source_positions[(heading.level, counts[heading.level])] = (heading.line, heading.alias_offset)
    rendered_counts = Counter(level for level, _ in rendered_positions)
    source_insertions = {}
    rendered_insertions = {}
    for ident in sorted(missing):
        key = old_ids.get(ident)
        # Includes can add rendered headings that are absent from this file's
        # Markdown; their ordinals cannot safely identify a source heading.
        if (key not in source_positions or key not in rendered_positions
                or rendered_counts[key[0]] != counts[key[0]]):
            key = None
        source_insertions.setdefault(key, []).append(ident)
        rendered_insertions.setdefault(key, []).append(ident)

    lines = source.splitlines(keepends=True)
    for key, ids in source_insertions.items():
        if key is None:
            continue
        line_number, offset = source_positions[key]
        line = lines[line_number]
        aliases = "".join(
            f'<span class="translation-source-anchor" id="{escape(ident, quote=True)}"></span>'
            for ident in ids
        )
        lines[line_number] = line[:offset] + aliases + line[offset:]
    repaired_source = "".join(lines)
    if None in source_insertions:
        aliases = "".join(
            f'<span class="translation-source-anchor" id="{escape(ident, quote=True)}"></span>\n'
            for ident in source_insertions[None]
        )
        repaired_source = aliases + "\n" + repaired_source
    repaired_after = after
    for key, ids in sorted(rendered_insertions.items(), key=lambda item: rendered_positions.get(item[0], main_start), reverse=True):
        offset = rendered_positions.get(key, main_start)
        aliases = "".join(
            f'<span class="translation-source-anchor" id="{escape(ident, quote=True)}"></span>'
            for ident in ids
        )
        repaired_after = repaired_after[:offset] + aliases + repaired_after[offset:]
    remaining = rendered_chapter_bookmarks(before) - rendered_chapter_bookmarks(repaired_after)
    if remaining:
        raise ValueError(f"Could not restore published bookmarks: {', '.join(sorted(remaining))}")
    return repaired_source, repaired_after


def check_published_chapter_bookmarks(book_dir, pages, bucket, language, source_by_page=None):
    """Check bookmarks, same-page links and new image references before upload."""
    checked_images = set()
    with TemporaryDirectory() as directory:
        published = Path(directory) / "published.html"
        for page in pages:
            key = f"{language}/{page.as_posix()}"
            result = subprocess.run([
                "aws", "s3api", "get-object", "--bucket", bucket, "--key", key, str(published),
            ], capture_output=True, text=True)
            if result.returncode and "(NoSuchKey)" not in result.stderr:
                raise SystemExit(f"{key}: could not read the published chapter: {result.stderr.strip()}")
            before = None if result.returncode else published.read_text(encoding="utf-8")
            after = (book_dir / page).read_text(encoding="utf-8")
            source_path = None
            repaired_source = None
            try:
                if before is not None:
                    missing = rendered_chapter_bookmarks(before) - rendered_chapter_bookmarks(after)
                    if missing:
                        chapter = source_by_page.get(page) if source_by_page else None
                        if chapter is None:
                            raise RejectedPublishedChapter(f"{key}: source Markdown is required to restore published bookmarks")
                        source_path = Path(chapter)
                        repaired_source, after = repair_missing_published_bookmarks(
                            before, after, source_path.read_text(encoding="utf-8"),
                        )
                existing = broken_chapter_fragments(before) if before is not None else Counter()
                introduced = broken_chapter_fragments(after) - existing
                old_images = rendered_chapter_image_keys(before, page, language) if before is not None else set()
                new_images = rendered_chapter_image_keys(after, page, language) - old_images
            except ValueError as exc:
                raise RejectedPublishedChapter(f"{key}: {exc}") from exc
            if introduced:
                names = ", ".join(repr(fragment) for fragment in sorted(introduced))
                raise RejectedPublishedChapter(f"{key}: new broken links to same-page bookmarks: {names}")
            for image in sorted(new_images - checked_images):
                metadata = subprocess.run([
                    "aws", "s3api", "head-object", "--bucket", bucket, "--key", image,
                    "--query", "ContentLength", "--output", "text",
                ], capture_output=True, text=True)
                if metadata.returncode:
                    raise RejectedPublishedChapter(f"{key}: could not verify published image {image!r}: {metadata.stderr.strip()}")
                size = metadata.stdout.strip()
                if not size.isdecimal() or int(size) == 0:
                    raise RejectedPublishedChapter(f"{key}: published image {image!r} has no content")
                checked_images.add(image)
            if repaired_source is not None:
                source_path.write_text(repaired_source, encoding="utf-8")
                (book_dir / page).write_text(after, encoding="utf-8")
                print(f"{key}: restored {len(missing)} published bookmarks in Markdown and rendered HTML", file=sys.stderr)


class RejectedPublishedChapter(SystemExit):
    """A specific rendered chapter is unsafe to replace in the published book."""


def publishable_chapter_paths(book_dir, chapters, pages, bucket, language, rejected_file=None):
    """Keep valid retry pages publishable when another page fails its guard."""
    source_by_page = {chapter_html_path(chapter): chapter for chapter in chapters}
    if rejected_file is None:
        check_published_chapter_bookmarks(book_dir, pages, bucket, language, source_by_page)
        return pages
    accepted = []
    rejected = []
    for page in pages:
        try:
            check_published_chapter_bookmarks(book_dir, [page], bucket, language, source_by_page)
        except RejectedPublishedChapter as exc:
            print(exc, file=sys.stderr)
            rejected.append(source_by_page[page])
        else:
            accepted.append(page)
    record_rejected_chapters(rejected_file, rejected)
    return accepted


def read_blobs(blob_ids):
    """Read many blobs with one Git process, with no checkout."""
    ids = sorted(set(blob_ids))
    if not ids:
        return {}
    raw = subprocess.check_output(
        ["git", "cat-file", "--batch"], input=("\n".join(ids) + "\n").encode("ascii")
    )
    stream = BytesIO(raw)
    result = {}
    for blob in ids:
        header = stream.readline().split()
        if len(header) != 3 or header[0].decode("ascii") != blob or header[1] != b"blob":
            raise RuntimeError(f"Cannot read translation blob {blob}")
        result[blob] = stream.read(int(header[2])).decode("utf-8", errors="replace")
        stream.read(1)  # The delimiter after the blob.
    return result


def english_history(source_ref):
    return set(git("rev-list", "--objects", "--no-object-names", source_ref, "--", "src").decode("ascii").splitlines())


def verified_source_blobs(branch, source, existing, historical_blobs):
    return {
        path: blob for path, blob in (recorded_sources(branch) or {}).items()
        if path in source and path in existing and blob in historical_blobs
    }


def audit(branch, source, existing, historical_blobs, *, detailed=False, include_partial=False, checkpoint_ref=None):
    missing = sorted(source.keys() - existing.keys())
    paths = sorted(source.keys() & existing.keys())
    comparable = (
        verified_source_blobs(checkpoint_ref or branch, source, existing, historical_blobs)
        if detailed or include_partial else {}
    )
    texts = read_blobs(
        [blob for path in paths for blob in (source[path], existing[path])]
        + list(comparable.values())
    )
    language = branch.rsplit('/', 1)[-1]
    copied, language_mismatches, navigation, partial = [], [], [], []
    structural_review = {}
    missing_block_details = {}
    english_review = {}
    partial_locations = {}
    spanish_review = {}
    spanish_locations = {}
    cyrillic_locations = {}
    request_locations = {}
    reader_label_review = {}
    html_cell_review = {}
    heading_review = {}
    fenced_label_review = {}
    rendered_fence_details = {}
    html_code_details = {}
    missing_local_images = {}
    image_files = tracked_image_paths(checkpoint_ref or branch) if detailed else set()
    footer_spacing = []
    for path in paths:
        original, localized = texts[source[path]], texts[existing[path]]
        review_source = texts[comparable[path]] if path in comparable else original
        if path == SUMMARY_PATH:
            issue = summary_issue(original, localized, language)
            if issue == "navigation_structure":
                navigation.append(path)
                if existing[path] in historical_blobs:
                    copied.append(path)
            elif issue == "untranslated":
                copied.append(path)
            elif issue == "wrong_language":
                language_mismatches.append(path)
            continue
        if copied_prose(original, localized, majority=True) or (
            existing[path] in historical_blobs and english_segments(localized)
        ):
            copied.append(path)
        elif english_segments(original) and wrong_language(localized, language):
            language_mismatches.append(path)
        elif (detailed or include_partial) and (copied_prose(review_source, localized) or copied_sentence(review_source, localized)
                                                or mixed_english_prose(review_source, localized, language)):
            partial.append(path)
            if detailed:
                if locations := merged_locations(copied_english_prose_locations(review_source, localized),
                                                 mixed_english_prose_locations(review_source, localized, language)):
                    partial_locations[path] = locations
        elif detailed and language in LANGUAGE_CODES:
            count = suspected_english_blocks(localized)
            if count:
                english_review[path] = count
        if include_partial and not detailed and review_source != localized:
            if headings := copied_heading_count(review_source, localized, language):
                heading_review[path] = headings
            # Final chapter validation rejects copied table headers, disclosure
            # labels and alt text, so a chapter that still has them must be
            # planned again even when its English source has not changed.
            if labels := copied_reader_labels(review_source, normalize_reference_footer(review_source, localized), language):
                reader_label_review[path] = labels
        if detailed:
            missing_images = local_image_references(localized, chapter_html_path(path)).keys() - image_files
            if missing_images:
                missing_local_images[path] = sorted(missing_images)
        if detailed and review_source != localized:
            normalized = normalize_reference_footer(review_source, localized)
            spanish_blocks = suspected_spanish_blocks(normalized, language, include_mixed_sentences=True)
            if spanish_blocks:
                spanish_review[path] = spanish_blocks
                spanish_locations[path] = spanish_prose_locations(localized, language)
            if locations := cyrillic_prose_locations(review_source, localized, language):
                cyrillic_locations[path] = locations
            if locations := translation_request_locations(review_source, localized):
                request_locations[path] = locations
            labels = copied_reader_labels(review_source, normalized, language)
            if labels:
                reader_label_review[path] = labels
            if cells := copied_html_table_cells(review_source, normalized):
                html_cell_review[path] = cells
            headings = copied_heading_count(review_source, normalized, language)
            if headings:
                heading_review[path] = headings
            if normalized != localized:
                footer_spacing.append(path)
            problems = markdown_problems(review_source, normalized, allow_source_aliases=True)
            if problems:
                structural_review[path] = problems
                reference = {
                    "comparison_source": "recorded_english" if path in comparable else "current_english",
                    "source_blob": comparable.get(path, source[path]),
                }
                if CHANGED_RENDERED_FENCES in problems or MOVED_RENDERED_FENCES in problems:
                    rendered_fence_details[path] = reference | {
                        "literal_fences_match": fenced_code_blocks(review_source) == fenced_code_blocks(normalized),
                    }
                if CHANGED_HTML_CODE in problems:
                    html_code_details[path] = reference | html_code_differences(review_source, normalized)
                fenced_labels = fenced_reader_label_deficit(review_source, normalized)
                if fenced_labels:
                    fenced_label_review[path] = fenced_labels
                missing_blocks = missing_markdown_blocks(review_source, normalized)
                if missing_blocks:
                    missing_block_details[path] = reference | {"missing": missing_blocks}
    report = {
        "missing": missing, "untranslated": copied, "wrong_language": language_mismatches,
        "navigation_structure": navigation,
    }
    if detailed or include_partial:
        report["partly_untranslated"] = partial
        report["untranslated_headings"] = heading_review
        report["untranslated_reader_labels"] = reader_label_review
    if detailed:
        report.update(
            source_advanced=sorted(path for path, blob in comparable.items() if source[path] != blob),
            checkpoint_unverified=sorted(set(paths) - comparable.keys()),
            partly_untranslated_locations=partial_locations,
            english_prose_review=english_review,
            spanish_prose_review=spanish_review,
            spanish_prose_locations=spanish_locations,
            cyrillic_prose_locations=cyrillic_locations,
            translation_request_locations=request_locations,
            untranslated_reader_labels=reader_label_review,
            copied_html_table_cells=html_cell_review,
            reader_labels_in_fences=fenced_label_review,
            rendered_fence_details=rendered_fence_details,
            html_code_details=html_code_details,
            missing_local_images=missing_local_images,
            reference_footer_spacing=footer_spacing,
            structural_review=structural_review,
            missing_block_details=missing_block_details,
        )
    return report


def planned_paths(source, state, findings, extras=()):
    planned_findings = ("missing", "untranslated", "partly_untranslated", "untranslated_headings",
                        "untranslated_reader_labels",
                        "wrong_language", "navigation_structure")
    repairs = {path for category in planned_findings for path in findings.get(category, ())}
    paths = (
        path for path, blob in source.items()
        if state.get(path) != blob or path in repairs or path in extras
    )
    return sorted(paths, key=lambda path: (path == SUMMARY_PATH, path))


UNTRANSLATED_READER_TEXT = "untranslated or wrong-language reader text"
EMPHASIS_PROBLEMS = frozenset({CHANGED_INLINE_FORMATTING, VISIBLE_BOLD_DELIMITERS})


def validation_checker_id():
    """Identify the chapter checks, so cached results expire when they change."""
    digest = hashlib.sha256()
    for name in ("translation_backlog.py", "translation_quality.py"):
        digest.update(Path(__file__).with_name(name).read_bytes())
    return digest.hexdigest()[:16]


def load_repair_history(path):
    """Read the repair history that the workflow keeps between runs.

    It counts how often each invalid chapter was planned for repair, and
    caches validation results by English and localized blob. A missing file
    starts a new history, and a change to the chapter checks clears the
    cached results. An unreadable history stops the plan: starting over would
    select the same failing repairs again.
    """
    path = Path(path)
    if not path.exists():
        return {"attempts": {}, "checked": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SystemExit(f"Cannot read the repair history {path}: {error}") from error
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise SystemExit(f"Unsupported repair history format in {path}")
    attempts = {
        page: count for page, count in (data.get("attempts") or {}).items()
        if isinstance(page, str) and isinstance(count, int) and count > 0
    }
    checked = data.get("checked") if data.get("checker") == validation_checker_id() else None
    return {"attempts": attempts, "checked": checked if isinstance(checked, dict) else {}}


def save_repair_history(path, history):
    Path(path).write_text(json.dumps({
        "schema": 1, "checker": validation_checker_id(),
        "attempts": dict(sorted(history["attempts"].items())), "checked": history["checked"],
    }, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def invalid_current_chapters(branch, source, existing, state, checked=None, segment_outputs=None):
    """Return {path: problems} for current translations that fail chapter validation.

    A chapter is current when the branch recorded the English blob that is in
    the source today, so the normal plan never translates it again. Earlier
    runs published some of these chapters before today's checks existed, and
    those defects stayed published. Checking them here lets the plan repair
    them.
    """
    language = branch.rsplit("/", 1)[-1]
    current = sorted(
        path for path, blob in source.items()
        if path != SUMMARY_PATH and path in existing and state.get(path) == blob
    )
    # Checking a whole book takes minutes, so reuse earlier results for
    # unchanged English and localized pages and keep only those still used.
    cache = dict(checked or {})
    segment = {path: is_segment_output(segment_outputs or {}, path, existing[path]) for path in current}
    keys = {path: f"{source[path]}:{existing[path]}" + (":segment" if segment[path] else "") for path in current}
    unchecked = [path for path in current if keys[path] not in cache]
    texts = read_blobs(blob for path in unchecked for blob in (source[path], existing[path]))
    for path in unchecked:
        cache[keys[path]] = chapter_validation_problems(texts[source[path]], texts[existing[path]], language,
                                                        segment_output=segment[path])
    if checked is not None:
        checked.clear()
        checked.update({key: cache[key] for key in keys.values()})
    return {path: cache[keys[path]] for path in current if cache[keys[path]]}


OUTDATED_TRANSLATION = "English source changed since this translation"


def outdated_chapters(source, existing, state):
    """Return {path: problems} for translated chapters of an older English version."""
    return {
        path: [OUTDATED_TRANSLATION] for path, blob in source.items()
        if path != SUMMARY_PATH and path in existing and state.get(path) != blob
    }


def repair_priority(item):
    """Repair wrong-language text first and dropped emphasis last."""
    path, problems = item
    if UNTRANSLATED_READER_TEXT in problems:
        return 0, path
    return (2 if set(problems) <= EMPHASIS_PROBLEMS else 1), path


def select_repairs(invalid, planned, limit, attempts=None):
    """Split invalid current chapters into this run's repairs and a deferred backlog.

    Chapters planned fewer times come first, so a repair that keeps failing
    moves behind the others instead of filling every run.
    """
    attempts = attempts or {}
    candidates = sorted(
        ((path, problems) for path, problems in invalid.items() if path not in planned),
        key=lambda item: (attempts.get(item[0], 0), *repair_priority(item)),
    )
    return dict(candidates[:limit]), dict(candidates[limit:])


def write_repair_report(path, language, selected, deferred):
    rows = [{"path": page, "problems": problems, "repair": "this run"} for page, problems in selected.items()]
    rows += [{"path": page, "problems": problems, "repair": "deferred"} for page, problems in deferred.items()]
    Path(path).write_text(
        json.dumps({"language": language, "selected": len(selected), "deferred": len(deferred), "pages": rows},
                   ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


def report_repair_backlog(language, selected, deferred):
    """Print the backlog so a green job does not hide pages that still fail validation."""
    message = (f"{language}: {len(selected) + len(deferred)} current translated pages fail chapter validation; "
               f"{len(selected)} are planned for repair in this run and {len(deferred)} wait for a later run")
    print(f"::warning::{message}" if deferred else message)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and (selected or deferred):
        with open(summary, "a", encoding="utf-8") as report:
            report.write(f"- {message}. The validation-backlog artifact lists each page.\n")


def changed_markdown(push_range):
    before, after = map(markdown_blobs, push_range)
    return {path for path, blob in after.items() if before.get(path) != blob}


def pending(branch: str, source_ref: str, extras: set[str], initial_ref=None, *,
            requested=frozenset(), push_range=None, repair_limit=0, repairs=None,
            repair_history=None) -> list[str]:
    """Return the chapters to translate.

    With repair_limit, the plan also adds up to that many current chapters
    that fail chapter validation, from the whole book even for a push. The
    caller can pass a dict as repairs to receive the selected and deferred
    chapters with their problems. A repair_history from load_repair_history
    rotates repeated repairs and caches validation results; pending()
    updates it for the next run.
    """
    all_source = markdown_blobs(source_ref)
    validate_retry_paths(all_source, requested)
    source = all_source
    if push_range is not None:
        changed = changed_markdown(push_range)
        source = {path: blob for path, blob in source.items() if path in changed}
    existing = markdown_blobs(branch)
    if push_range is not None:
        # A narrow push still needs the CURRENT sidebar structure. Earlier
        # cancelled/rejected runs can leave missing links or old ordering even
        # when this push changes only prose. Plan that repair before the strict
        # build gate, and include chapters required by the repaired sidebar.
        summary = git("show", f"{branch}:{SUMMARY_PATH}").decode("utf-8")
        current_summary = git("show", f"{source_ref}:{SUMMARY_PATH}").decode("utf-8")
        linked = set(sidebar_chapters(summary))
        if (linked - all_source.keys()
                or summary_structure(summary_parts(summary)) != summary_structure(summary_parts(current_summary))):
            source[SUMMARY_PATH] = all_source[SUMMARY_PATH]
        if SUMMARY_PATH in source:
            linked = set(sidebar_chapters(current_summary))
        for path in (linked & all_source.keys()) - existing.keys():
            source[path] = all_source[path]
    state = load_state(branch, existing.keys(), initial_ref)
    planned = []
    if source:
        findings = audit(branch, source, existing, english_history(source_ref), include_partial=True)
        planned = planned_paths(source, state, findings, extras | requested)
    if repair_limit:
        history = repair_history if repair_history is not None else {"attempts": {}, "checked": None}
        invalid = invalid_current_chapters(branch, all_source, existing, state, history["checked"],
                                           recorded_segment_outputs(branch))
        # A push plans only its own changes. A chapter whose English changed in
        # an earlier push that rejected or cancelled its translation keeps the
        # old translation, so the repairs catch it up from the whole book.
        invalid.update(outdated_chapters(all_source, existing, state))
        attempts = history["attempts"]
        selected, deferred = select_repairs(invalid, set(planned), repair_limit, attempts)
        # Count every planned repair, whether or not it passes. A repaired
        # chapter leaves the invalid set; a failed one waits behind the others.
        history["attempts"] = {
            path: attempts.get(path, 0) + (path in selected) for path in invalid if attempts.get(path) or path in selected
        }
        if repairs is not None:
            repairs.update(selected=selected, deferred=deferred)
        planned = sorted({*planned, *selected}, key=lambda path: (path == SUMMARY_PATH, path))
    return planned


def reusable_chapter_labels(summary, source_files, branch):
    """Reuse chapter translations for exact title links backed by a current source checkpoint."""
    recorded = recorded_sources(branch) or {}
    if not recorded:
        return {}
    existing = markdown_blobs(branch)
    entries = []
    for prefix, label, suffix in summary_parts(summary):
        if label is None or (path := summary_chapter_path(suffix)) is None:
            continue
        blob = source_files.get(path)
        if blob and recorded.get(path) == blob and path in existing:
            entries.append((prefix, label, suffix, blob, existing[path]))

    pages = read_blobs(blob for entry in entries for blob in entry[-2:])
    candidates = {}
    language = branch.rsplit("/", 1)[-1]
    for prefix, label, suffix, original, localized in entries:
        if chapter_title(pages[original]) != label:
            continue
        title = chapter_title(pages[localized])
        if not title or title == label or unchanged_summary_label(label, title, language) or wrong_language(title, language):
            continue
        parts = summary_parts(prefix + title + suffix)
        if len(parts) != 1 or parts[0] != (prefix, title, suffix):
            continue
        candidates.setdefault(label, set()).add(title)
    return {label: next(iter(titles)) for label, titles in candidates.items() if len(titles) == 1}


def restore_anchors(branch, source_ref, *, normalize_footers=False, requested=None):
    """Restore source bookmarks and, when requested, reference block spacing."""
    if git("rev-parse", "HEAD") != git("rev-parse", branch):
        raise ValueError("The translation branch must be checked out before restoring anchors")
    if git("status", "--porcelain", "--untracked-files=no", "--", "src"):
        raise ValueError("The source directory must be clean before restoring anchors")

    existing = markdown_blobs(branch)
    source = markdown_blobs(source_ref)
    checkpoints = verified_source_blobs(
        branch, source, existing, english_history(source_ref)
    )
    checkpoints.pop(SUMMARY_PATH, None)
    comparisons = checkpoints
    if normalize_footers:
        current = {path: source[path] for path in source.keys() & existing.keys() if path != SUMMARY_PATH}
        comparisons = current | checkpoints
    if requested is not None:
        comparisons = {path: blob for path, blob in comparisons.items() if path in requested}
        checkpoints = {path: blob for path, blob in checkpoints.items() if path in requested}
    originals = read_blobs(comparisons.values())
    updated = []
    for path, blob in sorted(comparisons.items()):
        page = Path(path)
        if page.is_symlink():
            continue
        localized = page.read_bytes().decode("utf-8")
        original = originals[blob]
        restored = normalize_reference_footer(original, localized) if normalize_footers else localized
        if path in checkpoints:
            restored = preserve_source_heading_anchors(original, restored)
        if restored != localized:
            page.write_bytes(restored.encode("utf-8"))
            updated.append(path)
    return updated, len(checkpoints)


def record_translations(source_ref, paths, state, *, assumed_baseline=None, retain_removed=False,
                        segment_outputs=None):
    """Record the English blob of each translated page.

    segment_outputs maps a path to the localized blob that the segment
    translator wrote in this run. Pages translated in this run without one
    lose their earlier entry, and an entry only counts while the page on the
    branch still has that exact blob.
    """
    source = markdown_blobs(source_ref)
    try:
        previous = json.loads(STATE_PATH.read_text(encoding="utf-8")).get("segment_outputs", {})
    except (OSError, ValueError, AttributeError):
        previous = {}
    segments = {path: blob for path, blob in previous.items()
                if isinstance(path, str) and isinstance(blob, str) and path not in paths}
    for path in paths:
        if path not in source or not Path(path).is_file():
            raise RuntimeError(f"Translated page is missing: {path}")
        state[path] = source[path]
        blob = (segment_outputs or {}).get(path)
        if blob and localized_blob_id(Path(path).read_bytes()) == blob:
            segments[path] = blob
    checkpoint = {
        "schema": 1, "sources": {path: blob for path, blob in state.items() if retain_removed or path in source},
    }
    segments = {path: blob for path, blob in segments.items() if path in checkpoint["sources"]}
    if segments:
        checkpoint["segment_outputs"] = dict(sorted(segments.items()))
    if assumed_baseline:
        checkpoint["assumed_baseline"] = assumed_baseline
    STATE_PATH.write_text(
        json.dumps(checkpoint, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Recorded {len(paths)} translated English source blobs")


def file_list(path: str) -> list[str]:
    return [line.strip() for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def verify_publish_revision(branch: str) -> None:
    current = git("rev-parse", "HEAD").strip()
    remote = git("ls-remote", "--exit-code", "origin", f"refs/heads/{branch}").split(b"\t", 1)[0]
    if current != remote:
        raise SystemExit(f"{branch}: language branch changed after checkout. Rebuild before publishing.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=(
        "audit", "plan", "check-retry-paths", "mark", "verify", "verify-navigation", "verify-render",
        "verify-publish-revision", "restore-anchors",
        "localize-welcome-links", "localize-installation", "list-rendered-chapters",
        "list-requested-local-images",
    ))
    parser.add_argument("--language", required=True, help="Local or remote-tracking language branch")
    parser.add_argument("--reference-footers", action="store_true",
                        help="Restore reference footer spacing while preparing localized Markdown")
    parser.add_argument("--source-ref", default="master")
    parser.add_argument("--initial-source-ref", help="English baseline for legacy language branches")
    parser.add_argument("--output", help="Newline-delimited output for plan")
    parser.add_argument("--file-list", help="Markdown batch for mark or verify-render")
    parser.add_argument("--extras", help="Comma- or newline-delimited paths to retry")
    parser.add_argument("--extra-env", help="Environment variable with explicitly requested retry paths")
    parser.add_argument("--only-requested", action="store_true", help="Limit the operation to the requested chapters")
    parser.add_argument("--push-range", nargs=2, metavar=("BEFORE", "AFTER"),
                        help="Use English Markdown changed by this push for automatic translation or render checks")
    parser.add_argument("--book-dir", type=Path, default=Path("book"))
    parser.add_argument("--published-bucket", help="S3 bucket used to check existing chapter bookmarks")
    parser.add_argument("--rejected-file", type=Path,
                        help="Append rejected chapter paths and list only the other rendered chapters")
    parser.add_argument("--known-rejects", type=Path,
                        help="Chapters the translator rejected in this run, for verify and verify-render")
    parser.add_argument("--toc", type=Path, help="Rendered mdBook sidebar, for verify-render")
    parser.add_argument("--toc-script", type=Path, help="Rendered sidebar JavaScript, for verify-render")
    parser.add_argument("--landing", action="store_true", help="Limit welcome-link localization to the landing page, or verify that it is the first chapter")
    parser.add_argument("--repair-limit", type=int, default=0,
                        help="With plan, also repair up to this many current chapters that fail chapter validation")
    parser.add_argument("--repair-file", type=Path,
                        help="JSON report of invalid current chapters: plan writes it, verify rechecks its planned repairs")
    parser.add_argument("--repair-history", type=Path,
                        help="With --repair-limit, JSON history of repair attempts and cached checks, updated in place")
    parser.add_argument("--detailed", action="store_true",
                        help="Include mixed-prose and Markdown differences in the read-only audit")
    args = parser.parse_args()
    if args.detailed and args.action != "audit":
        parser.error("--detailed is only supported by audit")
    if args.landing and args.action not in {"verify-navigation", "localize-welcome-links"}:
        parser.error("--landing is only supported by verify-navigation and localize-welcome-links")
    if args.only_requested and args.action not in {"plan", "verify", "check-retry-paths", "restore-anchors"}:
        parser.error("--only-requested requires plan, verify, check-retry-paths, or restore-anchors")
    if args.push_range is not None and (args.action not in {"plan", "verify", "verify-render"} or args.only_requested):
        parser.error("--push-range requires plan, verify, or verify-render without --only-requested")
    if args.repair_limit < 0:
        parser.error("--repair-limit cannot be negative")
    if args.repair_limit and (args.action != "plan" or args.only_requested or not args.repair_file):
        parser.error("--repair-limit requires plan with --repair-file and without --only-requested")
    if args.repair_history and not args.repair_limit:
        parser.error("--repair-history requires --repair-limit")
    if args.repair_file and (args.action not in {"plan", "verify"} or args.only_requested):
        parser.error("--repair-file requires plan or verify without --only-requested")
    if args.known_rejects and (args.action not in {"verify", "verify-render"} or args.only_requested):
        parser.error("--known-rejects requires verify or verify-render without --only-requested")
    requested = retry_paths(os.environ.get(args.extra_env, "")) if args.extra_env else set()

    if args.action == "audit":
        print(json.dumps(audit(
            args.language, markdown_blobs(args.source_ref), markdown_blobs(args.language),
            english_history(args.source_ref), detailed=args.detailed,
        ), indent=2, ensure_ascii=False))
    elif args.action == "restore-anchors":
        chapters = set(requested_chapter_paths(markdown_blobs(args.source_ref), requested)) if args.only_requested else None
        updated, eligible = restore_anchors(
            args.language, args.source_ref, normalize_footers=args.reference_footers, requested=chapters,
        )
        if args.reference_footers:
            print(f"{args.language}: restored Markdown in {len(updated)} pages, with {eligible} recorded sources for bookmarks")
        else:
            print(f"{args.language}: restored source bookmarks in {len(updated)} of {eligible} checkpointed pages")
    elif args.action == "localize-welcome-links":
        for filepath, localize in (
            (SUMMARY_PATH, localize_cloud_welcome_links), ("src/README.md", localize_cloud_landing_faq),
        ):
            if args.landing and filepath == SUMMARY_PATH:
                continue
            path = Path(filepath)
            original = path.read_bytes().decode("utf-8")
            localized = localize(original, args.language)
            if localized != original:
                path.write_bytes(localized.encode("utf-8"))
    elif args.action == "localize-installation":
        path = Path("src/README.md")
        original = path.read_bytes().decode("utf-8")
        localized = localize_landing_installation(original, args.language)
        if localized != original:
            path.write_bytes(localized.encode("utf-8"))
    elif args.action == "verify-navigation":
        source = git("show", f"{args.source_ref}:{SUMMARY_PATH}").decode("utf-8")
        summary = Path(SUMMARY_PATH).read_bytes().decode("utf-8")
        issue = summary_issue(source, summary, args.language)
        if issue:
            raise SystemExit(f"{args.language}: {SUMMARY_PATH} failed the sidebar check ({issue})")
        if args.landing:
            first_link = next((suffix for _, _, suffix in summary_parts(summary)
                               if suffix.startswith(("](", "$$external:"))), "")
            if not re.fullmatch(r"\]\((?:\./)?README\.md\)(?:[ \t]*<!--.*-->)?", first_link.strip()):
                raise SystemExit(f"{args.language}: the landing page must be the first chapter in {SUMMARY_PATH}")
        print(f"{args.language}: sidebar labels are localized and chapter links match the source")
    elif args.action == "verify-publish-revision":
        verify_publish_revision(args.language)
    elif args.action == "verify-render":
        if args.toc is None:
            parser.error("verify-render requires --toc")
        try:
            summary = Path(SUMMARY_PATH).read_text(encoding="utf-8")
            check_rendered_sidebar(summary, args.toc.read_text(encoding="utf-8"), args.language)
            if args.toc_script:
                check_sidebar_script(summary, args.toc_script.read_text(encoding="utf-8"), args.language)
            check_rendered_anchor_collisions(args.toc.parent)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        print(f"{args.language}: rendered sidebar matches localized SUMMARY.md")
        changed = set(file_list(args.file_list)) if args.file_list else set()
        if args.push_range is not None:
            # Recheck pushed chapters even when a previous attempt recorded their translations.
            changed.update(changed_markdown(args.push_range))
        # A rejected chapter was not changed by this run, so its page is not rechecked.
        changed -= known_rejects(args.known_rejects)
        if changed:
            linked = changed.intersection(sidebar_chapters(summary))
            pages = rendered_chapter_paths(sorted(linked), args.toc.parent, args.language)
            print(f"{args.language}: verified {len(pages)} changed rendered chapters")
    elif args.action == "list-rendered-chapters":
        chapters = requested_chapter_paths(markdown_blobs(args.source_ref), requested)
        rejected = [] if args.rejected_file else None
        pages = rendered_chapter_paths(chapters, args.book_dir, args.language, rejected)
        if rejected:
            record_rejected_chapters(args.rejected_file, rejected)
            chapters = [chapter for chapter in chapters if chapter not in rejected]
        if args.published_bucket:
            pages = publishable_chapter_paths(
                args.book_dir, chapters, pages, args.published_bucket, args.language, args.rejected_file,
            )
        for page in pages:
            print(page.as_posix())
    elif args.action == "list-requested-local-images":
        source = markdown_blobs(args.source_ref)
        chapters = requested_chapter_paths(source, requested)
        texts = read_blobs(source[path] for path in chapters)
        images = {
            image
            for path in chapters
            for image in local_image_references(texts[source[path]], chapter_html_path(path))
        }
        for image in sorted(images):
            print(image)
    elif args.action in {"plan", "check-retry-paths"}:
        source = markdown_blobs(args.source_ref) if args.only_requested else None
        explicit = requested_chapter_paths(source, requested) if args.only_requested else None
        if args.action == "check-retry-paths":
            if explicit is None:
                validate_retry_paths(markdown_blobs(args.source_ref), requested)
            return
        if not args.output:
            parser.error("plan requires --output")
        if explicit is not None:
            if args.extras:
                parser.error("--extras cannot be combined with --only-requested")
            verify_requested_chapters_in_summary(explicit, args.language, check_build=True)
            verify_planned_source(args.language, source, explicit, source_ref=args.source_ref)
            paths = explicit
        else:
            extras = retry_paths(Path(args.extras).read_text(encoding="utf-8")) if args.extras else set()
            repairs = {}
            history = load_repair_history(args.repair_history) if args.repair_history else None
            paths = pending(args.language, args.source_ref, extras, args.initial_source_ref,
                            requested=requested, push_range=args.push_range,
                            repair_limit=args.repair_limit, repairs=repairs, repair_history=history)
            if history is not None:
                save_repair_history(args.repair_history, history)
            if args.repair_limit:
                selected, deferred = repairs["selected"], repairs["deferred"]
                write_repair_report(args.repair_file, args.language, selected, deferred)
                report_repair_backlog(args.language, selected, deferred)
            source = markdown_blobs(args.source_ref)
            summary = git("show", f"{args.source_ref}:{SUMMARY_PATH}").decode("utf-8")
            linked = set(sidebar_chapters(summary))
            verify_full_sidebar_plan(args.language, source, linked, paths)
            chapters = [path for path in paths if path in linked]
            verify_planned_source(args.language, source, chapters, source_ref=args.source_ref)
        Path(args.output).write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
        print(f"{args.language}: {len(paths)} English pages pending translation")
    elif args.action == "mark":
        if not args.file_list:
            parser.error("mark requires --file-list")
        if git("rev-parse", "--abbrev-ref", "HEAD").decode().strip() != args.language:
            raise RuntimeError(f"mark must run on {args.language}")
        state, baseline = checkpoint_for_update(args.language, args.initial_source_ref)
        record_translations(args.source_ref, file_list(args.file_list), state, assumed_baseline=baseline)
    else:
        if args.only_requested:
            verify_requested_translations(args.language, args.source_ref, requested)
            return
        paths = pending(args.language, args.source_ref, set(), args.initial_source_ref, push_range=args.push_range)
        rejected = known_rejects(args.known_rejects)
        verify_pending_after_rejects(args.language, paths, rejected)
        if args.repair_file:
            # The plan always writes this report in repair mode. Without it,
            # verify cannot tell which repairs must pass, so it fails.
            if not args.repair_file.is_file():
                raise SystemExit(f"{args.language}: repair report {args.repair_file} is missing; run plan with --repair-limit first")
            verify_planned_repairs(args.language, args.source_ref, args.initial_source_ref, args.repair_file, rejected)
        scope = "the pushed Markdown changes" if args.push_range is not None else args.source_ref
        print(f"{args.language}: no pending translations for {scope}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Reject malformed English Markdown before translating it."""

import argparse
from pathlib import Path
import re
import unicodedata

from translation_backlog import chapter_html_path, local_image_references
from translation_quality import MARKDOWN, malformed_heading_lines, markdown_inventory


HEADING_CANDIDATE = re.compile(r"^[ \t]{0,3}#{1,6}[\u00a0\u2007\u202f]", re.MULTILINE)


def malformed_sources(root: Path):
    findings = []
    for path in sorted(root.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        if HEADING_CANDIDATE.search(text):
            findings.extend((path, line) for line in malformed_heading_lines(text))
    return findings


def visible_bold_sources(root: Path):
    findings = []
    for path in sorted(root.rglob("*.md")):
        count = markdown_inventory(path.read_text(encoding="utf-8")).visible_bold_markers
        if count:
            findings.append((path, count))
    return findings


def punctuation_bold_sources(root: Path):
    # Bold around punctuation alone adds nothing visible, but once translation puts the
    # punctuation right after a word (`word**:**`) the delimiters stop parsing and show.
    findings = []
    for path in sorted(root.rglob("*.md")):
        for block in MARKDOWN.parse(path.read_text(encoding="utf-8")):
            children = block.children or ()
            for opening, text, closing in zip(children, children[1:], children[2:]):
                if (opening.type == "strong_open" and text.type == "text" and closing.type == "strong_close"
                        and text.content.strip() and "&" not in text.content  # "&" can become a word.
                        and all(char.isspace() or unicodedata.category(char).startswith("P") for char in text.content)):
                    findings.append((path, block.map[0] + 1 if block.map else 0))
    return findings


def missing_local_images(root: Path):
    available = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    findings = []
    for path in sorted(root.rglob("*.md")):
        chapter = "src/" + path.relative_to(root).as_posix()
        referenced = local_image_references(path.read_text(encoding="utf-8"), chapter_html_path(chapter))
        findings.extend((path, image) for image in sorted(referenced.keys() - available))
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=Path("src"))
    args = parser.parse_args()
    findings = malformed_sources(args.source_dir)
    bold_findings = visible_bold_sources(args.source_dir)
    punctuation_findings = punctuation_bold_sources(args.source_dir)
    image_findings = missing_local_images(args.source_dir)
    for path, line in findings:
        print(f"{path}:{line}: replace the nonbreaking space after the heading marker")
    for path, count in bold_findings:
        print(f"{path}: {count} visible bold markers in reader Markdown")
    for path, line in punctuation_findings:
        print(f"{path}:{line}: remove bold around punctuation only, such as **:**")
    for path, image in image_findings:
        print(f"{path}: local image {image!r} is missing from the source book")
    if findings or bold_findings or punctuation_findings or image_findings:
        raise SystemExit(1)
    print("English Markdown source headings, bold markers, punctuation emphasis, and local images are valid")


if __name__ == "__main__":
    main()

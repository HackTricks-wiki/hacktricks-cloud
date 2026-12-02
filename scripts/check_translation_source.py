#!/usr/bin/env python3
"""Reject malformed English Markdown before translating it."""

import argparse
from pathlib import Path
import re

from translation_quality import malformed_heading_lines, markdown_inventory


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=Path("src"))
    args = parser.parse_args()
    findings = malformed_sources(args.source_dir)
    bold_findings = visible_bold_sources(args.source_dir)
    for path, line in findings:
        print(f"{path}:{line}: replace the nonbreaking space after the heading marker")
    for path, count in bold_findings:
        print(f"{path}: {count} visible bold markers in reader Markdown")
    if findings or bold_findings:
        raise SystemExit(1)
    print("English Markdown source headings and bold markers are valid")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Reject English headings that mdBook parses as paragraph text."""

import argparse
from pathlib import Path
import re

from translation_quality import malformed_heading_lines


HEADING_CANDIDATE = re.compile(r"^[ \t]{0,3}#{1,6}[\u00a0\u2007\u202f]", re.MULTILINE)


def malformed_sources(root: Path):
    findings = []
    for path in sorted(root.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        if HEADING_CANDIDATE.search(text):
            findings.extend((path, line) for line in malformed_heading_lines(text))
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=Path("src"))
    args = parser.parse_args()
    findings = malformed_sources(args.source_dir)
    for path, line in findings:
        print(f"{path}:{line}: replace the nonbreaking space after the heading marker")
    if findings:
        raise SystemExit(1)
    print("English Markdown headings use valid separators")


if __name__ == "__main__":
    main()

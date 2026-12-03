"""Write a read-only report for selected translation workflow editions."""

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat
import json
from pathlib import Path

from translation_backlog import (
    audit, chapter_html_path, checkpoint_for_update, english_history, git, load_state,
    local_image_references, markdown_blobs, planned_paths, read_blobs, retry_paths, tracked_image_paths,
)
from translation_matrix import LANGUAGES


def commit_at(ref):
    return git("rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()


def review_edition(locale, revision, source, history, initial_ref, scoped):
    localized = markdown_blobs(revision)
    if scoped:
        localized = {path: localized[path] for path in source if path in localized}
    findings = audit(locale, source, localized, history, detailed=True, checkpoint_ref=revision)
    state = load_state(revision, localized.keys(), initial_ref)
    _, legacy_commit = checkpoint_for_update(revision, initial_ref)
    if legacy_commit:
        legacy_blobs = markdown_blobs(legacy_commit)
        # An inferred baseline gives reviewers historical context.
        for category in ("missing_block_details", "rendered_fence_details", "html_code_details"):
            for path, detail in findings[category].items():
                if detail["comparison_source"] == "current_english":
                    detail["legacy_baseline_blob"] = legacy_blobs.get(path)
    planned = set(planned_paths(source, state, findings))
    unverified = set(findings["checkpoint_unverified"])
    review_only = {}
    for category in ("partly_untranslated", "spanish_prose_review", "cyrillic_prose_locations",
                     "translation_request_locations", "untranslated_headings", "untranslated_reader_labels",
                     "copied_html_table_cells", "structural_review", "missing_local_images"):
        for path in findings[category]:
            if path not in planned:
                entry = review_only.setdefault(path, {
                    "checkpoint": "legacy_baseline" if path in unverified else "recorded_source",
                    "findings": [],
                })
                entry["findings"].append(category)
    findings["outside_translation_plan"] = review_only
    return {
        "commit": revision,
        "legacy_baseline_commit": legacy_commit,
        "markdown_files": len(localized),
        "planned_markdown_files": len(planned),
        "counts": {name: len(paths) for name, paths in findings.items()},
        "findings": findings,
    }


def missing_image_sources(source_commit, source, reports):
    """Compare each failed image path with the pinned English page and asset tree."""
    broken = defaultdict(set)
    for report in reports:
        for page, images in report["findings"]["missing_local_images"].items():
            broken[page].update(images)
    if not broken:
        return {}

    english_files = tracked_image_paths(source_commit)
    texts = read_blobs(source[page] for page in broken)
    result = {}
    for page, images in sorted(broken.items()):
        english_references = local_image_references(texts[source[page]], chapter_html_path(page))
        categories = defaultdict(list)
        for image in sorted(images):
            if image in english_files:
                categories["asset_exists_in_english"].append(image)
            elif image in english_references:
                categories["same_missing_reference_in_english"].append(image)
            else:
                categories["absent_from_current_english_page"].append(image)
        result[page] = dict(categories)
    return result


def audit_editions(source_ref, locales, *, workers=3, initial_ref=None, paths=None):
    source_commit = commit_at(source_ref)
    source = markdown_blobs(source_commit)
    scoped = paths is not None
    if scoped:
        if not paths:
            raise ValueError("A scoped audit requires at least one Markdown path")
        if unknown := sorted(set(paths) - source.keys()):
            raise ValueError("Audit paths must name Markdown files in the pinned English source: " + ", ".join(unknown))
        source = {path: source[path] for path in sorted(set(paths))}
    revisions = [commit_at(f"refs/remotes/origin/{locale}") for locale in locales]
    history = english_history(source_commit)
    work = (locales, revisions, repeat(source), repeat(history), repeat(initial_ref), repeat(scoped))
    if workers == 1 or len(locales) == 1:
        reports = list(map(review_edition, *work))
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            reports = list(pool.map(review_edition, *work))
    return {
        "english_source_commit": source_commit,
        "english_markdown_files": len(source),
        **({"audited_markdown_paths": list(source)} if scoped else {}),
        "missing_local_image_sources": missing_image_sources(source_commit, source, reports),
        "languages": dict(zip(locales, reports)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-ref", default="refs/remotes/origin/master")
    parser.add_argument("--initial-source-ref", help="English baseline for legacy language branches")
    parser.add_argument("--only", default="", help="Limit the audit to comma-separated language branches")
    parser.add_argument("--files", default="", help="Limit the audit to exact English Markdown paths, separated by commas or newlines")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    all_locales = tuple(locale for _, locale in LANGUAGES)
    requested = {locale.strip() for locale in args.only.split(",")} if args.only else set()
    if unknown := requested - set(all_locales):
        parser.error(f"unknown language in --only: {', '.join(repr(locale) for locale in sorted(unknown))}")
    locales = tuple(locale for locale in all_locales if not requested or locale in requested)
    paths = retry_paths(args.files) if args.files else None
    try:
        report = audit_editions(args.source_ref, locales, initial_ref=args.initial_source_ref, paths=paths)
    except ValueError as error:
        parser.error(str(error))
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Audited {len(report['languages'])} locales against {report['english_source_commit']}")


if __name__ == "__main__":
    main()

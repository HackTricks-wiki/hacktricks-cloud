#!/usr/bin/env python3
"""Decide whether a finished translation wave needs one more, bounded run.

Each language job of a full wave repairs at most TRANSLATION_REPAIR_LIMIT
pages and defers the rest. Nothing repaired them later unless someone started
another wave by hand, so a wave could finish green while pages stayed wrong in
production. This script reads the wave's artifacts and makes the backlog
visible:

* "remaining" pages for a language are its deferred pages plus the pages its
  run rejected. Both still need a translation.
* When nothing remains, the wave is complete.
* Otherwise it asks for one more run, limited to the languages with remaining
  pages, while three limits hold: the chain is shorter than the configured
  limit (never more than HARD_LIMIT runs), the remaining total went down since
  the previous run in the chain, and every language job uploaded its backlog.
* When a limit stops the chain with pages remaining, the result is "fail", so
  the workflow ends red instead of hiding the backlog.

The chain state travels in the workflow_dispatch input "continuation" as
"<generation>:<remaining after the previous run>", for example "2:310".
An empty value or "0" is a wave started by a push or by a person.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

HARD_LIMIT = 5
STATE = re.compile(r"(?P<generation>[0-9]+):(?P<previous>[0-9]+)")


@dataclass(frozen=True)
class Decision:
    action: str  # "complete", "continue" or "fail"
    reason: str
    remaining: dict[str, int]
    next_state: str = ""

    @property
    def languages(self) -> list[str]:
        return sorted(language for language, count in self.remaining.items() if count)


def parse_state(value: str) -> tuple[int, int | None]:
    value = (value or "").strip()
    if value in ("", "0"):
        return 0, None
    match = STATE.fullmatch(value)
    if not match:
        raise ValueError(f"Invalid continuation state: {value!r}; expected <generation>:<remaining>")
    return int(match["generation"]), int(match["previous"])


def read_remaining(artifact_dir: Path, expected: list[str]) -> tuple[dict[str, int], list[str]]:
    """Return remaining pages per language and the languages without a backlog file.

    Files are matched by the language recorded inside them, not by folder:
    actions/download-artifact extracts a single matching artifact straight
    into the target folder, without the validation-backlog-<lang>/ level.
    """
    backlogs = {}
    for backlog_file in sorted(artifact_dir.rglob("validation-backlog.json")):
        backlog = json.loads(backlog_file.read_text(encoding="utf-8"))
        language = backlog.get("language") or backlog_file.parent.name.removeprefix("validation-backlog-")
        if language in backlogs:
            raise ValueError(f"two validation backlogs for {language!r}")
        backlogs[language] = backlog
    rejected = {}
    for rejects_file in sorted(artifact_dir.rglob("translation-rejects.jsonl")):
        for line in rejects_file.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                rejected.setdefault(row["language"], set()).add(row["path"])
    remaining = {}
    missing = []
    for language in expected:
        if language not in backlogs:
            missing.append(language)
            continue
        remaining[language] = int(backlogs[language].get("deferred", 0)) + len(rejected.get(language, ()))
    return remaining, missing


def decide(remaining: dict[str, int], missing: list[str], state: str, limit: int) -> Decision:
    generation, previous = parse_state(state)
    limit = max(0, min(limit, HARD_LIMIT))
    total = sum(remaining.values())
    if missing:
        return Decision("fail", f"no validation backlog for {', '.join(sorted(missing))}; "
                        "the remaining pages are unknown", remaining)
    if total == 0:
        return Decision("complete", "no deferred or rejected pages remain", remaining)
    if generation >= limit:
        return Decision("fail", f"{total} pages remain after {generation} follow-up runs "
                        f"(limit {limit})", remaining)
    if previous is not None and total >= previous:
        return Decision("fail", f"{total} pages remain, not fewer than the {previous} before this run; "
                        "another run would repeat the same failures", remaining)
    return Decision("continue", f"{total} pages remain; starting follow-up run {generation + 1} of {limit}",
                    remaining, f"{generation + 1}:{total}")


ACTIVE_STATUSES = {"queued", "in_progress", "waiting", "pending", "requested"}


def covering_run(runs: list[dict], run_id: int) -> dict | None:
    """Return another active run that will re-plan every deferred page itself.

    Only a push wave qualifies: it translates every language, plans the
    validation backlog like this wave did, and has its own continue-backlog
    job. A workflow_dispatch run may be a retry, a language subset or a
    navigation run, so it never replaces a follow-up. Per-language
    concurrency groups make the follow-up wait for such a run instead.
    """
    for run in runs:
        if (run.get("id") != run_id and run.get("event") == "push"
                and run.get("status") in ACTIVE_STATUSES):
            return run
    return None


def summary(decision: Decision, state: str) -> str:
    lines = ["## Translation backlog", "", f"Chain state: `{state or '0'}`", "",
             "| Language | Remaining (deferred + rejected) |", "|---|---:|"]
    lines += [f"| {language} | {count} |" for language, count in sorted(decision.remaining.items())]
    lines += ["", f"**{decision.action}**: {decision.reason}"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--artifacts", type=Path)
    parser.add_argument("--languages", default="", help="comma-separated branches the wave translated")
    parser.add_argument("--state", default="")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--output", type=Path, help="GITHUB_OUTPUT file")
    parser.add_argument("--summary", type=Path, help="GITHUB_STEP_SUMMARY file")
    parser.add_argument("--covering-runs", type=Path,
                        help="JSON list of active Translator All runs; print the id of a push wave that covers the backlog")
    parser.add_argument("--run-id", type=int, default=0)
    args = parser.parse_args(argv)

    if args.covering_runs:
        run = covering_run(json.loads(args.covering_runs.read_text(encoding="utf-8")), args.run_id)
        print(run["id"] if run else "")
        return 0

    languages = [language for language in args.languages.split(",") if language]
    remaining, missing = read_remaining(args.artifacts, languages)
    decision = decide(remaining, missing, args.state, args.limit)
    text = summary(decision, args.state)
    print(text)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(text)
    if args.output:
        with args.output.open("a", encoding="utf-8") as handle:
            handle.write(f"action={decision.action}\n")
            handle.write(f"next_state={decision.next_state}\n")
            handle.write(f"languages={','.join(decision.languages)}\n")
    if decision.action == "fail":
        print(f"::error title=Translation backlog not cleared::{decision.reason}")
    elif decision.action == "continue":
        print(f"::warning title=Translation backlog continues::{decision.reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Read-only real-model canary for the Markdown segment translator."""

from __future__ import annotations

import argparse
import difflib
import json
import os
from pathlib import Path

from openai import OpenAI

from segment_translator import translate_page
from translation_quality import copied_prose, copied_sentence, english_segments, wrong_language
from translator import check_page_structure, select_openai_model


def estimated_luna_usd(counts):
    uncached = counts["input"] - counts["cached_input"]
    return round(
        (uncached * 0.10 + counts["cached_input"] * 0.01 + counts["output"] * 0.50) / 1_000_000,
        6,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--language", required=True, help="Language branch code")
    parser.add_argument("--files", required=True, help="Comma-separated English source paths")
    parser.add_argument("--output", required=True)
    parser.add_argument("--model")
    parser.add_argument("--segment-id", default="", help="Optional one-leaf diagnostic mode")
    arguments = parser.parse_args()
    root = Path.cwd().resolve()
    paths = [Path(path.strip()) for path in arguments.files.split(",") if path.strip()]
    if not paths or len(paths) > 5:
        parser.error("Select between one and five source pages per canary")
    model = select_openai_model(arguments.model)
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    Path(arguments.output).parent.mkdir(parents=True, exist_ok=True)
    results = []
    for path in paths:
        absolute = (root / path).resolve()
        if not absolute.is_relative_to(root / "src") or not absolute.is_file() or absolute.suffix != ".md":
            parser.error(f"Invalid source page: {path}")
        source = absolute.read_text(encoding="utf-8")
        counts = {"input": 0, "output": 0, "cached_input": 0, "requests": 0}

        def capture_usage(response):
            usage = response.usage
            counts["input"] += usage.prompt_tokens
            counts["output"] += usage.completion_tokens
            counts["cached_input"] += getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", 0) or 0
            counts["requests"] += 1

        try:
            translated, stats = translate_page(
                source, arguments.language, model, client, usage=capture_usage,
                only_segment=arguments.segment_id or None,
            )
        except Exception as error:
            result = {
                "language": arguments.language, "path": str(path), "model": model,
                "valid": False, "problems": [f"segment translation failed: {error}"],
                "segment_stats": None, "usage": counts, "sample_diff": [],
            }
            if model == "gpt-6-luna":
                result["estimated_usd"] = estimated_luna_usd(counts)
            results.append(result)
            print(json.dumps(result), flush=True)
            continue
        candidate_path = Path(arguments.output).parent / "translated" / arguments.language / path
        candidate_path.parent.mkdir(parents=True, exist_ok=True)
        candidate_path.write_text(translated, encoding="utf-8")
        _checked, problems = check_page_structure(
            source, translated, arguments.language, allow_inline_reorder=True)
        if not arguments.segment_id and english_segments(source) and (
            copied_prose(source, translated) or copied_sentence(source, translated)
            or wrong_language(translated, arguments.language)
        ):
            problems.append("untranslated or wrong-language reader prose")
        diff = list(difflib.unified_diff(
            source.splitlines(), translated.splitlines(), fromfile=str(path),
            tofile=f"{arguments.language}/{path}", lineterm="", n=1,
        ))
        result = {
            "language": arguments.language, "path": str(path), "model": model,
            "valid": not problems, "problems": problems, "segment_stats": stats,
            "usage": counts, "sample_diff": diff[:100], "candidate_path": str(candidate_path.relative_to(Path(arguments.output).parent)),
        }
        if arguments.segment_id:
            result["diagnostic_segment"] = arguments.segment_id
        if model == "gpt-6-luna":
            result["estimated_usd"] = estimated_luna_usd(counts)
        results.append(result)
        print(json.dumps({key: value for key, value in result.items() if key != "sample_diff"}), flush=True)
    Path(arguments.output).write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

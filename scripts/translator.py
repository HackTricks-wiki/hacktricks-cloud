import argparse
from functools import lru_cache
import json
import os
from openai import OpenAI #pip3 install openai
import time
import shutil
import tempfile
import subprocess
import sys
import tiktoken
from requests.exceptions import RequestException
import concurrent.futures
from tqdm import tqdm #pip3 install tqdm
import traceback
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


MASTER_BRANCH = "master"
VERBOSE = True
MAX_TOKENS = 50000 #gpt-4-1106-preview
DISALLOWED_SPECIAL = "<|endoftext|>"
REPLACEMENT_TOKEN  = "<END_OF_TEXT>"

# mdBook directives are executable document structure, not prose. Models can
# occasionally translate directive names or attributes (for example
# `name` -> `naam`), which makes preprocessors abort a whole language build.
MDBOOK_DIRECTIVE_RE = re.compile(r"\{\{#[^{}]*\}\}")
MDBOOK_REF_BLOCK_RE = re.compile(r"\{\{#ref\}\}[\s\S]*?\{\{#endref\}\}")
MDBOOK_TAB_OPEN_RE = re.compile(r"\{\{#tab\b([^{}]*)\}\}")
LINKED_CITATION_RE = re.compile(
    r"<sup>(?:\[\[\d+\]\]\(#references\))+</sup>|\[\[\d+\]\]\(#references\)"
)
REFERENCES_HEADING_RE = re.compile(r"^## References\s*$", re.MULTILINE)
REFERENCE_LINE_RE = re.compile(
    r"^- \[(\d+)\] \[([^\]\n]+)\]\((.+)\)\s*$", re.MULTILINE
)
PROTECTED_MARKUP_RE = re.compile(
    r"\{\{#ref\}\}[\s\S]*?\{\{#endref\}\}"
    r"|\{\{#[^{}]*\}\}"
    r"|<sup>(?:\[\[\d+\]\]\(#references\))+</sup>"
    r"|\[\[\d+\]\]\(#references\)"
    r"|^## References[ \t]*$"
    r"|^- \[\d+\] \[[^\]\n]+\]\([^\n]+\)[ \t]*$",
    re.MULTILINE,
)

MODEL_PREFIX_ENCODINGS = [
    ("gpt-6", "o200k_base"),
    ("gpt-5", "o200k_base"),
    ("gpt-4o", "o200k_base"),
    ("gpt-4.1", "o200k_base"),
    ("gpt-4", "cl100k_base"),
    ("gpt-3.5", "cl100k_base"),
]

FINAL_TOKENIZER_FALLBACK = "o200k_base"

MODEL_ALIASES_ENDPOINT = os.environ.get(
    "MODEL_ALIASES_ENDPOINT",
    "https://6lj6nwv3krblocoano5k33zzna0uqebx.lambda-url.us-east-1.on.aws/",
)
DEFAULT_OPENAI_MODEL_ALIAS = "OPENAI_BEST_CHEAPEST"
MODEL_ALIASES_TIMEOUT_SECONDS = 15


def load_default_openai_model(endpoint: str = MODEL_ALIASES_ENDPOINT) -> str:
    """Load the cheapest configured OpenAI model from the model-alias Lambda."""
    request = Request(
        endpoint,
        headers={"Accept": "application/json", "User-Agent": "hacktricks-translator/2"},
    )
    try:
        with urlopen(request, timeout=MODEL_ALIASES_TIMEOUT_SECONDS) as response:
            payload = json.load(response)
    except (HTTPError, URLError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Could not load the default OpenAI model from {endpoint}: {exc}"
        ) from exc

    aliases = payload.get("model_aliases") if isinstance(payload, dict) else None
    model = aliases.get(DEFAULT_OPENAI_MODEL_ALIAS) if isinstance(aliases, dict) else None
    if not isinstance(model, str) or not model.strip():
        raise RuntimeError(
            f"Model alias {DEFAULT_OPENAI_MODEL_ALIAS} was not returned by {endpoint}"
        )
    return model.strip()


def select_openai_model(requested_model: str | None) -> str:
    """Honor an explicit model; otherwise resolve the centrally configured default."""
    return requested_model or load_default_openai_model()

def run_git_command_with_retry(cmd, max_retries=1, delay=5, **kwargs):
    """
    Run a git command with retry logic.
    
    Args:
        cmd: Command to run (list or string)
        max_retries: Number of additional retries after first failure
        delay: Delay in seconds between retries
        **kwargs: Additional arguments to pass to subprocess.run
    
    Returns:
        subprocess.CompletedProcess result
    """
    last_exception = None
    for attempt in range(max_retries + 1):
        try:
            result = subprocess.run(cmd, **kwargs)
            return result
        except Exception as e:
            last_exception = e
            if attempt < max_retries:
                print(f"Git command failed (attempt {attempt + 1}/{max_retries + 1}): {e}")
                print(f"Retrying in {delay} seconds...")
                time.sleep(delay)
            else:
                print(f"Git command failed after {max_retries + 1} attempts: {e}")
                
    # If we get here, all attempts failed, re-raise the last exception
    if last_exception:
        raise last_exception
    else:
        raise RuntimeError("Unexpected error in git command retry logic")

def _sanitize(text: str) -> str:
    """
    Replace the reserved tiktoken token with a harmless placeholder.
    Called everywhere a string can flow into tiktoken.encode() or the
    OpenAI client.
    """
    return text.replace(DISALLOWED_SPECIAL, REPLACEMENT_TOKEN)

@lru_cache(maxsize=32)
def _get_encoding_for_model(model: str):
    """
    Return a tokenizer for the requested model.

    Tiktoken does not necessarily know custom or newly released model names,
    so resolve known model families by prefix before treating a model as
    unknown. GPT-6 aliases use the existing o200k_base token-count estimate
    when tiktoken has no native mapping. A native mapping always takes priority.
    """
    try:
        encoding_name = tiktoken.encoding_name_for_model(model)
    except KeyError:
        lowered_model = model.lower()
        for prefix, candidate in MODEL_PREFIX_ENCODINGS:
            if lowered_model.startswith(prefix):
                encoding_name = candidate
                break
        else:
            print(f"Tokenizer for model {model} not found. Falling back to {FINAL_TOKENIZER_FALLBACK}.")
            encoding_name = FINAL_TOKENIZER_FALLBACK

    # Older containers may need to fetch the vocabulary on first use. Retry
    # temporary DNS/HTTP failures before starting any paid translation requests.
    for attempt in range(3):
        try:
            return tiktoken.get_encoding(encoding_name)
        except (OSError, RequestException) as exc:
            if attempt == 2:
                raise RuntimeError(
                    f"Could not initialize tokenizer {encoding_name} for {model} "
                    f"after 3 attempts; no pages were translated: {exc}"
                ) from exc
            delay = 2 ** attempt
            print(f"Tokenizer {encoding_name} could not be loaded: {exc}. Retrying in {delay} seconds.", flush=True)
            time.sleep(delay)

def preserve_ref_blocks(source: str, translated: str) -> str:
    """Restore complete mdBook reference blocks, including their file paths."""
    source_blocks = MDBOOK_REF_BLOCK_RE.findall(source)
    if not source_blocks:
        return translated
    translated_blocks = MDBOOK_REF_BLOCK_RE.findall(translated)
    if len(source_blocks) != len(translated_blocks):
        print("Reference block count changed during translation; returning the source chunk unchanged.")
        return source
    blocks = iter(source_blocks)
    return MDBOOK_REF_BLOCK_RE.sub(lambda _match: next(blocks), translated)


def preserve_mdbook_directives(source: str, translated: str) -> str:
    """Restore mdBook directives exactly as they appeared in the source.

    Prompt instructions are not an integrity boundary: a translated directive
    can still look plausible while being invalid to a preprocessor. When the
    model preserves the number/order of directives, restore each one
    byte-for-byte. If it adds or removes one, keep the source chunk instead of
    committing structurally broken Markdown to a language branch.
    """
    source_directives = MDBOOK_DIRECTIVE_RE.findall(source)
    if not source_directives:
        return translated

    translated_directives = MDBOOK_DIRECTIVE_RE.findall(translated)
    if len(source_directives) != len(translated_directives):
        print(
            "Directive count changed during translation "
            f"({len(source_directives)} -> {len(translated_directives)}); "
            "returning the source chunk unchanged."
        )
        return source

    directives = iter(source_directives)
    restored = MDBOOK_DIRECTIVE_RE.sub(lambda _match: next(directives), translated)

    for match in MDBOOK_TAB_OPEN_RE.finditer(restored):
        if not re.search(r'\bname\s*=\s*(["\']).*?\1', match.group(1)):
            print("Invalid mdBook tab directive after translation; returning the source chunk unchanged.")
            return source

    return restored


def preserve_reference_markup(source: str, translated: str) -> str:
    """Keep citation linkage and reference targets identical to the source.

    Reference titles may be translated, but the References heading, citation
    superscripts, numbering, order, and URLs are document structure. If the
    model changes their counts, keep the source chunk instead of committing a
    structurally incomplete translation.
    """
    source_headings = REFERENCES_HEADING_RE.findall(source)
    source_citations = LINKED_CITATION_RE.findall(source)
    source_references = list(REFERENCE_LINE_RE.finditer(source))

    if not source_headings and not source_citations and not source_references:
        return translated

    translated_headings = REFERENCES_HEADING_RE.findall(translated)
    translated_citations = LINKED_CITATION_RE.findall(translated)
    translated_references = list(REFERENCE_LINE_RE.finditer(translated))

    if (
        len(source_headings) != len(translated_headings)
        or len(source_citations) != len(translated_citations)
        or len(source_references) != len(translated_references)
    ):
        print(
            "Reference structure changed during translation; "
            "returning the source chunk unchanged."
        )
        return source

    citations = iter(source_citations)
    restored = LINKED_CITATION_RE.sub(lambda _match: next(citations), translated)

    source_reference_data = iter(
        (match.group(1), match.group(3)) for match in source_references
    )

    def restore_reference(match):
        number, url = next(source_reference_data)
        return f"- [{number}] [{match.group(2)}]({url})"

    return REFERENCE_LINE_RE.sub(restore_reference, restored)


def protected_markup_is_intact(source, translated):
    """Check document structure without requiring reference titles to stay in English."""
    source_references = [(match.group(1), match.group(3)) for match in REFERENCE_LINE_RE.finditer(source)]
    translated_references = [
        (match.group(1), match.group(3)) for match in REFERENCE_LINE_RE.finditer(translated)
    ]
    return (
        MDBOOK_REF_BLOCK_RE.findall(source) == MDBOOK_REF_BLOCK_RE.findall(translated)
        and MDBOOK_DIRECTIVE_RE.findall(source) == MDBOOK_DIRECTIVE_RE.findall(translated)
        and LINKED_CITATION_RE.findall(source) == LINKED_CITATION_RE.findall(translated)
        and len(REFERENCES_HEADING_RE.findall(source)) == len(REFERENCES_HEADING_RE.findall(translated))
        and source_references == translated_references
    )


def translate_around_protected_markup(language, text, file_path, model, client):
    """Retry malformed Markdown with structural spans held outside model output."""
    matches = list(PROTECTED_MARKUP_RE.finditer(text))
    if not matches:
        raise RuntimeError(f"Cannot isolate changed Markdown structure in {file_path}")

    markers = [f"__HTC_STRUCT_{index:04d}__" for index in range(len(matches))]
    masked = []
    cursor = 0
    for marker, match in zip(markers, matches):
        masked.extend((text[cursor:match.start()], marker))
        cursor = match.end()
    masked.append(text[cursor:])
    translated = translate_text(language, "".join(masked), file_path, model, client=client)

    positions = [translated.find(marker) for marker in markers]
    markers_preserved = all(translated.count(marker) == 1 for marker in markers) and positions == sorted(positions)
    if markers_preserved:
        for marker, match in zip(markers, matches):
            translated = translated.replace(marker, match.group(), 1)
    if not markers_preserved or not protected_markup_is_intact(text, translated):
        # The model may keep the placeholders but still duplicate a citation or
        # reference outside them. Translate only the prose in either case.
        def prose(segment):
            if not segment.strip():
                return segment
            leading = len(segment) - len(segment.lstrip())
            trailing = len(segment) - len(segment.rstrip())
            end = len(segment) - trailing if trailing else len(segment)
            return (
                segment[:leading]
                + translate_text(language, segment[leading:end], file_path, model, client=client)
                + segment[end:]
            )

        fragments = []
        cursor = 0
        for match in matches:
            fragments.extend((prose(text[cursor:match.start()]), match.group()))
            cursor = match.end()
        fragments.append(prose(text[cursor:]))
        translated = "".join(fragments)

    if not protected_markup_is_intact(text, translated):
        raise RuntimeError(f"Could not preserve protected markup in {file_path}")
    prose_words = re.findall(r"\b[A-Za-z]{3,}\b", PROTECTED_MARKUP_RE.sub("", text))
    if translated == text and len(prose_words) >= 30:
        raise RuntimeError(f"Protected retry left translatable prose unchanged in {file_path}")
    return translated

def reportTokens(prompt, model):
    encoding = _get_encoding_for_model(model)
    # print number of tokens in light gray, with first 50 characters of prompt in green. if truncated, show that it is truncated
    #print("\033[37m" + str(len(encoding.encode(prompt))) + " tokens\033[0m" + " in prompt: " + "\033[92m" + prompt[:50] + "\033[0m" + ("..." if len(prompt) > 50 else ""))
    prompt   = _sanitize(prompt)
    return len(encoding.encode(prompt))


def check_git_dir(path):
    if os.path.isdir(os.path.join(path, '.git')):
        return True
    return False

def get_branch_files(branch):
    """Get a list of all files in a branch."""
    command = f"git ls-tree -r --name-only {branch}"
    result = run_git_command_with_retry(command.split(), stdout=subprocess.PIPE)
    files = result.stdout.decode().splitlines()
    return set(files)

def get_unused_files(branch):
    """Delete files that are unique to branch2."""
    # Get the files in each branch
    files_branch_master = get_branch_files(MASTER_BRANCH)
    files_branch_lang = get_branch_files(branch)

    # Find the files that are in branch2 but not in branch1
    unique_files = files_branch_lang - files_branch_master
    unique_files.discard('.translation-source-blobs.json')

    return unique_files


def cp_translation_to_repo_dir_and_check_gh_branch(branch, temp_folder, translate_files):
    """
    Get the translated files from the temp folder and copy them to the repo directory in the expected branch.
    Also remove all the files that are not in the master branch.
    """
    branch_exists = run_git_command_with_retry(['git', 'show-ref', '--verify', '--quiet', 'refs/heads/' + branch])
    # If branch doesn't exist, create it
    if branch_exists.returncode != 0:
        run_git_command_with_retry(['git', 'checkout', '-b', branch])
    else:
        run_git_command_with_retry(['git', 'checkout', branch])

    # Get files to delete
    files_to_delete = get_unused_files(branch)

    # Delete files
    for file in files_to_delete:
        os.remove(file)
        print(f"[+] Deleted {file}")
    
    # Walk through source directory
    for dirpath, dirnames, filenames in os.walk(temp_folder):
        # Compute destination path
        dest_path = os.path.join(os.getcwd(), os.path.relpath(dirpath, temp_folder))
        
        # Create directory structure in destination, if not already present
        if not os.path.exists(dest_path):
            os.makedirs(dest_path)
        
        # Copy each file from source to destination
        for file_name in filenames:
            src_file = os.path.join(dirpath, file_name)
            shutil.copy2(src_file, dest_path)
            if not "/images/" in src_file and not "/theme/" in src_file:
                print(f"[+] Copied from {src_file} to {file_name}")
    
    if translate_files:
        commit_and_push(translate_files, branch)
    else:
        print("No commiting anything, leaving in language branch")

def commit_and_push(translate_files, branch):
    # Define the commands we want to run
    commands = [
        ['git', 'add', '-A'],
        ['git', 'commit', '-m', f"Translated {translate_files} to {branch}"[:72]],
        ['git', 'push', '--set-upstream', 'origin', branch],
    ]

    for cmd in commands:
        result = run_git_command_with_retry(cmd, capture_output=True, text=True)
        
        # Print stdout and stderr (if any)
        if result.stdout:
            print(f"STDOUT for {cmd}:\n{result.stdout}")
            if "nothing to commit" in result.stdout.lower():
                print("Nothing to commit, leaving")
                exit(0)
        
        if result.stderr:
            print(f"STDERR for {cmd}:\n{result.stderr}")
        
        # Check for errors
        if result.returncode != 0:
            raise RuntimeError(
                f"Command `{cmd}` failed with exit code {result.returncode}"
            )

    print("Commit created and pushed")


def translate_text(language, text, file_path, model, cont=0, slpitted=False, client=None):
    if not text:
        return text
    
    messages = [
        {"role": "system", "content": "You are a professional hacker, translator and writer. You translate everything super clear and as concise as possible without loosing information. Do not return invalid Unicode output and do not translate markdown or html tags or links."},
        {"role": "system", "content": f"""The following is content from a hacking book about technical hacking techiques. The following given content is from the file {file_path}.
Translate the relevant English text to {language} and return the translation keeping exactly the same markdown and html syntax and following this guidance:

- Don't translate things like code, hacking technique names, common hacking words, cloud/SaaS platform names (like Workspace, aws, gcp...), the word 'leak', pentesting, links and markdown tags.
- Don't translate links or paths, e.g. if a link or ref is to "lamda-post-exploitation.md" don't translate that path to the language. 
- Don't translate or modify tags, links, refs and paths like in:
    - {{#tabs}}
    - {{#tab name="Method1"}}
    - {{#ref}}\ngeneric-methodologies-and-resources/pentesting-methodology.md\n{{#endref}}
    - {{#include ./banners/hacktricks-training.md}}
    - {{#ref}}macos-tcc-bypasses/{{#endref}}
    - {{#ref}}0.-basic-llm-concepts.md{{#endref}}
- Don't translate any other tag, just return markdown and html content as is.
- Keep the heading `## References` exactly in English.
- Keep every `<sup>[[N]](#references)</sup>` citation unchanged.
- In numbered reference bullets, translate only the source title. Do not change the number, order, or URL.
- If placeholders like `__HTC_STRUCT_0000__` appear, preserve every one exactly once in the same order.

Also don't add any extra stuff in your response that is not part of the translation and markdown syntax."""},
        {"role": "user", "content": text},
    ]
    try:
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=1 # 1 because gpt-5 doesn't support other
        )
    except Exception as e:
        print("Python Exception: " + str(e))
        if cont > 6:
            raise RuntimeError(f"Page {file_path} could not be translated after retries") from e
        if "exceeded your current quota" in str(e).lower():
            raise RuntimeError("Critical error: translation quota exceeded") from e
        
        if "is currently overloaded" in str(e).lower():
            print("Overloaded, waiting 30 seconds")
            time.sleep(30)
        
        elif "timeout" in str(e).lower():
            print("Timeout, waiting 30 seconds")
            cont += 1
            time.sleep(30)
        
        elif "rate limit" in str(e).lower():
            print("Rate limit, waiting 60 seconds")
            cont += 1
            time.sleep(60)
        
        elif "maximum context length" in str(e).lower() or "generated invalid unicode output" in str(e).lower():
            if "maximum context length" in str(e).lower():
                print("Maximum context length, splitting text in two and translating separately")

            elif "generated invalid unicode output" in str(e).lower():
                print("Invalid unicode error detected.")

            if slpitted or len(text.split('\n')) < 2:
                raise RuntimeError(f"Page {file_path} could not be translated after splitting") from e
            
            text1 = text.split('\n')[:len(text.split('\n'))//2]
            text2 = text.split('\n')[len(text.split('\n'))//2:]
            return translate_text(language, '\n'.join(text1), file_path, model, cont + 1, False, client) + '\n' + translate_text(language, '\n'.join(text2), file_path, model, cont + 1, True, client)

        print("Retrying translation")
        return translate_text(language, text, file_path, model, cont + 1, False, client)

    response_message = response.choices[0].message.content.strip()
    response_message = response_message.replace("bypassy", "bypasses") # PL translations translates that from time to time
    response_message = response_message.replace("Bypassy", "Bypasses")
    response_message = response_message.replace("-privec.md", "-privesc.md") # PL translations translates that from time to time

    # Restore source directives after all model-provided text normalization.
    # This preserves exact mdBook syntax while retaining translated prose.
    restored = preserve_ref_blocks(text, response_message)
    if restored == text and response_message != text and MDBOOK_REF_BLOCK_RE.search(text):
        print(f"Retrying {file_path} with protected reference blocks")
        return translate_around_protected_markup(language, text, file_path, model, client)
    response_message = restored
    restored = preserve_mdbook_directives(text, response_message)
    if restored == text and response_message != text and MDBOOK_DIRECTIVE_RE.search(text):
        print(f"Retrying {file_path} with protected mdBook markup")
        return translate_around_protected_markup(language, text, file_path, model, client)
    response_message = restored
    restored = preserve_reference_markup(text, response_message)
    if restored == text and response_message != text and (
        REFERENCES_HEADING_RE.search(text)
        or LINKED_CITATION_RE.search(text)
        or REFERENCE_LINE_RE.search(text)
    ):
        print(f"Retrying {file_path} with protected reference markup")
        return translate_around_protected_markup(language, text, file_path, model, client)
    response_message = restored

    # Sometimes chatgpt modified the number of "#" at the beginning of the text, so we need to fix that. This is specially important for the first line of the MD that mucst have only 1 "#"
    cont2 = 0
    while (text.startswith('# ') and not response_message[cont2:].startswith('# ')):
        cont2 += 1
        if cont2 > 3:
            cont2 = 0
            print(f"Error with initial '#', something went wrong, recheck: {response_message[:30]}")
            break
    
    response_message = response_message[cont2:]
    # The model can *add* citations or a References heading even when the
    # English chunk has none. The source-preservation helpers above mainly
    # repair changed or missing source markup, so reject added markup too.
    # Masked intermediate responses are checked by their caller after the
    # source markers have been restored (or retried as separate prose).
    if "__HTC_STRUCT_" not in text and not protected_markup_is_intact(text, response_message):
        if cont >= 2:
            raise RuntimeError(f"Page {file_path} changed protected markup after retries")
        return translate_text(language, text, file_path, model, cont + 1, slpitted, client)

    return response_message


def fenced_code_spans(text):
    """Locate fenced blocks without treating indented inner backticks as fences."""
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


def split_text(text, model):
    """Chunk prose for the model while passing complete code blocks verbatim."""
    def prose_chunks(prose):
        result = []
        chunk = ""
        in_ref = False
        for line in prose.splitlines(keepends=True):
            if line.startswith("{{#ref}}"):
                in_ref = True
            if in_ref:
                line = line.replace("`", "")
            if line.startswith("{{#endref}}"):
                in_ref = False
            if chunk and ((line.startswith("#") and reportTokens(chunk + line, model) > MAX_TOKENS * 0.8)
                          or reportTokens(chunk + line, model) > MAX_TOKENS):
                result.append(chunk)
                chunk = ""
            chunk += line
        if chunk:
            result.append(chunk)
        return result

    chunks = []
    cursor = 0
    for start, end in fenced_code_spans(text):
        chunks.extend(prose_chunks(text[cursor:start]))
        chunks.append(text[start:end])
        cursor = end
    chunks.extend(prose_chunks(text[cursor:]))
    return chunks


def copy_dirs(source_path, dest_path, folder_names):
    for folder_name in folder_names:
        source_folder = os.path.join(source_path, folder_name)
        destination_folder = os.path.join(dest_path, folder_name)
        if not os.path.exists(source_folder):
            print(f"Error: {source_folder} does not exist.")
        else:
            # Copy the theme folder
            os.makedirs(os.path.dirname(destination_folder.rstrip(os.sep)) or dest_path, exist_ok=True)
            shutil.copytree(source_folder, destination_folder)
            print(f"Copied {folder_name} folder from {source_folder} to {destination_folder}")

def move_files_to_push(source_path, dest_path, relative_file_paths):
    for file_path in relative_file_paths:
        source_filepath = os.path.join(source_path, file_path)
        dest_filepath = os.path.join(dest_path, file_path)
        if not os.path.exists(source_filepath):
            print(f"Error: {source_filepath} does not exist.")
        else:
            os.makedirs(os.path.dirname(dest_filepath), exist_ok=True)
            shutil.copy2(source_filepath, dest_filepath)
            print(f"[+] Copied {file_path}")

def has_current_summary_checkpoint(branch, english_summary, *, repo_dir=None):
    summary = "src/SUMMARY.md"
    checkpoint = subprocess.run(
        ["git", "show", f"refs/heads/{branch}:.translation-source-blobs.json"],
        cwd=repo_dir, capture_output=True, check=False,
    )
    if checkpoint.returncode:
        return False
    try:
        recorded = json.loads(checkpoint.stdout)["sources"][summary]
    except (ValueError, KeyError, TypeError):
        return False
    source_blob = subprocess.check_output(
        ["git", "hash-object", "--", english_summary], cwd=repo_dir, text=True,
    ).strip()
    if recorded != source_blob:
        return False
    existing = subprocess.run(
        ["git", "cat-file", "-e", f"refs/heads/{branch}:{summary}"],
        cwd=repo_dir, capture_output=True, check=False,
    )
    return existing.returncode == 0


def copy_files(source_path, dest_path, branch):
    file_names = ["hacktricks-preprocessor.py", "book.toml", ".gitignore", "src/robots.txt"]
    # The language branch already has a reviewed sidebar for this English source.
    if not has_current_summary_checkpoint(branch, "src/SUMMARY.md", repo_dir=source_path):
        file_names.append("src/SUMMARY.md")
    move_files_to_push(source_path, dest_path, file_names)

def translate_file(language, file_path, file_dest_path, model, client):
    global VERBOSE
    
    if file_path.endswith('SUMMARY.md'):
        return
    
    with open(file_path, 'r', encoding='utf-8') as f:
        content = f.read()
    
    content_chunks = split_text(content, model)

    translated_content = ''
    start_time = time.time()
    for chunk in content_chunks:
        # Don't translate code blocks
        if not chunk.strip() or fenced_code_spans(chunk) == [(0, len(chunk))]:
            translated_content += chunk
            if chunk and not chunk.endswith('\n'):
                translated_content += '\n'
        else:
            # Model responses are stripped. Preserve the source separators so
            # fences following HTML summaries still start a Markdown block.
            leading = re.match(r'\s*', chunk).group()
            trailing = re.search(r'\s*$', chunk).group()
            prose = translate_text(language, chunk, file_path, model, cont=0, slpitted=False, client=client)
            translated_content += leading + prose.strip() + trailing
    
    elapsed_time = time.time() - start_time

    # Chunk-level checks cannot detect a citation/heading added across chunk
    # boundaries. Never write or checkpoint a structurally broken page.
    if not protected_markup_is_intact(content, translated_content):
        raise RuntimeError(f"Page {file_path} changed protected markup")
    if fenced_code_blocks(content) != fenced_code_blocks(translated_content):
        raise RuntimeError(f"Page {file_path} changed fenced code blocks")

    # make sure directory exists
    os.makedirs(os.path.dirname(file_dest_path), exist_ok=True)
    with open(file_dest_path, 'w', encoding='utf-8') as f:
        f.write(translated_content)
    
    #if VERBOSE:
    print(f"Page {file_path} translated in {file_dest_path} in {elapsed_time:.2f} seconds")


def translate_selected_files(language, paths, dest_folder, model, client, num_threads):
    # Initialize once before worker threads race to download the same vocabulary.
    if paths:
        _get_encoding_for_model(model)
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = {
            executor.submit(translate_file, language, path, os.path.join(dest_folder, path), model, client): path
            for path in paths
        }
        for future in concurrent.futures.as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                failures.append((futures[future], exc))
                print(f'Translation failed for {futures[future]}: {exc}')
    if failures:
        details = '; '.join(f'{path}: {exc}' for path, exc in failures)
        raise RuntimeError(
            f'{len(failures)} pages failed translation; no pages from this batch were published. {details}'
        ) from failures[0][1]


"""
def translate_directory(language, source_path, dest_path, model, num_threads, client):
    all_markdown_files = []
    for subdir, dirs, files in os.walk(source_path):
        for file in files:
            if file.endswith('.md') and file != "SUMMARY.md":
                source_filepath = os.path.join(subdir, file)
                dest_filepath = os.path.join(dest_path, os.path.relpath(source_filepath, source_path))
                all_markdown_files.append((source_filepath, dest_filepath))
    
    print(f"Translating {len(all_markdown_files)} files")

    #with tqdm(total=len(all_markdown_files), desc="Translating Files") as pbar:
    with concurrent.futures.ThreadPoolExecutor(max_workers=num_threads) as executor:
        futures = []
        for source_filepath, dest_filepath in all_markdown_files:
            if os.path.exists(dest_filepath):
                continue
            os.makedirs(os.path.dirname(dest_filepath), exist_ok=True)
            future = executor.submit(translate_file, language, source_filepath, dest_filepath, model, client)
            futures.append(future)

        for future in concurrent.futures.as_completed(futures):
            try:
                future.result()
                #pbar.update()
            except Exception as exc:
                tb = traceback.format_exc()
                print(f'Translation generated an exception: {exc}')
                print("Traceback:", tb)
"""     

if __name__ == "__main__":
    print("- Version 2.0.0")
    # Set up argparse
    parser = argparse.ArgumentParser(description='Translate gitbook and copy to a new branch.')
    #parser.add_argument('-d', '--directory', action='store_true', help='Translate a full directory.')
    parser.add_argument('-l', '--language', required=True, help='Target language for translation.')
    parser.add_argument('-b', '--branch', required=True, help='Branch name to copy translated files.')
    parser.add_argument('-k', '--api-key', required=True, help='API key to use.')
    parser.add_argument(
        '-m',
        '--model',
        help=(
            'The OpenAI model to use. By default, load '
            f'{DEFAULT_OPENAI_MODEL_ALIAS} from the configured model-alias endpoint.'
        ),
    )
    parser.add_argument('-o', '--org-id', help='The org ID to use (if not set the default one will be used).')
    parser.add_argument('-f', '--file-paths', help='If this is set, only the indicated files will be translated (" , " separated).')
    parser.add_argument('--file-list', help='Newline-delimited file of pages to translate.')
    parser.add_argument('-n', '--dont-cd', action='store_false', help="If this is true, the script won't change the current directory.")
    parser.add_argument('-t', '--threads', default=5, type=int, help="Number of threads to use to translate a directory.")
    #parser.add_argument('-v', '--verbose', action='store_false', help="Get the time it takes to translate each page.")
    args = parser.parse_args()

    source_folder = os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[0])))
    dest_folder = tempfile.mkdtemp()
    language = args.language.capitalize()
    branch = args.branch
    model = select_openai_model(args.model)
    print(f"Using OpenAI model: {model}")
    org_id = args.org_id 
    num_threads = args.threads
    #VERBOSE = args.verbose

    client = OpenAI(
        api_key=args.api_key,
        organization=org_id
    )
    
    # Start with the current directory.
    current_dir = os.getcwd()

    # Check if model is gpt-3.5
    if "gpt-3.5" in model:
        MAX_TOKENS = 2000

    # Check the current directory
    if check_git_dir(current_dir):
        print('Found .git directory in current directory: ' + current_dir)
    else:
        # Check the parent directory
        parent_dir = os.path.dirname(current_dir)
        if check_git_dir(parent_dir):
            print('Found .git directory in parent directory: ' + parent_dir)
            
            # Change the current working directory to the parent directory
            os.chdir(parent_dir)
            print('Current working directory has been changed to: ' + os.getcwd())
        else:
            print('No .git directory found in current or parent directory. Exiting.')
            exit(1)

    current_dir = os.getcwd()
    print(f"The translated files will be copied to {current_dir}, make sure this is the expected folder.")
    source_folder = current_dir

    if not args.dont_cd:
        # Change to the parent directory
        os.chdir(source_folder)
    
    translate_files = None # Need to initialize it here to avoid error
    if args.file_paths or args.file_list:
        if args.file_paths and args.file_list:
            parser.error('Use either --file-paths or --file-list')
        if args.file_list:
            with open(args.file_list, encoding='utf-8') as f:
                translate_files = [line.strip() for line in f if line.strip()]
        else:
            translate_files = [f.strip() for f in args.file_paths.split(',') if f.strip()]
        translate_files = sorted(set(translate_files))
        for file_path in translate_files:
            if not file_path.startswith('src/') or not file_path.endswith('.md') or not os.path.isfile(file_path):
                raise ValueError(f'Invalid translation source path: {file_path}')
        translate_selected_files(language, translate_files, dest_folder, model, client, num_threads)
            
    #elif args.directory:
        # Translate everything
        #translate_directory(language, source_folder, dest_folder, model, num_threads, client)
    
    else:
        print("You need to indicate either a directory or a list of files to translate.")
        exit(0)

    copy_files(source_folder, dest_folder, branch)

    # Copy .gitbook folder
    folder_names = ["theme/", "src/images/"]
    copy_dirs(source_folder, dest_folder, folder_names)

    # Create the branch and copy the translated files
    cp_translation_to_repo_dir_and_check_gh_branch(branch, dest_folder, translate_files)

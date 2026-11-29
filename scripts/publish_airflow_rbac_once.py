"""Publish the reviewed Airflow chapter snapshots during the targeted release."""

from concurrent.futures import ThreadPoolExecutor
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

import boto3
from botocore.exceptions import ClientError

PATH = "pentesting-ci-cd/apache-airflow-security/airflow-rbac"
BUCKET = "hacktricks-cloud"
MAIN = re.compile(r"<main>(?P<body>.*?)</main>", re.S)
REVISIONS = {'de': {'parent': '82f6c3611317cf975c371bea1f3469c842b87123',
        'commit': 'b5815f5e2b121202f44a2d5c9ce087b78a397d4f',
        'before': 'ebbba61ce96db4f495a1c952836857f0d1dd21acf730d0b6d3962f71e7a4af7b',
        'after': '7a0ed38d0b68c041c89be86cb62f880637aca8c7e23064350872ea06c68f9c19'},
 'el': {'parent': 'da84daed263853e47dd4b6f667fd61ffadd33e6b',
        'commit': 'f13aa121910c64dcb13ff9633f3c56a67cc1a0af',
        'before': 'd5c3ff5193e17c0df274e03f9996199f72f893caf319ef5f06704b3808b27280',
        'after': '8eb22aba9d1d28eb0da29d46ba2dfbe137a1274333583942878e808f47193aba'},
 'es': {'parent': '82666392abc766c114190230e574aa67cd386930',
        'commit': 'c83317c9e5ab9ed1d4ae5c2bf31a4bddce4df120',
        'before': 'd2d248033ff047b0fae70864d48f994015295d667283ebd04f8f26e6554a19d5',
        'after': '6fc259eddf2af96db78fc7194c74461f06a6508e53b05a4015c3e650419fe66d'},
 'fr': {'parent': '4ad62ca90030b1ae7ed6963e909ec43f1f02ca4f',
        'commit': 'b16a967aafb26f2ac011f7a2305429f23673209e',
        'before': 'ef8a8396cdbb0c2bf55d9dd3deff5aa1f6d5938561fa2cc41f1dfe138071e642',
        'after': '89bd9c7a2f0557f94d71ca5519801d9c7b1b8d0bb71dde50e12d4fc7005311b9'},
 'hi': {'parent': '22714759d81736728abd26d7d3bd0fe8dd91ca98',
        'commit': '75ccc4f62bb3e7906b1eb87d67cc700e8915d708',
        'before': '9b963cadb437dcab7fb37ec4185d12f9406588f3a7f19db3fb2031d1bf19a14c',
        'after': 'ac94acaa46474fb479f65ce7a392ead35d817185bc176af67d2c2b7bb9a5e9d9'},
 'it': {'parent': '5d19799bae458b64527f12a6f600811373b8c79e',
        'commit': 'a115d43727b6ba33b3291efc696d0f28c90edb2d',
        'before': '97faa88201a058dbe0af37cfff30ed4abda06c97c9a8233dad199302a107aba5',
        'after': '33df1683b1eebee9fcb9c229e11ee52b9e04a9c5915f40439e2f8074455636d0'},
 'ja': {'parent': '7597077a42f4ca3c008f882e5b32c7f507ae91c5',
        'commit': '74159486a7747dd4a321105c6e155a13600ed828',
        'before': '8a380bc25b29383fd54c164c707270c69240a1418234addd554ae094345662ea',
        'after': 'c8ccfed52941241eec00473ff50b3522f6815545986f3ff6b73a6fa311b1c5fc'},
 'pt': {'parent': '801c93e11c5b56dbc6054c28d80f5a2add4e77e1',
        'commit': 'cf446b703bf07e9f0d9851a92bdf13c786435ea8',
        'before': '6feaba0dd22c1dadd85b5aad455667aa0f793c7a9abc6e62060461d21b21ef96',
        'after': '5f1ef6f92a3f136e4f3c87c92292f59a38699fb81c956376e297b15d25281ca9'},
 'sr': {'parent': '003572dbc469934399e3bbddf26b7b9533b86fde',
        'commit': 'bae7f65dcb577ee40fe724c2396772fd98f0504d',
        'before': '0ece8ebb31f665ecf97d69ff7f5b9cba2b6f7a3d0ba9a995a2718904a48b0f26',
        'after': 'fcb4d17452c69164f2169c40824e03e1e1659c467c4cd8abb9ed9e88c9157477'},
 'sw': {'parent': 'ed7bca1520ef2925416cb114355a5641330694f4',
        'commit': 'c1f91d67efdc5e84c054c43a88b24492b021637b',
        'before': 'be774bf3ea86a22ac5070f85234202a478c3107440b7b1b75a5194a8fb023d88',
        'after': '09914c35e5f2c3593559d0d6c98ce3a17de5456e51da0c46bb18ebbce3c0bcb1'},
 'tr': {'parent': 'ce0e312f1deacbac7b8179bf9c70b57fc6cc3092',
        'commit': '5816899cb43d217b638b9b80b6fb1441c2000977',
        'before': '7b54bed8ba8c65713482a9425f9de2c39c68c765673b5d4aa6a7df5c7697624a',
        'after': '2bbe1687c4cd1fba65eda3ceec33e3677ef1fe9faf8898f9054ad24b0b74a913'},
 'vi': {'parent': 'dc9faca2a164623c19e9a08064d40cbcb8976fef',
        'commit': '19193d4e69021d6f4cae9f02c6671e1db78e6e91',
        'before': '370be7ee71690033cca26d4e73ddb591513508dc0a82681569b05325ae0f44bf',
        'after': 'd385eba6a7fb5f1322f0b7a4267d3c0075ce8b0c541c8875c9bc27b1aa74158f'},
 'zh': {'parent': 'de23370a6e0a232d9eb035d09c0fffa978e3018e',
        'commit': '4c914f70f97c9caac8201c095b02362eb4db9553',
        'before': '19e8e79d6bd9936ec5a48922700511ea77c4210161725cb19a3ad6fae4c7a5e5',
        'after': '3357202b1d9fb8dccf0c93033b7977a26947c770a526809d2dd77f5065a37837'}}


def command(*args):
    return subprocess.check_output(args)


def aws(service, operation, *args):
    return json.loads(command("aws", "--no-cli-pager", service, operation, *args))


def digest(content):
    return hashlib.sha256(content).hexdigest()


def prepare_chapter(root, language, spec):
    key = f"{language}/{PATH}.html"
    live_file = root / f"{language}.live.html"
    meta = aws("s3api", "get-object", "--bucket", BUCKET, "--key", key, str(live_file))
    live = live_file.read_bytes()
    if digest(live) == spec["after"]:
        return key, None, None
    if digest(live) != spec["before"]:
        raise RuntimeError(f"{language} production source has changed")
    if meta.get("ContentType") != "text/html" or meta.get("ServerSideEncryption") != "AES256" or meta.get("Metadata"):
        raise RuntimeError(f"{language} has unexpected object metadata")
    if any(name in meta for name in ("CacheControl", "ContentEncoding", "ContentLanguage",
                                      "ContentDisposition", "Expires", "WebsiteRedirectLocation")):
        raise RuntimeError(f"{language} has unexpected object headers")
    before, after = [
        MAIN.search((root / "book" / f"{language}-{state}.html").read_text(encoding="utf-8"))["body"].splitlines(keepends=True)
        for state in ("before", "after")
    ]
    article = live.decode()
    section = MAIN.search(article)
    body = section["body"]
    for kind, i1, i2, j1, j2 in difflib.SequenceMatcher(a=before, b=after, autojunk=False).get_opcodes():
        if kind == "equal":
            continue
        old, new = "".join(before[i1:i2]), "".join(after[j1:j2])
        if not old or not new or body.count(old) != 1:
            raise RuntimeError(f"{language} has an unexpected rendered section")
        body = body.replace(old, new, 1)
    updated = (article[:section.start("body")] + body + article[section.end("body"):]).encode()
    if digest(updated) != spec["after"]:
        raise RuntimeError(f"{language} output differs from the reviewed preview")
    output = root / f"{language}.reviewed.html"
    output.write_bytes(updated)
    return key, output, meta["ETag"]


def publish(root, item, s3):
    key, file, etag = item
    if file is not None:
        s3.put_object(Bucket=BUCKET, Key=key, Body=file.read_bytes(), ContentType="text/html",
                      ServerSideEncryption="AES256", IfMatch=etag)
        check = root / file.name.replace(".reviewed.", ".published.")
        aws("s3api", "get-object", "--bucket", BUCKET, "--key", key, str(check))
        if check.read_bytes() != file.read_bytes():
            raise RuntimeError(f"Uploaded object differs for {key}")
    return f"/{key}"


def main():
    distribution = os.environ["DISTRIBUTION_ID"]
    remote = {ref.rsplit("/", 1)[-1]: sha for sha, ref in
              (line.split() for line in command("git", "ls-remote", "--heads", "origin", *REVISIONS).decode().splitlines())}
    if remote != {language: spec["commit"] for language, spec in REVISIONS.items()}:
        raise RuntimeError("Language branch changed since review")
    subprocess.run(["git", "fetch", "--depth=2", "--no-tags", "origin", *remote.values()], check=True)
    with TemporaryDirectory() as folder:
        root = Path(folder)
        src = root / "src"
        src.mkdir()
        (root / "book.toml").write_text('[book]\ntitle = "Airflow Chapter Verification"\n[build]\nuse-default-preprocessors = false\n')
        chapters = []
        for language, spec in REVISIONS.items():
            for state, sha in (("before", spec["parent"]), ("after", spec["commit"])):
                name = f"{language}-{state}.md"
                (src / name).write_bytes(command("git", "show", f"{sha}:src/{PATH}.md"))
                chapters.append(f"- [{language} {state}]({name})\n")
        (src / "SUMMARY.md").write_text("# Summary\n\n" + "".join(chapters))
        subprocess.run(["mdbook", "build", root], check=True)
        with ThreadPoolExecutor(max_workers=5) as pool:
            staged = list(pool.map(lambda language: prepare_chapter(root, language, REVISIONS[language]), REVISIONS))
        published = []
        errors = []
        s3 = boto3.client("s3")
        for item in staged:
            try:
                published.append(publish(root, item, s3))
            except (ClientError, RuntimeError, subprocess.CalledProcessError) as error:
                errors.append(str(error))
        if published:
            result = aws("cloudfront", "create-invalidation", "--distribution-id", distribution, "--paths", *published)
            print(f"Published {len(published)} verified Airflow pages. CloudFront invalidation {result['Invalidation']['Id']}")
        if errors:
            raise RuntimeError("\n".join(errors))


if __name__ == "__main__":
    main()

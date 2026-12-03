#!/usr/bin/env python3
"""Resolve which design-system doc governs the changed files of a repo.

Reads the user's private list (`$DESIGN_SYSTEMS_FILE`, default
`~/.agents/design-systems.yaml`), matches the repo by its normalized `origin`
remote (or by `path`), applies each entry's `paths` / `exclude` globs to the
changed files, and prints one JSON object to stdout:

    {"records": [{"status": "listed"|"fallback"|"missing", "doc": "/abs",
                  "name": "web-app"|null, "scoped_files": [...],
                  "local_only": bool,
                  "reason": "not found"|"not readable"}],   # missing only
     "errors": [...]}

A repo with no matching list entry falls back to a `design.md` / `DESIGN.md`
at its root (only the root). A repo that some entry matches never falls back.
An empty `records` list means no design review for this change.

Changed files are read from stdin, one repo-relative path per line, or, with
`--scope-json`, as the `changed_files` list of `review-scope.py`'s JSON output
(so file names never pass through a shell command line).
Exit 0 whenever resolution ran (problems are data in `errors`); non-zero only
when the script itself cannot run.

List shape (documented subset of YAML; anything else is an error):

    entries:
      - name: web-app
        remote: gitlab.com/org/repo      # or: path: /abs/top-level/dir
        paths:                           # optional, default: whole repo
          - repos/web/**
        exclude: [repos/web/island/**]   # optional
        doc: ~/Code/design/web/design.md
        local_only: true                 # optional
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

LIST_KEYS = {"name", "remote", "path", "paths", "exclude", "doc", "local_only"}
LIST_VALUED = {"paths", "exclude"}


class ListError(Exception):
    pass


def _strip_comment(raw: str) -> str:
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        end = raw.find(raw[0], 1)
        if end != -1 and (not raw[end + 1:].strip() or raw[end + 1:].lstrip().startswith("#")):
            return raw[: end + 1]
        return raw
    return re.sub(r"\s+#.*$", "", raw)


def _scalar(raw: str) -> str:
    raw = _strip_comment(raw)
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[1:-1]
    return raw


def _inline_list(raw: str, lineno: int) -> list[str]:
    raw = re.sub(r"\]\s+#.*$", "]", raw.strip())
    if not (raw.startswith("[") and raw.endswith("]")):
        raise ListError(f"line {lineno}: unterminated inline list")
    inner = raw[1:-1].strip()
    return [_scalar(p) for p in inner.split(",")] if inner else []


def parse_list(text: str) -> list[dict]:
    entries: list[dict] = []
    current: dict | None = None
    pending_list: str | None = None
    seen_root = False
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            if stripped != "entries:":
                raise ListError(f"line {lineno}: expected 'entries:'")
            seen_root = True
            continue
        if not seen_root:
            raise ListError(f"line {lineno}: content before 'entries:'")
        if stripped.startswith("- ") and pending_list and current is not None and indent > 4:
            current[pending_list].append(_scalar(stripped[2:]))
            continue
        if stripped.startswith("- "):
            current = {}
            entries.append(current)
            stripped = stripped[2:].strip()
        if current is None or ":" not in stripped:
            raise ListError(f"line {lineno}: expected 'key: value'")
        key, _, value = stripped.partition(":")
        key = key.strip()
        if key not in LIST_KEYS:
            raise ListError(f"line {lineno}: unknown key '{key}'")
        value = _strip_comment(value)
        pending_list = None
        if key in LIST_VALUED:
            if value:
                current[key] = _inline_list(value, lineno)
            else:
                current[key] = []
                pending_list = key
        elif key == "local_only":
            if value.lower() not in ("true", "false"):
                raise ListError(f"line {lineno}: local_only must be true or false")
            current[key] = value.lower() == "true"
        else:
            current[key] = _scalar(value)
    for i, entry in enumerate(entries, 1):
        if "doc" not in entry or not ("remote" in entry or "path" in entry):
            raise ListError(f"entry {i}: needs 'doc' and one of 'remote' / 'path'")
    return entries


def normalize_remote(url: str) -> str:
    url = url.strip()
    url = re.sub(r"^[a-z][a-z0-9+.-]*://", "", url, flags=re.I)
    url = re.sub(r"^[^@/]+@", "", url)
    m = re.match(r"^([^/:]+):(\d+)/(.*)$", url)
    if m:
        url = f"{m.group(1)}/{m.group(3)}"
    else:
        url = re.sub(r"^([^/:]+):", r"\1/", url)
    url = re.sub(r"\.git/?$", "", url).rstrip("/")
    host, _, rest = url.partition("/")
    return f"{host.lower()}/{rest}" if rest else host.lower()


def glob_to_regex(glob: str) -> re.Pattern:
    out, i = "", 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif glob.startswith("**", i):
            out += ".*"
            i += 2
        elif glob[i] == "*":
            out += "[^/]*"
            i += 1
        elif glob[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(glob[i])
            i += 1
    return re.compile(f"^{out}$")


def git(repo: str, *args: str) -> str | None:
    res = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else None


def repo_identity(repo: str) -> tuple[str | None, str, set[str]]:
    top = git(repo, "rev-parse", "--show-toplevel") or repo
    tops = {os.path.realpath(top)}
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common:
        tops.add(os.path.realpath(os.path.dirname(common)))
    remote = git(repo, "remote", "get-url", "origin")
    return (normalize_remote(remote) if remote else None), top, tops


def entry_matches_repo(entry: dict, remote: str | None, tops: set[str]) -> bool:
    if "remote" in entry and remote:
        return normalize_remote(entry["remote"]) == remote
    if "path" in entry:
        return os.path.realpath(os.path.expanduser(entry["path"])) in tops
    return False


def in_scope(entry: dict, rel: str) -> bool:
    paths = entry.get("paths") or ["**"]
    if not any(glob_to_regex(g).match(rel) for g in paths):
        return False
    return not any(glob_to_regex(g).match(rel) for g in entry.get("exclude", []))


def _regular_file_inside(path: str, top: str) -> bool:
    """A real file in the repo, not a link that could point the reviewer elsewhere."""
    if os.path.islink(path) or not os.path.isfile(path):
        return False
    return os.path.dirname(os.path.realpath(path)) == os.path.realpath(top)


def root_fallback(top: str) -> str | None:
    try:
        names = os.listdir(top)
    except OSError:
        return None
    candidates = [n for n in ("design.md", "DESIGN.md") if n in names]
    candidates += [n for n in sorted(names) if n.lower() == "design.md" and n not in candidates]
    for name in candidates:
        path = os.path.join(top, name)
        if _regular_file_inside(path, top):
            return path
    return None


def resolve(repo: str, changed: list[str], list_path: str) -> dict:
    records: list[dict] = []
    errors: list[str] = []
    entries: list[dict] = []
    if os.path.exists(list_path):
        try:
            with open(list_path, encoding="utf-8") as fh:
                entries = parse_list(fh.read())
        except (OSError, UnicodeDecodeError, ListError) as exc:
            errors.append(f"{list_path}: {exc}")
    remote, top, tops = repo_identity(repo)
    matched = [e for e in entries if entry_matches_repo(e, remote, tops)]
    for entry in matched:
        scoped = [f for f in changed if in_scope(entry, f)]
        if not scoped:
            continue
        doc = os.path.expanduser(entry["doc"])
        record = {
            "status": "listed",
            "doc": doc,
            "name": entry.get("name"),
            "scoped_files": scoped,
            "local_only": bool(entry.get("local_only", False)),
        }
        if not os.path.isfile(doc):
            record.update(status="missing", reason="not found")
        elif not os.access(doc, os.R_OK):
            record.update(status="missing", reason="not readable")
        records.append(record)
    if not matched and changed:
        if os.path.realpath(top) == os.path.realpath(repo):
            top = os.path.abspath(repo)
        doc = root_fallback(top)
        if doc:
            records.append({
                "status": "fallback",
                "doc": doc,
                "name": None,
                "scoped_files": list(changed),
                # An unreadable list may have hidden a local_only entry for
                # this repo, so fail closed.
                "local_only": bool(errors),
            })
    return {"records": records, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.getcwd())
    parser.add_argument("--scope-json", action="store_true",
                        help="stdin is review-scope.py JSON; read its changed_files")
    args = parser.parse_args()
    list_path = os.path.expanduser(
        os.environ.get("DESIGN_SYSTEMS_FILE") or "~/.agents/design-systems.yaml"
    )
    raw = sys.stdin.read()
    input_errors: list[str] = []
    if args.scope_json:
        try:
            files = json.loads(raw).get("changed_files")
        except (ValueError, AttributeError):
            files = None
        if not isinstance(files, list):
            input_errors.append("--scope-json: stdin has no changed_files list")
            files = []
        changed = [f for f in files if isinstance(f, str) and f.strip()]
    else:
        changed = [line.strip() for line in raw.splitlines() if line.strip()]
    result = resolve(args.repo, changed, list_path)
    result["errors"] = input_errors + result["errors"]
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

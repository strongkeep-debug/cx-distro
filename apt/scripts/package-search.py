#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Find binary packages in the CX checkout, Debian indexes or the local APT cache."""

from __future__ import annotations

import argparse
import difflib
import gzip
import http.client
import json
import os
import re
import stat
import subprocess
import sys
from collections import deque
from itertools import chain
from pathlib import Path
from typing import Iterable, NamedTuple

ROOT = Path(__file__).resolve().parents[2]
NAME = re.compile(r"[a-z0-9][a-z0-9+.-]*")
# Alternatives stay ordered. Only packages present in the selected source can match.
INTENTS = {
    "web server": ("nginx", "apache2", "caddy", "httpd"),
    "http server": ("nginx", "apache2", "caddy", "httpd"),
    "host site": ("nginx", "apache2", "caddy", "httpd"),
    "host website": ("nginx", "apache2", "caddy", "httpd"),
    "web browser": ("firefox", "chromium", "chromium-browser", "www-browser"),
    "text editor": ("vim", "nano", "emacs", "editor"),
    "edit text": ("vim", "nano", "emacs", "editor"),
    "edit photos": ("gimp", "krita", "darktable"),
    "image editor": ("gimp", "krita", "darktable"),
    "postgres": ("postgresql", "postgis", "postgresql-client"),
    "database": ("postgresql", "mariadb-server", "sqlite3"),
    "db": ("postgresql", "mariadb-server", "sqlite3"),
    "python": ("python3",),
    "c++ compiler": ("g++", "clang", "c++-compiler"),
    "play videos": ("vlc", "mpv"),
    "local ai": ("cx-llm", "cx-model-tiny", "cx-model-base"),
}
FILLER = set("a an the for to my me i need want can you please find show install "
             "tool tools program packages package that help with on linux would like run".split())


class Package(NamedTuple):
    name: str
    section: str
    summary: str
    provides: tuple[str, ...]


def packages(lines: Iterable[str]) -> Iterable[Package]:
    """Stream just search fields, inheriting Section in debian/control files."""
    stanza = {}
    section = ""
    folded = False
    for line in chain(lines, ["\n"]):
        if line.strip():
            if line.startswith((" ", "\t")):
                if folded:
                    stanza["Provides"] += " " + line.strip()
                continue
            key, _, value = line.partition(":")
            folded = key == "Provides"
            if key in {"Package", "Section", "Source", "Provides", "Description", "Description-en"}:
                stanza[key] = value.strip()
            continue
        if "Source" in stanza and "Package" not in stanza:
            section = stanza.get("Section", "")
        name = stanza.get("Package", "")
        if NAME.fullmatch(name):
            provided = tuple(m[0] for part in stanza.get("Provides", "").split(",")
                             if (m := NAME.match(part.strip())))
            category = stanza.get("Section", section).rsplit("/", 1)[-1]
            summary = stanza.get("Description") or stanza.get("Description-en", "")
            yield Package(name, category, summary, provided)
        stanza = {}
        folded = False


def catalog(args) -> dict[str, Package]:
    result = {}

    def collect(lines):
        for pkg in packages(lines):
            if not args.category or pkg.section.casefold() == args.category.casefold():
                result.setdefault(pkg.name, pkg)

    if args.apt:
        with subprocess.Popen(["apt-cache", "dumpavail"], stdout=subprocess.PIPE,
                              encoding="utf-8", errors="replace") as process:
            collect(process.stdout)
        if process.returncode:
            raise ValueError("apt-cache dumpavail failed")
    else:
        paths = args.index or sorted((ROOT / "packages").glob("*/debian/control"))
        if not paths:
            raise ValueError("No control files found. Use --index or --apt.")
        for path in paths:
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", encoding="utf-8", errors="replace") as stream:
                collect(stream)
    return result


def local_suggestions(model: str, query: str) -> list[str]:
    """Ask an explicitly selected local Ollama model for names, never commands."""
    body = json.dumps({
        "model": model, "stream": False,
        "options": {"temperature": 0, "num_ctx": 2048, "num_predict": 80},
        "format": {"type": "object", "properties": {"packages": {
            "type": "array", "items": {"type": "string"}, "maxItems": 5}},
            "required": ["packages"]},
        "prompt": "Name up to five Debian binary packages for this task, best first. "
                  "Return a JSON object with a packages array of names only. Task: " + query,
    })
    connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=60)
    try:
        connection.request("POST", "/api/generate", body, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Ollama returned HTTP {response.status}")
        names = json.loads(json.loads(response.read(65536))["response"])["packages"]
        if not isinstance(names, list):
            raise ValueError("Expected a list of names")
        return [name for name in names[:5] if isinstance(name, str) and NAME.fullmatch(name)]
    finally:
        connection.close()


def search(query: str, available: dict[str, Package], limit: int, suggestions=()):
    """Prefer literal names, then aliases/providers, then text and approximate matches."""
    raw = query.casefold().strip("?!,.")
    if not raw:
        return None, []
    terms = [word for word in NAME.findall(raw) if word not in FILLER]
    phrase = " ".join(terms) or raw
    aliases = INTENTS.get(phrase, ())
    # A valid virtual name (e.g. cx-gpu-backend) needs no spelling correction.
    virtual = any(phrase in pkg.provides for pkg in available.values())
    correction = None
    if (raw not in available and phrase not in available and not aliases and not virtual
            and 4 <= len(phrase) <= 64):
        intents = difflib.get_close_matches(phrase, INTENTS, n=1, cutoff=.82)
        if intents:
            aliases = INTENTS[intents[0]]
        if not any(name in available for name in aliases) and " " not in phrase:
            choices = (name for name in available if abs(len(name) - len(phrase)) <= 3)
            aliases = difflib.get_close_matches(phrase, choices, n=1, cutoff=.78)
        correction = next((n for n in aliases if n in available), None)

    preferred = dict.fromkeys([*aliases, *(s for s in suggestions if s in available)])
    priority = {name: i for i, name in enumerate(preferred)}

    def score(pkg):
        if pkg.name in (raw, phrase):
            return 0, 0
        if phrase in pkg.provides:
            return 1, 0
        if pkg.name in priority:
            return 2, priority[pkg.name]
        if any(name in aliases for name in pkg.provides):
            return 3, 0
        if pkg.name.startswith((correction or phrase) + "-"):
            return 4, len(pkg.name)
        if len(phrase) >= 3 and phrase in pkg.name:
            return 5, len(pkg.name)
        text = pkg.name.replace("-", " ") + " " + pkg.summary.casefold()
        if terms and (len(phrase) > 2 or phrase in text.split()) and all(t in text for t in terms):
            return 6, len(text)

    ranked = [(key, pkg) for pkg in available.values() if (key := score(pkg))]
    matches = [pkg for _, pkg in sorted(ranked)[:limit]]
    return correction, matches


def history(path: Path, query: str, limit: int) -> list[str]:
    """Append to a dedicated file, or read the newest queries first."""
    header = "# CX package search history v1\n"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Use a regular file for history")
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT if query else os.O_RDONLY
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a+" if query else "r", encoding="utf-8") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Use a dedicated history file")
        stream.seek(0)
        if info.st_size and stream.readline(len(header) + 1) != header:
            raise ValueError("Unrecognized history file")
        if query:
            stream.write(("" if info.st_size else header) + query + "\n")
            return []
        return list(reversed(deque(map(str.strip, stream), maxlen=limit)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="*", help="Package name or task in plain English")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--index", type=Path, action="append", help="Packages or Packages.gz (repeatable)")
    source.add_argument("--apt", action="store_true", help="Search apt-cache dumpavail")
    parser.add_argument("--category", help="Filter by Debian section, e.g. web")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--model", metavar="MODEL", help="Ask local Ollama for extra package names")
    parser.add_argument("--history", type=Path, metavar="FILE",
                        help="Append this search, or show recent searches when no query is given")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    query = " ".join(" ".join(args.query).split())
    if args.limit < 1 or args.limit > sys.maxsize:
        parser.error("--limit must be positive")
    if not query and not args.history:
        parser.error("Provide a search query or --history FILE")
    try:
        if not query:
            recent = history(args.history, query, args.limit)
            print(json.dumps(recent) if args.json else "\n".join(recent))
            return 0

        available = catalog(args)
        suggestions = []
        if args.model:
            try:
                suggestions = local_suggestions(args.model, query)
            except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError) as exc:
                print(f"Model unavailable ({exc}). Using local index only.", file=sys.stderr)
        correction, results = search(query, available, args.limit, suggestions)
        if args.history:
            if args.history.resolve() in [path.resolve() for path in args.index or ()]:
                raise ValueError("The history file cannot be a package index")
            history(args.history, query, args.limit)
    except (OSError, ValueError, EOFError) as exc:
        print(f"Search failed: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"suggestion": correction, "results": [p._asdict() for p in results]}))
    else:
        if correction:
            print(f"Did you mean: {correction}?")
        for rank, pkg in enumerate(results, 1):
            print(f"{rank}. {pkg.name} ({pkg.section or 'other'})  {pkg.summary}")
        if not results:
            print("No matching packages.")
    return 0 if results else 1


if __name__ == "__main__":
    raise SystemExit(main())

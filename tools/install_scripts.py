#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
"""Generate a reviewable Debian installation from APT history or a CX collection."""

from __future__ import annotations

import argparse
import gzip
import json
import re
import runpy
import subprocess
import sys
from pathlib import Path

import yaml

from collection_manager import CollectionStore, apt_package_arg
from migrate_packages import OPTIMIZER
from package_profiles import snapshot, validate


# Commandline and Requested-By can contain private data. Only read package records.
RECORD = re.compile(r"([a-z0-9][a-z0-9.+-]*(?::[a-z0-9-]+)?) \(([^()]+)\)")
FORMATS = {".sh": "bash", ".ps1": "powershell", ".yaml": "ansible", ".yml": "ansible"}
DEFAULTS = {"title": "CX package installation", "lock_timeout": 60, "recommends": True}
HEADER = "# cx-install-v1 "


def replay(versions: dict[str, str], transaction: list[tuple[str, str]]) -> None:
    for kind, raw in transaction:
        # The comma between old and new versions belongs to a record.
        for record in re.split(r"(?<=\)),\s*", raw):
            match = RECORD.fullmatch(record)
            if not match:
                raise ValueError(f"invalid {kind} record in APT history")
            name, value = match.groups()
            old, sep, new = value.partition(", ")
            if kind in ("Remove", "Purge"):
                versions.pop(name, None)
            elif kind in ("Upgrade", "Downgrade"):
                if not sep:
                    raise ValueError(f"expected old and new versions in {kind} record")
                if name in versions:
                    versions[name] = new
            elif not sep or new == "automatic":
                versions[name] = old
            else:
                raise ValueError("unexpected Install metadata")


def history_packages(path: Path) -> list[str]:
    """Replay only complete, successful transactions, oldest first."""
    versions = {}
    transaction = None
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            action, _, data = line.partition(":")
            if action == "Start-Date":
                transaction = []
            elif transaction is None:
                continue
            elif action == "Error":
                transaction = None
            elif action == "End-Date":
                replay(versions, transaction)
                transaction = None
            elif action in ("Install", "Remove", "Purge", "Upgrade", "Downgrade"):
                transaction.append((action, data.strip()))
    return [f"{name}@{version}" for name, version in versions.items()]


def check_packages(packages: list[str]) -> None:
    if (not isinstance(packages, list) or not packages
            or not all(isinstance(p, str) for p in packages)):
        raise ValueError("expected a nonempty list of packages")
    validate(packages)
    names = [p.partition("@")[0] for p in packages]
    if len(set(names)) != len(names) or any(n.split(":")[0].endswith("-") for n in names):
        raise ValueError("duplicate package or removal request")


def expand(packages: list[str], indexes: list[Path]) -> list[str]:
    """Resolve the full closure in one target release and architecture."""
    check_packages(packages)
    optimizer = runpy.run_path(str(OPTIMIZER))
    available, providers = optimizer["load_packages"](Path.cwd(), indexes)
    roots = {}
    architectures = set()
    for package in packages:
        key, _, pin = package.partition("@")
        name, _, arch = key.partition(":")
        if arch and arch != "all":
            architectures.add(arch)
        if name in roots or len(architectures) > 1:
            raise ValueError("use a single target architecture")
        roots[name] = key
        if pin:
            choices = [item for item in available.get(name, ()) if item.version == pin]
            if not choices:
                raise ValueError(f"pin not present in index: {package}")
            available[name] = choices
    # Discard virtual providers removed by a pin. A real root must resolve to itself.
    for name, choices in providers.items():
        providers[name] = [
            (item, provided) for item, provided in choices
            if item in available[item.name] and not (name in roots and name in available)
        ]
    plan = optimizer["resolve_targets"](list(roots), available, providers)
    if plan.missing or plan.conflicts:
        raise ValueError("cannot resolve: " + ", ".join(plan.missing + plan.conflicts))
    if any(name in available and name != chosen for name, chosen in plan.roots.items()):
        raise ValueError("a requested package was shadowed by a virtual provider")
    resolved = [
        f"{roots.get(name, name)}@{item.version}" for name, item in sorted(plan.selected.items())
    ]
    check_packages(resolved)
    return resolved


def settings(template: dict) -> dict:
    """Templates are data, never shell fragments."""
    if not isinstance(template, dict) or template.keys() - DEFAULTS.keys():
        raise ValueError("unexpected template field")
    options = DEFAULTS | template
    title, seconds = options["title"], options["lock_timeout"]
    if not isinstance(title, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,79}", title):
        raise ValueError("invalid title")
    if type(seconds) is not int or not 0 <= seconds <= 3600:
        raise ValueError("invalid lock_timeout")
    if not isinstance(options["recommends"], bool):
        raise ValueError("invalid recommends")
    return options


def apt_args(plan: dict) -> list[str]:
    options = settings(plan["template"])
    if not isinstance(plan["offline"], bool):
        raise ValueError("invalid offline flag")
    check_packages(plan["packages"])
    args = ["--no-remove", "-o", f"DPkg::Lock::Timeout={options['lock_timeout']}"]
    if not options["recommends"]:
        args.append("--no-install-recommends")
    if plan["offline"]:
        args.append("--no-download")
    return [*args, "install", "--", *map(apt_package_arg, plan["packages"])]


def render(plan: dict) -> str:
    args = apt_args(plan)
    title = plan["template"]["title"]
    header = HEADER + json.dumps(plan, separators=(",", ":"), sort_keys=True)
    if plan["format"] == "bash":
        return f"""#!/bin/bash
# {title}
{header}
set -euo pipefail
case "$#:$*" in
  0:|1:--simulate) mode=--simulate ;;
  1:--apply) mode=--assume-yes ;;
  *) echo 'usage: [--simulate|--apply]' >&2; exit 2 ;;
esac
exec apt-get "$mode" {' '.join(args)}
"""
    if plan["format"] == "powershell":
        return f"""#!/usr/bin/env pwsh
# {title}
{header}
[CmdletBinding()]
param([switch]$Apply)
$ErrorActionPreference = 'Stop'
$mode = if ($Apply) {{ '--assume-yes' }} else {{ '--simulate' }}
$packages = @({', '.join(repr(arg) for arg in args)})
& apt-get $mode @packages
exit $LASTEXITCODE
"""
    if plan["format"] != "ansible":
        raise ValueError("unknown script format")
    applying = "cx_apply | default(false) | bool and not ansible_check_mode"
    mode = "{{ '--assume-yes' if " + applying + " else '--simulate' }}"
    task = {
        "name": title,
        "ansible.builtin.command": {"argv": ["apt-get", mode, *args]},
        "check_mode": False,
        "environment": {"LC_ALL": "C"},
        "register": "cx_apt",
        "changed_when": (
            f"{applying} and cx_apt.rc == 0 and "
            "cx_apt.stdout is not search('(?m)^0 upgraded, 0 newly installed, 0 to remove')"
        ),
    }
    return f"---\n# {title}\n{header}\n" + yaml.safe_dump(
        [{"hosts": "all", "gather_facts": False, "tasks": [task]}], sort_keys=False
    )


def simulate(path: Path) -> None:
    """Recognize exactly our generated output, then simulate its plan, never its code."""
    text = path.read_text(encoding="utf-8")
    try:
        marker = text.splitlines()[2]
        plan = json.loads(marker.removeprefix(HEADER))
        fields = {"format", "packages", "template", "offline"}
        if not isinstance(plan, dict) or set(plan) != fields:
            raise ValueError
        if text != render(plan):
            raise ValueError
    except (IndexError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("invalid or edited script, regenerate it before testing") from exc
    subprocess.run(["apt-get", "--simulate", *apt_args(plan)], check=True)


def generate(args: argparse.Namespace) -> None:
    kind = args.format or FORMATS.get(args.output.suffix.lower())
    if kind and FORMATS.get(args.output.suffix.lower(), kind) != kind:
        raise ValueError("output extension conflicts with --format")
    if not kind:
        raise ValueError("use .sh, .ps1, .yml or .yaml, or specify --format")
    if args.history:
        packages = history_packages(args.history)
    else:
        packages = snapshot(CollectionStore(args.store), args.collection)["packages"]
    check_packages(packages)
    if args.index:
        packages = expand(packages, args.index)
    template = yaml.safe_load(args.template.read_text(encoding="utf-8")) if args.template else {}
    script = render({"format": kind, "packages": packages, "offline": args.offline,
                     "template": settings(template)})
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(script)
    print(f"Wrote {args.output} with {len(packages)} package(s). Default: simulate.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    build = commands.add_parser("generate", help="write a new installation script")
    build.add_argument("output", type=Path)
    source = build.add_mutually_exclusive_group(required=True)
    source.add_argument("--history", type=Path, help="APT history.log or history.log.gz")
    source.add_argument("--collection", help="CX collection name or name@constraint")
    build.add_argument("--store", type=Path, default=Path.home() / ".local/share/cx/collections")
    build.add_argument("--index", type=Path, action="append", help="local Packages[.gz]")
    build.add_argument("--format", choices=sorted(set(FORMATS.values())))
    build.add_argument("--offline", action="store_true", help="disable APT downloads")
    build.add_argument("--template", type=Path, help="YAML title, lock_timeout and recommends")
    test = commands.add_parser("test", help="simulate the plan with APT")
    test.add_argument("script", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "test":
            simulate(args.script)
        else:
            generate(args)
    except (OSError, EOFError, ValueError, yaml.YAMLError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

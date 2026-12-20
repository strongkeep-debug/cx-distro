# Generate an installation script

Use `tools/install_scripts.py` to take a package plan to another Debian or
Ubuntu host. Generation needs Python 3.10+, PyYAML and this checkout. The
Bash and PowerShell outputs only need their interpreter and APT on Linux.
Each output simulates the transaction by default.

## Try a collection

Run these commands from the repository root on a disposable test checkout.

```bash
python3 tools/collection_manager.py --store ./demo-store import collections/examples/base-development.yaml
python3 tools/install_scripts.py generate dev.sh --store ./demo-store --collection base-development
python3 tools/install_scripts.py test dev.sh
bash dev.sh
```

The last two commands each ask APT to preview installing `git` and `curl`.
The generated file ends with a single transaction like this one.

```bash
exec apt-get "$mode" --no-remove -o DPkg::Lock::Timeout=60 install -- git curl
```

The generator expands nested [collections](package-collections.md) in
dependency order. Use a quoted selector such as
`--collection 'base-development@>=1.0.0,<2.0.0'` to constrain a version.
Package pins use the collection convention `name@version`. The script translates
them to `name=version` for APT. Package configuration metadata stays in the
collection. The generator refuses to overwrite existing files.

## Replay a history file

```bash
python3 tools/install_scripts.py generate replay.ps1 --history /var/log/apt/history.log
pwsh -NoProfile -File ./replay.ps1
python3 tools/install_scripts.py generate replay.yml --history /var/log/apt/history.log.1.gz
ansible-playbook -i localhost, -c local replay.yml --check
```

Supply a single plain or gzip APT history log in chronological order. The
generator reads completed transactions, skips failed or incomplete ones and
keeps packages installed in that file, including automatic dependencies.
Upgrades and downgrades update tracked pins. Removals and purges drop a pin
without scheduling any removal on the destination. Packages already installed
before the file began are outside this history unless installed again.

Review the resulting package list. Old versions can disappear from a mirror,
and package names can reveal details of a machine. Command lines, usernames
and log paths are excluded. Start with a collection if you only want to
deploy a few applications.

## Configure an offline run

Save the following optional settings as `build.yaml`.

```yaml
title: Build tools
lock_timeout: 90
recommends: false
```

```bash
python3 tools/install_scripts.py generate setup.sh --collection base-development \
  --store ./demo-store --index Packages.gz --template build.yaml --offline
python3 tools/install_scripts.py test setup.sh
```

- Repeat `--index` to include more local Debian Packages indexes for the
  same release and target architecture. The repository's dependency optimizer
  resolves Pre-Depends, Depends, alternatives and providers. It pins the
  chosen set in the script. Missing requirements, conflicts or unavailable
  pins stop generation. The optimizer minimizes size and may choose a different
  candidate from APT. Check the preview on the destination.
- Without an index, APT selects any remaining dependencies at runtime.
  It can install additional packages such as recommended packages.
  Explicitly listed packages, including expanded dependencies, can be marked
  as manually installed. The script does not reproduce the original auto marks.
- `--offline` passes `--no-download` to APT. Stage matching package lists and
  cached archives separately. Simulation checks the proposed transaction and
  cannot guarantee that every archive is present. No output embeds archives,
  adds repositories or runs an index update.
- The title is a single line of up to 80 characters. Start with a letter or
  digit and use plain ASCII letters, numbers, spaces, dots, underscores,
  plus signs and hyphens. Lock wait is 0–3600 seconds. Set `recommends`
  to false to pass `--no-install-recommends`. Templates accept no commands.

## Review and apply

Choose a format by extension or pass `--format bash`, `--format powershell`
or `--format ansible` for a file without a recognized extension. The `test`
command rebuilds the script from its embedded plan and checks the result
before calling `apt-get --simulate`. It never evaluates the supplied script.
This is a consistency check. Only run scripts from a trusted source and
inspect the packages and preview before applying.

| Format | Preview | Apply after review |
| --- | --- | --- |
| Bash | `bash dev.sh` | `sudo bash dev.sh --apply` |
| PowerShell on Linux | `pwsh -File ./replay.ps1` | `sudo pwsh -File ./replay.ps1 -Apply` |
| Ansible | `ansible-playbook -i hosts replay.yml --check` | `ansible-playbook -i hosts replay.yml -b -e cx_apply=true` |

Ansible uses the selected inventory. Check mode always simulates. Apply
requests use `--assume-yes` and refuse removals. APT decides whether work
is needed, so repeated runs with the same package candidates converge.
Unpinned packages can change when a repository changes. APT errors propagate
to the caller. A failed transaction may need repair before retrying.

## Tests

```bash
python3 -m coverage run --branch --include='*/tools/install_scripts.py' -m unittest tests/test_install_scripts.py
python3 -m coverage report -m
```

The tests use local fixtures, a stub installer and temporary registries.
No root privileges or package downloads are required.

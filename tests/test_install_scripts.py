# SPDX-License-Identifier: BUSL-1.1
import contextlib
import gzip
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import install_scripts as scripts


HISTORY = """Start-Date: 2026-01-02  07:20:32
Commandline: apt install --option private-option
Requested-By: private-user (1000)
Install: tool:amd64 (2:1.0-1), helper:all (1, automatic), old:amd64 (1), gone (2)
End-Date: 2026-01-02  07:20:40

Start-Date: 2026-01-04  17:02:15
Remove: old:amd64 (1)
Purge: gone (2)
Upgrade: tool:amd64 (2:1.0-1, 2:1.1-2), unrelated:all (3, 4)
Downgrade: helper:all (1, 0.9~rc1)
End-Date: 2026-01-04  17:03:50

Start-Date: 2026-01-06  10:00:00
Install: skipped:amd64 (5)
Error: interrupted
End-Date: 2026-01-06  10:02:15

Start-Date: 2026-01-07  10:00:00
Remove: tool:amd64 (2:1.1-2)
"""
INDEX = """Package: tool
Version: 1
Depends: missing

Package: tool
Version: 2
Pre-Depends: core
Depends: bad | editor

Package: core
Version: 3

Package: nano
Version: 4
Provides: editor
Depends: core

Package: bad
Version: 1
Depends: nonexistent

Package: other
Version: 1
Conflicts: core
"""


class InstallScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "history.log"
        self.log.write_text(HISTORY)
        self.index = self.root / "Packages"
        self.index.write_text(INDEX)
        self.dest = self.root / "output.sh"
        self.store = self.root / "store"
        self.template = self.root / "settings.yaml"

    def cli(self, *args, ok=True):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = scripts.main(list(map(str, args)))
        self.assertEqual(code, 0 if ok else 1, output.getvalue())
        return output.getvalue()

    def test_complete_transactions_and_gzip(self):
        zipped = self.root / "history.log.gz"
        zipped.write_bytes(gzip.compress(self.log.read_bytes()))
        self.assertEqual(scripts.history_packages(zipped), ["tool:amd64@2:1.1-2", "helper:all@0.9~rc1"])
        self.cli("generate", self.dest, "--history", zipped)
        text = self.dest.read_text()
        self.assertNotIn("private", text)
        self.assertNotIn(str(self.root), text)
        self.assertIn("install -- tool:amd64=2:1.1-2 helper:all=0.9~rc1", text)
        again = self.root / "replay.sh"
        self.cli("generate", again, "--history", self.log)
        self.assertEqual(again.read_bytes(), self.dest.read_bytes())

    def test_bad_history_and_existing_file(self):
        self.cli("generate", self.log, "--history", self.log, ok=False)
        self.assertEqual(self.log.read_text(), HISTORY)
        self.cli("generate", self.root / "bad", "--history", self.log, ok=False)
        for item in ["no version", "pkg (2 | echo)", "-bad (1)", "pkg-:amd64 (1)"]:
            with self.subTest(item=item):
                self.log.write_text(f"Start-Date: now\nInstall: {item}\nEnd-Date: later\n")
                self.cli("generate", self.dest, "--history", self.log, ok=False)
        self.log.write_text("Commandline: apt install curl\n")
        self.cli("generate", self.dest, "--history", self.log, ok=False)
        self.assertFalse(self.dest.exists())

    def test_collection_and_recursive_dependencies(self):
        base = self.root / "base.yaml"
        base.write_text('collection: base\nversion: "1.0.0"\npackages: [tool@2]\n')
        child = self.root / "app.yaml"
        child.write_text('collection: app\nversion: "1.0.1"\npackages: [core]\ndependencies: [base]\n')
        store = scripts.CollectionStore(self.store)
        store.import_file(child)
        args = ("generate", self.dest, "--collection", "app", "--store", self.store)
        self.cli(*args, ok=False)
        store.import_file(base)
        self.cli(*args, "--index", self.index)
        self.assertIn("install -- core=3 nano=4 tool=2", self.dest.read_text())

    def test_virtual_provider_and_conflict(self):
        self.assertEqual(scripts.expand(["editor"], [self.index]), ["core@3", "nano@4"])
        for bad in (["tool@1"], ["core@4"], ["tool@2", "other"], ["tool", "tool@2"],
                    ["core:amd64", "core:i386"], ["nano:arm64", "tool:amd64"], ["absent"]):
            with self.subTest(packages=bad), self.assertRaises(ValueError):
                scripts.expand(bad, [self.index])

    def test_template_offline_and_simulation(self):
        self.template.write_text("title: Dev kit\nlock_timeout: 15\nrecommends: false\n")
        with patch.object(subprocess, "run") as run:
            self.cli("generate", self.dest, "--history", self.log, "--offline",
                     "--template", self.template)
            run.assert_not_called()
            self.assertIn("# Dev kit", self.dest.read_text())
            self.cli("test", self.dest)
            run.assert_called_once_with([
                "apt-get", "--simulate", "--no-remove", "-o", "DPkg::Lock::Timeout=15",
                "--no-install-recommends", "--no-download", "install", "--",
                "tool:amd64=2:1.1-2", "helper:all=0.9~rc1",
            ], check=True)
            run.side_effect = subprocess.CalledProcessError(100, "apt-get")
            self.cli("test", self.dest, ok=False)

    def test_templates_are_data(self):
        for raw in ("[]", "title: $(date)", "title: |-\n  hi\n  bad",
                    "recommends: 1", "lock_timeout: -1", "lock_timeout: true", "exec: echo"):
            self.template.write_text(raw)
            self.cli("generate", self.dest, "--history", self.log, "--template",
                     self.template, ok=False)
        self.assertFalse(self.dest.exists())

    def test_test_does_not_execute_an_edited_file(self):
        self.cli("generate", self.dest, "--history", self.log)
        source = self.dest.read_text()
        with patch.object(subprocess, "run") as run:
            for edit in ("echo plain", source + "echo added", source.replace("helper", "--help"),
                         source.replace("false", "0"), source.replace("bash", "bad"),
                         source.replace('"packages"', '"unknown"'), source.replace("60", "-1")):
                self.dest.write_text(edit)
                self.cli("test", self.dest, ok=False)
            run.assert_not_called()

    def test_ansible_has_a_single_simulated_transaction_by_default(self):
        self.dest = self.root / "install"
        self.cli("generate", self.dest, "--history", self.log, "--format", "ansible", "--offline")
        task = yaml.safe_load(self.dest.read_text())[0]["tasks"][0]
        argv = task["ansible.builtin.command"]["argv"]
        self.assertEqual(argv[0], "apt-get")
        self.assertIn("cx_apply | default(false)", argv[1])
        self.assertIn("not ansible_check_mode", argv[1])
        self.assertIn("--no-download", argv)
        self.assertIn("--no-remove", argv)
        self.assertFalse(task["check_mode"])
        with patch.object(subprocess, "run") as run:
            self.cli("test", self.dest)
            self.assertEqual(run.call_args.args[0][2:], argv[2:])

    def test_malformed_inputs_leave_no_output(self):
        self.cli("generate", self.dest, "--history", self.log, "--format", "ansible", ok=False)
        for entry in ("Upgrade: toolkit (1)", "Install: newer (2, unknown)"):
            self.log.write_text(f"Start-Date: now\n{entry}\nEnd-Date: later\n")
            self.cli("generate", self.dest, "--history", self.log, ok=False)
        zipped = self.root / "truncated.log.gz"
        zipped.write_bytes(gzip.compress(HISTORY.encode())[:-6])
        self.cli("generate", self.dest, "--history", zipped, ok=False)
        self.assertFalse(self.dest.exists())

    def test_reject_alternate_provider_shadowing_explicit_root(self):
        self.index.write_text("Package: alias\nVersion: 1\nProvides: editor\n\n"
                              "Package: editor\nVersion: 2\n")
        with self.assertRaisesRegex(ValueError, "shadowed"):
            scripts.expand(["alias", "editor@2"], [self.index])

    def test_pinned_provider_cannot_be_reintroduced_by_dependency(self):
        self.index.write_text("Package: impl\nVersion: 1\nProvides: service\n\n"
                              "Package: impl\nVersion: 2\n\n"
                              "Package: app\nVersion: 1\nDepends: service\n")
        with self.assertRaisesRegex(ValueError, "service"):
            scripts.expand(["app", "impl@2"], [self.index])

    def test_powershell_uses_explicit_arguments(self):
        destination = self.root / "plan.ps1"
        self.cli("generate", destination, "--history", self.log)
        script = destination.read_text()
        self.assertIn("[switch]$Apply", script)
        self.assertIn("else { '--simulate' }", script)
        self.assertIn("exit $LASTEXITCODE", script)
        with patch.object(subprocess, "run") as run:
            self.cli("test", destination)
            self.assertEqual(run.call_args.args[0][1], "--simulate")

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires Bash")
    def test_bash_preview_apply_replay_and_error_propagation(self):
        self.cli("generate", self.dest, "--history", self.log)
        fake = self.root / "apt-get"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit "$FAKE_RESULT"\n')
        fake.chmod(0o700)

        def run(*args, code=0):
            return subprocess.run([shutil.which("bash"), str(self.dest), *args], text=True,
                                  env={"PATH": str(self.root), "FAKE_RESULT": str(code)},
                                  capture_output=True, check=False)

        preview = run()
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertTrue(preview.stdout.startswith("--simulate\n"))
        self.assertEqual(preview.stdout, run("--simulate").stdout)
        applied = run("--apply")
        self.assertEqual(applied.stdout, preview.stdout.replace("--simulate", "--assume-yes"))
        self.assertEqual(applied.stdout, run("--apply").stdout)
        self.assertEqual(run("--apply", code=100).returncode, 100)
        for args in [("--apply", "--apply"), ("--remove",), ("--apply now",)]:
            self.assertEqual(run(*args).returncode, 2)


if __name__ == "__main__":
    unittest.main()

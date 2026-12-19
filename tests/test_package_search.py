# SPDX-License-Identifier: BUSL-1.1
import contextlib
import gzip
import io
import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "apt/scripts/package-search.py"
main = runpy.run_path(str(SCRIPT))["main"]

INDEX = """Source: suite
Section: contrib/web

Package: caddy
Description: Web server with automatic HTTPS
 This long description should not appear in results.

Package: nginx-doc
Description: nginx documentation

Package: nginx
Description: HTTP server
Provides: httpd (= 2),
 www-daemon

Package: apache2
Section: web
Description-en: Apache HTTP server

Package: g++
Section: devel
Description: GNU C++ compiler

Package: postgis
Section: misc
Description: Extension for PostgreSQL

Package: postgresql
Section: database
Description: SQL database

Package: nginx
Section: web
Description: older duplicate

Package: invalid name

Package: image-tools
Section: graphics
Description: Rotate and crop photos"""


class PackageSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "Packages"
        self.index.write_text(INDEX)
        self.log = self.index.with_name("recent")

    def cli(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(list(map(str, args)))
        self.assertEqual(status, expected, out.getvalue() + err.getvalue())
        return out.getvalue(), err.getvalue()

    def query(self, *args, expected=0):
        out, err = self.cli("--index", self.index, "--json", *args, expected=expected)
        self.assertFalse(err)
        data = json.loads(out)
        return data["suggestion"], [row["name"] for row in data["results"]]

    def test_checkout_and_virtual_providers(self):
        out, _ = self.cli("cx-gpu-backend")
        self.assertIn("1. cx-gpu-amd (admin)", out)
        self.assertIn("2. cx-gpu-nvidia (admin)", out)
        self.assertNotIn("Did you mean", out)
        self.assertIn("1. cx-llm (admin)", self.cli("local AI")[0])

    def test_task_aliases_and_typo(self):
        for task in ["Web server", "I want to install a web server!", "host my website",
                     "Please find an HTTP server"]:
            self.assertEqual(self.query(task), (None, ["nginx", "apache2", "caddy"]))
        self.assertEqual(self.query("web sever")[0], "nginx")
        self.assertEqual(self.query("ngnix"), ("nginx", ["nginx", "nginx-doc"]))
        self.assertEqual(self.query("postgress"), ("postgresql", ["postgresql", "postgis"]))
        self.assertEqual(self.query("db"), (None, ["postgresql"]))
        self.assertIn("Did you mean: postgresql?", self.cli("--index", self.index, "postgress")[0])

    def test_match_order_section_and_limit(self):
        self.assertEqual(self.query("nginx"), (None, ["nginx", "nginx-doc"]))
        self.assertEqual(self.query("ginx", "--limit", 1)[1], ["nginx"])
        self.assertEqual(self.query("G++"), (None, ["g++"]))
        self.assertEqual(self.query("crop photos")[1], ["image-tools"])
        self.assertEqual(self.query("postgres", "--category", "Misc")[1], ["postgis"])
        self.assertEqual(self.query("web server", "--category", "devel", expected=1), (None, []))

    def test_folded_fields_duplicates_and_missing_final_newline(self):
        out, _ = self.cli("--index", self.index, "--category", "WEB", "www-daemon", "--json")
        self.assertEqual(json.loads(out)["results"], [
            {"name": "nginx", "section": "web", "summary": "HTTP server",
             "provides": ["httpd", "www-daemon"]}])
        self.assertIn("Apache HTTP server", self.cli("--index", self.index, "apache2")[0])
        self.assertNotIn("long description", self.cli("--index", self.index, "caddy")[0])
        self.assertEqual(self.query("invalid name", expected=1)[1], [])
        self.assertEqual(self.query("image-tools")[1], ["image-tools"])
        self.assertEqual(self.query("gin"), (None, ["nginx", "nginx-doc"]))

    def test_mixed_indexes_and_stable_tie_breaking(self):
        path = self.index.with_suffix(".gz")
        path.write_bytes(gzip.compress(b"Package: test-z\nProvides: httpd\n\n"
                                       b"Package: test-a\nProvides: httpd, editor\n"))
        self.assertEqual(self.query("--index", path, "httpd"),
                         (None, ["nginx", "test-a", "test-z"]))
        self.assertEqual(self.query("--index", path, "text editor"), (None, ["test-a"]))
        path.write_bytes(b"not gzip")
        self.assertIn("Search failed", self.cli("--index", path, "test", expected=2)[1])

    @patch("subprocess.Popen")
    def test_local_apt_and_failed_dump(self, popen):
        process = popen.return_value.__enter__.return_value
        process.returncode = 0
        process.stdout = io.StringIO(INDEX)
        self.assertIn("1. nginx", self.cli("--apt", "web server")[0])
        self.assertEqual(popen.call_args.args[0], ["apt-cache", "dumpavail"])
        process.returncode = 1
        process.stdout = io.StringIO(INDEX)
        out, err = self.cli("--apt", "nginx", "--json", expected=2)
        self.assertFalse(out)
        self.assertIn("dumpavail failed", err)

    def test_opt_in_history(self):
        self.query("nginx")
        self.assertFalse(self.log.exists())
        for task in ["nginx", "web\n server", "postgres"]:
            self.query(task, "--history", self.log)
        out, _ = self.cli("--history", self.log, "--limit", 2, "--json")
        self.assertEqual(json.loads(out), ["postgres", "web server"])
        self.assertTrue(self.cli("--history", self.log)[0].endswith("nginx\n"))
        if os.name == "posix":
            self.assertEqual(self.log.stat().st_mode & 0o077, 0)

    def test_history_cannot_overwrite_input_or_unrelated_files(self):
        self.log.write_text("user data")
        for path in [self.log, self.index, self.index.parent]:
            self.cli("--index", self.index, "--history", path, "nginx", expected=2)
        self.assertEqual(self.index.read_text(), INDEX)
        self.assertEqual(self.log.read_text(), "user data")

    @unittest.skipUnless(os.name == "posix", "POSIX links")
    def test_history_refuses_links(self):
        alias = self.log.with_suffix(".link")
        alias.symlink_to(self.log)
        self.cli("cx-core", "--history", alias, expected=2)
        self.assertFalse(self.log.exists())
        self.log.touch()
        os.link(self.log, self.log.with_suffix(".hard"))
        self.cli("cx-core", "--history", self.log, expected=2)
        self.assertFalse(self.log.read_bytes())

    @patch("http.client.HTTPConnection")
    def test_model_only_suggests_available_names(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value
        response.status = 200
        names = ["invented", "bad;command", None, "image-tools", "nginx"]
        response.read.return_value = json.dumps({"response": json.dumps({"packages": names})})
        self.assertEqual(self.query("--model", "local", "retouch a portrait",
                                    "--category", "graphics")[1], ["image-tools"])
        connection.assert_called_once_with("127.0.0.1", 11434, timeout=60)
        method, url, body, _ = conn.request.call_args.args
        self.assertEqual((method, url), ("POST", "/api/generate"))
        self.assertIn("retouch a portrait", json.loads(body)["prompt"])
        conn.close.assert_called_once()
        self.assertEqual(self.query("--model", "local", "nginx")[1][0], "nginx")

    @patch("http.client.HTTPConnection")
    def test_missing_or_invalid_model_still_searches(self, connection):
        conn = connection.return_value
        response = conn.getresponse.return_value
        for code, body in [(404, ""), (200, b"invalid"), (200, "{}"),
                           (200, '{"response":"{\\"packages\\":false}"}')]:
            response.status = code
            response.read.return_value = body
            out, err = self.cli("--model", "no-model", "--index", self.index, "--json", "nginx")
            self.assertEqual(json.loads(out)["results"][0]["name"], "nginx")
            self.assertIn("Model unavailable", err)
        conn.request.side_effect = TimeoutError()
        self.assertIn("1. nginx", self.cli("--model", "slow", "--index", self.index, "nginx")[0])

    def test_missing_sources_invalid_options_and_no_hits(self):
        for query in ["unknownzzzzz", "..."]:
            self.assertIn("No matching packages.", self.cli(query, expected=1)[0])
        with patch.dict(main.__globals__, ROOT=self.index.parent):
            self.cli("cx-core", expected=2)
        for args in [[], ["cx-core", "--limit", "0"], ["cx-core", "--index", "foo", "--apt"]]:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

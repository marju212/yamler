import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from yamler.gitlab import GitLab
from yamler.pipeline import Pipeline
from yamler.source import Source

ROOT = Path(__file__).resolve().parents[1]


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.entry = self.repo / ".gitlab-ci.yml"
        self.base = self.repo / "base.yml"
        self.entry.write_text("include: base.yml\nverify:\n  extends: .base\n")
        self.base.write_text(".base:\n  script: echo ok\n")

    def cli(self, *args):
        proc = subprocess.run([ROOT / "bin/yamler", "--json", *args], cwd=self.repo,
                              env=dict(os.environ, YAMLER_PYTHON=sys.executable), capture_output=True)
        data = json.loads(proc.stdout)
        self.assertEqual(data["exit_code"], proc.returncode)
        return data

    def test_inherited_source(self):
        self.assertEqual(0, self.cli()["exit_code"])
        self.base.write_text(".base:\n  script: echo ok\n  scritp: broken\n")
        issues = self.cli()["diagnostics"]
        self.assertTrue(any(i["filename"] == "base.yml" and i["line"] == 3 for i in issues))

    def test_cycle_and_missing(self):
        self.base.write_text("include: .gitlab-ci.yml\n")
        self.assertEqual("include-cycle", self.cli()["diagnostics"][0]["code"])
        self.base.unlink()
        self.assertEqual("read", self.cli()["diagnostics"][0]["code"])

    def test_inputs_and_glob(self):
        self.entry.write_text("include:\n  - local: '/**/base.yml'\n    inputs: {name: example}\n")
        self.base.write_text("spec:\n  inputs:\n    name:\n---\n'$[[ inputs.name ]]':\n  script: echo OK\n")
        self.assertEqual(0, self.cli()["exit_code"])

    def test_server_context(self):
        self.entry.write_text("include: {template: Jobs/Example.gitlab-ci.yml}\n")
        self.assertEqual(2, self.cli()["exit_code"])
        p = Pipeline(Source(self.repo))
        p.check(".gitlab-ci.yml")
        server = GitLab("https://example.test", "group/project")
        reply = {"valid": True, "errors": [], "warnings": [], "jobs": [{"name": "test"}]}
        with patch.object(server, "request", side_effect=[{"version": "19.5.1-ee"}, reply]) as req:
            self.assertEqual(server.simulation(p, ".gitlab-ci.yml", "main"), 1)
            self.assertEqual(req.call_args.args[1]["content"], self.entry.read_text())
            self.assertTrue(req.call_args.args[1]["dry_run"])
        self.assertFalse(p.issues)

    def test_hook_reads_pushed_tree(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self.repo).decode().strip()
        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=test", "-c", "user.email=a@b", "commit", "-qm", "pipeline")
        sha = git("rev-parse", "HEAD")
        self.base.write_text("broken: [")
        self.assertEqual(1, self.cli()["exit_code"])
        proc = subprocess.run([ROOT / "hooks/pre-push"], cwd=self.repo, capture_output=True,
                              input=f"refs/heads/main {sha} refs/heads/main {'0'*40}\n", text=True,
                              env=dict(os.environ, YAMLER_BIN=str(ROOT / "bin/yamler"), YAMLER_PYTHON=sys.executable))
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)

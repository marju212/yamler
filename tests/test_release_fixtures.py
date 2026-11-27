"""Exercise complete YAML projects through the same executable as the pre-push hook."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "release"


class ReleaseFixtureTests(unittest.TestCase):
    def check(self, entry="pipeline.yml", root=FIXTURE, status=1):
        proc = subprocess.run(
            [ROOT / "bin/yamler", "--json", "--strict", "--root", root, entry],
            text=True, capture_output=True, timeout=30,
            env=dict(os.environ, YAMLER_PYTHON=sys.executable),
        )
        self.assertEqual(proc.returncode, status, proc.stderr + proc.stdout)
        result = json.loads(proc.stdout)
        self.assertEqual(result["exit_code"], status)
        return result

    def test_valid_release(self):
        result = self.check(status=0)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(set(result["files"]), {
            "pipeline.yml", "ci/common.yml", "ci/commands.yml", "ci/package.yml", "ci/jobs/verify.yml",
        })

    def assert_errors(self, result, filename, expected):
        errors = {(i["line"], i["column"], i["code"]) for i in result["diagnostics"]
                  if i["severity"] == "error" and i["filename"] == filename}
        self.assertTrue(expected <= errors, (expected - errors, result["diagnostics"]))

    def test_invalid_release_files(self):
        cases = {
            "anchors.yml": {(6, 5, "yaml-duplicate-key")},
            "cycle.yml": {(3, 5, "include-cycle")},
            "graph.yml": {(5, 7, "job-order"), (6, 7, "job-missing"),
                          (8, 7, "rules-if"), (11, 5, "on-stop")},
            "inheritance.yml": {(4, 3, "extends-cycle"), (9, 3, "reference-missing")},
            "input.yml": {(6, 7, "input")},
            "schema.yml": {(6, 5, "schema"), (7, 3, "schema"), (9, 5, "schema")},
        }
        self.assertEqual(set(cases), {p.name for p in (FIXTURE / "invalid").glob("*.yml")})
        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                entry = "invalid/" + filename
                result = self.check(entry)
                self.assert_errors(result, entry, expected)
                if filename == "graph.yml":
                    self.assertTrue(any(i["code"] == "needs-cycle" and i["severity"] == "error"
                                        for i in result["diagnostics"]))

    def test_single_faults_in_included_files(self):
        # Each change starts from the passing release; shared setup cannot mask a failure.
        cases = [
            ("ci/common.yml", "  cache:", "  caches:", 8, 3, "schema"),
            ("ci/common.yml", "    <<: *settings", "    <<: *absent", 14, 9, "yaml-syntax"),
            ("ci/common.yml", "include: ci/commands.yml", "include: ci/missing.yml", 1, 1, "read"),
            ("ci/common.yml", "before_script: !reference [.commands, setup]",
             "before_script: !reference [.commands, absent]", 5, 3, "reference-missing"),
            ("ci/jobs/verify.yml", "  extends: .test-runner", "  extends: .absent", 2, 3, "extends-missing"),
            ("ci/jobs/verify.yml", "  stage: test", "  stage: staging", 3, 3, "stage-missing"),
            ("ci/jobs/verify.yml", "      artifacts: true", "\tartifacts: true", 6, 1, "yaml-syntax"),
            ("ci/jobs/verify.yml", "    - when: manual", "    - when: delayed", 9, 7, "delay-missing"),
            ("ci/jobs/verify.yml", "  needs:", "  needs: [package-release}", 4, 26, "yaml-syntax"),
            ("ci/package.yml", "  artifacts:", "  artifact:", 13, 3, "schema"),
            ("ci/package.yml", "$[[ inputs.workers ]]", "$[[ inputs.missing ]]", 12, 3, "input"),
            ("pipeline.yml", "      flavor: release", "      flavor: nightly", 5, 7, "input"),
            ("pipeline.yml", "      workers: 2", "      extra: 2", 6, 7, "input"),
            ("pipeline.yml", "optional: true", "optional: false", 19, 7, "job-missing"),
        ]
        for filename, original, replacement, line, column, code in cases:
            with self.subTest(file=filename, change=replacement), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                shutil.copytree(FIXTURE, root, dirs_exist_ok=True)
                source = root / filename
                content = source.read_text()
                self.assertEqual(content.count(original), 1)
                source.write_text(content.replace(original, replacement))
                self.assert_errors(self.check(root=root), filename, {(line, column, code)})

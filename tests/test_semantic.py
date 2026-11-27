import unittest

from yamler.parser import Reference
from yamler.semantic import analyze


class PipelineTest(unittest.TestCase):
    def test_dag_stages_and_optional_needs(self):
        jobs = {"a": {"script": "ok", "needs": [{"job": "gone", "optional": True}]},
                "b": {"script": "ok", "needs": ["a"]}}
        self.assertFalse(analyze(jobs)[2])
        jobs["a"]["needs"] = ["b"]
        self.assertIn("needs-cycle", {issue.code for issue in analyze(jobs)[2]})
        jobs["a"]["stage"] = "deploy"
        self.assertIn("job-order", {issue.code for issue in analyze(jobs)[2]})

    def test_reference_and_extends_origins(self):
        data = {".src": {"script": ["ok"]}, ".base": {"script": Reference((".src", "script"))},
                "job": {"extends": ".base"}}
        expanded, origins, issues = analyze(data)
        self.assertFalse(issues)
        self.assertEqual(["ok"], expanded["job"]["script"])
        self.assertEqual((".src", "script", 0), origins[("job", "script", 0)])

    def test_undefined_stage(self):
        issues = analyze({"build": {"stage": "missing", "script": "ok"}})[2]
        self.assertIn((("build", "stage"), "stage-missing"), [(i.path, i.code) for i in issues])

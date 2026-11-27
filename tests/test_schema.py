import hashlib
import unittest

from yamler.parser import Reference
from yamler.schema import SCHEMA, validate


class GitLabSchemaTest(unittest.TestCase):
    def test_release_schema_checksum(self):
        self.assertEqual(hashlib.sha256(SCHEMA.read_bytes()).hexdigest(),
                         "98e54051f78236ae22281857ff38c7fc634b88b5008d1326a8d1a5b0b22d8da5")

    def test_positive_partial_root_and_arbitrary_hidden_anchor(self):
        self.assertEqual(list(validate({
            ".shared": {"list": ["one", "two"]},
            "default": {"image": "python:3.9"},
            "pages": {"script": "make docs", "pages": {"publish": "build"}},
            "include": [{"project": "platform/ci", "file": ["/common.yml"]}],
            "spec": {"inputs": {"parallelism": {"type": "number", "default": 3}}},
        })), [])

    def test_unknown_property_reports_its_own_path(self):
        config = {"job": {"artifacts": {"paths": ["out"], "expire_at": "2 days"}, "scrip": "make"}}
        self.assertEqual({p for p, _ in validate(config)}, {("job", "artifacts", "expire_at"), ("job", "scrip")})

    def test_discriminated_include_reports_missing_file(self):
        errors = list(validate({"include": [{"project": "group/repo"}]}))
        self.assertEqual([p for p, _ in errors], [("include", 0)])
        self.assertIn("'file'", errors[0][1])

    def test_required_conditional_type_and_bounds(self):
        cases = [
            ({"job": {"when": "delayed"}}, ("job",), "'start_in'"),
            ({"spec": {"inputs": {"n": {"type": "number", "default": True}}}},
             ("spec", "inputs", "n", "default"), "number"),
            ({"job": {"parallel": 201}}, ("job", "parallel"), "200"),
            ({"job": {"artifacts": {"access": "all", "public": True}}}, ("job", "artifacts", "public"), "public"),
        ]
        for config, path, text in cases:
            with self.subTest(config=config):
                self.assertTrue(any(p == path and text in message for p, message in validate(config)))

    def test_unique_items_points_to_duplicate(self):
        self.assertEqual([p for p, _ in validate({"stages": ["build", "test", "build"]})], [("stages", 2)])

    def test_reference_from_external_configuration(self):
        config = {
            "job": {
                "when": Reference((".external", "when")),
                "start_in": "5 minutes",
                "script": Reference((".external", "script")),
                "bad_key": "wrong",
            }
        }
        self.assertEqual([p for p, _ in validate(config)], [("job", "bad_key")])

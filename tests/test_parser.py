import unittest

from yamler.parser import Reference, parse_yaml


class PipelineYamlTests(unittest.TestCase):
    def parse(self, source):
        documents, issues = parse_yaml(source, "pipeline.yml")
        self.assertEqual(issues, [])
        return documents

    def test_gitlab_documents_and_reference(self):
        header, config = self.parse(
            "spec:\n  inputs:\n    name:\n---\n"
            "job:\n  script: !reference [.base, script]\n"
        )
        self.assertIsNone(header.data["spec"]["inputs"]["name"])
        self.assertEqual(config.data["job"]["script"], Reference((".base", "script")))
        self.assertEqual(config.marks[("job", "script")], (6, 3))

    def test_merge_precedence_and_source_locations(self):
        config, = self.parse(
            ".a: &a\n  script: a\n  stage: build\n.b: &b\n  script: b\n"
            "job:\n  <<: [*a, *b]\n  stage: test\n"
        )
        self.assertEqual(config.data["job"], {"script": "a", "stage": "test"})
        self.assertEqual(config.marks[("job", "script")], (2, 3))
        self.assertEqual(config.marks[("job", "stage")], (8, 3))

    def test_psych_merge_order_and_anchor_redefinition(self):
        config, = self.parse(
            ".a: &base {script: a}\nfirst: *base\n.b: &base {script: b}\n"
            "second: {script: local, <<: *base}\n"
        )
        self.assertEqual(config.data["first"]["script"], "a")
        self.assertEqual(config.data["second"]["script"], "b")
        self.assertEqual(config.marks[("second", "script")], (3, 12))

    def test_sequence_alias_keeps_source(self):
        config, = self.parse(
            ".template: &command echo hi\njob:\n  script:\n    - *command\n"
        )
        self.assertEqual(config.marks[("job", "script", 0)], (4, 7))
        self.assertEqual(config.data["job"]["script"], ["echo hi"])

    def test_block_scalars_and_legal_tab_in_body(self):
        config, = self.parse("job:\n  script: |\n    echo foo\n    \tmake\n      echo bar\n")
        self.assertTrue(config.data["job"]["script"].endswith("\tmake\n  echo bar\n"))

    def test_quotes_and_implicit_typing(self):
        config, = self.parse('a: "yes"\nb: yes\nc: 012\nd: "012"\ne: null\n')
        self.assertEqual(config.data, {"a": "yes", "b": True, "c": 10, "d": "012", "e": None})

    def test_multiline_flow_and_block_styles(self):
        config, = self.parse(
            'job:\n'
            '  needs: [build, # keep order\n    {job: report, optional: true}]\n'
            '  script:\n'
            '  - >-\n'
            '    make\n'
            '    test\n\n'
            '    finish\n'
            '  - |2+\n'
            '    line one\n'
            '      extra indent\n\n'
        )
        self.assertEqual(config.data["job"]["script"], ["make test\nfinish", "line one\n  extra indent\n\n"])
        self.assertEqual(config.data["job"]["needs"], ["build", {"job": "report", "optional": True}])
        self.assertEqual(config.marks[("job", "needs", 1, "optional")], (3, 19))

    def test_plain_and_quoted_values(self):
        config, = self.parse(
            'variables:\n'
            '  URL: https://example.test:8080/path#fragment  # inline comment\n'
            '  LABEL: build\n    and test\n'
            '  MODE: !!str yes\n'
            '  EXPLICIT: !!int "12"\n'
            '  SYMBOL: "\\u2603"\n'
            "  TITLE: 'it''s ready'\n"
        )
        self.assertEqual(config.data["variables"], {
            "URL": "https://example.test:8080/path#fragment", "LABEL": "build and test",
            "MODE": "yes", "EXPLICIT": 12, "SYMBOL": "☃", "TITLE": "it's ready",
        })

    def test_malformed_collections_and_document_scope(self):
        for source in ('a: [x, {b: 1]\n', 'a: "bad"extra\n', 'a: {b: "x"#comment\n}',
                       'a: foo # comment\n  extra\n', 'a: |--\n  value\n'):
            with self.subTest(source=source):
                docs, issues = parse_yaml(source, "invalid.yml")
                self.assertFalse(docs)
                self.assertEqual(issues[-1].code, "yaml-syntax")
        docs, issues = parse_yaml("commands: &cmd make\n---\njob: *cmd\n", "stream.yml")
        self.assertEqual(len(docs), 1)
        self.assertEqual((issues[-1].line, issues[-1].column), (3, 6))

    def test_integer_variable_name(self):
        config, = self.parse('variables:\n  123456: "literal value"\n')
        self.assertEqual(config.data["variables"], {"123456": "literal value"})

    def test_duplicate_key(self):
        _, issues = parse_yaml("job:\n  when: manual\n  when: always\n", "pipeline.yml")
        self.assertEqual([(i.code, i.line, i.column) for i in issues], [("yaml-duplicate-key", 3, 3)])

    def test_duplicate_warning_for_source_emitted_once_across_aliases(self):
        _, issues = parse_yaml(".a: &a {a: b, a: c}\njob: *a\n", "pipeline.yml")
        self.assertEqual(len(issues), 1)

    def test_indentation_style_vs_syntax(self):
        _, issues = parse_yaml("job:\n   script: echo 1\n", "pipeline.yml")
        self.assertEqual([(i.code, i.severity, i.line) for i in issues], [("yaml-indent", "warning", 2)])
        _, issues = parse_yaml("job:\n\tscript: echo 1\n", "pipeline.yml")
        self.assertEqual([(i.severity, i.line, i.column) for i in issues], [("error", 2, 1)])

    def test_invalid_tag_cycle_or_character(self):
        for value in ("*undefined", "&a [*a]", "&a {<<: *a}", "!!python/tuple [a]",
                      "!reference script", "!!int nope", "!!float abc", "\x00",
                      r'"\UFFFFFFFF"'):
            with self.subTest(value=value):
                documents, issues = parse_yaml("job: " + value, "test.yml")
                self.assertEqual(documents, [])
                self.assertEqual(issues[-1].severity, "error")

    def test_syntax_error_keeps_location_even_in_next_document(self):
        documents, issues = parse_yaml("x: y\n---\nb: [q\n", "test.yml")
        self.assertEqual(issues[-1].line, 4)
        self.assertEqual(issues[-1].filename, "test.yml")
        self.assertEqual(documents[0].data, {"x": "y"})


if __name__ == "__main__":
    unittest.main()

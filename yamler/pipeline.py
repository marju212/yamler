"""Resolve includes in GitLab precedence order while retaining source locations."""
import json
import re
from dataclasses import dataclass, field

from .parser import ParseIssue, parse_yaml
from .rules import expression_error
from .schema import validate
from .source import relative_name


@dataclass
class Config:
    data: dict = field(default_factory=dict)
    marks: dict = field(default_factory=dict)

    def merge(self, incoming):
        def overlay(old, new, path):
            if isinstance(old, dict) and isinstance(new, dict):
                for key, value in new.items():
                    old[key] = overlay(old.get(key), value, path + (key,))
                return old
            return new

        # Incoming locations override matching paths just like incoming values.
        self.data = overlay(self.data, incoming.data, ())
        self.marks.update(incoming.marks)

    def location(self, path):
        while path and path not in self.marks:
            path = path[:-1]
        return self.marks.get(path, ("", 1, 1))


_INPUT = re.compile(r"\$\[\[\s*inputs\.([\w-]+)\s*\]\]")


def interpolate(value, inputs):
    def replace(match):
        item = inputs[match.group(1)]
        return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)

    if isinstance(value, str) and "$[[" in value:
        match = _INPUT.fullmatch(value)
        if match:
            return inputs[match.group(1)]
        result = _INPUT.sub(replace, value)
        if "$[[" in result:
            raise NotImplementedError
        return result
    return value


class Pipeline:
    def __init__(self, source):
        self.source = source
        self.issues = []
        self.count = 0
        self.root_text = None
        self.files = set()
        self.local_context = False
        self.dynamic_local = False

    def issue(self, loc, code, message, severity="error"):
        self.issues.append(ParseIssue(*loc, severity, code, message))

    def deferred(self, loc, message):
        self.issue(loc, "gitlab-context", message + " Run with --gitlab.", "incomplete")

    def schema(self, cfg, data):
        for path, message in validate(data):
            self.issue(cfg.location(path), "schema", self.describe(path, message))

    @staticmethod
    def describe(path, message):
        return f"{'.'.join(map(str, path))} — {message}" if path else message

    def read(self, name, parents=(), at=None, supplied=None):
        result = Config()
        at = at or (name, 1, 1)
        if name in parents:
            self.issue(at, "include-cycle", "Cyclic include: " + " → ".join((*parents, name)))
            return result
        if parents:
            self.count += 1
            if self.count > 150:
                if self.count == 151:
                    self.issue(at, "include-limit", "More than 150 included files.")
                return result
        try:
            text = self.source.read(name)
        except (OSError, ValueError) as error:
            self.issue(at, "read", f"{name} — {error}")
            return result
        if not parents:
            self.root_text = text
        self.files.add(name)
        docs, issues = parse_yaml(text, name)
        self.issues.extend(issues)
        if any(i.severity == "error" for i in issues):
            return result
        configs = [Config(doc.data, {k: (name, *v) for k, v in doc.marks.items()})
                   for doc in docs if doc.data is not None]
        if not configs:
            self.issue((name, 1, 1), "empty", "The YAML file is empty.")
            return result

        cfg = configs[0]
        if any(not isinstance(c.data, dict) for c in configs):
            self.issue(next(c for c in configs if not isinstance(c.data, dict)).location(()),
                       "config-type", "The pipeline file must contain a mapping.")
            return result
        if len(configs) > 2 or (len(configs) == 2 and set(cfg.data) != {"spec"}):
            self.issue(configs[-1].location(()), "header", "Only one spec header may precede the pipeline document.")
            return result
        spec = cfg.data.get("spec")
        if "spec" in cfg.data:
            if set(cfg.data) != {"spec"}:
                self.issue(cfg.location(("spec",)), "header", "Separate spec from the pipeline content with ---.")
                return result
            self.schema(cfg, cfg.data)
            if not isinstance(spec, dict):
                return result
            if "include" in spec:
                self.local_context = True
                self.dynamic_local = True
                self.deferred(cfg.location(("spec", "include")), "External input definitions require GitLab.")
                return result
            body = configs[1] if len(configs) == 2 else Config({}, cfg.marks)
        else:
            body = cfg

        values = self.input_values(cfg, spec or {}, supplied or Config(), at, bool(parents))
        if values is None:
            return result
        try:
            body = self.expand(body, values)
        except KeyError as error:
            self.issue(body.location(self.expression_path), "input", f"Unknown input {error.args[0]!r}.")
            return result
        except NotImplementedError:
            self.local_context = True
            self.dynamic_local = True
            self.deferred(body.location(self.expression_path), "The expression must be evaluated by GitLab.")
            return result
        if "include" in body.data:
            entries = body.data.pop("include")
            self.includes(result, body, entries, (*parents, name))
        result.merge(body)
        return result

    def input_values(self, cfg, spec, supplied, at, included):
        definitions = spec.get("inputs", {})
        if not isinstance(definitions, dict) or not isinstance(supplied.data, dict):
            return None
        for key in supplied.data.keys() - definitions.keys():
            self.issue(supplied.location((key,)), "input", f"The template does not declare input {key!r}.")
        values = {}
        for key, rule in definitions.items():
            loc = cfg.location(("spec", "inputs", key))
            if rule is None:
                rule = {}
            if not isinstance(rule, dict):
                return None
            if "rules" in rule or "regex" in rule:
                self.local_context = True
                self.dynamic_local = True
                self.deferred(loc, f"GitLab must check the conditions for input {key!r}.")
                return None
            if key not in supplied.data and "default" not in rule:
                if included:
                    self.issue(at, "input", f"Required input {key!r} is missing.")
                else:
                    self.deferred(loc, f"Required pipeline input {key!r} has no default value.")
                return None
            value = supplied.data.get(key, rule.get("default"))
            value_loc = (supplied.location((key,)) if key in supplied.data
                         else cfg.location(("spec", "inputs", key, "default")))
            types = {"string": (str,), "array": (list,), "boolean": (bool,), "number": (int, float)}
            kind = rule.get("type", "string")
            if not isinstance(kind, str) or type(value) not in types.get(kind, ()):
                self.issue(value_loc, "input", f"Input {key!r} requires type {kind!r}.")
                return None
            if isinstance(rule.get("options"), list) and value not in rule["options"]:
                self.issue(value_loc, "input", f"Value not allowed for input {key!r}.")
                return None
            values[key] = value
        return values

    def expand(self, cfg, inputs):
        marks = {}

        def visit(value, src, dest):
            marks[dest] = cfg.location(src)
            self.expression_path = src
            if isinstance(value, dict):
                obj = {}
                for key, child in value.items():
                    self.expression_path = src + (key,)
                    new_key = interpolate(key, inputs)
                    if not isinstance(new_key, str):
                        raise NotImplementedError
                    obj[new_key] = visit(child, src + (key,), dest + (new_key,))
                return obj
            if isinstance(value, list):
                return [visit(v, src + (i,), dest + (i,)) for i, v in enumerate(value)]
            return interpolate(value, inputs)
        data = visit(cfg.data, (), ())
        return Config(data, marks)

    def includes(self, result, body, entries, parents):
        items = entries if isinstance(entries, list) else [entries]
        for index, item in enumerate(items):
            path = ("include", index) if isinstance(entries, list) else ("include",)
            loc = body.location(path)
            if isinstance(item, str):
                item = {"remote" if item.startswith(("https://", "http://")) else "local": item}
            for subpath, message in validate({"include": item}):
                self.issue(body.location(path + subpath[1:]), "schema", self.describe(path + subpath[1:], message))
            if not isinstance(item, dict):
                continue
            local = item.get("local")
            if "project" in item and not re.fullmatch("[0-9a-fA-F]{40}", str(item.get("ref", ""))):
                self.issue(loc, "include-pin", "Pin the project include to a commit SHA for reproducible pipelines.", "warning")
            if isinstance(item.get("rules"), list):
                for i, rule in enumerate(item["rules"]):
                    if isinstance(rule, dict):
                        problem = expression_error(rule.get("if"))
                        if problem:
                            self.issue(body.location(path + ("rules", i, "if")), "rule-if", problem)
            if "rules" in item:
                if item["rules"] == [{"when": "never"}]:
                    continue
                if item["rules"] != [{"when": "always"}]:
                    self.local_context |= isinstance(local, str)
                    self.dynamic_local |= isinstance(local, str)
                    self.deferred(loc, "Selection with include:rules requires GitLab's pipeline context.")
                    continue
            if not isinstance(local, str):
                if any(key in item for key in ("project", "template", "component", "remote")):
                    self.deferred(loc, "An external include must be read by GitLab.")
                continue
            self.local_context = True
            if "$" in local:
                self.dynamic_local = True
                self.deferred(loc, "The variable in the include path requires GitLab's project context.")
                continue
            try:
                pattern = relative_name(local)
                names = self.source.matches(pattern)
            except ValueError as error:
                self.issue(loc, "include-path", str(error))
                continue
            if not names:
                self.issue(loc, "include-no-match", f"No files match {local!r}.", "warning")
            inputs = item.get("inputs", {})
            input_marks = {(): loc}
            if isinstance(inputs, dict):
                for key in inputs:
                    input_marks[(key,)] = body.location(path + ("inputs", key))
            supplied = Config(inputs, input_marks)
            for name in names:
                if "*" in pattern and len(parents) > 1 and name == parents[-1]:
                    continue
                result.merge(self.read(name, parents, loc, supplied))
                if self.count > 150:
                    return

    def check(self, entry):
        from .semantic import analyze
        cfg = self.read(entry)
        if any(i.severity == "error" for i in self.issues):
            return
        complete = not any(i.severity == "incomplete" for i in self.issues)
        expanded, origins, issues = analyze(cfg.data, complete=complete)
        for issue in issues:
            self.issue(cfg.location(issue.path), issue.code, self.describe(issue.path, issue.message), issue.severity)
        for path, message in validate(expanded):
            self.issue(cfg.location(origins.get(path, path)), "schema", self.describe(path, message))

"""Expand GitLab CI jobs and check relationships in the merged configuration."""
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from itertools import product
from math import prod

from .parser import Reference
from .rules import expression_error


LEGACY_DEFAULTS = ('image', 'services', 'cache', 'before_script', 'after_script')
GLOBALS = set(LEGACY_DEFAULTS) | {'default', 'include', 'variables', 'stages', 'workflow', 'spec'}
DEFAULT_STAGES = ['build', 'test', 'deploy']
BRIDGE_KEYS = {
    'allow_failure', 'environment', 'except', 'extends', 'inherit', 'interruptible', 'needs',
    'only', 'parallel', 'resource_group', 'rules', 'stage', 'trigger', 'variables', 'when',
}


@dataclass(frozen=True)
class Issue:
    path: tuple
    severity: str
    code: str
    message: str


@dataclass
class Node:
    """Keep the defining path on each value as mappings are merged."""
    value: object
    path: tuple

    @classmethod
    def from_data(cls, data, path=()):
        if isinstance(data, dict):
            data = {k: cls.from_data(v, path + (k,)) for k, v in data.items()}
        elif isinstance(data, list):
            data = [cls.from_data(v, path + (i,)) for i, v in enumerate(data)]
        return cls(data, path)

    def overlay(self, other):
        if not isinstance(self.value, dict) or not isinstance(other.value, dict):
            return other
        combined = self.value.copy()
        for key, node in other.value.items():
            combined[key] = combined[key].overlay(node) if key in combined else node
        return Node(combined, other.path)


class ExpansionLimit(Exception):
    pass


class Expansion:
    def __init__(self, config, complete, issues):
        self.root = Node.from_data(config)
        self.complete = complete
        self.issues = issues
        self.origins = {}
        self.extended = {}
        self.node_count = 0

    def error(self, node, code, message):
        self.issues.append(Issue(node.path, 'error', code, message))

    def extend(self, name, ancestors=()):
        node = self.root.value[name]
        if not isinstance(node.value, dict) or 'extends' not in node.value:
            return node, 0
        parents = node.value['extends']
        if name in ancestors:
            self.error(parents, 'extends-cycle', 'Circular extends inheritance: ' + ' → '.join(ancestors + (name,)))
            return node, 0
        if len(ancestors) > 10:
            self.error(parents, 'extends-depth', 'The job exceeds eleven levels of extends.')
            return node, 0
        if name in self.extended:
            result, depth = self.extended[name]
            if len(ancestors) + depth > 11:
                self.error(parents, 'extends-depth', 'The job exceeds eleven levels of extends.')
            return result, depth
        parent_nodes = parents.value if isinstance(parents.value, list) else [parents]
        combined = Node({}, node.path)
        depth = 0
        for parent in parent_nodes:
            if not isinstance(parent.value, str):
                self.error(parent, 'extends-type', 'extends requires a job name or a list of job names.')
            elif parent.value not in self.root.value:
                if self.complete:
                    self.error(parent, 'extends-missing', f'Parent job {parent.value!r} is missing.')
            elif not isinstance(self.root.value[parent.value].value, dict):
                self.error(parent, 'extends-type', f'Parent {parent.value!r} must be a mapping.')
            else:
                base, level = self.extend(parent.value, ancestors + (name,))
                combined = combined.overlay(base)
                depth = max(depth, level + 1)
        result = combined.overlay(node)
        self.extended[name] = result, depth
        return result, depth

    def materialize(self, node, path, chain=()):
        self.node_count += 1
        if self.node_count > 300000 or len(path) > 150:
            raise ExpansionLimit
        self.origins[path] = node.path
        if isinstance(node.value, Reference):
            target_path = node.value.path
            if target_path in chain:
                self.error(node, 'reference-cycle', f'Circular !reference to {list(target_path)!r}.')
                return None
            if len(chain) >= 10:
                self.error(node, 'reference-depth', 'More than ten nested !reference tags.')
                return None
            target = self.root
            for key in target_path:
                if not isinstance(target.value, dict) or key not in target.value:
                    if self.complete:
                        self.error(node, 'reference-missing', f'!reference cannot find {list(target_path)!r}.')
                    return None if self.complete else node.value
                target = target.value[key]
            return self.materialize(target, path, chain + (target_path,))
        if isinstance(node.value, dict):
            return {k: self.materialize(v, path + (k,), chain) for k, v in node.value.items()}
        if isinstance(node.value, list):
            return [self.materialize(v, path + (i,), chain) for i, v in enumerate(node.value)]
        return node.value

    def run(self):
        # GitLab resolves includes, then extends, then custom YAML tags.
        merged = self.root.value.copy()
        for name in merged:
            if isinstance(name, str) and name not in GLOBALS:
                merged[name], _ = self.extend(name)
        self.root = Node(merged, ())
        return self.materialize(self.root, ())


def _entries(value, path):
    if isinstance(value, list):
        for i, item in enumerate(value):
            yield path + (i,), item
    elif isinstance(value, dict):
        yield path, value


def _children(value):
    if isinstance(value, dict):
        return value.items()
    if isinstance(value, list):
        return enumerate(value)
    return ()


def _flatten(value, path):
    if isinstance(value, list):
        for i, item in enumerate(value):
            yield from _flatten(item, path + (i,))
    else:
        yield path, value


def _normalize_list(value, path, origins, issues):
    """GitLab validates and flattens nested arrays of stages, commands and rules."""
    if not isinstance(value, list) or not any(isinstance(item, list) for item in value):
        return value
    leaves = list(_flatten(value, path))
    new_origins = {}
    for i, (source, item) in enumerate(leaves):
        if len(source) - len(path) > 10:
            issues.append(Issue(origins[source], 'error', 'array-depth', 'More than ten nested lists.'))
            return value
        # A rule may have child keys of its own. Move their source paths too.
        pending = [(source, path + (i,), item)]
        while pending:
            old, new, child = pending.pop()
            new_origins[new] = origins[old]
            pending.extend((old + (k,), new + (k,), v) for k, v in _children(child))
    origins.update(new_origins)
    return [item for _, item in leaves]


def _bridge(job):
    if 'trigger' in job:
        return True
    return any(isinstance(need, dict) and 'pipeline' in need and 'job' not in need
               for _, need in _entries(job.get('needs'), ()))


class PipelineChecks:
    def __init__(self, config, origins, issues, complete):
        self.config = config
        self.origins = origins
        self.issues = issues
        self.complete = complete
        self.jobs = {name: job for name, job in config.items() if isinstance(name, str)
                     and name not in GLOBALS and not name.startswith('.') and isinstance(job, dict)}
        self.names = {name: name for name in self.jobs}
        # Keyword conflicts apply to the job as written, before default inheritance.
        self.explicit = {name: set(job) for name, job in self.jobs.items()}
        self.edges = {name: {} for name in self.jobs}
        stages = config.get('stages', DEFAULT_STAGES)
        self.ranks = {}
        if isinstance(stages, list):
            names = ['.pre'] + [s for s in stages if isinstance(s, str) and s not in ('.pre', '.post')] + ['.post']
            for i, stage in enumerate(names):
                self.ranks.setdefault(stage, i)

    def report(self, path, code, message, severity='error'):
        while path not in self.origins and path:
            path = path[:-1]
        self.issues.append(Issue(self.origins.get(path, path), severity, code, message))

    def defaults(self):
        defaults = self.config.get('default', {})
        if not isinstance(defaults, dict):
            return
        inherited = {key: ('default', key) for key in defaults}
        for key in LEGACY_DEFAULTS:
            if key in self.config:
                if key in inherited:
                    self.report((key,), 'default-duplicate', f'{key} is set both globally and under default.')
                else:
                    inherited[key] = (key,)
                    self.report((key,), 'deprecated-global', f'Move global {key} to default.', 'warning')
        for name, job in self.jobs.items():
            inherit = job.get('inherit', {})
            allowed = inherit.get('default', True) if isinstance(inherit, dict) else True
            for key, source in inherited.items():
                if key in job or allowed is False or isinstance(allowed, list) and key not in allowed:
                    continue
                if _bridge(job) and key != 'interruptible':
                    continue
                job[key] = defaults[key] if len(source) == 2 else self.config[key]
                pending = [((name, key), source, job[key])]
                while pending:
                    dest, src, value = pending.pop()
                    self.origins[dest] = self.origins[src]
                    if len(self.origins) > 300000:
                        raise ExpansionLimit
                    pending.extend((dest + (k,), src + (k,), v) for k, v in _children(value))

    def parallel_names(self, name, job):
        parallel = job.get('parallel')
        if type(parallel) is int and 1 <= parallel <= 200:
            for i in range(1, parallel + 1):
                self.names[f'{name} {i}/{parallel}'] = name
        if not isinstance(parallel, dict) or not isinstance(parallel.get('matrix'), list):
            return
        total = 0
        for i, row in enumerate(parallel['matrix']):
            if not isinstance(row, dict) or not row:
                continue
            values = [v if isinstance(v, list) else [v] for v in row.values()]
            if any(not isinstance(v, (str, int, float)) for group in values for v in group):
                continue
            total += prod(len(group) for group in values)
            if total > 200:
                self.report((name, 'parallel', 'matrix', i), 'matrix-limit', 'A job matrix may create at most 200 combinations.')
                return
            for combination in product(*values):
                suffix = ', '.join(str(v) for v in combination)
                self.names[f'{name}: [{suffix}]'] = name

    def job(self, name, job):
        if not name.strip() or len(name) > 255:
            self.report((name,), 'job-name', 'The job name must contain between 1 and 255 characters.')
        if 'script' not in job and 'run' not in job and not _bridge(job) and self.complete:
            self.report((name,), 'job-command', f'Job {name!r} needs script, run, trigger or needs:pipeline.')
        if 'script' in job and (job['script'] is None or job['script'] == [] or
                                isinstance(job['script'], str) and not job['script'].strip()):
            self.report((name, 'script'), 'empty-script', 'script must contain a command.')
        if job.get('when') == 'never':
            self.report((name, 'when'), 'job-when', 'Set when: never in a rule under rules.')
        if _bridge(job):
            for key in job.keys() - BRIDGE_KEYS - {'script', 'run'}:
                self.report((name, key), 'trigger-key', f'A trigger job cannot use {key!r}.')
            if 'trigger' not in job and ('script' in job or 'run' in job):
                self.report((name, 'needs'), 'bridge-need', 'A job that mirrors another pipeline cannot run its own script.')
            if job.get('when') == 'delayed':
                self.report((name, 'when'), 'trigger-when', 'A trigger job cannot use when: delayed.')
        for left, right in [('script', 'run'), ('script', 'trigger'), ('run', 'trigger'),
                            ('run', 'before_script'), ('run', 'after_script')]:
            if left in self.explicit[name] and right in self.explicit[name]:
                self.report((name, right), 'job-conflict', f'Job {name!r} combines incompatible {left} and {right}.')
        for key in ('only', 'except'):
            if job.get(key) is not None:
                if job.get('rules') is not None:
                    self.report((name, key), 'rules-conflict', f'{key} cannot be combined with rules.')
                else:
                    self.report((name, key), 'deprecated-policy', f'Replace {key} with rules.', 'warning')
        if self.complete:
            self.delay(job, (name,))
        stage = job.get('stage', 'test')
        if self.complete and isinstance(stage, str) and stage not in self.ranks:
            self.report((name, 'stage'), 'stage-missing', f'Job {name!r} uses unknown stage {stage!r}. Available stages: {", ".join(self.ranks)}.')
        self.needs(name, job.get('needs'), (name, 'needs'), add_edges=True)
        for path, rule in _entries(job.get('rules'), (name, 'rules')):
            if isinstance(rule, dict):
                self.delay(rule, path)
                self.expression(rule, path)
                self.needs(name, rule.get('needs'), path + ('needs',))
        for path, dependency in _entries(job.get('dependencies'), (name, 'dependencies')):
            self.target(name, dependency, path, False)
            if self.complete and isinstance(dependency, str) and isinstance(job.get('needs'), list):
                local_needs = self.edges[name]
                if dependency in self.names and self.names[dependency] not in local_needs:
                    self.report(path, 'dependencies-needs', f'Job {dependency!r} must also be listed in needs.')
        trigger = job.get('trigger')
        if isinstance(trigger, dict):
            for path, entry in _entries(trigger.get('include'), (name, 'trigger', 'include')):
                if isinstance(entry, dict) and 'job' in entry:
                    self.target(name, entry['job'], path + ('job',), False)
        env = job.get('environment')
        if self.complete and isinstance(env, dict) and isinstance(env.get('on_stop'), str):
            stop = self.jobs.get(env['on_stop'], {}).get('environment')
            if not isinstance(stop, dict) or stop.get('action') != 'stop' or stop.get('name') != env.get('name'):
                self.report((name, 'environment', 'on_stop'), 'on-stop', f'Job {env["on_stop"]!r} must stop the same environment with action: stop.')

    def delay(self, policy, path):
        if policy.get('when') == 'delayed' and not policy.get('start_in'):
            self.report(path + ('when',), 'delay-missing', 'when: delayed requires start_in at the same level.')
        if policy.get('start_in') is not None and (policy.get('when') != 'delayed' or 'rules' in policy):
            self.report(path + ('start_in',), 'delay-conflict', 'Set start_in together with when: delayed in the job or in the same rule.')

    def expression(self, rule, path):
        error = expression_error(rule.get('if'))
        if error:
            self.report(path + ('if',), 'rules-if', error)

    def target(self, name, target, path, optional):
        if not isinstance(target, str):
            return None
        source = self.names.get(target)
        if source is None:
            if self.complete and not optional:
                self.report(path, 'job-missing', f'Job {name!r} refers to unknown job {target!r}.')
            return None
        stages = [self.jobs[n].get('stage', 'test') for n in (name, source)]
        if self.complete and all(isinstance(s, str) and s in self.ranks for s in stages):
            if self.ranks[stages[0]] < self.ranks[stages[1]]:
                self.report(path, 'job-order', f'Job {target!r} is in a later stage than {name!r}.')
        return source

    def needs(self, name, needs, path, add_edges=False):
        seen = set()
        for location, need in _entries(needs, path):
            target = need
            optional = False
            if isinstance(need, dict):
                if 'project' in need or 'pipeline' in need:
                    continue
                target = need.get('job')
                optional = need.get('optional') is True
                location += ('job',)
            if not isinstance(target, str):
                continue
            # Matrix selectors distinguish different instances of the same job.
            selector = repr(need.get('parallel')) if isinstance(need, dict) else 'None'
            if (target, selector) in seen:
                self.report(location, 'needs-duplicate', f'Job {target!r} is listed more than once in needs.')
            seen.add((target, selector))
            source = self.target(name, target, location, optional)
            if source is not None and add_edges:
                self.edges[name][source] = location

    def run(self):
        self.defaults()
        workflow = self.config.get('workflow')
        if isinstance(workflow, dict):
            for path, rule in _entries(workflow.get('rules'), ('workflow', 'rules')):
                if isinstance(rule, dict):
                    self.expression(rule, path)
        if self.complete and not self.jobs:
            self.report((), 'jobs-empty', 'The configuration must contain at least one visible job.')
        for name, job in self.jobs.items():
            self.parallel_names(name, job)
        for name, job in self.jobs.items():
            self.job(name, job)
        try:
            TopologicalSorter(self.edges).prepare()
        except CycleError as exc:
            cycle = list(reversed(exc.args[1]))
            self.report(self.edges[cycle[0]][cycle[1]], 'needs-cycle', 'Circular job dependency: ' + ' → '.join(cycle))


def analyze(config, *, complete=True):
    """Return (expanded dict, paths to original values, source-positioned issues)."""
    issues = []
    if not isinstance(config, dict):
        return config, {}, issues
    try:
        expansion = Expansion(config, complete, issues)
        result = expansion.run()
        origins = expansion.origins
        if 'stages' in result:
            result['stages'] = _normalize_list(result['stages'], ('stages',), origins, issues)
        for name, job in result.items():
            if not isinstance(job, dict) or name in GLOBALS and name not in ('default', 'workflow'):
                continue
            for key in ('rules', 'script', 'before_script', 'after_script'):
                if key in job:
                    job[key] = _normalize_list(job[key], (name, key), origins, issues)
        PipelineChecks(result, origins, issues, complete).run()
    except (ExpansionLimit, RecursionError):
        return {}, {}, [Issue((), 'error', 'expansion-limit', 'The expanded configuration is too large to check locally.')]
    return result, origins, list(dict.fromkeys(issues))

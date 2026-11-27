"""Command-line entry point used by bin/yamler."""
import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yamler.gitlab import GitLab, TARGET_VERSION
from yamler.parser import ParseIssue
from yamler.pipeline import Pipeline
from yamler.source import Source


def discover_root():
    cwd = Path.cwd()
    return next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)


def arguments(argv):
    parser = argparse.ArgumentParser(prog="yamler", description="Validate GitLab CI configuration for " + TARGET_VERSION)
    parser.add_argument("file", nargs="?", default=".gitlab-ci.yml", help="pipeline file relative to the project root")
    parser.add_argument("--root", type=Path, help="project root (defaults to the Git root or the current directory)")
    parser.add_argument("--revision", help="read files from a local Git commit")
    parser.add_argument("--strict", action="store_true", help="exit with code 1 on recommendations as well as errors")
    parser.add_argument("--json", action="store_true", help="write the result as JSON")
    parser.add_argument("--gitlab", metavar="URL", help="simulate pipeline creation on this GitLab instance (HTTPS)")
    parser.add_argument("--project", help="GitLab project ID or group/project path")
    parser.add_argument("--ref", help="existing branch or tag for the GitLab simulation")
    args = parser.parse_args(argv)
    if any((args.gitlab, args.project, args.ref)) and not all((args.gitlab, args.project, args.ref)):
        parser.error("--gitlab, --project and --ref must be used together")
    return args


def run(argv=None):
    args = arguments(argv)
    issues = []
    files = []
    jobs = None
    root = args.root or discover_root()
    try:
        source = Source(root, args.revision)
        supplied = Path(args.file)
        entry = (supplied.parent.resolve() / supplied.name).relative_to(source.root).as_posix() if supplied.is_absolute() else supplied.as_posix()
        pipeline = Pipeline(source)
        issues = pipeline.issues
        pipeline.check(entry)
        files = sorted(pipeline.files)
        if args.gitlab and pipeline.root_text is not None:
            jobs = GitLab(args.gitlab, args.project).simulation(pipeline, entry, args.ref)
            issues = pipeline.issues
    except (OSError, ValueError, RecursionError) as error:
        issues.append(ParseIssue("yamler", None, None, "incomplete", "validation", str(error)))
    issues = sorted(set(issues), key=lambda i: (i.filename, i.line or 0, i.column or 0, i.code, i.message))
    severities = {i.severity for i in issues}
    status = 1 if "error" in severities else 2 if "incomplete" in severities else int(args.strict and "warning" in severities)
    if args.json:
        print(json.dumps({"target": TARGET_VERSION, "files": files, "exit_code": status,
                          "simulated_jobs": jobs, "diagnostics": [asdict(i) for i in issues]},
                         ensure_ascii=False, indent=2))
    else:
        labels = {"error": "error", "warning": "warning", "incomplete": "incomplete"}
        for item in issues:
            location = f"{item.filename}:{item.line}:{item.column}" if item.line else item.filename
            print(f"{location}: {labels[item.severity]} [{item.code}] {item.message}")
        outcome = {0: "Passed", 1: "Failed", 2: "Incomplete check"}[status]
        detail = f", {jobs} jobs in GitLab's simulation" if jobs is not None else ""
        print(f"{outcome}. {len(files)} local YAML file{'' if len(files) == 1 else 's'} checked against GitLab {TARGET_VERSION}{detail}.")
    return status


if __name__ == "__main__":
    sys.exit(run())

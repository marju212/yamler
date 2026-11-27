"""Read one project tree, either from the filesystem or directly from Git."""
import os
import re
import subprocess
from pathlib import Path, PurePosixPath

MAX_BYTES = 2 * 1024 * 1024


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "Git failed")
    return result.stdout


def relative_name(value):
    name = value.lstrip("/")
    path = PurePosixPath(name)
    if not name or ".." in path.parts or ".git" in path.parts or "\0" in name:
        raise ValueError("The path must point to a file in the project")
    return str(path)


def wildcard(pattern):
    # Mirrors Repository#search_files_by_wildcard_path in GitLab 19.5.1.
    replacements = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
    parts = re.split(r"(\*\*/|\*\*|\*)", pattern)
    return re.compile("".join(replacements.get(part, re.escape(part)) for part in parts))


class Source:
    def __init__(self, root, revision=None):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("The project root must be a directory")
        self.revision = revision
        self.entries = None
        self.patterns = set()
        if revision:
            self.revision = git(self.root, "rev-parse", "--verify", "--end-of-options",
                                revision + "^{commit}").decode().strip()
            self.entries = {}
            for record in git(self.root, "ls-tree", "-rz", self.revision).split(b"\0"):
                if record:
                    info, name = record.split(b"\t", 1)
                    mode, _, oid = info.split()
                    if mode.startswith(b"100"):
                        self.entries[os.fsdecode(name)] = oid.decode()

    def list_files(self):
        if self.entries is not None:
            yield from self.entries
            return
        for directory, dirs, files in os.walk(self.root):
            base = Path(directory)
            dirs[:] = [d for d in dirs if d != ".git" and not (base / d).is_symlink()
                       and not (base / d / ".git").exists()]
            for name in files:
                path = base / name
                if not path.is_symlink():
                    yield path.relative_to(self.root).as_posix()

    def matches(self, pattern):
        self.patterns.add(pattern)
        if "*" not in pattern:
            return [pattern]
        compiled = wildcard(pattern)
        return sorted(name for name in self.list_files() if compiled.fullmatch(name))

    def read(self, name):
        name = relative_name(name)
        if self.entries is None:
            path = self.root / name
            if path.resolve() != path or not path.is_file():
                raise ValueError("The file is missing or is a symbolic link")
            with path.open("rb") as stream:
                data = stream.read(MAX_BYTES + 1)
        else:
            oid = self.entries.get(name)
            if oid is None:
                raise ValueError("The file is missing in the selected Git revision")
            if int(git(self.root, "cat-file", "-s", oid)) > MAX_BYTES:
                raise ValueError("The YAML file is larger than 2 MiB")
            data = git(self.root, "cat-file", "blob", oid)
        if len(data) > MAX_BYTES:
            raise ValueError("The YAML file is larger than 2 MiB")
        return data.decode("utf-8-sig")

"""GitLab's project CI Lint dry run. Credentials stay on the configured origin."""
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .source import Source

TARGET_VERSION = "19.5.1-ee"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitLab:
    def __init__(self, url, project):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            raise ValueError("--gitlab requires an HTTPS URL without credentials, query string or fragment")
        self.api = url.rstrip("/") + "/api/v4"
        self.project = "/projects/" + quote(project, safe="")
        self.opener = build_opener(NoRedirect)

    def request(self, path, payload=None):
        headers = {"Accept": "application/json"}
        if os.environ.get("GITLAB_TOKEN"):
            headers["PRIVATE-TOKEN"] = os.environ["GITLAB_TOKEN"]
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        req = Request(self.api + path, body, headers)
        try:
            with self.opener.open(req, timeout=30) as response:
                result = json.load(response)
        except HTTPError as error:
            raise ValueError(f"GitLab responded with HTTP {error.code} to {path}") from None
        except (URLError, TimeoutError, UnicodeError, ValueError) as error:
            raise ValueError(f"Could not read GitLab's response: {error}") from None
        if not isinstance(result, dict):
            raise ValueError("Unexpected response structure from GitLab")
        return result

    def simulation(self, pipeline, entry, ref):
        version = self.request("/version").get("version")
        if version != TARGET_VERSION:
            raise ValueError(f"The instance reports version {version!r}. The schema targets {TARGET_VERSION}.")
        revision = self.ref_commit(ref) if pipeline.local_context else None
        response = self.request(self.project + "/ci/lint", {
            "content": pipeline.root_text, "dry_run": True, "include_jobs": True, "ref": ref,
        })
        valid = response.get("valid")
        if not isinstance(valid, bool):
            raise ValueError("The CI Lint response has no valid status")
        for field in ("errors", "warnings"):
            messages = response.get(field)
            if not isinstance(messages, list) or any(not isinstance(m, str) for m in messages):
                raise ValueError(f"Invalid response field from GitLab: {field}")
            for message in messages:
                pipeline.issue(("GitLab", None, None), "ci-lint", message, "error" if field == "errors" else "warning")
        if not valid:
            if not response["errors"]:
                pipeline.issue(("GitLab", None, None), "ci-lint", "GitLab rejected the configuration.")
            return None

        if revision:
            if self.ref_commit(ref) != revision:
                raise ValueError(f"GitLab ref {ref!r} changed during the simulation. Run the check again.")
            self.compare_includes(pipeline, entry, ref, revision)
        pipeline.issues = [i for i in pipeline.issues if i.severity != "incomplete"]
        jobs = response.get("jobs")
        return len(jobs) if isinstance(jobs, list) else None

    def ref_commit(self, ref):
        # POST sends only the entry file. Verify the snapshots used for includes
        # before treating a successful simulation as validation of local files.
        revision = self.request(self.project + "/repository/commits/" + quote(ref, safe="")).get("id")
        if not isinstance(revision, str) or not re.fullmatch("[0-9a-fA-F]{40,64}", revision):
            raise ValueError("GitLab returned an invalid commit ID")
        return revision

    @staticmethod
    def compare_includes(pipeline, entry, ref, revision):
        try:
            remote = Source(pipeline.source.root, revision)
        except (ValueError, OSError):
            raise ValueError(f"Fetch GitLab ref {ref!r} with git fetch to compare local includes.") from None
        patterns = pipeline.source.patterns
        if pipeline.dynamic_local:
            patterns = set(patterns) | {"**.yml", "**.yaml"}
        for pattern in sorted(patterns):
            local_files = set(pipeline.source.matches(pattern))
            server_files = set(remote.matches(pattern))
            for name in sorted(local_files | server_files):
                if name == entry:
                    continue
                try:
                    same = (name in local_files and name in server_files
                            and pipeline.source.read(name) == remote.read(name))
                except (ValueError, OSError):
                    same = False
                if not same:
                    raise ValueError(f"{name} differs from GitLab ref {ref!r}. CI Lint reads included files from the server.")

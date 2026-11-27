# Yamler

Check a GitLab CI pipeline before pushing it. Yamler ships with the GitLab **19.5.1-ee** pipeline editor schema and reports local errors by file, line, and column.

## Run a check

From the project root, run:

```bash
bin/yamler
```

This checks `.gitlab-ci.yml` and its local includes. The validator is pure Python and runs on Python 3.9 or later. Yamler's YAML reader, schema validator, and GitLab client use only the Python standard library. The wrapper disables Python site packages. You can run the offline check without installing packages, compiling extensions, or connecting to the network. Bash runs the wrapper. Git is required for the pre-push hook and for reading a committed revision.

Keep `bin/` and `yamler/` together. You can also run the wrapper from a separate Yamler checkout:

```bash
cd /path/to/my-project
/path/to/yamler/bin/yamler
/path/to/yamler/bin/yamler --strict --json
/path/to/yamler/bin/yamler --root . ci/pipeline.yml
```

The project root defaults to the nearest enclosing Git repository or, outside Git, the current directory. Use `--root` to select a different root, `--revision HEAD` to read the committed files, or `YAMLER_PYTHON` to choose a Python executable.

## Set up the Git pre-push hook

Run the following from the repository you want to check. First inspect its current hook configuration:

```bash
git config --get core.hooksPath
```

If this prints nothing, Git uses its default hooks directory. Check for existing active hooks there before switching directories. Git uses one hooks directory at a time.

**With Yamler inside the project**, keep `bin/`, `yamler/`, and `hooks/` at the repository root. If the project can use the supplied hooks directory, enable it for this clone:

```bash
git config --local core.hooksPath hooks
```

**With a separate Yamler checkout**, point the target clone to that checkout and make its executable available to the hook:

```bash
export YAMLER_BIN=/absolute/path/to/yamler/bin/yamler
git config --local core.hooksPath /absolute/path/to/yamler/hooks
```

Set `YAMLER_BIN` in the environment used by future pushes, or put Yamler's `bin` directory on `PATH`. Git stores the hooks path in each clone, so each contributor enables it locally.

**If the project already uses other hooks**, keep its current hooks directory. Copy Yamler's executable `hooks/pre-push` there if there is no pre-push hook yet. If a pre-push hook already exists, integrate both checks in that hook. Each check that consumes Git's ref list must receive its own copy of standard input, and a failure from either check must stop the push.

**Verify the setup** by simulating the input Git supplies for a branch push. This checks the current commit without contacting a remote. Run it after setting `core.hooksPath` as shown above:

```bash
printf 'refs/heads/check %s refs/heads/check %s\n' "$(git rev-parse HEAD)" "$(git rev-parse HEAD)" |
  "$(git config --get core.hooksPath)/pre-push"
```

On a push, the hook checks the commit at the tip of each outgoing ref, including its committed YAML files. Uncommitted edits do not affect the result. Deleted refs are skipped. Exit codes 1 and 2 block the push. Set `YAMLER_CONFIG` to check a pipeline entry file other than `.gitlab-ci.yml`.

## Which attributes and locations are checked?

Yamler validates keys **at their position in the merged configuration** against the bundled GitLab editor schema. It checks attribute names, value types, allowed values, required properties, and combinations encoded in that schema. For example, this job passes:

```yaml
build:
  script: make
  artifacts:
    paths:
      - dist/
```

Moving `paths` up one level to sit beside `script` produces a schema error at `build.paths`. Misspelling `script` as `scritp` also produces an error on that key. Some locations accept user-defined names, including job names and variable names. Offline coverage follows the schema and Yamler's additional checks. Use GitLab's pipeline simulation for the server's verdict in a particular project and ref.

Other offline checks include:

- Block and flow mappings and sequences, quoted and multiline scalars, anchors, aliases, merge keys, multi-document files, and GitLab’s `!reference` tag. Duplicate keys produce an error. Two-space indentation is a style recommendation. The reader targets GitLab CI files. It reports unsupported YAML features such as complex mapping keys, custom tag directives, and application-specific tags.
- Nested local includes, shorthand paths, and `*` and `**` wildcards. Paths start at the project root. Later includes take precedence over earlier ones, and the including file takes precedence over its includes.
- Common templates with `spec:inputs`, defaults, and typed `include:inputs`.
- Job commands, stage names, missing dependencies, circular `needs`, and conflicting job keywords after resolving `extends`, `default`, and `!reference`.

Local diagnostics report the source location, including the template file for an inherited setting. Use `--json` for machine-readable results.

| Exit code | Meaning |
| --- | --- |
| 0 | The requested checks passed. Recommendations may still be present. |
| 1 | Yamler found an error, or found a recommendation with `--strict` enabled. |
| 2 | Validation was incomplete or the command could not run. |

## Simulate pipeline creation in GitLab

Project, remote, template, and component includes can require server-side files and permissions. Some include rules and input expressions also need project context. Offline checks report the affected location and return exit code 2 when validation is incomplete and no errors were found.

Provide `GITLAB_TOKEN` in the environment with access to the project and permission to use CI Lint. Select an existing branch or tag:

```bash
bin/yamler --gitlab https://gitlab.example.com --project group/project --ref main
```

Yamler checks the instance version and submits the entry file to the project's CI Lint API with `dry_run: true`. GitLab simulates pipeline creation for the chosen ref and returns the selected jobs. Running their scripts requires a runner and an actual pipeline. Server diagnostics are displayed as returned by GitLab and may lack source positions. [GitLab CI Lint API](https://docs.gitlab.com/api/lint/)

GitLab reads included files from the server repository. Yamler compares the relevant local files with the server commit. Fetch the ref if the commit is missing locally. When a dynamic expression makes the local file selection uncertain, Yamler compares the project's YAML files. You can check changed local includes offline before pushing. To simulate those changes on the server, select a ref that contains them.

For server simulation in the hook, export `YAMLER_GITLAB_URL`, `YAMLER_GITLAB_PROJECT`, and `GITLAB_TOKEN`. The hook uses the destination branch or tag by default. Set `YAMLER_GITLAB_REF` to select a different existing ref. The offline check runs first and always gates the push. The simulation then runs against the server's current copy of the ref: GitLab errors (exit code 1) block the push, while an incomplete simulation (exit code 2), such as when the pushed commit changes an included file, is reported without blocking it. The hook skips the simulation when pushing a new branch or tag that does not yet exist on the server, unless `YAMLER_GITLAB_REF` is set.

## Tests and provenance

The GitLab pipeline runs on branch and tag pushes. Its test job checks the repository's own CI file in strict mode and runs the complete Python test suite, including the pre-push hook test. It uses the Python 3.9.25 Bookworm image and requires a GitLab runner. The test job runs offline after checkout and image retrieval.

The release fixture combines nested includes, a typed template, shared anchors, a parallel build, and deployment dependencies. Tests run the CLI against a passing release, deliberately broken YAML files, and isolated changes to the passing release. They check exit status and the diagnostic code, source file, line, and column. Job scripts in test fixtures are sample data. [Release fixtures](tests/fixtures/release)

Run the same checks locally from the repository root:

```bash
bin/yamler --strict
python3.9 -S -m unittest discover -v
```

The GitLab editor schema is bundled as JSON data. Its source record gives the tag, commit, checksum, and license. [Schema provenance](yamler/schemas/SOURCE) · [GitLab 19.5.1-ee editor schema](https://gitlab.com/gitlab-org/gitlab/-/blob/v19.5.1-ee/app/assets/javascripts/editor/schema/ci.json)

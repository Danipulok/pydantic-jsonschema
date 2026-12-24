set shell := ["bash", "-uc"]

# Block installing known-malware dependencies (OSV MAL records) before any package code runs.
#  Exported here so every `uv sync` / `uv add` run through `just` is checked, in CI and locally alike.
#  `malware-check` is a `uv` preview feature; naming it also silences its experimental warning.
export UV_MALWARE_CHECK := "1"
export UV_PREVIEW_FEATURES := "malware-check"

# In CI (`$CI` is set by GitHub Actions) skip the per-command auto-sync and pin the lockfile: the
#  environment is provisioned once, up front, by an `install-*` step, so there's no local/CI recipe
#  split, and `just lint` / `just test` behave correctly in both. Locally `$CI` is empty, so these
#  resolve to `false` and `uv run` keeps auto-syncing for convenience.
#
# Normalized to `true`/`false` (not the raw `$CI` value): `just` exports a `:=` variable even
#  when empty, and `uv` rejects an empty boolean:
#   UV_NO_SYNC= uv run ...
#   # -> error: Failed to parse environment variable `UV_NO_SYNC` with invalid value ``: expected a boolish value
export UV_NO_SYNC := if env_var_or_default("CI", "") != "" { "true" } else { "false" }
export UV_FROZEN := if env_var_or_default("CI", "") != "" { "true" } else { "false" }

# Python versions under test. Mirrors the canonical matrix, `python-version` in `ci.yml`'s `test`
#  job, which `os-matrix.yml` subsets, sans `3.15`. Keep in sync.
python_versions := "3.12 3.13 3.14 3.15"
# Floor = oldest supported (dependency-floor run); ceiling = newest supported (dependency-ceiling
#  run), currently the `3.15` beta, so breakage surfaces before the October stable release. `uv`
#  resolves `3.15` to the beta because no stable `3.15` exists yet; once one ships it takes over
#  automatically.
python_floor := "3.12"
python_ceil := "3.15"

[doc("Show the recipes")]
default:
    @just --list

# Fail early with an install hint if `uv` is not on `PATH`
_check-uv:
    #!/usr/bin/env bash
    if ! uv --version > /dev/null 2>&1; then
        echo "Please install uv: https://docs.astral.sh/uv/getting-started/installation" >&2
        exit 1
    fi

[group("setup")]
[doc("Install the full environment: all extras, all workspace packages, default groups (frozen in CI)")]
install-all: _check-uv
    uv sync --all-extras --all-packages

[group("setup")]
[doc("Local dev setup: the full environment plus git hooks (the one step CI never needs)")]
install: install-all
    uv run pre-commit install --install-hooks

[group("setup")]
[doc("Install and synchronize an interpreter for every supported Python version")]
install-all-python:
    #!/usr/bin/env bash
    set -euo pipefail
    for version in {{python_versions}}; do
        UV_PROJECT_ENVIRONMENT=".venv${version//./}" \
            uv sync --python "$version" --frozen --no-default-groups --group test
    done

[group("setup")]
[doc("Install the test group only, without the docs group and its native dependencies (frozen in CI)")]
install-test: _check-uv
    uv sync --no-default-groups --group test

[group("setup")]
[doc("Install the benchmark group only, the test group plus `pytest-codspeed` (frozen in CI)")]
install-benchmark: _check-uv
    uv sync --no-default-groups --group benchmark

[group("setup")]
[doc("Install the docs group (frozen in CI)")]
install-docs: _check-uv
    uv sync --group docs

[group("setup")]
[doc("Install the audit group only, `zizmor` (frozen in CI)")]
install-audit: _check-uv
    uv sync --no-default-groups --group audit

[group("setup")]
[doc("Install the release group only, `git-cliff` and `twine` (frozen in CI)")]
install-release: _check-uv
    uv sync --no-default-groups --group release

[group("setup")]
[doc("Upgrade every locked dependency, within the `exclude-newer` quarantine window")]
lock-upgrade: _check-uv
    # Under `CI` this file exports `UV_FROZEN`, and a frozen `uv lock --upgrade` changes nothing:
    #  "The lockfile at `uv.lock` was only checked for validity ... because `UV_FROZEN=1` was provided"
    UV_FROZEN=false uv lock --upgrade

[group("check")]
[doc("Format the code")]
format:
    uv run ruff format
    uv run ruff check --fix --fix-only

[group("check")]
[doc("Check formatting, lint, types, spelling and Markdown")]
lint:
    uv run ruff format --check
    uv run ruff check
    uv run mypy
    uv run pyright
    # Only the tracked files, so an untracked local directory cannot fail the gate; `uv.lock` holds
    #  hashes, not prose. `-o pipefail` so a failing `git ls-files` fails the line.
    bash -o pipefail -c "git ls-files -z -- ':!uv.lock' | xargs -0 --no-run-if-empty uv run codespell"
    npx --yes markdownlint-cli2

# The scan is frozen for reproducibility. All flags and the DB pin live in
#  `scripts/trivy_scan.sh`, shared verbatim with the CI `Audit` job. Runs `trivy` via docker,
#  so no local install is needed.
[group("check")]
[doc("Scan uv.lock for known CVEs (frozen, digest-pinned DB)")]
scan-deps:
    scripts/trivy_scan.sh fs

[group("check")]
[doc("Audit the workflows, composite actions and Dependabot config with `zizmor`")]
audit-workflows:
    uv run zizmor --offline .github/

# On-demand only, and deliberately NOT wired into releases: the published wheel's `Requires-Dist`
#  already declares deps, and `just scan-deps` (Trivy) covers active CVE scanning, so this is a
#  standardized bill of materials for anyone who explicitly needs one. `--no-default-groups`
#  restricts it to runtime deps; `uv export` carries hashes for component integrity. `cyclonedx-py`
#  has no native `uv` lockfile support, hence the `requirements` bridge.
#  See https://github.com/CycloneDX/cyclonedx-python/issues/857
[group("check")]
[doc("Generate a CycloneDX SBOM of the runtime deps into sbom/")]
sbom:
    #!/usr/bin/env bash
    set -euo pipefail

    mkdir -p sbom
    output_file="sbom/pydantic-jsonschema.cdx.json"

    # Export the runtime dependency tree (pinned, with hashes) as requirements, then convert it to a
    #  CycloneDX document. `cyclonedx-py` reads the requirements from stdin (the trailing `-`).
    #  `--frozen` here is explicit: this on-demand recipe must read the lockfile as-is and never
    #  mutate it (the CI-wide `UV_FROZEN` is off locally).
    uv export \
        --frozen \
        --no-default-groups \
        --no-emit-project \
        --format requirements-txt \
        | uvx --from cyclonedx-bom cyclonedx-py requirements - \
            --output-format JSON \
            --spec-version 1.7 \
            --output-file "$output_file"

    printf 'Wrote %s\n' "$output_file"

[group("check")]
[doc("Run pre-commit on all files")]
precommit:
    uv run pre-commit run --all-files

[group("check")]
[doc("Run the full local gate: lint, CVE scan, workflow audit, tests, docs build")]
ci: lint scan-deps audit-workflows test docs-build

[group("test")]
[doc("Run the tests and show the coverage report (`coverage xml` feeds the CI upload step)")]
test:
    uv run coverage run -m pytest
    uv run coverage combine
    uv run coverage report
    uv run coverage xml

[group("test")]
[doc("Run the tests on every supported Python version and show the combined coverage report")]
test-all-python: install-all-python
    #!/usr/bin/env bash
    set -euo pipefail
    for version in {{python_versions}}; do
        UV_PROJECT_ENVIRONMENT=".venv${version//./}" \
            uv run --python "$version" --no-default-groups --group test coverage run -p -m pytest
    done
    uv run coverage combine
    uv run coverage report
    just test-floor
    just test-ceil

[group("test")]
[doc("Run the tests and generate an HTML coverage report")]
testcov: test
    uv run coverage html

[group("test")]
[doc("Update `inline_snapshot` values in tests after behavior changes")]
test-fix-snapshots:
    uv run pytest --inline-snapshot=fix

# The dependency FLOOR: `--resolution lowest-direct` re-resolves direct deps to their declared
#  minimums (e.g. `pydantic>=2.13.0` -> `2.13.0`), proving the floor actually resolves and passes.
#  No coverage gate.
#
# `--isolated` runs in a fresh environment and resolves without writing `uv.lock`, which a plain
#  `uv run` rewrites with the floor versions.
#  https://github.com/astral-sh/uv/blob/329bf9448afd9f9088d14a4d57fbc61eb454f117/crates/uv-project-commands/src/run.rs#L716-L725
#  The recipe compares `uv.lock` before and after the run rather than against `HEAD`, so an
#  uncommitted lock edit does not fail it.
#
# `UV_NO_SYNC`/`UV_FROZEN` are forced off here: this recipe MUST sync a throwaway env and MUST
#  re-resolve, both of which conflict with the CI-wide defaults. With `UV_FROZEN=true` it would
#  silently install the *locked* versions instead of the floor, making the test meaningless.
[group("test")]
[doc("Test the dependency floor (oldest Python, lowest direct deps)")]
test-floor:
    #!/usr/bin/env bash
    set -euo pipefail
    lock="$(git hash-object uv.lock)"
    UV_NO_SYNC=false UV_FROZEN=false uv run --isolated --python {{python_floor}} --resolution lowest-direct --no-default-groups --group test pytest
    [ "$(git hash-object uv.lock)" = "$lock" ] || { echo "test-floor rewrote uv.lock" >&2; exit 1; }

# The dependency CEILING: `--upgrade` ignores the lockfile pins and re-resolves to the latest
#  allowed versions (within `tool.uv.exclude-newer` in `pyproject.toml`), catching breakage from a
#  new dependency release before it reaches the lockfile.
#  No coverage gate. See `test-floor` for `--isolated` and for why the CI-wide flags are cleared.
[group("test")]
[doc("Test the dependency ceiling (newest supported Python, highest deps)")]
test-ceil:
    #!/usr/bin/env bash
    set -euo pipefail
    lock="$(git hash-object uv.lock)"
    UV_NO_SYNC=false UV_FROZEN=false uv run --isolated --python {{python_ceil}} --upgrade --no-default-groups --group test pytest
    [ "$(git hash-object uv.lock)" = "$lock" ] || { echo "test-ceil rewrote uv.lock" >&2; exit 1; }

# `-m benchmark` overrides the suite-wide `not benchmark`. Locally this measures wall-clock; in CI
#  the `CodSpeedHQ/action` wraps it and records stable measurements.
[group("test")]
[doc("Run the CodSpeed benchmarks")]
bench:
    uv run pytest --codspeed -m benchmark tests/benchmarks

[group("docs")]
[doc("Format the documentation examples")]
docs-format:
    uv run pytest tests/test_docs.py --update-examples -v --tb=long

[group("docs")]
[doc("Build the documentation")]
docs-build:
    uv run mkdocs build

[group("docs")]
[doc("Serve the documentation locally with live reload")]
docs-serve:
    uv run mkdocs serve

[group("docs")]
[doc("Deploy the documentation to GitHub Pages (latest version)")]
docs-deploy:
    uv run mike deploy --push --update-aliases latest dev

[group("docs")]
[doc("Deploy the documentation for a specific version")]
docs-deploy-version version:
    uv run mike deploy --push --update-aliases {{version}}

[group("docs")]
[doc("Add an alias for a documentation version")]
docs-alias version alias:
    uv run mike alias --push --update-aliases {{version}} {{alias}}

[group("docs")]
[doc("Set the default documentation version")]
docs-set-default version:
    uv run mike set-default --push {{version}}

[group("docs")]
[doc("List the deployed documentation versions")]
docs-list:
    uv run mike list

[group("docs")]
[doc("Delete a documentation version")]
docs-delete version:
    uv run mike delete --push {{version}}

# Kept `ci-`-prefixed because, unlike `docs-deploy`, it configures a bot git identity and
#  force-pushes the remote branch, so it must never run locally.
#
# `mike` keeps every version in the `gh-pages` *tree*, but each `mike deploy --push` adds a
#  commit carrying a full site snapshot, so the branch history balloons over time. Instead we
#  deploy locally (no `--push`), then collapse the whole branch into one orphan commit and
#  force-push it: each release replaces `gh-pages` rather than appending to it.
#  See: https://github.com/ag2ai/ag2/pull/2989
[group("docs")]
[doc("Deploy versioned docs to a single-commit gh-pages branch in CI")]
ci-docs-deploy version: _ci-configure-git
    #!/usr/bin/env bash
    set -euo pipefail
    # Bring the existing versions local so `mike` preserves them in the new tree.
    git fetch origin gh-pages:gh-pages 2>/dev/null || true
    uv run mike deploy --update-aliases "{{version}}" latest
    uv run mike set-default latest
    # Squash the entire branch to one orphan commit, then replace the remote branch.
    git checkout gh-pages
    git checkout --orphan _gh_pages_squashed
    git add --all
    git commit --quiet --message "docs: deploy {{version}}"
    git push --force origin _gh_pages_squashed:gh-pages

# Configure git identity for CI commits
_ci-configure-git:
    git config user.name 'github-actions[bot]'
    git config user.email 'github-actions[bot]@users.noreply.github.com'

[group("release")]
[doc("Generate `docs/changelog.md` from git history via `git-cliff`")]
changelog tag="":
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -n "{{tag}}" ]]; then
        uv run git-cliff --tag "{{tag}}" -o docs/changelog.md
    else
        uv run git-cliff -o docs/changelog.md
    fi
    printf '%s\n' "$(< docs/changelog.md)" > docs/changelog.md

[group("release")]
[doc("Generate release notes for the latest tag into a file (used by the release workflow)")]
release-notes output:
    uv run git-cliff --latest --strip header -o {{output}}

[group("release")]
[doc("Build the package and check its metadata (`twine check`)")]
build:
    rm -rf dist/
    uv build
    uv run twine check dist/*

# Installs the release FROM PyPI into a throwaway env and checks it imports and converts a real
#  schema. `--isolated --no-project` builds the env from the index only (ignores the local source),
#  so this exercises the actual published wheel. `UV_NO_SYNC=false` suppresses uv's "`--no-sync`
#  has no effect with `--no-project`" warning under the CI-wide default.
#
# `--exclude-newer-package "pydantic-jsonschema=2999-12-31"` is required. Our `exclude-newer`
#  cooldown (canonical: `tool.uv.exclude-newer = "7 days"` in `pyproject.toml`) is read because `just`
#  runs inside the repo, so it rejects the just-released version as "too new" (0 days old). The
#  override lifts the cutoff for OUR
#  package only (a far-future date = no limit); dependencies keep the cooldown. Without it:
#   uv run --with 'pydantic-jsonschema==<fresh version>' ...
#   # -> error: ... filtered by `exclude-newer` ... requirements are unsatisfiable
[group("release")]
[doc("Smoke-test a published release installed from PyPI")]
smoke-test version:
    UV_NO_SYNC=false uv run --isolated --no-project --exclude-newer-package "pydantic-jsonschema=2999-12-31" --with "pydantic-jsonschema=={{ version }}" python -c "from pydantic_jsonschema import Schema, to_model; print(to_model(Schema.model_validate({'type': 'object', 'properties': {'x': {'type': 'integer'}}, 'required': ['x']}))(x=1).model_dump())"

[group("release")]
[doc("Generate the changelog on a `release/X.Y.Z` branch and open the release PR")]
release-pr version: (_check-release-version version)
    #!/usr/bin/env bash
    set -euo pipefail
    version="{{version}}"
    if [[ -n "$(git status --porcelain)" ]]; then
        printf 'Working tree must be clean before preparing a release PR.\n' >&2
        exit 2
    fi
    git switch main
    git pull --ff-only
    git switch -c "release/$version"
    just changelog "v$version"
    if [[ -z "$(git status --porcelain docs/changelog.md)" ]]; then
        printf 'docs/changelog.md is unchanged, nothing to release.\n' >&2
        exit 2
    fi
    git add docs/changelog.md
    git commit -m "chore(version): update to \`$version\`"
    git push -u origin "release/$version"
    gh pr create --title "chore(version): update to \`$version\`" --body "Changelog for \`v$version\`. After merge, run \`just release $version\` to tag and publish."

[group("release")]
[doc("Tag the merged release from up-to-date `main` and push only the tag (triggers `release.yml`)")]
release version: (_check-release-version version)
    #!/usr/bin/env bash
    set -euo pipefail
    version="{{version}}"
    # The changelog lands on `main` via the release PR (`just release-pr`); the tag is a
    #  separate ref, so pushing it never pushes `main` itself.
    if [[ "$(git rev-parse --abbrev-ref HEAD)" != "main" ]]; then
        printf 'Releases are tagged from `main`; current branch is `%s`.\n' "$(git rev-parse --abbrev-ref HEAD)" >&2
        exit 2
    fi
    git fetch origin main
    if [[ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]]; then
        printf 'Local `main` must match `origin/main`: merge the release PR and `git pull` first.\n' >&2
        exit 2
    fi
    if ! grep -q "^## \[$version\]" docs/changelog.md; then
        printf 'docs/changelog.md must contain release section `## [%s]`.\n' "$version" >&2
        exit 2
    fi
    if [[ -n "$(git status --porcelain)" ]]; then
        printf 'Working tree must be clean before release.\n' >&2
        exit 2
    fi
    git tag "v$version"
    git push origin "v$version"

# Validate release version format
_check-release-version version:
    #!/usr/bin/env bash
    set -euo pipefail
    version="{{version}}"
    if [[ "$version" == v* ]]; then
        printf 'Release version must not start with `v`: %s\n' "$version" >&2
        exit 2
    fi
    if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+((a|b|rc)[0-9]+)?$ ]]; then
        printf 'Release version must look like `0.0.1`, `1.0.0b1`, or `1.0.0rc1`: %s\n' "$version" >&2
        exit 2
    fi

[group("maintenance")]
[doc("Remove generated files")]
clean:
    rm -rf .pytest_cache
    rm -rf .ruff_cache
    rm -rf .mypy_cache
    rm -rf .coverage
    rm -rf htmlcov
    rm -rf site
    rm -rf sbom
    # Remove throwaway envs (`.venv312` to `.venv315`) but keep the main `.venv` so a clean doesn't
    #  force a full re-sync of the working environment.
    find . -maxdepth 1 -type d -name ".venv*" ! -name ".venv" -exec rm -rf {} +
    find . -type d -name __pycache__ -exec rm -rf {} +
    find . -type f -name "*.pyc" -delete

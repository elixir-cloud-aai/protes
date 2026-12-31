"""Tests for the GitHub Actions workflows (names, gate, release checks, installs)."""

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from typing import Any

from packaging.requirements import Requirement
from packaging.version import Version
import pytest
import yaml

from pro_tes.config_models import Polling

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
GATE = "passed"
# Jobs that don't block pull requests, until they have proven reliable: they
# depend on the registries and packages of third parties
NOT_IN_GATE = {"integration-tesk"}
# Funnel's URL in the integration configs, and the TES versions that backends
# report in their service info, where not TES 1.0 (TESP-API and TESK; see the
# notes on TES implementations)
FUNNEL = "http://funnel:8000"
REPORTED = {FUNNEL: "1.1"}
# The last release signed by the release workflow before its file was renamed
# from `release.yaml` to `release.yml`
LAST_RELEASE_YAML = Version("0.3.0")
# The last release signed before the repository was renamed from `proTES` to
# `protes` (the identities of signatures keep the case); a separate fact from
# `LAST_RELEASE_YAML`: raise it if a release is published before the rename
LAST_RELEASE_PROTES = Version("0.3.0")
# A chart file name as the release workflow packages it
CHART = "protes-1.2.3.tgz"
# The digest of a release run's image, and another one
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64


def _events(workflow: dict[str, Any]) -> dict[str, Any]:
    """Get the events that trigger a workflow.

    Args:
        workflow: The workflow.

    Returns:
        The value of its key `on` (which PyYAML parses as `True`).
    """
    events = {str(key): value for key, value in workflow.items()}.get("True")
    result: dict[str, Any] = events or workflow["on"]
    return result


def _load(path: Path) -> dict[str, Any]:
    """Load a workflow file.

    Args:
        path: The path of the workflow file.

    Returns:
        The workflow.
    """
    workflow: dict[str, Any] = yaml.safe_load(path.read_text())
    return workflow


def test_workflow_files() -> None:
    """The workflows are `ci.yml`, `release.yml` and `scan.yml`."""
    names = {path.name: _load(path)["name"] for path in WORKFLOWS.iterdir()}
    assert names == {"ci.yml": "CI", "release.yml": "Release", "scan.yml": "Scan"}


def test_job_names_unique() -> None:
    """Job names are unique across all workflows (they name the checks)."""
    names = [
        job["name"]
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for job in _load(path)["jobs"].values()
    ]
    assert len(names) == len(set(names))


def test_gate_needs_all_jobs() -> None:
    """The gate of `ci.yml` (the required check) needs every other job.

    The exceptions, `NOT_IN_GATE`, are listed on purpose.
    """
    jobs = _load(WORKFLOWS / "ci.yml")["jobs"]
    gate = jobs[GATE]
    assert gate["name"] == "CI passed"
    assert gate["if"] == "always()"
    assert sorted(gate["needs"]) == sorted(set(jobs) - {GATE} - NOT_IN_GATE)


def test_gated_jobs_run_on_edits() -> None:
    """The jobs that the gate needs don't skip edits of pull requests.

    A run for an edit reports the gate for the head commit, so a job that it
    skipped would pass unchecked, e.g. after it failed in the run for the
    commit.
    """
    jobs = _load(WORKFLOWS / "ci.yml")["jobs"]
    for job_id in jobs[GATE]["needs"]:
        assert "edited" not in jobs[job_id].get("if", ""), job_id


@pytest.mark.parametrize(
    ("event", "notes", "passes", "level"),
    [
        pytest.param(
            "push", "Intro.\n\n## Fixes\n\n- A fix (#1, #2)\n", True, None, id="good"
        ),
        pytest.param("push", None, False, "error", id="missing"),
        pytest.param("pull_request", None, True, "warning", id="missing-pr"),
        pytest.param("push", "Intro. TODO\n", False, "error", id="todo"),
        pytest.param("push", "Intro. FIXME\n", False, "error", id="fixme"),
    ],
)
def test_readiness_notes(
    tmp_path: Path, event: str, notes: str | None, passes: bool, level: str | None
) -> None:
    """CI's release readiness reports missing or unfinished curated notes.

    For a version in `CITATION.cff` without a tag, missing notes are a
    finding (the release needs them): an error on pushes upstream, a warning
    on pull requests. The step's script runs with stand-ins for `git` (no
    tag) and the pin check (passes); `python` runs `scripts/release_notes.py`.

    Args:
        tmp_path: The working directory of the step.
        event: The event of the run.
        notes: The curated notes of the version, if any.
        passes: Whether the step passes.
        level: The level of the annotation expected, if any.
    """
    bash = shutil.which("bash")
    assert bash
    steps = _load(WORKFLOWS / "ci.yml")["jobs"]["readiness"]["steps"]
    script = {step["name"]: step for step in steps}["Check pins and release notes"][
        "run"
    ]
    (tmp_path / "CITATION.cff").write_text("cff-version: 1.2.0\nversion: 1.2.3\n")
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "release_notes.py", tmp_path / "scripts")
    (tmp_path / "scripts" / "check_release_pins.py").write_text("")
    if notes is not None:
        (tmp_path / "docs" / "releases").mkdir(parents=True)
        (tmp_path / "docs" / "releases" / "1.2.3.md").write_text(notes)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    stub = bin_dir / "git"
    stub.write_text("#!/usr/bin/env bash\n")
    stub.chmod(0o755)
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "EVENT": event,
            "SHA": SHA,
            "UPSTREAM": "true",
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if level is not None:
        assert f"::{level}" in result.stdout + result.stderr
    if notes is None:
        assert "docs/releases/1.2.3.md is missing" in result.stdout


def test_ci_concurrency() -> None:
    """Only a new head commit of a pull request cancels its CI runs.

    A run cancelled by a newer run on the same commit (e.g. for an edit of
    the description) leaves a failed gate as the newest result on the
    commit, which blocks the merge. So only the first attempt of a run for
    `synchronize` cancels runs in progress, and runs for pushes get a group
    of their own (see "Cancelled runs" in `actions/gate/README.md` of
    `elixir-cloud-aai/.github`).
    """
    concurrency = _load(WORKFLOWS / "ci.yml")["concurrency"]
    cancel = " ".join(concurrency["cancel-in-progress"].split())
    assert cancel == (
        "${{ github.event_name == 'pull_request'"
        " && github.event.action == 'synchronize'"
        " && github.run_attempt == 1 }}"
    )
    # The whole expression, so that no other branch can give pushes a shared
    # group (pushes first, by commit; edits that keep the title; the ref)
    group = " ".join(concurrency["group"].split())
    assert group == (
        "${{ github.workflow }}-${{ github.event_name == 'push' && github.sha"
        " || github.event.action == 'edited' && !github.event.changes.title"
        " && format('{0}-edited', github.ref) || github.ref }}"
    )


def test_tesk_job() -> None:
    """The TESK job serves what the config of proTES and the check expect.

    The job starts the cluster before TESK and proTES, and the node port of TESK
    is the port that proTES relays to and that the job checks.
    """
    job = _load(WORKFLOWS / "ci.yml")["jobs"]["integration-tesk"]
    tesk = ROOT / "tests" / "integration" / "tesk"
    assert "tests/integration/tesk/compose.yaml" in job["env"]["COMPOSE_FILE"]
    runs = [step["run"] for step in job["steps"] if "run" in step]
    install = next(i for i, run in enumerate(runs) if "tesk/install.sh" in run)
    assert any("k3s" in run for run in runs[:install])
    assert any("protes-worker" in run for run in runs[install + 1 :])
    values = yaml.safe_load((tesk / "values.yaml").read_text())
    backend = f"http://k3s:{values['service']['node_port']}"
    config = yaml.safe_load((tesk / "config.yaml").read_text())
    assert [item["url"] for item in config["custom"]["tes"]["backends"]] == [backend]
    assert any(backend in run for run in runs if "check.sh" in run)


def test_tesk_stuck_step() -> None:
    """The check of tasks stuck at TESK runs last, with a short limit.

    It restarts proTES and its worker with the overlay that `TESK_OVERLAY`
    names, on top of the TESK job's config, so the other checks run with the
    default limits.
    """
    job = _load(WORKFLOWS / "ci.yml")["jobs"]["integration-tesk"]
    tesk = ROOT / "tests" / "integration" / "tesk"
    steps = [step for step in job["steps"] if "run" in step]
    stuck = next(i for i, step in enumerate(steps) if "tesk/stuck.sh" in step["run"])
    assert "protes-worker" in steps[stuck]["run"]
    assert not any(
        script in step["run"]
        for step in steps[stuck + 1 :]
        for script in ("check.sh", "versions.sh", "stopped.sh")
    )
    overlay = yaml.safe_load((tesk / steps[stuck]["env"]["TESK_OVERLAY"]).read_text())
    polling = Polling(**overlay["custom"]["controllers"]["post_task"]["polling"])
    assert 0 < polling.max_queued_time <= 60
    compose = yaml.safe_load((tesk / "compose.yaml").read_text())
    for service in ("protes", "protes-worker"):
        value = compose["services"][service]["environment"]["FOCA_CONFIG_OVERLAY"]
        assert value.startswith("/integration/tesk/config.yaml")
        assert "${TESK_OVERLAY" in value


def _integration_configs() -> list[Path]:
    """Return the config overlays of the entries of the job `integration`.

    Returns:
        The paths of the files in `tests/integration/`, by entry of the matrix.
    """
    job = _load(WORKFLOWS / "ci.yml")["jobs"]["integration"]
    assert job["env"]["INTEGRATION_CONFIG"] == "${{ matrix.config }}"
    return [
        ROOT / "tests" / "integration" / entry["config"]
        for entry in job["strategy"]["matrix"]["include"]
    ]


def test_integration_plugins() -> None:
    """The job `integration` checks the opt-in plugins that add executors, last.

    The script restarts proTES with them, on top of the entry's config, so no
    other check may follow; both the app and the worker get the config and the
    key secret of the plugin store.
    """
    job = _load(WORKFLOWS / "ci.yml")["jobs"]["integration"]
    checks = [
        step["run"]
        for step in job["steps"]
        if re.search(r"tests/integration/\w+\.sh", step.get("run", ""))
    ]
    assert checks[-1] == 'tests/integration/plugins.sh "${API}"'
    override = yaml.safe_load(
        (ROOT / "tests" / "integration" / "plugins.yaml").read_text()
    )
    assert override["services"].keys() == {"protes", "protes-worker"}
    for service in override["services"].values():
        assert service["environment"]["FOCA_CONFIG_OVERLAY"] == (
            "/integration/${INTEGRATION_CONFIG:-config.yaml}"
            ":/integration/plugins.config.yaml"
        )
        assert service["environment"]["FOCA_PLUGINS_STORE_KEY_SECRET"]


def test_integration_matrix() -> None:
    """The job `integration` gets Funnel's TES version from a label and not.

    Its entries `label` (`config.yaml`) and `service info`
    (`config-service-info.yaml`) differ in the config overlay of proTES only,
    which `tests/integration/compose.yaml` takes from `INTEGRATION_CONFIG`
    (by default `config.yaml`), and the second file is the first without the
    label `tes.version` of Funnel, so that proTES reads its version from
    Funnel's service info.
    """
    job = _load(WORKFLOWS / "ci.yml")["jobs"]["integration"]
    assert job["name"] == "Integration (${{ matrix.version-from }})"
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"]["include"] == [
        {"version-from": "label", "config": "config.yaml"},
        {"version-from": "service info", "config": "config-service-info.yaml"},
    ]
    compose = yaml.safe_load(
        (ROOT / "tests" / "integration" / "compose.yaml").read_text()
    )
    for service in ("protes", "protes-worker"):
        overlay = compose["services"][service]["environment"]["FOCA_CONFIG_OVERLAY"]
        assert overlay == "/integration/${INTEGRATION_CONFIG:-config.yaml}"
    labeled_path, unlabeled_path = _integration_configs()
    labeled = yaml.safe_load(labeled_path.read_text())
    funnel = next(
        backend
        for backend in labeled["custom"]["tes"]["backends"]
        if backend["url"] == FUNNEL
    )
    assert funnel.pop("labels") == {"tes.version": "1.1"}
    assert yaml.safe_load(unlabeled_path.read_text()) == labeled


@pytest.mark.parametrize(
    ("job_id", "config_paths"),
    [
        ("integration", _integration_configs()),
        (
            "integration-tesk",
            [ROOT / "tests" / "integration" / "tesk" / "config.yaml"],
        ),
    ],
)
def test_integration_versions(job_id: str, config_paths: list[Path]) -> None:
    """Each integration job checks the TES version path of each of its backends.

    `tests/integration/versions.sh` runs once per backend of the job's config,
    with the version that proTES must find: that of the label `tes.version`,
    else the one that the backend reports (`REPORTED`, else TES 1.0). The
    steps are the same in every entry of the job's matrix, so each entry's
    config must give the same versions. No step overrides the final state of
    the task that ignores an executor's error, as it ends in `COMPLETE` on TES
    1.1.

    Args:
        job_id: The ID of the job in `ci.yml`.
        config_paths: The config overlays of proTES in the job, by entry.
    """
    job = _load(WORKFLOWS / "ci.yml")["jobs"][job_id]
    expected = []
    for path in config_paths:
        backends = yaml.safe_load(path.read_text())["custom"]["tes"]["backends"]
        expected.append(
            {
                backend["url"]: backend.get("labels", {}).get(
                    "tes.version", REPORTED.get(backend["url"], "1.0")
                )
                for backend in backends
            }
        )
    checked: dict[str, str] = {}
    for step in job["steps"]:
        args = shlex.split(step.get("run", ""))
        if args[:1] == ["tests/integration/versions.sh"]:
            # Arguments: API, backend URL, backend API path, TES version
            checked[args[2]] = args[4]
            # Runs unless the job is cancelled, and its failure fails the job
            assert step.get("if", "${{ !cancelled() }}") == "${{ !cancelled() }}"
            assert "continue-on-error" not in step
            assert "IGNORE_ERROR_STATE" not in step.get("env", {})
    for versions in expected:
        assert checked == versions, f"versions.sh steps of {job_id}: {checked}"


def test_integration_funnel_version() -> None:
    """The docs name the version of Funnel that the integration job runs.

    `tests/integration/compose.yaml` builds Funnel's image from the official
    one, pinned by tag and digest, as the final stage. The testing docs
    (`docs/development.md`) name that version, and the notes on TES
    implementations (`docs/configuration.md`) say that CI runs it and have notes on it.
    """
    compose = yaml.safe_load(
        (ROOT / "tests" / "integration" / "compose.yaml").read_text()
    )
    build = compose["services"]["funnel"]["build"]["dockerfile_inline"]
    stages = re.findall(r"^\s*FROM\s+(.+?)\s*$", build, flags=re.MULTILINE)
    assert stages, build
    pin = re.fullmatch(
        r"quay\.io/ohsu-comp-bio/funnel:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}",
        stages[-1],
    )
    assert pin, build
    version = pin[1]
    development = " ".join((ROOT / "docs" / "development.md").read_text().split())
    assert re.search(rf"\bFunnel {re.escape(version)}(?!\.?\d)", development)
    configuration = " ".join((ROOT / "docs" / "configuration.md").read_text().split())
    for pattern in (
        rf"CI runs tasks on real instances of Funnel {re.escape(version)}(?!\.?\d)",
        rf"\[Funnel\]\(https://github\.com/calypr/funnel\) {re.escape(version)}:",
    ):
        assert re.search(pattern, configuration), pattern


def test_verification_signer_workflow() -> None:
    """The verification commands name the workflow that signed the release.

    They are for the version in `CITATION.cff` (`{{ version }}`): releases up
    to 0.3.0 were signed by `release.yaml` of the repository `proTES`, later
    ones by `release.yml` of the repository `protes`. Fails on purpose once
    `CITATION.cff` has a later version, until the commands are updated.
    """
    match = re.search(
        r"^version:\s*[\"']?([^\"'\s]+)",
        (ROOT / "CITATION.cff").read_text(),
        flags=re.MULTILINE,
    )
    assert match
    version = Version(match[1])
    workflow = "release.yaml" if version <= LAST_RELEASE_YAML else "release.yml"
    repository = "proTES" if version <= LAST_RELEASE_PROTES else "protes"
    text = (ROOT / "docs" / "operations.md").read_text()
    signer = f"elixir-cloud-aai/{repository}/.github/workflows/{workflow}"
    # Every value of each option, so that none is skipped (the commands for
    # images of `dev` use regular expressions instead)
    values = {
        option: re.findall(rf"--{option} (\S+)", text)
        for option in ("repo", "signer-workflow", "certificate-identity")
    }
    assert values["repo"]
    assert set(values["repo"]) == {f"elixir-cloud-aai/{repository}"}
    assert values["signer-workflow"]
    assert set(values["signer-workflow"]) == {signer}
    assert values["certificate-identity"]
    assert set(values["certificate-identity"]) == {
        f"https://github.com/{signer}@refs/tags/v{{{{"
    }


def test_publish_condition() -> None:
    """`push` and `publish` run exactly where `PUBLISH` of `ci.yml` is "true".

    The gate allows them to be skipped only where `PUBLISH` is "false", and
    `scan` builds the image locally there, so the three must agree.
    """
    workflow = _load(WORKFLOWS / "ci.yml")
    publish = workflow["env"]["PUBLISH"]
    assert publish.startswith("${{ github.event_name == 'push' && ")
    jobs = workflow["jobs"]
    assert jobs["push"]["if"] == publish
    assert jobs["publish"]["if"] == publish


def test_upstream_owner() -> None:
    """`ci.yml` marks upstream runs by the owner `elixir-cloud-aai` only.

    A typo in, or an inverted, owner check would quietly change upstream runs
    (e.g., release readiness findings to warnings), so every check compares
    with `==`.
    """
    text = (WORKFLOWS / "ci.yml").read_text()
    checks = re.findall(r"github\.repository_owner\s*(\S+)\s*'([^']*)'", text)
    assert checks
    assert len(checks) == text.count("github.repository_owner")
    assert set(checks) == {("==", "elixir-cloud-aai")}


def test_gate_uses_shared_action() -> None:
    """The gate of `ci.yml` uses the shared `gate` action.

    It passes the results of all needed jobs, allows `title` to be skipped
    and `push` and `publish` only where `PUBLISH` is "false", and needs no
    permissions.
    """
    gate = _load(WORKFLOWS / "ci.yml")["jobs"][GATE]
    assert gate["permissions"] == {}
    (step,) = gate["steps"]
    assert step["uses"].startswith("elixir-cloud-aai/.github/actions/gate@")
    assert step["with"]["needs"] == "${{ toJSON(needs) }}"
    assert step["with"]["allow-skipped"] == (
        "${{ env.PUBLISH == 'false' && 'title push publish' || 'title' }}"
    )


def test_title_job() -> None:
    """The `title` job checks pull request titles with the shared action.

    It runs only on pull requests, needs no permissions, and `ci.yml` also
    runs when a pull request is edited.
    """
    workflow = _load(WORKFLOWS / "ci.yml")
    events = _events(workflow)
    assert "edited" in events["pull_request"]["types"]
    job = workflow["jobs"]["title"]
    assert job["name"] == "PR title"
    assert job["permissions"] == {}
    assert "github.event_name == 'pull_request'" in job["if"]
    (step,) = job["steps"]
    assert step["uses"].startswith("elixir-cloud-aai/.github/actions/pr-title@")


def test_shared_actions_pinned() -> None:
    """The shared actions of `elixir-cloud-aai/.github` are pinned to a commit.

    All pins name the same full commit SHA (bumped together), and no
    workflow uses a local copy of an action. The YAML drops
    comments, so the test below checks the release comments (`# vX.Y.Z`) in
    the files' text.
    """
    pinned = re.compile(r"elixir-cloud-aai/\.github/actions/[a-z-]+@([0-9a-f]{40})")
    shas: set[str] = set()
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job in _load(path)["jobs"].values():
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                assert not uses.startswith("./"), (path.name, uses)
                if uses.startswith("elixir-cloud-aai/.github/"):
                    match = pinned.fullmatch(uses)
                    assert match, (path.name, uses)
                    shas.add(match.group(1))
    assert len(shas) == 1


def test_shared_actions_release_comments() -> None:
    """Every pin of a shared action names its release in a comment.

    Dependabot bumps a pin `@<sha> # vX.Y.Z` to new releases only if the
    pinned commit carries a version tag, and updates the comment; all pins
    name the same release. Whether the commit is the release's commit isn't
    checked here (no network in the tests).
    """
    pin = re.compile(r"uses: elixir-cloud-aai/\.github/actions/[a-z-]+@\S+(.*)$")
    comment = re.compile(r" # (v\d+\.\d+\.\d+)")
    versions: set[str] = set()
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if match := pin.search(line):
                version = comment.fullmatch(match.group(1))
                assert version, (path.name, line.strip())
                versions.add(version.group(1))
    assert len(versions) == 1, versions


def test_release_chart_checked() -> None:
    """The release workflow checks the chart before attesting and signing it.

    `release-image` downloads the chart artifact, which any job of the run
    could replace, so it checks that `dist/` holds exactly the file that
    `prepare` packaged (its name and SHA-256, as outputs of `prepare`) before
    anything, the image included, is attested or signed. Only that file is
    attested and signed. The wiring and order of the steps are checked here,
    the script itself by `test_release_chart_check_runs`.
    """
    release = _load(WORKFLOWS / "release.yml")["jobs"]
    prepare = release["prepare"]
    assert prepare["outputs"]["chart_file"] == "${{ steps.chart.outputs.file }}"
    assert prepare["outputs"]["chart_sha256"] == "${{ steps.chart.outputs.sha256 }}"
    packaging = {step["name"]: step for step in prepare["steps"]}
    assert packaging["Package chart"]["id"] == "chart"
    # Re-runs of all jobs replace the chart, so its checksum is the new one
    assert packaging["Upload chart"]["with"]["overwrite"] is True
    steps = {step["name"]: step for step in release["release-image"]["steps"]}
    assert steps["Download chart"]["with"] == {"name": "chart", "path": "dist/"}
    check = steps["Check chart"]
    # A failed check stops the job
    assert "continue-on-error" not in check
    assert "if" not in check
    assert check["env"]["FILE"] == "${{ needs.prepare.outputs.chart_file }}"
    assert check["env"]["SHA256"] == "${{ needs.prepare.outputs.chart_sha256 }}"
    chart = "dist/${{ needs.prepare.outputs.chart_file }}"
    assert steps["Attest chart provenance"]["with"]["subject-path"] == chart
    assert steps["Sign chart"]["env"]["CHART"] == chart
    sign = steps["Sign chart"]["run"].splitlines()
    assert (
        sign[0] == 'cosign sign-blob --yes --bundle "${CHART}.sigstore.json" "${CHART}"'
    )
    names = list(steps)
    assert names.index("Download chart") < names.index("Check chart")
    # A rejected chart leaves the image (pushed untagged by `push`) without
    # GitHub attestation, signature and tags too
    assert names.index("Check chart") < names.index("Attest build provenance")
    assert names.index("Check chart") < names.index("Sign image")
    assert names.index("Check chart") < names.index("Attest chart provenance")
    assert names.index("Check chart") < names.index("Sign chart")
    assert names.index("Sign chart") < names.index("Upload chart signature")
    # A failed chart signature leaves no tagged image without a signed chart
    assert names.index("Upload chart signature") < names.index(
        "Check whether this is the highest release"
    )
    assert names.index("Upload chart signature") < names.index("Tag image")


def test_release_chart_signature_passed() -> None:
    """`publish` attaches exactly the chart and the bundle of `release-image`.

    `release-image` records the SHA-256 of the chart's Sigstore bundle and
    uploads the bundle as the artifact `chart-signature`; `publish` downloads
    it (in releases; dry runs sign nothing) next to the chart and checks
    both, the script by `test_publish_chart_check_runs`.
    """
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    release_image = jobs["release-image"]
    assert release_image["outputs"]["chart_bundle_sha256"] == (
        "${{ steps.sign-chart.outputs.sha256 }}"
    )
    steps = _release_steps("release-image")
    assert steps["Sign chart"]["id"] == "sign-chart"
    assert 'sha256sum "${CHART}.sigstore.json"' in steps["Sign chart"]["run"]
    upload = steps["Upload chart signature"]["with"]
    assert upload["name"] == "chart-signature"
    assert (
        upload["path"] == "dist/${{ needs.prepare.outputs.chart_file }}.sigstore.json"
    )
    assert upload["overwrite"] is True
    publish = _release_steps("publish")
    assert publish["Download chart"]["with"] == {"name": "chart", "path": "dist/"}
    download = publish["Download chart signature"]
    assert download["if"] == RELEASE
    assert download["with"] == {"name": "chart-signature", "path": "dist/"}
    check = publish["Check chart"]
    assert "if" not in check
    assert check["env"] == {
        "FILE": "${{ needs.prepare.outputs.chart_file }}",
        "SHA256": "${{ needs.prepare.outputs.chart_sha256 }}",
        "BUNDLE_SHA256": "${{ needs.release-image.outputs.chart_bundle_sha256 }}",
    }
    names = list(publish)
    assert names.index("Download chart signature") < names.index("Check chart")
    assert names.index("Check chart") < names.index("Create release")
    # The shared action attaches exactly these files (in releases)
    assets = publish["Create release"]["with"]["assets"].splitlines()
    assert assets == [
        "dist/${{ needs.prepare.outputs.chart_file }}",
        "dist/${{ needs.prepare.outputs.chart_file }}.sigstore.json",
    ]


def _shared_action(uses: str, name: str) -> bool:
    """Check whether a step uses a shared action of `elixir-cloud-aai/.github`.

    Args:
        uses: The `uses` of the step.
        name: The name of the action, e.g., `check-release`.

    Returns:
        Whether `uses` is the action pinned to a full commit SHA.
    """
    pattern = rf"elixir-cloud-aai/\.github/actions/{re.escape(name)}@[0-9a-f]{{40}}"
    return re.fullmatch(pattern, uses) is not None


def test_release_tag_checked_first() -> None:
    """The release tag is checked before any script of the tagged commit runs.

    The shared action `check-release` checks the tag (annotated, signature
    verified by GitHub, pointing to the commit of the run), the commit (on
    `main`, CI passed for a push of it to `dev`) and `CITATION.cff` from the
    GitHub API, in releases only; no script of the commit runs before it,
    and the scripts that run later get no token.
    """
    prepare = _load(WORKFLOWS / "release.yml")["jobs"]["prepare"]
    steps = {step["name"]: step for step in prepare["steps"]}
    # From the list, so that a second step of the same name is seen
    names = [step["name"] for step in prepare["steps"]]
    assert len(names) == len(steps)
    # Only the namespace check (no code of the commit), the checkout and
    # Python come first; Python with a fixed version only (no
    # `python-version-file` or cache, which read files of the commit)
    assert names[:4] == [
        "Check image namespace",
        "Check out repository",
        "Set up Python",
        "Check release tag and commit",
    ]
    assert set(steps["Set up Python"]["with"]) == {"python-version"}
    check = steps["Check release tag and commit"]
    assert _shared_action(check["uses"], "check-release")
    assert check["id"] == "release"
    assert check["if"] == RELEASE
    # The defaults: the tag and commit of the run, `main`, CI of `dev`, and
    # `CITATION.cff`; setuptools-scm takes the package version from the tag
    assert "with" not in check
    assert prepare["permissions"] == {"contents": "read", "actions": "read"}
    commit = steps["Determine release tag and commit"]
    assert commit["id"] == "commit"
    assert commit["env"]["SHA"] == "${{ steps.release.outputs.sha }}"
    assert "GH_TOKEN" not in commit["env"]
    for code in ("scripts/", "python", "./"):
        assert code not in commit["run"]
    assert prepare["outputs"]["sha"] == "${{ steps.commit.outputs.sha }}"
    assert prepare["outputs"]["tag"] == "${{ steps.commit.outputs.tag }}"
    assert "release_tag" not in prepare["outputs"]
    derive = steps["Derive release version"]
    assert derive["id"] == "version"
    assert "scripts/release_version.py outputs" in derive["run"]
    assert "GH_TOKEN" not in prepare.get("env", {})
    for name, step in steps.items():
        if "run" in step:
            assert "GH_TOKEN" not in step.get("env", {}), name
    assert names.index("Determine release tag and commit") < names.index(
        "Derive release version"
    )
    # The shared action checks CI, so `prepare` has no check of its own
    assert "Check that CI passed for the release commit" not in steps


def test_release_notes_checked_first() -> None:
    """`prepare` checks the curated notes and the repository before building.

    The notes must exist (the shared action `publish-release` needs them) and
    pass the repository's own check (`scripts/release_notes.py check`, which
    also rejects links to versions that move), in dry runs too; in releases,
    `publish-release` with `check-only` also checks them in its format, the
    tag and that no published release of the tag exists, with the inputs
    that `publish` passes.
    """
    prepare = _load(WORKFLOWS / "release.yml")["jobs"]["prepare"]
    steps = _release_steps("prepare")
    names = list(steps)
    notes = steps["Check release notes"]
    assert "if" not in notes
    assert "scripts/release_notes.py check" in notes["run"]
    shared = steps["Check release notes and repository"]
    assert _shared_action(shared["uses"], "publish-release")
    assert shared["if"] == RELEASE
    assert shared["with"] == {
        "notes": "docs/releases/${{ steps.version.outputs.version }}.md",
        "commit": "${{ steps.release.outputs.sha }}",
        "prerelease": "${{ steps.version.outputs.prerelease }}",
        "check-only": "true",
    }
    assert prepare["outputs"]["prerelease"] == (
        "${{ steps.version.outputs.prerelease }}"
    )
    publish = _release_steps("publish")["Create release"]
    assert _shared_action(publish["uses"], "publish-release")
    assert publish["if"] == RELEASE
    assert publish["with"]["notes"] == (
        "docs/releases/${{ needs.prepare.outputs.version }}.md"
    )
    assert publish["with"]["commit"] == "${{ needs.prepare.outputs.sha }}"
    assert publish["with"]["prerelease"] == "${{ needs.prepare.outputs.prerelease }}"
    assert "check-only" not in publish["with"]
    for later in ("Package chart", "Upload chart"):
        assert names.index("Check release notes") < names.index(later)
        assert names.index("Check release notes and repository") < names.index(later)


@pytest.mark.parametrize(
    ("notes", "passes"),
    [
        pytest.param("Intro.\n\n## Fixes\n\n- A fix (#1, #2)\n", True, id="good"),
        pytest.param(None, False, id="missing"),
        pytest.param("Intro. TODO\n\n## Fixes\n\n- A fix (#1, #2)\n", False, id="todo"),
        pytest.param(
            "Intro.\n\n## Fixes\n\n- A fix FIXME (#1, #2)\n", False, id="fixme"
        ),
        pytest.param("## Fixes\n\n- A fix (#1, #2)\n", False, id="no-intro"),
        pytest.param(
            "See [docs](https://protes.readthedocs.io/en/latest/).\n",
            False,
            id="unversioned-link",
        ),
    ],
)
def test_release_notes_check_runs(
    tmp_path: Path, notes: str | None, passes: bool
) -> None:
    """The notes check of `prepare` fails for missing or unfinished notes.

    The step's script runs as in `test_release_chart_check_runs`; `python`
    runs `scripts/release_notes.py`.

    Args:
        tmp_path: The working directory of the step.
        notes: The curated notes of the release, if any.
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash
    script = _release_steps("prepare")["Check release notes"]["run"]
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "release_notes.py", tmp_path / "scripts")
    if notes is not None:
        (tmp_path / "docs" / "releases").mkdir(parents=True)
        (tmp_path / "docs" / "releases" / "1.2.3.md").write_text(notes)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python").symlink_to(sys.executable)
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "VERSION": "1.2.3",
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if notes is None:
        assert "docs/releases/1.2.3.md" in result.stdout


def test_image_namespace_checked() -> None:
    """Releases of forks publish only to the fork's Docker Hub organization.

    The first step of `prepare`, in releases only, fails unless the run is
    upstream's (owner `elixir-cloud-aai`) or `DOCKERHUB_ORG` names another
    organization than upstream's, so that a test tag in a fork never pushes
    to `elixircloud` with credentials that may reach it. The script is
    tested by `test_image_namespace_check_runs`.
    """
    step = _release_steps("prepare")["Check image namespace"]
    assert step["if"] == RELEASE
    assert step["env"] == {
        "UPSTREAM": "${{ github.repository_owner == 'elixir-cloud-aai' }}",
        "DOCKERHUB_ORG": "${{ vars.DOCKERHUB_ORG }}",
    }


@pytest.mark.parametrize(
    ("upstream", "org", "passes"),
    [
        pytest.param("true", "", True, id="upstream"),
        pytest.param("true", "elixircloud", True, id="upstream-org"),
        pytest.param("false", "", False, id="fork-default"),
        pytest.param("false", "elixircloud", False, id="fork-upstream-org"),
        pytest.param("false", "someone", True, id="fork-own-org"),
    ],
)
def test_image_namespace_check_runs(
    tmp_path: Path, upstream: str, org: str, passes: bool
) -> None:
    """The namespace check passes upstream and for forks with their own org.

    Args:
        tmp_path: The working directory of the step.
        upstream: Whether the run is upstream's (`true` or `false`).
        org: The value of `DOCKERHUB_ORG` (empty if unset).
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash
    script = _release_steps("prepare")["Check image namespace"]["run"]
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**os.environ, "UPSTREAM": upstream, "DOCKERHUB_ORG": org},
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if not passes:
        assert "::error::" in result.stdout


@pytest.mark.parametrize(
    ("extra", "rename", "tamper", "empty", "file", "sha256", "passes"),
    [
        pytest.param(None, None, False, False, CHART, None, True, id="good"),
        pytest.param(None, None, True, False, CHART, None, False, id="wrong-hash"),
        # Sorts before the chart
        pytest.param("other.tgz", None, False, False, CHART, None, False, id="extra"),
        # Sorts after the chart, so only the count rejects it
        pytest.param("zzz", None, False, False, CHART, None, False, id="extra-after"),
        pytest.param(".hidden", None, False, False, CHART, None, False, id="hidden"),
        pytest.param(
            None, "protes-9.9.9.tgz", False, False, CHART, None, False, id="renamed"
        ),
        pytest.param(None, None, False, True, CHART, None, False, id="empty"),
        pytest.param(None, None, False, False, "../x.tgz", None, False, id="bad-name"),
        pytest.param(
            None,
            "protes-1.tar",
            False,
            False,
            "protes-1.tar",
            None,
            False,
            id="not-tgz",
        ),
        pytest.param(None, None, False, False, CHART, "abc", False, id="bad-hash"),
        pytest.param(None, None, False, False, CHART, "", False, id="no-hash"),
        pytest.param(None, None, False, False, CHART, "A" * 64, False, id="upper-hash"),
    ],
)
def test_release_chart_check_runs(
    tmp_path: Path,
    extra: str | None,
    rename: str | None,
    tamper: bool,
    empty: bool,
    file: str,
    sha256: str | None,
    passes: bool,
) -> None:
    """The chart check of `release-image` passes only for the chart of `prepare`.

    The step's script runs with the options of GitHub's default shell for
    steps without `shell:` (`bash -e`, no `pipefail`) in a directory whose
    `dist/` holds the downloaded artifact. It needs `bash`
    and GNU `sha256sum`, as on the GitHub runners.

    Args:
        tmp_path: The working directory of the step.
        extra: A file added to the artifact, if any.
        rename: The name the chart is renamed to in the artifact, if any.
        tamper: Whether the chart's content is changed after packaging.
        empty: Whether the artifact holds no file at all.
        file: The chart file name output by `prepare`.
        sha256: The checksum output by `prepare` (that of the chart if None).
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash
    steps = _load(WORKFLOWS / "release.yml")["jobs"]["release-image"]["steps"]
    script = {step["name"]: step for step in steps}["Check chart"]["run"]
    dist = tmp_path / "dist"
    dist.mkdir()
    chart = dist / CHART
    chart.write_bytes(b"chart")
    digest = hashlib.sha256(chart.read_bytes()).hexdigest()
    if tamper:
        chart.write_bytes(b"other chart")
    if rename:
        chart.rename(dist / rename)
    if extra:
        (dist / extra).write_bytes(b"extra")
    if empty:
        chart.unlink()
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "FILE": file,
            "SHA256": digest if sha256 is None else sha256,
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("dry_run", "bundle", "extra", "tamper", "bundle_sha256", "passes"),
    [
        pytest.param(False, True, None, False, None, True, id="release"),
        pytest.param(False, True, None, "chart", None, False, id="tampered-chart"),
        pytest.param(True, False, None, "chart", "", False, id="dry-run-tampered"),
        pytest.param(False, False, None, False, None, False, id="no-bundle"),
        pytest.param(False, True, None, "bundle", None, False, id="tampered-bundle"),
        pytest.param(False, True, None, False, "", False, id="no-bundle-hash"),
        pytest.param(False, True, None, False, "abc", False, id="bad-bundle-hash"),
        pytest.param(False, True, "zzz", False, None, False, id="extra"),
        # As many files as expected, but another one than the bundle
        pytest.param(False, False, f"{CHART}.x", False, None, False, id="other"),
        pytest.param(True, False, None, False, "", True, id="dry-run"),
        pytest.param(True, True, None, False, None, False, id="dry-run-bundle"),
        pytest.param(True, False, ".hidden", False, "", False, id="dry-run-extra"),
    ],
)
def test_publish_chart_check_runs(
    tmp_path: Path,
    dry_run: bool,
    bundle: bool,
    extra: str | None,
    tamper: str | None,
    bundle_sha256: str | None,
    passes: bool,
) -> None:
    """The chart check of `publish` passes only for the files to attach.

    Releases attach exactly the chart of `prepare` and its Sigstore bundle
    from `release-image`, dry runs only the chart; the step's script runs as
    in `test_release_chart_check_runs`.

    Args:
        tmp_path: The working directory of the step.
        dry_run: Whether the run is a dry run.
        bundle: Whether `dist/` holds the chart's bundle.
        extra: A file added to `dist/`, if any.
        tamper: The file changed after `prepare` packaged the chart and
            `release-image` signed it (`chart` or `bundle`), if any.
        bundle_sha256: The checksum output by `release-image` (that of the
            bundle if None).
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash
    script = _release_steps("publish")["Check chart"]["run"]
    dist = tmp_path / "dist"
    dist.mkdir()
    chart = dist / CHART
    chart.write_bytes(b"chart")
    signature = dist / f"{CHART}.sigstore.json"
    signature.write_bytes(b"bundle")
    digest = hashlib.sha256(b"bundle").hexdigest()
    if tamper == "bundle":
        signature.write_bytes(b"other bundle")
    if tamper == "chart":
        chart.write_bytes(b"other chart")
    if not bundle:
        signature.unlink()
    if extra:
        (dist / extra).write_bytes(b"extra")
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "DRY_RUN": "true" if dry_run else "false",
            "FILE": CHART,
            "SHA256": hashlib.sha256(b"chart").hexdigest(),
            "BUNDLE_SHA256": digest if bundle_sha256 is None else bundle_sha256,
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr


def test_version_tag_checked_first() -> None:
    """A re-run of all jobs never moves the version tag of the image.

    `release-image` checks the image tag `X.Y.Z` right after the chart,
    before it logs in to Docker Hub, attests, signs or tags anything: a tag
    of another digest (e.g., after a re-run of all jobs, which builds a new
    one) fails the job, so that a released image never changes. A published
    GitHub release of the tag already fails `prepare` (`publish-release`
    with `check-only`). The script is tested by
    `test_version_tag_check_runs`.
    """
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    release_image = jobs["release-image"]
    steps = _release_steps("release-image")
    names = list(steps)
    check = steps["Check the version tag"]
    assert "if" not in check
    assert "continue-on-error" not in check
    assert '"${IMAGE_REF}:${VERSION}"' in check["run"]
    assert "RELEASE_TAG" not in release_image["env"]
    assert "Check release state" not in steps
    assert names.index("Check chart") < names.index("Check the version tag")
    for later in (
        "Log in to Docker Hub",
        "Attest build provenance",
        "Sign image",
        "Tag image",
        "Attest chart provenance",
        "Sign chart",
    ):
        assert names.index("Check the version tag") < names.index(later), later


@pytest.mark.parametrize(
    ("inspect", "passes"),
    [
        pytest.param("not-found", True, id="untagged"),
        pytest.param(DIGEST, True, id="rerun-failed-jobs"),
        pytest.param(OTHER_DIGEST, False, id="new-digest"),
        pytest.param("error", False, id="registry-error"),
    ],
)
def test_version_tag_check_runs(tmp_path: Path, inspect: str, passes: bool) -> None:
    """The version tag check passes only for no tag or a tag of the digest.

    The step's script runs as in `test_release_chart_check_runs`, with a
    stand-in for `docker` (the digest of the image tag); `jq` is needed, as
    on the GitHub runners.

    Args:
        tmp_path: The working directory of the step.
        inspect: What inspecting the image tag gives: `not-found`, the
            digest it points to, or `error` (e.g., a rate limit).
        passes: Whether the check passes.
    """
    bash = shutil.which("bash")
    assert bash and shutil.which("jq")
    script = _release_steps("release-image")["Check the version tag"]["run"]
    (tmp_path / "manifest.json").write_text(json.dumps({"digest": inspect}))
    if inspect == "not-found":
        answer = (
            'echo "ERROR: docker.io/elixircloud/protes:1.2.3: not found" >&2; exit 1'
        )
    elif inspect == "error":
        answer = 'echo "ERROR: toomanyrequests: rate limit" >&2; exit 1'
    else:
        answer = f'cat "{tmp_path}/manifest.json"'
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        '[[ "$*" == "buildx imagetools inspect $IMAGE_REF:1.2.3 '
        '--format {{ json .Manifest }}" ]] || exit 2\n'
        f"{answer}\n"
    )
    stub.chmod(0o755)
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "VERSION": "1.2.3",
            "DIGEST": DIGEST,
            "IMAGE_REF": "docker.io/elixircloud/protes",
        },
        check=False,
    )
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if inspect == OTHER_DIGEST:
        assert f"points to {OTHER_DIGEST}" in result.stdout
        assert "release a new patch version" in result.stdout
    if inspect == "error":
        assert "rate limit" in result.stdout


# Conditions of the steps of the release workflow: tag pushes (releases), and
# all other events (dry runs)
RELEASE = "github.event_name == 'push'"
DRY_RUN = "github.event_name != 'push'"
# The jobs of the release workflow that may sign: the only ones that attest
# or sign, with the signing identity (`id-token: write`) and the Docker Hub
# credentials, as the jobs that sign in `ci.yml`; they run in releases only
RELEASE_JOBS = {"release-image"}
# The condition of `notify`, which registers the image at Pubgrade once the
# repository is registered there: the organization variable `PUBGRADE_URL`
# alone gates nothing, so the repository variable `PUBGRADE_REPOSITORY_ID`
# must be set too (with a secret of the `release` environment, but no
# signing identity)
NOTIFY_IF = RELEASE + " && vars.PUBGRADE_URL != '' && vars.PUBGRADE_REPOSITORY_ID != ''"
# All jobs that run for tag pushes only, with their conditions: the signing
# jobs (`RELEASE_JOBS`) and `notify`
TAG_PUSH_JOB_IFS = {**dict.fromkeys(RELEASE_JOBS, RELEASE), "notify": NOTIFY_IF}
# The steps of the other jobs that use the Docker Hub credentials, the
# signature or the tag, or create the GitHub release: in releases only
RELEASE_ONLY = {
    "prepare": [
        "Check image namespace",
        "Check release tag and commit",
        "Check release notes and repository",
    ],
    "push": ["Log in to Docker Hub"],
    "publish": ["Download chart signature", "Create release"],
}
# A release commit, for the scripts of the release workflow
SHA = "c" * 40


def _release_steps(job_id: str) -> dict[str, dict[str, Any]]:
    """Get the steps of a job of the release workflow by name.

    Args:
        job_id: The ID of the job.

    Returns:
        The steps of the job, by name (which are unique).
    """
    steps = _load(WORKFLOWS / "release.yml")["jobs"][job_id]["steps"]
    named = {step["name"]: step for step in steps}
    assert len(named) == len(steps)
    return named


def test_release_triggers() -> None:
    """Releases run for version tags, dry runs on demand and on changes.

    Dry runs run for `workflow_dispatch` (with an optional version) and for
    pull requests that change the release workflow, its scripts or the
    release metadata; their mode follows from the event, never from an
    input.
    """
    workflow = _load(WORKFLOWS / "release.yml")
    events = _events(workflow)
    assert set(events) == {"push", "workflow_dispatch", "pull_request"}
    assert events["push"] == {"tags": ["v*"]}
    # No inputs: the version is the one in `CITATION.cff`
    assert not events["workflow_dispatch"]
    paths = events["pull_request"]["paths"]
    assert ".github/workflows/release.yml" in paths
    assert "scripts/release_*.py" in paths
    assert "CITATION.cff" in paths
    assert "docs/releases/**" in paths
    assert "deployment/**" in paths
    for path in paths:
        if "*" not in path:
            assert (ROOT / path).exists(), path
    assert workflow["env"]["DRY_RUN"] == "${{ " + DRY_RUN + " }}"
    # Pull requests from forks are skipped: forks test with a test tag
    prepare = workflow["jobs"]["prepare"]
    assert "head.repo.full_name == github.repository" in prepare["if"]


def test_dry_run_environment() -> None:
    """Dry runs never enter the `release` environment.

    Only `push`, `release-image` and `notify` run in an environment,
    `release`, and only for tag pushes (`release-image` and `notify` run for
    tag pushes only).
    """
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    environments = {
        job_id: job["environment"]
        for job_id, job in jobs.items()
        if "environment" in job
    }
    assert set(environments) == {"push", "release-image", "notify"}
    assert environments["push"] == "${{ " + RELEASE + " && 'release' || '' }}"
    assert environments["release-image"]["name"] == "release"
    assert environments["notify"] == "release"
    for job_id, condition in TAG_PUSH_JOB_IFS.items():
        assert jobs[job_id]["if"] == condition, job_id


def test_dry_run_skips_release_steps() -> None:
    """Dry runs don't log in to Docker Hub, attest or sign.

    The jobs and steps that do run for tag pushes only, and no other step of
    any job uses a secret or attests or signs.
    """
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    for job_id, job in jobs.items():
        if job_id in TAG_PUSH_JOB_IFS:
            assert job["if"] == TAG_PUSH_JOB_IFS[job_id], job_id
            continue
        # Nothing that all steps of the job inherit
        settings = {key: value for key, value in job.items() if key != "steps"}
        assert "secrets." not in yaml.safe_dump(settings), job_id
        names = RELEASE_ONLY.get(job_id, [])
        steps = _release_steps(job_id)
        for name in names:
            assert steps[name]["if"] == RELEASE, (job_id, name)
        for name, step in steps.items():
            if name in names:
                continue
            text = yaml.safe_dump(step)
            assert "secrets." not in text, (job_id, name)
            assert "attest-build-provenance" not in text, (job_id, name)
            assert "cosign sign" not in text, (job_id, name)


def test_dry_run_permissions() -> None:
    """Dry runs never get the signing identity or attestation permission.

    As in `ci.yml`, where only jobs for pushes sign, only the release-only
    jobs (`RELEASE_JOBS`) may request `id-token: write` or `attestations:
    write`. The only other write permission is `contents: write` of
    `publish`, for the GitHub release (whose step runs in releases only).
    """
    workflow = _load(WORKFLOWS / "release.yml")
    assert workflow["permissions"] == {"contents": "read"}
    for job_id, job in workflow["jobs"].items():
        permissions = job["permissions"]
        signs = {"id-token", "attestations"} & {
            scope for scope, level in permissions.items() if level == "write"
        }
        assert bool(signs) == (job_id in RELEASE_JOBS), job_id
        if job_id not in RELEASE_JOBS and job_id != "publish":
            assert "write" not in permissions.values(), job_id
    assert workflow["jobs"]["publish"]["permissions"] == {"contents": "write"}
    assert workflow["jobs"]["release-image"]["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }


def test_publish_after_release_image() -> None:
    """`publish` runs after `release-image`, or without it in dry runs only.

    `release-image` runs for tag pushes only, so `publish` needs a condition
    to run when it was skipped; in releases it needs its success. Releases
    are published one at a time (a concurrency group of their own, which
    dry runs don't share), so that the latest release is decided in order;
    the shared action decides it. Dry runs decide `latest` for the image
    tags on the runner with the step of `release-image`.
    """
    publish = _load(WORKFLOWS / "release.yml")["jobs"]["publish"]
    assert publish["needs"] == ["prepare", "push", "scan", "release-image"]
    condition = " ".join(publish["if"].split())
    assert condition == (
        "!cancelled() && needs.scan.result == 'success'"
        " && (needs.release-image.result == 'success'"
        " || (" + DRY_RUN + " && needs.release-image.result == 'skipped'))"
    )
    assert "environment" not in publish
    assert publish["concurrency"] == {
        "group": (
            "${{ github.workflow }}-publish-release"
            "${{ " + DRY_RUN + " && format('-{0}', github.ref) || '' }}"
        ),
        "cancel-in-progress": False,
    }
    steps = _release_steps("publish")
    assert "env" not in steps["Create release"]
    latest = steps["Check whether this is the highest release"]
    assert latest["if"] == DRY_RUN
    assert {**latest, "if": None} == {
        **_release_steps("release-image")[latest["name"]],
        "if": None,
    }


def test_notify_job() -> None:
    """`notify` registers the tagged image at Pubgrade, once registered there.

    It runs after `release-image`, which tags the image `X.Y.Z` that the
    sidecars pull, for tag pushes where the variables `PUBGRADE_URL`
    (organization) and `PUBGRADE_REPOSITORY_ID` (repository) are both set,
    in the `release` environment (secret `PUBGRADE_TOKEN`), without
    permissions, with Pubgrade's action pinned to the commit of a release.
    `publish` doesn't wait for it.
    """
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    notify = jobs["notify"]
    assert notify["name"] == "Notify Pubgrade"
    assert notify["needs"] == ["prepare", "release-image"]
    assert notify["if"] == NOTIFY_IF
    assert notify["environment"] == "release"
    assert notify["permissions"] == {}
    (step,) = notify["steps"]
    assert re.fullmatch(
        r"elixir-cloud-aai/Pubgrade/actions/notify@[0-9a-f]{40}", step["uses"]
    )
    assert step["with"] == {
        "url": "${{ vars.PUBGRADE_URL }}",
        "repository-id": "${{ vars.PUBGRADE_REPOSITORY_ID }}",
        "token": "${{ secrets.PUBGRADE_TOKEN }}",
        "image": (
            "${{ vars.DOCKERHUB_ORG || 'elixircloud' }}/protes:"
            "${{ needs.prepare.outputs.version }}"
        ),
        "git-tag": "${{ github.ref_name }}",
    }
    # Dependabot updates pins that name their release; the YAML drops
    # comments, so the file's text is searched
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert re.search(
        re.escape(step["uses"]) + r" # v\d+\.\d+\.\d+$", text, re.MULTILINE
    )
    assert "notify" not in jobs["publish"]["needs"]


def test_dry_run_image_ref() -> None:
    """Images are pushed, scanned and tagged at `IMAGE_REF`.

    For tag pushes it is the published image (`IMAGE_NAME`, which the chart
    names in dry runs too), otherwise the registry on the runner. Every step
    that reaches the registry uses it, and dry runs start the registry, with
    the storage of `push`, in each of these jobs.
    """
    workflow = _load(WORKFLOWS / "release.yml")
    env = workflow["env"]
    published = "docker.io/${{ vars.DOCKERHUB_ORG || 'elixircloud' }}/protes"
    assert env["IMAGE_NAME"] == published
    assert env["IMAGE_REF"] == (
        "${{ " + RELEASE + " && format('docker.io/{0}/protes', "
        "vars.DOCKERHUB_ORG || 'elixircloud') || 'localhost:5000/protes' }}"
    )
    assert re.fullmatch(
        r"docker\.io/library/registry@sha256:[0-9a-f]{64}", env["REGISTRY_IMAGE"]
    )
    push = _release_steps("push")
    build = push["Build and push image by digest"]["with"]["outputs"]
    assert build.startswith("type=image,name=${{ env.IMAGE_REF }},push-by-digest=true")
    assert push["Check app version of image"]["env"]["IMAGE"].startswith(
        "${{ env.IMAGE_REF }}@"
    )
    scan = _release_steps("scan")
    assert scan["Scan image"]["with"]["image"].startswith("${{ env.IMAGE_REF }}@")
    release_image = _release_steps("release-image")
    assert "${IMAGE_NAME}" not in release_image["Tag image"]["run"]
    assert '"${IMAGE_REF}@${DIGEST}"' in release_image["Tag image"]["run"]
    sign = release_image["Sign image"]["run"]
    assert sign == 'cosign sign --yes "${IMAGE_REF}@${DIGEST}"'
    # Dry runs, which skip `release-image`, decide `latest` and tag the image
    # in `publish`, with the same steps
    publish = _release_steps("publish")
    assert publish["Tag image"]["if"] == DRY_RUN
    assert {**publish["Tag image"], "if": None} == {
        **release_image["Tag image"],
        "if": None,
    }
    names = list(publish)
    assert names.index("Start local registry") < names.index("Tag image")
    assert names.index("Tag image") < names.index("Create release")
    start = push["Start local registry"]
    assert start["if"] == DRY_RUN
    for job_id in ("scan", "publish"):
        steps = _release_steps(job_id)
        assert steps["Start local registry"] == start, job_id
        download = steps["Download local registry"]
        assert download["if"] == DRY_RUN
        assert download["with"]["name"] == "registry"
        assert download["with"]["path"] == "${{ runner.temp }}/registry"
        names = list(steps)
        assert names.index("Download local registry") < names.index(
            "Start local registry"
        )
    upload = push["Upload local registry"]
    assert upload["if"] == DRY_RUN
    assert upload["with"]["name"] == "registry"
    assert upload["with"]["path"] == "${{ runner.temp }}/registry"
    # The directory that the registry stores its data in
    assert '"${RUNNER_TEMP}/registry:/var/lib/registry"' in start["run"]
    names = list(push)
    assert names.index("Check app version of image") < names.index(
        "Stop local registry"
    )
    assert names.index("Stop local registry") < names.index("Upload local registry")


def _run_tag_step(
    tmp_path: Path, citation: str, *, dry_run: bool = True, sha: str = SHA
) -> subprocess.CompletedProcess[str]:
    """Run the step of `prepare` that determines the release tag and commit.

    Args:
        tmp_path: The working directory of the step (a Git repository).
        citation: The version in `CITATION.cff`.
        dry_run: Whether the run is a dry run.
        sha: The commit output by `check-release` (empty in dry runs).

    Returns:
        The completed process; `GITHUB_OUTPUT` is `tmp_path / "output"`.
    """
    bash = shutil.which("bash")
    assert bash and shutil.which("yq") and shutil.which("git")
    script = _release_steps("prepare")["Determine release tag and commit"]["run"]
    (tmp_path / "CITATION.cff").write_text(f"cff-version: 1.2.0\nversion: {citation}\n")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
    git += ["-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True)  # noqa: S603
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "c"], check=True)  # noqa: S603
    return subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [bash, "--noprofile", "--norc", "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            **os.environ,
            "DRY_RUN": "true" if dry_run else "false",
            "TAG": "v9.9.9" if not dry_run else "dev",
            "SHA": "" if dry_run else sha,
            "GITHUB_OUTPUT": str(tmp_path / "output"),
        },
        check=False,
    )


def _outputs(tmp_path: Path) -> dict[str, str]:
    """Read the outputs that a step wrote to `GITHUB_OUTPUT`.

    Args:
        tmp_path: The working directory of the step.

    Returns:
        The outputs, by name.
    """
    lines = (tmp_path / "output").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines)


@pytest.mark.parametrize(
    ("citation", "tag"),
    [
        pytest.param("1.2.3", "v1.2.3", id="release"),
        pytest.param("2.0.0rc1", "v2.0.0rc1", id="pre-release"),
        pytest.param("X.Y.Z", None, id="no-version"),
        pytest.param("'1.2.3\n::warning::x'", None, id="injected"),
        pytest.param("v1.2.3", None, id="prefixed"),
    ],
)
def test_dry_run_tag(tmp_path: Path, citation: str, tag: str | None) -> None:
    """Dry runs take the version of `CITATION.cff` and the checked-out commit.

    The version tag is `v<version>`; invalid versions fail and aren't
    echoed. The tag checks of `check-release` are skipped.

    Args:
        tmp_path: The working directory of the step.
        citation: The version in `CITATION.cff` (YAML).
        tag: The expected version tag, or None if the step fails.
    """
    result = _run_tag_step(tmp_path, citation)
    assert (result.returncode == 0) == (tag is not None), result.stdout + result.stderr
    assert "::warning::x" not in result.stdout + result.stderr
    if tag is None:
        return
    output = _outputs(tmp_path)
    assert set(output) == {"tag", "sha"}
    assert output["tag"] == tag
    head = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    assert output["sha"] == head.stdout.strip()


@pytest.mark.parametrize(
    ("sha", "passes"),
    [
        pytest.param(SHA, True, id="checked"),
        pytest.param("", False, id="missing"),
        pytest.param("c" * 39, False, id="short"),
    ],
)
def test_release_tag(tmp_path: Path, sha: str, passes: bool) -> None:
    """Releases take the tag of the run and the commit that check-release checked.

    `CITATION.cff` isn't read (check-release checked it); a missing or
    invalid commit fails the step.

    Args:
        tmp_path: The working directory of the step.
        sha: The commit output by `check-release`.
        passes: Whether the step passes.
    """
    result = _run_tag_step(tmp_path, "X.Y.Z", dry_run=False, sha=sha)
    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    if passes:
        assert _outputs(tmp_path) == {"tag": "v9.9.9", "sha": sha}


def _credential_jobs() -> list[tuple[str, str, dict[str, Any]]]:
    """List the jobs that hold publishing credentials.

    These are the jobs of all workflows that run in an environment
    (`environment:`, which holds the Docker Hub secrets), use a Docker Hub
    secret directly, or may sign or write (`id-token`, `contents`,
    `packages` or `attestations` permission `write`, or `write-all`, also
    inherited from the workflow's permissions). No workflow passes a
    secret to all its jobs (workflow-level `env:`).

    Returns:
        The workflow file name, job ID and job of each such job.
    """
    jobs = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = _load(path)
        assert "secrets." not in yaml.safe_dump(workflow.get("env", {})), path
        for job_id, job in workflow["jobs"].items():
            # Jobs without permissions of their own inherit the workflow's
            permissions = job.get("permissions", workflow.get("permissions", {}))
            writes = permissions == "write-all" or (
                isinstance(permissions, dict)
                and any(
                    permissions.get(scope) == "write"
                    for scope in ("id-token", "contents", "packages", "attestations")
                )
            )
            if (
                "environment" in job
                or "secrets.DOCKERHUB" in yaml.safe_dump(job)
                or writes
            ):
                jobs.append((path.name, job_id, job))
    return jobs


def _commands(step: dict[str, Any]) -> list[str]:
    """Split the script of a step into commands.

    Args:
        step: A step of a job.

    Returns:
        The commands of the step's `run` script: its lines, with
        continuation lines joined, split at `;`, `&&`, `||` and `|`, with
        whitespace normalised.
    """
    lines = step.get("run", "").replace("\\\n", " ").splitlines()
    return [
        " ".join(command.split())
        for line in lines
        for command in re.split(r"&&|\|\||;|\|", line)
        if command.strip()
    ]


# pip (also `pip3`, `pip3.13`, `"<venv>/bin/pip"`, with global options and
# their values) commands that install or build packages; the latter runs
# their build backends
PIP = re.compile(r"\bpip[0-9.]*[\"']?(\s+\S+)*?\s+(install|wheel|download)\b")
# Other installers (uv also with global options before the subcommand),
# and builds that install build requirements
INSTALLERS = re.compile(
    r"\b(pipx|pipenv|easy_install|uvx|pip-sync|poetry|pdm|hatch|conda|mamba"
    r"|micromamba|uv(\s+\S+)*?\s+(pip|tool|sync|run|add|build|venv)"
    r"|python[0-9.]*\s+-m\s+build)\b"
)
# `uv sync`, also with options before the subcommand
UV_SYNC = re.compile(r"\buv\s+(\S+\s+)*?sync\b")
# The jobs of `ci.yml` that install the app's dependencies, with their extra
LOCKED_JOBS = {"lint": "dev", "test": "dev", "chart": "dev", "docs": "docs"}


def test_credential_jobs_found() -> None:
    """The jobs that publish images are found as credential jobs."""
    found = {(name, job_id) for name, job_id, _ in _credential_jobs()}
    assert {
        ("ci.yml", "push"),
        ("ci.yml", "publish"),
        ("release.yml", "push"),
        ("release.yml", "release-image"),
        ("release.yml", "publish"),
    } <= found


@pytest.mark.parametrize(
    ("command", "found"),
    [
        pytest.param("pip install foo", True, id="pip"),
        pytest.param("pip3.13 install foo", True, id="versioned"),
        pytest.param('"${VENV}/bin/pip" install foo', True, id="venv"),
        pytest.param("python -m pip wheel .", True, id="wheel"),
        pytest.param("pip download foo", True, id="download"),
        pytest.param("pip -q install foo", True, id="global-option"),
        pytest.param("pip --log pip.log install foo", True, id="option-value"),
        pytest.param("pip list", False, id="list"),
        pytest.param("echo pipeline install", False, id="other-word"),
    ],
)
def test_pip_pattern(command: str, found: bool) -> None:
    """The pattern finds pip commands that install or build packages.

    Args:
        command: A command.
        found: Whether the pattern finds it.
    """
    assert bool(PIP.search(command)) == found


@pytest.mark.parametrize(
    "command",
    [
        "pipx run foo",
        "pipenv install",
        "uv sync",
        "uv build",
        "python -m build",
        "poetry install",
        "conda install foo",
        "micromamba install foo",
        "uv --offline run pytest",
        "uv --directory x pip install foo",
    ],
)
def test_installers_pattern(command: str) -> None:
    """The pattern finds other installers and builds.

    Args:
        command: A command.
    """
    assert INSTALLERS.search(command)


def test_commands_split() -> None:
    """Commands chained on one line are checked one by one."""
    step = {"run": "pip install -r r.txt && pip install foo; echo a | tee b\n"}
    assert _commands(step) == [
        "pip install -r r.txt",
        "pip install foo",
        "echo a",
        "tee b",
    ]


@pytest.mark.parametrize(("job_id", "extra"), LOCKED_JOBS.items())
def test_jobs_on_lock(job_id: str, extra: str) -> None:
    """The jobs that install the app's dependencies install the locked ones.

    They run on the versions of `uv.lock`, so that pull requests that change
    only the lock (e.g., Dependabot's) are tested on it, with uv of a pinned
    `astral-sh/setup-uv`; no pip command installs anything.

    Args:
        job_id: The ID of the job.
        extra: The extra that the job installs.
    """
    job = _load(WORKFLOWS / "ci.yml")["jobs"][job_id]
    steps = {step.get("name"): step for step in job["steps"]}
    uv = steps["Set up uv"]
    assert re.fullmatch(r"astral-sh/setup-uv@[0-9a-f]{40}", uv["uses"])
    commands = _commands(steps["Install dependencies"])
    (sync,) = [shlex.split(command) for command in commands if UV_SYNC.search(command)]
    assert "--locked" in sync, (job_id, sync)
    assert "--frozen" not in sync, (job_id, sync)
    extras = {
        value
        for option, value in zip(sync, [*sync[1:], ""], strict=True)
        if option == "--extra"
    } | {
        token.removeprefix("--extra=") for token in sync if token.startswith("--extra=")
    }
    assert extras == {extra}, (job_id, sync)
    assert "--all-extras" not in sync, (job_id, sync)
    # Later steps run the tools of `.venv`
    assert 'echo "${PWD}/.venv/bin" >> "$GITHUB_PATH"' in commands, job_id
    names = list(steps)
    assert names.index("Set up Python") < names.index("Set up uv")
    assert names.index("Set up uv") < names.index("Install dependencies")


def test_lock_checked() -> None:
    """The lint job checks that the lock matches `pyproject.toml`."""
    steps = _load(WORKFLOWS / "ci.yml")["jobs"]["lint"]["steps"]
    names = [step.get("name") for step in steps]
    check = {step.get("name"): step for step in steps}["Check lock file"]
    assert _commands(check) == ["uv lock --check"]
    assert names.index("Check lock file") < names.index("Install dependencies")


def _allowed_install(command: str) -> bool:
    """Check whether a command of a job without credentials may install.

    Allowed are `uv sync --locked`, `pipx run` of a pinned tool (`--spec
    <name>==<version>`, e.g., cffconvert in `lint`, in its own environment)
    and `python -m build` (the build of the distributions in `lint`, with
    build requirements from the index, as the editable install of the app).

    Args:
        command: A command.

    Returns:
        Whether the command is allowed.
    """
    tokens = shlex.split(command)
    if UV_SYNC.search(command):
        # Locked, from the lock's sources and indexes only
        overrides = {"--frozen", "--no-sources", "--index", "--default-index"}
        overrides |= {"--index-url", "--extra-index-url", "--find-links"}
        return tokens[:3] == ["uv", "sync", "--locked"] and not any(
            token.split("=")[0] in overrides for token in tokens
        )
    if command.startswith("pipx run --spec "):
        return "==" in tokens[3]
    return command == "python -m build"


@pytest.mark.parametrize(
    ("command", "allowed"),
    [
        pytest.param("uv sync --locked --extra dev", True, id="sync-locked"),
        pytest.param("uv sync --extra dev", False, id="sync"),
        pytest.param("uv sync --locked --frozen", False, id="sync-frozen"),
        pytest.param("uv sync --locked --index-url=x", False, id="sync-index"),
        pytest.param("uv sync --locked --no-sources", False, id="sync-sources"),
        pytest.param("env X=1 uv sync --locked", False, id="sync-env"),
        pytest.param("uv --quiet sync --locked", False, id="sync-option"),
        pytest.param("pipx run --spec foo==1.0 foo", True, id="pipx-pinned"),
        pytest.param("pipx run --spec foo>=1 foo", False, id="pipx-range"),
        pytest.param("pipx run foo", False, id="pipx"),
        pytest.param("uvx ruff", False, id="uvx"),
        pytest.param("python -m build", True, id="build"),
    ],
)
def test_allowed_install(command: str, allowed: bool) -> None:
    """Only locked syncs, pinned `pipx run` and the build may install.

    Args:
        command: A command.
        allowed: Whether it is allowed.
    """
    assert _allowed_install(command) == allowed


def test_no_unlocked_installs() -> None:
    """No job without credentials installs Python packages but from the lock.

    No pip command installs anything there, and other installers are used
    only as `_allowed_install` allows. Jobs with publishing credentials are
    checked on their own.
    """
    credential = {(name, job_id) for name, job_id, _ in _credential_jobs()}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for job_id, job in _load(path)["jobs"].items():
            if (path.name, job_id) in credential:
                continue
            for step in job.get("steps", []):
                for command in _commands(step):
                    where = (path.name, job_id, step.get("name"), command)
                    assert not PIP.search(command), where
                    if INSTALLERS.search(command) or UV_SYNC.search(command):
                        assert _allowed_install(command), where


def test_uv_version_locked() -> None:
    """Every `astral-sh/setup-uv` step installs the uv locked in `uv.lock`.

    The action reads the version from the lock (`version-file`), where uv is
    a dev dependency; it fails if the lock has none. Dependabot bumps it
    with the other locked packages.
    """
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    assert [package for package in lock["package"] if package["name"] == "uv"]
    setups = [
        (path.name, job_id, step)
        for path in sorted(WORKFLOWS.glob("*.yml"))
        for job_id, job in _load(path)["jobs"].items()
        for step in job.get("steps", [])
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    assert setups
    for name, job_id, step in setups:
        assert step["with"] == {"version-file": "uv.lock"}, (name, job_id)


# The only options of an install in a job with credentials, besides `-r`
HASH_CHECKED = ["--require-hashes", "--only-binary", ":all:", "--no-deps"]


def test_credential_jobs_install_hash_checked() -> None:
    """Jobs with publishing credentials install Python packages hash-checked.

    A compromised release of a package installed unpinned would run code in
    a job that holds registry credentials. So every pip command there that
    installs or builds packages is a `pip install` of exported locked
    requirements (`-r`) with hash checks, as wheels only and without
    resolving anything else, and no other installer is used. Actions
    (`uses:`) are pinned by commit and not checked here.
    """
    for name, job_id, job in _credential_jobs():
        for step in job["steps"]:
            for command in _commands(step):
                where = (name, job_id, step.get("name"), command)
                assert not INSTALLERS.search(command), where
                assert not UV_SYNC.search(command), where
                if match := PIP.search(command):
                    assert match.group(2) == "install", where
                    # Exactly these options and one requirements file (no
                    # other files, packages or options)
                    options = shlex.split(command[match.end() :])
                    assert options.count("-r") == 1, where
                    file = options.index("-r")
                    assert options[file + 1].startswith("$"), where
                    rest = options[:file] + options[file + 2 :]
                    assert rest == HASH_CHECKED, where


def _derive_version() -> dict[str, Any]:
    """Get the step of the `push` job of `ci.yml` that derives the version.

    Returns:
        The step.
    """
    jobs = _load(WORKFLOWS / "ci.yml")["jobs"]
    names = [step["name"] for step in jobs["push"]["steps"]]
    # Unique, so that the order checked is that of the step returned
    assert len(names) == len(set(names))
    steps = dict(zip(names, jobs["push"]["steps"], strict=True))
    # Before the job logs in to Docker Hub
    assert names.index("Derive version") < names.index("Log in to Docker Hub")
    return steps["Derive version"]


def test_dev_version_from_locked_build_requirements() -> None:
    """The `push` job of `ci.yml` derives the version with the locked tools.

    setuptools-scm and its dependencies are the `build-system` group of
    `uv.lock`, exported by the uv image of the `Dockerfile` (pinned by
    digest) and run from the virtual environment they are installed into
    (with hash checks, see `test_credential_jobs_install_hash_checked`).
    """
    script = " ".join(_commands(_derive_version()))
    assert '"${uv_image}" export --frozen --only-group build-system' in script
    assert "--no-emit-project" in script
    assert "--network none" in script
    # pip installs exactly the exported requirements
    assert '--project /src > "${requirements}"' in script
    assert '--no-deps -r "${requirements}"' in script
    assert re.search(r"build-env/bin/python\"? -m setuptools_scm", script)


def test_dev_version_uv_image() -> None:
    """The step finds the uv image of the `Dockerfile`, with its digest.

    The step's `sed` command runs against the `Dockerfile`, as in the step
    (GNU `sed`, as on the GitHub runners).
    """
    sed = shutil.which("sed")
    assert sed
    (command,) = [
        command
        for command in _commands(_derive_version())
        if command.startswith('uv_image="$(sed ')
    ]
    args = shlex.split(command.removeprefix('uv_image="$(').removesuffix(')"'))
    assert args[0] == "sed"
    assert args[-1] == "Dockerfile"
    result = subprocess.run(  # noqa: S603 (fixed arguments, no shell)
        [sed, *args[1:]],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=True,
    )
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"^FROM (ghcr\.io/astral-sh/uv:\S+) AS uv$", dockerfile, re.M)
    assert match
    assert re.fullmatch(r"ghcr\.io/astral-sh/uv:[^@]+@sha256:[0-9a-f]{64}", match[1])
    assert result.stdout == match[1] + "\n"


def test_build_system_group() -> None:
    """The `build-system` group is `build-system.requires`, and locked."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    group = pyproject["dependency-groups"]["build-system"]
    assert group == pyproject["build-system"]["requires"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (project,) = [
        package for package in lock["package"] if package["name"] == "pro-tes"
    ]
    locked = [entry["name"] for entry in project["dev-dependencies"]["build-system"]]
    assert sorted(locked) == sorted(Requirement(spec).name for spec in group)

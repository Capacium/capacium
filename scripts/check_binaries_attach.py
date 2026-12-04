#!/usr/bin/env python3
"""Check that binaries.yml attaches to the GitHub destination alone.

Reads ``.github/workflows/binaries.yml`` (or ``--workflow PATH``) and
``.ops.yaml`` (or ``--ops-yaml PATH``) and exits 0 only when all of the
following hold:

- both attach jobs (``build`` and ``nfpm``) install the 3.8.0 ops-engine
  wheel from its release URL;
- each of those jobs grants ``contents: write``, so it can create the release
  on GitHub when it is absent and attach to it;
- each attach step passes the runner's built-in token as ``GH_MIRROR_TOKEN``,
  the credential variable the ``.ops.yaml`` GitHub destination declares, and
  never a repository or organisation secret;
- each attach step selects the GitHub destination alone
  (``--destination github:Capacium/capacium``), so the Forgejo destination is
  neither required nor contacted;
- the workflow references no ``secrets.*`` other than ``GITHUB_TOKEN`` and
  ``HOMEBREW_TAP_TOKEN``;
- ``.ops.yaml`` is byte-identical to v1.1.11 (its sha256 is unchanged);
- ``workflow_dispatch`` is a trigger with a required ``tag`` input, and the
  checkout steps, the package build step and both attach steps carry the same
  tag expression ``${{ github.event.inputs.tag || github.ref_name }}`` — a
  manual run for an existing tag uses that ref everywhere, and a pushed tag
  falls back to ``github.ref_name``.

Otherwise exits 1 naming the reason, or exits 2 when an input cannot be read:

- WorkflowUnreadableError: the workflow file is missing or not YAML
- OpsYamlUnreadableError: .ops.yaml is missing or not readable
- OpsYamlChangedError: .ops.yaml is not byte-identical to v1.1.11
- PushTriggerMissingError: binaries.yml no longer runs on a v* tag
- DispatchTriggerMissingError: no workflow_dispatch with a required tag input
- AttachJobMissingError: an attach job is gone
- JobPermissionsMissingError: an attach job does not grant contents: write
- WheelUrlMissingError: an attach job does not install the 3.8.0 wheel
- AttachStepMissingError: an attach job no longer runs the entry point
- MirrorTokenMissingError: an attach step does not pass GH_MIRROR_TOKEN from
  secrets.GITHUB_TOKEN
- DestinationSelectionError: an attach step does not select only the GitHub
  destination
- ForeignSecretError: the workflow references an unapproved secret
- TagExpressionMismatchError: checkout, build and attach do not share one tag
  expression

Usage::

    check_binaries_attach.py [--workflow PATH] [--ops-yaml PATH]
"""

import argparse
import hashlib
import re
import sys
from pathlib import Path

import yaml

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKFLOW = DEFAULT_ROOT / ".github" / "workflows" / "binaries.yml"
DEFAULT_OPS_YAML = DEFAULT_ROOT / ".ops.yaml"

ATTACH_JOBS = ("build", "nfpm")
WHEEL_URL = (
    "https://github.com/LangeVC/ops-engine/releases/download/"
    "v3.8.0/ops_engine-3.8.0-py3-none-any.whl"
)
GITHUB_DESTINATION = "github:Capacium/capacium"
ALLOWED_SECRETS = frozenset({"GITHUB_TOKEN", "HOMEBREW_TAP_TOKEN"})
ENTRY_POINT = "ops-engine-release-attach"

#: The tag expression every checkout, build and attach step must carry.
TAG_EXPRESSION = "github.event.inputs.tag||github.ref_name"

#: sha256 of ``.ops.yaml`` at v1.1.11 (c1a6d3890b65bf64a8e5ed8fd79cab2f7baca4ff).
OPS_YAML_SHA256 = (
    "0248c4952c781d87904724605da20c1e84c98ba3fe9575f81386533c08f85141"
)

SECRET_RE = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)")
EXPRESSION_RE = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
DESTINATION_RE = re.compile(r"--destination[ \t]+(\"[^\"]*\"|'[^']*'|\S+)")


class WorkflowUnreadableError(Exception):
    """The workflow file is missing or does not parse as YAML."""


class OpsYamlUnreadableError(Exception):
    """``.ops.yaml`` is missing or not readable."""


class OpsYamlChangedError(Exception):
    """``.ops.yaml`` is not byte-identical to v1.1.11."""


class PushTriggerMissingError(Exception):
    """binaries.yml no longer runs on the pushed tag."""


class DispatchTriggerMissingError(Exception):
    """No workflow_dispatch trigger with the required tag input."""


class AttachJobMissingError(Exception):
    """An attach job is gone."""


class JobPermissionsMissingError(Exception):
    """An attach job does not grant contents: write."""


class WheelUrlMissingError(Exception):
    """An attach job does not install the 3.8.0 wheel."""


class AttachStepMissingError(Exception):
    """An attach job no longer runs the entry point."""


class MirrorTokenMissingError(Exception):
    """An attach step does not pass GH_MIRROR_TOKEN from the built-in token."""


class DestinationSelectionError(Exception):
    """An attach step does not select only the GitHub destination."""


class ForeignSecretError(Exception):
    """The workflow references an unapproved secret."""


class TagExpressionMismatchError(Exception):
    """Checkout, build and attach do not share one tag expression."""


def _load_workflow(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WorkflowUnreadableError(
            "WorkflowUnreadableError: cannot read %s: %s" % (path, exc)
        ) from None
    try:
        workflow = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise WorkflowUnreadableError(
            "WorkflowUnreadableError: %s is not YAML: %s" % (path, exc)
        ) from None
    if not isinstance(workflow, dict):
        raise WorkflowUnreadableError(
            "WorkflowUnreadableError: %s is not a YAML mapping" % path
        )
    return workflow


def _triggers(workflow: dict) -> dict:
    """The ``on:`` block (PyYAML 1.1 maps a bare ``on`` key to ``True``)."""
    triggers = workflow.get("on", workflow.get(True))
    return triggers if isinstance(triggers, dict) else {}


def _steps(job: dict) -> list:
    return [step for step in (job.get("steps") or []) if isinstance(step, dict)]


def _strings(value):
    """Every string key and value in a parsed workflow, comments excluded."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                yield key
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _norm_expression(value) -> "str | None":
    """The ``${{ ... }}`` body with whitespace removed, or ``None``."""
    if not isinstance(value, str):
        return None
    match = EXPRESSION_RE.search(value)
    if not match:
        return None
    return re.sub(r"\s+", "", match.group(1))


def _run(step: dict) -> str:
    value = step.get("run")
    return value if isinstance(value, str) else ""


def _attach_step(job: dict):
    return next((step for step in _steps(job) if ENTRY_POINT in _run(step)), None)


def _checkout_step(job: dict):
    return next(
        (
            step
            for step in _steps(job)
            if "actions/checkout" in str(step.get("uses") or "")
        ),
        None,
    )


def _tag_expression(run: str) -> "str | None":
    for line in run.splitlines():
        if "--tag" in line:
            return _norm_expression(line)
    return None


def _env_value(job: dict, step: dict, key: str):
    for scope in (step.get("env"), job.get("env")):
        if isinstance(scope, dict) and key in scope:
            return scope[key]
    return None


def _check_trigger(workflow: dict) -> None:
    triggers = _triggers(workflow)
    push = triggers.get("push")
    tags = push.get("tags") if isinstance(push, dict) else None
    if isinstance(tags, str):
        tags = [tags]
    if not tags or not any(
        str(pattern).startswith("v") and "*" in str(pattern) for pattern in tags
    ):
        raise PushTriggerMissingError(
            "PushTriggerMissingError: binaries.yml no longer runs on a v* tag; "
            "the pushed-tag fallback is gone and nothing is built"
        )

    dispatch = triggers.get("workflow_dispatch")
    if not isinstance(dispatch, dict):
        raise DispatchTriggerMissingError(
            "DispatchTriggerMissingError: binaries.yml has no workflow_dispatch "
            "trigger, so an existing tag cannot be completed by a manual run"
        )
    inputs = dispatch.get("inputs")
    tag_input = inputs.get("tag") if isinstance(inputs, dict) else None
    if not isinstance(tag_input, dict) or tag_input.get("required") is not True:
        raise DispatchTriggerMissingError(
            "DispatchTriggerMissingError: workflow_dispatch has no required "
            "'tag' input, so a manual run cannot name the tag to complete"
        )


def _check_attach_job(job_name: str, job: dict) -> None:
    permissions = job.get("permissions")
    if not isinstance(permissions, dict) or permissions.get("contents") != "write":
        raise JobPermissionsMissingError(
            "JobPermissionsMissingError: job %r does not grant "
            "'contents: write'; it cannot create or attach to the GitHub "
            "release" % job_name
        )

    runs = "\n".join(_run(step) for step in _steps(job))
    if WHEEL_URL not in runs:
        raise WheelUrlMissingError(
            "WheelUrlMissingError: job %r does not install the 3.8.0 wheel "
            "from %s" % (job_name, WHEEL_URL)
        )

    attach = _attach_step(job)
    if attach is None:
        raise AttachStepMissingError(
            "AttachStepMissingError: job %r no longer runs %s"
            % (job_name, ENTRY_POINT)
        )

    token = _norm_expression(_env_value(job, attach, "GH_MIRROR_TOKEN"))
    if token != "secrets.GITHUB_TOKEN":
        raise MirrorTokenMissingError(
            "MirrorTokenMissingError: job %r does not pass GH_MIRROR_TOKEN from "
            "the built-in secrets.GITHUB_TOKEN (found %r)" % (job_name, token)
        )

    destinations = [
        value.strip("\"'") for value in DESTINATION_RE.findall(_run(attach))
    ]
    if destinations != [GITHUB_DESTINATION]:
        raise DestinationSelectionError(
            "DestinationSelectionError: job %r must select only %s "
            "(found %r)" % (job_name, GITHUB_DESTINATION, destinations)
        )


def _check_secrets(workflow: dict) -> None:
    for text in _strings(workflow):
        for name in SECRET_RE.findall(text):
            if name not in ALLOWED_SECRETS:
                raise ForeignSecretError(
                    "ForeignSecretError: the workflow references "
                    "secrets.%s; only %s are allowed, so no new secret is needed"
                    % (name, " and ".join(sorted(ALLOWED_SECRETS)))
                )


def _check_tag_expression(jobs: dict) -> None:
    """Checkout, the package build and both attach steps carry one expression."""
    for job_name in ATTACH_JOBS:
        checkout = _checkout_step(jobs[job_name])
        if checkout is None:
            raise TagExpressionMismatchError(
                "TagExpressionMismatchError: job %r has no checkout step"
                % job_name
            )
        reference = _norm_expression((checkout.get("with") or {}).get("ref"))
        if reference != TAG_EXPRESSION:
            raise TagExpressionMismatchError(
                "TagExpressionMismatchError: the checkout in job %r does not "
                "carry the shared tag expression %r (found %r)"
                % (job_name, TAG_EXPRESSION, reference)
            )

    build_step = next(
        (
            step
            for step in _steps(jobs["nfpm"])
            if str(step.get("name") or "").startswith("Build .deb")
        ),
        None,
    )
    if build_step is None:
        raise TagExpressionMismatchError(
            "TagExpressionMismatchError: the nfpm package build step is gone"
        )
    # The step keeps RELEASE_TAG pinned to the pushed ref for the packaging
    # contract; the tag a manual run names must reach the version it packages,
    # so TAG carries the shared expression.
    build_env = build_step.get("env")
    build_reference = (
        _norm_expression(build_env.get("TAG"))
        if isinstance(build_env, dict) else None
    )
    if build_reference != TAG_EXPRESSION:
        raise TagExpressionMismatchError(
            "TagExpressionMismatchError: the package build step does not carry "
            "the shared tag expression %r (found %r)"
            % (TAG_EXPRESSION, build_reference)
        )

    for job_name in ATTACH_JOBS:
        attach = _attach_step(jobs[job_name])
        reference = _tag_expression(_run(attach))
        if reference != TAG_EXPRESSION:
            raise TagExpressionMismatchError(
                "TagExpressionMismatchError: the attach step in job %r does not "
                "carry the shared tag expression %r (found %r)"
                % (job_name, TAG_EXPRESSION, reference)
            )


def _check_ops_yaml(path: Path) -> None:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise OpsYamlUnreadableError(
            "OpsYamlUnreadableError: cannot read %s: %s" % (path, exc)
        ) from None
    digest = hashlib.sha256(data).hexdigest()
    if digest != OPS_YAML_SHA256:
        raise OpsYamlChangedError(
            "OpsYamlChangedError: %s is not byte-identical to v1.1.11 "
            "(sha256 %s, expected %s); the destinations and secrets must not "
            "change" % (path, digest, OPS_YAML_SHA256)
        )


def check(workflow_path: Path, ops_yaml_path: Path) -> str:
    """Validate the workflow; return a short pass line or raise a named error."""
    workflow = _load_workflow(workflow_path)

    _check_trigger(workflow)

    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        raise WorkflowUnreadableError(
            "WorkflowUnreadableError: the workflow has no jobs mapping"
        )
    for job_name in ATTACH_JOBS:
        job = jobs.get(job_name)
        if not isinstance(job, dict):
            raise AttachJobMissingError(
                "AttachJobMissingError: binaries.yml has no %r job" % job_name
            )
        _check_attach_job(job_name, job)

    _check_secrets(workflow)
    _check_tag_expression(jobs)
    _check_ops_yaml(ops_yaml_path)

    return (
        "binaries.yml attaches to %s alone from jobs %s: the 3.8.0 wheel, "
        "contents: write, GH_MIRROR_TOKEN from secrets.GITHUB_TOKEN, no other "
        "secret, workflow_dispatch with a required tag input, one shared tag "
        "expression; .ops.yaml is byte-identical to v1.1.11"
        % (GITHUB_DESTINATION, ", ".join(ATTACH_JOBS))
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workflow", type=Path, default=DEFAULT_WORKFLOW,
        help="Workflow file to check (default: %(default)s)",
    )
    parser.add_argument(
        "--ops-yaml", type=Path, default=DEFAULT_OPS_YAML,
        help="Layer-3 config that must stay byte-identical (default: %(default)s)",
    )
    args = parser.parse_args(argv)

    try:
        print(check(args.workflow, args.ops_yaml))
        return 0
    except (WorkflowUnreadableError, OpsYamlUnreadableError) as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    except (
        OpsYamlChangedError,
        PushTriggerMissingError,
        DispatchTriggerMissingError,
        AttachJobMissingError,
        JobPermissionsMissingError,
        WheelUrlMissingError,
        AttachStepMissingError,
        MirrorTokenMissingError,
        DestinationSelectionError,
        ForeignSecretError,
        TagExpressionMismatchError,
    ) as exc:
        sys.stderr.write("%s\n" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())

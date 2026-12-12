"""Normalize a GitHub ``workflow_run`` webhook into FailureEvent fields.

A webhook carries GitHub's shape, which is large and GitHub-specific. We keep
only the handful of fields we triage on, in *our* names, so the rest of the
system never has to know it came from GitHub. When TeamCity is added later it
gets its own normalizer that returns the same dict shape.

The function returns ``None`` for anything that is not a *finished, failed*
run: a success, a cancellation, a run that is still in progress, or an event
that is not a ``workflow_run`` at all. Returning ``None`` is how the caller
knows "store the raw delivery for audit, but there is nothing to triage".
"""

# GitHub run conclusions we treat as a failure worth investigating.
# (success / cancelled / skipped / neutral are not triaged.)
_FAILED_CONCLUSIONS = {"failure", "timed_out"}


def normalize_workflow_run(event_type: str, payload: dict) -> dict | None:
    """Return FailureEvent keyword fields, or None if this is not a failure.

    Parameters
    ----------
    event_type:
        The value of GitHub's ``X-GitHub-Event`` header (e.g. ``workflow_run``).
    payload:
        The parsed JSON body of the webhook.
    """
    if event_type != "workflow_run":
        return None

    # GitHub sends workflow_run for requested/in_progress/completed. Only a
    # completed run has a final conclusion for us to act on.
    if payload.get("action") != "completed":
        return None

    run = payload.get("workflow_run") or {}
    if run.get("conclusion") not in _FAILED_CONCLUSIONS:
        return None

    repo = (payload.get("repository") or {}).get("full_name")
    run_id = run.get("id")
    if not repo or run_id is None:
        # A malformed payload we cannot key on; nothing safe to store as work.
        return None

    return {
        "repo": repo,
        "run_id": run_id,
        "run_attempt": run.get("run_attempt", 1),
        "workflow_name": run.get("name") or "",
        "head_sha": run.get("head_sha") or "",
        "branch": run.get("head_branch") or "",
        "conclusion": run.get("conclusion"),
    }

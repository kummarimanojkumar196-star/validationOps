"""Unit tests for the webhook normalizer. Pure functions, no DB or network.

The normalizer decides what becomes work: only a *finished, failed*
``workflow_run`` turns into FailureEvent fields; everything else returns None.
"""

from validationops.ingest.normalize import normalize_workflow_run


def _failed_run_payload() -> dict:
    return {
        "action": "completed",
        "workflow_run": {
            "id": 42,
            "run_attempt": 1,
            "name": "CI",
            "head_sha": "abc123",
            "head_branch": "main",
            "conclusion": "failure",
        },
        "repository": {"full_name": "acme/widgets"},
    }


def test_failed_run_is_normalized() -> None:
    fields = normalize_workflow_run("workflow_run", _failed_run_payload())
    assert fields == {
        "repo": "acme/widgets",
        "run_id": 42,
        "run_attempt": 1,
        "workflow_name": "CI",
        "head_sha": "abc123",
        "branch": "main",
        "conclusion": "failure",
    }


def test_timed_out_run_is_a_failure_too() -> None:
    payload = _failed_run_payload()
    payload["workflow_run"]["conclusion"] = "timed_out"
    fields = normalize_workflow_run("workflow_run", payload)
    assert fields is not None
    assert fields["conclusion"] == "timed_out"


def test_successful_run_is_not_work() -> None:
    payload = _failed_run_payload()
    payload["workflow_run"]["conclusion"] = "success"
    assert normalize_workflow_run("workflow_run", payload) is None


def test_in_progress_run_is_not_work() -> None:
    payload = _failed_run_payload()
    payload["action"] = "requested"
    assert normalize_workflow_run("workflow_run", payload) is None


def test_other_event_type_is_ignored() -> None:
    assert normalize_workflow_run("ping", _failed_run_payload()) is None


def test_missing_repo_is_rejected() -> None:
    payload = _failed_run_payload()
    del payload["repository"]
    assert normalize_workflow_run("workflow_run", payload) is None

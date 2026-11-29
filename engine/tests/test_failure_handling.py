from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from engine.executors import EXECUTORS, register
from engine.models import Attempt, Run, TaskRun, Workflow
from engine.runner import run_workflow

T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=dt_timezone.utc)


class Clock:
    """Fake now(): every call moves one second forward."""

    def __init__(self):
        self.current = T0

    def __call__(self):
        self.current = self.current + timedelta(seconds=1)
        return self.current


def no_sleep(seconds):
    return None


@pytest.fixture
def clean_registry():
    snapshot = dict(EXECUTORS)
    yield
    EXECUTORS.clear()
    EXECUTORS.update(snapshot)


def reload(obj):
    return type(obj).objects.get(id=obj.id)


def make_run(specs):
    workflow = Workflow.objects.create(name="wf")
    run = Run.objects.create(workflow=workflow)
    for spec in specs:
        TaskRun.objects.create(
            run=run,
            name=spec["name"],
            fn=spec.get("fn", "echo"),
            depends_on=spec.get("depends_on", []),
            max_attempts=spec.get("max_attempts", 1),
            idempotency_key=f"t15-{run.id}:{spec['name']}",
        )
    return run


def get_task(run, name):
    return TaskRun.objects.get(run=run, name=name)


def statuses(run):
    return {t.name: t.status for t in run.task_runs.all()}


def run_it(run, clock=None):
    return run_workflow(run, now=clock or Clock(), sleep=no_sleep)


@pytest.mark.django_db
def test_downstream_of_dead_task_is_skipped():
    run = make_run(
        [
            {"name": "a", "fn": "fail"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c", "depends_on": ["b"]},
        ]
    )
    result = run_it(run)
    assert statuses(run) == {"a": "DEAD", "b": "SKIPPED", "c": "SKIPPED"}
    assert result.status == "FAILED"
    saved = reload(run)
    assert saved.status == "FAILED"
    assert saved.finished_at is not None
    assert Attempt.objects.count() == 1


@pytest.mark.django_db
def test_independent_branch_still_runs():
    run = make_run(
        [
            {"name": "a", "fn": "fail"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c"},
        ]
    )
    run_it(run)
    assert statuses(run) == {"a": "DEAD", "b": "SKIPPED", "c": "SUCCESS"}
    assert get_task(run, "c").output == {"echo": "c"}
    assert reload(run).status == "FAILED"


@pytest.mark.django_db
def test_join_task_with_one_failed_upstream_is_skipped():
    run = make_run(
        [
            {"name": "x"},
            {"name": "y", "fn": "fail"},
            {"name": "z", "depends_on": ["x", "y"]},
        ]
    )
    run_it(run)
    assert statuses(run) == {"x": "SUCCESS", "y": "DEAD", "z": "SKIPPED"}
    assert reload(run).status == "FAILED"


@pytest.mark.django_db
def test_skipped_task_error_names_the_blocking_upstream():
    run = make_run(
        [
            {"name": "a", "fn": "fail"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c", "depends_on": ["b"]},
        ]
    )
    run_it(run)
    assert get_task(run, "b").error == "Skipped: upstream task 'a' did not succeed."
    assert get_task(run, "c").error == "Skipped: upstream task 'b' did not succeed."


@pytest.mark.django_db
def test_skipped_task_has_no_attempt_and_no_start():
    clock = Clock()
    run = make_run(
        [
            {"name": "a", "fn": "fail"},
            {"name": "b", "depends_on": ["a"]},
        ]
    )
    run_it(run, clock)
    skipped = get_task(run, "b")
    assert skipped.status == "SKIPPED"
    assert skipped.attempt == 0
    assert skipped.worker_id == ""
    assert skipped.output is None
    assert skipped.started_at is None
    assert T0 < skipped.finished_at <= clock.current
    assert skipped.attempts.count() == 0


@pytest.mark.django_db
def test_executors_of_skipped_tasks_are_not_called(clean_registry):
    called = []

    @register("t15_record")
    def record(task_run, sleep=None):
        called.append(task_run.name)
        return None

    run = make_run(
        [
            {"name": "a", "fn": "fail"},
            {"name": "b", "fn": "t15_record", "depends_on": ["a"]},
            {"name": "c", "fn": "t15_record"},
        ]
    )
    run_it(run)
    assert called == ["c"]
    assert statuses(run) == {"a": "DEAD", "b": "SKIPPED", "c": "SUCCESS"}


@pytest.mark.django_db
def test_two_failures_and_a_join_task():
    run = make_run(
        [
            {"name": "a", "fn": "fail"},
            {"name": "b", "fn": "fail"},
            {"name": "c", "depends_on": ["a", "b"]},
        ]
    )
    run_it(run)
    assert statuses(run) == {"a": "DEAD", "b": "DEAD", "c": "SKIPPED"}
    assert get_task(run, "c").error == "Skipped: upstream task 'a' did not succeed."
    assert reload(run).status == "FAILED"


@pytest.mark.django_db
def test_unknown_fn_failure_also_skips_downstream():
    run = make_run(
        [
            {"name": "a", "fn": "ghost"},
            {"name": "b", "depends_on": ["a"]},
        ]
    )
    run_it(run)
    assert statuses(run) == {"a": "DEAD", "b": "SKIPPED"}
    assert get_task(run, "a").error == "Unknown executor: ghost"
    assert reload(run).status == "FAILED"


@pytest.mark.django_db
def test_deep_chain_is_skipped_completely():
    specs = [{"name": "a", "fn": "fail"}]
    for previous, name in zip("abcd", "bcde"):
        specs.append({"name": name, "depends_on": [previous]})
    run = make_run(specs)
    run_it(run)
    assert statuses(run) == {
        "a": "DEAD",
        "b": "SKIPPED",
        "c": "SKIPPED",
        "d": "SKIPPED",
        "e": "SKIPPED",
    }
    assert reload(run).status == "FAILED"


@pytest.mark.django_db
def test_failure_in_the_middle_keeps_upstream_success():
    run = make_run(
        [
            {"name": "a"},
            {"name": "b", "fn": "fail", "depends_on": ["a"]},
            {"name": "c", "depends_on": ["b"]},
        ]
    )
    run_it(run)
    assert statuses(run) == {"a": "SUCCESS", "b": "DEAD", "c": "SKIPPED"}
    assert reload(run).status == "FAILED"


@pytest.mark.django_db
def test_one_failing_task_among_independent_tasks():
    run = make_run(
        [
            {"name": "a", "fn": "fail"},
            {"name": "b"},
            {"name": "c"},
        ]
    )
    run_it(run)
    assert statuses(run) == {"a": "DEAD", "b": "SUCCESS", "c": "SUCCESS"}
    assert reload(run).status == "FAILED"
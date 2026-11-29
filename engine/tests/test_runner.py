from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from engine.executors import EXECUTORS, register
from engine.models import Attempt, Run, TaskRun, Workflow
from engine.runner import RunNotRunnable, run_workflow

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


def make_run(specs, workflow=None):
    if workflow is None:
        workflow = Workflow.objects.create(name="wf")
    run = Run.objects.create(workflow=workflow)
    for spec in specs:
        TaskRun.objects.create(
            run=run,
            name=spec["name"],
            fn=spec.get("fn", "echo"),
            depends_on=spec.get("depends_on", []),
            max_attempts=spec.get("max_attempts", 1),
            idempotency_key=f"t14-{run.id}:{spec['name']}",
        )
    return run


def get_task(run, name):
    return TaskRun.objects.get(run=run, name=name)


# ---------- happy path ----------

@pytest.mark.django_db
def test_all_tasks_succeed_and_run_succeeds():
    run = make_run(
        [
            {"name": "a"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c", "depends_on": ["b"]},
        ]
    )
    result = run_workflow(run, now=Clock(), sleep=no_sleep)
    assert result.id == run.id
    assert reload(run).status == "SUCCESS"
    assert set(run.task_runs.values_list("status", flat=True)) == {"SUCCESS"}


@pytest.mark.django_db
def test_tasks_run_in_dependency_order_not_creation_order(clean_registry):
    order = []

    @register("t14_record")
    def record(task_run, sleep=None):
        order.append(task_run.name)
        return {"name": task_run.name}

    run = make_run(
        [
            {"name": "c", "fn": "t14_record", "depends_on": ["b"]},
            {"name": "b", "fn": "t14_record", "depends_on": ["a"]},
            {"name": "a", "fn": "t14_record"},
        ]
    )
    run_workflow(run, now=Clock(), sleep=no_sleep)
    assert order == ["a", "b", "c"]


@pytest.mark.django_db
def test_independent_tasks_run_smallest_name_first(clean_registry):
    order = []

    @register("t14_record")
    def record(task_run, sleep=None):
        order.append(task_run.name)
        return None

    run = make_run(
        [
            {"name": "z", "fn": "t14_record", "depends_on": ["x", "y"]},
            {"name": "y", "fn": "t14_record"},
            {"name": "x", "fn": "t14_record"},
        ]
    )
    run_workflow(run, now=Clock(), sleep=no_sleep)
    assert order == ["x", "y", "z"]


@pytest.mark.django_db
def test_success_stores_output():
    run = make_run([{"name": "a"}])
    run_workflow(run, now=Clock(), sleep=no_sleep)
    assert get_task(run, "a").output == {"echo": "a"}


@pytest.mark.django_db
def test_success_creates_one_attempt_row():
    run = make_run([{"name": "a"}])
    run_workflow(run, now=Clock(), sleep=no_sleep)
    task = get_task(run, "a")
    assert task.attempt == 1
    assert task.worker_id == "sequential-runner"
    assert task.error == ""
    assert task.attempts.count() == 1
    attempt = Attempt.objects.get(task_run=task)
    assert attempt.number == 1
    assert attempt.status == "SUCCESS"
    assert attempt.worker_id == "sequential-runner"
    assert attempt.started_at is not None
    assert attempt.finished_at is not None
    assert attempt.started_at <= attempt.finished_at
    assert attempt.error == ""


@pytest.mark.django_db
def test_timestamps_come_from_injected_clock():
    clock = Clock()
    run = make_run([{"name": "a"}])
    run_workflow(run, now=clock, sleep=no_sleep)
    task = get_task(run, "a")
    saved = reload(run)
    attempt = Attempt.objects.get(task_run=task)
    assert T0 < task.started_at <= task.finished_at <= clock.current
    assert T0 < attempt.started_at <= attempt.finished_at <= clock.current
    assert T0 < saved.started_at <= saved.finished_at <= clock.current
    assert task.finished_at <= saved.finished_at


@pytest.mark.django_db
def test_sleep_is_injected():
    calls = []
    run = make_run([{"name": "nap", "fn": "sleep"}])
    run_workflow(run, now=Clock(), sleep=calls.append)
    assert calls == [1]
    assert get_task(run, "nap").output == {"slept": 1}


@pytest.mark.django_db
def test_executor_sees_running_status_and_attempt_one(clean_registry):
    seen = []

    @register("t14_probe")
    def probe(task_run, sleep=None):
        in_db = TaskRun.objects.get(id=task_run.id)
        seen.append((task_run.status, task_run.attempt, in_db.status, in_db.attempt))
        return None

    run = make_run([{"name": "a", "fn": "t14_probe"}])
    run_workflow(run, now=Clock(), sleep=no_sleep)
    assert seen == [("RUNNING", 1, "RUNNING", 1)]


# ---------- failure ----------

@pytest.mark.django_db
def test_failing_task_becomes_dead_and_run_failed():
    run = make_run([{"name": "a", "fn": "fail", "max_attempts": 1}])
    run_workflow(run, now=Clock(), sleep=no_sleep)
    task = get_task(run, "a")
    assert task.status == "DEAD"
    assert task.attempt == 1
    assert task.error == "Task failed on purpose."
    assert task.output is None
    assert task.finished_at is not None
    attempt = Attempt.objects.get(task_run=task)
    assert attempt.number == 1
    assert attempt.status == "FAILED"
    assert attempt.error == "Task failed on purpose."
    assert attempt.finished_at is not None
    saved = reload(run)
    assert saved.status == "FAILED"
    assert saved.finished_at is not None


@pytest.mark.django_db
def test_unknown_fn_counts_as_task_failure():
    run = make_run([{"name": "a", "fn": "ghost", "max_attempts": 1}])
    run_workflow(run, now=Clock(), sleep=no_sleep)
    task = get_task(run, "a")
    assert task.status == "DEAD"
    assert task.error == "Unknown executor: ghost"
    assert Attempt.objects.get(task_run=task).status == "FAILED"
    assert reload(run).status == "FAILED"


# ---------- guards ----------

@pytest.mark.django_db
@pytest.mark.parametrize("status", ["RUNNING", "SUCCESS", "FAILED"])
def test_run_must_be_pending(status):
    run = make_run([{"name": "a"}])
    run.status = status
    run.save()
    with pytest.raises(RunNotRunnable) as error:
        run_workflow(run, now=Clock(), sleep=no_sleep)
    assert str(error.value) == f"Run is {status}, expected PENDING."
    assert get_task(run, "a").status == "PENDING"
    assert Attempt.objects.count() == 0


@pytest.mark.django_db
def test_empty_run_is_left_alone():
    run = make_run([])
    result = run_workflow(run, now=Clock(), sleep=no_sleep)
    assert result.id == run.id
    assert reload(run).status == "PENDING"


@pytest.mark.django_db
def test_other_runs_are_not_touched():
    workflow = Workflow.objects.create(name="shared")
    run_a = make_run([{"name": "a"}], workflow)
    run_b = make_run([{"name": "a"}], workflow)
    run_workflow(run_a, now=Clock(), sleep=no_sleep)
    assert reload(run_a).status == "SUCCESS"
    assert reload(run_b).status == "PENDING"
    assert get_task(run_b, "a").status == "PENDING"
    assert get_task(run_b, "a").attempt == 0
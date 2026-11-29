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


def fixed_now():
    return T0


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
            max_attempts=spec.get("max_attempts", 3),
            idempotency_key=f"t16-{run.id}:{spec['name']}",
        )
    return run


def get_task(run, name):
    return TaskRun.objects.get(run=run, name=name)


def attempts_of(run, name):
    return list(get_task(run, name).attempts.order_by("number"))


def go(run, now=None):
    sleeps = []
    result = run_workflow(run, now=now or Clock(), sleep=sleeps.append)
    return result, sleeps


@pytest.mark.django_db
def test_failing_task_retries_until_max_attempts_then_dead():
    run = make_run([{"name": "a", "fn": "fail", "max_attempts": 3}])
    result, sleeps = go(run)
    task = get_task(run, "a")
    assert task.status == "DEAD"
    assert task.attempt == 3
    assert task.error == "Task failed on purpose."
    attempts = attempts_of(run, "a")
    assert [a.number for a in attempts] == [1, 2, 3]
    assert [a.status for a in attempts] == ["FAILED", "FAILED", "FAILED"]
    assert [a.error for a in attempts] == ["Task failed on purpose."] * 3
    assert sleeps == [1, 2]
    assert result.status == "FAILED"
    assert reload(run).status == "FAILED"


@pytest.mark.django_db
def test_flaky_task_succeeds_on_third_attempt():
    run = make_run([{"name": "a", "fn": "flaky", "max_attempts": 3}])
    result, sleeps = go(run)
    task = get_task(run, "a")
    assert task.status == "SUCCESS"
    assert task.attempt == 3
    assert task.output == {"flaky": "ok"}
    assert task.error == ""
    assert task.next_retry_at is None
    attempts = attempts_of(run, "a")
    assert [a.status for a in attempts] == ["FAILED", "FAILED", "SUCCESS"]
    assert [a.error for a in attempts] == ["Flaky failure.", "Flaky failure.", ""]
    assert sleeps == [1, 2]
    assert result.status == "SUCCESS"
    assert reload(run).status == "SUCCESS"


@pytest.mark.django_db
def test_flaky_task_with_two_attempts_dies():
    run = make_run([{"name": "a", "fn": "flaky", "max_attempts": 2}])
    result, sleeps = go(run)
    task = get_task(run, "a")
    assert task.status == "DEAD"
    assert task.attempt == 2
    assert task.error == "Flaky failure."
    assert [a.status for a in attempts_of(run, "a")] == ["FAILED", "FAILED"]
    assert sleeps == [1]
    assert result.status == "FAILED"


@pytest.mark.django_db
def test_max_attempts_one_never_retries():
    run = make_run([{"name": "a", "fn": "fail", "max_attempts": 1}])
    _, sleeps = go(run)
    assert get_task(run, "a").status == "DEAD"
    assert len(attempts_of(run, "a")) == 1
    assert sleeps == []


@pytest.mark.django_db
def test_no_wait_when_task_succeeds_first_time():
    run = make_run([{"name": "a", "fn": "echo", "max_attempts": 3}])
    _, sleeps = go(run)
    task = get_task(run, "a")
    assert task.status == "SUCCESS"
    assert task.attempt == 1
    assert len(attempts_of(run, "a")) == 1
    assert sleeps == []


@pytest.mark.django_db
def test_task_is_retrying_while_waiting():
    run = make_run([{"name": "a", "fn": "fail", "max_attempts": 3}])
    snapshots = []

    def spy_sleep(seconds):
        in_db = get_task(run, "a")
        snapshots.append(
            (
                seconds,
                in_db.status,
                in_db.attempt,
                in_db.next_retry_at,
                in_db.error,
                in_db.attempts.count(),
            )
        )

    run_workflow(run, now=fixed_now, sleep=spy_sleep)
    assert snapshots == [
        (1, "RETRYING", 1, T0 + timedelta(seconds=1), "Task failed on purpose.", 1),
        (2, "RETRYING", 2, T0 + timedelta(seconds=2), "Task failed on purpose.", 2),
    ]


@pytest.mark.django_db
def test_each_attempt_has_its_own_error(clean_registry):
    @register("t16_boom")
    def boom(task_run, sleep=None):
        raise RuntimeError(f"boom {task_run.attempt}")

    run = make_run([{"name": "a", "fn": "t16_boom", "max_attempts": 3}])
    go(run)
    assert [a.error for a in attempts_of(run, "a")] == ["boom 1", "boom 2", "boom 3"]
    task = get_task(run, "a")
    assert task.error == "boom 3"
    assert task.status == "DEAD"


@pytest.mark.django_db
def test_executor_sees_incrementing_attempt_and_cleared_retry_time(clean_registry):
    seen = []

    @register("t16_probe")
    def probe(task_run, sleep=None):
        in_db = TaskRun.objects.get(id=task_run.id)
        seen.append((task_run.attempt, in_db.status, in_db.attempt, in_db.next_retry_at))
        raise RuntimeError("again")

    run = make_run([{"name": "a", "fn": "t16_probe", "max_attempts": 3}])
    go(run)
    assert seen == [
        (1, "RUNNING", 1, None),
        (2, "RUNNING", 2, None),
        (3, "RUNNING", 3, None),
    ]


@pytest.mark.django_db
def test_started_at_is_not_reset_by_retries():
    run = make_run([{"name": "a", "fn": "flaky", "max_attempts": 3}])
    go(run)
    task = get_task(run, "a")
    first, second, third = attempts_of(run, "a")
    assert task.started_at <= first.started_at
    assert task.started_at < second.started_at < third.started_at


@pytest.mark.django_db
def test_recovered_task_lets_downstream_run():
    run = make_run(
        [
            {"name": "a", "fn": "flaky", "max_attempts": 3},
            {"name": "b", "fn": "echo", "depends_on": ["a"], "max_attempts": 1},
        ]
    )
    result, sleeps = go(run)
    assert get_task(run, "a").status == "SUCCESS"
    assert get_task(run, "b").status == "SUCCESS"
    assert result.status == "SUCCESS"
    assert sleeps == [1, 2]


@pytest.mark.django_db
def test_downstream_skipped_when_retries_are_used_up():
    run = make_run(
        [
            {"name": "a", "fn": "fail", "max_attempts": 2},
            {"name": "b", "fn": "echo", "depends_on": ["a"], "max_attempts": 1},
        ]
    )
    result, sleeps = go(run)
    assert get_task(run, "a").status == "DEAD"
    assert get_task(run, "b").status == "SKIPPED"
    assert Attempt.objects.count() == 2
    assert sleeps == [1]
    assert result.status == "FAILED"


@pytest.mark.django_db
def test_unknown_fn_is_retried_too():
    run = make_run([{"name": "a", "fn": "ghost", "max_attempts": 2}])
    _, sleeps = go(run)
    task = get_task(run, "a")
    assert task.status == "DEAD"
    assert task.error == "Unknown executor: ghost"
    attempts = attempts_of(run, "a")
    assert [a.error for a in attempts] == ["Unknown executor: ghost"] * 2
    assert sleeps == [1]


@pytest.mark.django_db
def test_wait_doubles_each_time():
    run = make_run([{"name": "a", "fn": "fail", "max_attempts": 4}])
    _, sleeps = go(run)
    assert sleeps == [1, 2, 4]
    assert len(attempts_of(run, "a")) == 4


@pytest.mark.django_db
def test_retries_finish_before_next_task_starts(clean_registry):
    events = []

    @register("t16_fail_record")
    def fail_record(task_run, sleep=None):
        events.append((task_run.name, task_run.attempt))
        raise RuntimeError("x")

    @register("t16_ok_record")
    def ok_record(task_run, sleep=None):
        events.append((task_run.name, task_run.attempt))
        return None

    run = make_run(
        [
            {"name": "a", "fn": "t16_fail_record", "max_attempts": 2},
            {"name": "c", "fn": "t16_ok_record", "max_attempts": 1},
        ]
    )
    go(run)
    assert events == [("a", 1), ("a", 2), ("c", 1)]
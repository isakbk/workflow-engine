from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from engine.executors import EXECUTORS, register
from engine.idempotency import execute_once
from engine.models import IdempotencyRecord, Run, TaskRun, Workflow
from engine.runner import run_workflow

T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=dt_timezone.utc)


class Clock:
    """Fake now(): every call moves one second forward."""

    def __init__(self):
        self.current = T0

    def __call__(self):
        self.current = self.current + timedelta(seconds=1)
        return self.current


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
            idempotency_key=f"t17-{run.id}:{spec['name']}",
        )
    return run


def get_task(run, name):
    return TaskRun.objects.get(run=run, name=name)


def go(run):
    return run_workflow(run, now=Clock(), sleep=lambda seconds: None)


# ---------- execute_once ----------

@pytest.mark.django_db
def test_execute_once_first_call_runs_and_stores():
    task_run = TaskRun(idempotency_key="k1")
    calls = []

    def func():
        calls.append(1)
        return {"value": 42}

    result = execute_once(task_run, func)
    assert result == {"value": 42}
    assert calls == [1]
    record = IdempotencyRecord.objects.get(key="k1")
    assert record.result == {"value": 42}


@pytest.mark.django_db
def test_execute_once_second_call_reuses_stored_result():
    task_run = TaskRun(idempotency_key="k1")
    calls = []

    def func():
        calls.append(1)
        return {"items": [1, 2, 3]}

    first = execute_once(task_run, func)
    second = execute_once(task_run, func)
    assert first == {"items": [1, 2, 3]}
    assert second == {"items": [1, 2, 3]}
    assert calls == [1]
    assert IdempotencyRecord.objects.filter(key="k1").count() == 1


@pytest.mark.django_db
def test_execute_once_keys_are_independent():
    calls = []

    def make_func(label):
        def func():
            calls.append(label)
            return label

        return func

    first = execute_once(TaskRun(idempotency_key="k1"), make_func("one"))
    second = execute_once(TaskRun(idempotency_key="k2"), make_func("two"))
    assert (first, second) == ("one", "two")
    assert calls == ["one", "two"]
    assert IdempotencyRecord.objects.count() == 2


@pytest.mark.django_db
def test_execute_once_exception_stores_nothing_and_can_run_again():
    task_run = TaskRun(idempotency_key="k1")

    def broken():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError) as error:
        execute_once(task_run, broken)
    assert str(error.value) == "boom"
    assert IdempotencyRecord.objects.count() == 0
    assert execute_once(task_run, lambda: "second try") == "second try"
    assert IdempotencyRecord.objects.get(key="k1").result == "second try"


@pytest.mark.django_db
def test_execute_once_none_result_is_stored_and_reused():
    task_run = TaskRun(idempotency_key="k1")
    calls = []

    def func():
        calls.append(1)
        return None

    assert execute_once(task_run, func) is None
    assert execute_once(task_run, func) is None
    assert calls == [1]
    assert IdempotencyRecord.objects.filter(key="k1").count() == 1


@pytest.mark.django_db
def test_execute_once_first_writer_wins_in_a_race():
    task_run = TaskRun(idempotency_key="k1")

    def func():
        # another worker stores its result while we are still running
        IdempotencyRecord.objects.create(key="k1", result={"winner": "other"})
        return {"winner": "me"}

    result = execute_once(task_run, func)
    assert result == {"winner": "other"}
    assert IdempotencyRecord.objects.filter(key="k1").count() == 1
    assert IdempotencyRecord.objects.get(key="k1").result == {"winner": "other"}


# ---------- runner uses it ----------

@pytest.mark.django_db
def test_runner_reuses_stored_result_and_skips_executor(clean_registry):
    calls = []

    @register("t17_count")
    def count(task_run, sleep=None):
        calls.append(task_run.name)
        return {"fresh": True}

    run = make_run([{"name": "a", "fn": "t17_count"}])
    task = get_task(run, "a")
    IdempotencyRecord.objects.create(key=task.idempotency_key, result={"cached": True})
    result = go(run)
    saved = get_task(run, "a")
    assert calls == []
    assert saved.status == "SUCCESS"
    assert saved.output == {"cached": True}
    assert saved.attempt == 1
    assert saved.attempts.count() == 1
    assert saved.attempts.get().status == "SUCCESS"
    assert result.status == "SUCCESS"


@pytest.mark.django_db
def test_runner_stored_result_wins_even_if_fn_is_unregistered():
    run = make_run([{"name": "a", "fn": "ghost"}])
    task = get_task(run, "a")
    IdempotencyRecord.objects.create(key=task.idempotency_key, result={"cached": 1})
    go(run)
    saved = get_task(run, "a")
    assert saved.status == "SUCCESS"
    assert saved.output == {"cached": 1}


@pytest.mark.django_db
def test_runner_successful_task_leaves_a_record():
    run = make_run([{"name": "a"}])
    go(run)
    task = get_task(run, "a")
    record = IdempotencyRecord.objects.get(key=task.idempotency_key)
    assert record.result == {"echo": "a"}
    assert IdempotencyRecord.objects.count() == 1


@pytest.mark.django_db
def test_runner_failed_attempts_leave_no_record():
    run = make_run([{"name": "a", "fn": "fail", "max_attempts": 2}])
    go(run)
    assert get_task(run, "a").status == "DEAD"
    assert IdempotencyRecord.objects.count() == 0


@pytest.mark.django_db
def test_runner_retry_that_finally_succeeds_stores_result_once(clean_registry):
    calls = []

    @register("t17_flaky")
    def flaky(task_run, sleep=None):
        calls.append(task_run.attempt)
        if task_run.attempt < 3:
            raise RuntimeError("not yet")
        return {"n": 3}

    run = make_run([{"name": "a", "fn": "t17_flaky", "max_attempts": 3}])
    go(run)
    task = get_task(run, "a")
    assert calls == [1, 2, 3]
    assert task.status == "SUCCESS"
    assert IdempotencyRecord.objects.count() == 1
    assert IdempotencyRecord.objects.get(key=task.idempotency_key).result == {"n": 3}


@pytest.mark.django_db
def test_runner_records_are_per_task_run():
    run = make_run([{"name": "a"}, {"name": "b"}])
    go(run)
    key_a = get_task(run, "a").idempotency_key
    key_b = get_task(run, "b").idempotency_key
    assert IdempotencyRecord.objects.get(key=key_a).result == {"echo": "a"}
    assert IdempotencyRecord.objects.get(key=key_b).result == {"echo": "b"}
    assert IdempotencyRecord.objects.count() == 2


@pytest.mark.django_db
def test_runner_reuse_for_one_task_does_not_affect_another(clean_registry):
    calls = []

    @register("t17_count")
    def count(task_run, sleep=None):
        calls.append(task_run.name)
        return {"fresh": task_run.name}

    run = make_run(
        [
            {"name": "a", "fn": "t17_count"},
            {"name": "b", "fn": "t17_count"},
        ]
    )
    IdempotencyRecord.objects.create(
        key=get_task(run, "a").idempotency_key, result={"cached": "a"}
    )
    go(run)
    assert calls == ["b"]
    assert get_task(run, "a").output == {"cached": "a"}
    assert get_task(run, "b").output == {"fresh": "b"}


@pytest.mark.django_db
def test_runner_skipped_and_dead_tasks_leave_no_record():
    run = make_run(
        [
            {"name": "a", "fn": "fail", "max_attempts": 1},
            {"name": "b", "depends_on": ["a"]},
        ]
    )
    go(run)
    assert get_task(run, "b").status == "SKIPPED"
    assert IdempotencyRecord.objects.count() == 0
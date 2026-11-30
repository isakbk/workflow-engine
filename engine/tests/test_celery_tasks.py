from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from engine.executors import EXECUTORS, register
from engine.models import Run, TaskRun, Workflow
from engine.runner import run_task
from engine.tasks import execute_workflow_run, run_task_run

T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=dt_timezone.utc)


class Clock:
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


@pytest.fixture
def eager():
    from conf.celery import app

    old = (app.conf.task_always_eager, app.conf.task_eager_propagates)
    app.conf.task_always_eager = True
    app.conf.task_eager_propagates = True
    yield
    app.conf.task_always_eager, app.conf.task_eager_propagates = old


@pytest.fixture
def events(clean_registry):
    log = []

    @register("t18c_record")
    def record(task_run, sleep=None):
        log.append(task_run.name)
        return None

    return log


def reload(obj):
    return type(obj).objects.get(id=obj.id)


def make_run(specs, run_status="PENDING"):
    workflow = Workflow.objects.create(name="wf")
    run = Run.objects.create(workflow=workflow, status=run_status)
    for spec in specs:
        TaskRun.objects.create(
            run=run,
            name=spec["name"],
            fn=spec.get("fn", "echo"),
            depends_on=spec.get("depends_on", []),
            status=spec.get("status", "PENDING"),
            max_attempts=spec.get("max_attempts", 1),
            idempotency_key=f"t18c-{run.id}:{spec['name']}",
        )
    return run


def get_task(run, name):
    return TaskRun.objects.get(run=run, name=name)


def statuses(run):
    return {t.name: t.status for t in run.task_runs.all()}


# ---------- run_task (single task) ----------

@pytest.mark.django_db
@pytest.mark.parametrize("start", ["QUEUED", "PENDING"])
def test_single_task_success(start):
    run = make_run([{"name": "a", "status": start}])
    assert run_task(get_task(run, "a"), now=Clock(), sleep=no_sleep) == "SUCCESS"
    saved = get_task(run, "a")
    assert saved.status == "SUCCESS"
    assert saved.output == {"echo": "a"}
    assert saved.attempt == 1
    assert saved.attempts.count() == 1


@pytest.mark.django_db
def test_single_task_failure_gives_dead():
    run = make_run([{"name": "a", "fn": "fail", "status": "QUEUED"}])
    assert run_task(get_task(run, "a"), now=Clock(), sleep=no_sleep) == "DEAD"
    saved = get_task(run, "a")
    assert saved.status == "DEAD"
    assert saved.error == "Task failed on purpose."
    assert saved.attempts.get().status == "FAILED"


@pytest.mark.django_db
def test_single_task_retries_with_injected_sleep():
    run = make_run([{"name": "a", "fn": "fail", "status": "QUEUED", "max_attempts": 3}])
    sleeps = []
    assert run_task(get_task(run, "a"), now=Clock(), sleep=sleeps.append) == "DEAD"
    assert sleeps == [1, 2]
    assert get_task(run, "a").attempts.count() == 3


@pytest.mark.django_db
def test_single_task_updates_run_status():
    run = make_run([{"name": "a", "status": "QUEUED"}])
    run_task(get_task(run, "a"), now=Clock(), sleep=no_sleep)
    saved = reload(run)
    assert saved.status == "SUCCESS"
    assert saved.finished_at is not None


# ---------- Celery tasks (eager mode) ----------

@pytest.mark.django_db
def test_execute_workflow_run_runs_a_chain(eager):
    run = make_run(
        [
            {"name": "a"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c", "depends_on": ["b"]},
        ]
    )
    execute_workflow_run.delay(run.id)
    assert statuses(run) == {"a": "SUCCESS", "b": "SUCCESS", "c": "SUCCESS"}
    saved = reload(run)
    assert saved.status == "SUCCESS"
    assert saved.finished_at is not None
    assert saved.started_at <= get_task(run, "a").started_at


@pytest.mark.django_db
def test_execute_workflow_run_parallel_branches_and_join(eager, events):
    run = make_run(
        [
            {"name": "root", "fn": "t18c_record"},
            {"name": "x", "fn": "t18c_record", "depends_on": ["root"]},
            {"name": "y", "fn": "t18c_record", "depends_on": ["root"]},
            {"name": "z", "fn": "t18c_record", "depends_on": ["x", "y"]},
        ]
    )
    execute_workflow_run.delay(run.id)
    assert events[0] == "root"
    assert set(events[1:3]) == {"x", "y"}
    assert events[3] == "z"
    assert reload(run).status == "SUCCESS"


@pytest.mark.django_db
def test_failure_skips_downstream_but_independent_branch_runs(eager):
    run = make_run(
        [
            {"name": "a", "fn": "fail"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c"},
        ]
    )
    execute_workflow_run.delay(run.id)
    assert statuses(run) == {"a": "DEAD", "b": "SKIPPED", "c": "SUCCESS"}
    assert reload(run).status == "FAILED"


@pytest.mark.django_db
def test_execute_workflow_run_twice_does_not_rerun(eager, events):
    run = make_run([{"name": "a", "fn": "t18c_record"}])
    execute_workflow_run.delay(run.id)
    execute_workflow_run.delay(run.id)
    assert events == ["a"]
    assert reload(run).status == "SUCCESS"


@pytest.mark.django_db
def test_execute_workflow_run_ignores_run_that_is_not_pending(eager):
    run = make_run([{"name": "a"}], run_status="SUCCESS")
    execute_workflow_run.delay(run.id)
    assert get_task(run, "a").status == "PENDING"


@pytest.mark.django_db
def test_execute_workflow_run_unknown_run_raises(eager):
    with pytest.raises(Run.DoesNotExist):
        execute_workflow_run.delay(999999)


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["PENDING", "SUCCESS"])
def test_run_task_run_ignores_task_that_is_not_queued(eager, events, status):
    run = make_run([{"name": "a", "fn": "t18c_record", "status": status}])
    run_task_run.delay(get_task(run, "a").id)
    assert events == []
    assert get_task(run, "a").status == status
    assert get_task(run, "a").attempts.count() == 0


@pytest.mark.django_db
def test_run_task_run_duplicate_delivery_is_harmless(eager, events):
    run = make_run([{"name": "a", "fn": "t18c_record", "status": "QUEUED"}])
    task_id = get_task(run, "a").id
    run_task_run.delay(task_id)
    run_task_run.delay(task_id)
    assert events == ["a"]
    assert get_task(run, "a").attempts.count() == 1


@pytest.mark.django_db
def test_run_task_run_schedules_downstream(eager):
    run = make_run(
        [
            {"name": "a", "status": "QUEUED"},
            {"name": "b", "depends_on": ["a"]},
        ]
    )
    run_task_run.delay(get_task(run, "a").id)
    assert statuses(run) == {"a": "SUCCESS", "b": "SUCCESS"}
    assert reload(run).status == "SUCCESS"
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest

from engine.models import Run, TaskRun, Workflow
from engine.scheduler import ready_task_runs, schedule_run, skip_blocked_task_runs
from engine.state import refresh_run_status

T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=dt_timezone.utc)


class Clock:
    """Fake now(): every call moves one second forward."""

    def __init__(self):
        self.current = T0

    def __call__(self):
        self.current = self.current + timedelta(seconds=1)
        return self.current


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
            fn="echo",
            depends_on=spec.get("depends_on", []),
            status=spec.get("status", "PENDING"),
            idempotency_key=f"t18b-{run.id}:{spec['name']}",
        )
    return run


def get_task(run, name):
    return TaskRun.objects.get(run=run, name=name)


def statuses(run):
    return {t.name: t.status for t in run.task_runs.all()}


def names(task_runs):
    return [t.name for t in task_runs]


# ---------- ready_task_runs ----------

@pytest.mark.django_db
def test_ready_returns_tasks_without_dependencies():
    run = make_run([{"name": "a"}, {"name": "b"}, {"name": "c", "depends_on": ["a"]}])
    assert names(ready_task_runs(run)) == ["a", "b"]


@pytest.mark.django_db
def test_ready_waits_for_every_upstream():
    run = make_run(
        [
            {"name": "a", "status": "SUCCESS"},
            {"name": "b"},
            {"name": "c", "depends_on": ["a", "b"]},
        ]
    )
    assert names(ready_task_runs(run)) == ["b"]


@pytest.mark.django_db
def test_ready_when_every_upstream_succeeded():
    run = make_run(
        [
            {"name": "a", "status": "SUCCESS"},
            {"name": "b", "status": "SUCCESS"},
            {"name": "c", "depends_on": ["a", "b"]},
        ]
    )
    assert names(ready_task_runs(run)) == ["c"]


@pytest.mark.django_db
def test_ready_ignores_tasks_that_are_not_pending():
    run = make_run(
        [
            {"name": "a", "status": "QUEUED"},
            {"name": "b", "status": "RUNNING"},
            {"name": "c", "status": "SUCCESS"},
            {"name": "d", "status": "DEAD"},
            {"name": "e", "status": "SKIPPED"},
            {"name": "f"},
            {"name": "g", "status": "RETRYING"},
            {"name": "h", "status": "FAILED"},
            {"name": "i", "status": "CANCELLED"},
        ]
    )
    assert names(ready_task_runs(run)) == ["f"]


@pytest.mark.django_db
def test_ready_ignores_tasks_behind_failed_or_running_upstream():
    run = make_run(
        [
            {"name": "a", "status": "DEAD"},
            {"name": "b", "status": "RUNNING"},
            {"name": "c", "depends_on": ["a"]},
            {"name": "d", "depends_on": ["b"]},
        ]
    )
    assert ready_task_runs(run) == []


@pytest.mark.django_db
def test_ready_unknown_dependency_is_ignored():
    run = make_run([{"name": "a", "depends_on": ["ghost"]}])
    assert names(ready_task_runs(run)) == ["a"]


# ---------- skip_blocked_task_runs ----------

@pytest.mark.django_db
def test_skip_blocked_marks_downstream_of_dead_task():
    clock = Clock()
    run = make_run(
        [{"name": "a", "status": "DEAD"}, {"name": "b", "depends_on": ["a"]}]
    )
    skipped = skip_blocked_task_runs(run, now=clock)
    assert skipped == ["b"]
    task = get_task(run, "b")
    assert task.status == "SKIPPED"
    assert task.error == "Skipped: upstream task 'a' did not succeed."
    assert task.started_at is None
    assert task.attempt == 0
    assert T0 < task.finished_at <= clock.current


@pytest.mark.django_db
def test_skip_blocked_cascades_through_a_chain():
    run = make_run(
        [
            {"name": "c", "depends_on": ["b"]},
            {"name": "b", "depends_on": ["a"]},
            {"name": "a", "status": "DEAD"},
        ]
    )
    skipped = skip_blocked_task_runs(run, now=Clock())
    assert skipped == ["b", "c"]
    assert statuses(run) == {"a": "DEAD", "b": "SKIPPED", "c": "SKIPPED"}
    assert get_task(run, "c").error == "Skipped: upstream task 'b' did not succeed."


@pytest.mark.django_db
def test_skip_blocked_leaves_independent_tasks_alone():
    run = make_run(
        [
            {"name": "a", "status": "DEAD"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c"},
            {"name": "d", "depends_on": ["c"]},
        ]
    )
    skipped = skip_blocked_task_runs(run, now=Clock())
    assert skipped == ["b"]
    assert statuses(run) == {
        "a": "DEAD",
        "b": "SKIPPED",
        "c": "PENDING",
        "d": "PENDING",
    }


@pytest.mark.django_db
def test_skip_blocked_cancelled_upstream_also_blocks():
    run = make_run(
        [{"name": "a", "status": "CANCELLED"}, {"name": "b", "depends_on": ["a"]}]
    )
    assert skip_blocked_task_runs(run, now=Clock()) == ["b"]
    assert get_task(run, "b").status == "SKIPPED"


@pytest.mark.django_db
def test_skip_blocked_ignores_tasks_that_are_not_pending():
    run = make_run(
        [
            {"name": "a", "status": "DEAD"},
            {"name": "b", "status": "QUEUED", "depends_on": ["a"]},
            {"name": "c", "status": "RUNNING", "depends_on": ["a"]},
            {"name": "d", "status": "SUCCESS", "depends_on": ["a"]},
        ]
    )
    assert skip_blocked_task_runs(run, now=Clock()) == []
    assert statuses(run) == {
        "a": "DEAD",
        "b": "QUEUED",
        "c": "RUNNING",
        "d": "SUCCESS",
    }


# ---------- schedule_run ----------

@pytest.mark.django_db
def test_schedule_run_queues_runnable_tasks_and_dispatches():
    run = make_run([{"name": "a"}, {"name": "b"}, {"name": "c", "depends_on": ["a"]}])
    sent = []
    queued = schedule_run(run, now=Clock(), dispatch=sent.append)
    assert queued == [get_task(run, "a").id, get_task(run, "b").id]
    assert sent == queued
    assert statuses(run) == {"a": "QUEUED", "b": "QUEUED", "c": "PENDING"}
    saved = reload(run)
    assert saved.status == "RUNNING"
    assert saved.started_at is not None


@pytest.mark.django_db
def test_schedule_run_marks_all_queued_before_dispatching():
    run = make_run([{"name": "a"}, {"name": "b"}])
    snapshots = []

    def spy(task_run_id):
        snapshots.append(statuses(run))

    schedule_run(run, now=Clock(), dispatch=spy)
    assert snapshots == [
        {"a": "QUEUED", "b": "QUEUED"},
        {"a": "QUEUED", "b": "QUEUED"},
    ]


@pytest.mark.django_db
def test_schedule_run_second_call_queues_nothing_new():
    run = make_run([{"name": "a"}, {"name": "b"}])
    sent = []
    first = schedule_run(run, now=Clock(), dispatch=sent.append)
    second = schedule_run(run, now=Clock(), dispatch=sent.append)
    assert len(first) == 2
    assert second == []
    assert sent == first


@pytest.mark.django_db
def test_schedule_run_queues_downstream_after_upstream_success():
    run = make_run(
        [
            {"name": "a", "status": "SUCCESS"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c", "depends_on": ["b"]},
        ]
    )
    queued = schedule_run(run, now=Clock())
    assert queued == [get_task(run, "b").id]
    assert statuses(run) == {"a": "SUCCESS", "b": "QUEUED", "c": "PENDING"}


@pytest.mark.django_db
def test_schedule_run_parallel_branches_are_queued_together():
    run = make_run(
        [
            {"name": "root", "status": "SUCCESS"},
            {"name": "x", "depends_on": ["root"]},
            {"name": "y", "depends_on": ["root"]},
            {"name": "z", "depends_on": ["x", "y"]},
        ]
    )
    sent = []
    queued = schedule_run(run, now=Clock(), dispatch=sent.append)
    assert queued == [get_task(run, "x").id, get_task(run, "y").id]
    assert sent == queued
    assert get_task(run, "z").status == "PENDING"


@pytest.mark.django_db
def test_schedule_run_skips_blocked_and_queues_independent():
    run = make_run(
        [
            {"name": "a", "status": "DEAD"},
            {"name": "b", "depends_on": ["a"]},
            {"name": "c"},
        ]
    )
    sent = []
    queued = schedule_run(run, now=Clock(), dispatch=sent.append)
    assert queued == [get_task(run, "c").id]
    assert sent == queued
    assert statuses(run) == {"a": "DEAD", "b": "SKIPPED", "c": "QUEUED"}


@pytest.mark.django_db
def test_schedule_run_without_dispatch_only_marks_queued():
    run = make_run([{"name": "a"}])
    queued = schedule_run(run, now=Clock())
    assert queued == [get_task(run, "a").id]
    assert get_task(run, "a").status == "QUEUED"


@pytest.mark.django_db
def test_schedule_run_finishes_run_when_everything_succeeded():
    run = make_run(
        [{"name": "a", "status": "SUCCESS"}, {"name": "b", "status": "SUCCESS"}]
    )
    assert schedule_run(run, now=Clock()) == []
    saved = reload(run)
    assert saved.status == "SUCCESS"
    assert saved.finished_at is not None


@pytest.mark.django_db
def test_schedule_run_finishes_run_when_a_task_died():
    run = make_run(
        [{"name": "a", "status": "DEAD"}, {"name": "b", "depends_on": ["a"]}]
    )
    assert schedule_run(run, now=Clock()) == []
    assert get_task(run, "b").status == "SKIPPED"
    saved = reload(run)
    assert saved.status == "FAILED"
    assert saved.finished_at is not None


@pytest.mark.django_db
def test_schedule_run_uses_injected_clock():
    clock = Clock()
    run = make_run(
        [
            {"name": "a"},
            {"name": "b", "status": "DEAD"},
            {"name": "c", "depends_on": ["b"]},
        ]
    )
    schedule_run(run, now=clock)
    saved = reload(run)
    assert saved.status == "RUNNING"
    assert T0 < saved.started_at <= clock.current
    assert saved.finished_at is None
    assert T0 < get_task(run, "c").finished_at <= clock.current


@pytest.mark.django_db
def test_schedule_run_does_not_touch_other_runs():
    workflow = Workflow.objects.create(name="shared")
    run_a = make_run([{"name": "a"}], workflow)
    run_b = make_run([{"name": "a"}], workflow)
    schedule_run(run_a, now=Clock())
    assert get_task(run_a, "a").status == "QUEUED"
    assert get_task(run_b, "a").status == "PENDING"
    assert reload(run_b).status == "PENDING"


# ---------- state.py contract (from T12) ----------

@pytest.mark.django_db
def test_refresh_cancelled_before_start_has_no_started_at():
    run = make_run(
        [{"name": "a", "status": "CANCELLED"}, {"name": "b", "status": "CANCELLED"}]
    )
    refresh_run_status(run, now=Clock())
    saved = reload(run)
    assert saved.status == "CANCELLED"
    assert saved.started_at is None
    assert saved.finished_at is not None
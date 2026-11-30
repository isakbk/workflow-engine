from datetime import datetime, timezone as dt_timezone

import pytest
from rest_framework.test import APIClient

from engine.executors import EXECUTORS, register
from engine.models import Attempt, Run, TaskRun, Workflow
from engine.tasks import run_task_run

T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=dt_timezone.utc)


@pytest.fixture
def api():
    return APIClient()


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


def reload(obj):
    return type(obj).objects.get(id=obj.id)


def make_run(specs, status="PENDING", workflow=None):
    if workflow is None:
        workflow = Workflow.objects.create(name="etl")
    run = Run.objects.create(workflow=workflow, status=status)
    for spec in specs:
        TaskRun.objects.create(
            run=run,
            name=spec["name"],
            fn=spec.get("fn", "echo"),
            depends_on=spec.get("depends_on", []),
            status=spec.get("status", "PENDING"),
            error=spec.get("error", ""),
            output=spec.get("output"),
            finished_at=spec.get("finished_at"),
            idempotency_key=f"t19-{run.id}:{spec['name']}",
        )
    return run


def get_task(run, name):
    return TaskRun.objects.get(run=run, name=name)


RUN_FIELDS = {
    "id", "workflow", "workflow_name", "status", "trigger",
    "created_at", "started_at", "finished_at",
}
TASK_FIELDS = {
    "id", "name", "fn", "depends_on", "status", "attempt", "max_attempts",
    "timeout_seconds", "error", "output", "started_at", "finished_at", "attempts",
}
ATTEMPT_FIELDS = {"number", "status", "worker_id", "started_at", "finished_at", "error"}


# ---------- list ----------

@pytest.mark.django_db
def test_list_runs_empty(api):
    response = api.get("/api/runs/")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.django_db
def test_list_runs_newest_first_with_fields(api):
    wf = Workflow.objects.create(name="etl")
    first = make_run([{"name": "a"}], workflow=wf)
    second = make_run([{"name": "a"}], workflow=wf)
    body = api.get("/api/runs/").json()
    assert [item["id"] for item in body] == [second.id, first.id]
    item = body[0]
    assert RUN_FIELDS <= set(item)
    assert "task_runs" not in item
    assert item["workflow"] == wf.id
    assert item["workflow_name"] == "etl"
    assert item["status"] == "PENDING"
    assert item["trigger"] == "MANUAL"


@pytest.mark.django_db
def test_list_runs_filter_by_status(api):
    wf = Workflow.objects.create(name="etl")
    runs = [
        make_run([{"name": "a"}], status=s, workflow=wf)
        for s in ["PENDING", "SUCCESS", "FAILED", "SUCCESS"]
    ]
    body = api.get("/api/runs/?status=SUCCESS").json()
    assert [item["id"] for item in body] == [runs[3].id, runs[1].id]


@pytest.mark.django_db
def test_list_runs_unknown_status_is_400(api):
    response = api.get("/api/runs/?status=NOPE")
    assert response.status_code == 400
    assert response.json() == {"status": ["Invalid status."]}


@pytest.mark.django_db
def test_list_runs_valid_status_without_match_is_empty(api):
    make_run([{"name": "a"}])
    response = api.get("/api/runs/?status=CANCELLED")
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.django_db
def test_list_runs_post_is_405(api):
    assert api.post("/api/runs/", {}, format="json").status_code == 405


# ---------- detail ----------

@pytest.mark.django_db
def test_run_detail_has_run_fields_and_task_runs(api):
    run = make_run(
        [
            {"name": "a"},
            {"name": "b", "fn": "sleep", "depends_on": ["a"]},
        ]
    )
    response = api.get(f"/api/runs/{run.id}/")
    assert response.status_code == 200
    body = response.json()
    assert RUN_FIELDS <= set(body)
    assert body["id"] == run.id
    assert [t["name"] for t in body["task_runs"]] == ["a", "b"]
    assert body["task_runs"][1]["fn"] == "sleep"
    assert body["task_runs"][1]["depends_on"] == ["a"]
    for item in body["task_runs"]:
        assert TASK_FIELDS <= set(item)
        assert item["status"] == "PENDING"
        assert item["attempts"] == []


@pytest.mark.django_db
def test_run_detail_includes_attempts_in_number_order(api):
    run = make_run([{"name": "a"}])
    task = get_task(run, "a")
    Attempt.objects.create(
        task_run=task, number=2, status="SUCCESS", worker_id="w", started_at=T0
    )
    Attempt.objects.create(
        task_run=task, number=1, status="FAILED", worker_id="w",
        started_at=T0, error="boom",
    )
    attempts = api.get(f"/api/runs/{run.id}/").json()["task_runs"][0]["attempts"]
    assert [a["number"] for a in attempts] == [1, 2]
    assert ATTEMPT_FIELDS <= set(attempts[0])
    assert attempts[0]["status"] == "FAILED"
    assert attempts[0]["error"] == "boom"


@pytest.mark.django_db
def test_run_detail_shows_output_and_error(api):
    run = make_run(
        [{"name": "a", "status": "SUCCESS", "output": {"k": 1}, "error": "old"}]
    )
    item = api.get(f"/api/runs/{run.id}/").json()["task_runs"][0]
    assert item["output"] == {"k": 1}
    assert item["error"] == "old"
    assert item["status"] == "SUCCESS"


@pytest.mark.django_db
def test_run_detail_unknown_is_404(api):
    assert api.get("/api/runs/99999/").status_code == 404


@pytest.mark.django_db
def test_run_detail_other_methods_are_405(api):
    run = make_run([{"name": "a"}])
    url = f"/api/runs/{run.id}/"
    assert api.put(url, {}, format="json").status_code == 405
    assert api.patch(url, {}, format="json").status_code == 405
    assert api.delete(url).status_code == 405


# ---------- cancel ----------

@pytest.mark.django_db
def test_cancel_run_cancels_unfinished_tasks(api):
    run = make_run(
        [
            {"name": "a", "status": "SUCCESS", "finished_at": T0},
            {"name": "b", "status": "PENDING"},
            {"name": "c", "status": "QUEUED"},
            {"name": "d", "status": "RUNNING"},
            {"name": "e", "status": "RETRYING"},
        ],
        status="RUNNING",
    )
    response = api.post(f"/api/runs/{run.id}/cancel/")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "CANCELLED"
    assert body["finished_at"] is not None
    assert [t["status"] for t in body["task_runs"]] == [
        "SUCCESS", "CANCELLED", "CANCELLED", "CANCELLED", "CANCELLED",
    ]
    assert get_task(run, "a").finished_at == T0
    assert body == api.get(f"/api/runs/{run.id}/").json()


@pytest.mark.django_db
def test_cancel_run_that_never_started_has_no_started_at(api):
    run = make_run([{"name": "a"}, {"name": "b"}])
    response = api.post(f"/api/runs/{run.id}/cancel/")
    assert response.status_code == 200
    saved = reload(run)
    assert saved.status == "CANCELLED"
    assert saved.started_at is None
    assert saved.finished_at is not None


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["SUCCESS", "FAILED", "CANCELLED"])
def test_cancel_finished_run_is_400(api, status):
    task_status = "SUCCESS" if status == "SUCCESS" else "DEAD"
    run = make_run([{"name": "a", "status": task_status}], status=status)
    response = api.post(f"/api/runs/{run.id}/cancel/")
    assert response.status_code == 400
    assert response.json() == {"detail": f"Run is already {status}."}
    assert get_task(run, "a").status == task_status


@pytest.mark.django_db
def test_cancel_unknown_run_is_404(api):
    assert api.post("/api/runs/99999/cancel/").status_code == 404


@pytest.mark.django_db
def test_cancel_with_get_is_405(api):
    run = make_run([{"name": "a"}])
    assert api.get(f"/api/runs/{run.id}/cancel/").status_code == 405


@pytest.mark.django_db
def test_cancelled_queued_task_is_ignored_by_worker(api, eager, clean_registry):
    calls = []

    @register("t19_record")
    def record(task_run, sleep=None):
        calls.append(task_run.name)
        return None

    run = make_run([{"name": "a", "fn": "t19_record", "status": "QUEUED"}], status="RUNNING")
    task_id = get_task(run, "a").id
    assert api.post(f"/api/runs/{run.id}/cancel/").status_code == 200
    run_task_run.delay(task_id)
    assert calls == []
    assert get_task(run, "a").status == "CANCELLED"
    assert get_task(run, "a").attempts.count() == 0
import pytest
from rest_framework.test import APIClient

from engine.models import TaskRun
from engine.tasks import execute_workflow_run

DIAMOND = [
    {"name": "extract", "fn": "echo"},
    {"name": "transform_a", "fn": "echo", "depends_on": ["extract"]},
    {"name": "transform_b", "fn": "echo", "depends_on": ["extract"]},
    {"name": "load", "fn": "echo", "depends_on": ["transform_a", "transform_b"]},
]


@pytest.fixture
def api():
    return APIClient()


@pytest.fixture
def eager():
    from conf.celery import app

    old = (app.conf.task_always_eager, app.conf.task_eager_propagates)
    app.conf.task_always_eager = True
    app.conf.task_eager_propagates = True
    yield
    app.conf.task_always_eager, app.conf.task_eager_propagates = old


def create_workflow(api, name, tasks):
    response = api.post(
        "/api/workflows/",
        {"name": name, "definition": {"tasks": tasks}},
        format="json",
    )
    assert response.status_code == 201, response.content
    return response.json()["id"]


def trigger(api, capture, workflow_id):
    with capture(execute=True):
        response = api.post(f"/api/workflows/{workflow_id}/run/")
    assert response.status_code == 201, response.content
    return response.json()


def get_run(api, run_id):
    return api.get(f"/api/runs/{run_id}/").json()


def by_name(body):
    return {task["name"]: task for task in body["task_runs"]}


@pytest.mark.django_db
def test_full_success_flow_through_the_api(
    api, eager, django_capture_on_commit_callbacks
):
    workflow_id = create_workflow(api, "etl", DIAMOND)
    created = trigger(api, django_capture_on_commit_callbacks, workflow_id)
    body = get_run(api, created["id"])
    assert body["status"] == "SUCCESS"
    assert body["finished_at"] is not None
    tasks = by_name(body)
    assert set(tasks) == {"extract", "transform_a", "transform_b", "load"}
    for name, task in tasks.items():
        assert task["status"] == "SUCCESS"
        assert task["output"] == {"echo": name}
        assert task["attempt"] == 1
        assert len(task["attempts"]) == 1
    rows = {t.name: t for t in TaskRun.objects.filter(run_id=created["id"])}
    assert rows["load"].started_at >= rows["transform_a"].finished_at
    assert rows["load"].started_at >= rows["transform_b"].finished_at
    listed = api.get("/api/runs/?status=SUCCESS").json()
    assert [item["id"] for item in listed] == [created["id"]]


@pytest.mark.django_db
def test_failure_flow_through_the_api(
    api, eager, django_capture_on_commit_callbacks
):
    tasks = [
        {"name": "a", "fn": "fail", "max_attempts": 1},
        {"name": "b", "fn": "echo", "depends_on": ["a"]},
        {"name": "c", "fn": "echo"},
    ]
    workflow_id = create_workflow(api, "broken", tasks)
    created = trigger(api, django_capture_on_commit_callbacks, workflow_id)
    body = get_run(api, created["id"])
    assert body["status"] == "FAILED"
    result = by_name(body)
    assert result["a"]["status"] == "DEAD"
    assert result["a"]["error"] == "Task failed on purpose."
    assert [a["status"] for a in result["a"]["attempts"]] == ["FAILED"]
    assert result["b"]["status"] == "SKIPPED"
    assert result["b"]["error"] == "Skipped: upstream task 'a' did not succeed."
    assert result["c"]["status"] == "SUCCESS"
    listed = api.get("/api/runs/?status=FAILED").json()
    assert [item["id"] for item in listed] == [created["id"]]


@pytest.mark.django_db
def test_trigger_response_is_a_pending_snapshot(
    api, eager, django_capture_on_commit_callbacks
):
    workflow_id = create_workflow(api, "etl", DIAMOND)
    created = trigger(api, django_capture_on_commit_callbacks, workflow_id)
    assert created["status"] == "PENDING"
    assert {t["status"] for t in created["task_runs"]} == {"PENDING"}
    assert get_run(api, created["id"])["status"] == "SUCCESS"


@pytest.mark.django_db
def test_cancel_after_trigger_stops_the_run(api, eager):
    workflow_id = create_workflow(api, "etl", DIAMOND)
    created = api.post(f"/api/workflows/{workflow_id}/run/").json()
    assert get_run(api, created["id"])["status"] == "PENDING"
    cancelled = api.post(f"/api/runs/{created['id']}/cancel/")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    execute_workflow_run.delay(created["id"])
    body = get_run(api, created["id"])
    assert body["status"] == "CANCELLED"
    assert {t["status"] for t in body["task_runs"]} == {"CANCELLED"}
    assert all(t["attempts"] == [] for t in body["task_runs"])


@pytest.mark.django_db
def test_two_triggers_make_two_finished_runs(
    api, eager, django_capture_on_commit_callbacks
):
    workflow_id = create_workflow(api, "etl", DIAMOND)
    first = trigger(api, django_capture_on_commit_callbacks, workflow_id)
    second = trigger(api, django_capture_on_commit_callbacks, workflow_id)
    listed = api.get("/api/runs/").json()
    assert [item["id"] for item in listed] == [second["id"], first["id"]]
    assert [item["status"] for item in listed] == ["SUCCESS", "SUCCESS"]
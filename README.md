# Workflow Engine

A small workflow orchestration engine (think "mini Airflow") built with **Django REST Framework** and **Celery**.

You describe a workflow as a graph of tasks. The engine validates it, runs the tasks in dependency order, retries failures with exponential backoff, skips everything that depends on a dead task, and exposes the whole run history over a REST API.

## Features

- **Workflow definitions as JSON**: tasks, dependencies (`depends_on`), per-task `max_attempts`.
- **Validation on write**: shape errors, unknown task functions, and dependency cycles are rejected with `400`.
- **Dependency-aware scheduling**: a task runs only when all its upstream tasks succeeded; independent branches run in parallel through Celery.
- **Explicit state machine**: every task and run status change goes through one module that rejects illegal transitions.
- **Retries with exponential backoff**: each attempt is recorded (`Attempt` rows with its own error and timestamps).
- **Failure handling**: when a task dies, all downstream tasks become `SKIPPED`; independent branches still finish.
- **Idempotent execution**: a task result is stored once, so a duplicate Celery delivery never runs the same work twice.
- **Cancel a run** at any time.
- **360 automated tests**, deterministic (the clock and `sleep` are injected, no real waiting).

## Architecture

```
 client
   |  POST /api/workflows/{id}/run/
   v
 Django REST API ---- create_run() ----> Run + one PENDING TaskRun per task
   |                                      (one atomic transaction)
   |  after DB commit (transaction.on_commit)
   v
 Celery: execute_workflow_run(run_id)
   |
   v
 schedule_run(run)
   1. skip tasks blocked by a DEAD/SKIPPED/CANCELLED upstream
   2. find tasks whose upstream are all SUCCESS
   3. mark them all QUEUED, then dispatch each one
   v
 Celery: run_task_run(task_run_id)  (many in parallel)
   |  run_task: attempt loop with retries, executor call, Attempt rows
   |  execute_once: idempotency guard (IdempotencyRecord)
   v
 schedule_run(run) again  ->  queues the newly unblocked tasks
```

The run status is always derived from its task statuses, so it cannot drift.

## Task state machine

```
PENDING  -> QUEUED | SKIPPED | CANCELLED
QUEUED   -> RUNNING | CANCELLED
RUNNING  -> SUCCESS | FAILED | CANCELLED
FAILED   -> RETRYING | DEAD
RETRYING -> QUEUED | CANCELLED
terminal: SUCCESS, DEAD, SKIPPED, CANCELLED
```

Run status is derived:

- all tasks `SUCCESS` -> `SUCCESS`
- all tasks terminal and any `DEAD` or `SKIPPED` -> `FAILED`
- all tasks terminal with some `CANCELLED` -> `CANCELLED`
- nothing started yet -> `PENDING`, otherwise `RUNNING`

## Tech stack

Python 3.11, Django 5.2, Django REST Framework, Celery 5.7, Redis (broker), SQLite, pytest + pytest-django.

## Setup

```powershell
git clone https://github.com/isakbk/workflow-engine.git
cd workflow-engine
python -m venv env
env\Scripts\Activate          # Linux/macOS: source env/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

### Running tasks

**Quick mode (no Redis needed)**: tasks run inside the web process:

```powershell
$env:CELERY_TASK_ALWAYS_EAGER = "1"
python manage.py runserver
```

**Real mode**: needs a Redis server:

```powershell
$env:CELERY_BROKER_URL = "redis://localhost:6379/0"   # this is also the default
celery -A conf worker -l info --pool=solo             # --pool=solo is for Windows
python manage.py runserver
```

| Environment variable | Meaning | Default |
|---|---|---|
| `CELERY_BROKER_URL` | Celery broker | `redis://localhost:6379/0` |
| `CELERY_TASK_ALWAYS_EAGER` | `1` runs tasks inline, no worker | off |

## Running the tests

```powershell
python -m pytest -q
```

## Workflow definition

```json
{
  "name": "etl",
  "definition": {
    "tasks": [
      {"name": "extract", "fn": "echo"},
      {"name": "transform_a", "fn": "echo", "depends_on": ["extract"]},
      {"name": "transform_b", "fn": "echo", "depends_on": ["extract"]},
      {"name": "load", "fn": "echo", "depends_on": ["transform_a", "transform_b"], "max_attempts": 3}
    ]
  }
}
```

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | unique within the workflow |
| `fn` | yes | name of a registered executor |
| `depends_on` | no | names of upstream tasks |
| `max_attempts` | no | integer >= 1 (default 3) |
| `timeout_seconds` | no | integer >= 1 (stored, see Limitations) |

Built-in executors: `echo`, `sleep`, `fail` (always fails), `flaky` (fails on attempts 1 and 2, succeeds on attempt 3). Add your own with the `@register("name")` decorator in `engine/executors.py`.

## API

| Method | Path | Description |
|---|---|---|
| GET | `/api/health/` | health check |
| GET, POST | `/api/workflows/` | list / create workflows |
| GET, PUT, PATCH, DELETE | `/api/workflows/{id}/` | read / update / delete a workflow |
| POST | `/api/workflows/{id}/run/` | trigger a run (`201`; `400` if inactive, empty or invalid) |
| GET | `/api/runs/` | list runs, newest first; filter with `?status=SUCCESS` |
| GET | `/api/runs/{id}/` | run detail with every task run and its attempts |
| POST | `/api/runs/{id}/cancel/` | cancel an unfinished run (`400` if already finished) |

Changing the `definition` of a workflow that already had tasks bumps its `version`.

## Design decisions

- **One state-machine module** (`engine/state.py`): no code path can set a status directly, so illegal transitions are impossible.
- **Idempotency key per task run** (`run-<run_id>:<task name>`): a stored result is reused instead of re-executing, and the worker ignores any task that is not `QUEUED`.
- **`transaction.on_commit` for dispatch**: the worker only sees a run after its rows are committed.
- **"Mark all queued, then dispatch"** in the scheduler: avoids queueing the same task twice when workers finish at the same moment.
- **Injected `now()` and `sleep()`**: tests are fast and never flaky.

## Project structure

```
conf/                 Django settings, Celery app
engine/
  models.py           Workflow, Run, TaskRun, Attempt, IdempotencyRecord
  definition.py       definition validation, graph building
  graph.py            cycle detection, topological sort
  executors.py        executor registry and built-ins
  state.py            state machine, run status derivation
  runner.py           sequential runner and single-task execution with retries
  idempotency.py      execute-once guard
  scheduler.py        dependency-aware scheduling
  tasks.py            Celery tasks
  services.py         create_run, cancel_run
  views.py, serializers.py, urls.py   REST API
  tests/              360 tests
```

## Limitations and roadmap

- `timeout_seconds` and the `cron` field are stored but not enforced yet; a cron trigger (Celery beat) is planned.
- SQLite is used for development. For several workers in production, use PostgreSQL.
- Docker / docker-compose setup is planned.
- A React dashboard to browse workflows and runs is planned.

## Author

**Isak B.K.**: [GitHub](https://github.com/isakbk)
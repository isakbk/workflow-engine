
import time
from datetime import timedelta

from django.utils import timezone

from engine.models import Attempt
from engine.graph import topological_sort
from engine.state import set_status, refresh_run_status
from engine.executors import get_executor
from engine.idempotency import execute_once


class RunNotRunnable(ValueError):
    pass


def run_task(task_run, now=timezone.now, sleep=time.sleep):
    """
    Execute one TaskRun.

    Supports:
    - PENDING -> QUEUED
    - QUEUED -> RUNNING
    - Retry with exponential backoff
    - Idempotency
    - SUCCESS / DEAD
    """

    # A scheduler may already have changed PENDING to QUEUED.
    if task_run.status == "PENDING":
        set_status(task_run, "QUEUED", now=now)

    elif task_run.status == "RETRYING":
        set_status(task_run, "QUEUED", now=now)

    elif task_run.status != "QUEUED":
        raise ValueError(
            f"TaskRun is {task_run.status}, expected PENDING, QUEUED, or RETRYING."
        )

    # Retry loop
    while task_run.attempt < task_run.max_attempts:

        # Clear previous retry schedule
        task_run.next_retry_at = None
        task_run.save(update_fields=["next_retry_at"])

        # RETRYING -> QUEUED (if coming from retry)
        if task_run.status == "RETRYING":
            set_status(task_run, "QUEUED", now=now)

        # QUEUED -> RUNNING
        task_run.attempt += 1
        task_run.worker_id = "sequential-runner"

        set_status(task_run, "RUNNING", now=now)
        task_run.save()

        attempt_started = now()

        try:
            # Idempotent execution
            def func():
                executor = get_executor(task_run.fn)
                return executor(task_run, sleep=sleep)

            result = execute_once(task_run, func)

            # Success
            task_run.output = result
            task_run.error = ""
            task_run.next_retry_at = None
            task_run.save()

            Attempt.objects.create(
                task_run=task_run,
                number=task_run.attempt,
                status="SUCCESS",
                worker_id=task_run.worker_id,
                started_at=attempt_started,
                finished_at=now(),
                error="",
            )

            set_status(task_run, "SUCCESS", now=now)

            break

        except Exception as exc:

            # Save failed attempt
            task_run.error = str(exc)
            task_run.save(update_fields=["error"])

            Attempt.objects.create(
                task_run=task_run,
                number=task_run.attempt,
                status="FAILED",
                worker_id=task_run.worker_id,
                started_at=attempt_started,
                finished_at=now(),
                error=str(exc),
            )

            set_status(task_run, "FAILED", now=now)

            # Retry if attempts remain
            if task_run.attempt < task_run.max_attempts:

                delay = 2 ** (task_run.attempt - 1)

                task_run.next_retry_at = (
                    now() + timedelta(seconds=delay)
                )
                task_run.save(update_fields=["next_retry_at"])

                set_status(task_run, "RETRYING", now=now)

                sleep(delay)
                continue

            # No attempts remaining
            set_status(task_run, "DEAD", now=now)
            break

    # Refresh parent Run status
    refresh_run_status(task_run.run, now=now)

    # Return final TaskRun status
    return task_run.status


def run_workflow(run, now=timezone.now, sleep=time.sleep):
    """
    Sequential workflow runner.

    Dependency checking stays here.
    Actual task execution is delegated to run_task().
    """

    if run.status != "PENDING":
        raise RunNotRunnable(
            f"Run is {run.status}, expected PENDING."
        )

    # Set started_at when starting a PENDING run
    if run.started_at is None:
        run.started_at = now()
        run.save(update_fields=["started_at"])

    task_runs = list(run.task_runs.all())

    # Build graph from TaskRuns
    graph = {
        task_run.name: task_run.depends_on
        for task_run in task_runs
    }

    order = topological_sort(graph)

    task_map = {
        task_run.name: task_run
        for task_run in task_runs
    }

    for task_name in order:

        task_run = task_map[task_name]

        # Only PENDING tasks are handled by this sequential runner.
        if task_run.status != "PENDING":
            continue

        # Check dependencies
        blocked_by = None

        for dependency_name in task_run.depends_on:

            dependency = task_map.get(dependency_name)

            # Ignore missing dependency names
            if dependency is None:
                continue

            if dependency.status != "SUCCESS":
                blocked_by = dependency_name
                break

        # Skip if an upstream task did not succeed
        if blocked_by is not None:

            task_run.error = (
                f"Skipped: upstream task "
                f"'{blocked_by}' did not succeed."
            )
            task_run.save(update_fields=["error"])

            set_status(task_run, "SKIPPED", now=now)

            refresh_run_status(run, now=now)
            continue

        # Execute this task
        run_task(
            task_run,
            now=now,
            sleep=sleep,
        )

    return refresh_run_status(run, now=now)

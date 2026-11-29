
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


def run_workflow(run, now=timezone.now, sleep=time.sleep):

    # 1. Validate Run
    if run.status != "PENDING":
        raise RunNotRunnable(
            f"Run is {run.status}, expected PENDING."
        )

    # 2. Build dependency graph from TaskRuns
    task_runs = list(run.task_runs.all())

    graph = {
        task_run.name: task_run.depends_on
        for task_run in task_runs
    }

    order = topological_sort(graph)

    # 3. Map task names to TaskRun objects
    task_map = {
        task_run.name: task_run
        for task_run in task_runs
    }

    # 4. Execute tasks in dependency order
    for task_name in order:

        task_run = task_map[task_name]

        # 5. Check upstream dependencies
        blocked_by = None

        for dependency_name in task_run.depends_on:

            dependency = task_map.get(dependency_name)

            # Ignore missing dependency names
            if dependency is None:
                continue

            if dependency.status != "SUCCESS":
                blocked_by = dependency_name
                break

        # 6. Skip task if an upstream task did not succeed
        if blocked_by is not None:

            task_run.error = (
                f"Skipped: upstream task "
                f"'{blocked_by}' did not succeed."
            )
            task_run.save(update_fields=["error"])

            set_status(task_run, "SKIPPED", now=now)

            refresh_run_status(run, now=now)
            continue

        # 7. Retry loop
        while task_run.attempt < task_run.max_attempts:

            # Clear previous retry schedule
            task_run.next_retry_at = None
            task_run.save(update_fields=["next_retry_at"])

            # PENDING or RETRYING -> QUEUED
            set_status(task_run, "QUEUED", now=now)

            # Increment attempt
            task_run.attempt += 1
            task_run.worker_id = "sequential-runner"

            # QUEUED -> RUNNING
            set_status(task_run, "RUNNING", now=now)

            task_run.save()

            refresh_run_status(run, now=now)

            attempt_started = now()

            try:
                # 8. Execute through idempotency layer
                def func():
                    executor = get_executor(task_run.fn)
                    return executor(task_run, sleep=sleep)

                result = execute_once(task_run, func)

                # 9. Success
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

                refresh_run_status(run, now=now)

                # No more retries needed
                break

            except Exception as exc:

                # 10. Failed attempt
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

                # 11. Retry if attempts remain
                if task_run.attempt < task_run.max_attempts:

                    delay = 2 ** (task_run.attempt - 1)

                    task_run.next_retry_at = (
                        now() + timedelta(seconds=delay)
                    )
                    task_run.save(
                        update_fields=["next_retry_at"]
                    )

                    set_status(task_run, "RETRYING", now=now)

                    refresh_run_status(run, now=now)

                    sleep(delay)

                    # Continue retry loop
                    continue

                # 12. No attempts remaining
                set_status(task_run, "DEAD", now=now)

                refresh_run_status(run, now=now)

                # Exit this task's retry loop, not the outer task loop
                break

    # 13. Return final Run status
    return refresh_run_status(run, now=now)

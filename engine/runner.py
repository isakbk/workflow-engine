
from datetime import timedelta
from django.utils import timezone
import time

from engine.graph import topological_sort
from engine.state import set_status, refresh_run_status
from engine.executors import get_executor
from engine.models import Attempt


class RunNotRunnable(ValueError):
    pass


def run_workflow(run, now=timezone.now, sleep=time.sleep):

    # 1. Validate Run
    if run.status != "PENDING":
        raise RunNotRunnable(
            f"Run is {run.status}, expected PENDING."
        )

    # 2. Get TaskRuns
    task_runs = run.task_runs.all()

    # 3. Build dependency graph
    graph = {
        task.name: task.depends_on
        for task in task_runs
    }

    # 4. Topological order
    order = topological_sort(graph)

    # 5. Execute tasks
    for name in order:

        task_run = task_runs.get(name=name)

        # STEP A: Check upstream dependencies
        failed_upstream = None

        for dependency in task_run.depends_on:

            upstream = task_runs.filter(
                name=dependency
            ).first()

            if upstream is None:
                continue

            if upstream.status != "SUCCESS":
                failed_upstream = dependency
                break

        # STEP B: Skip blocked task
        if failed_upstream is not None:

            task_run.error = (
                f"Skipped: upstream task "
                f"'{failed_upstream}' did not succeed."
            )
            task_run.save()

            set_status(task_run, "SKIPPED", now=now)
            refresh_run_status(run, now=now)

            continue

        # STEP C: Retry loop
        while task_run.attempt < task_run.max_attempts:

            # Clear previous retry time
            task_run.next_retry_at = None
            task_run.save()

            # PENDING/RETRYING -> QUEUED
            set_status(task_run, "QUEUED", now=now)

            # QUEUED -> RUNNING
            task_run.attempt += 1
            task_run.worker_id = "sequential-runner"

            set_status(task_run, "RUNNING", now=now)
            task_run.save()

            refresh_run_status(run, now=now)

            attempt_started = now()

            try:
                # Execute task
                executor = get_executor(task_run.fn)
                result = executor(task_run, sleep=sleep)

                # Success
                task_run.output = result
                task_run.error = ""
                task_run.next_retry_at = None
                task_run.save()

                # Create SUCCESS Attempt
                Attempt.objects.create(
                    task_run=task_run,
                    number=task_run.attempt,
                    status="SUCCESS",
                    worker_id="sequential-runner",
                    started_at=attempt_started,
                    finished_at=now(),
                    error=""
                )

                set_status(task_run, "SUCCESS", now=now)

                # Stop retrying
                break

            except Exception as error:

                # Save failure
                task_run.error = str(error)
                task_run.save()

                # Create FAILED Attempt
                Attempt.objects.create(
                    task_run=task_run,
                    number=task_run.attempt,
                    status="FAILED",
                    worker_id="sequential-runner",
                    started_at=attempt_started,
                    finished_at=now(),
                    error=str(error)
                )

                set_status(task_run, "FAILED", now=now)

                # Check remaining attempts
                if task_run.attempt < task_run.max_attempts:

                    delay = 2 ** (task_run.attempt - 1)

                    task_run.next_retry_at = (
                        now() + timedelta(seconds=delay)
                    )
                    task_run.save()

                    # FAILED -> RETRYING
                    set_status(task_run, "RETRYING", now=now)

                    refresh_run_status(run, now=now)

                    # Wait before next attempt
                    sleep(delay)

                    # Continue retry loop

                else:
                    # No attempts remaining
                    set_status(task_run, "DEAD", now=now)

                    break

        # Refresh after task completes
        refresh_run_status(run, now=now)

    # 6. Final Run status
    return refresh_run_status(run, now=now)

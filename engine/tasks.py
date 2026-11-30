
from celery import shared_task

from engine.models import TaskRun, Run
from engine.runner import run_task
from engine.scheduler import schedule_run


@shared_task(name="engine.run_task_run")
def run_task_run(task_run_id):

    # 1. Get TaskRun
    task_run = TaskRun.objects.get(id=task_run_id)

    # 2. Only QUEUED tasks can execute
    if task_run.status != "QUEUED":
        return None

    # 3. Execute one task
    final = run_task(task_run)

    # 4. Schedule newly ready tasks
    schedule_run(
        task_run.run,
        dispatch=run_task_run.delay,
    )

    return final


@shared_task(name="engine.execute_workflow_run")
def execute_workflow_run(run_id):

    # 1. Get Run
    run = Run.objects.get(id=run_id)

    # 2. Only PENDING runs can be scheduled
    if run.status != "PENDING":
        return None

    # 3. Start dependency-aware scheduling
    schedule_run(
        run,
        dispatch=run_task_run.delay,
    )

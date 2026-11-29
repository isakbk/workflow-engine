
from celery import shared_task


@shared_task(name="engine.run_task_run")
def run_task_run(task_run_id):
    pass


@shared_task(name="engine.execute_workflow_run")
def execute_workflow_run(run_id):
    pass

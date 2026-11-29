
from engine.models import IdempotencyRecord


def execute_once(task_run, func):

    # Step 1: Check existing record
    record = IdempotencyRecord.objects.filter(
        key=task_run.idempotency_key
    ).first()

    # Step 2: If record exists, reuse result
    if record is not None:
        return record.result

    # Step 3: Execute function
    result = func()

    # Step 4: Store result if successful
    record, created = IdempotencyRecord.objects.get_or_create(
        key=task_run.idempotency_key,
        defaults={"result": result}
    )

    # Step 5: Return stored result
    return record.result

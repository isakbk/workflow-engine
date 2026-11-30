from engine.state import set_status, refresh_run_status


def ready_task_runs(run):
    """
    Return TaskRun objects that are ready to execute:
    - Status is PENDING
    - All dependencies are SUCCESS
    """
    task_runs = list(run.task_runs.all())
    
    # Build task map for dependency lookup
    task_map = {task_run.name: task_run for task_run in task_runs}
    
    ready = []
    for task_run in task_runs:
        # Only consider PENDING tasks
        if task_run.status != "PENDING":
            continue
        
        # Check all dependencies
        blocked = False
        for dep_name in task_run.depends_on:
            dep = task_map.get(dep_name)
            # Ignore missing dependencies
            if dep is None:
                continue
            # If dependency is not SUCCESS, task is not ready
            if dep.status != "SUCCESS":
                blocked = True
                break
        
        if not blocked:
            ready.append(task_run)
    
    return ready


def skip_blocked_task_runs(run, now):
    """
    Mark PENDING tasks as SKIPPED if any upstream task is DEAD or CANCELLED.
    Cascades through dependency chains.
    Returns list of skipped task names.
    """
    task_runs = list(run.task_runs.all())
    task_map = {task_run.name: task_run for task_run in task_runs}
    
    skipped = []
    
    # Keep looping until no more tasks are skipped (for cascading)
    while True:
        newly_skipped = []
        
        for task_run in task_runs:
            # Only skip PENDING tasks
            if task_run.status != "PENDING":
                continue
            
            # Check all dependencies
            blocked_by = None
            for dep_name in task_run.depends_on:
                dep = task_map.get(dep_name)
                if dep is None:
                    continue
                # If upstream is DEAD, CANCELLED, or SKIPPED, this task is blocked
                if dep.status in ["DEAD", "CANCELLED", "SKIPPED"]:
                    blocked_by = dep_name
                    break
            
            if blocked_by is not None:
                task_run.error = (
                    f"Skipped: upstream task '{blocked_by}' did not succeed."
                )
                task_run.save(update_fields=["error"])
                set_status(task_run, "SKIPPED", now=now)
                newly_skipped.append(task_run.name)
        
        if not newly_skipped:
            break
        
        skipped.extend(newly_skipped)
    
    return skipped


def schedule_run(run, now=None, dispatch=None):
    """
    Schedule a run:
    1. Skip blocked tasks
    2. Queue ready tasks
    3. Optionally dispatch queued tasks
    4. Refresh run status
    
    Returns list of queued task_run IDs.
    """
    if now is None:
        from django.utils import timezone
        now = timezone.now
    
    # Capture old status before any changes
    old_status = run.status
    
    # Set started_at when transitioning out of PENDING for the first time
    if old_status == "PENDING" and run.started_at is None:
        run.started_at = now()
        run.save(update_fields=["started_at"])
    
    # Step 1: Skip blocked tasks
    skip_blocked_task_runs(run, now=now)
    
    # Step 2: Get ready tasks and queue them
    ready = ready_task_runs(run)
    queued_ids = []
    
    for task_run in ready:
        set_status(task_run, "QUEUED", now=now)
        queued_ids.append(task_run.id)
    
    # Step 3: Dispatch if callback provided
    if dispatch:
        for task_run_id in queued_ids:
            dispatch(task_run_id)
    
    # Step 4: Refresh run status
    refresh_run_status(run, now=now)
    
    return queued_ids

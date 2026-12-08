"""Worker entry points for assistant-drafted scraper repairs."""
from app.tasks.celery_app import celery_app


async def _run(repair_id):
    from app.tasks.scrape_tasks import _task_loop_resources
    from app.services.code_repair.workflow import run
    async with _task_loop_resources(scraper=True):
        await run(repair_id)


async def _reextract(repair_id):
    from app.tasks.scrape_tasks import _task_loop_resources
    from app.services.code_repair.workflow import reextract
    async with _task_loop_resources(scraper=True):
        await reextract(repair_id)


# Sandbox replay plus two regression runs per attempt; bounded well below the
# worker's global ceiling. A killed run leaves the repair visibly "failed" on
# the next status read (see workflow.public / stale handling).
@celery_app.task(name="scrape.code_repair", soft_time_limit=3300, time_limit=3420)
def run_code_repair(repair_id: str):
    from app.tasks.scrape_tasks import _run_in_fresh_loop
    _run_in_fresh_loop(_run(repair_id))


@celery_app.task(name="scrape.code_repair_reextract", soft_time_limit=1500, time_limit=1620)
def reextract_code_repair(repair_id: str):
    from app.tasks.scrape_tasks import _run_in_fresh_loop
    _run_in_fresh_loop(_reextract(repair_id))

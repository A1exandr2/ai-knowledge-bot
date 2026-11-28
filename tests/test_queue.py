from ai_knowledge_bot.db import Database
from ai_knowledge_bot.queue import JobQueue


def create_queue(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    db.initialize()
    return db, JobQueue(db)


def test_jobs_are_claimed_in_order_and_persist_across_restart(tmp_path):
    db, queue = create_queue(tmp_path)
    user_id = db.ensure_user(123)
    first = queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")
    second = queue.enqueue(user_id, "zyxwvutsrqp", "https://youtu.be/zyxwvutsrqp", "deep")

    claimed = queue.claim_next()
    assert claimed.id == first
    assert claimed.status == "running"
    assert queue.claim_next().id == second
    assert queue.claim_next() is None

    db.close()
    reopened, queue_after_restart = create_queue(tmp_path)
    assert queue_after_restart.recover_interrupted() == 2
    assert [job.id for job in queue_after_restart.list_jobs()] == [first, second]
    assert all(job.status == "queued" for job in queue_after_restart.list_jobs())
    reopened.close()


def test_queue_rejects_invalid_mode(tmp_path):
    db, queue = create_queue(tmp_path)
    user_id = db.ensure_user(123)

    try:
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "automatic")
    except ValueError:
        pass
    else:
        raise AssertionError("invalid mode should be rejected")
    finally:
        db.close()


def test_cancel_only_cancels_queued_jobs_for_their_owner(tmp_path):
    db, queue = create_queue(tmp_path)
    user_id = db.ensure_user(123)
    job_id = queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")

    assert not queue.cancel_queued(job_id, telegram_id=999)
    assert queue.cancel_queued(job_id, telegram_id=123)
    assert queue.list_for_user(123)[0].status == "cancelled"


def test_recovery_does_not_restart_a_job_after_retry_limit(tmp_path):
    db, queue = create_queue(tmp_path)
    user_id = db.ensure_user(123)
    job_id = queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")
    queue.claim_next()
    queue.requeue(job_id)
    queue.claim_next()

    assert queue.recover_interrupted(max_attempts=2) == 0
    assert queue.list_jobs()[0].status == "failed"


def test_user_queue_includes_every_pending_job_and_recent_history(tmp_path):
    db, queue = create_queue(tmp_path)
    user_id = db.ensure_user(123)
    queued_ids = [
        queue.enqueue(user_id, "abcdefghijk", "https://youtu.be/abcdefghijk", "quick")
        for _ in range(25)
    ]
    first = queue.claim_next()
    queue.finish(first.id)

    visible_ids = [job.id for job in queue.list_for_user(123)]
    assert set(queued_ids[1:]).issubset(visible_ids)
    assert first.id in visible_ids
    db.close()

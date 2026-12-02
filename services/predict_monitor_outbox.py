import psycopg2
from psycopg2.extras import RealDictCursor

from services.config import DB_CONFIG


def _connect():
    return psycopg2.connect(**DB_CONFIG)


def enqueue_in_transaction(cur, id_part, id_die=None, trigger=None):
    cur.execute(
        """INSERT INTO rico.predict_monitor_job (id_part, id_die, trigger)
           VALUES (%s, %s, %s) ON CONFLICT DO NOTHING""",
        (str(id_part), id_die, trigger),
    )
    return cur.rowcount == 1


def enqueue(id_part, id_die=None, trigger=None):
    conn = _connect()
    try:
        with conn.cursor() as cur:
            inserted = enqueue_in_transaction(cur, id_part, id_die, trigger)
        conn.commit()
        return inserted
    finally:
        conn.close()


def recover_stale(stale_seconds=300):
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE rico.predict_monitor_job
                SET status = 'PENDING',
                    claimed_at = NULL,
                    next_attempt_at = NOW(),
                    updated_at = NOW()
                WHERE status = 'RUNNING'
                  AND claimed_at < NOW() - (%s * INTERVAL '1 second')
                """,
                (stale_seconds,),
            )
            recovered = cur.rowcount
        conn.commit()
        return recovered
    finally:
        conn.close()


def claim_batch(limit=50):
    conn = _connect()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id_job, id_part, id_die, trigger, attempts, max_attempts
                FROM rico.predict_monitor_job
                WHERE status = 'PENDING' AND next_attempt_at <= NOW()
                ORDER BY next_attempt_at, created_at
                LIMIT %s
                FOR UPDATE SKIP LOCKED
                """,
                (limit,),
            )
            jobs = [dict(row) for row in cur.fetchall()]
            for job in jobs:
                cur.execute(
                    """
                    UPDATE rico.predict_monitor_job
                    SET status = 'RUNNING',
                        claimed_at = NOW(),
                        attempts = attempts + 1,
                        updated_at = NOW()
                    WHERE id_job = %s
                    """,
                    (job["id_job"],),
                )
                job["attempts"] += 1
        conn.commit()
        return jobs
    finally:
        conn.close()


def mark_done(job_id):
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE rico.predict_monitor_job
                SET status = 'DONE',
                    completed_at = NOW(),
                    updated_at = NOW(),
                    last_error = NULL
                WHERE id_job = %s
                """,
                (job_id,),
            )
        conn.commit()
    finally:
        conn.close()


def mark_failed(job_id, error, retry_delay_seconds=60):
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id_die, id_part, attempts, max_attempts
                FROM rico.predict_monitor_job
                WHERE id_job = %s
                """,
                (job_id,),
            )
            row = cur.fetchone()
            if row is None:
                conn.commit()
                return False
            id_die, id_part, attempts, max_attempts = row
            message = str(error)[:2000]
            if attempts >= max_attempts:
                cur.execute(
                    """
                    UPDATE rico.predict_monitor_job
                    SET status = 'FAILED',
                        completed_at = NOW(),
                        updated_at = NOW(),
                        last_error = %s
                    WHERE id_job = %s
                    """,
                    (message, job_id),
                )
                cur.execute(
                    """
                    INSERT INTO rico.alert (
                        id_die, alert_type, severity, status, message,
                        enabled, created_at, updated_at
                    )
                    VALUES (%s, 'PREDICTION_FAILED', 'ERROR', 'OPEN', %s, TRUE, NOW(), NOW())
                    """,
                    (
                        id_die,
                        "Prediction/monitor failed after "
                        + str(attempts)
                        + " attempts for part "
                        + str(id_part)
                        + ": "
                        + message,
                    ),
                )
                final_failure = True
            else:
                cur.execute(
                    """
                    UPDATE rico.predict_monitor_job
                    SET status = 'PENDING',
                        claimed_at = NULL,
                        next_attempt_at = NOW() + (%s * INTERVAL '1 second'),
                        updated_at = NOW(),
                        last_error = %s
                    WHERE id_job = %s
                    """,
                    (retry_delay_seconds, message, job_id),
                )
                final_failure = False
        conn.commit()
        return final_failure
    finally:
        conn.close()

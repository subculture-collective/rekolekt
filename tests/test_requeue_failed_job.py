import uuid

import pytest
from sqlalchemy import text

from app.routes.jobs import _admin_reset_job


@pytest.mark.parametrize(("quarantine", "expected"), [(False, "pending"), (True, "failed")])
def test_requeue_revives_the_failed_recording(db_session, quarantine, expected):
    job, video = str(uuid.uuid4()), str(uuid.uuid4())
    db_session.execute(
        text("INSERT INTO jobs (id, kind, state, input_url, error) VALUES (:j, 'single', 'failed', 'x', 'no memory')"),
        {"j": job},
    )
    db_session.execute(
        text("INSERT INTO videos (id, job_id, youtube_id, idx, state, error) VALUES (:v, :j, :y, 0, 'failed', 'x')"),
        {"v": video, "j": job, "y": video[:11]},
    )
    _admin_reset_job(uuid.UUID(job), db_session, quarantine=quarantine)
    assert db_session.execute(text("SELECT state FROM videos WHERE id=:v"), {"v": video}).scalar() == expected

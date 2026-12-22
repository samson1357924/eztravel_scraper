import fcntl

from backend import expansion_jobs as jobs
from backend.revocations import open_guard
from v3_tests.test_expansion_jobs import KEY, NOW, sample


def test_guard_masks_completed_job_in_lookup_and_enqueue(tmp_path):
    jobs.enqueue(tmp_path, *KEY, NOW)
    job = jobs.claim(tmp_path, NOW)
    finished = jobs.finish(tmp_path, job, "partial", 4, NOW, sample())
    with open_guard(tmp_path, create=True) as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for read in (jobs.lookup, jobs.enqueue):
            row = read(tmp_path, *KEY, NOW)
            assert row["status"] == "unavailable" and row["result"] is None
    assert jobs.lookup(tmp_path, *KEY, NOW) == finished

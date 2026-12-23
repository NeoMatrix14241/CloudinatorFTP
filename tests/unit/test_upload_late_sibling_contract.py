"""
Source contract of the chunk handler in routes/uploads.py (5.50.11): two requests of one
parallel upload can both see the upload complete. The first queues the assembly and, for a small
file, the worker has already finished it and removed the chunk folder before the second writes
`.metadata`; that second request used to answer 500 ("[Errno 2] No such file or directory ...
.metadata", seen in `qa quick` on 2026-12-16 and reproduced about 1 run in 20 of
tests/reliability/test_concurrency.py with CLOUDINATOR_SLOW_TESTS=1).

The race itself is covered by that reliability test; these checks keep the guard in place without
a server: a folder that vanished while a job for the upload is on record is a success, and only a
vanished folder WITHOUT a job (a cancelled upload) stays an error.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / "routes" / "uploads.py").read_text(encoding="utf-8")


def _handler_tail():
    begin = SOURCE.index("# Save metadata for assembly worker")
    end = SOURCE.index('return f"Chunk {chunk_num + 1}/{total_chunks} uploaded', begin)
    return SOURCE[begin:end]


def test_a_vanished_chunk_folder_has_its_own_branch_before_the_generic_one():
    tail = _handler_tail()
    assert "except FileNotFoundError" in tail
    assert tail.index("except FileNotFoundError") < tail.index("except Exception")


def test_the_branch_answers_success_when_a_job_for_the_upload_is_on_record():
    tail = _handler_tail()
    branch = tail[
        tail.index("except FileNotFoundError") : tail.index("except Exception")
    ]
    assert "assembly_queue.get_job_status(chunk_key)" in branch
    assert "return _assembly_queued_reply(filename, file_id)" in branch


def test_without_a_job_the_branch_still_fails_and_cleans_up():
    tail = _handler_tail()
    branch = tail[
        tail.index("except FileNotFoundError") : tail.index("except Exception")
    ]
    after_job_check = branch[branch.index("get_job_status") :]
    assert "storage.cleanup_chunks" in after_job_check
    assert "Failed to queue file assembly" in after_job_check
    assert ", 500" in after_job_check


def test_all_three_completed_replies_share_one_helper():
    assert (
        len(re.findall(r"return _assembly_queued_reply\(filename, file_id\)", SOURCE))
        == 3
    )
    body = SOURCE[SOURCE.index("def _assembly_queued_reply") :]
    body = body[: body.index("\n\n\n")]
    assert '"assembly_queued": True' in body and '"status": "upload_complete"' in body

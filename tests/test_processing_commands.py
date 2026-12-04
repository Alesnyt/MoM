"""Accepted processing commands survive crashes and cannot overwrite a newer intent."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import config, control, mail, main, pipeline, store, summary_quality, worker


@pytest.fixture
def meeting(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", tmp_path / "whisper")
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(main.keys, "public_snapshot", lambda: {"connected": True})
    monkeypatch.setattr(main.processing_readiness, "transcription_status", lambda: {"ready": True})
    store.init_db()
    owner = store.create_user("commands@example.test", "unused", 10)
    store.create_meeting("command-test", "Original title", "record.wav", owner["id"])
    store.update_meeting("command-test", status="done", transcript="Original transcript", language="ru",
                         duration_seconds=17, result={"title": "Original title", "summary": "Original protocol"})
    original = store.get_meeting("command-test")
    control.release(original["id"])
    yield original, {"user_id": owner["id"]}
    control.release(original["id"])


def start_rebuild(original, *, resume=True):
    store.queue_reprocessing(original, resume_transcript=resume)
    assert store.claim_next_meeting(1) == original["id"]
    store.update_meeting(original["id"], status="analyzing" if resume else "transcribing")


def saved_command(mid):
    with store.connect() as connection:
        return store.processing_request(connection, mid)


def assert_restored(original):
    actual = store.get_meeting(original["id"])
    for field in ("result_revision", "result", "transcript", "title", "duration_seconds", "language"):
        assert actual[field] == original[field], field
    assert actual["status"] == "done"
    assert actual["status_message"] == "Остановлено"
    assert actual["error"] == "Обработка остановлена"
    assert saved_command(original["id"]) is None
    assert store.claim_next_meeting(1) is None


@pytest.mark.parametrize("late_review", [False, True])
def test_accepted_stop_survives_process_loss_and_restores_publication(meeting, late_review):
    original, actor = meeting
    start_rebuild(original, resume=not late_review)
    response = main._halt_processing(original["id"], actor, restart=False)
    assert response["status_message"] == "Останавливаю…"
    assert saved_command(original["id"]) == "stop"
    if late_review:
        # A thread may save its transcript after the command commits but
        # before it observes the stop. Startup must handle review as well.
        store.update_meeting(original["id"], status="review", transcript="Working transcript")
    control.release(original["id"])  # memory disappears on a hard restart
    store.init_db()
    assert store.requeue_interrupted_meetings() == 0
    assert_restored(original)
    assert store.requeue_interrupted_meetings() == 0
    assert summary_quality.list_snapshots() == []


def test_accepted_restart_survives_process_loss_and_keeps_recovery_snapshot(meeting):
    original, actor = meeting
    start_rebuild(original)
    main._halt_processing(original["id"], actor, restart=True)
    control.release(original["id"])
    assert store.requeue_interrupted_meetings() == 1
    queued = store.get_meeting(original["id"])
    assert queued["status"] == "queued"
    assert queued["transcript"] is None
    assert saved_command(original["id"]) is None
    assert store.requeue_interrupted_meetings() == 0
    # Stopping the new queued run recovers the original publication, not
    # the previous attempt's working transcript.
    main._halt_processing(original["id"], actor, restart=False)
    assert_restored(original)


def test_publication_checks_durable_stop_before_memory_signal(meeting):
    original, _ = meeting
    start_rebuild(original)
    with store.edit_meeting(original["id"]) as (connection, _):
        store.request_processing_action(connection, original["id"], "stop")
    assert not control.is_stopped(original["id"])
    with pytest.raises(control.ProcessingStopped):
        mail.complete_protocol(store.get_meeting(original["id"]), result={"summary": "Must not publish"})
    assert summary_quality.list_snapshots() == []
    assert control.finish(original["id"]) == "stop"
    assert_restored(original)


@pytest.mark.parametrize("memory_signal", [False, True])
def test_late_asr_cannot_publish_review_or_accept_new_protocol_after_stop(meeting, memory_signal):
    original, actor = meeting
    start_rebuild(original, resume=False)
    assert not control.is_stopped(original["id"])
    # This happens after ASR's last fast check, before its queued database save.
    accepted = main._halt_processing(original["id"], actor, restart=False)
    assert accepted["status_message"] == "Останавливаю…"
    if not memory_signal:
        control.release(original["id"])
    with pytest.raises(control.ProcessingStopped):
        pipeline._complete_transcription(original["id"], transcript="New ASR transcript",
                                         document={"speakers": [], "segments": []}, language="en")
    assert store.get_meeting(original["id"])["status"] == "transcribing"
    with pytest.raises(HTTPException) as exc:
        main.start_protocol(original["id"], user=actor)
    assert exc.value.status_code == 409
    assert control.finish(original["id"]) == "stop"
    assert_restored(original)


def test_transcript_published_before_stop_still_allows_a_new_protocol(meeting):
    original, actor = meeting
    start_rebuild(original, resume=False)
    pipeline._complete_transcription(original["id"], transcript="New ASR transcript",
                                     document={"speakers": [], "segments": []}, language="en")
    with pytest.raises(HTTPException) as exc:
        main._halt_processing(original["id"], actor, restart=False)
    assert exc.value.status_code == 409
    assert main.start_protocol(original["id"], user=actor)["status"] == "queued"
    assert control.finish(original["id"]) == ""
    assert store.get_meeting(original["id"])["status"] == "queued"


def test_latest_durable_action_wins_over_older_in_memory_restart(meeting):
    original, actor = meeting
    start_rebuild(original)
    main._halt_processing(original["id"], actor, restart=True)
    with store.edit_meeting(original["id"]) as (connection, _):
        store.request_processing_action(connection, original["id"], "stop")
    assert control.finish(original["id"]) == "stop"
    assert_restored(original)


def test_new_stop_cannot_be_erased_by_restart_acknowledgement(meeting, monkeypatch):
    original, actor = meeting
    start_rebuild(original)
    main._halt_processing(original["id"], actor, restart=True)
    control.bind_job(original["id"], SimpleNamespace(done=lambda: False))
    entered, release, requested, returned = (threading.Event() for _ in range(4))
    real_queue = store.queue_reprocessing

    def paused_queue(row, **kwargs):
        entered.set()
        assert release.wait(3)
        return real_queue(row, **kwargs)

    def stop():
        requested.set()
        try:
            return main._halt_processing(original["id"], actor, restart=False)
        finally:
            returned.set()

    monkeypatch.setattr(store, "queue_reprocessing", paused_queue)
    with ThreadPoolExecutor(max_workers=2) as pool:
        ack = pool.submit(control.finish, original["id"])
        assert entered.wait(3)
        newer = pool.submit(stop)
        assert requested.wait(3)
        # Without command serialization the second handler can commit here,
        # then the paused old acknowledgement erases that accepted stop.
        returned.wait(.2)
        release.set()
        assert ack.result(timeout=3) == "restart"
        assert newer.result(timeout=3)["status"] == "done"
    assert control.finish(original["id"]) == ""
    assert_restored(original)


def test_failed_command_transaction_does_not_signal_stop(meeting, monkeypatch):
    original, actor = meeting
    start_rebuild(original)

    def fail(*args, **kwargs):
        raise OSError("cannot commit command")

    monkeypatch.setattr(store, "update_meeting", fail)
    with pytest.raises(OSError):
        main._halt_processing(original["id"], actor, restart=False)
    assert not control.is_stopped(original["id"])
    assert saved_command(original["id"]) is None
    assert store.get_meeting(original["id"])["status"] == "analyzing"


def test_stopped_first_attempt_is_not_requeued_after_process_loss(meeting):
    original, actor = meeting
    store.update_meeting(original["id"], result=None, transcript=None, status="queued")
    assert store.claim_next_meeting(1) == original["id"]
    main._halt_processing(original["id"], actor, restart=False)
    control.release(original["id"])
    assert store.requeue_interrupted_meetings() == 0
    stopped = store.get_meeting(original["id"])
    assert stopped["status"] == "error"
    assert stopped["error"] == "Обработка остановлена"
    assert stopped["result"] is None
    assert store.claim_next_meeting(1) is None


def test_failed_worker_cannot_strand_new_restart_before_release(meeting, monkeypatch):
    original, actor = meeting
    start_rebuild(original)
    control.bind_job(original["id"], SimpleNamespace(done=lambda: False))
    entered, release, requested, returned = (threading.Event() for _ in range(4))
    real_finish = store.finish_processing_error

    def paused_failure(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return real_finish(*args, **kwargs)

    def fallback():
        worker._finish_failed_job(original["id"])
        control.release(original["id"])

    def restart():
        requested.set()
        try:
            return main._halt_processing(original["id"], actor, restart=True)
        except HTTPException as exc:
            return exc.status_code
        finally:
            returned.set()

    monkeypatch.setattr(store, "finish_processing_error", paused_failure)
    with ThreadPoolExecutor(max_workers=2) as pool:
        failed = pool.submit(fallback)
        assert entered.wait(3)
        command = pool.submit(restart)
        assert requested.wait(3)
        returned.wait(.2)
        release.set()
        failed.result(timeout=3)
        # The failure was already being committed. The API must reject the
        # now-terminal operation, rather than accept a command no worker owns.
        assert command.result(timeout=3) == 409
    assert saved_command(original["id"]) is None
    actual = store.get_meeting(original["id"])
    assert actual["status"] == "done" and actual["result_revision"] == original["result_revision"]


def test_failed_worker_applies_already_accepted_restart_instead_of_downgrading_it(meeting):
    original, actor = meeting
    start_rebuild(original)
    main._halt_processing(original["id"], actor, restart=True)
    worker._finish_failed_job(original["id"])
    control.release(original["id"])
    assert saved_command(original["id"]) is None
    assert store.get_meeting(original["id"])["status"] == "queued"
    assert store.claim_next_meeting(1) == original["id"]


def test_ack_after_error_rollback_does_not_downgrade_restored_protocol(meeting):
    original, actor = meeting
    start_rebuild(original)
    main._halt_processing(original["id"], actor, restart=False)
    store.finish_processing_error(original["id"], status_message="Error", error="Provider error")
    assert control.finish(original["id"]) == "stop"
    assert_restored(original)


@pytest.mark.parametrize("restart", [False, True])
def test_retry_waits_for_old_command_ack_but_not_for_finished_worker_cleanup(meeting, restart):
    original, actor = meeting
    start_rebuild(original)
    control.bind_job(original["id"], SimpleNamespace(done=lambda: False))
    main._halt_processing(original["id"], actor, restart=restart)
    # Early setup failures can restore done before worker.finally acknowledges
    # the command. A fresh run must not erase that still-pending command.
    store.finish_processing_error(original["id"], status_message="Missing key", error="Missing key")
    with pytest.raises(HTTPException) as exc:
        main.retry_meeting(original["id"], user=actor, mode="protocol")
    assert exc.value.status_code == 409
    assert "остановки или перезапуска" in exc.value.detail
    assert saved_command(original["id"]) == ("restart" if restart else "stop")
    assert control.finish(original["id"]) == ("restart" if restart else "stop")
    assert control.is_stopped(original["id"])  # old worker is still cleaning up
    if not restart:
        assert main.retry_meeting(original["id"], user=actor, mode="protocol")["status"] == "queued"
    assert control.finish(original["id"]) == ""
    assert store.get_meeting(original["id"])["status"] == "queued"
    assert store.claim_next_meeting(1, exclude_ids=(original["id"],)) is None
    control.release(original["id"])
    assert store.claim_next_meeting(1) == original["id"]


@pytest.mark.parametrize("restart", [False, True])
def test_speaker_rebuild_cannot_erase_command_waiting_for_ack(meeting, restart):
    original, actor = meeting
    start_rebuild(original)
    main._halt_processing(original["id"], actor, restart=restart)
    store.finish_processing_error(original["id"], status_message="Error", error="Setup failed")
    document = {"speakers": [{"id": "S1", "name": "New speaker"}],
                "segments": [{"speaker": "S1", "text": "New transcript", "start": 0, "end": 1}]}
    with pytest.raises(HTTPException) as exc:
        with store.edit_meeting(original["id"]) as (connection, row):
            main._save_segments(connection, original["id"], document, row["result"], rebuild=True)
    assert exc.value.status_code == 409
    actual = store.get_meeting(original["id"])
    assert actual["result_revision"] == original["result_revision"]
    assert actual["transcript"] == original["transcript"]
    assert saved_command(original["id"]) == ("restart" if restart else "stop")


@pytest.mark.parametrize("restart", [False, True])
def test_protocol_start_rejects_review_with_an_unacknowledged_command(meeting, restart):
    original, actor = meeting
    start_rebuild(original, resume=False)
    main._halt_processing(original["id"], actor, restart=restart)
    # Older code could expose review after a stop; keep enqueue safe for such
    # a row as well, rather than clear it before recovery/acknowledgement.
    store.update_meeting(original["id"], status="review", transcript="Working ASR transcript")
    with pytest.raises(HTTPException) as exc:
        main.start_protocol(original["id"], user=actor)
    assert exc.value.status_code == 409
    assert "остановки или перезапуска" in exc.value.detail
    assert saved_command(original["id"]) == ("restart" if restart else "stop")


@pytest.mark.parametrize("restart", [False, True])
def test_retention_preserves_pending_command_and_releases_protection_after_ack(meeting, restart):
    original, actor = meeting
    store.update_user(original["user_id"], archive_limit=1)
    start_rebuild(original)
    main._halt_processing(original["id"], actor, restart=restart)
    store.finish_processing_error(original["id"], status_message="Error", error="Setup failed")
    # A different worker finishes while the first worker has not acknowledged
    # its command. The provisional done row is not yet eligible for eviction.
    newer = store.create_meeting("newer-command", "Newer", "new.wav", original["user_id"])
    mail.complete_protocol(newer, result={"summary": "Newer protocol"})
    assert store.get_meeting(original["id"]) is not None
    assert saved_command(original["id"]) == ("restart" if restart else "stop")
    assert len(store.list_meetings(original["user_id"])) == 2
    assert control.finish(original["id"]) == ("restart" if restart else "stop")
    assert saved_command(original["id"]) is None
    if restart:
        assert store.claim_next_meeting(1) == original["id"]
        mail.complete_protocol(store.get_meeting(original["id"]), result={"summary": "Restarted result"})
        assert store.get_meeting(newer["id"]) is None
    else:
        removed = store.prune_user_meetings(original["user_id"], protect_id=newer["id"])
        assert [row["id"] for row in removed] == [original["id"]]
    assert len(store.list_meetings(original["user_id"])) == 1


def test_retention_does_not_pin_a_stale_command_from_an_older_attempt(meeting):
    original, _ = meeting
    store.update_user(original["user_id"], archive_limit=1)
    start_rebuild(original)
    with store.connect() as connection:
        connection.execute(
            "INSERT INTO processing_requests SELECT id, 'restart', processing_attempt - 1 FROM meetings WHERE id=?",
            (original["id"],),
        )
    store.finish_processing_error(original["id"], status_message="Error", error="Setup failed")
    newer = store.create_meeting("newer-command", "Newer", "new.wav", original["user_id"])
    mail.complete_protocol(newer, result={"summary": "Newer protocol"})
    assert store.get_meeting(original["id"]) is None
    with store.connect() as connection:
        assert connection.execute("SELECT count(*) FROM processing_requests").fetchone()[0] == 0


def test_stale_command_from_previous_attempt_does_not_cancel_new_generation(meeting):
    original, _ = meeting
    start_rebuild(original)
    with store.connect() as connection:
        previous = connection.execute("SELECT processing_attempt FROM meetings WHERE id=?", (original["id"],)).fetchone()[0]
    store.queue_reprocessing(store.get_meeting(original["id"]), resume_transcript=True)
    assert store.claim_next_meeting(1) == original["id"]
    with store.connect() as connection:
        connection.execute("INSERT INTO processing_requests VALUES (?, 'stop', ?)", (original["id"], previous))
    assert saved_command(original["id"]) is None
    assert control.finish(original["id"]) == ""
    assert store.requeue_interrupted_meetings() == 1
    assert store.get_meeting(original["id"])["status"] == "queued"
    assert store.claim_next_meeting(1) == original["id"]
    mail.complete_protocol(store.get_meeting(original["id"]), result={"summary": "New published result"})
    assert store.get_meeting(original["id"])["result"]["summary"] == "New published result"
    assert len(summary_quality.list_snapshots()) == 1


def test_upgrade_adds_command_schema_without_rewriting_existing_publication(meeting):
    original, _ = meeting
    with store.connect() as connection:
        connection.execute("DROP TABLE processing_requests")
        connection.execute("ALTER TABLE meetings DROP COLUMN processing_attempt")
    store.init_db()
    actual = store.get_meeting(original["id"])
    assert actual["result_revision"] == original["result_revision"]
    assert "processing_attempt" not in actual
    start_rebuild(original)
    with store.connect() as connection:
        assert connection.execute("SELECT processing_attempt FROM meetings WHERE id=?", (original["id"],)).fetchone()[0] == 1

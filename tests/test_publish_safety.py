"""Offline regressions for the manual handoff, account binding and private receipts."""
import json
from unittest.mock import patch

import pytest

import app


def _offline_clip(tmp_path, db):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"offline")
    app.Image.new("RGB", (1280, 720), "#456789").save(video.with_suffix(".jpg"))
    rid = db.create_recording("1", "offline", "挑战", str(video), app.now_text(), source_id="test")
    db.finish_recording(rid, "complete", str(video), app.now_text(), 60)
    transcript = video.with_suffix(".transcript.json")
    app.write_json_atomic(transcript, {"segments": [{"start": 0, "end": 60, "text": "顺利过关"}]})
    db.update_recording_analysis(rid, str(transcript), "挑战成功", [])
    cid = db.create_clip(rid, "顺利过关", 0, 60, str(video), review_status="ready")
    db.set_clip_status(cid, "complete")
    return cid


@pytest.mark.integration
@pytest.mark.parametrize(("mode", "expected_private"), [
    ("normal", 0), ("private", 1), ("risk", 1), ("new_risk", 1), ("changed_setting", 1), ("private_retry", 1),
])
def test_automatic_post_visibility(tmp_path, mode, expected_private):
    settings = app.Settings(base_dir=str(tmp_path), publish_visibility="self" if mode in {"private", "private_retry"} else "public")
    db = app.Database(tmp_path / "auto.db")
    service = app.RecorderService(settings, db, app.queue.Queue())
    cid = _offline_clip(tmp_path, db)
    settings.publish_account_id = db.upsert_cookie_account("test", "DedeUserID=41; SESSDATA=test; bili_jct=test", "publish")
    submitted = []

    def request(url, method, body, *_args):
        if "/cover/up" in url:
            if mode == "new_risk":
                db.set_clip_review(cid, "manual_review", ["privacy"], {"visual_review": {"approved": False}})
            if mode == "changed_setting":
                settings.publish_visibility = "self"
            return {"code": 0, "data": {"url": "https://example.invalid/cover.jpg"}}
        assert "/add/v3" in url and method == "POST"
        submitted.append(json.loads(body)["is_only_self"])
        # Changing the default after submission must not alter the expected receipt.
        settings.publish_visibility = "public" if expected_private else "self"
        return {"code": 0, "data": {"bvid": "BV-test"}}

    try:
        if mode == "risk":
            db.set_clip_review(cid, "ready", ["privacy"], {"visual_review": {"approved": True}})
        with patch.object(service, "_schedule_upload"):
            uid = service.enqueue_upload(cid, auto=True)
            task = db.get_upload(uid)["task_id"]
            if mode == "private_retry":
                db.update_task(task, status="error")
                settings.publish_visibility = "public"
                service.retry_upload(uid)
        with (patch.object(app.BilibiliUploader, "_upload_video", return_value=("test", 42)),
              patch.object(app.BilibiliUploader, "_json", side_effect=request),
              patch.object(app.BilibiliUploader, "find_receipt", return_value={
                  "state": -50 if expected_private else 0, "bvid": "BV-test", "is_only_self": expected_private,
              })):
            service._upload_worker(uid, task)
        row = db.get_upload(uid)
        assert submitted == [expected_private], row["error"]
        metadata = json.loads(row["metadata_json"])
        assert row["status"] == "success" and db.get_task(task)["status"] == "complete"
        assert metadata["visibility"] == metadata["submission"]["visibility"] == ("self" if expected_private else "public")
        assert service.upload_preview(uid)["is_only_self"] == expected_private
        if mode in {"risk", "new_risk"}:
            assert "仅限私密" in metadata["review_warning"]
        db.set_clip_review(cid, "ready", ["do_not_publish"], {})
        with pytest.raises(RuntimeError, match="拒绝传播"):
            service.enqueue_upload(cid, auto=True)
    finally:
        service.stop()
        db.close()


@pytest.mark.integration
def test_archive_cancelled_upload_and_restore_without_posting(tmp_path):
    settings = app.Settings(base_dir=str(tmp_path), publish_account_id=1)
    db = app.Database(tmp_path / "archive.db")
    service = app.RecorderService(settings, db, app.queue.Queue())
    try:
        cid = _offline_clip(tmp_path, db)
        with patch.object(service, "_schedule_upload") as schedule:
            uid = service.enqueue_upload(cid, auto=True)
            task = db.get_upload(uid)["task_id"]
            schedule.assert_called_once_with(uid, task)
            schedule.reset_mock()
            db.set_upload_task(uid, 0)  # Task committed, upload back-reference not yet written.
            with pytest.raises(ValueError):
                db.archive_uploads([uid], completed_only=False)
            db.set_upload_task(uid, task)
            assert db.claim_task(task)
            service.cancel_task(task)
            with pytest.raises(ValueError):
                db.archive_uploads([uid], completed_only=False)
            db.update_task(task, status="cancelled")
            assert db.archive_uploads([uid], completed_only=False) == [uid]
            assert db.get_task(task)["archived"] and not db.list_tasks()
            with pytest.raises(ValueError):
                db.archive_uploads([uid], completed_only=False)
            with pytest.raises(ValueError):
                service.retry_task(task)
            with pytest.raises(ValueError):
                db.update_upload_batch([uid], "旧选择", 21)
            assert service.enqueue_upload(cid, auto=True) == uid
            assert db.get_upload(uid)["archived"] and not db.list_uploads() and db.stats()["uploads"] == 0
            assert service.enqueue_upload(cid) == uid
            assert [row["id"] for row in db.list_uploads()] == [uid]
            schedule.assert_not_called()
    finally:
        service.stop()
        db.close()


@pytest.mark.integration
def test_archive_completed_snapshot_includes_older_pages_and_protects_receipts(tmp_path):
    db = app.Database(tmp_path / "snapshot.db")
    try:
        cid = _offline_clip(tmp_path, db)
        with db._connect() as conn:
            conn.executemany("""INSERT INTO uploads(clip_id,account_id,status,bvid,created_at,updated_at)
                                VALUES(?,?,'success',?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
                             [(cid, i, f"BV{i}") for i in range(1, 502)])
        pending = db.create_upload(cid, "待核对", "", "", 21, 502, metadata={"submission": {"cid": 42}})
        with pytest.raises(ValueError):
            db.archive_uploads([pending], completed_only=False)
        snapshot = db.completed_upload_ids()
        assert len(snapshot) == 501 and pending not in snapshot
        # One result changed and another arrived after the confirmation dialog opened.
        db.update_upload(snapshot[0], "processing", bvid="BV-check")
        db.update_upload(pending, "success", bvid="BV-late")
        assert set(db.archive_uploads(snapshot, completed_only=True)) == set(snapshot[1:])
        assert db.completed_upload_ids() == [pending]
        assert {row["id"] for row in db.list_uploads()} == {pending, snapshot[0]}
        assert db.stats()["uploads"] == 2
        history = db.get_upload(snapshot[-1])
        assert history["archived"] and history["bvid"] == f"BV{history['account_id']}"
        assert db.create_upload(cid, "重复", "", "", 21, history["account_id"]) == history["id"]
    finally:
        db.close()


@pytest.mark.integration
def test_incomplete_post_response_is_not_a_rejection(tmp_path):
    video = tmp_path / "test.mp4"
    video.write_bytes(b"offline video")
    cover = video.with_suffix(".jpg")
    app.Image.new("RGB", (1280, 720), "#445566").save(cover)
    uploader = app.BilibiliUploader(lambda: "bili_jct=offline")
    answers = [{"code": 0, "data": {"url": "https://example.invalid/cover.jpg"}}, {}]
    with patch.object(uploader, "_upload_video", return_value=("offline", 123)), patch.object(uploader, "_json", side_effect=answers):
        with pytest.raises(RuntimeError, match="核对平台稿件") as error:
            uploader.upload(video, "测试稿", "", "直播", 21, cover)
        assert not isinstance(error.value, app.SubmissionRejected)


@pytest.mark.integration
def test_manual_draft_and_receipt(tmp_path):
    settings = app.Settings(base_dir=str(tmp_path), publish_visibility="public")
    db = app.Database(tmp_path / "isolated.db")
    service = app.RecorderService(settings, db, app.queue.Queue())
    video = tmp_path / "sample.mp4"
    video.write_bytes(b"offline video")
    app.Image.new("RGB", (1280, 720), "#445566").save(video.with_suffix(".jpg"))
    rid = db.create_recording("1", "offline", "挑战", str(video), app.now_text(), source_id="sample")
    db.finish_recording(rid, "complete", str(video), app.now_text(), 60)
    transcript = video.with_suffix(".transcript.json")
    app.write_json_atomic(transcript, {"segments": [{"start": 0, "end": 60, "text": "挑战成功"}]})
    db.update_recording_analysis(rid, str(transcript), "挑战成功", [])
    cid = db.create_clip(rid, "挑战", 0, 60, str(video), review_status="ready")
    db.set_clip_status(cid, "complete")
    a = db.upsert_cookie_account("A", "DedeUserID=31; SESSDATA=offline", "publish")
    b = db.upsert_cookie_account("B", "DedeUserID=32; SESSDATA=offline", "publish")
    try:
        with patch.object(service, "_schedule_upload") as schedule:
            uid = service.enqueue_upload(cid)
            assert not db.get_upload(uid)["task_id"] and not db.requeue_running_tasks()
            assert not service.upload_preview(uid)["confirmation"]
            with pytest.raises(ValueError):
                service.retry_upload(uid)
            settings.publish_account_id = a
            assert service.enqueue_upload(cid) == uid
            old = service.upload_preview(uid)
            assert old["account"] == "A" and old["is_only_self"] == 0
            settings.publish_account_id = b
            with pytest.raises(ValueError):
                service.confirm_upload(uid, old["confirmation"])
            settings.publish_account_id = a
            settings.publish_visibility = "self"
            with pytest.raises(ValueError):
                service.confirm_upload(uid, old["confirmation"])
            stale = service.upload_preview(uid)["confirmation"]
            db.update_upload_fields(uid, "新标题", "", "直播", 21)
            with pytest.raises(ValueError):
                service.confirm_upload(uid, stale)
            schedule.assert_not_called()
            preview = service.upload_preview(uid)
            assert preview["is_only_self"] == 1 and preview["title"] == "新标题"
            service.confirm_upload(uid, preview["confirmation"])
            row = db.get_upload(uid)
            task = row["task_id"]
            schedule.assert_called_once_with(uid, task)
            assert row["account_id"] == a and json.loads(row["metadata_json"])["visibility"] == "self"
            assert service.enqueue_upload(cid) == uid and len(db.list_uploads()) == 1
            with pytest.raises(ValueError):
                db.update_upload_fields(uid, "竞态", "", "", 21)
            with pytest.raises(ValueError):
                db.update_upload_batch([uid], "竞态", 21)
        settings.publish_account_id = b
        with patch.object(app.BilibiliUploader, "upload", side_effect=RuntimeError("offline")) as upload:
            service._upload_worker(uid, task)
            assert upload.call_args.args[-2] == "self"
        with pytest.raises(ValueError):
            service.retry_upload(uid)
        settings.publish_account_id = a
        db.set_upload_metadata(uid, {"visibility": "public"})
        assert service.enqueue_upload(cid) == uid and db.get_task(task)["status"] == "error"
        assert service.upload_preview(uid)["is_only_self"] == 1
        with patch.object(app.BilibiliUploader, "upload") as upload:
            db.update_task(task, status="queued")
            service._upload_worker(uid, task)
            upload.assert_not_called()
            assert "确认" in db.get_task(task)["error"]
            db.set_clip_review(cid, "manual_review", ["privacy"], {"visual_review": {"approved": False}})
            db.set_upload_metadata(uid, {"review_override": True})
            db.update_task(task, status="queued")
            service._upload_worker(uid, task)
            upload.assert_not_called()
            assert "隐私" in db.get_task(task)["error"]
            # A restart after the checkpoint must reconcile, even with the old "uploading" state.
            db.update_upload(uid, "uploading")
            db.set_upload_metadata(uid, {"auto": True, "submission": {"cid": 123}})
            db.update_task(task, status="queued")
            assert [item["id"] for item in db.list_receipt_uploads()] == [uid]
            settings.publish_account_id = b
            with patch.object(app.BilibiliUploader, "find_receipt", autospec=True,
                              return_value={"state": -50, "bvid": "BV-test"}) as query:
                service._upload_worker(uid, task)
            assert query.call_args.args[0].account_id == a
            assert db.get_upload(uid)["status"] == "success" and not db.list_receipt_uploads()
            upload.assert_not_called()
    finally:
        service.stop()
        db.close()


@pytest.mark.integration
def test_v7_review_is_scoped_to_the_original_post(tmp_path):
    path = tmp_path / "v7.db"
    db = app.Database(path)
    rid = db.create_recording("1", "review", "录播", "video.mp4", app.now_text())
    cid = db.create_clip(rid, "成片", 0, 60, "clip.mp4")
    first, second = (db.create_upload(cid, "稿件", "", "", 21, account,
                                     metadata={"receipt": {"state": -50}}) for account in (1, 2))
    for uid in (first, second):
        db.update_upload(uid, "success", bvid=f"BV{uid}")
    with db._connect() as conn:
        conn.execute("DROP TABLE private_reviews")
        db._migrate_private_reviews(conn)
        conn.execute("INSERT INTO private_reviews VALUES(?,?,?,?)", (cid, first, "approved", app.now_text()))
        conn.execute("PRAGMA user_version=7")
    db.close()
    migrated = app.Database(path)
    # Historical decisions stay intact but no review API is needed for posting.
    assert not hasattr(migrated, "review_private_upload")
    with migrated._connect() as conn:
        assert [tuple(r) for r in conn.execute("SELECT upload_id,decision FROM private_reviews")] == [(first, "approved")]
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    migrated.close()

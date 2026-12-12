"""Isolated task races, recovery and transcript-only processing."""
import json
import os
import sqlite3
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import app
from streamclip import recording_files
from streamclip.ui.qt.bridge import _instance_lock, recording_detail


@pytest.fixture
def service(tmp_path):
    settings = app.Settings(base_dir=str(tmp_path), transcription_provider="local", auto_slice=True,
                            ffmpeg_path=os.getenv("LIVECLIP_TEST_FFMPEG", "ffmpeg"))
    settings.ensure_dirs()
    db = app.Database(tmp_path / "isolated.db")
    worker = app.RecorderService(settings, db, app.queue.Queue())
    try:
        yield worker
    finally:
        worker.stop()
        db.close()


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["recording", "clip"])
def test_shared_implicit_recording_subtitles(service, tmp_path, kind):
    db = service.db
    rid = db.create_recording("1", "managed", "managed", "", app.now_text())
    folder = recording_files.allocate(tmp_path, db.get_recording(rid))
    source, subtitles = folder / "source.mp4", folder / "transcript.srt"
    source.write_bytes(b"video")
    subtitles.write_bytes(b"subtitles")
    db.finish_recording(rid, "complete", str(source), app.now_text(), 10)
    if kind == "recording":
        other = tmp_path / "other.mp4"
        oid = db.create_recording("1", "other", "other", str(other), app.now_text(), source_type="local")
        db.finish_recording(oid, "complete", str(other), app.now_text(), 10)
        db.update_recording_analysis(oid, str(subtitles), "", [])
        delete = service.delete_recording
    else:
        other = folder / "transcript.mp4"
        oid = db.create_clip(rid, "custom", 0, 2, str(other))
        db.set_clip_status(oid, "complete")
        delete = service.delete_clip
    other.write_bytes(b"other")
    with pytest.raises(ValueError, match="仍被"):
        delete(oid)
    assert other.is_file() and subtitles.read_bytes() == b"subtitles"


@pytest.mark.unit
def test_single_instance(tmp_path):
    lock = _instance_lock(tmp_path)
    assert lock and _instance_lock(tmp_path / ".") is None
    lock.unlock()
    assert _instance_lock(tmp_path)


@pytest.mark.integration
def test_queue_and_restart(service):
    db = service.db
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def first():
        started.set()
        release.wait(5)

    service._schedule_task(101, first, local_asr=True)
    assert started.wait(2)
    try:
        service._schedule_task(101, finished.set, local_asr=True)
        other = threading.Event()
        service._schedule_task(102, other.set)
        assert other.wait(2) and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(2)
    for kind in ("analysis", "clip", "replay_download", "media_import", "recover"):
        tid, _ = db.create_task(kind, "cancel", {})
        assert db.claim_task(tid)
        db.request_task_cancel(tid)
        assert not db.complete_task_if_active(tid, "不能成功", {})
    tid, _ = db.create_task("analysis", "continue", {})
    assert db.claim_task(tid)
    assert [task["id"] for task in db.requeue_running_tasks()] == [tid]
    assert all(t["status"] == "cancelled" for t in db.list_tasks() if t["id"] != tid)


@pytest.mark.integration
def test_monitor_survives_bad_tasks_and_poll_failure(service):
    db = service.db
    broken = []
    for kind, data in (("clip", "[]"), ("recover", '{"recording_id":"bad"}'), ("analysis", "null")):
        tid, _ = db.create_task(kind, "broken", {})
        with db._connect() as conn:
            conn.execute("UPDATE tasks SET payload_json=? WHERE id=?", (data, tid))
        broken.append(tid)
    cancelled, _ = db.create_task("upload", "cancel", {"upload_id": 1})
    valid, _ = db.create_task("recover", "ok", {"recording_id": 42})

    def cancel_then_fail(_, task_id):
        db.request_task_cancel(task_id)
        raise RuntimeError("cancelled concurrently")

    def next_poll(delay):
        assert delay >= service.settings.poll_interval
        if rooms.call_count == 2:
            service.stop_event.set()

    with (patch.object(service, "_schedule_upload", side_effect=cancel_then_fail),
          patch.object(service, "_schedule_task") as scheduled, patch.object(service.ffmpeg, "ensure_tools"),
          patch.object(db, "list_rooms", side_effect=[sqlite3.OperationalError("busy"), []]) as rooms,
          patch.object(service.stop_event, "wait", side_effect=next_poll)):
        service.start()
        service.monitor_thread.join(timeout=3)
        assert rooms.call_count == 2 and not service.monitor_thread.is_alive()
        assert [call.args[0] for call in scheduled.call_args_list] == [valid]
    assert all(db.get_task(tid)["status"] == "error" for tid in broken)
    with pytest.raises(ValueError):
        service.retry_task(broken[0])
    assert db.get_task(broken[0])["status"] == "error"
    assert db.get_task(cancelled)["status"] == "cancelled"


@pytest.mark.integration
@pytest.mark.parametrize("has_live_time", [True, False])
def test_reopen_while_merging(service, has_live_time):
    service.settings.auto_slice = service.settings.danmaku_enabled = False
    service.settings.record_retry_count = 0
    service.db.add_room("1", "直播")
    live = dict(live_status=True, title="直播", live_time="a" if has_live_time else "")
    merging, restarted = threading.Event(), threading.Event()
    release, finish_next = threading.Event(), threading.Event()

    def capture(args, **kwargs):
        Path(args[-1]).write_bytes(b"part")
        if merging.is_set():
            restarted.set()
        return SimpleNamespace(stdin=None, poll=lambda: 0)

    def merge(parts, target):
        if not merging.is_set():
            merging.set()
            assert release.wait(5)
        else:
            assert finish_next.wait(5)
        target.write_bytes(parts[0].read_bytes())
        return target

    with (patch.object(app.BilibiliClient, "room_info", return_value=live),
          patch.object(app.BilibiliClient, "stream_urls", return_value=["offline"]),
          patch.object(app.subprocess, "Popen", side_effect=capture) as spawn,
          patch.object(service.ffmpeg, "ensure_tools"), patch.object(service.ffmpeg, "duration", return_value=10),
          patch.object(service.ffmpeg, "merge_recording_parts", side_effect=merge)):
        try:
            service.check_now()
            assert merging.wait(3)
            old = service._active["1"]
            service.check_now()
            assert service._active["1"] is old
            if has_live_time:
                live["live_time"] = "b"
            else:
                live["live_status"] = False
                service.check_now()
                live["live_status"] = True
            service.check_now()
            new = service._active["1"]
            assert new is not old and restarted.wait(3)
            service.stop_recording("1")
            finish_next.set()
            new["future"].result(timeout=3)
            service.check_now()
            assert service.active_room_ids() == {"1"} and not service._active
            with pytest.raises(ValueError, match="收尾"):
                service.delete_recording(old["recording_id"])
            if not has_live_time:
                with patch("streamclip.pipeline.recorder.wait", side_effect=lambda jobs: release.set()) as waiting:
                    service.stop()
                    waiting.assert_called_once_with([old["future"]])
        finally:
            release.set()
            finish_next.set()
        old["future"].result(timeout=3)
        service.check_now()
        assert not service.active_room_ids() and spawn.call_count == 2


@pytest.mark.integration
def test_cancel_during_render(service):
    db = service.db
    payload = dict(recording_id=7, start=2, end=9, title="新任务", auto=True)
    tid, _ = db.create_task("clip", "video", payload)

    def render(*args):
        assert args[3] == "新任务"
        db.request_task_cancel(tid)
        return 5

    with patch.object(service, "_create_clip_sync", side_effect=render), patch.object(service, "enqueue_upload") as post:
        service._create_clip_task(dict(payload, title="过期任务"), tid)
        post.assert_not_called()
        assert db.get_task(tid)["status"] == "cancelled"
        assert service._queue_clip_task("video", payload) == (tid, False)


@pytest.mark.integration
def test_retranscribe_and_reuse(service, tmp_path):
    db = service.db
    source = tmp_path / "voice.mp4"
    source.write_bytes(b"test")
    rid = db.create_recording("1", "live", "title", str(source), app.now_text())
    db.finish_recording(rid, "complete", str(source), app.now_text(), 10)
    db.update_recording_analysis(rid, "", "原总结", [{"title": "原高光"}])
    with (patch.object(service, "_schedule_task") as schedule, patch.object(service.ffmpeg, "extract_audio"),
          patch("streamclip.asr.local.local_asr_installed", return_value=True),
          patch("streamclip.pipeline.analysis.Transcriber.transcribe", return_value=[{"start": 1, "end": 4, "text": "更新"}]) as speech,
          patch("app.analyze_transcript", return_value=("新总结", [])) as llm, patch.object(service, "_auto_slice") as cut):
        tid = service.analyze_recording(rid, force=True, asr_only=True)
        assert schedule.call_args.kwargs["local_asr"]
        service._analyze_recording(rid, tid)
        row = db.get_recording(rid)
        assert db.get_task(tid)["status"] == "complete", db.get_task(tid)["error"]
        assert row["summary"] == "原总结" and "原高光" in row["highlights_json"]
        llm.assert_not_called()
        cut.assert_not_called()
        transcript = Path(row["transcript_path"])
        original = transcript.read_bytes()
        assert "更新" in source.with_suffix(".transcript.srt").read_text(encoding="utf-8")
        stamp = transcript.stat().st_mtime_ns
        tid = service.analyze_recording(rid, force=True, reuse_transcript=True)
        service._analyze_recording(rid, tid)
        assert db.get_task(tid)["status"] == "complete", db.get_task(tid)["error"]
        assert db.get_recording(rid)["summary"] == "新总结" and speech.call_count == 1
        assert transcript.stat().st_mtime_ns == stamp
        speech.return_value = []
        tid = service.analyze_recording(rid, force=True, asr_only=True)
        service._analyze_recording(rid, tid)
        assert db.get_task(tid)["status"] == "error" and transcript.read_bytes() == original


@pytest.mark.media
def test_recover_recording(service, tmp_path):
    db = service.db
    source = tmp_path / "live.part01.ts"
    second = tmp_path / "live.part02.ts"
    for part, color in ((source, "red"), (second, "green")):
        subprocess.run([service.settings.ffmpeg_path, "-loglevel", "error", "-f", "lavfi", "-i",
                        f"color=c={color}:size=320x240:rate=25", "-f", "lavfi", "-i", "sine=frequency=440",
                        "-t", "2", "-c:v", "libx264", "-c:a", "aac", str(part)], check=True, timeout=30)
    original = [part.read_bytes() for part in (source, second)]
    rid = db.create_recording("1", "live", "interrupted", str(source), app.now_text(),
                              metadata={"capture_starts": [0, 60]})
    db.finish_recording(rid, "recording", str(source), "", 0)
    service._mark_interrupted_recordings()
    assert recording_detail(db.get_recording(rid))["canRecover"] and not db.active_recording("1")
    final = tmp_path / "live.mp4"
    final.write_bytes(b"do not overwrite")
    with patch.object(service, "_schedule_task"), patch.object(service, "analyze_recording") as analyze:
        tid = service.recover_recording(rid)
        service._recover_recording(rid, tid)
        assert db.get_task(tid)["status"] == "error" and final.read_bytes() == b"do not overwrite"
        final.unlink()
        tid = service.recover_recording(rid)
        service._recover_recording(rid, tid)
        assert db.get_task(tid)["status"] == "complete", db.get_task(tid)["error"]
        row = db.get_recording(rid)
        assert row["status"] == "complete" and final.is_file() and Path(row["path"]) == final
        assert 3.8 < row["duration"] < 4.3 and 1.8 < json.loads(row["song_breaks"])[0] < 2.2
        assert original == [part.read_bytes() for part in (source, second)]
        analyze.assert_not_called()


@pytest.mark.media
def test_cover_only_reuses_real_video(service, tmp_path):
    db = service.db
    source = tmp_path / "pattern.mp4"
    service.settings.llm_model = ""
    service.ffmpeg.ensure_tools()
    subprocess.run([service.settings.ffmpeg_path, "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=25", "-f", "lavfi", "-i", "sine=frequency=440",
                    "-t", "5", "-c:v", "libx264", "-c:a", "aac", str(source)], check=True, timeout=30)
    rid = db.create_recording("1", "cover", "test", str(source), app.now_text())
    db.finish_recording(rid, "complete", str(source), app.now_text(), 5)
    with patch.object(service.ffmpeg, "clip", wraps=service.ffmpeg.clip) as encode:
        cid = service._create_clip_sync(rid, .1, 3.1, "画面", False, candidate={"cover_text": "第一版"})
        video = Path(db.get_clip(cid)["path"])
        original, stamp = video.read_bytes(), video.stat().st_mtime_ns
        cover = video.with_suffix(".jpg").read_bytes()
        assert service._create_clip_sync(rid, .1, 3.1, "画面", False, candidate={"cover_text": "改了\n封面"}) == cid
        assert video.stat().st_mtime_ns == stamp and video.read_bytes() == original
        assert video.with_suffix(".jpg").read_bytes() != cover and encode.call_count == 1
        other = service._create_clip_sync(rid, .2, 3.2, "画面", False)
        assert other != cid and db.get_clip(other)["path"] != str(video) and encode.call_count == 2
        assert video.read_bytes() == original

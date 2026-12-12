"""Exercise candidate review, cut generation and re-scanning using real SQLite and FFmpeg."""
from pathlib import Path
from queue import Queue
import argparse
import subprocess
import tempfile
import threading
import time
from unittest.mock import Mock, patch

from app import Database, RecorderService, Settings, now_text
from song_audio import AudioScores, SongVerification
from song_netease import NeteaseClient, NeteaseError, SongMatch
from song_workflow import SongSpans, probe_points, quiet_edge, split_tracks


def check_segments():
    singing = AudioScores(.8, .7, .05)
    music = AudioScores(.01, .8, .05)
    chat = AudioScores(.01, .02, .9)
    mixed = AudioScores(.47, .16, .44)
    quiet = AudioScores(.21, .07, .02)

    def detect(sequence):
        spans = SongSpans()
        found = [hit for i, score in enumerate(sequence) if (hit := spans.push(i*4, i*4+4, score))]
        tail = spans.finish()
        return found + ([tail] if tail else [])

    assert detect([music, music, chat, music, singing, singing, music, chat, chat, chat]) == [(12, 28)]
    assert not detect([music]*12) and not detect([mixed]*12)
    assert not detect([singing] + [music]*8 + [quiet])
    assert detect([singing]*2 + [music, music, quiet]*60) == [(0, 24)]
    assert detect([quiet, singing]) == [(0, 8)] and detect([quiet]*3) == [(0, 12)]
    assert detect([singing]*2 + [chat]*2 + [singing]*2) == [(0, 8), (16, 24)]
    assert detect([singing]*2 + [music]*9 + [singing]*2) == [(0, 52)]
    assert detect([singing]*2 + [music]*12 + [singing]*2) == [(0, 24), (24, 64)]
    assert detect([singing]*2 + [chat] + [singing]*2) == [(0, 20)]
    assert detect([music]*15 + [singing]*3 + [music]*10) == [(28, 88)]

    levels = [0]*51 + [190]*158 + [0]*40
    assert quiet_edge(levels, 4, True, 0, 16) == 4.9
    assert quiet_edge(levels, 20, False, 9, 24) == 21.1
    assert quiet_edge(levels, 4, True, 0, 4.5) == 4
    assert quiet_edge([50]*120, 4, True, 0, 12) == 4
    for length in (8, 16, 20, 32, 63, 65, 160, 380, 1200):
        probes = list(probe_points(17, 17+length, {20: .8, 38: .6, 49: .9}))
        assert 1 <= len(probes) <= 6
        previous = 17
        for at, width in probes:
            assert previous <= at and 2 <= width <= 16 and at + width <= 17+length
            previous = at + width
    hits = [(at, SongMatch(num, str(num), "", 100, at - (num-1)*100, None))
            for at, num in ((12, 1), (65, 1), (120, 2), (155, 2))]
    assert split_tracks(hits, [], 0, 200) == [(0, 100, "1"), (100, 200, "2")]
    cross = (92, SongMatch(1, "1", "", 100, 92, None))
    assert split_tracks([*hits[:2], cross, *hits[2:]], [], 0, 200) == split_tracks(hits, [], 0, 200)
    assert not split_tracks(hits[:-1], [], 0, 200)
    assert not split_tracks([*hits[:-1], (180, hits[-1][1])], [], 0, 200)


def run():
    check_segments()
    singing = AudioScores(.8, .7, .05)

    with tempfile.TemporaryDirectory(prefix="streamclip-song-check-") as folder:
        settings = Settings(base_dir=folder)
        settings.ensure_dirs()
        db = Database(Path(folder) / "check.db")
        db.add_room("123", "测试主播")
        db.add_room("321", "第二个直播间")
        service = RecorderService(settings, db, Queue())
        workflow = service.songs
        service._schedule_task = lambda _tid, runner: runner()
        assert not db.get_room("123")["song_enabled"]
        workflow.configure("123", True)
        service.ffmpeg.ensure_tools()
        source = settings.recordings_path / "test.mp4"
        subprocess.run([settings.ffmpeg_path, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=blue:s=160x90:r=10", "-f", "lavfi", "-i", "sine=frequency=385",
                        "-t", "20", "-c:v", "libx264", "-c:a", "aac", str(source)], check=True, timeout=30)
        rid = db.create_recording("123", "test", "回归录播", str(source), now_text())
        assert not workflow.list_source_recordings()
        db.finish_recording(rid, "complete", str(source), now_text(), 20)
        old_signature = workflow.signature(source)
        assert [item["id"] for item in workflow.list_source_recordings()] == [rid]
        workflow._save_candidate((rid, "123", old_signature), 8, 8, 16, "", "短误报", False)
        workflow.dismiss(workflow.list_candidates("123")[0]["id"])
        workflow._analyzer = Mock()
        workflow._analyzer.classify_pcm.return_value = singing
        with patch.object(NeteaseClient, "recognize", return_value=None):
            assert db.get_task(workflow.scan(rid))["status"] == "complete"
            row, = workflow.list_candidates("123")
            assert row["status"] == "review" and "未识别" in row["reason"] and row["title"] == ""
            assert not workflow.list_candidates("321") and not db.list_clips()
            assert (row["start"], row["end"]) == (0, 20)
            assert Path(row["source_path"]).name == "source.mp4" and not source.exists()
            assert old_signature == row["signature"] == workflow.signature(Path(row["source_path"]))
            assert db.ui_revisions()["song_candidates"] > 0

        # Two reads of the same growing part add and then extend the live range.
        stop = Mock()
        stop.wait.side_effect = [False, False, True]
        stop.is_set.return_value = False
        with patch.object(service.ffmpeg, "duration", side_effect=[11, 20]):
            workflow.watch_part(rid, "123", "回归录播", Path(row["source_path"]), 0, stop)
            deadline = time.monotonic() + 10
            while workflow.live_revision < 3 and time.monotonic() < deadline:
                time.sleep(.025)
        assert workflow.live_revision == 3 and len(workflow.list_candidates("123")) == 1

        workflow._analyzer.reference_embedding.return_value = (1.,)
        workflow.set_reference("321", rid, 3, 14)
        workflow._analyzer.reference_embedding.return_value = ()
        try:
            workflow.set_reference("321", rid, 0, 9)
        except ValueError as exc:
            assert "独唱" in str(exc)
        else:
            raise AssertionError("An unusable sample replaced the previous voice reference")
        assert db.get_room("321")["song_reference_start"] == 3
        workflow._analyzer.reference_embedding.return_value = (1.,)
        hit = SongMatch(101, "歌曲", "歌手", 21, None, None)
        with patch.object(NeteaseClient, "recognize", return_value=hit), patch.object(NeteaseClient, "lyrics", return_value="[00:00]测试"):
            workflow._analyzer.verify.return_value = SongVerification(True, "主播与歌词段落已核验")
            with db._connect() as conn:
                conn.execute("UPDATE recordings SET song_breaks='[8]' WHERE id=?", (rid,))
            workflow.scan(rid, "321")
            row2, = workflow.list_candidates("321")
            assert row2["status"] == "review" and "断流" in row2["reason"]
            workflow._analyzer.verify.assert_not_called()
            with db._connect() as conn:
                conn.execute("UPDATE recordings SET song_breaks='[]' WHERE id=?", (rid,))
            workflow.scan(rid, "321")
            auto, = workflow.list_candidates("321")
            assert auto["status"] == "complete" and auto["title"] == "歌曲"
            workflow._analyzer.verify.assert_called_once()
            workflow.scan(rid, "321")
            assert len(db.list_clips()) == 1
        with patch.object(NeteaseClient, "recognize", side_effect=NeteaseError("服务离线")):
            workflow._analyzer.verify.return_value = SongVerification(False, "多段声音接近主播样本")
            result, = workflow._verify(source, 0, 20, None, [], ((1.,), ""), [], {}, 0)
            assert not result[-1] and "服务离线" in result[3] and "主播样本" in result[3]
        with patch.object(NeteaseClient, "recognize", side_effect=[hit, None, None]), patch.object(NeteaseClient, "lyrics") as lyrics:
            result, = workflow._verify(source, 0, 100, None, [], ((1.,), ""), [], {}, 0)
            assert not result[-1] and "仅一处" in result[3] and result[2] == hit.title
            lyrics.assert_not_called()
        with patch.object(NeteaseClient, "recognize", side_effect=[hit, hit, None, None]):
            result, = workflow._verify(source, 0, 240, None, [], ((1.,), ""), [], {}, 0)
            assert not result[-1] and "半段" in result[3]
        def medley(_source, at, _end):
            return SongMatch(1 if at < 100 else 2, "前曲" if at < 100 else "后曲", "", 100, at % 100, None)
        with patch.object(NeteaseClient, "recognize", side_effect=medley):
            parts = workflow._verify(source, 0, 200, None, [], ((), "无样本"), [], {}, 0)
            assert [p[:3] for p in parts] == [(0, 100, "前曲"), (100, 200, "后曲")] and not any(p[-1] for p in parts)
            conflict, = workflow._verify(source, 0, 200, None, [100], ((), "无样本"), [], {}, 0)
            assert not conflict[-1] and "多首" in conflict[3] and "断流" in conflict[3]
        # Queue a second draft before the cancelled callback has left the executor.
        waiting = []
        service._schedule_task = lambda _id, runner: waiting.append(runner)
        tid = workflow.render(row["id"], "旧草稿", 1, 17)
        queued, = workflow.list_candidates("123")
        assert (queued["status"], queued["title"], queued["start"], queued["end"]) == ("queued", "旧草稿", 1, 17)
        try:
            workflow.render(row["id"], "未提交", 3, 13)
        except ValueError as exc:
            assert "排队" in str(exc)
        else:
            raise AssertionError("排队期间不能报告修改成功")
        assert workflow.list_candidates("123") == [queued] and len(waiting) == 1
        service.cancel_task(tid)
        workflow._save_candidate((rid, "123", old_signature), 0, 0, 20, "重扫", "自动出片", True)
        draft, = workflow.list_candidates("123")
        assert draft["status"] == "review" and draft["title"] == "旧草稿" and len(waiting) == 1
        assert workflow.render(row["id"], "手动歌名", 2, 15) == tid and len(waiting) == 2
        for callback in waiting:
            callback()
        service._schedule_task = lambda _id, runner: runner()
        assert db.get_task(tid)["status"] == "complete", db.get_task(tid)
        manual, = workflow.list_candidates("123")
        assert manual["status"] == "complete" and manual["title"] == "手动歌名"
        assert manual["start"] == 2 and manual["end"] == 15
        assert abs(service.ffmpeg.duration(Path(manual["clip_path"])) - 13) < .2
        workflow._save_candidate((rid, "123", old_signature), 4, 4, 20, "重复识别", "测试", True)
        assert workflow.list_candidates("123") == [manual] and len(db.list_clips()) == 2

        # Deletion leaves an explicit, editable restore option. A scan must not recreate the file.
        service.delete_clip(manual["clip_id"])
        removed, = workflow.list_candidates("123")
        assert removed["status"] == "removed" and not removed["clip_path"] and not Path(manual["clip_path"]).exists()
        with patch.object(NeteaseClient, "recognize") as recognize:
            assert db.get_task(workflow.scan(rid))["status"] == "complete"
            recognize.assert_not_called()
        assert workflow.list_candidates("123") == [removed] and len(db.list_clips()) == 1
        render_clip = service.ffmpeg.clip

        def cancel_during_render(source, path, start, end):
            assert workflow.list_candidates("123")[0]["status"] == "rendering"
            render_clip(source, path, start, end)
            service.cancel_task(tid)

        with patch.object(service.ffmpeg, "clip", side_effect=cancel_during_render):
            assert workflow.render(row["id"], "手动歌名", 3, 16) == tid
        assert db.get_task(tid)["status"] == "cancelled" and not Path(manual["clip_path"]).exists()
        assert workflow.list_candidates("123")[0]["status"] == "removed" and len(db.list_clips()) == 1
        occupied = Path(manual["clip_path"].replace("手动歌名", "重新生成"))
        occupied.write_bytes(b"existing file")
        assert workflow.render(row["id"], "重新生成", 4, 17) == tid
        restored, = workflow.list_candidates("123")
        assert restored["status"] == "complete" and restored["clip_id"] != manual["clip_id"]
        assert (restored["title"], restored["start"], restored["end"]) == ("重新生成", 4, 17)
        assert Path(restored["clip_path"]).is_file() and len(db.list_clips()) == 2
        assert occupied.read_bytes() == b"existing file" and Path(restored["clip_path"]) != occupied
        assert not list(settings.clips_path.glob(".song-*"))
        manual = restored

        def cancel_after_decode(_rec, task_id):
            service.cancel_task(task_id)
            return [], [], {}

        with patch.object(workflow, "_windows", side_effect=cancel_after_decode):
            assert db.get_task(workflow.scan(rid))["status"] == "cancelled"
        # Queued cancellation must leave a retryable task after restarting the app.
        service._schedule_task = lambda _id, _runner: None
        pending = workflow.scan(rid, "321")
        service.cancel_task(pending)
        assert db.get_task(pending)["status"] == "cancelled"
        assert not db.requeue_running_tasks()
        assert workflow.scan(rid, "321") == pending and db.get_task(pending)["status"] == "queued"
        assert db.claim_task(pending)
        service.cancel_task(pending)
        assert not db.requeue_running_tasks() and db.get_task(pending)["status"] == "cancelled"
        assert db.clear_finished_tasks([pending]) == 1
        service.retry_task(pending)
        assert db.get_task(pending)["status"] == "queued" and not db.get_task(pending)["archived"]
        assert db.claim_task(pending)
        service._schedule_task = lambda _id, runner: runner()
        with patch.object(NeteaseClient, "recognize", return_value=None):
            service._resume_persisted_tasks()
        assert db.get_task(pending)["status"] == "complete"

        with db._connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0] == 0
            conn.execute("PRAGMA user_version=0")
        migrated = Database(db.path)
        try:
            with migrated._connect() as conn:
                assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
                assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            assert migrated.get_room("123")["song_enabled"] == 1
            assert migrated.get_room("321")["song_reference_signature"] == old_signature
            assert len(workflow.list_candidates()) == 2 and len(migrated.list_clips()) == 2
        finally:
            migrated.close()
        service.delete_recording(rid)
        assert not workflow.list_source_recordings() and db.get_room("321")["song_reference_recording"] == 0
        assert len(workflow.list_candidates()) == 2 and Path(manual["clip_path"]).is_file()
        service.delete_clip(manual["clip_id"])
        assert not workflow.list_candidates("123") and len(workflow.list_candidates("321")) == 1
        service.stop()
        db.close()
    print("Song workflow passed: segmentation, room isolation, review, reconnect, local MP4, repeat scans")


def check_live_sample(sample):
    """Feed a real sung sample at live speed, then use the recorded media for a local cut."""
    with tempfile.TemporaryDirectory(prefix="streamclip-live-song-") as folder:
        settings = Settings(base_dir=folder)
        settings.ensure_dirs()
        db = Database(Path(folder) / "song.db")
        db.add_room("123", "真实歌声样本")
        service = RecorderService(settings, db, Queue())
        service._schedule_task = lambda _id, runner: runner()
        songs = service.songs
        songs.configure("123", True)
        service.ffmpeg.ensure_tools()
        ts = settings.recordings_path / "live.ts"
        rid = db.create_recording("123", "live", "歌声样本", str(ts), now_text())
        stopped = threading.Event()
        seen = False
        capture = [settings.ffmpeg_path, "-v", "error", "-re", "-stream_loop", "-1", "-i", str(sample),
                   "-f", "lavfi", "-i", "color=s=160x90:r=10", "-t", "21", "-map", "1:v:0", "-map", "0:a:0",
                   "-c:v", "libx264", "-c:a", "aac", "-flush_packets", "1", "-f", "mpegts", str(ts)]
        with subprocess.Popen(capture) as proc:
            try:
                songs.watch_part(rid, "123", "歌声样本", ts, 0, stopped)
                deadline = time.monotonic() + 45
                while proc.poll() is None and time.monotonic() < deadline:
                    seen |= any(row["status"] == "live" for row in songs.list_candidates("123"))
                    time.sleep(.25)
                assert proc.poll() == 0 and seen, "录制中的真实歌声未出现在候选列表"
            finally:
                stopped.set()
                if proc.poll() is None:
                    proc.kill()
        source = service.ffmpeg.merge_recording_parts([ts], ts.with_suffix(".mp4"))
        db.finish_recording(rid, "complete", str(source), now_text(), service.ffmpeg.duration(source))
        assert db.get_task(songs.scan(rid))["status"] == "complete"
        row, = [r for r in songs.list_candidates("123") if r["status"] == "review"]
        assert row["end"] - row["start"] >= 8
        print(f"真实样本识别结果 {row['start']:.2f}～{row['end']:.2f} 秒 · {row['reason']}")
        songs.render(row["id"], row["title"] or "歌声样本", row["start"], row["end"])
        clip, = db.list_clips()
        assert service.ffmpeg.duration(Path(clip["path"])) >= 8
        service.executor.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-sample", type=Path, help="选用一段有持续演唱的测试音频，实际录制并识曲")
    args = parser.parse_args()
    run()
    if args.live_sample:
        check_live_sample(args.live_sample)

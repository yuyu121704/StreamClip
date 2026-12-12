"""Room-scoped song detection and local export. Times always refer to the source video."""
from __future__ import annotations

import contextlib
import json
import logging
import subprocess
import tempfile
import threading
from collections import deque
from itertools import groupby
from pathlib import Path
from statistics import median

from song_audio import WINDOW_SECONDS as WINDOW
from streamclip.common import TaskCancelled

BYTE_RATE = 16000 * 2
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class SongSpans:
    """Confirm singing locally before extending over music. Shared by live and file scans."""
    def __init__(self):
        self.recent = deque(maxlen=11)  # 32 seconds of intro + 3 decision windows
        self.first = None
        self.last_voice = self.last_music = 0.

    def push(self, t, end, scores):
        voice = scores.singing if scores.singing >= 0.17 and scores.singing > scores.speech * 1.1 else 0.
        music = scores.music >= 0.35 and scores.speech < 0.40 and scores.music > scores.speech * 1.25
        self.recent.append((t, music, voice))
        if voice:
            recent = list(self.recent)
            hits = [(at, score) for at, _, score in recent[-3:] if score]
            sustained = (len(hits) >= 2 and max(s for _, s in hits) >= .30) or (
                len(hits) == 3 and min(s for _, s in hits) >= .20)
            if self.first is None and sustained:
                anchor = self.first = hits[0][0]
                for before, musical, _ in reversed(recent):
                    if before >= anchor:
                        continue
                    if not musical or anchor - before > 32:
                        break
                    self.first = before
            if self.first is not None and (sustained or t == self.last_voice):
                self.last_voice = self.last_music = end
                return None
        if self.first is None:
            return None
        if music:
            self.last_music = end
        if end - self.last_music >= 8 or end - self.last_voice >= 48:
            return self.finish()
        return None

    def current(self):
        if self.first is not None:
            # Long instrumental gaps can connect verses, but only keep a short unconfirmed outro.
            return self.first, min(self.last_music, self.last_voice + 16)
        return None

    def finish(self):
        result = self.current()
        self.first = None
        if result:
            while self.recent and self.recent[0][0] < result[1]:
                self.recent.popleft()
        return result


def quiet_edge(levels, at, opening, lower, upper):
    """Snap only to a local quiet-to-loud transition in 100 ms mean absolute amplitudes."""
    center = round(at * 10)
    for i in sorted(range(max(4, center - 30), min(len(levels) - 3, center + 31)), key=lambda i: abs(i - center)):
        quiet, sound = levels[i-4:i], levels[i:i+4]
        if not opening:
            quiet, sound = sound, quiet
        if min(sound) >= max(24, 6 * max(quiet)):
            edge = (i + (-2 if opening else 2)) / 10
            if lower <= edge <= upper:
                return edge
    return at


def probe_points(start, end, singing):
    """Spread independent fingerprints across a performance, preferring audible vocals."""
    duration = end - start
    count = 1 + sum(duration >= threshold for threshold in (32, 64, 128, 300, 360))
    for i in range(count):
        left = start + duration * i / count
        right = start + duration * (i + 1) / count
        middle = (left + right) / 2
        points = [t for t in singing if left <= t and t + WINDOW <= right]
        if points:
            best = max(points, key=lambda t: singing[t] - abs(t + WINDOW/2 - middle) / (right - left))
            middle = best + WINDOW/2
        yield max(left, min(middle - 8, right - 16)), min(duration, 16.)


def split_tracks(hits, levels, start, end):
    """Suggest separate review clips only when independent song clocks agree on every change."""
    # A fingerprint straddling a track change cannot independently establish either clock.
    full = [(at, hit) for at, hit in hits if hit.offset is not None and hit.duration and hit.offset + 16 <= hit.duration]
    groups = [list(group) for _, group in groupby(full, key=lambda pair: pair[1].song_id)]
    if len(groups) < 2 or len({g[0][1].song_id for g in groups}) != len(groups):
        return []
    if {hit.song_id for _, hit in hits} != {hit.song_id for _, hit in full}:
        return []
    clocks = []
    for group in groups:
        origins = [at - hit.offset for at, hit in group]
        if len(origins) < 2 or max(origins) - min(origins) > 5:
            return []
        clocks.append((median(origins), median(hit.duration for _, hit in group)))
    edges = [start]
    for i in range(1, len(groups)):
        earlier, duration = clocks[i-1]
        later, _ = clocks[i]
        if abs(earlier + duration - later) > 8:
            return []
        at = (earlier + duration + later) / 2
        lower, upper = groups[i-1][-1][0] + 16, groups[i][0][0]
        if not lower <= at <= upper:
            return []
        edges.append(quiet_edge(levels, at, True, lower, upper))
    edges.append(end)
    return [(edges[i], edges[i+1], group[0][1].title) for i, group in enumerate(groups)]


def pcm_args(ffmpeg, path, start=0, length=None):
    args = [str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1"]
    if start:
        args += ["-ss", str(start)]
    args += ["-i", str(path), "-map", "0:a:0", "-vn"]
    if length is not None:
        args += ["-t", str(length)]
    # Restore timestamp gaps before assigning window offsets on the video timeline.
    return args + ["-af", "aresample=16000:async=1:first_pts=0", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"]


class SongWorkflow:
    def __init__(self, service, root, signature, validate_range, transcript_reader, transcript_path, filename):
        self.service = service
        self.db = service.db
        self.root = root
        self.signature = signature
        self.validate_range = validate_range
        self.transcript_reader = transcript_reader
        self.transcript_path = transcript_path
        self.filename = filename
        self._live = {}
        self.live_revision = 0
        self._lock = threading.RLock()
        self._model_lock = threading.Lock()
        self._analyzer = None

    def analyzer(self):
        from song_audio import SongAudioAnalyzer
        with self._model_lock:
            if self._analyzer is None:
                self._analyzer = SongAudioAnalyzer(self.root / "tools/song-models", self.service.settings.ffmpeg_path)
            return self._analyzer

    def configure(self, room_id, enabled):
        with self.db._connect() as conn:
            if not conn.execute("UPDATE rooms SET song_enabled=? WHERE room_id=?", (int(bool(enabled)), room_id)).rowcount:
                raise ValueError("直播间不存在")
        self.service.emit("song", "已更新房间歌切设置", room_id=room_id)

    def _source(self, recording_id):
        rec = self.service.recording_media(int(recording_id))
        if not rec or rec["deleted"] or rec["status"] in ("starting", "recording", "stopping", "error") or not Path(rec["path"]).is_file() or rec["duration"] <= 0:
            raise ValueError("请选择已完成且可读取的录播")
        return rec

    def set_reference(self, room_id, recording_id, start, end):
        rec = self._source(recording_id)
        start, end = self.validate_range(start, end, rec["duration"])
        if not 8 <= end - start <= 60:
            raise ValueError("请选择 8～60 秒能清楚听到主播独唱的片段")
        source = Path(rec["path"])
        signature = self.signature(source)
        if not self.analyzer().reference_embedding(source, start, end):
            raise ValueError("没有检测到足够且一致的独唱，请换一段歌声清晰、没有聊天或原唱的样本")
        if self.signature(source) != signature:
            raise ValueError("声音样本录播已变化，请重新选择")
        with self.db._connect() as conn:
            if not conn.execute("""UPDATE rooms SET song_reference_recording=?,song_reference_start=?,
                song_reference_end=?,song_reference_signature=? WHERE room_id=?""",
                (recording_id, start, end, signature, room_id)).rowcount:
                raise ValueError("直播间不存在")
        self.service.emit("song", "已保存主播演唱参考", room_id=room_id)

    def list_source_recordings(self):
        with self.db._connect() as conn:
            return [dict(row) for row in conn.execute("""SELECT id,room_id,title,started_at,path,duration
                FROM recordings WHERE deleted=0 AND status='complete' AND duration>0 ORDER BY id DESC""")]

    def list_candidates(self, room_id=""):
        with self.db._connect() as conn:
            rows = [dict(r) for r in conn.execute("""SELECT s.id,s.recording_id,s.room_id,s.signature,s.anchor,
                s.start,s.end,s.title,s.reason,s.clip_id,r.title AS recording_title,r.path AS source_path,
                r.duration,CASE WHEN c.deleted=0 THEN c.path END AS clip_path,
                CASE WHEN c.deleted=0 THEN 'complete'
                     WHEN t.status IN ('queued','retry') THEN 'queued'
                     WHEN t.status='running' THEN 'rendering'
                     WHEN c.deleted=1 THEN 'removed'
                     ELSE s.status END AS status
                FROM song_candidates s JOIN recordings r ON r.id=s.recording_id
                LEFT JOIN clips c ON c.id=s.clip_id
                LEFT JOIN tasks t ON t.kind='song_render' AND t.unique_key=CAST(s.id AS TEXT)
                WHERE (r.deleted=0 OR c.deleted=0) AND (s.status!='complete' OR c.id IS NOT NULL)
                AND s.status!='dismissed' AND (?='' OR s.room_id=?) ORDER BY s.recording_id DESC,s.start""",
                (room_id, room_id))]
        with self._lock:
            live = [dict(item) for items in self._live.values() for item in items
                    if not room_id or item["room_id"] == room_id]
        return live + rows

    def _task(self, kind, key, payload, force=False):
        tid, created = self.db.create_task(kind, key, payload, force=force)
        if not created:
            raise ValueError("该候选正在排队或生成，未应用新的修改" if kind == "song_render" else "该录播正在排队或检测")
        self.service._schedule_task(tid, lambda: self.run(kind, payload, tid))
        return tid

    def scan(self, recording_id, room_id=""):
        rec = self._source(recording_id)
        room_id = room_id or rec["room_id"]
        if not self.db.get_room(room_id):
            raise ValueError("请选择用于比对演唱参考的直播间")
        return self._task("song_scan", f"{recording_id}/{room_id}", {"recording_id": recording_id, "room_id": room_id}, True)

    def dismiss(self, candidate_id):
        with self.db._connect() as conn:
            if not conn.execute("""UPDATE song_candidates SET status='dismissed' WHERE id=?
                AND (status='review' OR (status='complete' AND EXISTS (
                    SELECT 1 FROM clips WHERE id=song_candidates.clip_id AND deleted=1)))
                AND NOT EXISTS (SELECT 1 FROM tasks WHERE kind='song_render' AND unique_key=?
                    AND status IN ('queued','retry','running'))""", (int(candidate_id), str(candidate_id))).rowcount:
                raise ValueError("该候选已处理或正在出片")
        self.service.emit("song", "已忽略候选")

    def _candidate(self, candidate_id):
        with self.db._connect() as conn:
            return conn.execute("""SELECT s.*,c.deleted FROM song_candidates s
                LEFT JOIN clips c ON c.id=s.clip_id WHERE s.id=?""", (int(candidate_id),)).fetchone()

    def render(self, candidate_id, title, start, end, *, auto=False):
        if not str(title).strip():
            raise ValueError("请填写歌名")
        row = self._candidate(candidate_id)
        rebuild = bool(row and row["status"] == "complete" and row["deleted"] and not auto)
        if not row or (row["status"] != "review" and not rebuild):
            raise ValueError("该候选已处理或正在出片")
        rec = self._source(row["recording_id"])
        start, end = self.validate_range(start, end, rec["duration"])
        payload = {"recording_id": rec["id"], "candidate_id": row["id"],
                   "title": str(title).strip()[:160], "start": start, "end": end}
        if rebuild:
            payload["replace_clip_id"] = row["clip_id"]
        return self._task("song_render", str(row["id"]), payload, force=rebuild)

    def _check(self, tid):
        if self.service.stop_event.is_set() or self.service._task_cancelled(tid):
            raise InterruptedError("歌切任务已停止")

    def _complete(self, tid, clip_id=None, conn=None):
        result = {"clip_id": clip_id} if clip_id else {}
        if self.service.stop_event.is_set() or not self.db.complete_task_if_active(tid, "歌切任务完成", result, conn=conn):
            raise InterruptedError("歌切任务已停止")

    def run(self, kind, payload, tid):
        if not self.db.claim_task(tid):
            return
        try:
            # A cancelled task ID may have been queued again with a different title and range.
            latest = json.loads(self.db.get_task(tid)["payload_json"])
            if (not isinstance(latest, dict) or latest.get("recording_id") != payload["recording_id"]
                    or latest.get("candidate_id") != payload.get("candidate_id")):
                raise ValueError("歌切任务与录播或候选不匹配，请重新提交")
            payload = latest
            self._check(tid)
            self.service.ffmpeg.ensure_tools()
            if kind == "song_scan":
                self._scan(payload, tid)
                self._complete(tid)
            else:
                self._export(payload, tid)
        except Exception as exc:
            cancelled = isinstance(exc, (InterruptedError, TaskCancelled)) or self.service._task_cancelled(tid)
            self.db.update_task(tid, status="cancelled" if cancelled else "error",
                                message="歌切任务已取消" if cancelled else "歌切任务失败", error=str(exc))
            self.service.emit("warning", f"歌切任务：{exc}")
        finally:
            if kind == "song_render" and payload.get("candidate_id"):
                with self.db._connect() as conn:
                    conn.execute("UPDATE song_candidates SET status='review' WHERE id=? AND status='rendering'", (payload["candidate_id"],))
            self.service.emit("song", "歌切列表已更新", recording_id=payload["recording_id"])

    def _export(self, p, tid):
        rec = self._source(p["recording_id"])
        row = self._candidate(p["candidate_id"])
        if not row or row["recording_id"] != rec["id"] or row["status"] == "dismissed":
            raise ValueError("候选已忽略或不存在")
        if row["status"] == "complete":
            if not row["deleted"]:
                self._complete(tid, row["clip_id"])
                return
            if row["clip_id"] != p.get("replace_clip_id"):
                raise ValueError("成品已删除，请在歌切页手动重新生成")
        if self.signature(Path(rec["path"])) != row["signature"]:
            raise ValueError("录播源文件已经变化，请重新检测")
        start, end = self.validate_range(p["start"], p["end"], rec["duration"])
        title = p["title"]
        path = self.service.settings.clips_path / f"歌切_{rec['id']}_{row['id']}_{self.filename(title, 70)}.mp4"
        self.service.emit("song", f"正在生成歌切《{title}》")
        self._check(tid)
        metadata = json.dumps({"source": "song", "song_candidate_id": row["id"], "source_room_id": row["room_id"]}, ensure_ascii=False)
        # Keep the output private until a single transaction accepts both the task and the clip.
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".song-") as folder:
            staged = Path(folder) / "clip.mp4"
            self.service.ffmpeg.clip(Path(rec["path"]), staged, start, end)
            if self.signature(Path(rec["path"])) != row["signature"]:
                raise ValueError("生成期间录播源文件已经变化，请重新检测")
            if path.exists():
                path = path.with_stem(f"{path.stem}_{Path(folder).name.removeprefix('.song-')}")
            with self.db._connect() as conn:
                clip_id = conn.execute("""INSERT INTO clips(recording_id,title,start_time,end_time,path,status,task_id,metadata_json,
                    review_status,created_at) VALUES(?,?,?,?,?,'complete',?,?,'rendered',datetime('now','localtime'))""",
                    (rec["id"], title, start, end, str(path), tid, metadata)).lastrowid
                conn.execute("UPDATE song_candidates SET title=?,start=?,end=?,status='complete',clip_id=? WHERE id=?",
                             (title, start, end, clip_id, row["id"]))
                self._complete(tid, clip_id, conn)
                staged.rename(path)
        self.service.emit("clip", f"本地歌切《{title}》已生成", clip_id=clip_id)

    def _windows(self, rec, tid):
        analyzer = self.analyzer()
        analyzer.check_ready()
        source = Path(rec["path"])
        args = pcm_args(self.service.settings.ffmpeg_path, source)
        spans = SongSpans()
        elapsed = 0.0
        found = []
        levels = []
        singing = {}
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=FLAGS) as proc:
            try:
                while True:
                    self._check(tid)
                    raw = proc.stdout.read(WINDOW * BYTE_RATE)
                    if not raw:
                        break
                    end = min(rec["duration"], elapsed + len(raw) / BYTE_RATE)
                    if end <= elapsed:
                        break
                    scores = analyzer.classify_pcm(raw.ljust(WINDOW * BYTE_RATE, b"\0"))
                    if scores.clear_singing and end - elapsed >= WINDOW:
                        singing[elapsed] = scores.singing
                    # Keep 10 amplitude values/sec, never the whole recording in memory.
                    samples = memoryview(raw).cast("h")
                    levels.extend(sum(map(abs, samples[i:i+1600])) // 1600 for i in range(0, len(samples)-1599, 1600))
                    done = spans.push(elapsed, end, scores)
                    if done:
                        found.append(done)
                    if int(elapsed) % 60 == 0:
                        self.db.update_task(tid, progress=min(66, elapsed / rec["duration"] * 66), message=f"正在检测歌声 · {int(elapsed)} 秒")
                    elapsed = end
            except BaseException:
                proc.kill()
                raise
            finally:
                if elapsed >= rec["duration"] and proc.poll() is None:
                    proc.kill()
                proc.stdout.close()
            status = proc.wait()
            if status and elapsed < rec["duration"] - 1:
                raise RuntimeError("解码录播音轨失败")
        if spans.current():
            found.append(spans.finish())
        return found, levels, singing

    def _reference(self, room):
        if not room.get("song_reference_recording"):
            return (), "尚未设置主播独唱样本"
        try:
            ref = self._source(room["song_reference_recording"])
            path = Path(ref["path"])
            if self.signature(path) != room["song_reference_signature"]:
                return (), "样本录播已变化，请重新标记"
            voice = self.analyzer().reference_embedding(path, room["song_reference_start"], room["song_reference_end"])
            return voice, "" if voice else "样本缺少清晰且一致的独唱，请重新选择"
        except (ValueError, OSError, RuntimeError) as exc:
            return (), f"无法核验声音样本：{exc}"

    def _verify(self, source, start, end, transcript, breaks, reference, levels, singing, tid):
        from song_netease import NeteaseClient, NeteaseError
        client = NeteaseClient(self.service.settings.ffmpeg_path, temp_dir=self.service.settings.data_path / "song-temp")
        hits = []
        problem = ""
        for point, width in probe_points(start, end, singing):
            self._check(tid)
            try:
                hit = client.recognize(source, point, point + width)
            except NeteaseError as exc:
                problem = f"识曲未完成：{exc}"
                break
            if hit:
                hits.append((point, hit))
        reconnect = any(start <= t <= end for t in breaks) or -1 in breaks
        if len({hit.song_id for _, hit in hits}) > 1:
            split = [] if reconnect or problem else split_tracks(hits, levels, start, end)
            if split:
                return [(a, b, title, "检测到连唱，已按识曲时间分段，请试听交界处", False) for a, b, title in split]
            names = "、".join(dict.fromkeys(hit.title for _, hit in hits))
            warning = "演唱区间经过断流重连，" if reconnect else ""
            return [(start, end, "", f"{warning}识别到多首曲目（{names}），请试听并调整边界", False)]
        title = hits[0][1].title if hits else ""
        if reconnect:
            return [(start, end, title, "演唱区间经过断流重连，请试听完整性", False)]
        voice, reference_note = reference
        if not problem:
            origins = [at - hit.offset for at, hit in hits if hit.offset is not None]
            if not hits:
                problem = "网易云未识别出歌名"
            elif len(hits) == 1 and end - start >= 32:
                problem = "仅一处识曲命中，请核对歌名"
            elif end - start >= 128 and not hits[0][0] + 8 < (start + end)/2 < hits[-1][0] + 8:
                problem = "只在半段识别到歌名，请核对是否连唱"
            elif origins and max(origins) - min(origins) > max(12, .1 * (end - start)):
                problem = "识曲时间不一致，可能有重唱或跳段"
        if not voice:
            return [(start, end, title, "，".join(filter(None, (problem, reference_note))), False)]
        self._check(tid)
        lyrics = ""
        if not problem:
            try:
                lyrics = client.lyrics(hits[0][1].song_id)
            except NeteaseError as exc:
                problem = str(exc)
        self._check(tid)
        result = self.analyzer().verify(source, start, end, voice, lyrics, singing=singing, transcript=transcript)
        reason = "，".join(filter(None, (problem, result.reason)))
        return [(start, end, title, reason, result.confirmed and not problem and bool(lyrics))]

    def _scan(self, p, tid):
        rec = self._source(p["recording_id"])
        room = self.db.get_room(p["room_id"])
        if not room:
            raise ValueError("直播间已移除")
        source = Path(rec["path"])
        signature = self.signature(source)
        transcript = None
        path = self.transcript_path(rec)
        if path.is_file():
            with contextlib.suppress(ValueError, OSError, RuntimeError):
                transcript = self.transcript_reader(source, path).get("segments")
        breaks = json.loads(rec.get("song_breaks") or "[]")
        spans, levels, singing = self._windows(rec, tid)
        self._check(tid)
        if self.signature(source) != signature:
            raise ValueError("检测期间录播源文件已经变化，请重新检测")
        reference = self._reference(room) if spans else None
        self._check(tid)
        key = (rec["id"], room["room_id"], signature)
        with self.db._connect() as conn:
            conn.execute("""UPDATE song_candidates SET status='dismissed'
                WHERE recording_id=? AND room_id=? AND signature!=? AND (status='review'
                OR EXISTS(SELECT 1 FROM clips WHERE id=song_candidates.clip_id AND deleted=1))
                AND NOT EXISTS (SELECT 1 FROM tasks WHERE kind='song_render' AND unique_key=CAST(song_candidates.id AS TEXT)
                    AND status IN ('queued','retry','running'))""", key)
        for index, (anchor, stop) in enumerate(spans):
            self._check(tid)
            with self.db._connect() as conn:
                done = conn.execute("""SELECT 1 FROM song_candidates WHERE recording_id=? AND room_id=? AND signature=?
                    AND status!='review' AND (anchor=? OR min(end,?)-max(start,?) >= .75*?)""",
                    (*key, anchor, stop, anchor, stop-anchor)).fetchone()
            if done:
                continue
            self.db.update_task(tid, progress=66 + 33 * index / len(spans), message=f"正在核验第 {index+1}/{len(spans)} 段")
            lower = (spans[index-1][1] + anchor) / 2 if index else 0
            upper = (stop + spans[index+1][0]) / 2 if index + 1 < len(spans) else rec["duration"]
            start = quiet_edge(levels, anchor, True, lower, stop - 4)
            end = quiet_edge(levels, stop, False, start + 4, upper)
            try:
                rows = self._verify(source, start, end, transcript, breaks, reference, levels, singing, tid)
            except InterruptedError:
                raise
            except (ValueError, OSError, RuntimeError) as exc:
                rows = [(start, end, "", f"需人工核验：{exc}", False)]
            self._check(tid)
            if self.signature(source) != signature:
                raise ValueError("核验期间录播源文件已经变化，请重新检测")
            for j, (left, right, title, reason, auto) in enumerate(rows):
                self._check(tid)
                self._save_candidate(key, left if j else anchor, left, right, title, reason, auto, tid)

    def _save_candidate(self, key, anchor, left, right, title, reason, auto, tid=None):
        with self.db._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # A better cut point may move the anchor on a re-scan. Respect already handled intervals.
            # Preserve submitted edits, including the last draft after cancellation or failure.
            old = conn.execute("""SELECT s.*, EXISTS(SELECT 1 FROM tasks WHERE kind='song_render'
                AND unique_key=CAST(s.id AS TEXT)) AS submitted
                FROM song_candidates s WHERE recording_id=? AND room_id=? AND signature=?
                AND (anchor=? OR min(end,?)-max(start,?) >= .75 *
                     CASE WHEN s.status='dismissed' THEN ? ELSE min(end-start,?) END)
                ORDER BY anchor=? DESC""", (*key, anchor, right, left, right-left, right-left, anchor)).fetchall()
            if len(old) > 1 or any(r["status"] != "review" or r["submitted"] for r in old):
                return
            if old:
                cid = old[0]["id"]
                conn.execute("""UPDATE song_candidates SET anchor=?,start=?,end=?,title=?,reason=? WHERE id=?""",
                             (anchor, left, right, title, reason, cid))
            else:
                cid = conn.execute("""INSERT INTO song_candidates(recording_id,room_id,signature,anchor,start,end,title,reason)
                    VALUES(?,?,?,?,?,?,?,?)""", (*key, anchor, left, right, title, reason)).lastrowid
        self.service.emit("song", reason, recording_id=key[0])
        if auto:
            self._check(tid)
            self.render(cid, title, left, right, auto=True)

    def watch_part(self, rec_id, room_id, title, path, offset, stopped):
        """Sample only bytes already captured. A slow classifier cannot stall the recorder."""
        def watch():
            key = (rec_id, str(path))
            spans = SongSpans()
            cursor = 0.
            saved = []
            announced = 0
            try:
                analyzer = self.analyzer()
                analyzer.check_ready()
                while not stopped.wait(4) and not self.service.stop_event.is_set():
                    if not path.is_file():
                        continue
                    try:
                        length = self.service.ffmpeg.duration(path)
                    except (RuntimeError, OSError):
                        continue
                    available = min(20, int((length - cursor - 1) / WINDOW) * WINDOW)
                    if available < WINDOW:
                        continue
                    result = subprocess.run(pcm_args(self.service.settings.ffmpeg_path, path, cursor, available),
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12, creationflags=FLAGS)
                    if result.returncode or not result.stdout:
                        continue
                    for i in range(0, len(result.stdout) - WINDOW * BYTE_RATE + 1, WINDOW * BYTE_RATE):
                        if stopped.is_set():
                            return
                        scores = analyzer.classify_pcm(result.stdout[i:i + WINDOW * BYTE_RATE])
                        done = spans.push(offset + cursor, offset + cursor + WINDOW, scores)
                        if done:
                            saved.append(done)
                        cursor += WINDOW
                    visible = saved + ([spans.current()] if spans.current() else [])
                    rows = [dict(id=-((rec_id << 20) + j + 1), recording_id=rec_id, room_id=room_id, title="疑似演唱",
                            start=a, end=b, status="live", reason="录制中，下播后校准", duration=0, clip_id=0,
                            recording_title=title, clip_path="", source_path="") for j,(a,b) in enumerate(visible)]
                    with self._lock:
                        if rows != self._live.get(key, []):
                            self._live[key] = rows
                            self.live_revision += 1
                    if len(visible) > announced:
                        announced = len(visible)
                        self.service.emit("song", "录制中检测到演唱候选", recording_id=rec_id)
            except Exception as exc:
                logging.warning("录制中歌声检测暂停：%s", exc)
                self.service.emit("warning", f"录制中歌声检测暂停：{exc}", recording_id=rec_id)
            finally:
                with self._lock:
                    if self._live.pop(key, None):
                        self.live_revision += 1
        threading.Thread(target=watch, name="song-live", daemon=True).start()

"""Live recording and task orchestration."""
from __future__ import annotations

import contextlib

import io
import json
import logging
import math
import os
import qrcode
import queue
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from PIL import Image
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from song_workflow import SongWorkflow
from streamclip import recording_files
from streamclip.bilibili.client import BilibiliBackoff, BilibiliClient, BilibiliCooldown, bilibili_login_uid
from streamclip.bilibili.danmaku import (
    DanmakuCollector, _bilibili_danmaku_events, _danmaku_jsonl, _is_xml_danmaku,
    align_live_danmaku, convert_bilibili_danmaku, load_danmaku_sidecar,
)
from streamclip.bilibili.replay import ReplayDownloader, replay_source_id, validate_replay_url
from streamclip.bilibili.uploader import BilibiliUploader
from streamclip.config import Settings
from streamclip.db.store import Database
from streamclip.states import SONG_TASK_KINDS, RecordingState, TaskState, transition
from streamclip.media.ffmpeg import FFmpeg
from streamclip.media.subtitles import asr_intermediate_suffixes, load_verified_transcript, recording_transcript_path
from streamclip.recording_files import recording_sidecar
from typing import Any
from collections.abc import Callable
from .analysis import RecordingAnalysis
from .clips import ClipJobs
from .uploads import UploadJobs
from streamclip.common import (
    asr_timeline_signature, redact_event_message, runtime_root, validate_range,
    TaskCancelled, USER_AGENT, _redact_secret, _sha256_file, atomic_output, format_seconds,
    format_task_id, now_text, render_filename, write_text_atomic,
)


class RecorderService(RecordingAnalysis, ClipJobs, UploadJobs):
    def __init__(self, settings: Settings, db: Database, events: queue.Queue[dict[str, Any]]):
        self.settings = settings
        self.db = db
        self.events = events
        self._bili_backoff = BilibiliBackoff()
        self.uploader = BilibiliUploader(lambda: self._cookie_for("publish"), account_id=settings.publish_account_id,
                                         backoff=self._bili_backoff)
        self._fast_stop = threading.Event()
        self.ffmpeg = FFmpeg(settings, self._fast_stop)
        self.replay_downloader = ReplayDownloader(settings, self._fast_stop)
        self.songs = SongWorkflow(self, runtime_root(), asr_timeline_signature, validate_range,
                                  load_verified_transcript, recording_transcript_path, render_filename)
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="liveclip")
        # Both local ASR engines share one inference lock. Queue their jobs outside the media pool.
        self.asr_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-asr")
        self._glossary_jobs: set[tuple[str, str, int | None]] = set()
        self._glossary_jobs_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.monitor_thread: threading.Thread | None = None
        self._active: dict[str, dict[str, Any]] = {}
        self._finishing: dict[str, dict[str, Any]] = {}
        self._active_lock = threading.RLock()
        self._scheduled_tasks: dict[int, Callable[[], Any] | None] = {}
        self._scheduled_lock = threading.Lock()
        self._recovery: dict[str, dict[str, Any]] = {}
        self._room_status: dict[str, str] = {}
        self.control_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="liveclip-control")
        self._publish_slots = threading.Condition()
        self._pending_uploads: dict[int, tuple[float, int]] = {}
        self._publish_dispatcher: threading.Thread | None = None
        self._package_lock = threading.Lock()
        self._render_locks = [threading.Lock() for _ in range(32)]
        self._publish_next_slot = 0.0
        self._last_receipt_poll = 0.0
        self._update_pending = False

    def _download_client(self, account_id: int = 0) -> BilibiliClient:
        return BilibiliClient(lambda: self._credentials_for("download", account_id), self._bili_backoff)

    def _cookie_for(self, role: str, account_id: int = 0) -> str:
        return self._credentials_for(role, account_id)[1]

    def _credentials_for(self, role: str, account_id: int = 0) -> tuple[int, str]:
        account_id = int(account_id or getattr(self.settings, "download_account_id" if role == "download" else "publish_account_id", 0) or 0)
        if account_id:
            cookie = self.db.cookie_for_account(account_id, role)
            if not cookie:
                label = "下载" if role == "download" else "投稿"
                raise RuntimeError(f"{label}账号不可用，请在「账号」页重新登录或选择账号。")
            return account_id, cookie
        return 0, str(self.settings.bili_cookie or "")

    def _task_cancelled(self, task_id: int | None) -> bool:
        return bool(task_id and self.db.task_cancel_requested(int(task_id)))

    def _task_update(self, task_id: int | None, **kwargs: Any) -> None:
        if task_id:
            self.db.update_task(int(task_id), **kwargs)

    def _schedule_task(self, task_id: int, runner: Callable[[], Any], *, local_asr: bool = False) -> None:
        with self._scheduled_lock:
            if self.stop_event.is_set() or self._update_pending:
                return
            pending = task_id in self._scheduled_tasks
            self._scheduled_tasks[task_id] = runner
            if pending:
                return

        def wrapped() -> None:
            # Cancellation and immediate retry can reuse the same task ID.
            while True:
                with self._scheduled_lock:
                    work = self._scheduled_tasks[task_id]
                    if work is None or self.stop_event.is_set():
                        del self._scheduled_tasks[task_id]
                        return
                    self._scheduled_tasks[task_id] = None
                try:
                    work()
                except Exception:
                    logging.exception("任务 #%s 运行异常", task_id)

        try:
            (self.asr_executor if local_asr else self.executor).submit(wrapped)
        except RuntimeError:
            with self._scheduled_lock:
                self._scheduled_tasks.pop(task_id, None)
            if not self.stop_event.is_set():
                raise

    def _resume_persisted_tasks(self) -> None:
        self._mark_interrupted_recordings()
        for task in self.db.requeue_running_tasks():
            task_id = int(task["id"])
            try:
                self._resume_task(task)
            except Exception as exc:
                message = redact_event_message(f"任务 #{task_id} 恢复失败：{exc}")
                self.emit("warning", message)
                # A concurrent cancellation, retry or claim owns the new state.
                try:
                    stamp = now_text()
                    with self.db._connect() as conn:
                        transition(conn, TaskState.ERROR,
                                   "id=? AND status IN ('queued','retry') AND cancel_requested=0 AND payload_json IS ?",
                                   (task_id, task["payload_json"]), "error=?,finished_at=?,updated_at=?",
                                   (message[:2000], stamp, stamp))
                except sqlite3.Error:
                    logging.exception("任务 #%s 的恢复错误未能写入数据库", task_id)

    def _resume_task(self, task: dict, *, retry: bool = False) -> None:
        task_id, kind = int(task["id"]), task["kind"]
        payload = json.loads(task["payload_json"])
        if not isinstance(payload, dict):
            raise ValueError("任务参数格式错误")
        if kind in (*SONG_TASK_KINDS, "analysis", "recover", "clip", "upload"):
            key = "upload_id" if kind == "upload" else "recording_id"
            value = str(payload.get(key))
            if not value.isdecimal() or not 0 < int(value) < 2**63:
                raise ValueError(f"任务参数 {key} 无效")
        elif kind in {"replay_download", "media_import"}:
            key = "url" if kind == "replay_download" else "source"
            if not isinstance(payload.get(key), str) or not payload[key].strip():
                raise ValueError(f"任务参数 {key} 无效")
        else:
            raise ValueError("无法恢复的任务类型")

        if retry:
            if kind == "upload":
                self.retry_upload(int(payload["upload_id"]))
                return
            task_id, created = self.db.create_task(kind, task["unique_key"], payload, force=True)
            if not created:
                return
        if kind in SONG_TASK_KINDS:
            self._schedule_task(task_id, lambda: self.songs.run(kind, payload, task_id))
        elif kind == "analysis":
            self._schedule_analysis(task_id, payload)
        elif kind == "recover":
            self._schedule_task(task_id, lambda: self._recover_recording(int(payload["recording_id"]), task_id))
        elif kind == "upload":
            self._schedule_upload(int(payload["upload_id"]), task_id)
        elif kind == "clip":
            self._schedule_task(task_id, lambda: self._create_clip_task(payload, task_id))
        elif kind == "replay_download":
            self._schedule_task(task_id, lambda: self._download_replay_task(payload, task_id))
        elif kind == "media_import":
            self._schedule_task(task_id, lambda: self._import_media_task(payload, task_id))

    def emit(self, kind: str, message: str, **data: Any) -> None:
        level = logging.WARNING if kind == "warning" else logging.ERROR if kind == "error" else logging.INFO
        message = redact_event_message(message)
        logging.log(level, message)
        self.events.put({"kind": kind, "message": message, "data": data, "time": now_text()})

    def start(self) -> None:
        with self._active_lock:
            if self.stop_event.is_set() or (self.monitor_thread and self.monitor_thread.is_alive()):
                return
        self._resume_persisted_tasks()
        with self._active_lock:
            if self.stop_event.is_set() or self._fast_stop.is_set() or (self.monitor_thread and self.monitor_thread.is_alive()):
                return
            self.monitor_thread = threading.Thread(target=self._monitor_loop, name="liveclip-monitor", daemon=True)
            self.monitor_thread.start()
        self.emit("info", "后台监控已启动")

    def stop(self, fast: bool = False) -> bool:
        with self._active_lock:
            self.stop_event.set()
            if fast:
                self._fast_stop.set()
            states = [*self._active.values(), *self._finishing.values()]
        with self._publish_slots:
            self._pending_uploads.clear()
            self._publish_slots.notify()
        self.control_executor.shutdown(wait=not fast, cancel_futures=True)
        recordings = [state["future"] for state in states if "future" in state]
        if getattr(self, "_qr_cancel", None):
            self._qr_cancel.set()
        for state in states:
            state["stop"].set()
        if fast:
            self.ffmpeg.cancel()
            self.replay_downloader.cancel()
            deadline = time.monotonic() + 0.65
            for state in states:
                future = state.get("future")
                if future:
                    try:
                        future.result(timeout=max(0, deadline - time.monotonic()))
                    except TimeoutError:
                        # A network call can outlast the UI. Stop its capture child
                        # and persist a pointer to the untouched raw segment.
                        process = state.get("process")
                        if process and process.poll() is None:
                            process.kill()
                            process.wait(timeout=1)
                        recording_id = state.get("recording_id")
                        source = state.get("source_path")
                        if recording_id and source:
                            parts = self._retained_parts(source)
                            saved = parts[0] if parts else None
                            self.db.finish_recording(recording_id, "error", str(saved or source), now_text(), 0,
                                                     "快速退出：录播分段已保留，尚未合并或校验。" if saved else
                                                     "快速退出：尚无可保留录播分段。", active_only=True)
                    except Exception:
                        logging.exception("录播 #%s 快速退出时收尾失败", state.get("recording_id"))
                        raise
            self.ffmpeg.cancel()
            self.replay_downloader.cancel()
            self.asr_executor.shutdown(wait=False, cancel_futures=True)
            self.executor.shutdown(wait=False, cancel_futures=True)
            return all(recording.done() for recording in recordings) and all(not thread.is_alive() for pool in (self.executor, self.asr_executor, self.control_executor) for thread in pool._threads)
        if self.monitor_thread and self.monitor_thread.is_alive():
            self.monitor_thread.join()
        wait(recordings)
        self.asr_executor.shutdown(wait=True, cancel_futures=True)
        self.executor.shutdown(wait=True, cancel_futures=True)
        return True

    @staticmethod
    def _retained_parts(source: Path) -> list[Path]:
        stem = re.sub(r"\.part\d+$", "", source.stem)
        pattern = re.compile(re.escape(stem) + r"\.part(\d+)\.ts")
        try:
            matches = [(int(m[1]), p) for p in source.parent.iterdir()
                       if (m := pattern.fullmatch(p.name)) and not p.is_symlink() and p.is_file() and p.stat().st_size > 0]
            return [p for _, p in sorted(matches)]
        except OSError:
            return []

    def _mark_interrupted_recordings(self) -> None:
        with self.db._connect() as conn:
            interrupted = conn.execute("""SELECT id,path FROM recordings WHERE deleted=0 AND source_type='live'
                                          AND status IN ('starting','recording','stopping')""").fetchall()
        for row in interrupted:
            parts = self._retained_parts(Path(row["path"])) if row["path"] else []
            hint = f"保留了 {len(parts)} 个分段，可手动恢复。" if parts else "请检查原始媒体是否完整。"
            self.db.finish_recording(row["id"], "error", row["path"], now_text(), 0,
                                     "上次录制异常中断，" + hint, active_only=True)

    @classmethod
    def recovery_inputs(cls, record: dict) -> list[Path]:
        if not record.get("path") or record.get("deleted") or record.get("source_type") != "live" or record.get("status") != "error":
            return []
        source = Path(record["path"])
        parts = cls._retained_parts(source)
        if parts:
            return parts
        return [source] if source.is_file() and not source.is_symlink() and source.suffix.lower() in {".mp4", ".ts"} else []

    def recover_recording(self, recording_id: int) -> int:
        if not self.recovery_inputs(self.db.get_recording(recording_id) or {}):
            raise ValueError("未找到可恢复的录播或原始分段。")
        task_id, created = self.db.create_task("recover", f"recording:{recording_id}", {"recording_id": recording_id}, force=True)
        if created:
            self._schedule_task(task_id, lambda: self._recover_recording(recording_id, task_id))
        return task_id

    def _recover_recording(self, recording_id: int, task_id: int) -> None:
        if not self.db.claim_task(task_id):
            return
        try:
            record = self.db.get_recording(recording_id) or {}
            parts = self.recovery_inputs(record)
            if not parts:
                raise ValueError("没有可恢复的分段，原文件未改动。")
            source = Path(record["path"])
            target = source.with_name(re.sub(r"\.part\d+$", "", source.stem) + ".mp4")
            existing = parts == [target]
            if not existing and target.exists():
                raise FileExistsError(f"已存在同名视频，未覆盖。请先核对并移走该文件：{target}")
            self.ffmpeg.ensure_tools()
            self.db.update_task(task_id, progress=5, message=f"正在校验 {len(parts)} 个录播分段，保留原文件")
            def stamps():
                return [(s.st_size, s.st_mtime_ns) for s in map(Path.stat, parts)]
            original = stamps()
            boundaries = []
            elapsed = 0.
            for part in parts[:-1]:
                elapsed += self.ffmpeg.duration(part)
                if not math.isfinite(elapsed) or elapsed <= (boundaries[-1] if boundaries else 0):
                    raise ValueError(f"无法确认分段时长：{part.name}")
                boundaries.append(elapsed)
            if self._task_cancelled(task_id):
                raise TaskCancelled("恢复已取消")
            with tempfile.TemporaryDirectory(dir=source.parent, prefix=".recover-") as temp:
                if existing:
                    duration = self.ffmpeg.duration(target)
                    audio = any(s["codec_type"] == "audio" for s in self.ffmpeg.media_info(target)["streams"])
                    self.ffmpeg.validate_media(target, duration, audio=audio, decode=True)
                else:
                    merged = self.ffmpeg.merge_recording_parts(parts, Path(temp) / "verified.mp4")
                    duration = self.ffmpeg.duration(merged)
                if not math.isfinite(duration) or duration < 1:
                    raise ValueError("录播时长无效或不足 1 秒。")
                if parts != self.recovery_inputs(record) or original != stamps():
                    raise RuntimeError("恢复期间原文件发生变化，已停止。")
                with self.db._connect() as conn:
                    if not self.db.complete_task_if_active(task_id, "录播已恢复，原文件已保留", {"recording_id": recording_id}, conn=conn):
                        raise TaskCancelled("恢复已取消")
                    if not transition(conn, RecordingState.COMPLETE, "id=? AND deleted=0 AND status='error' AND path=?",
                                      (recording_id, record["path"]), "path=?,duration=?,song_breaks=?,error=''",
                                      (str(target), duration, record["song_breaks"] if existing else json.dumps(boundaries))):
                        raise ValueError("录播状态已变化，已停止恢复。")
                    if not existing:
                        # Windows rename fails if another file appeared while merging.
                        merged.rename(target)
            try:
                starts = json.loads(record.get("metadata_json") or "{}").get("capture_starts", [])
                danmaku = recording_sidecar(target, ".danmaku.jsonl")
                if not existing and danmaku.is_file() and len(starts) >= len(parts):
                    align_live_danmaku(danmaku, starts[:len(parts)], boundaries, duration)
                elif danmaku.is_file() and boundaries:
                    self.emit("warning", "旧录播缺少各段开录时间，弹幕时间轴未校正。")
            except (AttributeError, TypeError, OSError, RuntimeError, ValueError) as exc:
                self.emit("warning", f"已恢复录播，弹幕校正失败：{exc}")
            self.emit("recording_done", f"录播已恢复，原文件已保留：{target.name}", recording_id=recording_id)
        except TaskCancelled as exc:
            self.db.update_task(task_id, status="cancelled", message=str(exc))
        except Exception as exc:
            self.db.update_task(task_id, status="error", error=str(exc))
            self.emit("error", f"恢复录播失败：{exc}", recording_id=recording_id)

    def _monitor_loop(self) -> None:
        try:
            self.ffmpeg.ensure_tools()
            self.emit("info", "媒体工具已就绪")
        except Exception as exc:
            self.emit("warning", str(exc))
        failed = False
        while not self.stop_event.is_set():
            try:
                self.check_now()
                failed = False
            except Exception as exc:
                if not failed:
                    self.emit("warning", f"后台监控检查失败，将在下一轮重试：{exc}")
                failed = True
            interval = max(5, int(self.settings.poll_interval))
            # Spread independent installations' scheduled polls without shortening the configured interval.
            self.stop_event.wait(interval + random.uniform(0, min(3, interval * .1)))

    def check_now(self) -> None:
        """Poll all rooms once; can be called by the UI or the monitor thread."""
        if time.monotonic() - self._last_receipt_poll >= 60:
            self._last_receipt_poll = time.monotonic()
            for upload in self.db.list_receipt_uploads():
                # A late cancellation cannot revoke submission. Still reconcile its receipt.
                try:
                    self.retry_upload(int(upload["id"]))
                except Exception as exc:
                    self.emit("warning", f"投稿 #{upload['id']} 暂时无法核对：{exc}")
        rooms = self.db.list_rooms()
        with self._active_lock:
            enabled = {str(room["room_id"]) for room in rooms if room["enabled"]}
            for key in self._room_status.keys() - enabled:
                del self._room_status[key]
        for room in rooms:
            if self.stop_event.is_set():
                break
            room_id = str(room["room_id"])
            if not room_id.isdecimal() or not room["enabled"]:
                with self._active_lock:
                    if self._active.get(room_id, {}).get("automatic"):
                        self.stop_recording(room_id, manual=False)
                continue
            try:
                account_id = int(room.get("account_id") or 0)
                room_client = self._download_client(account_id)
                with self._active_lock:
                    observed = self._active.get(room_id)
                info = room_client.room_info(room_id)
                # A manual check can overlap a settings change or room removal.
                room = self.db.get_room(room_id)
                if not room or not room["enabled"] or int(room.get("account_id") or 0) != account_id:
                    continue
                self.db.update_room_status(room_id, bool(info["live_status"]), info["title"])
                with self._active_lock:
                    if self._active.get(room_id) is not observed:
                        continue  # Another poll or a manual start already replaced this session.
                    status = "直播中" if info["live_status"] else "未开播"
                    if status != self._room_status.get(room_id):
                        self._room_status[room_id] = status
                        self.emit("room", f"房间 {room_id}：{status}", room_id=room_id)
                    active = self._active.get(room_id)
                    live_time = str(info.get("live_time") or "")
                    prior = self._recovery.get(room_id, {})
                    if not info["live_status"] or (live_time and prior.get("live_time") and prior["live_time"] != live_time):
                        self._recovery.pop(room_id, None)
                    elif prior and live_time and not prior.get("live_time"):
                        prior["live_time"] = live_time
                    if active:
                        if not active.get("live_time") and live_time:
                            active["live_time"] = live_time
                        if not info["live_status"]:
                            active["went_offline"] = True
                        changed = active.get("went_offline") or (live_time and active["live_time"] != live_time)
                        if changed or (active.get("automatic") and not room["auto_record"]):
                            self.stop_recording(room_id, manual=False)
                        # Allow one prior merge per room to overlap a confirmed new session.
                        # Further restarts wait for the oldest merge to avoid unbounded decoders.
                        if (changed and info["live_status"] and room["auto_record"] and active.get("merging")
                                and room_id not in self._finishing):
                            self._finishing[room_id] = self._active.pop(room_id)
                            active = None
                    if not active and info["live_status"] and room["auto_record"]:
                        self.start_recording(room_id, automatic=True, live_time=live_time)
            except Exception as exc:
                with self._active_lock:
                    if self._room_status.get(room_id) != "检查失败":
                        self._room_status[room_id] = "检查失败"
                        self.emit("warning", f"检查房间 {room_id} 失败：{exc}", room_id=room_id)

    def active_room_ids(self) -> set[str]:
        with self._active_lock:
            return self._active.keys() | self._finishing.keys()

    def delete_media_batch(self, kind: str, item_ids: list[int]) -> dict[str, Any]:
        if kind not in {"recordings", "clips"}:
            raise ValueError("无效的删除类型。")
        if not isinstance(item_ids, list) or any(type(item) is not int or item <= 0 for item in item_ids):
            raise ValueError("删除范围无效，请重新打开确认窗口。")
        delete = self.delete_recording if kind == "recordings" else self.delete_clip
        deleted, failed = [], []
        for item_id in dict.fromkeys(item_ids):
            try:
                delete(item_id)
                deleted.append(item_id)
            except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                failed.append({"id": item_id, "error": str(exc)})
        return {"deleted": deleted, "failed": failed}

    def delete_clip(self, clip_id: int) -> None:
        """Delete local output; retain a hidden row for upload history."""
        clip_id = int(clip_id)
        with self.db._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
            if not row or row["deleted"]:
                raise ValueError("切片已删除或不存在，请刷新后重试。")
            clip = dict(row)
            if clip["status"] == "processing":
                raise ValueError("切片正在生成，请等待完成后再删除。")
            uploads = list(conn.execute("""SELECT id,status,bvid,CASE WHEN json_valid(metadata_json)
                THEN json_type(metadata_json,'$.submission')='object' END AS submitted
                FROM uploads WHERE clip_id=?""", (clip_id,)))
            if any(u["status"] in {"uploading", "submitting", "processing", "uncertain"}
                   or (u["status"] in {"pending", "error"} and (u["bvid"] or u["submitted"])) for u in uploads):
                raise ValueError("切片正在投稿或等待平台确认，请等待结果明确后再删除。")
            upload_ids = {str(u["id"]) for u in uploads}
            for task in conn.execute("SELECT * FROM tasks WHERE status IN ('queued','retry','running')"):
                payload = json.loads(task["payload_json"] or "{}")
                result = json.loads(task["result_json"] or "{}")
                if (task["id"] == clip["task_id"]
                        or str(payload.get("clip_id") or result.get("clip_id") or "") == str(clip_id)
                        or str(payload.get("upload_id") or "") in upload_ids
                        or task["kind"] in {"analysis", "clip"} and str(payload.get("recording_id") or "") == str(clip["recording_id"])):
                    raise ValueError("切片有进行中的任务，请在「任务」中取消或等待完成后再删除。")

            source = Path(clip["path"])
            if not source.is_absolute():
                raise ValueError("切片文件路径无效，无法安全删除。")
            source = source.parent.resolve() / source.name
            suffixes = (".srt", ".jpg", ".render.json", ".cover-candidates.jpg", ".visual-review.json")
            # A custom thumbnail can be a user's original. Only the standard sibling is ours.
            files = {source, *(source.with_suffix(ext) for ext in suffixes)}
            files.update(path.with_name(path.name + ".partial") for path in tuple(files))
            for path in files:
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    raise ValueError(f"文件路径异常，未删除：{path.name}")
            files = {path for path in files if path.is_file()}
            names_by_dir = {}

            def matching_names(parent):
                # One directory scan also catches an implicit sidecar symlink. Avoid resolving
                # every possible sidecar for every unrelated clip while holding the SQLite writer.
                if parent not in names_by_dir:
                    folder = parent.resolve()
                    names = {p.name.casefold() for p in files if p.parent == folder}
                    with contextlib.suppress(FileNotFoundError, NotADirectoryError), os.scandir(folder) as entries:
                        for entry in entries:
                            if entry.is_symlink() and Path(entry.path).resolve() in files:
                                names.add(entry.name.casefold())
                    names.update(name.removesuffix(".partial") for name in tuple(names))
                    names_by_dir[parent] = names
                return names_by_dir[parent]

            def references_output(path):
                # Reuse the alias scan for flat libraries. A standalone recording folder
                # has only a few explicit references, so avoid scanning all of its contents.
                if path.parent in names_by_dir:
                    return path.name.casefold() in names_by_dir[path.parent]
                return path.resolve() in files

            if files:
                for video, cover in conn.execute("SELECT path,thumbnail_path FROM clips WHERE id<>? AND deleted=0", (clip_id,)):
                    other = Path(video)
                    if not other.is_absolute():
                        raise ValueError("切片文件路径无效，无法安全删除。")
                    names = matching_names(other.parent)
                    stem = other.stem.casefold()
                    if other.name.casefold() in names or any(stem + ext in names for ext in suffixes):
                        raise ValueError(f"文件仍被其他切片或录播使用，未删除：{other.name}")
                    if cover:
                        thumbnail = other.parent / cover
                        if references_output(thumbnail):
                            raise ValueError(f"文件仍被其他切片或录播使用，未删除：{thumbnail.name}")
                # A custom clip name can make its .srt collide with an implicit recording subtitle.
                check_subtitles = any(path.name.casefold().endswith("transcript.srt") for path in files)
                for record in conn.execute("SELECT path,transcript_path,danmaku_path,recap_path,publish_package_path FROM recordings"):
                    video = Path(record["path"])
                    parent = video.parent
                    if check_subtitles and video.name and references_output(recording_sidecar(video, ".transcript.srt")):
                        raise ValueError("字幕仍被其他录播使用，未删除。")
                    for value in record:
                        if value and references_output(parent / value):
                            raise ValueError(f"文件仍被其他切片或录播使用，未删除：{Path(value).name}")
                if any(references_output(path) for path in recording_files.protected_sources(conn)):
                    raise ValueError("切片文件仍被本地导入作为原始素材使用，未删除。")
            # Video last; leave the row visible after an unlink failure so deletion can be retried.
            for path in sorted(files, key=lambda path: (path == source, str(path))):
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    raise RuntimeError(f"删除文件失败：{path.name}。已保留切片列表项，请关闭占用文件的程序后重试。") from exc
            conn.execute("UPDATE clips SET deleted=1 WHERE id=?", (clip_id,))
        self.emit("clip_deleted", "切片及相关本地文件已删除，原录播和投稿历史已保留", clip_id=clip_id)

    def recording_media(self, recording_id: int) -> dict[str, Any]:
        try:
            return recording_files.migrate(self.db, self.settings.recordings_path, recording_id, asr_intermediate_suffixes())
        except (OSError, ValueError):
            logging.exception("录播 #%s 目录整理未完成，继续使用数据库登记的文件", recording_id)
            return self.db.get_recording(recording_id) or {}

    def delete_recording(self, recording_id: int) -> None:
        """Remove source files; retain a hidden source row for existing clips and uploads."""
        recording_id = int(recording_id)
        def prepare(conn):
            row = conn.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
            if not row or row["deleted"]:
                raise ValueError("录播已不存在，请刷新后重试。")
            record = dict(row)
            resolved_parents = {}
            entries = {}
            suffixes = recording_files.SIDECARS | asr_intermediate_suffixes() | {
                ".local.asr.wav", ".local.asr.wav.timeline.json", ".local.vad.asr.wav",
            }

            def physical_parent(parent):
                if parent not in resolved_parents:
                    resolved_parents[parent] = parent.resolve()
                return resolved_parents[parent]

            def directory_entries(parent):
                parent = physical_parent(parent)
                if parent not in entries:
                    try:
                        with os.scandir(parent) as scan:
                            entries[parent] = {entry.name: entry.is_symlink() for entry in scan}
                    except (FileNotFoundError, NotADirectoryError):
                        entries[parent] = {}
                return entries[parent]

            def files_for(item: dict[str, Any]) -> set[Path]:
                source = Path(str(item["path"]))
                if not str(item["path"]).strip() or not source.is_absolute():
                    raise ValueError("录播文件路径无效，无法安全删除。")
                info = recording_files.layout(source.parent) if source.name.startswith("source.") else {}
                if info:
                    if info["id"] != item.get("id") or info["live_id"] != item.get("live_id"):
                        raise ValueError("录播目录标记与数据库不匹配，无法删除。")
                    # The marker identifies the session, never arbitrary user files in its folder.
                    names = {source.name, recording_files.MARKER, *(suffix[1:] for suffix in suffixes)}
                    if item.get("source_type") == "live":
                        names.update(("source.ts", "source.mp4", "ffmpeg.log"))
                        names.update(name for name in directory_entries(source.parent)
                                     if re.fullmatch(r"source\.part[0-9]+\.ts", name))
                    return {source.parent / name for name in names if name in directory_entries(source.parent)}
                # Match only known generated suffixes; never remove a directory or unrelated same-prefix files.
                base = source
                if item.get("source_type") == "live":
                    base = source.with_name(re.sub(r"\.part[0-9]+$", "", source.stem) + source.suffix)
                paths = {source, source.with_suffix(source.suffix + ".info.json")}
                paths.update(stem.with_suffix(suffix) for stem in (base, source) for suffix in suffixes)
                for key in ("transcript_path", "danmaku_path", "recap_path", "publish_package_path"):
                    if item.get(key):
                        path = Path(item[key])
                        paths.add(path if path.is_absolute() else source.parent / path)
                if item.get("source_type") == "live":
                    paths.update((base.with_suffix(".ts"), base.with_suffix(".mp4")))
                    part_name = re.compile(re.escape(base.stem) + r"\.part[0-9]+\.ts", re.IGNORECASE)
                    paths.update(base.parent / name for name in directory_entries(base.parent) if part_name.fullmatch(name))
                    paths.add(self.settings.data_path / "logs" / (base.stem + ".ffmpeg.log"))
                paths.update(path.with_name(path.name + ".partial") for path in tuple(paths))
                return {physical_parent(path.parent) / path.name for path in paths}

            protected_inputs = {path.resolve() for path in recording_files.protected_sources(conn)}
            candidates = files_for(record)
            if candidates & protected_inputs and (Path(record["path"]).parent / recording_files.MARKER) in candidates:
                raise ValueError("目录内有受保护的原始文件，请先移出后重试。")
            candidates = set() if Path(record["path"]).resolve() in protected_inputs else candidates - protected_inputs
            for path in candidates:
                if path.is_symlink() or (path.exists() and not path.is_file()):
                    raise ValueError(f"文件路径异常，未删除：{path.name}")
            files = {path for path in candidates if path.is_file()}

            # Invert only the target's existing filenames, including aliases in each referenced
            # directory. Unrelated recording stems never need a generated-sidecar expansion.
            names_by_dir = {}

            def possible_stems(parent):
                parent = physical_parent(parent)
                if parent not in names_by_dir:
                    names = {path.name for path in files if path.parent == parent}
                    for name, is_link in directory_entries(parent).items():
                        if is_link and (parent / name).resolve() in files:
                            names.add(name)
                    stems = set()
                    for name in names:
                        folded = name.casefold()
                        stems.add(folded)
                        stems.update(folded[:i] for i, ch in enumerate(folded) if ch == ".")
                    names_by_dir[parent] = stems
                return names_by_dir[parent]

            def reject_shared(paths):
                for path in paths:
                    if path.name.casefold() in possible_stems(path.parent) and path.resolve() in files:
                        raise ValueError(f"文件仍被其他录播或切片使用，未删除：{path.name}")

            if files:
                log_stems = possible_stems(self.settings.data_path / "logs")
                for other in conn.execute(
                    """SELECT path,source_type,transcript_path,danmaku_path,recap_path,publish_package_path,id,live_id
                       FROM recordings WHERE id<>? AND deleted=0""", (recording_id,),
                ):
                    source = Path(other["path"])
                    if not source.is_absolute():
                        raise ValueError("录播文件路径无效，无法安全删除。")
                    stem = source.stem.casefold()
                    base = re.sub(r"\.part[0-9]+$", "", stem) if other["source_type"] == "live" else stem
                    stems = possible_stems(source.parent)
                    # Managed sidecars (e.g. transcript.srt) omit the source video's stem.
                    managed = stems and source.name.startswith("source.") and recording_files.MARKER in directory_entries(source.parent)
                    if managed or stem in stems or base in stems or (other["source_type"] == "live" and base in log_stems):
                        reject_shared(files_for(dict(other)))
                    for value in tuple(other)[2:6]:
                        if value:
                            path = source.parent / value
                            if path.name.casefold() in possible_stems(path.parent):
                                reject_shared((path, path.with_name(path.name + ".partial")))
                for clip in conn.execute("SELECT path,thumbnail_path FROM clips"):
                    source = Path(clip["path"]).absolute()
                    paths = {source} if clip["path"] else set()
                    if clip["thumbnail_path"]:
                        thumbnail = Path(clip["thumbnail_path"])
                        paths.update((source.parent / thumbnail, thumbnail.absolute()))
                    for path in paths:
                        if path.stem.casefold() in possible_stems(path.parent):
                            outputs = {path, *(path.with_suffix(ext) for ext in
                                      (".srt", ".jpg", ".render.json", ".cover-candidates.jpg", ".visual-review.json"))}
                            reject_shared(outputs | {p.with_name(p.name + ".partial") for p in outputs})
            source = Path(record["path"])
            source = physical_parent(source.parent) / source.name
            return record, sorted(files, key=lambda p: (p.name == recording_files.MARKER, p == source, str(p)))

        with self.db._connect() as conn:
            version = conn.execute("PRAGMA data_version").fetchone()[0]
            record, files = prepare(conn)
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA data_version").fetchone()[0] != version:
                # A concurrent writer may have introduced a new reference; check its committed state.
                record, files = prepare(conn)
            with self._active_lock, self._glossary_jobs_lock:
                if record["status"] in {"starting", "recording", "stopping"} or any(
                    state.get("recording_id") == recording_id for state in (*self._active.values(), *self._finishing.values())
                ):
                    raise ValueError("录播仍在录制或收尾，请停止录制后再删除。")
                if any(key[2] == recording_id for key in self._glossary_jobs):
                    raise ValueError("录播正在提取术语，请等待处理完成后再删除。")
                for task in conn.execute("SELECT * FROM tasks WHERE status IN ('queued','retry','running')"):
                    payload = json.loads(task["payload_json"] or "{}")
                    result = json.loads(task["result_json"] or "{}")
                    if str(payload.get("recording_id") or result.get("recording_id") or "") == str(recording_id) or task["id"] == record["task_id"]:
                        raise ValueError("录播有进行中的任务，请在「任务」中取消或等待完成后再删除。")
                source = Path(record["path"])
                owned = recording_files.layout(source.parent) if source.name.startswith("source.") else {}
                if (owned and (owned["id"] != recording_id or owned["live_id"] != record["live_id"])) or \
                        bool(owned) != (source.parent / recording_files.MARKER in files):
                    raise ValueError("录播目录标记已变化，无法删除。")
                for path in files:
                    if path.is_symlink() or (path.exists() and not path.is_file()):
                        raise ValueError(f"文件路径异常，未删除：{path.name}")
                # Delete the source last so a failed unlink leaves a visible, retriable row.
                for path in files:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as exc:
                        raise RuntimeError(f"删除文件失败：{path.name}。已保留录播列表项，请关闭占用文件的程序后重试。") from exc
                if owned:
                    # An empty folder is optional. Never recurse or touch unrecognized entries.
                    with contextlib.suppress(OSError):
                        source.parent.rmdir()
                conn.execute("""UPDATE rooms SET song_reference_recording=0, song_reference_start=0,
                                song_reference_end=0, song_reference_signature='' WHERE song_reference_recording=?""",
                             (recording_id,))
                conn.execute("UPDATE recordings SET deleted=1,summary='',highlights_json='[]',error='' WHERE id=?", (recording_id,))
        self.emit("recording_deleted", "录播及相关文件已删除，已有切片和投稿记录已保留", recording_id=recording_id)


    def check_login(self, account_id: int | None = None) -> None:
        selected_id = account_id or self.settings.publish_account_id
        def job() -> None:
            try:
                account = self.db.get_cookie_account(selected_id) if selected_id else None
                if selected_id and not account:
                    self.emit("warning", "账号已移除，请在「账号」页重新选择。")
                    return
                client = BilibiliClient(lambda: (int(selected_id), str(account["cookie"])) if account
                                       else self._credentials_for("publish"), self._bili_backoff)
                result = client.check_login()
                if account:
                    self.db.set_cookie_account_status(selected_id, bool(account["enabled"]), "登录有效" if result.get("ok") else "登录已失效，请重新扫码")
                if result.get("ok"):
                    data = result.get("data") or {}
                    self.emit("info", f"Bilibili 登录有效：{data.get('uname') or data.get('mid') or ''}")
                else:
                    self.emit("warning", "Bilibili 登录已失效，请在「账号」页重新扫码。", notification="login_expired")
            except BilibiliCooldown as exc:
                self.emit("warning", str(exc))
            except Exception:
                self.emit("warning", "检查登录失败，请检查网络后重试。")

        self.control_executor.submit(job)

    def qr_login_account(self, request_id: int) -> threading.Event:
        """Network work stays off Tk; only an active dialog may persist its result."""
        if getattr(self, "_qr_cancel", None):
            self._qr_cancel.set()
        cancel = threading.Event()
        self._qr_cancel = cancel

        def post(state: str, message: str, **data: Any) -> None:
            if not cancel.is_set() and not self.stop_event.is_set():
                # 登录凭证只进入本地 UI 队列，不经过日志、剪贴板或通知服务。
                self.events.put({"kind": "qr_login", "request_id": request_id, "state": state, "message": message, "data": data})

        def job() -> None:
            try:
                client = BilibiliClient(lambda: "")
                session = client.generate_qr_login()
                qr = qrcode.QRCode(box_size=6, border=4)
                qr.add_data(session["url"])
                qr.make(fit=True)
                post("ready", "请使用 Bilibili App 扫描二维码登录", image=qr.make_image().get_image().convert("RGB"))
                cookie = client.poll_qr_login(session["qrcode_key"], progress=lambda message: post("waiting", message), cancel=cancel)
                if cancel.is_set():
                    return
                post("confirming", "登录已确认，正在读取账号信息…")
                try:
                    result = BilibiliClient(lambda: cookie, self._bili_backoff).check_login()
                except BilibiliCooldown:
                    raise
                except Exception as exc:
                    raise RuntimeError("读取账号信息失败，请检查网络后重新扫码。") from exc
                profile = result.get("data") or {}
                if not result.get("ok") or not isinstance(profile, dict) or str(profile.get("mid")) != bilibili_login_uid(cookie):
                    raise RuntimeError("登录验证未通过，请刷新二维码重新登录。")
                avatar_png = b""
                avatar_url = str(profile.get("face") or "")
                try:
                    parsed = urllib.parse.urlsplit(avatar_url)
                    if parsed.scheme in {"http", "https"} and (parsed.hostname or "").endswith(".hdslb.com") and not parsed.username and not parsed.password and parsed.port in (None, 443, 80):
                        request = urllib.request.Request(urllib.parse.urlunsplit(parsed._replace(scheme="https")), headers={"User-Agent": USER_AGENT})
                        with urllib.request.urlopen(request, timeout=5) as response:
                            raw = response.read(1024 * 1024 + 1)
                        if len(raw) <= 1024 * 1024:
                            with Image.open(io.BytesIO(raw)) as source:
                                if source.width <= 4096 and source.height <= 4096:
                                    avatar = source.convert("RGB").resize((64, 64), Image.Resampling.LANCZOS)
                                    buffer = io.BytesIO()
                                    avatar.save(buffer, format="PNG")
                                    avatar_png = buffer.getvalue()
                except (OSError, ValueError, Image.DecompressionBombError):
                    # 头像 CDN 不可用时显示昵称首字，不影响已验证的账号登录。
                    pass
                post("success", "登录成功", cookie=cookie, profile=profile, avatar_png=avatar_png)
            except TaskCancelled:
                pass
            except (RuntimeError, ValueError) as exc:
                post("error", str(exc))
            except Exception:
                post("error", "登录失败，请刷新二维码重试。")

        threading.Thread(target=job, name="bilibili-qr-login", daemon=True).start()
        return cancel

    def discover_replays(self, room_id: str, callback: Callable[[list[dict[str, Any]]], None] | None = None) -> None:
        def job() -> None:
            try:
                room = self.db.get_room(room_id) or {}
                replay_source = str(room.get("replay_source") or "").strip()
                account_id = int(room.get("account_id") or 0)
                if replay_source:
                    items = self.replay_downloader.discover(replay_source, 30, self._cookie_for("download", account_id))
                else:
                    items = self._download_client(account_id).discover_replays_by_room(room_id)
                for item in items:
                    if isinstance(item, dict):
                        item["account_id"] = account_id
                        item.setdefault("source_liver_uid", str(room.get("uid") or ""))
                        item.setdefault("source_liver_name", str(room.get("name") or room_id))
                self.emit("replays", f"发现 {len(items)} 个回放", room_id=room_id, items=items)
                if callback:
                    callback(items)
            except Exception as exc:
                self.emit("error", f"发现回放失败：{exc}", room_id=room_id)

        self.control_executor.submit(job)

    def download_replay(
        self,
        url: str,
        title: str = "",
        account_id: int = 0,
        auto_analyze: bool = True,
        source_liver_uid: str = "",
        source_liver_name: str = "",
    ) -> int:
        clean_url = validate_replay_url(url, video_only=True)
        source_key = replay_source_id(clean_url)
        payload = {"url": clean_url, "title": title.strip(), "account_id": int(account_id or getattr(self.settings, "download_account_id", 0) or 0), "auto_analyze": bool(auto_analyze), "source_liver_uid": str(source_liver_uid or "").strip(), "source_liver_name": str(source_liver_name or "").strip()}
        task_id, is_new = self.db.create_task("replay_download", source_key, payload)
        task = self.db.get_task(task_id) or {}
        if task.get("status") == "complete":
            result = json.loads(task.get("result_json") or "{}")
            record = self.db.get_recording(int(result.get("recording_id") or 0)) or {}
            if record.get("deleted") or not Path(str(record.get("path") or "")).is_file() or not Path(str(record.get("danmaku_path") or "")).is_file():
                task_id, is_new = self.db.create_task("replay_download", source_key, payload, force=True)
        if is_new or str(task.get("status") or "") in {"queued", "retry"}:
            self._schedule_task(task_id, lambda: self._download_replay_task(payload, task_id))
        return task_id

    def _download_replay_task(self, payload: dict[str, Any], task_id: int) -> None:
        if not self.db.claim_task(task_id):
            return
        path: Path | None = None
        download_path: Path | None = None
        cookie = ""
        try:
            payload = json.loads(self.db.get_task(task_id)["payload_json"])
            self._task_update(task_id, progress=2, message="准备下载回放")
            cookie = self._cookie_for("download", int(payload.get("account_id") or 0))
            path = self.replay_downloader.download(
                str(payload.get("url") or ""),
                self.settings.recordings_path,
                str(payload.get("title") or "回放"),
                cookie,
                lambda message: self._task_update(task_id, message=message),
                lambda: self._task_cancelled(task_id) or self.stop_event.is_set(),
            )
            download_path = path
            if self._task_cancelled(task_id):
                raise TaskCancelled("回放下载已取消")
            replay_duration = self.ffmpeg.duration(path)
            info_path = path.with_suffix(path.suffix + ".info.json")
            if not info_path.exists():
                info_path = path.with_suffix(".info.json")
            info = json.loads(info_path.read_text(encoding="utf-8"))
            if not isinstance(info, dict):
                raise ValueError("回放视频信息格式错误，请重试导入")
            source_url = validate_replay_url(str(info.get("webpage_url") or payload.get("url") or ""), video_only=True)
            source_id = replay_source_id(source_url)
            sidecar = path.with_suffix(".danmaku.jsonl")
            danmaku_count = convert_bilibili_danmaku(path.with_suffix(".danmaku.xml"), sidecar, replay_duration)
            self._task_update(task_id, progress=95, message=f"已导入 {danmaku_count} 条视频弹幕")
            if self._task_cancelled(task_id) or self.stop_event.is_set():
                raise TaskCancelled("回放导入已取消")
            recording_id = self._register_media(
                path,
                title=str(payload.get("title") or info.get("title") or path.stem),
                source_type="replay",
                source_url=source_url,
                source_id=source_id,
                task_id=task_id,
                metadata={"source_stream_id": source_id, "source_url": source_url, "source_liver_uid": str(payload.get("source_liver_uid") or ""), "source_name": str(payload.get("source_liver_name") or ""), "danmaku_count": danmaku_count},
            )
            path = Path(self.recording_media(recording_id)["path"])
            if not self.db.complete_task_if_active(task_id, f"视频及弹幕已导入（{danmaku_count} 条）",
                                                   {"recording_id": recording_id, "path": str(path), "danmaku_count": danmaku_count}):
                raise TaskCancelled("已停止后续处理，回放文件已保留")
            self.emit("recording_done", f"录播已导入：{path.name}，弹幕 {danmaku_count} 条", recording_id=recording_id, source_type="replay")
            if bool(payload.get("auto_analyze", True)) and not self.stop_event.is_set():
                self.analyze_recording(recording_id, force=True, run_pipeline=True)
        except TaskCancelled as exc:
            self._task_update(task_id, status="cancelled", error=str(exc), message=str(exc))
            self.emit("warning", str(exc), task_id=task_id)
        except Exception as exc:
            detail = _redact_secret(exc, cookie)
            self._task_update(task_id, status="error", error=detail, message="回放下载失败")
            self.emit("error", f"回放下载失败：{detail}", task_id=task_id)
        finally:
            # Keep the XML as source evidence; discard yt-dlp's transient metadata.
            if download_path:
                for candidate in (download_path.with_suffix(download_path.suffix + ".info.json"), download_path.with_suffix(".info.json")):
                    with contextlib.suppress(OSError):
                        candidate.unlink(missing_ok=True)

    def import_media(self, source: Path, danmaku: Path | None = None, title: str = "", auto_analyze: bool = True, *, hardlink: bool = False) -> int:
        source = Path(source).expanduser()
        if not source.exists() or not source.is_file():
            raise ValueError("媒体文件不存在")
        if source.stat().st_size <= 0:
            raise ValueError("媒体文件为空")
        source_id = _sha256_file(source)
        payload = {"source": str(source.resolve()), "danmaku": str(Path(danmaku).resolve()) if danmaku else "", "title": title.strip(), "auto_analyze": bool(auto_analyze), "source_id": source_id}
        payload["hardlink"] = hardlink
        record = self.db.find_recording_by_source("local", source_id)
        missing = not record or record["deleted"] or not Path(record["path"]).is_file()
        task_id, is_new = self.db.create_task("media_import", source_id, payload, force=bool(danmaku or missing))
        if is_new:
            self._schedule_task(task_id, lambda: self._import_media_task(payload, task_id))
        return task_id

    def _import_media_task(self, payload: dict[str, Any], task_id: int) -> None:
        if not self.db.claim_task(task_id):
            return

        def check_cancel() -> None:
            if self.stop_event.is_set() or self._task_cancelled(task_id):
                raise TaskCancelled("本地媒体导入已取消")

        try:
            check_cancel()
            payload = json.loads(self.db.get_task(task_id)["payload_json"])
            source = Path(str(payload.get("source") or ""))
            if not source.exists() or source.stat().st_size <= 0:
                raise RuntimeError("源媒体已不存在或为空")
            destination = self.settings.recordings_path / (render_filename(str(payload.get("title") or source.stem), 90) + source.suffix.lower())
            source_id = str(payload.get("source_id") or _sha256_file(source))
            existing = self.db.find_recording_by_source("local", source_id)
            restore = existing and (existing["deleted"] or not Path(existing["path"]).is_file())
            if existing and not restore:
                recording_id = int(existing["id"])
                destination = Path(existing["path"])
            else:
                base = destination
                hardlink = bool(payload.get("hardlink"))
                index = 0
                while True:
                    try:
                        if hardlink:
                            os.link(source, destination)
                        else:
                            destination.touch(exist_ok=False)
                        break
                    except FileExistsError:
                        index += 1
                        label = source_id[:8] if index == 1 else f"{source_id[:8]}_{index}"
                        destination = base.with_name(f"{base.stem}_{label}{base.suffix}")
                    except OSError as exc:
                        if hardlink:
                            raise RuntimeError("无法创建硬链接，请确认源文件与录播目录位于支持硬链接的同一磁盘，或取消勾选后复制导入。") from exc
                        raise
                try:
                    if not hardlink:
                        with atomic_output(destination) as temporary:
                            with source.open("rb") as src, temporary.open("wb") as dst:
                                deadline = time.monotonic()
                                while chunk := src.read(4 * 1024 * 1024):
                                    if time.monotonic() >= deadline:
                                        check_cancel()
                                        deadline = time.monotonic() + 0.15
                                    dst.write(chunk)
                            check_cancel()
                            shutil.copystat(source, temporary)
                    check_cancel()
                except BaseException:
                    destination.unlink(missing_ok=True)
                    raise
                self.db.ensure_room("local", "本地媒体")
                recording_id = self._register_media(destination, str(payload.get("title") or source.stem), "local", "", source_id, task_id, {"source_stream_id": source_id})
            check_cancel()
            destination = Path(self.recording_media(recording_id)["path"])
            danmaku_value = str(payload.get("danmaku") or "").strip()
            message = "本地媒体已导入"
            result = {"recording_id": recording_id, "path": str(destination)}
            if danmaku_value:
                danmaku_source = Path(danmaku_value)
                record = self.db.get_recording(recording_id)
                duration = float(record["duration"] or 0) or None
                target = recording_sidecar(destination, ".danmaku.jsonl")
                count = 0
                try:
                    xml = _is_xml_danmaku(danmaku_source)
                    rows = (_bilibili_danmaku_events(danmaku_source, duration) if xml else
                            load_danmaku_sidecar(danmaku_source, duration, str(record.get("started_at") or "")))
                    if not rows:
                        raise ValueError("未读到有效弹幕，请检查文件格式和时间")
                    if danmaku_source.resolve() != target.resolve():
                        content = _danmaku_jsonl(rows) if xml else danmaku_source.read_text(encoding="utf-8-sig")
                        check_cancel()
                        write_text_atomic(target, content)
                    self.db.set_recording_danmaku_path(recording_id, str(target))
                    count = len(rows)
                except (OSError, ValueError, ET.ParseError) as exc:
                    message += f"，弹幕导入 0 条：{exc}"
                    self.emit("warning", message, task_id=task_id)
                else:
                    message += f"，弹幕 {count} 条"
                result["danmaku_count"] = count
            if not self.db.complete_task_if_active(task_id, message, result):
                raise TaskCancelled("已保留导入的媒体，已取消后续处理")
            self.emit("recording_done", f"{message}：{destination.name}", recording_id=recording_id, source_type="local")
            if bool(payload.get("auto_analyze", True)) and not self.stop_event.is_set():
                self.analyze_recording(recording_id, force=bool(restore))
        except TaskCancelled as exc:
            self._task_update(task_id, status="cancelled", error=str(exc), message=str(exc))
        except Exception as exc:
            self._task_update(task_id, status="error", error=str(exc), message="本地媒体导入失败")
            self.emit("error", f"本地媒体导入失败：{exc}", task_id=task_id)

    def _register_media(
        self,
        path: Path,
        title: str,
        source_type: str,
        source_url: str,
        source_id: str,
        task_id: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        if not path.exists() or path.stat().st_size <= 0:
            raise RuntimeError("媒体文件不存在或为空")
        source_type = source_type or "local"
        existing = self.db.find_recording_by_source(source_type, source_id)
        if existing and not existing.get("deleted") and Path(existing["path"]).is_file():
            if source_type == "replay" and not Path(str(existing.get("danmaku_path") or "")).is_file():
                self.db.set_recording_danmaku_path(int(existing["id"]), str(path.with_suffix(".danmaku.jsonl")))
            return int(existing["id"])
        duration = self.ffmpeg.duration(path)
        if duration < 1.0:
            raise RuntimeError("媒体时长不足 1 秒")
        live_id = f"{source_type}-{source_id or uuid.uuid4().hex}"
        room_id = "local" if source_type in {"local", "replay"} else "unknown"
        self.db.ensure_room(room_id, "本地媒体" if room_id == "local" else room_id)
        recording_metadata = {"imported_at": now_text(), "source_type": source_type, "source_url": source_url, "source_stream_id": source_id}
        if isinstance(metadata, dict):
            recording_metadata.update(metadata)
        # Repair missing media in place so history and existing clips keep their recording ID.
        recording_id = int(existing["id"]) if existing else self.db.create_recording(room_id, live_id, title.strip() or path.stem, str(path), now_text(), source_type, source_url, source_id, recording_metadata, task_id)
        danmaku_path = path.with_suffix(".danmaku.jsonl")
        if danmaku_path.exists():
            self.db.set_recording_danmaku_path(recording_id, str(danmaku_path))
        self.db.finish_recording(recording_id, "complete", str(path), now_text(), duration)
        return recording_id

    def cancel_task(self, task_id: int) -> None:
        with self._publish_slots:
            self.db.request_task_cancel(int(task_id))
            if self._pending_uploads.pop(int(task_id), None) is not None:
                self.db.update_task(task_id, status="cancelled", message="投稿等待已取消")
            self._publish_slots.notify()
        self.emit("info", f"已请求取消任务 #{format_task_id(task_id)}", task_id=int(task_id))

    def retry_task(self, task_id: int) -> None:
        task = self.db.get_task(int(task_id))
        if task:
            self._resume_task(task, retry=True)

    def retry_failed_tasks(self, *, songs: bool = False) -> int:
        count = 0
        for task in self.db.list_tasks(limit=-1, statuses=("error",)):
            if task.get("cancel_requested") or (task["kind"] in SONG_TASK_KINDS) != songs:
                continue
            try:
                if task["kind"] == "upload":
                    payload = json.loads(task.get("payload_json") or "{}")
                    if not isinstance(payload, dict) or payload.get("auto") is not True:
                        continue
                self.retry_task(int(task["id"]))
                count += 1
            except Exception as exc:
                self.emit("warning", f"任务 #{task['id']} 无法重新排队：{exc}")
        return count

    def start_recording(self, room_id: str, *, automatic: bool = False, live_time: str = "") -> None:
        with self._active_lock:
            if self._fast_stop.is_set() or self.stop_event.is_set() or self._update_pending or room_id in self._active:
                return
            if not room_id.isdecimal():
                raise ValueError("请选择有效的直播间。")
            if automatic:
                if time.monotonic() < self._recovery.get(room_id, {}).get("until", 0):
                    return
            else:
                self._recovery.pop(room_id, None)
            state: dict[str, Any] = {"stop": threading.Event(), "process": None, "recording_id": None, "danmaku_collector": None,
                                     "manual_stop": False, "automatic": automatic, "live_time": live_time}
            # One capture thread per live room. Closing submissions immediately retires
            # its thread when capture finishes; stop() still waits on the same future.
            capture = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"liveclip-record-{room_id}")
            try:
                state["future"] = capture.submit(self._record_worker, room_id, state)
            finally:
                capture.shutdown(wait=False)
            self._active[room_id] = state
        self.emit("info", f"准备录制房间 {room_id}…", room_id=room_id)

    def stop_recording(self, room_id: str, *, manual: bool = True) -> None:
        with self._active_lock:
            state = self._active.get(room_id)
            if manual and (state or room_id in self._recovery):
                known = state or self._recovery[room_id]
                self._recovery[room_id] = {"until": float("inf"), "live_time": known.get("live_time", "")}
            if not state:
                return
            if manual:
                state["manual_stop"] = True
            if state["stop"].is_set():
                return
            state["stop"].set()
        self.emit("info", f"正在停止房间 {room_id} 的录制…", room_id=room_id)

    @staticmethod
    def _stop_process(process: subprocess.Popen[Any] | None, fast: bool = False) -> None:
        if not process:
            return
        stdin = process.stdin
        try:
            if process.poll() is not None:
                return
            # Windows terminate() kills immediately; q lets FFmpeg flush its muxer.
            try:
                if stdin and not stdin.closed:
                    stdin.write(b"q\n")
                    stdin.flush()
            except (OSError, ValueError):
                pass
            try:
                process.wait(timeout=0.3 if fast else 20)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    process.terminate()
                try:
                    process.wait(timeout=0.2 if fast else 5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1 if fast else 5)
        finally:
            if stdin:
                with contextlib.suppress(OSError):
                    stdin.close()

    def _schedule_recording_recovery(self, room_id: str, state: dict[str, Any]) -> None:
        """Throttle automatic resurrection after a broken recording session."""
        with self._active_lock:
            if state.get("manual_stop") or self.stop_event.is_set() or (state.get("stop") and state["stop"].is_set()):
                return
            attempts = self._recovery.get(room_id, {}).get("attempts", 0) + 1
            maximum = int(self.settings.recover_max_attempts)
            cooldown = max(10, int(self.settings.recover_cooldown))
            paused = not self.settings.auto_recover_recording or (maximum > 0 and attempts > maximum)
            self._recovery[room_id] = {
                "attempts": attempts, "live_time": state.get("live_time", ""),
                "until": float("inf") if paused else time.monotonic() + cooldown,
            }
        if not self.settings.auto_recover_recording:
            return
        if paused:
            self.emit("error", f"房间 {room_id} 连续录制失败，已暂停自动复活；可手动重新录制", room_id=room_id)
            return
        self.emit("warning", f"房间 {room_id} 将在 {cooldown} 秒冷却后自动复活重录（第 {attempts} 次）", room_id=room_id)

    def _record_worker(self, room_id: str, state: dict[str, Any]) -> None:
        from app import DanmakuCollector
        recording_id: int | None = None
        source_path: Path | None = None
        final_path: Path | None = None
        danmaku_path: Path | None = None
        collector: DanmakuCollector | None = None
        parts: list[Path] = []
        song_stop = threading.Event()
        capture_starts: list[float] = []
        boundaries: list[float] = []
        finished = False
        try:
            directory = self.settings.recordings_path
            directory.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(directory).free < 256 * 1024 * 1024:
                raise RuntimeError(f"录播目录可用空间不足 256 MiB，请释放空间后重新录制：{directory}")
            self.ffmpeg.ensure_tools()
            room_config = self.db.get_room(room_id) or {}
            room_account_id = int(room_config.get("account_id") or 0)
            room_client = self._download_client(room_account_id)
            info = room_client.room_info(room_id)
            state["live_time"] = str(info.get("live_time") or state.get("live_time") or "")
            if not info["live_status"] or state["stop"].is_set() or self.stop_event.is_set():
                return
            started_at = now_text()
            started_wall = time.time()
            started_monotonic = time.monotonic()
            live_id = uuid.uuid4().hex
            title = str(info.get("title") or room_id)
            if self._fast_stop.is_set():
                return
            recording_id = self.db.create_recording(
                room_id,
                live_id,
                title,
                "",
                started_at,
                "live",
                f"https://live.bilibili.com/{room_id}",
                live_id,
                {
                    "auto_asr": bool(room_config.get("auto_asr", 1)),
                    "auto_slice": bool(room_config.get("auto_slice", 1)),
                    "auto_submit": bool(room_config.get("auto_submit", 0)),
                    "source_liver_uid": str(room_config.get("uid") or info.get("uid") or ""),
                    "source_name": str(room_config.get("name") or room_id),
                    "live_started_at": str(info.get("live_time") or ""),
                    "source_stream_id": live_id,
                    "uploader_uid": str(getattr(self.settings, "uploader_uid", "") or ""),
                },
                media_root=self.settings.recordings_path,
            )
            source_path = Path(self.db.get_recording(recording_id)["path"])
            state["source_path"] = source_path
            final_path = source_path.with_suffix(".mp4")
            danmaku_path = recording_sidecar(source_path, ".danmaku.jsonl")
            ffmpeg_log_path = source_path.parent / "ffmpeg.log"
            state["recording_id"] = recording_id
            if self._fast_stop.is_set():
                self.db.finish_recording(recording_id, "error", str(source_path), now_text(), 0,
                                         "快速退出：尚无可保留录播分段。")
                finished = True
                return
            self.db.set_recording_danmaku_path(recording_id, str(danmaku_path))
            self.db.set_recording_status(recording_id, "recording")
            self.emit("recording", f"开始录制：{title}", room_id=room_id, recording_id=recording_id)
            if self.settings.danmaku_enabled and not self._fast_stop.is_set():
                try:
                    collector = DanmakuCollector(
                        room_client,
                        str(info["room_id"]),
                        danmaku_path,
                        started_monotonic,
                        started_wall,
                        self.settings.danmaku_poll_interval,
                        lambda message: self.emit("info" if message.startswith("弹幕实时连接已建立") else "warning", message, recording_id=recording_id),
                    )
                    state["danmaku_collector"] = collector
                    collector.start()
                except Exception as exc:
                    self.emit("warning", f"弹幕采集启动失败，继续录播：{exc}", recording_id=recording_id)

            retries_used = 0
            consecutive_failures = 0
            startup_retry_limit = max(int(self.settings.record_retry_count), 6)
            last_return_code: int | None = None
            while not state["stop"].is_set() and not self.stop_event.is_set():
                try:
                    stream_urls = room_client.stream_urls(room_id)
                    if self._fast_stop.is_set():
                        break
                    stream_url = stream_urls[retries_used % len(stream_urls)]
                except BilibiliCooldown as exc:
                    self.emit("info", f"风控冷却中，约 {exc.remaining} 秒后继续获取直播流", recording_id=recording_id)
                    # Service shutdown sets every active recording's stop event as well.
                    if state["stop"].wait(exc.remaining) or self.stop_event.is_set():
                        break
                    continue
                except Exception as exc:
                    last_return_code = None
                    consecutive_failures += 1
                    retry_limit = startup_retry_limit if not parts else int(self.settings.record_retry_count)
                    self.emit("warning", f"获取流地址失败（连续重试 {consecutive_failures}/{retry_limit}）：{exc}", recording_id=recording_id)
                    if consecutive_failures > retry_limit:
                        break
                    retries_used += 1
                    if state["stop"].wait(self.settings.record_retry_delay) or self.stop_event.is_set():
                        break
                    continue
                part_path = source_path.parent / f"source.part{len(parts) + 1:02d}.ts"
                # Live HTTP reconnects can restart at a new FLV header mid-packet.
                # Let this loop reopen the demuxer into a separate, validated part.
                ffmpeg_args = [
                    self.settings.ffmpeg_path,
                    "-hide_banner",
                    "-loglevel",
                    "warning",
                    "-stdin",
                    "-xerror",
                    "-user_agent",
                    USER_AGENT,
                    "-referer",
                    f"https://live.bilibili.com/{room_id}",
                    "-rw_timeout",
                    "15000000",
                    "-i",
                    stream_url,
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-c",
                    "copy",
                    "-f",
                    "mpegts",
                    str(part_path),
                ]
                # Redirecting output does not suppress a console under the windowed EXE.
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                ffmpeg_log = ffmpeg_log_path.open("ab")
                ffmpeg_log.write(f"\n[{now_text()}] attempt {retries_used + 1}\n".encode())
                ffmpeg_log.flush()
                try:
                    with self._active_lock:
                        if state["stop"].is_set() or self.stop_event.is_set():
                            break
                        # Anchor each attempt separately. Network waits between them never enter the merged MP4.
                        part_start = time.monotonic() - started_monotonic
                        process = subprocess.Popen(ffmpeg_args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=ffmpeg_log, bufsize=0, creationflags=creationflags)
                        state["process"] = process
                finally:
                    if state.get("process") is None:
                        ffmpeg_log.close()
                last_size = 0
                last_growth = time.monotonic()
                capture_starts[len(parts):] = [part_start]
                try:
                    with self.db._connect() as conn:
                        conn.execute("UPDATE recordings SET metadata_json=json_set(metadata_json,'$.capture_starts',json(?)) WHERE id=?",
                                     (json.dumps(capture_starts), recording_id))
                except sqlite3.Error as exc:
                    self.emit("warning", f"无法保存录播分段起点，继续录制：{exc}", recording_id=recording_id)
                if len(boundaries) < len(parts) and not self._fast_stop.is_set():
                    try:
                        length = self.ffmpeg.duration(parts[-1])
                        base = boundaries[-1] if boundaries else 0.
                        boundaries.append(base + length if base >= 0 and math.isfinite(length) and length > 0 else -1.)
                    except (OSError, RuntimeError, ValueError):
                        boundaries.append(-1.)
                if room_config.get("song_enabled"):
                    song_stop = threading.Event()
                    try:
                        self.songs.watch_part(recording_id, room_id, title, part_path,
                                              max(0., boundaries[-1]) if boundaries else 0., song_stop)
                    except (RuntimeError, OSError) as exc:
                        self.emit("warning", f"歌声监测启动失败：{exc}", recording_id=recording_id)
                while process.poll() is None and not state["stop"].is_set() and not self.stop_event.is_set():
                    state["stop"].wait(1)
                    try:
                        size = part_path.stat().st_size if part_path.exists() else 0
                    except OSError:
                        size = 0
                    if size > last_size:
                        last_size = size
                        last_growth = time.monotonic()
                    elif time.monotonic() - last_growth >= self.settings.record_stall_seconds:
                        self.emit("warning", f"录播文件 {self.settings.record_stall_seconds} 秒未增长，重启流连接", recording_id=recording_id)
                        self._stop_process(process)
                        break
                song_stop.set()
                self._stop_process(process, fast=self._fast_stop.is_set())
                last_return_code = process.poll()
                state["process"] = None
                ffmpeg_log.close()
                try:
                    part_size = part_path.stat().st_size if part_path.exists() else 0
                except OSError:
                    part_size = 0
                if part_size > 0:
                    parts.append(part_path)
                    consecutive_failures = 0
                    if int(self.settings.record_retry_count) <= 0:
                        break
                else:
                    part_path.unlink(missing_ok=True)
                    consecutive_failures += 1
                if state["stop"].is_set() or self.stop_event.is_set():
                    break
                live = True
                try:
                    check = room_client.room_info(room_id)
                    live = bool(check.get("live_status"))
                    if state["live_time"] and check.get("live_time") and str(check["live_time"]) != state["live_time"]:
                        live = False
                except BilibiliCooldown:
                    # The shared deadline is handled on the next stream URL request.
                    pass
                except Exception as exc:
                    self.emit("warning", f"录制健康检查失败，暂按直播中处理：{exc}", recording_id=recording_id)
                if not live:
                    break
                retry_limit = startup_retry_limit if not parts else int(self.settings.record_retry_count)
                if consecutive_failures > retry_limit:
                    self.emit("warning", "直播流连续不可用，保留已录制分段", recording_id=recording_id)
                    break
                retries_used += 1
                self.emit("info", f"直播流中断，{self.settings.record_retry_delay} 秒后重新获取地址（连续重试 {consecutive_failures}/{retry_limit}）", recording_id=recording_id)
                if state["stop"].wait(self.settings.record_retry_delay) or self.stop_event.is_set():
                    break

            if collector:
                collector.stop(timeout=0.5 if self._fast_stop.is_set() else 5)
                state["danmaku_collector"] = None
            if self._fast_stop.is_set() and not parts:
                parts = self._retained_parts(source_path)
            if parts and self._fast_stop.is_set():
                final_path = parts[0]
                self.db.finish_recording(recording_id, "error", str(final_path), now_text(), 0,
                                         f"快速退出：已保留 {len(parts)} 个原始分段，尚未合并或校验。")
                finished = True
                self.emit("recording_done", f"录播分段已保存：{title}（待校验）", recording_id=recording_id)
            elif parts:
                # On failure the record must point to retained media, not a partial MP4.
                final_path = parts[0]
                with self._active_lock:
                    state["merging"] = True
                self.emit("info", "录播分段已保存，正在合并并校验完整音视频…", recording_id=recording_id)
                final_path = self.ffmpeg.merge_recording_parts(parts, source_path.with_suffix(".mp4"))
                duration = self.ffmpeg.duration(final_path)
                if not math.isfinite(duration) or duration < 1:
                    raise RuntimeError(f"合并后的录播时长无效或不足 1 秒，FFmpeg 退出码 {last_return_code}")
                boundaries = boundaries[:len(parts) - 1]
                with self.db._connect() as conn:
                    conn.execute("UPDATE recordings SET song_breaks=? WHERE id=?", (json.dumps(boundaries), recording_id))
                if collector:
                    try:
                        if collector.thread and collector.thread.is_alive():
                            raise RuntimeError("弹幕采集尚未结束")
                        align_live_danmaku(danmaku_path, capture_starts[:len(parts)], boundaries, duration)
                    except (OSError, RuntimeError, ValueError) as exc:
                        self.emit("warning", f"弹幕时间轴未能校正，保留原始弹幕：{exc}", recording_id=recording_id)
                self.db.finish_recording(recording_id, "complete", str(final_path), now_text(), duration)
                finished = True
                for part in parts if not self._fast_stop.is_set() else ():
                    part.unlink(missing_ok=True)
                with self._active_lock:
                    if self._active.get(room_id) is state and not state.get("manual_stop"):
                        self._recovery.pop(room_id, None)
                self.emit("recording_done", f"录播完成：{title}（{format_seconds(duration)}）", recording_id=recording_id)
                if room_config.get("song_enabled"):
                    try:
                        self.songs.scan(recording_id, room_id)
                    except Exception as exc:
                        self.emit("warning", f"录播已保存，歌切排队失败：{exc}", recording_id=recording_id)
                if not self.stop_event.is_set() and bool(room_config.get("auto_asr", 1)) and bool(self.settings.auto_slice):
                    self.analyze_recording(recording_id)
            else:
                if self._fast_stop.is_set():
                    self.db.finish_recording(recording_id, "error", str(source_path), now_text(), 0,
                                             "快速退出：尚无可保留录播分段。")
                    finished = True
                    return
                detail = ""
                try:
                    log_lines = [line.strip() for line in ffmpeg_log_path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
                    detail = "\n".join(re.sub(r"https?://\S+", "<stream-url>", line) for line in log_lines[-4:])[:500]
                except OSError:
                    pass
                error = "FFmpeg 没有生成录播文件（可能是流地址失效或录制进程异常）"
                if detail:
                    error += "：" + detail
                self.db.finish_recording(recording_id, "error", str(final_path or source_path or ""), now_text(), 0, error)
                finished = True
                self.emit("error", error, recording_id=recording_id, notification="recording_error")
                self._schedule_recording_recovery(room_id, state)
        except Exception as exc:
            detail = f"录制失败：{exc}"
            retained_duration = 0.0
            if self._fast_stop.is_set() and not parts and source_path:
                parts = self._retained_parts(source_path)
            if parts:
                if not self._fast_stop.is_set():
                    for part in parts:
                        try:
                            duration = self.ffmpeg.duration(part)
                            if math.isfinite(duration) and duration > 0:
                                retained_duration += duration
                        except (OSError, RuntimeError, ValueError):
                            pass
                final_path = parts[0]
                detail = f"录播收尾失败（已保留 {len(parts)} 个原始分段，探测时长 {format_seconds(retained_duration)}，尚未通过完整校验）：{exc}"
            if collector:
                collector.stop(timeout=0.5 if self._fast_stop.is_set() else 5)
            if recording_id is not None and not finished:
                self.db.finish_recording(recording_id, "error", str(final_path or source_path or ""), now_text(), retained_duration, detail)
            self.emit("error", detail, room_id=room_id, recording_id=recording_id, notification="recording_error")
            self._schedule_recording_recovery(room_id, state)
        finally:
            song_stop.set()
            process = state.get("process")
            if process and process.poll() is None:
                self._stop_process(process, fast=self._fast_stop.is_set())
            with self._active_lock:
                if self._active.get(room_id) is state:
                    self._active.pop(room_id, None)
                if self._finishing.get(room_id) is state:
                    self._finishing.pop(room_id)

"""Clip creation and review."""
from __future__ import annotations

import contextlib

import hashlib
import json
import shutil
from functools import partial
from pathlib import Path
from hikami_glossary import correction_rules
from streamclip.bilibili.danmaku import load_danmaku_sidecar
from streamclip.llm.editorial import (
    build_publish_description, build_title_candidates, normalize_highlights, publish_tags,
    review_flags_for_candidate, score_event_completeness, visual_review_warning,
)
from streamclip.llm.prompts import DEFAULT_EDITORIAL_PROFILE, EDITORIAL_PROFILES, _EDITORIAL
from streamclip.media.subtitles import (
    build_clip_srt, load_transcript_segments, load_verified_transcript, recording_transcript_path,
)
from streamclip.recording_files import recording_sidecar
from typing import Any
from streamclip.common import (
    COVER_MAX_LINES, TaskCancelled, clip_cover_signature, clip_render_signature, now_text, parse_timecode, render_filename, split_cover_text,
    asr_timeline_signature, atomic_output, validate_cover, validate_range, write_text_atomic,
)


def _render_metadata(clip: dict) -> dict:
    try:
        data = json.loads(Path(clip["path"]).with_suffix(".render.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _video_stamp(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_size, info.st_mtime_ns]


def _current_render(clip: dict, metadata: dict, signature: str, candidate: dict) -> bool:
    if not clip or clip["status"] != "complete" or metadata.get("signature") != signature:
        return False
    try:
        return (metadata.get("video_stamp") == _video_stamp(Path(clip["path"]))
                and metadata.get("source_signature") == asr_timeline_signature(Path(clip["recording_path"]))
                and metadata.get("cover_input") == clip_cover_signature(candidate)
                and metadata.get("cover_stamp") == _video_stamp(Path(clip["thumbnail_path"])))
    except (OSError, ValueError):
        return False


class ClipJobs:
    def _subtitle_entries(self, record: dict[str, Any]) -> list[dict]:
        room = self.db.get_room(str(record.get("room_id") or ""))
        scope = self.db.glossary.channel_for_recording(record, room, create=False)
        return self.db.glossary.entries(scope, merged=True)

    def _clip_render_context(self, record: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
        path = recording_transcript_path(record)
        signature = clip_render_signature(self.settings, path)
        if not self.settings.subtitle_burn_enabled or not path.is_file():
            return signature, []
        rules = correction_rules(self._subtitle_entries(record))
        if not any(source != target for source, target in rules):
            return signature, []
        digest = hashlib.sha256(json.dumps(rules, ensure_ascii=False).encode()).hexdigest()[:20]
        return signature + "." + digest, rules

    def _queue_clip_task(self, unique: str, payload: dict, force: bool = False) -> tuple[int, bool]:
        task_id, new = self.db.create_task("clip", unique, payload, force=force)
        # A → B → A can reuse an old task whose single output file now contains B.
        if not new and (self.db.get_task(task_id) or {}).get("status") == "complete":
            candidate = payload.get("candidate") or {}
            clip = self.db.find_clip(payload["recording_id"], payload["start"], payload["end"], payload["title"],
                                     candidate.get("editor_key", ""))
            if not clip or not _current_render(clip, _render_metadata(clip), payload["render_signature"], candidate):
                return self.db.create_task("clip", unique, payload, force=True)
        return task_id, new

    def create_clip(self, recording_id: int, start: Any, end: Any, title: str, *, edits: dict | None = None) -> int:
        start_value = parse_timecode(start)
        end_value = parse_timecode(end)
        clean_title = str(title or "精彩片段").strip() or "精彩片段"
        record = self.db.get_recording(int(recording_id))
        if not record:
            raise RuntimeError("录播不存在")
        render_signature, _ = self._clip_render_context(record)
        unique = f"{int(recording_id)}:{start_value:.3f}:{end_value:.3f}:{clean_title}:{render_signature}"
        payload = {"recording_id": int(recording_id), "start": start_value, "end": end_value, "title": clean_title, "auto": False, "render_signature": render_signature}
        try:
            highlights = json.loads(record.get("highlights_json") or "[]")
        except (TypeError, ValueError):
            highlights = []
        for raw in highlights if edits is None and isinstance(highlights, list) else []:
            items = normalize_highlights([raw], float(record.get("duration") or 0))
            if not items or items[0].get("source") != "llm":
                continue
            item = items[0]
            try:
                render_start, render_end = validate_range(parse_timecode(raw.get("render_start", item["start"])), parse_timecode(raw.get("render_end", item["end"])), float(record.get("duration") or 0))
            except (TypeError, ValueError):
                continue
            if abs(render_start - start_value) < 0.01 and abs(render_end - end_value) < 0.01 and clean_title in [item["title"], *item.get("title_candidates", [])]:
                payload["candidate"] = {**item, "render_start": render_start, "render_end": render_end, "title": clean_title, "title_candidates": build_title_candidates(clean_title, candidates=item.get("title_candidates"))}
                unique += ":" + clip_cover_signature(item)
                break
        if edits is not None:
            validate_range(start_value, end_value, float(record["duration"]))
            previous_id = int(edits.get("clip_id") or 0)
            prior_flags, prior = [], {}
            if previous_id:
                previous = self.db.get_clip(previous_id)
                if not previous or previous["deleted"] or previous["recording_id"] != int(recording_id):
                    raise ValueError("原切片已删除或不属于该录播")
                _, prior_flags, prior = self.db.clip_review(previous_id)
            frame = edits.get("frame_time")
            if frame is not None:
                frame = float(frame)
                if not start_value <= frame <= end_value - .05:
                    raise ValueError("所选封面帧超出切片区间")
            lines = str(edits.get("cover_text") or "").strip().splitlines()
            if len(lines) > COVER_MAX_LINES:
                raise ValueError(f"封面文字最多{COVER_MAX_LINES}行")
            candidate = {key: prior[key] for key in ("reason", "title_evidence", "editorial_review", "content_tags", "tags", "cover_text_side") if key in prior}
            if isinstance(prior.get("editorial_profile"), str) and prior["editorial_profile"] in EDITORIAL_PROFILES:
                candidate["editorial_profile"] = prior["editorial_profile"]
            candidate.update(source="manual", title=clean_title, editor_original_id=previous_id, editor_frame_time=frame,
                             title_candidates=build_title_candidates(clean_title, candidates=str(edits.get("titles") or "").splitlines()),
                             cover_text="\n".join(lines) or clean_title, review_flags=prior_flags,
                             editor_prior_warning=str(prior["visual_review"].get("reason") or "未提供原因") if visual_review_warning(prior) else "",
                             render_start=start_value, render_end=end_value)
            key = hashlib.sha256(json.dumps([unique, candidate], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]
            candidate["editor_key"] = key
            payload["candidate"] = candidate
            unique += ":manual:" + key
        task_id, is_new = self._queue_clip_task(unique, payload)
        if is_new:
            self._schedule_task(task_id, lambda: self._create_clip_task(payload, task_id))
        return task_id

    def _create_clip_task(self, payload: dict[str, Any], task_id: int) -> None:
        if not self.db.claim_task(task_id):
            return
        try:
            payload = json.loads(self.db.get_task(task_id)["payload_json"])
            # Different cover variants of one clip write to the same output files.
            key = (payload["recording_id"], round(payload["start"], 3), round(payload["end"], 3), payload.get("title"))
            with self._render_locks[hash(key) % len(self._render_locks)]:
                if self._task_cancelled(task_id):
                    raise TaskCancelled("切片任务已取消")
                clip_id = self._create_clip_sync(
                    int(payload["recording_id"]), float(payload["start"]), float(payload["end"]),
                    str(payload.get("title") or "精彩片段"), bool(payload.get("auto")), task_id,
                    payload.get("candidate") if isinstance(payload.get("candidate"), dict) else None,
                )
            warning = visual_review_warning(self.db.clip_review(clip_id)[2])
            if not self.db.complete_task_if_active(task_id, "切片完成" + ("；" + warning if warning else ""), {"clip_id": clip_id}):
                raise TaskCancelled("已取消，生成的切片保留，未自动投稿")
            if payload.get("auto"):
                try:
                    self.enqueue_upload(clip_id, start=True, auto=True)
                except Exception as exc:
                    self.emit("warning", f"切片已生成但未进入自动投稿：{exc}", clip_id=clip_id)
            self.emit("clip_done", f"切片完成：{payload.get('title') or '精彩片段'}", clip_id=clip_id)
        except TaskCancelled as exc:
            self._task_update(task_id, status="cancelled", error=str(exc), message=str(exc))
            self.emit("warning", str(exc), task_id=task_id)
        except Exception as exc:
            self._task_update(task_id, status="error", error=str(exc), message="切片失败")
            self.emit("error", f"切片失败：{exc}", task_id=task_id)

    def _create_clip_job(self, recording_id: int, start: Any, end: Any, title: str) -> None:
        # Compatibility entry point for older callers.
        self.create_clip(recording_id, start, end, title)

    def _create_clip_sync(
        self,
        recording_id: int,
        start: float,
        end: float,
        title: str,
        auto: bool,
        task_id: int = 0,
        candidate: dict[str, Any] | None = None,
    ) -> int:
        from app import write_json_atomic
        record = self.recording_media(recording_id)
        if not record:
            raise RuntimeError("录播不存在")
        source = Path(record["path"])
        if not source.exists():
            raise RuntimeError("录播文件不存在")
        start, end = validate_range(start, end, float(record.get("duration") or 0) or None)
        clean_title = title.strip() or "精彩片段"
        transcript_path = recording_transcript_path(record)
        render_signature, subtitle_rules = self._clip_render_context(record)
        candidate_data = dict(candidate or {})
        if auto and candidate_data.get("source") == "heuristic":
            raise RuntimeError("旧规则候选尚未经过事件选题与标题编辑，请重新分析高光后再生成切片")
        if transcript_path.is_file() and (auto or bool(getattr(self.settings, "subtitle_burn_enabled", True))):
            load_verified_transcript(source, transcript_path)
        duration = float(record.get("duration") or 0.0)
        source_segments = load_transcript_segments(transcript_path)
        danmaku_file = Path(record["danmaku_path"]) if record.get("danmaku_path") else None
        if danmaku_file is not None and not danmaku_file.is_absolute():
            danmaku_file = source.parent / danmaku_file
        source_danmaku = load_danmaku_sidecar(danmaku_file, duration, str(record.get("started_at") or "")) if danmaku_file else []
        completeness = score_event_completeness(start, end, source_segments, source_danmaku, duration)
        if not candidate_data:
            candidate_data = {
                "source_start": start,
                "source_end": end,
                "render_start": start,
                "render_end": end,
                "title": clean_title,
                "title_candidates": build_title_candidates(clean_title, str(record.get("room_id") or "")),
                "signals": {"event_completeness": completeness},
                "confidence": completeness,
            }
        computed_flags = review_flags_for_candidate(candidate_data, source_segments, source_danmaku, record, completeness)
        candidate_data["review_flags"] = list(dict.fromkeys([str(value) for value in candidate_data.get("review_flags") or []] + computed_flags))
        source_room = self.db.get_room(str(record.get("room_id") or "")) or {}
        try:
            record_metadata = json.loads(str(record.get("metadata_json") or "{}"))
        except (TypeError, json.JSONDecodeError):
            record_metadata = {}
        if not isinstance(record_metadata, dict):
            record_metadata = {}
        source_name = str(record_metadata.get("source_name") or record.get("source_name") or source_room.get("name") or record.get("room_id") or "未知主播")
        title_values = candidate_data.get("title_candidates")
        if not isinstance(title_values, list) or not title_values:
            title_values = build_title_candidates(clean_title, source_name)
            candidate_data["title_candidates"] = title_values
        candidate_data.setdefault("cover_text", "\n".join(split_cover_text(str(title_values[0]), 2)))
        candidate_data.setdefault("description", build_publish_description(record, start, end, source_name, str(candidate_data.get("reason") or ""), str(record.get("summary") or clean_title)))
        profile_id = candidate_data.get("editorial_profile") or source_room.get("editorial_profile") or DEFAULT_EDITORIAL_PROFILE
        profile = EDITORIAL_PROFILES[profile_id]
        candidate_data.setdefault("editorial_profile", profile_id)
        candidate_data.setdefault("editorial_prompt_version", _EDITORIAL["version"])
        candidate_data.setdefault("tags", publish_tags(candidate_data.get("content_tags"), str(record.get("room_id") or ""), profile, source_name))
        candidate_data.setdefault("category_suggestion", profile["category"])
        candidate_flags = [str(value) for value in candidate_data.get("review_flags") or [] if str(value).strip()]
        editor_key = str(candidate_data.get("editor_key") or "")
        existing = self.db.find_clip(recording_id, start, end, clean_title, editor_key)
        if existing and str(existing.get("status")) == "complete" and Path(str(existing.get("path") or "")).exists():
            metadata = _render_metadata(existing)
            if (_current_render(existing, metadata, render_signature, candidate or {})
                    and metadata.get("editorial_profile") == profile_id):
                validate_cover(Path(existing["thumbnail_path"]))
                if candidate_data:
                    current_status, current_flags, current_metadata = self.db.clip_review(int(existing["id"]))
                    current_review = current_metadata.get("visual_review")
                    current_metadata.update(candidate_data)
                    if isinstance(current_review, dict):
                        current_metadata["visual_review"] = current_review
                    self.db.set_clip_review(int(existing["id"]), current_status or "ready", list(dict.fromkeys(current_flags + candidate_flags)), current_metadata)
                return int(existing["id"])
        digest = hashlib.sha256(f"{recording_id}:{start:.3f}:{end:.3f}:{clean_title}".encode()).hexdigest()[:12]
        filename = render_filename(f"{recording_id}_{digest}_{record['room_id']}_{start:.3f}-{end:.3f}_{clean_title}", 110) + ".mp4"
        if editor_key:
            filename = f"{Path(filename).stem}_edit_{editor_key}.mp4"
        destination = Path(str(existing.get("path"))) if existing and existing.get("path") else self.settings.clips_path / filename
        if not existing and any(destination.with_suffix(suffix).exists() for suffix in (".mp4", ".jpg", ".srt", ".render.json")):
            raise FileExistsError(f"切片目标已存在，为避免覆盖请改用其他标题：{destination.name}")
        source_signature = asr_timeline_signature(source)
        if hasattr(self.ffmpeg, "has_video"):
            try:
                if not self.ffmpeg.has_video(source):
                    raise RuntimeError("源媒体没有视频流，无法生成视频切片")
            except RuntimeError:
                raise
            except Exception:
                # Some custom FFprobe builds do not expose stream probing; the
                # actual clip command below remains the final validation.
                pass
        if existing:
            clip_id = int(existing["id"])
            self.db.set_clip_status(clip_id, "processing", "", task_id=task_id or None)
        else:
            review_status = "fact_checked" if candidate_data else "candidate"
            clip_id = self.db.create_clip(
                recording_id,
                clean_title,
                start,
                end,
                str(destination),
                task_id,
                candidate_data,
                review_status,
                candidate_flags,
            )
        try:
            if task_id:
                self._task_update(task_id, progress=20, message="FFmpeg 正在生成切片")
            candidate_data = self.ffmpeg.review_cover(source, destination, start, end, candidate_data, lambda message: self.emit("clip", message, clip_id=clip_id), on_usage=partial(self.db.record_ai_usage, recording_id))
            warning = visual_review_warning(candidate_data)
            if warning:
                self.emit("warning", warning, clip_id=clip_id)
            subtitle_path = destination.with_suffix(".srt")
            subtitle_content = ""
            if bool(getattr(self.settings, "subtitle_burn_enabled", True)):
                subtitle_content = build_clip_srt(source_segments, start, end, subtitle_rules)
            video_signature = hashlib.sha256(json.dumps([
                source_signature, start, end, clip_render_signature(self.settings, video_only=True), subtitle_content,
            ], ensure_ascii=False).encode()).hexdigest()
            if subtitle_content.strip():
                if not subtitle_path.is_file() or subtitle_path.read_bytes() != subtitle_content.encode():
                    write_text_atomic(subtitle_path, subtitle_content)
            else:
                subtitle_path.unlink(missing_ok=True)
            previous = existing
            if not previous and candidate_data.get("editor_original_id"):
                previous = self.db.get_clip(int(candidate_data["editor_original_id"]))
            if self._task_cancelled(task_id):
                raise TaskCancelled("切片任务已取消")
            reuse = False
            if previous and not previous["deleted"] and previous["recording_id"] == recording_id:
                cached_path = Path(previous["path"])
                cached = _render_metadata(previous)
                reuse = (cached.get("video_signature") == video_signature and cached_path.is_file()
                         and cached.get("video_stamp") == _video_stamp(cached_path))
                if reuse and cached_path != destination:
                    with atomic_output(destination) as staged:
                        shutil.copyfile(cached_path, staged)
                        if cached["video_stamp"] != _video_stamp(cached_path):
                            raise RuntimeError("原切片发生变化，请重新生成。")
            if not reuse:
                self.ffmpeg.clip(source, destination, start, end, subtitle_path if subtitle_content.strip() else None)
            if asr_timeline_signature(source) != source_signature:
                raise RuntimeError("渲染期间源录播发生变化，请重新生成。")
            thumbnail_path = destination.with_suffix(".jpg")
            cover_generated = False
            try:
                representative = candidate_data.get("representative_timestamp") if isinstance(candidate_data, dict) else None
                try:
                    frame_offset = float(representative) - start if representative is not None else max(0.0, (end - start) / 3.0)
                except (TypeError, ValueError):
                    frame_offset = max(0.0, (end - start) / 3.0)
                frame_offset = max(0.0, min(max(0.0, end - start - 0.05), frame_offset))
                cover_title = str(candidate_data.get("cover_text") or clean_title)
                self.ffmpeg.thumbnail(source, thumbnail_path, start + frame_offset, cover_title,
                                      layout=str(profile.get("cover_layout") or "reference"), text_side=str(candidate_data.get("cover_text_side") or "left"))
                cover_generated = thumbnail_path.exists() and thumbnail_path.stat().st_size > 0
            except Exception as exc:
                raise RuntimeError(f"封面生成失败，视频已保留但不会投稿：{exc}") from exc
            validate_cover(thumbnail_path)
            self.db.set_clip_status(clip_id, "complete", thumbnail_path=str(thumbnail_path) if thumbnail_path.exists() else "")
            _existing_review_status, existing_flags, existing_metadata = self.db.clip_review(clip_id)
            merged_flags = list(dict.fromkeys(existing_flags + candidate_flags))
            if warning:
                review_status = "manual_review"
            elif thumbnail_path.exists():
                review_status = "ready"
            else:
                review_status = "rendered"
            existing_metadata.update(candidate_data if isinstance(candidate_data, dict) else {})
            existing_metadata.update({"render_start": start, "render_end": end, "cover_path": str(thumbnail_path) if thumbnail_path.exists() else ""})
            history = existing_metadata.get("state_history") if isinstance(existing_metadata.get("state_history"), list) else []
            history.extend(["rendered", "manual_review" if warning else "cover_checked"] if thumbnail_path.exists() else ["rendered"])
            existing_metadata["state_history"] = list(dict.fromkeys(str(value) for value in history))
            self.db.set_clip_review(clip_id, review_status, merged_flags, existing_metadata)
            if not editor_key:
                self._update_publish_package_candidate(recording_id, start, end, clean_title, review_status, clip_id, str(thumbnail_path) if thumbnail_path.exists() else "")
            if cover_generated:
                render_metadata = {
                    "signature": render_signature,
                    "source_signature": source_signature,
                    "cover_input": clip_cover_signature(candidate or {}),
                    "video_signature": video_signature,
                    "video_stamp": _video_stamp(destination),
                    "cover_stamp": _video_stamp(thumbnail_path),
                    "subtitle_burned": bool(subtitle_content.strip()),
                    "subtitle_path": str(subtitle_path) if subtitle_content.strip() else "",
                    "cover_path": str(thumbnail_path),
                    "cover_text": cover_title,
                    "editorial_profile": profile_id,
                    "cover_text_side": candidate_data.get("cover_text_side") or "left",
                    "generated_at": now_text(),
                }
                metadata_path = destination.with_suffix(".render.json")
                write_json_atomic(metadata_path, render_metadata)
            return clip_id
        except Exception as exc:
            self.db.set_clip_status(clip_id, "error", str(exc))
            raise

    def _update_publish_package_candidate(
        self,
        recording_id: int,
        start: float,
        end: float,
        title: str,
        status: str,
        clip_id: int = 0,
        cover_path: str = "",
    ) -> None:
        """Keep the editable package in sync with rendered/reviewed clips."""
        from app import write_json_atomic
        recording = self.db.get_recording(int(recording_id))
        if not recording:
            return
        source = Path(str(recording.get("path") or ""))
        package_path = Path(str(recording.get("publish_package_path") or recording_sidecar(source, ".publish.json")))
        if not package_path.is_absolute() and source.parent:
            package_path = source.parent / package_path
        with self._package_lock:
            if not package_path.is_file():
                return
            try:
                package = json.loads(package_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return
            candidates = package.get("candidates") if isinstance(package, dict) else None
            if not isinstance(candidates, list):
                return
            matched = False
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                interval = candidate.get("render_interval") if isinstance(candidate.get("render_interval"), dict) else {}
                try:
                    same_range = abs(float(interval.get("start", -999)) - float(start)) < 0.05 and abs(float(interval.get("end", -999)) - float(end)) < 0.05
                except (TypeError, ValueError):
                    same_range = False
                if same_range:
                    candidate["review_status"] = status
                    if clip_id:
                        candidate["clip_id"] = int(clip_id)
                        _, _, rendered_metadata = self.db.clip_review(int(clip_id))
                        for field in ("visual_review", "cover_candidates_path", "representative_timestamp"):
                            if field in rendered_metadata:
                                candidate[field] = rendered_metadata[field]
                    if cover_path:
                        candidate["cover_path"] = str(cover_path)
                    candidate["updated_at"] = now_text()
                    matched = True
                    break
            if matched:
                with contextlib.suppress(OSError, TypeError, ValueError):
                    write_json_atomic(package_path, package)

    def _load_publish_candidate_for_clip(self, clip: dict[str, Any]) -> dict[str, Any]:
        recording = self.db.get_recording(int(clip.get("recording_id") or 0))
        if not recording:
            return {}
        source = Path(str(recording.get("path") or ""))
        package_path = Path(str(recording.get("publish_package_path") or recording_sidecar(source, ".publish.json")))
        if not package_path.is_absolute() and source.parent:
            package_path = source.parent / package_path
        if not package_path.is_file():
            return {}
        try:
            package = json.loads(package_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {}
        candidates = package.get("candidates") if isinstance(package, dict) else None
        if not isinstance(candidates, list):
            return {}
        start, end = float(clip.get("start_time") or 0.0), float(clip.get("end_time") or 0.0)
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            interval = candidate.get("render_interval") if isinstance(candidate.get("render_interval"), dict) else {}
            try:
                if abs(float(interval.get("start", -999)) - start) < 0.05 and abs(float(interval.get("end", -999)) - end) < 0.05:
                    return dict(candidate)
            except (TypeError, ValueError):
                continue
        return {}

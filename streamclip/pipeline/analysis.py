"""Recording analysis and glossary tasks."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from functools import partial
from hikami_glossary import (
    Discoverer, asr_vocabulary, correct_recap, corrected_segments, extract_suggested_terms, knowledge_parts, prompt_reference,
)
from pathlib import Path
from streamclip.asr.audio import normalize_audio_type, remap_trimmed_segments, summarize_speakers
from streamclip.asr.dashscope import Transcriber, normalize_dashscope_model
from streamclip.bilibili.danmaku import load_danmaku_sidecar
from streamclip.config import Settings
from streamclip.llm.client import LLMClient
from streamclip.llm.editorial import (
    _danmaku_prompt_context, _transcript_text, build_markdown_recap,
    build_publish_package, enrich_highlights_for_publish, select_publish_candidates,
)
from streamclip.llm.prompts import DEFAULT_EDITORIAL_PROFILE, streamer_notes_prompt
from streamclip.media.subtitles import (
    asr_intermediate_suffixes, build_srt_from_segments, load_verified_transcript,
    recording_transcript_path,
)
from streamclip.recording_files import layout, recording_sidecar
from typing import Any
from streamclip.common import (
    TaskCancelled, _redact_secret, asr_timeline_signature, clip_cover_signature, format_seconds,
    write_text_atomic,
)


class RecordingAnalysis:
    def _schedule_analysis(self, task_id: int, payload: dict) -> None:
        local = not payload.get("reuse_transcript") and payload.get("transcription_provider") in {"local", "moss"}
        self._schedule_task(task_id, lambda: self._analyze_recording(int(payload["recording_id"]), task_id), local_asr=local)

    def analyze_recording(self, recording_id: int, force: bool = False, reuse_transcript: bool = False,
                          run_pipeline: bool = False, *, asr_only: bool = False) -> int:
        if asr_only and self.settings.transcription_provider in {"none", "关闭"}:
            raise ValueError("请先在「语音与 AI」选择识别方式。")
        payload = {"recording_id": int(recording_id), "reuse_transcript": bool(reuse_transcript and not asr_only),
                   "asr_only": asr_only, "run_pipeline": bool(run_pipeline),
                   "transcription_provider": self.settings.transcription_provider}
        task_id, is_new = self.db.create_task("analysis", f"recording:{int(recording_id)}", payload, force=force)
        if force and not is_new:
            raise ValueError("该录播已有分析任务，请等待结束后再操作。")
        if is_new:
            self._schedule_analysis(task_id, payload)
        return task_id

    def _start_glossary_job(self, channel_id: str, recording_id: int | None, mode: str, settings: Settings | None = None) -> bool:
        snapshot = replace(settings or self.settings)
        if not snapshot.llm_model.strip():
            raise ValueError("请先在“语音与 AI”配置 AI 模型。")
        if not channel_id or mode not in {"discover", "review"}:
            raise ValueError("请选择主播后再发现或复核术语。")
        key = (channel_id, mode, recording_id if mode == "discover" else None)
        with self._glossary_jobs_lock:
            if self._update_pending or key in self._glossary_jobs:
                return False
            self._glossary_jobs.add(key)

        def worker() -> None:
            def progress(message: str) -> None:
                if self.stop_event.is_set():
                    raise TaskCancelled("术语任务已取消")
                self.events.put({"kind": "glossary_job", "channel_id": channel_id, "message": message, "finished": False})
            try:
                progress("正在发现新术语…" if mode == "discover" else "正在 AI 复核候选…")
                client = LLMClient(snapshot, progress, on_usage=partial(self.db.record_ai_usage, recording_id) if mode == "discover" and recording_id else None)
                discoverer = Discoverer(self.db.glossary, client.chat, progress)
                if mode == "discover":
                    record = self.db.get_recording(int(recording_id or 0))
                    if not record:
                        raise ValueError("录播不存在。")
                    source = recording_transcript_path(record)
                    if not source.is_file() or source.stat().st_size > 100_000_000:
                        raise ValueError("还没有可用转写，请先分析录播。")
                    payload = json.loads(source.read_text(encoding="utf-8"))
                    segments = payload.get("raw_segments", payload.get("segments", [])) if isinstance(payload, dict) else payload
                    if not isinstance(segments, list) or any(not isinstance(item, dict) for item in segments):
                        raise ValueError("转写格式无效。")
                    count = discoverer.discover(channel_id, str(recording_id), segments)
                    message = f"本次提取 {count} 条建议，跨录播重复的写法会出现在「待确认新词」中。"
                else:
                    count = discoverer.review(channel_id)
                    message = f"AI 已复核 {count} 条候选，仍需人工通过后入库。"
                result = {"kind": "glossary_job", "channel_id": channel_id, "message": message, "finished": True}
            except Exception as exc:
                result = {"kind": "glossary_job", "channel_id": channel_id, "message": str(exc), "error": True, "finished": True}
            finally:
                with self._glossary_jobs_lock:
                    self._glossary_jobs.discard(key)
            self.events.put(result)

        try:
            self.executor.submit(worker)
        except RuntimeError:
            with self._glossary_jobs_lock:
                self._glossary_jobs.discard(key)
            raise
        return True

    def _analyze_recording(self, recording_id: int, task_id: int | None = None) -> None:
        from app import analyze_transcript, write_json_atomic
        if task_id and not self.db.claim_task(int(task_id)):
            return
        record = self.db.get_recording(recording_id)
        if not record:
            self._task_update(task_id, status="error", error="录播不存在")
            return
        path = Path(record["path"])
        if not path.exists():
            self.emit("error", "录播文件不存在，无法分析", recording_id=recording_id)
            self._task_update(task_id, status="error", error="录播文件不存在")
            return
        try:
            if record.get("status") in {"starting", "recording", "stopping"}:
                raise ValueError("录播仍在写入，请停止录制后再分析。")
            if self.recovery_inputs(record):
                raise ValueError("请先恢复录播，再进行处理。")
            record = self.recording_media(recording_id)
            path = Path(record["path"])
            task = self.db.get_task(task_id) if task_id else None
            task_payload = json.loads((task or {}).get("payload_json") or "{}")
            run_pipeline = bool(task_payload.get("run_pipeline"))
            asr_only = bool(task_payload.get("asr_only"))
            room_config = self.db.get_room(str(record.get("room_id") or "")) or {}
            channel_id = self.db.glossary.channel_for_recording(record, room_config)
            glossary_entries = self.db.glossary.entries(channel_id, merged=True)
            vocabulary = asr_vocabulary(glossary_entries)
            # Later passes trim the tail. Put the editor's own notes ahead of the general reference.
            manual, summary_note = knowledge_parts(self.db.glossary.note(channel_id))
            room_id = str(record.get("room_id") or "")
            if record.get("glossary_channel_id"):
                room_id = next((c["room_id"] for c in self.db.glossary.channels() if c["channel_id"] == channel_id), "")
            glossary_prompt = "\n\n".join(filter(None, (
                "## 手工补充与标题偏好\n" + manual if manual else "",
                streamer_notes_prompt(room_id),
                "## 主播百科摘要\n" + summary_note if summary_note else "",
                prompt_reference(glossary_entries),
            )))
            analysis_settings = replace(self.settings)
            # A local task must stay offline even if retried after switching back to cloud.
            if task_payload.get("transcription_provider") in {"local", "moss"}:
                analysis_settings.transcription_provider = task_payload["transcription_provider"]
            if str(room_config.get("llm_model") or "").strip():
                analysis_settings.llm_model = str(room_config["llm_model"]).strip()
            if str(room_config.get("recap_template") or "").strip():
                analysis_settings.recap_template = str(room_config["recap_template"])
            self._task_update(task_id, progress=2, message="准备分析录播")
            if self._task_cancelled(task_id):
                raise TaskCancelled("分析任务已取消")
            self.emit("analysis", f"开始分析录播：{record['title']}", recording_id=recording_id)
            duration = float(record.get("duration") or self.ffmpeg.duration(path))
            def analysis_progress(message: str) -> None:
                if self._task_cancelled(task_id) or self.stop_event.is_set():
                    raise TaskCancelled("分析任务已取消")
                self.emit("analysis", message, recording_id=recording_id)

            self._task_update(task_id, progress=8, message=f"媒体时长 {format_seconds(duration)}")
            transcriber = Transcriber(analysis_settings, self.ffmpeg)
            metadata: dict[str, Any] = {}
            transcription_error = ""
            scratch_candidates: set[Path] = set()
            vad_map: dict[str, Any] = {}
            vad_timeline: list[dict[str, float]] = []
            try:
                reuse_transcript = bool(task_payload.get("reuse_transcript"))
                provider = analysis_settings.transcription_provider.strip().lower() or "dashscope"
                timeline_signature = asr_timeline_signature(path)
                suffixes = asr_intermediate_suffixes()
                # Cloud resume checks the upload's mtime. Preserve its source WAV
                # and timeline too, including when reusing a transcript locally.
                prefix = ""
                if provider in {"local", "moss"}:
                    if any(recording_sidecar(path, s).is_file() for s in suffixes
                           if s.endswith((".dashscope-task.json", ".chunks.json"))):
                        prefix = ".local"
                    suffixes = {prefix + s for s in (".asr.wav", ".asr.wav.timeline.json", ".vad.asr.wav")}
                asr_audio_path = recording_sidecar(path, prefix + ".asr.wav")
                if not analysis_settings.keep_asr_intermediates and (reuse_transcript or provider not in {"none", "关闭"}):
                    owned = (path.stem == "source" and path.parent.parent == analysis_settings.recordings_path
                             and layout(path.parent).get("id") == recording_id)
                    for suffix in suffixes:
                        candidate = recording_sidecar(path, suffix)
                        if candidate != path and (owned or not reuse_transcript and not os.path.lexists(candidate)):
                            scratch_candidates.add(candidate)
                if reuse_transcript:
                    saved = load_verified_transcript(path, recording_transcript_path(record))
                    segments = saved.get("segments") or []
                    if not segments:
                        raise RuntimeError("没有可复用的转写，请先重新识别语音")
                    metadata = dict(saved.get("asr_metadata") or {})
                    analysis_progress("复用已有转写，更新弹幕、回顾与选题…")
                elif provider in {"none", "关闭"}:
                    if asr_only:
                        raise ValueError("语音识别已关闭，原转写已保留。")
                    segments = []
                else:
                    if provider == "local":
                        from streamclip.asr.local import local_asr_installed
                        if not local_asr_installed():
                            raise RuntimeError("请先在“语音与 AI”中部署本地语音模型。")
                    if provider == "moss":
                        from streamclip.asr.moss_models import moss_asr_installed
                        if not moss_asr_installed():
                            raise RuntimeError("请先在“语音与 AI”中部署 MOSS 本地语音模型。")
                    if provider in {"dashscope", "aliyun", "阿里云", "云端"} and not transcriber.dashscope._api_key():
                        raise RuntimeError("未配置 DashScope API Key（请在设置中填写，或设置 DASHSCOPE_API_KEY）")
                    self.emit("analysis", "提取 16kHz 单声道 ASR 音频…", recording_id=recording_id)
                    self.ffmpeg.extract_audio(path, asr_audio_path)
                    asr_duration = duration
                    if bool(getattr(analysis_settings, "vad_enabled", False)):
                        try:
                            self.emit("analysis", "执行独立静音 VAD…", recording_id=recording_id)
                            vad_map = self.ffmpeg.detect_silence(asr_audio_path, duration)
                            vad_path = recording_sidecar(path, ".silence_map.json")
                            write_json_atomic(vad_path, vad_map)
                            if bool(getattr(analysis_settings, "vad_filter_asr", False)) and vad_map.get("speech_intervals"):
                                filtered_path = recording_sidecar(path, prefix + ".vad.asr.wav")
                                vad_timeline = self.ffmpeg.extract_intervals_audio(asr_audio_path, filtered_path, vad_map["speech_intervals"])
                                asr_audio_path = filtered_path
                                asr_duration = vad_timeline[-1]["trimmed_end"] if vad_timeline else duration
                        except Exception as exc:
                            vad_map = {"enabled": True, "error": _redact_secret(exc)}
                            self.emit("warning", f"VAD 失败，继续使用原始音频：{_redact_secret(exc)}", recording_id=recording_id)
                    segments = transcriber.transcribe(asr_audio_path, analysis_progress, asr_duration, vocabulary)
                    metadata = dict(transcriber.last_metadata)
                    if vad_timeline:
                        segments = remap_trimmed_segments(segments, vad_timeline, duration)
                if asr_timeline_signature(path) != timeline_signature:
                    raise RuntimeError("识别期间源录播发生变化，请重新识别语音")
                metadata["audio_timeline_signature"] = timeline_signature
            except Exception as exc:
                if isinstance(exc, TaskCancelled):
                    raise
                raise RuntimeError("语音识别失败，录播及已有字幕已保留，可重试：" + _redact_secret(exc, transcriber.dashscope._api_key())) from exc
            if self._task_cancelled(task_id):
                raise TaskCancelled("已取消识别，原字幕已保留")
            if asr_only and not any(str(seg.get("text") or "").strip() for seg in segments):
                raise RuntimeError("未识别到有效语音，原转写已保留。")
            for segment in segments:
                if float(segment.get("end", 0)) <= float(segment.get("start", 0)):
                    segment["end"] = duration
            self._task_update(task_id, progress=65, message=f"转写完成，共 {len(segments)} 段")
            danmaku_path = Path(str(record.get("danmaku_path") or recording_sidecar(path, ".danmaku.jsonl")))
            if not danmaku_path.is_absolute():
                danmaku_path = path.parent / danmaku_path
            danmaku_events = load_danmaku_sidecar(danmaku_path, duration, str(record.get("started_at") or ""))
            stats, _ = _danmaku_prompt_context(danmaku_events, duration)
            transcript_path = recording_sidecar(path, ".transcript.json")
            try:
                source_metadata = json.loads(str(record.get("metadata_json") or "{}"))
            except (TypeError, json.JSONDecodeError):
                source_metadata = {}
            if isinstance(source_metadata, dict):
                for key in ("source_name", "source_liver_uid", "source_stream_id", "live_started_at", "uploader_uid", "imported_at"):
                    if key in source_metadata:
                        metadata.setdefault(key, source_metadata[key])
            metadata.setdefault("provider", provider)
            metadata.setdefault("asr_audio_path", str(asr_audio_path) if asr_audio_path.exists() else "")
            if not reuse_transcript:
                metadata["vad_enabled"] = bool(getattr(analysis_settings, "vad_enabled", False))
                metadata["vad_filtered"] = bool(vad_timeline)
                metadata["vad_map_path"] = str(recording_sidecar(path, ".silence_map.json")) if vad_map else ""
            prompt_segments, correction_report = corrected_segments(segments, glossary_entries)
            metadata["glossary_channel_id"] = channel_id
            if not reuse_transcript:
                uses_hotwords = metadata["provider"] == "dashscope" and normalize_dashscope_model(analysis_settings.dashscope_model) == "fun-asr"
                metadata["glossary_hotword_count"] = len(vocabulary) if uses_hotwords else 0
            metadata["recap_corrected_segments"] = correction_report["changed_segments"]
            write_text_atomic(recording_sidecar(path, ".transcript.corrected.txt"), _transcript_text(prompt_segments))
            write_json_atomic(recording_sidecar(path, ".transcript.correction.json"), correction_report)
            if vad_map:
                metadata["vad"] = {key: value for key, value in vad_map.items() if key not in {"source", "generated_at"}}
            speakers = sorted({str(item.get("speaker_id")) for item in segments if item.get("speaker_id") not in (None, "")})
            languages = sorted({str(item.get("language") or "").strip() for item in segments if str(item.get("language") or "").strip()})
            speaker_stats = summarize_speakers(segments)
            audio_items = list(segments)
            stored_audio_types = metadata.get("audio_types")
            if isinstance(stored_audio_types, list):
                audio_items.extend(item for item in stored_audio_types if isinstance(item, dict))
            audio_labels = sorted({normalize_audio_type(item.get("audio_type")) for item in audio_items if normalize_audio_type(item.get("audio_type")) != "unknown"})
            metadata["speakers"] = speakers
            metadata["speaker_count_detected"] = len(speakers)
            metadata["speaker_stats"] = speaker_stats
            metadata["languages"] = languages
            metadata["segment_audio_types"] = audio_labels
            if reuse_transcript:
                transcript_path = recording_transcript_path(record)
            else:
                write_json_atomic(transcript_path, {
                    "segments": segments,
                    "provider": metadata.get("provider"),
                    "asr_metadata": metadata,
                    "audio_types": metadata.get("audio_types", []),
                    "danmaku_path": str(danmaku_path),
                    "danmaku_stats": {key: value for key, value in stats.items() if not str(key).startswith("_")},
                })
            srt_path = recording_sidecar(path, ".transcript.srt")
            write_text_atomic(srt_path, build_srt_from_segments(prompt_segments))
            if scratch_candidates:
                load_verified_transcript(path, transcript_path)
                for candidate in scratch_candidates:
                    try:
                        if candidate.is_file() and not candidate.is_symlink():
                            candidate.unlink()
                    except OSError as exc:
                        self.emit("warning", f"转写已保存，无法清理 {candidate.name}：{exc}", recording_id=recording_id)
            if asr_only:
                with self.db._connect() as conn:
                    conn.execute("UPDATE recordings SET transcript_path=?,error='' WHERE id=?",
                                 (str(transcript_path), recording_id))
                self.db.update_recording_metadata(recording_id, {**source_metadata, **metadata} if isinstance(source_metadata, dict) else metadata)
                message = "语音识别完成，已更新字幕，原总结和高光保留"
                if task_id and not self.db.complete_task_if_active(task_id, message, {"recording_id": recording_id}):
                    raise TaskCancelled("处理已停止，已生成的字幕保留")
                self.emit("analysis_done", message, recording_id=recording_id)
                return
            summary, highlights = analyze_transcript(
                prompt_segments,
                duration,
                analysis_settings,
                analysis_progress,
                danmaku_events,
                glossary_prompt,
                str(metadata.get("source_name") or room_config.get("name") or ""),
                checkpoint_path=recording_sidecar(path, ".analysis-checkpoint.json"),
                on_usage=partial(self.db.record_ai_usage, recording_id),
                editorial_profile=room_config.get("editorial_profile") or DEFAULT_EDITORIAL_PROFILE,
                on_piece_done=lambda done, total: self._task_update(task_id, progress=65 + 20 * done / total, message=f"AI 分段分析 {done}/{total}"),
            )
            if self._task_cancelled(task_id):
                raise TaskCancelled("分析已取消，保留原总结和高光")
            suggested_terms = extract_suggested_terms(summary)
            summary = correct_recap(summary, glossary_entries)
            for highlight in highlights:
                for field in ("title", "reason", "cover_text"):
                    if isinstance(highlight.get(field), str):
                        suggested_terms.extend(extract_suggested_terms(highlight[field]))
                        highlight[field] = correct_recap(highlight[field], glossary_entries)
                if isinstance(highlight.get("title_candidates"), list):
                    for title in highlight["title_candidates"]:
                        suggested_terms.extend(extract_suggested_terms(title))
                    highlight["title_candidates"] = [correct_recap(title, glossary_entries) for title in highlight["title_candidates"]]
            suggested_terms_path = recording_sidecar(path, ".suggested_terms.json")
            try:
                if suggested_terms:
                    write_json_atomic(suggested_terms_path, list(dict.fromkeys(suggested_terms)))
                else:
                    suggested_terms_path.unlink(missing_ok=True)
            except OSError as exc:
                self.emit("warning", f"术语建议文件更新失败：{exc}", recording_id=recording_id)
            package_record = dict(record)
            package_record["duration"] = duration
            package_record["summary"] = summary
            package_record["metadata_json"] = json.dumps(metadata, ensure_ascii=False)
            highlights = enrich_highlights_for_publish(
                highlights,
                package_record,
                segments,
                danmaku_events,
                analysis_settings,
                room_config,
            )
            package_path = recording_sidecar(path, ".publish.json")
            metadata["publish_package_path"] = str(package_path)
            package_record["metadata_json"] = json.dumps(metadata, ensure_ascii=False)
            metadata["highlight_selection"] = {
                "selected_count": len(highlights),
                "max_highlights": int(getattr(analysis_settings, "max_highlights", len(highlights))),
                "top_fraction": float(getattr(analysis_settings, "candidate_top_fraction", 0.35)),
                "random_fraction": float(getattr(analysis_settings, "candidate_random_fraction", 0.10)),
                "random_seed": int(getattr(analysis_settings, "candidate_random_seed", 0)),
            }
            package_record["metadata_json"] = json.dumps(metadata, ensure_ascii=False)
            self._task_update(task_id, progress=88, message=f"回顾完成，发现 {len(highlights)} 个高光候选")
            recap_path = recording_sidecar(path, ".recap.md")
            try:
                recap_title = correct_recap(str(record.get("title") or path.stem), glossary_entries)
                write_text_atomic(recap_path, build_markdown_recap(recap_title, duration, summary, highlights, segments, danmaku_events, metadata))
                self.db.set_recording_recap_path(recording_id, str(recap_path))
            except OSError as exc:
                self.emit("warning", f"Markdown 回顾保存失败，继续保留数据库总结：{exc}", recording_id=recording_id)
            try:
                package = build_publish_package(package_record, highlights, segments, danmaku_events, analysis_settings, room_config)
                write_json_atomic(package_path, package)
                metadata["publish_package_path"] = str(package_path)
                metadata["publish_candidate_count"] = len(package.get("candidates") or [])
                self.db.set_recording_publish_package_path(recording_id, str(package_path))
            except (OSError, ValueError, TypeError) as exc:
                self.emit("warning", f"发布包保存失败，继续保留回顾结果：{exc}", recording_id=recording_id)
            self.db.update_recording_analysis(recording_id, str(transcript_path), summary, highlights, transcription_error, str(danmaku_path))
            self.db.update_recording_metadata(recording_id, metadata)
            try:
                recording_sidecar(path, ".analysis-checkpoint.json").unlink(missing_ok=True)
            except OSError as exc:
                self.emit("warning", f"已完成分析的分段缓存清理失败：{exc}", recording_id=recording_id)
            result = {"recording_id": recording_id, "highlights": len(highlights), "publish_package": str(package_path) if package_path.exists() else ""}
            if task_id and not self.db.complete_task_if_active(task_id, "分析完成", result):
                raise TaskCancelled("已停止后续处理，已生成的总结保留")
            self.emit("analysis_done", f"总结完成：{len(highlights)} 个高光", recording_id=recording_id)
            if analysis_settings.auto_discover_terms and channel_id and segments and analysis_settings.llm_model.strip():
                self._start_glossary_job(channel_id, recording_id, "discover", analysis_settings)
            if run_pipeline or (bool(room_config.get("auto_slice", 1)) and bool(self.settings.auto_slice)):
                self._auto_slice(record, highlights, room_config, run_pipeline=run_pipeline)
        except TaskCancelled as exc:
            self._task_update(task_id, status="cancelled", error=str(exc), message=str(exc))
            self.emit("warning", str(exc), recording_id=recording_id)
        except Exception as exc:
            detail = f"自动分析失败：{exc}"
            previous = self.db.get_recording(recording_id) or {}
            try:
                previous_highlights = json.loads(previous.get("highlights_json") or "[]")
            except (TypeError, json.JSONDecodeError):
                previous_highlights = []
            saved_transcript = recording_transcript_path(previous)
            self.db.update_recording_analysis(recording_id, str(saved_transcript) if saved_transcript.is_file() else str(previous.get("transcript_path") or ""), str(previous.get("summary") or ""), previous_highlights if isinstance(previous_highlights, list) else [], detail, str(previous.get("danmaku_path") or ""))
            self._task_update(task_id, status="error", error=detail, message="分析失败")
            self.emit("error", detail, recording_id=recording_id)

    def _auto_slice(self, record: dict[str, Any], highlights: list[dict[str, Any]], room_config: dict[str, Any] | None = None, run_pipeline: bool = False) -> None:
        highlights = [item for item in highlights if item.get("source") != "heuristic"]
        if not highlights:
            self.emit("warning", "没有经过事件编辑的可用高光，跳过自动切片", recording_id=record["id"])
            return
        # The stored list is chronological for review; automatic production
        # consumes the fused ranking so the strongest moments are rendered first.
        item_limit = self.settings.max_auto_clips if self.settings.max_auto_clips > 0 else len(highlights)
        items = select_publish_candidates(
            highlights,
            item_limit,
            getattr(self.settings, "candidate_top_fraction", 0.35),
            getattr(self.settings, "candidate_random_fraction", 0.10),
            getattr(self.settings, "candidate_random_seed", 0),
        )
        self.emit("info", f"开始生成 {len(items)} 个切片…", recording_id=record["id"])
        render_signature, _ = self._clip_render_context(record)
        for index, highlight in enumerate(items, 1):
            try:
                start = float(highlight.get("render_start", highlight["start"]))
                end = float(highlight.get("render_end", highlight["end"]))
                title_values = highlight.get("title_candidates")
                title = str((title_values[0] if isinstance(title_values, list) and title_values else highlight.get("title")) or f"高光 {index}")
                payload = {"recording_id": int(record["id"]), "start": start, "end": end, "title": title, "auto": True, "render_signature": render_signature, "candidate": highlight}
                unique = f"{int(record['id'])}:{start:.3f}:{end:.3f}:{title}:{render_signature}"
                unique += ":" + clip_cover_signature(highlight)
                task_id, is_new = self._queue_clip_task(unique, payload)
                if is_new:
                    self._schedule_task(task_id, lambda p=payload, tid=task_id: self._create_clip_task(p, tid))
                elif run_pipeline or self.settings.auto_slice:
                    task = self.db.get_task(task_id) or {}
                    if task.get("status") == "complete":
                        clip_id = json.loads(task.get("result_json") or "{}").get("clip_id")
                        if clip_id:
                            self.enqueue_upload(int(clip_id), start=True, auto=True)
            except Exception as exc:
                self.emit("warning", f"自动切片 {index}/{len(items)} 失败：{exc}", recording_id=record["id"])

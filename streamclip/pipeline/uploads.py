"""Submission scheduling and receipt tracking."""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from streamclip.bilibili.danmaku import load_danmaku_sidecar
from streamclip.bilibili.uploader import BilibiliUploader, SubmissionRejected, normalize_publish_visibility
from streamclip.config import PUBLISH_VISIBILITIES
from streamclip.llm.editorial import (
    _normalize_tag_list, build_publish_description, review_flags_for_candidate, visual_review_warning,
)
from streamclip.llm.prompts import DEFAULT_EDITORIAL_PROFILE, EDITORIAL_PROFILES, PUBLISH_PACKAGE_VERSION
from streamclip.media.subtitles import load_transcript_segments, recording_transcript_path
from typing import Any
from streamclip.common import (
    CLIP_REVIEW_STATES, HARD_REVIEW_FLAGS, REVIEW_FLAG_LABELS, TaskCancelled, _redact_secret, now_text,
    validate_cover,
)


def _check_review(status, flags, *, auto=False):
    if status == "rejected":
        raise RuntimeError("切片已标记为拒绝投稿")
    # An explicit refusal is different from a possible risk detected by keywords.
    prohibited = {"do_not_publish", "copyright_restricted", "editorial_required"} if auto else HARD_REVIEW_FLAGS
    blocked = [REVIEW_FLAG_LABELS.get(flag, flag) for flag in flags if flag in prohibited]
    if blocked:
        raise RuntimeError("切片包含风险标记，不能投稿：" + "、".join(blocked))
    if auto and (flags or status == "manual_review"):
        reasons = "、".join(REVIEW_FLAG_LABELS.get(flag, flag) for flag in flags)
        return "仅限私密投稿，" + (reasons or "内容存在复核提示")
    return ""


def _receipt_only(upload, metadata):
    return bool(upload["bvid"] or "submission" in metadata or upload["status"] in {
        "success", "processing", "submitting", "uncertain", "rejected", "visibility_mismatch",
    })


def _check_upload_fields(upload, metadata, status, flags, clip):
    candidate = dict(clip, title=upload["title"], reason=f"{upload['description']} {upload['tags']}")
    candidate.setdefault("render_start", upload["start_time"])
    candidate.setdefault("render_end", upload["end_time"])
    computed = review_flags_for_candidate(candidate, [], [], {"source_id": "upload-fields"})
    # Only the editable fields are being rechecked here. Preserve the original evidence checks.
    flags = flags + [f for f in computed if f not in {"fact_evidence_missing", "source_missing"}]
    if isinstance(metadata.get("review_flags"), list):
        flags.extend(str(flag) for flag in metadata["review_flags"])
    automatic = bool(metadata.get("auto") or upload.get("task_auto"))
    risk = _check_review("rejected" if metadata.get("clip_review_status") == "rejected" else status,
                         dict.fromkeys(flags), auto=automatic)
    return visual_review_warning(clip) or str(metadata.get("review_warning") or "") or risk


def _upload_digest(upload, account_id, visibility):
    # Bind confirmation to the saved fields and the two files without reading a large MP4 twice.
    fields = [upload[key] for key in ("id", "title", "description", "tags", "tid")]
    video = Path(upload["clip_path"])
    for path in (video, Path(upload.get("thumbnail_path") or video.with_suffix(".jpg"))):
        stat = path.stat()
        fields.extend((str(path), stat.st_size, stat.st_mtime_ns))
    return hashlib.sha256(json.dumps([account_id, visibility, fields]).encode()).hexdigest()


class UploadJobs:
    def _schedule_upload(self, upload_id: int, task_id: int) -> None:
        interval = max(0, int(self.settings.publish_interval_seconds))
        upload = self.db.get_upload(upload_id) or {}
        if not interval or upload.get("bvid") or upload.get("status") in {
            "success", "processing", "submitting", "uncertain", "rejected", "visibility_mismatch",
        }:
            self._schedule_task(task_id, lambda: self._upload_worker(upload_id, task_id))
            return
        with self._publish_slots:
            task = self.db.get_task(task_id) or {}
            if self.stop_event.is_set() or self._update_pending or task_id in self._pending_uploads or task.get("status") not in {"queued", "retry"}:
                return
            try:
                previous = float(json.loads(task.get("result_json") or "{}").get("not_before", 0))
            except (AttributeError, TypeError, ValueError):
                previous = 0
            now = time.time()
            due = max(now, self._publish_next_slot, previous if math.isfinite(previous) else 0)
            self.db.update_task(task_id, result={"not_before": due},
                                message="等待投稿时段 " + datetime.fromtimestamp(due).strftime("%m-%d %H:%M:%S"))
            self._publish_next_slot = due + interval
            self._pending_uploads[task_id] = (due, upload_id)
            if not self._publish_dispatcher or not self._publish_dispatcher.is_alive():
                self._publish_dispatcher = threading.Thread(target=self._dispatch_uploads, name="publish-slots", daemon=True)
                self._publish_dispatcher.start()
            self._publish_slots.notify()

    def _dispatch_uploads(self) -> None:
        # One sleeper for all future slots. Re-space overdue jobs after system sleep.
        next_dispatch = 0.0
        with self._publish_slots:
            while self._pending_uploads and not self.stop_event.is_set():
                task_id = min(self._pending_uploads, key=self._pending_uploads.get)
                due, upload_id = self._pending_uploads[task_id]
                delay = max(due, next_dispatch) - time.time()
                if delay > 0:
                    self._publish_slots.wait(min(delay, 60))
                    continue
                del self._pending_uploads[task_id]
                self._schedule_task(task_id, lambda uid=upload_id, tid=task_id: self._upload_worker(uid, tid))
                next_dispatch = time.time() + max(0, self.settings.publish_interval_seconds)
            self._publish_dispatcher = None

    def _upload_visibility(self, upload, metadata, warning):
        if warning:
            return "self"
        if metadata.get("auto") or upload.get("task_auto"):
            # A private queue entry or a legacy task cannot be promoted on retry.
            if not metadata.get("auto") or self.settings.publish_visibility != "public":
                return "self"
            return normalize_publish_visibility(metadata.get("visibility"))
        return normalize_publish_visibility(metadata.get("visibility"), self.settings.publish_visibility)

    def upload_preview(self, upload_id: int) -> dict[str, Any]:
        upload = self.db.get_upload(upload_id)
        if not upload:
            raise ValueError("投稿记录不存在")
        return self._preview_fields(upload)

    def _preview_fields(self, upload):
        if upload["archived"]:
            raise ValueError("稿件已移出投稿队列。")
        metadata = json.loads(upload["metadata_json"] or "{}")
        if not isinstance(metadata, dict):
            raise ValueError("投稿元数据损坏，请检查稿件记录。")
        status, flags, clip = self.db.clip_review(upload["clip_id"])
        warning = visual_review_warning(clip) or str(metadata.get("review_warning") or "")
        receipt = _receipt_only(upload, metadata)
        active = upload["task_status"] in {"queued", "retry", "running"}
        # Never reuse an earlier public choice when the user has switched to private.
        if not receipt and not active and not (metadata.get("auto") or upload.get("task_auto")):
            metadata["visibility"] = self.settings.publish_visibility
        visibility = self._upload_visibility(upload, metadata, warning)
        if receipt:
            visibility = normalize_publish_visibility((metadata.get("submission") or {}).get("visibility") or metadata.get("visibility"))
        account_id = upload["account_id"] or self.settings.publish_account_id
        account = next((a for a in self.db.account_summaries() if a["id"] == account_id), {})
        cover = Path(upload["thumbnail_path"] or Path(upload["clip_path"]).with_suffix(".jpg"))
        blocked = ""
        proof = ""
        if upload["status"] == "success":
            blocked = "平台已确认该稿件，无需重复提交。"
        elif active:
            blocked = "稿件已排队或正在处理。"
        elif not account.get("enabled") or account.get("role") not in {"publish", "both"}:
            blocked = "请在账号页登录并选择可用的投稿账号。"
        elif receipt:
            proof = f"receipt:{upload['id']}:{account_id}"
        elif upload["clip_deleted"] or upload["clip_status"] != "complete" or clip.get("source") == "song":
            blocked = "该切片不可投稿。"
        else:
            try:
                warning = _check_upload_fields(upload, metadata, status, flags, clip)
                visibility = self._upload_visibility(upload, metadata, warning)
                proof = _upload_digest(upload, account_id, visibility)
            except OSError:
                blocked = "视频或封面缺失，请检查切片文件。"
            except RuntimeError as exc:
                blocked = str(exc)
        fields = BilibiliUploader.submission_fields(upload["title"], upload["description"], upload["tags"], upload["tid"], visibility)
        return dict(fields, id=upload["id"], cover=str(cover), accountId=account_id, receiptOnly=receipt,
                    account=account.get("name") or (f"账号 #{account_id}（已移除）" if account_id else "未选择"),
                    visibility=PUBLISH_VISIBILITIES[visibility], warning=warning, blocked=blocked, confirmation=proof)

    def confirm_upload(self, upload_id: int, confirmation: str) -> None:
        upload = self.db.get_upload(upload_id)
        if not upload:
            raise ValueError("投稿记录不存在")
        preview = self._preview_fields(upload)
        if preview["blocked"]:
            raise ValueError(preview["blocked"])
        if not confirmation or confirmation != preview["confirmation"]:
            raise ValueError("稿件、文件、账号或可见性已变化，请重新核对后提交。")
        metadata = json.loads(upload["metadata_json"])
        if not preview["receiptOnly"]:
            metadata.update(visibility="self" if preview["is_only_self"] else "public", confirmation=confirmation,
                            review_warning=preview["warning"])
        self.db.bind_upload(upload, preview["accountId"], metadata)
        self._queue_upload_task(upload_id, bool(metadata.get("auto") or upload["task_auto"]))

    def enqueue_upload(
        self,
        clip_id: int,
        title: str | None = None,
        description: str | None = None,
        tags: str | None = None,
        tid: int | None = None,
        start: bool = True,
        account_id: int | None = None,
        auto: bool = False,
        force: bool = False,
    ) -> int:
        clip = self.db.get_clip(clip_id)
        if not clip or clip.get("deleted"):
            raise RuntimeError("切片不存在")
        if str(clip.get("status") or "") != "complete" or not Path(str(clip.get("path") or "")).is_file():
            raise RuntimeError("只有已完成且文件存在的切片才能投稿")
        review_status, review_flags, clip_metadata = self.db.clip_review(int(clip_id))
        if clip_metadata.get("source") == "song":
            raise RuntimeError("歌切仅生成本地文件，不支持直接投稿。")
        validate_cover(Path(str(clip.get("thumbnail_path") or Path(clip["path"]).with_suffix(".jpg"))))
        _check_review(review_status, review_flags, auto=auto)
        package_metadata = self._load_publish_candidate_for_clip(clip)
        if clip_metadata.get("editor_key"):
            # Preserve the original risk flags without replacing a human edit with AI copy.
            package_metadata = {key: package_metadata[key] for key in ("review_flags", "review_status") if key in package_metadata}
        if package_metadata:
            rendered_review = clip_metadata.get("visual_review")
            clip_metadata = {**clip_metadata, **package_metadata}
            if isinstance(rendered_review, dict):
                clip_metadata["visual_review"] = rendered_review
            package_flags = package_metadata.get("review_flags")
            if isinstance(package_flags, list):
                review_flags = list(dict.fromkeys(review_flags + [str(value) for value in package_flags]))
            package_status = str(package_metadata.get("review_status") or "").strip().lower()
            if (review_status != "approved" or package_status == "rejected") and package_status in CLIP_REVIEW_STATES:
                review_status = package_status
        warning = visual_review_warning(clip_metadata)
        recording_for_review = self.db.get_recording(int(clip.get("recording_id") or 0)) or {}
        transcript_for_review = recording_transcript_path(recording_for_review)
        review_segments = load_transcript_segments(transcript_for_review)
        review_duration = float(recording_for_review.get("duration") or 0.0)
        review_danmaku_file = Path(str(recording_for_review.get("danmaku_path") or "")) if recording_for_review.get("danmaku_path") else None
        if review_danmaku_file is not None and not review_danmaku_file.is_absolute():
            review_danmaku_file = Path(str(recording_for_review.get("path") or "")).parent / review_danmaku_file
        review_danmaku = load_danmaku_sidecar(review_danmaku_file, review_duration, str(recording_for_review.get("started_at") or "")) if review_danmaku_file else []
        review_candidate = dict(clip_metadata)
        review_candidate.setdefault("render_start", float(clip.get("start_time") or 0.0))
        review_candidate.setdefault("render_end", float(clip.get("end_time") or 0.0))
        computed_flags = review_flags_for_candidate(review_candidate, review_segments, review_danmaku, recording_for_review)
        review_flags = list(dict.fromkeys(review_flags + computed_flags))
        risk = _check_review(review_status, review_flags, auto=auto)
        warning = warning or risk
        selected_account = int(account_id if account_id is not None else getattr(self.settings, "publish_account_id", 0) or 0)
        package_title = ""
        package_titles = clip_metadata.get("title_candidates") if isinstance(clip_metadata, dict) else None
        if isinstance(package_titles, list) and package_titles:
            package_title = str(package_titles[0] or "").strip()
        selected_title = title if title is not None else (package_title or str(clip["title"]))
        source_room = self.db.get_room(str(recording_for_review.get("room_id") or "")) or {}
        try:
            record_metadata = json.loads(str(recording_for_review.get("metadata_json") or "{}"))
        except (TypeError, json.JSONDecodeError):
            record_metadata = {}
        if not isinstance(record_metadata, dict):
            record_metadata = {}
        source_name = str(record_metadata.get("source_name") or recording_for_review.get("source_name") or source_room.get("name") or recording_for_review.get("room_id") or "未知主播")
        package_description = str(clip_metadata.get("description") or "") if isinstance(clip_metadata, dict) else ""
        selected_description = description if description is not None else (package_description or build_publish_description(
            recording_for_review, float(clip["start_time"]), float(clip["end_time"]), source_name,
            str(clip_metadata.get("selection_reason") or clip_metadata.get("reason") or ""),
            str(recording_for_review.get("summary") or selected_title),
        ))
        package_tags = clip_metadata.get("tags") if isinstance(clip_metadata, dict) else None
        profile = EDITORIAL_PROFILES[source_room.get("editorial_profile") or DEFAULT_EDITORIAL_PROFILE]
        selected_tags = tags if tags is not None else ",".join(_normalize_tag_list(package_tags) or _normalize_tag_list(profile["tags"], source_name))
        package_tid = clip_metadata.get("category_suggestion") if isinstance(clip_metadata, dict) else None
        selected_tid = int(tid if tid is not None else (package_tid or profile["category"]))
        upload_metadata = {
            "clip_review_status": review_status,
            "review_flags": review_flags,
            "auto": bool(auto),
            "visibility": "self" if warning else normalize_publish_visibility(getattr(self.settings, "publish_visibility", "self")),
            "review_warning": warning,
            "package_version": PUBLISH_PACKAGE_VERSION,
        }
        upload_id = self.db.create_upload(clip_id, str(selected_title), str(selected_description), str(selected_tags),
                                          selected_tid, selected_account, metadata=upload_metadata,
                                          reuse_unbound=account_id is None, reopen=not auto)
        if auto:
            row = self.db.get_upload(upload_id)
            if not row or row["archived"]:
                return upload_id
            # An automation pass must not activate a user's draft or a cancelled task.
            if (start and not row["task_id"] and row["status"] == "pending" and row["account_id"]
                    and json.loads(row["metadata_json"]).get("auto")):
                self._queue_upload_task(upload_id, True)
        self.emit("warning" if warning else "upload", f"已加入投稿队列：{clip['title']}" + ("；" + warning if warning else ""), upload_id=upload_id)
        return upload_id

    def _upload_worker(self, upload_id: int, task_id: int | None = None) -> None:
        if task_id and not self.db.claim_task(int(task_id)):
            return
        upload = self.db.get_upload(upload_id)
        if not upload or upload["archived"]:
            self._task_update(task_id, status="error", error="投稿记录不存在或已移除")
            return
        try:
            persisted_metadata = json.loads(upload.get("metadata_json") or "{}")
            if not isinstance(persisted_metadata, dict):
                raise ValueError("metadata")
        except (ValueError, TypeError):
            message = "投稿元数据损坏，已停止处理，请检查原稿件记录"
            self.db.update_upload(upload_id, "error", message, bvid=str(upload.get("bvid") or ""))
            self._task_update(task_id, status="error", error=message, message=message)
            return
        if str(upload["status"]) == "success":
            warning = str(persisted_metadata.get("review_warning") or "")
            self._task_update(task_id, status="complete", progress=100, message="投稿已完成" + ("；" + warning if warning else ""))
            return
        if _receipt_only(upload, persisted_metadata):
            if upload["status"] == "uploading":
                self.db.update_upload(upload_id, "uncertain", bvid=upload["bvid"])
            self._refresh_upload_receipt(upload_id, task_id)
            return
        attempt = self.db.increment_upload_attempt(upload_id)
        self.db.update_upload(upload_id, "uploading", attempts=attempt)
        account_cookie = ""
        try:
            if self._task_cancelled(task_id):
                raise TaskCancelled("投稿任务已取消")
            review_status, review_flags, review_metadata = self.db.clip_review(int(upload.get("clip_id") or 0))
            upload_metadata = persisted_metadata
            warning = _check_upload_fields(upload, upload_metadata, review_status, review_flags, review_metadata)
            clip_path = Path(upload["clip_path"])
            visibility = self._upload_visibility(upload, upload_metadata, warning)
            automatic = bool(upload_metadata.get("auto") or upload.get("task_auto"))
            if automatic or warning:
                upload_metadata.update(visibility=visibility, auto=automatic, review_warning=warning)
                self.db.set_upload_metadata(upload_id, upload_metadata)
                mode = "正在私密投稿" if visibility == "self" else "正在公开投稿"
                self._task_update(task_id, message=mode + ("；" + warning if warning else ""))
            account_id = int(upload["account_id"])
            if not account_id:
                raise RuntimeError("投稿账号未绑定，请重新登录或选择账号，并在投稿队列核对。")
            account_cookie = self._cookie_for("publish", account_id)
            if upload["clip_deleted"] or upload["clip_status"] != "complete" or review_metadata.get("source") == "song":
                raise RuntimeError("该切片不可投稿。")
            if not automatic and (not upload_metadata.get("confirmation")
                                  or upload_metadata["confirmation"] != _upload_digest(upload, account_id, visibility)):
                raise RuntimeError("手动稿件尚未确认或已更改，请在投稿队列核对后提交。")
            def save_multipart(blob: str) -> None:
                if blob:
                    upload_metadata["multipart"] = blob
                else:
                    upload_metadata.pop("multipart", None)
                self.db.set_upload_metadata(upload_id, upload_metadata)
            def upload_progress(message: str) -> None:
                if self._task_cancelled(task_id) or self.stop_event.is_set():
                    raise TaskCancelled("投稿已取消，已保存完成的视频分片")
                self.emit("upload", message, upload_id=upload_id)
            uploader = BilibiliUploader(lambda: account_cookie, multipart=upload_metadata.get("multipart", ""),
                                        save_multipart=save_multipart, account_id=account_id,
                                        backoff=self._bili_backoff,
                                        on_part_progress=lambda percent: self._task_update(task_id, progress=.95 * percent, message=f"视频已上传 {percent}%"))
            def before_submit(checkpoint: dict[str, Any]) -> None:
                if self._task_cancelled(task_id) or self.stop_event.is_set():
                    raise TaskCancelled("投稿已取消，尚未提交稿件")
                current_status, current_flags, current_clip = self.db.clip_review(upload["clip_id"])
                latest_warning = _check_upload_fields(upload, upload_metadata, current_status, current_flags, current_clip)
                if visibility == "public" and self._upload_visibility(upload, upload_metadata, latest_warning) == "self":
                    if not automatic:
                        raise RuntimeError("画面复核结果已变化，请重新核对私密投稿。")
                    checkpoint["visibility"] = "self"
                    upload_metadata.update(visibility="self", review_warning=latest_warning)
                    self._task_update(task_id, message=latest_warning or "已按最新设置改为私密投稿")
                if not automatic and upload_metadata["confirmation"] != _upload_digest(upload, account_id, visibility):
                    raise RuntimeError("切片或封面已变化，请重新核对后提交。")
                upload_metadata.pop("multipart", None)
                upload_metadata["submission"] = checkpoint
                self.db.save_upload_checkpoint(upload_id, upload_metadata)
            bvid = uploader.upload(
                clip_path,
                str(upload["title"]),
                str(upload["description"]),
                str(upload["tags"]),
                int(upload["tid"]),
                Path(upload["thumbnail_path"] or clip_path.with_suffix(".jpg")),
                upload_progress,
                visibility,
                before_submit,
            )
            self.db.update_upload(upload_id, "processing", bvid=bvid, attempts=attempt)
            self._refresh_upload_receipt(upload_id, task_id)
        except TaskCancelled as exc:
            self.db.update_upload(upload_id, "pending", str(exc), attempts=attempt)
            self._task_update(task_id, status="cancelled", error=str(exc), message=str(exc))
        except Exception as exc:
            detail = _redact_secret(exc, account_cookie)
            latest = self.db.get_upload(upload_id) or {}
            metadata = json.loads(latest.get("metadata_json") or "{}")
            uncertain = bool(metadata.get("submission")) and not isinstance(exc, SubmissionRejected)
            if isinstance(exc, SubmissionRejected):
                metadata.pop("submission", None)
                self.db.set_upload_metadata(upload_id, metadata)
            self.db.update_upload(upload_id, "uncertain" if uncertain else "error", detail, bvid=str(latest.get("bvid") or ""), attempts=attempt)
            self._task_update(task_id, status="waiting" if uncertain else "error", error=detail, message="提交结果待核对，不会重复提交" if uncertain else "投稿失败")
            self.emit("error", f"投稿失败：{detail}", upload_id=upload_id)

    def _refresh_upload_receipt(self, upload_id: int, task_id: int | None = None) -> None:
        upload = self.db.get_upload(upload_id)
        if not upload:
            return
        cookie = ""
        try:
            metadata = json.loads(upload.get("metadata_json") or "{}")
            checkpoint = metadata.get("submission") or {}
            if not upload["account_id"]:
                self._task_update(task_id, status="waiting", message="请选择投稿账号并在投稿队列确认核对回执。")
                return
            cookie = self._cookie_for("publish", upload["account_id"])
            uploader = BilibiliUploader(lambda: cookie, account_id=upload["account_id"],
                                        backoff=self._bili_backoff)
            archive = uploader.find_receipt(str(upload.get("bvid") or ""), int(checkpoint.get("cid") or 0))
            if archive is None:
                self._task_update(task_id, status="waiting", progress=95, message="等待平台稿件记录，稍后自动核对；不会重复提交")
                return
            bvid = str(archive.get("bvid") or upload.get("bvid") or "")
            state = int(archive["state"])
            metadata["receipt"] = {"bvid": bvid, "aid": archive.get("aid"), "state": state, "state_desc": str(archive.get("state_desc") or ""), "checked_at": now_text(), "is_only_self": archive.get("is_only_self")}
            self.db.set_upload_metadata(upload_id, metadata)
            description = str(archive.get("state_desc") or "")
            if (state in {-2, -4} and not re.search(r"审核中|转码|处理中", description)) or re.search(r"审核未通过|审核不通过|退回|打回|已下架|已删除", description):
                message = str(archive.get("state_desc") or "平台未通过审核或稿件已下架")
                self.db.update_upload(upload_id, "rejected", message, bvid=bvid)
                self._task_update(task_id, status="error", message=message, error=message)
                return
            # Verified against creator-center on 2026-09-09: -50 is owner-only;
            # -40 is scheduled and must not be mistaken for a finished private post.
            if state not in {0, -50} or int(archive.get("ArcXcodeState", 2)) != 2:
                self.db.update_upload(upload_id, "processing", bvid=bvid)
                self._task_update(task_id, status="waiting", progress=95, message=str(archive.get("state_desc") or "平台正在转码或审核"))
                return
            actual_private = state == -50 or int(archive.get("is_only_self") or 0) == 1
            # Compare against the actual submission, even if settings changed while awaiting a receipt.
            expected_private = normalize_publish_visibility(checkpoint.get("visibility") or metadata.get("visibility")) == "self"
            if actual_private != expected_private:
                message = "平台可见性与投稿设置不一致，请到创作中心检查"
                self.db.update_upload(upload_id, "visibility_mismatch", message, bvid=bvid)
                self._task_update(task_id, status="error", error=message, message=message)
                return
            self.db.update_upload(upload_id, "success", bvid=bvid)
            _, flags, clip_metadata = self.db.clip_review(int(upload["clip_id"]))
            clip_metadata["state_history"] = list(dict.fromkeys([*clip_metadata.get("state_history", []), "published"]))
            self.db.set_clip_review(int(upload["clip_id"]), "published", flags, clip_metadata)
            try:
                self._update_publish_package_candidate(int(upload["recording_id"]), float(upload["start_time"]), float(upload["end_time"]), str(upload.get("clip_title") or upload["title"]), "published", int(upload["clip_id"]), str(clip_metadata.get("cover_path") or ""))
            except (OSError, ValueError, TypeError) as exc:
                self.emit("warning", f"平台已确认投稿，本地发布包更新失败：{exc}", upload_id=upload_id)
            message = "平台已确认：私密稿件" if actual_private else "平台已确认：公开发布"
            if metadata.get("review_warning"):
                message += "；" + str(metadata["review_warning"])
            self._task_update(task_id, status="complete", progress=100, message=message, error="", result={"upload_id": upload_id, "bvid": bvid})
            self.emit("upload_done", message + "（" + bvid + "）", upload_id=upload_id)
        except Exception as exc:
            detail = _redact_secret(exc, cookie)
            self._task_update(task_id, status="waiting", progress=95, message="平台状态查询失败，稍后自动核对", error=detail)

    def retry_upload(self, upload_id: int) -> None:
        upload = self.db.get_upload(upload_id)
        if not upload or upload["archived"]:
            raise ValueError("投稿记录不存在或已移除")
        metadata = json.loads(upload["metadata_json"])
        if not isinstance(metadata, dict):
            raise ValueError("投稿元数据损坏，请检查稿件记录。")
        automatic = bool(metadata.get("auto") or upload["task_auto"])
        if not _receipt_only(upload, metadata) and (not automatic or not upload["account_id"] or not upload["task_id"]):
            raise ValueError("请在投稿队列核对账号、可见性和稿件后确认提交。")
        self._queue_upload_task(upload_id, automatic)

    def _queue_upload_task(self, upload_id: int, automatic: bool) -> None:
        task_id, created = self.db.create_task("upload", f"upload:{upload_id}", {"upload_id": upload_id, "auto": automatic}, force=True)
        if not created:
            return
        self.db.set_upload_task(upload_id, task_id)
        self._schedule_upload(upload_id, task_id)

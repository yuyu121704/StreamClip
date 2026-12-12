"""Qt Quick 创作工作台；复用业务服务，界面线程不执行业务 I/O。"""

import base64
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from pathlib import Path
from dataclasses import replace
from datetime import datetime

from PySide6.QtCore import QLockFile, QCoreApplication, QAbstractListModel, QModelIndex, QObject, Property, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QFontDatabase, QGuiApplication, QIcon, QSurfaceFormat
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickWindow, QSGRendererInterface
from PySide6.QtQuickControls2 import QQuickStyle

import app as core
import app_updates
import quick_diagnostics as diagnostics
from hikami_glossary import glossary_targets, knowledge_note, knowledge_parts
from media_library import LibraryPage, MediaCatalog
from quick_forms import ROOM_FIELDS, SETTINGS_FIELDS, UPLOAD_FIELDS, settings_values, validated_settings
from quick_theme import UiTheme, motion_enabled
from streamclip.asr.local import deploy_local_asr, local_asr_installed
from streamclip.states import SONG_TASK_KINDS
from streamclip.asr.moss_models import deploy_moss_asr, moss_asr_installed
import contextlib


def tr_ui(source):
    return QCoreApplication.translate("StreamClip", source)


def image_data(raw):
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii") if raw else ""


def local_url(path):
    return QUrl.fromLocalFile(str(Path(path).resolve())).toString() if path else ""


def upload_row(upload):
    try:
        metadata = json.loads(upload.get("metadata_json") or "{}")
    except (TypeError, ValueError):
        metadata = {}
    state = core.STATUS_LABELS.get(upload["status"], upload["status"])
    unsubmitted = not upload.get("bvid") and isinstance(metadata, dict) and "submission" not in metadata
    draft = upload["status"] in {"pending", "error", "cancelled"} and unsubmitted
    active = upload.get("task_status") in {"queued", "retry", "running"}
    idle = not active and upload.get("task_status") != "waiting"
    editable = draft and idle and not upload.get("clip_deleted")
    removable = idle and (draft or upload["status"] in {"success", "rejected", "visibility_mismatch"})
    cancellable = active and (draft or upload["status"] == "uploading" and unsubmitted)
    if upload.get("clip_deleted") and upload["status"] in {"pending", "error"}:
        state = "切片已删除"
    elif editable and upload["status"] == "pending":
        state = "草稿 · 待确认"
    elif upload.get("not_before") and upload["status"] in {"pending", "error"}:
        with contextlib.suppress(OverflowError, OSError, ValueError, TypeError):
            state = "排期中 " + core.datetime.fromtimestamp(float(upload["not_before"])).strftime("%H:%M")
    elif upload.get("task_status") in {"queued", "retry"} and upload["status"] in {"pending", "error"}:
        state = "排队中"
    return dict(upload, state=state, editable=editable, removable=removable, cancellable=cancellable,
                review_warning=str(metadata.get("review_warning") or "") if isinstance(metadata, dict) else "")


class Rows(QAbstractListModel):
    """按 ID 合并倒序列表；只通知新增、移除和真正变化的行。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []

    def roleNames(self):
        return {Qt.UserRole: b"rowData"}

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and 0 <= index.row() < len(self.rows) and role == Qt.UserRole:
            return self.rows[index.row()]
        return None

    @Slot(int, result=int)
    def indexOfId(self, row_id):
        return next((index for index, row in enumerate(self.rows) if row["id"] == row_id), -1)

    def sync(self, rows):
        ids = [row["id"] for row in rows]
        if len(ids) != len(set(ids)) or ids != sorted(ids, reverse=True):
            raise ValueError(tr_ui("列表必须按唯一 ID 倒序排列"))
        wanted = set(ids)
        for i in range(len(self.rows) - 1, -1, -1):
            if self.rows[i]["id"] not in wanted:
                self.beginRemoveRows(QModelIndex(), i, i)
                self.rows.pop(i)
                self.endRemoveRows()
        for i, row in enumerate(rows):
            if i == len(self.rows) or self.rows[i]["id"] != row["id"]:
                self.beginInsertRows(QModelIndex(), i, i)
                self.rows.insert(i, row)
                self.endInsertRows()
            elif self.rows[i] != row:
                self.rows[i] = row
                self.dataChanged.emit(self.index(i), self.index(i), [Qt.UserRole])


def media_origin(record, rooms):
    try:
        metadata = json.loads(record.get("recording_metadata_json", record.get("metadata_json")) or "{}")
    except (TypeError, ValueError):
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    room_id = str(record.get("room_id") or "")
    room = rooms.get(room_id, {}) if room_id.isdecimal() and int(room_id) > 0 else {}
    uid = str(metadata.get("source_liver_uid") or room.get("uid") or "").strip()
    if uid and not (room_id.isdecimal() and int(room_id) > 0):
        room_id, room = next(((key, r) for key, r in rooms.items() if str(r.get("uid") or "") == uid), (room_id, room))
    name = str(room.get("name") or metadata.get("source_name") or "").strip()
    # 房间号是新旧录播共有的身份，不能因后来补齐 UID 就拆成两个主播。
    if room_id.isdecimal() and int(room_id) > 0:
        key = "room:" + room_id
        name = name if name and name != room_id else "房间 " + room_id
    elif uid:
        key, name = "uid:" + uid, name or "主播 UID " + uid
    elif metadata.get("source_name"):
        name = str(metadata["source_name"]).strip()
        key = "name:" + name
    else:
        key, name = "unknown", "未标注主播"
    # 日期沿用录播列表的开始时间；导入媒体没有原始直播时间时就是导入日期。
    try:
        day = datetime.fromisoformat(str(record.get("started_at") or "")).date().isoformat()
    except ValueError:
        day = "日期未知"
    return {"streamerKey": key, "streamerName": name, "date": day}


class MediaRows(Rows):
    """小库即时筛选，大库由工作线程按筛选条件向 SQLite 取页。"""

    filtersChanged = Signal()
    visibleChanged = Signal()
    pageRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._all_rows = []
        self._streamer = self._date = ""
        self.page_request = ("", "", MediaCatalog.PAGE_SIZE)
        self._filters = {}
        self.sync([])

    @Property("QVariantMap", notify=filtersChanged)
    def filters(self):
        return self._filters

    @Slot(str, str)
    def setFilter(self, streamer, day):
        self._streamer, self._date = streamer, day
        self.page_request = (streamer, day, MediaCatalog.PAGE_SIZE)
        if isinstance(self._all_rows, LibraryPage):
            self.pageRequested.emit()
            return
        self.sync(self._all_rows)

    @Slot()
    def loadMore(self):
        if self._filters.get("hasMore"):
            self.page_request = (*self.page_request[:2], self.page_request[2] + MediaCatalog.PAGE_SIZE)
            self.pageRequested.emit()

    def filtered_out(self, item_id):
        if isinstance(self._all_rows, LibraryPage):
            return item_id in self._all_rows.all_ids and item_id not in self._all_rows.ids
        return any(r["id"] == item_id for r in self._all_rows) and not any(r["id"] == item_id for r in self.rows)

    def sync(self, rows):
        if isinstance(rows, LibraryPage):
            if rows.request != self.page_request:
                return
            self._all_rows = rows
            self._streamer, self._date = rows.filters["streamer"], rows.filters["date"]
            self.page_request = (self._streamer, self._date, rows.request[2])
            super().sync(rows)
            if self._filters != rows.filters:
                self._filters = rows.filters
                self.filtersChanged.emit()
            self.visibleChanged.emit()
            return
        self._all_rows = rows
        names = {r["streamerKey"]: r["streamerName"] for r in reversed(rows)}
        if self._streamer and self._streamer not in names:
            self._streamer = self._date = ""
        candidates = [r for r in rows if not self._streamer or r["streamerKey"] == self._streamer]
        days = sorted({r["date"] for r in candidates}, reverse=True)
        if "日期未知" in days:
            days.remove("日期未知")
            days.append("日期未知")
        if self._date not in days:
            self._date = ""
        visible = [r for r in candidates if not self._date or r["date"] == self._date]
        super().sync(visible)
        name_counts = Counter(names.values())
        choices = [{"key": key, "label": name + ("（" + key.split(":", 1)[1] + "）" if name_counts[name] > 1 else "")} for key, name in sorted(names.items(), key=lambda item: (item[1], item[0]))]
        filters = {"streamers": [{"key": "", "label": "全部主播"}] + choices,
                   "dates": ["全部日期"] + days, "streamer": self._streamer, "date": self._date,
                   "count": len(visible), "total": len(rows)}
        if filters != self._filters:
            self._filters = filters
            self.filtersChanged.emit()
        self.visibleChanged.emit()


def recording_detail(record):
    if not record or record.get("deleted"):
        return {"id": 0, "title": "", "summary": "选择左侧录播，查看整场总结与高光。", "highlights": [], "canAnalyze": False, "canDelete": False, "canRecover": False}
    summary = record.get("summary") or "尚未生成总结。点击“AI 总结切片”可查看处理选项。"
    transcript = Path(str(record.get("transcript_path") or ""))
    if transcript.is_file():
        try:
            package = json.loads(transcript.read_text(encoding="utf-8"))
            metadata = package.get("asr_metadata", {}) if isinstance(package, dict) else {}
            if isinstance(metadata, dict) and metadata:
                provider = str(metadata.get("provider") or "未知")
                summary += "\n\nASR：" + ("本地识别" if provider in {"local", "moss"} else provider)
                summary += "；模型 " + str(metadata.get("model") or "未知")
                if provider == "moss":
                    summary += f"；句级时间戳，匿名说话人编号 {len(metadata.get('speakers') or [])} 个（跨段可能有误差）"
                else:
                    summary += "；未区分说话人" if provider == "local" else f"；说话人 {len(metadata.get('speakers') or [])} 个"
                labels = {"speech": "讲话", "music": "歌曲/音乐", "noise": "噪声/掌声", "noEnergy": "静音", "nonSpeech": "云端拒识的非语音"}
                for key, label in (("languages", "语言"), ("segment_audio_types", "音频类型")):
                    if metadata.get(key):
                        summary += "；" + label + " " + ", ".join(labels.get(str(v), str(v)) if key == "segment_audio_types" else str(v) for v in metadata[key])
                metrics = metadata.get("cloud_audio_metrics") if isinstance(metadata.get("cloud_audio_metrics"), dict) else {}
                if metrics.get("rejected_non_speech_seconds") is not None:
                    summary += f"；云端拒识非语音约 {float(metrics['rejected_non_speech_seconds']):.1f} 秒"
                if metadata.get("audio_detector"):
                    summary += "；分类器 " + str(metadata["audio_detector"])
        except (OSError, ValueError, TypeError):
            summary += "\n\n转写元信息读取失败，原文件已保留。"
    if record.get("error"):
        summary += "\n\n错误：" + str(record["error"])
    try:
        highlights = json.loads(record.get("highlights_json") or "[]")
        if not isinstance(highlights, list):
            raise ValueError(tr_ui("高光数据不是列表"))
        highlights = [item for item in highlights if isinstance(item, dict)]
        for item in highlights:
            start = core.format_seconds(item.get("render_start", item.get("start")))
            end = core.format_seconds(item.get("render_end", item.get("end")))
            status = str(item.get("review_status") or "candidate")
            item.update(interval=f"{start} — {end}", reviewLabel=core.STATUS_LABELS.get(status, status))
    except (ValueError, TypeError):
        highlights = []
        summary += "\n\n高光数据无法解析，原数据已保留。"
    parts = core.RecorderService.recovery_inputs(record)
    if record.get("status") == "error" and record.get("error"):
        summary = record["error"] + ("\n恢复将校验音视频，保留原文件，不会自动分析或投稿。" if parts else "")
    return {"id": record["id"], "title": str(record["title"]), "summary": summary, "highlights": highlights,
            "canRecover": bool(parts), "canAnalyze": not parts and record.get("status") not in {"starting", "recording", "stopping"}, "canDelete": record.get("status") not in {"starting", "recording", "stopping"}}


class Bridge(QObject):
    motionChanged = Signal()
    changed = Signal()
    detailChanged = Signal()
    workspaceChanged = Signal()
    settingsChanged = Signal()
    songsChanged = Signal()
    glossaryChanged = Signal()
    qrChanged = Signal()
    actionDone = Signal(str, "QVariantMap")
    modelsReady = Signal("QVariantMap")
    asrModelsReady = Signal("QVariantMap")
    localAsrChanged = Signal()
    error = Signal(str)
    notice = Signal(str)
    completed = Signal(str)
    updateChanged = Signal()
    closed = Signal()
    desktopNotification = Signal(str)
    _result = Signal(str, object)

    def __init__(self, settings, db, service, parent=None, settings_path=None):
        super().__init__(parent)
        self._motion_enabled = motion_enabled()
        self.settings, self.db, self.service = settings, db, service
        self.recordings = MediaRows(self)
        self.tasks = Rows(self)
        self.song_tasks = Rows(self)
        self.rooms = Rows(self)
        self.clips = MediaRows(self)
        self.uploads = Rows(self)
        self._completed_upload_ids = []
        self.settings_path = Path(settings_path) if settings_path else db.path.parent / "config.json"
        self._workspace = {"stats": {}, "accounts": [], "replays": [], "clip": {}, "logs": [], "activeRooms": 0}
        self._selected_clip = 0
        self._glossary_scope = ""
        self._glossary_filter = "recommended"
        self._songs_open = False
        self._songs = {"rooms": [], "recordings": [], "candidates": []}
        self._glossary_open = False
        self._glossary = {"channels": [], "entries": [], "candidates": [], "note": "", "recordings": []}
        self._qr = {"state": "closed", "message": "", "image": ""}
        self._qr_id = 0
        self._qr_account = None
        self._qr_cancel = None
        self._models = [settings.llm_model] if settings.llm_model else []
        self._models_request = 0
        self._model_credentials = (settings.llm_endpoint, settings.llm_api_key)
        self._asr_models = [settings.dashscope_model]
        self._asr_models_request = 0
        self._asr_model_credentials = settings.dashscope_api_key
        self._local_asr = {
            "local": {"state": "installed" if local_asr_installed() else "missing", "message": ""},
            "moss": {"state": "installed" if moss_asr_installed() else "missing", "message": ""},
        }
        self._network = ThreadPoolExecutor(max_workers=2, thread_name_prefix="quick-network")
        self._tool_checks = []
        self._disk_probe_at = 0.
        self._disk_low = False
        self._storage_blocked = False
        self._detail = recording_detail(None)
        self._selected = 0
        self._status = "正在读取录播…"
        self._busy = False
        self._pending = set()
        self._closing = False
        self._refreshing = False
        self._refresh_pending = False
        self._library_cache = {}
        self._snapshot_key = None
        self._watched_files = ()
        self._detail_key = None
        self._detail_cache = None
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="quick-data")
        self._result.connect(self._receive, Qt.QueuedConnection)
        self._update_cancel = threading.Event()
        self._staged_update = None
        self._update_installer = None
        self._latest_release = None
        self._update_preferences = self.db.path.parent / "updates.json"
        preference_error = ""
        automatic = True
        if self._update_preferences.exists():
            try:
                saved = json.loads(self._update_preferences.read_text(encoding="utf-8"))
                if not isinstance(saved, dict) or type(saved.get("autoCheck")) is not bool:
                    raise ValueError(tr_ui("无效更新偏好"))
                automatic = saved["autoCheck"]
            except (OSError, ValueError):
                automatic = False
                preference_error = "更新偏好读取失败，已暂停自动检查；可手动检查或重新设置。"
        self._update = {
            "currentVersion": app_updates.VERSION, "state": "idle", "message": "尚未检查新版本",
            "error": preference_error, "lastChecked": "", "autoCheck": automatic,
            "hasUpdate": False, "latestVersion": "", "canDownload": False,
            "sourceBuild": not getattr(sys, "frozen", False), "progress": 0, "received": 0, "total": 0,
            "history": app_updates.release_history(), "releaseUrl": app_updates.RELEASES_URL,
        }
        result_path = core.runtime_root() / "data/updates/last-result.json"
        if getattr(sys, "frozen", False) and result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8-sig"))
                if result.get("success") is False:
                    self._update["error"] = "上次更新未完成，原程序已保留。详情：" + str(result.get("error") or "")
            except (ValueError, OSError, AttributeError):
                self._update["error"] = "上次更新结果无法读取，请检查 data/updates/last-result.json。"
        self.update_timer = QTimer(self)
        self.update_timer.setInterval(4 * 60 * 60 * 1000)
        self.update_timer.timeout.connect(self._automatic_update_check)
        self.update_startup = QTimer(self)
        self.update_startup.setSingleShot(True)
        self.update_startup.timeout.connect(self._automatic_update_check)
        self.timer = QTimer(self)
        self.timer.setInterval(800)
        self.timer.timeout.connect(lambda: self._request_refresh(False))
        self.recordings.visibleChanged.connect(self._clear_hidden_recording)
        self.clips.visibleChanged.connect(self._clear_hidden_clip)
        self.recordings.pageRequested.connect(self.refresh)
        self.clips.pageRequested.connect(self.refresh)

    @Property(bool, notify=motionChanged)
    def motionEnabled(self):
        return self._motion_enabled

    @Slot()
    def refreshMotionPreference(self):
        enabled = motion_enabled()
        if enabled != self._motion_enabled:
            self._motion_enabled = enabled
            self.motionChanged.emit()

    def _clear_hidden_recording(self):
        if self.recordings.filtered_out(self._selected):
            self._selected = 0
            self._detail = recording_detail(None)
            self.detailChanged.emit()

    def _clear_hidden_clip(self):
        if self.clips.filtered_out(self._selected_clip):
            self._selected_clip = 0
            self._workspace["clip"] = {}
            self.workspaceChanged.emit()

    @Property("QVariantMap", notify=workspaceChanged)
    def workspace(self):
        return self._workspace

    @Property("QVariantMap", notify=settingsChanged)
    def formSettings(self):
        return settings_values(self.settings)

    @Slot(str, "QVariantMap")
    def checkTools(self, key, values):
        # Probe a copy so automatic discovery never changes the draft or an active recording.
        def check():
            settings = replace(self.settings, ffmpeg_path=str(values.get("ffmpeg_path") or "").strip() or "ffmpeg",
                               ffprobe_path=str(values.get("ffprobe_path") or "").strip() or "ffprobe",
                               media_profile=values.get("media_profile", self.settings.media_profile))
            renderer = core.FFmpeg(settings, self.service._fast_stop)
            self._tool_checks.append(renderer)
            try:
                renderer.ensure_tools()
                bundled = all(Path(p).parent == core.runtime_root() / "tools" for p in (settings.ffmpeg_path, settings.ffprobe_path))
                label = tr_ui("随附工具已就绪") if bundled else tr_ui("媒体工具已就绪")
                encoder = {"h264_nvenc": "NVIDIA NVENC", "h264_qsv": "Intel QSV", "h264_amf": "AMD AMF"}.get(renderer._hardware_encoder)
                if not encoder:
                    encoder = tr_ui("未检测到硬件编码，将使用 CPU") if settings.media_profile == "fast" else tr_ui("CPU 编码")
                return {"key": key, "message": label + " · " + encoder}
            except Exception as exc:
                return {"key": key, "error": core._redact_secret(exc)}
            finally:
                self._tool_checks.remove(renderer)
        self._submit("tools", check, network=True)

    @Property("QVariantMap", constant=True)
    def defaultSettings(self):
        return settings_values(core.Settings(base_dir=self.settings.base_dir))

    @Property("QVariantMap", notify=songsChanged)
    def songLibrary(self):
        return self._songs

    @Slot(bool)
    def setSongsOpen(self, opened):
        self._songs_open = opened
        if opened:
            self.refresh()

    @Property("QVariantMap", notify=glossaryChanged)
    def glossary(self):
        return self._glossary

    @Property("QVariantMap", notify=qrChanged)
    def qr(self):
        return self._qr

    @Property("QVariantMap", constant=True)
    def forms(self):
        def translated(fields):
            result = []
            for field in fields:
                item = dict(field, label=tr_ui(field["label"]))
                if "choices" in item:
                    item["choices"] = [dict(choice, label=tr_ui(choice["label"])) for choice in item["choices"]]
                    if field["key"] == "transcription_provider" and self.settings.transcription_provider != "none":
                        item["choices"] = [choice for choice in item["choices"] if choice["value"] != "none"]
                result.append(item)
            return result
        return {"settings": [translated(page) for page in SETTINGS_FIELDS], "room": translated(ROOM_FIELDS), "upload": translated(UPLOAD_FIELDS),
                "fonts": [core.REFERENCE_FONT_PRESET] + QFontDatabase.families()}

    @Slot(str, result=str)
    def filePath(self, url):
        value = QUrl(url)
        return value.toLocalFile() if value.isLocalFile() else url

    @Slot(str, str, int, int)
    def searchMedia(self, kind, query, limit, token):
        def read():
            table, condition = {
                "recordings": ("recordings r", MediaCatalog.FINISHED), "clips": ("clips c", MediaCatalog.VISIBLE_CLIPS),
                "uploads": ("uploads", "archived=0")
            }[kind]
            term = query.strip()
            where = "instr(lower(title),lower(?)) OR cast(id AS TEXT)=?"
            params = [term, term.lstrip("#")]
            if kind == "uploads":
                where += " OR instr(lower(bvid),lower(?))"
                params.append(term)
            with self.db._connect() as conn:
                rows = conn.execute(f"SELECT id,title FROM {table} WHERE {condition} AND ({where}) ORDER BY id DESC LIMIT ?",
                                    [*params, max(1, min(5000, limit)) + 1]).fetchall()
            return {"token":token, "matches":[dict(row) for row in rows[:limit]], "more":len(rows)>limit}
        self._submit("mediaSearch", read)

    @Slot("QVariantList", result="QVariantList")
    def droppedMedia(self, urls):
        paths = []
        for entry in urls:
            url = QUrl(entry)
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.is_file() and path.suffix.lower() in {".mp4",".mkv",".webm",".flv",".ts",".mov",".m4v",".avi",".mp3",".m4a",".wav",".flac",".aac",".ogg"} and str(path) not in paths:
                paths.append(str(path))
        return paths

    @Slot(str, result=str)
    def mediaUrl(self, path):
        return local_url(path)

    @Slot(int)
    def selectClip(self, clip_id):
        if self.clips.filtered_out(clip_id):
            self.clips.setFilter("", "")
        self._selected_clip = clip_id
        self.refresh()

    @Slot(str, str, bool)
    def setGlossary(self, scope, status, opened):
        self._glossary_scope, self._glossary_filter, self._glossary_open = scope, status, opened
        self.refresh()

    @Property("QVariantMap", notify=detailChanged)
    def detail(self):
        return self._detail

    @Property(str, notify=changed)
    def status(self):
        return self._status

    @Property(bool, notify=changed)
    def busy(self):
        return self.locked or bool(self._pending)

    @Property(bool, notify=changed)
    def locked(self):
        return self._busy or self._closing

    @Property("QVariantMap", notify=changed)
    def pending(self):
        return dict.fromkeys(self._pending, True)

    def _begin_action(self, action):
        if self.locked or action in self._pending:
            self.notice.emit("正在退出或安装更新，请稍候。" if self.locked else "该操作正在执行，请稍候。")
            return False
        self._pending.add(action)
        self.changed.emit()
        return True

    def _submit(self, kind, work, network=False, action=None):
        def execute():
            try:
                result = work()
            except Exception as exc:
                if not isinstance(exc, app_updates.DownloadCancelled):
                    logging.exception("Qt Quick %s failed", kind)
                result = exc
            if not self._closing or kind == "close":
                self._result.emit(kind, (action, result) if action else result)
        (self._network if network else self._pool).submit(execute)

    def start(self):
        self._submit("start", self._start_service)
        self.timer.start()
        self.update_timer.start()
        self.update_startup.start(10000)
        self.refresh()

    @Property("QVariantMap", notify=updateChanged)
    def updateInfo(self):
        return self._update

    def _automatic_update_check(self):
        if self._update["autoCheck"]:
            self.checkUpdates()

    @Slot()
    def checkUpdates(self):
        if self._closing or self._update["state"] in {"checking", "downloading", "installing"}:
            return
        self._update.update(state="checking", message="正在检查 GitHub 正式版本…", error="")
        self.updateChanged.emit()
        self._submit("updateCheck", app_updates.fetch_releases, network=True)

    @Slot(bool)
    def setAutomaticUpdates(self, enabled):
        if self._closing:
            return
        self._submit("updatePreference", lambda: (core.write_json_atomic(self._update_preferences, {"autoCheck": enabled}), enabled)[1])

    @Slot()
    def downloadUpdate(self):
        if self._closing or self._update["state"] in {"checking", "downloading", "installing", "ready"}:
            return
        if not self._latest_release or not self._update["canDownload"]:
            return
        self._update_cancel.clear()
        release = dict(self._latest_release)
        self._update.update(state="downloading", message="正在下载并校验更新包…", error="", progress=0, received=0, total=release["package"]["size"])
        self.updateChanged.emit()
        self._submit("updateDownload", lambda: app_updates.download_release(
            release, core.runtime_root(), self._update_cancel,
            lambda received, total: self._result.emit("updateProgress", (received, total))), network=True)

    @Slot()
    def cancelUpdateDownload(self):
        self._update_cancel.set()

    @Slot(str)
    def installUpdate(self, version):
        if self.busy or self._update["state"] != "ready" or not self._staged_update:
            return
        if version != self._staged_update["version"]:
            return
        self._busy = True
        self._update.update(state="installing", message="正在准备安装…", error="")
        self.changed.emit()
        self.updateChanged.emit()

        def prepare():
            # Freeze new work under the same locks as recording/task admission.
            with self.service._active_lock, self.service._scheduled_lock, self.service._glossary_jobs_lock:
                if self.service.active_room_ids() or self.service._scheduled_tasks or self.service._glossary_jobs or self.db.list_tasks(statuses=["running", "queued", "retry"]):
                    raise ValueError(tr_ui("仍有录制、处理或排队任务，请在任务结束后安装更新。"))
                process = app_updates.launch_installer(self._staged_update)
                self.service._update_pending = True
                return process
        self._submit("updateInstall", prepare)

    def _receive_update(self, kind, result):
        if isinstance(result, app_updates.UpdateFileError):
            self._staged_update = None
        if kind == "updateInstall":
            self._busy = False
            self.changed.emit()
        if kind == "updatePreference" and isinstance(result, Exception):
            self._update["error"] = "更新偏好保存失败：" + str(result)
        elif isinstance(result, app_updates.DownloadCancelled):
            self._update.update(state="available", message="下载已取消，可重新下载。", error="", progress=0)
        elif isinstance(result, Exception):
            message = tr_ui("版本检查未完成，可重试或打开发布页面。") if kind == "updateCheck" else "更新未完成，可重试或打开发布页面。"
            self._update.update(state="ready" if self._staged_update else "error", error=str(result), message=message)
        elif kind == "updatePreference":
            self._update.update(autoCheck=result, error="")
        elif kind == "updateCheck":
            latest = result[0] if result else None
            newer = bool(latest and app_updates.version_key(latest["version"]) > app_updates.version_key(app_updates.VERSION))
            self._latest_release = latest
            ready = bool(newer and self._staged_update and self._staged_update["version"] == latest["version"])
            if not ready:
                self._staged_update = None
            state = "ready" if ready else "available" if newer else "current" if latest and app_updates.version_key(latest["version"]) == app_updates.version_key(app_updates.VERSION) else "ahead" if latest else "idle"
            message = {"ready": "更新已下载并通过校验，可以安装。", "available": "发现新版本 " + (latest["version"] if latest else ""),
                       "current": "当前已是最新正式版。", "ahead": "当前为较新的本地版本，尚无可升级的正式版。", "idle": "暂未发现正式发布的版本。"}[state]
            if latest and latest.get("source") == "release-page":
                message += " 已通过发布页面确认；历史版本列表暂未同步。"
            self._update.update(state=state, message=message, error="", lastChecked=datetime.now().strftime("%Y-%m-%d %H:%M"),
                                hasUpdate=newer, latestVersion=latest["version"] if latest else "",
                                canDownload=bool(newer and latest.get("package") and not self._update["sourceBuild"]),
                                history=app_updates.release_history(result))
        elif kind == "updateProgress":
            if self._update["state"] != "downloading":
                return
            received, total = result
            self._update.update(progress=received / total, received=received, total=total)
        elif kind == "updateDownload":
            self._staged_update = result
            self._update.update(state="ready", message="更新已下载并通过校验，可以安装。", error="", progress=1)
        elif kind == "updateInstall":
            self._update_installer = result
            self.close()
        self.updateChanged.emit()

    def _start_service(self):
        try:
            self.settings.ensure_dirs()
        except OSError as exc:
            self._storage_blocked = True
            raise ValueError(f"录播或切片目录不可用，后台监控和任务恢复已暂停。请连接存储设备或修改保存目录，再保存设置。\n{exc}") from exc
        self._storage_blocked = False
        if self.settings.bili_cookie.strip():
            accounts = self.db.list_cookie_accounts()
            uid = core.parse_cookie(self.settings.bili_cookie).get("DedeUserID")
            existing = next((a for a in accounts if a["cookie"] == self.settings.bili_cookie or (uid and core.parse_cookie(a["cookie"]).get("DedeUserID") == uid)), None)
            name = "默认账号"
            while any(a["name"] == name for a in accounts):
                name += "·"
            account_id = existing["id"] if existing else self.db.upsert_cookie_account(name, self.settings.bili_cookie)
            migrated = replace(self.settings, bili_cookie="", bili_cookie_ciphertext="")
            migrated.download_account_id = migrated.download_account_id or account_id
            migrated.publish_account_id = migrated.publish_account_id or account_id
            account = self.db.get_cookie_account(migrated.publish_account_id)
            migrated.uploader_uid = core.parse_cookie(account["cookie"]).get("DedeUserID", "") if account else ""
            migrated.save(self.settings_path)
            self.settings.__dict__.update(migrated.__dict__)
        self.service.start()

    @staticmethod
    def _record_row(r, origin):
        return {"id": r["id"], "title": r["title"], "status": core.STATUS_LABELS.get(r["status"], r["status"]), "duration": core.format_seconds(r["duration"]), "source": {"live": "直播", "replay": "回放", "local": "本地"}.get(r["source_type"], "直播"), "room": r["room_id"], "started": r["started_at"], "recordError":r["error"], "recordState":r["status"], "recordTask":r["task_id"], "hasTranscript":r["has_transcript"], "hasSummary":r["has_summary"], **origin}

    @staticmethod
    def _clip_row(c, origin):
        return {"id": c["id"], "title": c["title"], "duration": core.format_seconds(c["end_time"] - c["start_time"]),
                "state": core.STATUS_LABELS.get(c["status"], c["status"]), **origin}

    def _media_rows(self, kind, revision, rooms, request, total):
        format_row = self._record_row if kind == "recordings" else self._clip_row
        if total > MediaCatalog.THRESHOLD:
            catalog = self._cached(kind + "-index", revision, lambda: MediaCatalog(self.db, kind, rooms, media_origin))
            return self._cached(kind + "-page", (revision, request),
                                lambda: catalog.page(request, format_row))
        def read():
            if kind == "recordings":
                rows = (r for r in self.db.list_recordings(-1, overview=True) if r["status"] not in {"starting", "recording", "stopping"})
            else:
                rows = (r for r in self.db.list_clips(-1) if not core.is_legacy_heuristic_clip(r))
            return [format_row(r, media_origin(r, rooms)) for r in rows]
        return self._cached(kind, revision, read)

    def _task_rows(self):
        labels = {"analysis": "分析", "clip": "切片", "upload": "投稿", "replay_download": "回放下载", "media_import": "媒体导入",
                  "recover": tr_ui("恢复录播"), "song_scan": tr_ui("歌切检测"), "song_render": tr_ui("生成歌切")}
        clips, songs = [], []
        with self.db._connect() as conn:
            tasks = conn.execute("""SELECT id,kind,status,started_at,updated_at,progress,message,error,attempts,
                CASE WHEN kind='analysis' AND json_valid(payload_json) THEN json_extract(payload_json,'$.asr_only') END AS asr_only,
                COALESCE(CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.recording_id') END,
                         CASE WHEN json_valid(result_json) THEN json_extract(result_json,'$.recording_id') END) AS recording_id
                FROM tasks WHERE archived=0 ORDER BY id DESC""").fetchall()
        for t in tasks:
            try:
                rid = int(t["recording_id"] or 0)
            except (TypeError, ValueError):
                rid = 0
            rows = songs if t["kind"] in SONG_TASK_KINDS else clips
            rows.append({"id": t["id"], "displayId": core.format_task_id(t["id"]), "kind": tr_ui("重新识别语音") if t["asr_only"] else labels.get(t["kind"], t["kind"]), "taskKind":t["kind"], "asrOnly":bool(t["asr_only"]), "recordingId":rid, "started":t["started_at"], "state": t["status"], "status": core.STATUS_LABELS.get(t["status"], t["status"]), "progress": t["progress"], "message": t["message"], "error": t["error"], "updated": t["updated_at"], "attempts": t["attempts"]})
        return clips, songs

    @staticmethod
    def _recording_progress(records, tasks, outputs):
        active = {"running","queued","retry","waiting","processing","uploading","submitting","uncertain"}
        stage_names = ("录制","转写","AI","切片","投稿")
        def stage(name, state="", task=0, progress=0, error="", eta=""):
            return dict(name=name, state=state, status=core.STATUS_LABELS.get(state, state) if state else "未开始",
                        taskId=task, progress=round(min(100,max(0,progress))), error=error, eta=eta)
        stages = {}
        links = {}
        known_tasks = {t["id"] for t in tasks}
        for r in records:
            sections = {name:stage(name) for name in stage_names}
            tid = r["recordTask"] if r["recordTask"] in known_tasks else 0
            sections["录制"] = stage("录制", "error" if r["recordState"] == "error" else "complete", tid,
                                   0 if r["recordState"] == "error" else 100, r["recordError"])
            for field, name in (("hasTranscript","转写"),("hasSummary","AI")):
                if r[field]: sections[name] = stage(name,"complete",progress=100)
            stages[r["id"]] = sections
            if tid: links[tid] = (r["id"],"录制")
        for out in outputs:
            rid,name,tid = out["recording_id"],out["stage"],out["task_id"]
            if rid not in stages: continue
            if tid: links[tid] = (rid,name)
            if not stages[rid][name]["state"]:
                state = out["status"]
                stages[rid][name] = stage(name,state,tid if tid in known_tasks else 0,
                                          100 if state in {"complete","success"} else 0,out["error"])
        choices = {}
        def update(rid, name, rank, value):
            if (rid,name) not in choices or rank > choices[rid,name]:
                choices[rid,name] = rank
                stages[rid][name] = value
        for task in tasks:
            raw = task["taskKind"]
            rid,name = links.get(task["id"], (task["recordingId"],{"analysis":"转写","clip":"切片","recover":"录制","media_import":"录制","replay_download":"录制"}.get(raw)))
            if rid not in stages or not name: continue
            progress,state = task["progress"],task["state"]
            eta = ""
            if state == "running" and 0 < progress < 100:
                try:
                    elapsed = (datetime.fromisoformat(task["updated"])-datetime.fromisoformat(task["started"])).total_seconds()
                    if elapsed > 0: eta = core.format_seconds(elapsed*(100-progress)/progress)
                except (TypeError,ValueError):
                    pass
            if raw == "analysis" and not task.get("asrOnly"):
                if progress >= 65 or state in {"complete","success"}:
                    update(rid,"转写",(False,task["updated"],task["id"]),stage("转写","complete",task["id"],100))
                    name = "AI"
                    progress = (progress-65)*100/35
                else:
                    progress = progress*100/65
            rank = (state in active, task["updated"], task["id"])
            update(rid,name,rank,stage(name,state,task["id"],100 if state in {"complete","success"} else progress,task["error"],eta))
        result = []
        for record in records:
            items = list(stages[record["id"]].values())
            current = next((item for item in items if item["state"] in active), None)
            current = current or next((item for item in reversed(items) if item["state"]), items[0])
            result.append(dict(record,currentStage=current))
        return result, stages

    def _cached(self, table, revision, read):
        cached = self._library_cache.get(table)
        if cached is None or cached[0] != revision:
            cached = self._library_cache[table] = (revision, read())
        return cached[1]

    @staticmethod
    def _file_stamp(path):
        try:
            stat = path.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def _snapshot(self, selected):
        self._drain_events()
        versions = self.db.ui_revisions()
        active = self.service.active_room_ids()
        record_request, clip_request = self.recordings.page_request, self.clips.page_request
        songs_open = self._songs_open
        live_revision = self.service.songs.live_revision if songs_open else None
        key = (versions, frozenset(active), songs_open, live_revision, selected, self._selected_clip, record_request, clip_request, self._glossary_open, self._glossary_scope,
               self._glossary_filter, self.settings.publish_visibility, self.settings.publish_account_id, self.settings.download_account_id,
               tuple((path, self._file_stamp(path)) for path in self._watched_files))
        if key == self._snapshot_key:
            return None
        rooms = self._cached("rooms", versions["rooms"], lambda: {str(r["room_id"]): r for r in self.db.list_rooms()})
        origins = tuple((key, room.get("name"), room.get("uid")) for key, room in rooms.items())
        stats = self._cached("stats", tuple(versions[t] for t in ("rooms", "recordings", "clips", "uploads", "tasks")), self.db.stats)
        rows = self._media_rows("recordings", (versions["recordings"], origins), rooms, record_request, stats["recordings"])
        tasks, song_tasks = self._cached("tasks", versions["tasks"], self._task_rows)
        selected_visible = selected in rows.ids if isinstance(rows, LibraryPage) else any(r["id"] == selected for r in rows)
        record = self.service.recording_media(selected) if selected and selected_visible else None
        page = rows if isinstance(rows, LibraryPage) else None
        visible = list(rows)
        extra = record and not any(r["id"] == selected for r in visible)
        if extra:
            visible.append(self._record_row(dict(record, has_transcript=bool(record["transcript_path"]), has_summary=bool(record["summary"])), media_origin(record, rooms)))
        ids = tuple(r["id"] for r in visible) if page is not None else None
        outputs = self._cached("pipelineOutputs", (versions["clips"],versions["uploads"],ids), lambda:self.db.pipeline_outputs(ids))
        enriched, stages = self._cached("pipelineRows", (versions["recordings"],versions["tasks"],versions["clips"],versions["uploads"],origins,ids),
                                        lambda:self._recording_progress(visible,tasks,outputs))
        rows = LibraryPage(enriched[:len(page)],page.request,page.filters,page.ids,page.all_ids) if page is not None else enriched
        transcript = Path(str((record or {}).get("transcript_path") or ""))
        try:
            stamp = transcript.stat().st_mtime_ns if transcript.is_file() else None
        except OSError:
            stamp = None
        detail_key = (record, stamp)
        if detail_key != self._detail_key:
            self._detail_cache = recording_detail(record)
            self._detail_key = detail_key
        workspace = self._workspace_snapshot(rooms, versions, origins, active, stats, clip_request)
        if songs_open:
            song_rooms = self._cached("songRooms", versions["rooms"], lambda: [
                {"id": key, "label": room["name"] or key, "enabled": bool(room["song_enabled"]),
                 "reference": room["song_reference_recording"] or 0, "start": room["song_reference_start"] or 0,
                 "end": room["song_reference_end"] or 0} for key, room in rooms.items()])
            sources = self._cached("songSources", versions["recordings"], lambda: [
                {"id": r["id"], "room": str(r["room_id"] or ""), "path": r["path"] or "", "duration": r["duration"],
                 "label": f"#{r['id']} · {r['title']} · {r['started_at'] or ''}"} for r in self.service.songs.list_source_recordings()])
            song_jobs = tuple((t["id"], t["state"]) for t in song_tasks if t["taskKind"] == "song_render"
                              and t["state"] in {"queued", "retry", "running"})
            candidates = self._cached("songCandidates", (versions["song_candidates"], versions["recordings"], versions["clips"], song_jobs, live_revision),
                                      self.service.songs.list_candidates)
            workspace["songLibrary"] = {"rooms": song_rooms, "recordings": sources, "candidates": candidates}
        self._watched_files = tuple(Path(p) for p in [(record or {}).get("transcript_path"), *workspace.pop("clipFiles")] if p)
        workspace["completedUploadIds"] = self._cached("completedUploads", (versions["uploads"], versions["tasks"]), self.db.completed_upload_ids)
        workspace["songTaskRows"] = song_tasks
        for key_name, group in (("tasks", tasks), ("songTasks", song_tasks)):
            finished = sum(t["state"] in {"complete", "success", "error", "cancelled"} for t in group)
            workspace[key_name] = {"pending": len(group) - finished, "finished": finished}
        self._snapshot_key = key
        selected_row = next((r for r in enriched if r["id"] == selected), {})
        detail = dict(self._detail_cache, stages=list(stages.get(selected,{}).values()), currentStage=selected_row.get("currentStage",{}))
        return rows, tasks, selected, detail, workspace

    @Slot(str)
    def copyDiagnostic(self, text):
        QGuiApplication.clipboard().setText(text)
        self.notice.emit(tr_ui("诊断信息已复制"))

    def _notify(self, event):
        if event in diagnostics.NOTIFICATIONS and getattr(self.settings, "notify_" + event):
            self.desktopNotification.emit(diagnostics.NOTIFICATIONS[event])

    def _drain_events(self):
        now = core.time.monotonic()
        if now >= self._disk_probe_at:
            self._disk_probe_at = now + 60
            low = any(size is not None and size < 256*1024**2 for size in diagnostics.free_space(self.settings).values())
            if low and not self._disk_low:
                self._notify("low_disk")
            self._disk_low = low
        messages = []
        # 消费有界批次，防止日志洪峰饿死命令；不为每条事件重建界面。
        for _ in range(128):
            try:
                event = self.service.events.get_nowait()
            except queue.Empty:
                break
            if event.get("kind") == "qr_login":
                self._result.emit("qr", self._handle_qr(event))
                continue
            if event.get("kind") == "replays":
                self._result.emit("replays", (event.get("data") or {}).get("items") or [])
                continue
            self._notify((event.get("data") or {}).get("notification") or event.get("kind"))
            if event.get("message"):
                messages.append(str(event["message"]))
        if messages:
            self._result.emit("logBatch", messages)

    def _workspace_snapshot(self, room_map=None, versions=None, origins=None, active=None, stats=None, clip_request=None):
        if room_map is None:
            room_map = {str(r["room_id"]): r for r in self.db.list_rooms()}
        if versions is None:
            versions = self.db.ui_revisions()
            origins = tuple((key, room.get("name"), room.get("uid")) for key, room in room_map.items())
        if active is None:
            active = self.service.active_room_ids()
        rooms = [dict(r, id=str(r["room_id"]), status="录制中" if str(r["room_id"]) in active else "直播中" if r["live_status"] else "未开播") for r in room_map.values()]
        # QML property reads copy the entire map; keep audio timelines out of list rows.
        stats = self.db.stats() if stats is None else stats
        clip_revision = (versions["clips"], versions["recordings"], origins)
        clips = self._media_rows("clips", clip_revision, room_map, clip_request or self.clips.page_request, stats["clips"])
        uploads = self._cached("uploads", (versions["uploads"], versions["clips"], versions["tasks"]), lambda: [upload_row(u) for u in self.db.list_uploads()])
        accounts = self._cached("accounts", versions["cookie_accounts"], lambda: [
            {k: a[k] for k in ("id", "name", "role", "enabled", "last_status", "uid")} | {"avatar": image_data(a["avatar_png"])}
            for a in self.db.account_summaries()])
        selected_clip = self._selected_clip
        clip = self.db.get_clip(selected_clip) if selected_clip else None
        detail = {}
        files = []
        if clip and not clip.get("deleted"):
            state, flags, metadata = self.db.clip_review(clip["id"])
            warning = core.visual_review_warning(metadata)
            visibility = "self" if warning else self.settings.publish_visibility
            auto_visibility = "self" if flags or state == "manual_review" else visibility
            evidence = str(metadata.get("reason") or metadata.get("selection_reason") or "")
            for key, title in (("editorial_review", "生成时的选题记录"), ("visual_review", "画面复核")):
                if isinstance(metadata.get(key), dict):
                    evidence += "\n\n" + title + "：" + str(metadata[key].get("reason") or "")
            if metadata.get("title_candidates"):
                evidence += "\n\n备选标题：\n" + "\n".join(map(str, metadata["title_candidates"]))
            detail = {"id": clip["id"], "canDelete": clip["status"] != "processing", "title": clip["title"], "path": clip["path"], "video": local_url(clip["path"]) if Path(clip["path"]).is_file() else "",
                      "cover": local_url(clip.get("thumbnail_path")) if clip.get("thumbnail_path") and Path(clip["thumbnail_path"]).is_file() else "",
                      "candidates": local_url(Path(clip["path"]).with_suffix(".cover-candidates.jpg")) if Path(clip["path"]).with_suffix(".cover-candidates.jpg").is_file() else "",
                      "info": f"{core.format_seconds(clip['start_time'])} — {core.format_seconds(clip['end_time'])} · {core.STATUS_LABELS.get(state, state)}\n自动投稿：{core.PUBLISH_VISIBILITIES[auto_visibility]} · 手动投稿可见性：{core.PUBLISH_VISIBILITIES[visibility]}\n" + (warning or "、".join(core.REVIEW_FLAG_LABELS.get(f, f) for f in flags) or "未发现阻断项"), "evidence": evidence or "暂无选题依据。"}
            detail["canSubmit"] = metadata.get("source") != "song" and clip["status"] == "complete"
            if metadata.get("source") == "song":
                detail["info"] = f"{core.format_seconds(clip['start_time'])} — {core.format_seconds(clip['end_time'])} · 本地歌切"
            files = [clip["path"], clip.get("thumbnail_path"), Path(clip["path"]).with_suffix(".cover-candidates.jpg")]
        glossary = None
        if self._glossary_open:
            store = self.db.glossary
            store.sync_rooms(rooms)
            scope, status = self._glossary_scope, self._glossary_filter
            merged = {e["term"]: e for e in store.entries("")} if scope else {}
            merged.update({e["term"]: e for e in store.entries(scope)})
            for term, target in glossary_targets(merged.values()).items():
                if target is None:
                    merged[term]["ruleHint"] = "循环规则，已跳过"
                elif target != merged[term]["canonical"]:
                    merged[term]["ruleHint"] = "最终写法：" + target
            channels = store.channels()
            with self.db._connect() as conn:
                records = [dict(row) for row in conn.execute("SELECT id,title FROM recordings WHERE deleted=0 AND transcript_path<>'' ORDER BY id DESC LIMIT 1000")]
            manual, summary = knowledge_parts(store.note(scope))
            glossary = {"scope": scope, "filter": status, "channels": channels, "entries": list(merged.values()),
                        "candidates": store.candidates(scope, status), "note": manual, "summary": summary, "recordings": records}
        return {"rooms": sorted(rooms, key=lambda r: r["id"], reverse=True), "clips": clips,
                "uploads": sorted(uploads, key=lambda r: r["id"], reverse=True), "accounts": accounts, "stats": stats, "activeRooms": len(active),
                "clip": detail, "clipFiles": files, "clipSelection": selected_clip, "downloadAccount": self.settings.download_account_id, "publishAccount": self.settings.publish_account_id, "glossary": glossary}

    @Slot()
    def refresh(self):
        self._request_refresh(True)

    def _request_refresh(self, explicit):
        if self._closing:
            return
        if self._refreshing:
            self._refresh_pending |= explicit
            return
        self._refreshing = True
        selected = self._selected
        self._submit("refresh", lambda: self._snapshot(selected))

    @Slot(int)
    def selectRecording(self, recording_id):
        if self.recordings.filtered_out(recording_id):
            self.recordings.setFilter("", "")
        if recording_id == self._selected:
            return
        self._selected = recording_id
        self._detail = dict(recording_detail(None), id=recording_id, summary="正在读取总结…")
        self.detailChanged.emit()
        self.refresh()

    def _save_account_defaults(self, **changes):
        settings = replace(self.settings, **changes)
        account = self.db.get_cookie_account(settings.publish_account_id) if settings.publish_account_id else None
        settings.uploader_uid = core.parse_cookie(account["cookie"]).get("DedeUserID", "") if account else ""
        settings.save(self.settings_path)
        self.settings.__dict__.update(settings.__dict__)

    @Slot(int)
    def startQr(self, account_id=0):
        self.cancelQr()
        self._qr_account = account_id or None
        self._qr_id += 1
        self._qr = {"state": "loading", "image": "", "message": "正在连接 Bilibili…"}
        self._qr_cancel = self.service.qr_login_account(self._qr_id)
        self.qrChanged.emit()

    @Slot()
    def cancelQr(self):
        if self._qr_cancel:
            self._qr_cancel.set()
        self._qr_id += 1
        self._qr = {"state": "closed", "image": "", "message": ""}
        self.qrChanged.emit()

    def _handle_qr(self, event):
        if event.get("request_id") != self._qr_id or not self._qr_cancel or self._qr_cancel.is_set():
            return None
        state, data = event.get("state"), event.get("data") or {}
        result = {"request_id": self._qr_id, "state": state, "message": str(event.get("message") or ""), "image": ""}
        if state == "ready":
            buffer = io.BytesIO()
            data["image"].save(buffer, format="PNG")
            result["image"] = image_data(buffer.getvalue())
        elif state == "success":
            try:
                request, cancel = event["request_id"], self._qr_cancel
                account_id = self.db.save_bilibili_account(data["cookie"], data["profile"], data.get("avatar_png", b""), self._qr_account, cancelled=lambda: cancel.is_set() or request != self._qr_id)
                account = self.db.get_cookie_account(account_id)
                changes = {f"{role}_account_id": account_id for role in ("download", "publish") if not getattr(self.settings, f"{role}_account_id") and account["role"] in {role, "both"}}
                self._save_account_defaults(**changes)
                result["message"] = "登录成功：" + account["name"]
            except core.TaskCancelled:
                return None
            except (ValueError, OSError, core.sqlite3.Error) as exc:
                result.update(state="error", message=str(exc) if isinstance(exc, ValueError) else "登录信息保存失败，请检查数据目录权限后重试。")
        return result

    @Slot("QVariantMap")
    def fetchModels(self, values):
        self._models_request += 1
        request = self._models_request
        credentials = [str(values.get("llm_endpoint", "")).strip(), str(values.get("llm_api_key", "")).strip()]
        def fetch():
            settings = replace(self.settings, llm_provider="openai", llm_endpoint=credentials[0], llm_api_key=credentials[1])
            try:
                models = core.LLMClient(settings).list_models()
                return {"credentials": credentials, "models": models, "request": request}
            except Exception as exc:
                return {"credentials": credentials, "models": [], "error": core._redact_secret(exc, settings.llm_api_key), "request": request}
        self._submit("models", fetch, network=True)

    @Slot()
    def invalidateAsrModels(self):
        self._asr_models_request += 1

    @Slot("QVariantMap")
    def fetchAsrModels(self, values):
        self._asr_models_request += 1
        request = self._asr_models_request
        credentials = str(values.get("dashscope_api_key", "")).strip()
        settings = replace(self.settings, dashscope_api_key=credentials)
        def fetch():
            client = core.DashScopeTranscriber(settings)
            try:
                return {"credentials": credentials, "models": client.list_models(), "request": request}
            except Exception as exc:
                return {"credentials": credentials, "models": [], "error": core._redact_secret(exc, client._api_key()), "request": request}
        self._submit("asr_models", fetch, network=True)

    @Property("QVariantMap", notify=localAsrChanged)
    def localAsr(self):
        return self._local_asr

    @Slot(str)
    def deployLocalAsr(self, provider):
        state = self._local_asr.get(provider)
        if self.locked or not state or state["state"] == "working":
            return
        deploy = deploy_moss_asr if provider == "moss" else deploy_local_asr
        state.update(state="working", message=tr_ui("正在检查本地模型…"))
        self.localAsrChanged.emit()

        def progress(message):
            if self._closing:
                raise core.TaskCancelled("已停止部署本地模型")
            self._result.emit("localAsrProgress", (provider, message))

        self._submit("localAsr", lambda: deploy(progress), network=True, action=provider)

    @Slot(str, result="QVariantMap")
    def cleanupSelection(self, kind):
        if kind == "uploads":
            return {"kind": kind, "ids": self._completed_upload_ids, "scope": "全部平台已确认的稿件"}
        if kind in {"tasks", "songTasks"}:
            model = self.song_tasks if kind == "songTasks" else self.tasks
            ids = [t["id"] for t in model.rows if t["state"] in {"complete", "success", "error", "cancelled"}]
            return {"kind": kind, "ids": ids, "scope": "已结束的歌切任务" if kind == "songTasks" else "已结束的切片任务"}
        if kind not in {"recordings", "clips"}:
            return {}
        model = self.recordings if kind == "recordings" else self.clips
        filters = model.filters
        streamer = next(item["label"] for item in filters["streamers"] if item["key"] == filters["streamer"])
        ids = sorted(model._all_rows.ids, reverse=True) if isinstance(model._all_rows, LibraryPage) else [r["id"] for r in model.rows]
        return {"kind": kind, "ids": ids,
                "scope": streamer + " · " + (filters["date"] or "全部日期")}

    def _editor_data(self, values):
        clip_id = int(values.get("clip_id") or 0)
        clip = self.db.get_clip(clip_id) if clip_id else None
        if clip_id and (not clip or clip["deleted"]):
            raise ValueError(tr_ui("这条切片已删除"))
        record = self.db.get_recording(int(clip["recording_id"] if clip else values.get("recording_id") or 0))
        if not record or record["deleted"] or not Path(record["path"]).is_file():
            raise ValueError(tr_ui("原录播文件不存在，无法编辑"))
        duration = float(record["duration"])
        if duration < 1 or record["status"] in {"starting", "recording", "stopping"}:
            raise ValueError(tr_ui("请先结束录制，切片至少需要 1 秒"))
        source = Path(record["path"])
        _, _, metadata = self.db.clip_review(clip_id) if clip else ("", [], {})
        segments = core.load_transcript_segments(core.recording_transcript_path(record))
        if segments:
            segments, _ = core.corrected_segments(segments, self.service._subtitle_entries(record))
        density = [0] * 72
        if record.get("danmaku_path"):
            for event in core.load_danmaku_sidecar(source.parent / record["danmaku_path"], duration, record["started_at"]):
                density[min(71, int(event["offset"] / duration * 72))] += 1
        sheet = Path(clip["path"]).with_suffix(".cover-candidates.jpg") if clip else None
        title = clip["title"] if clip else record["title"]
        return {"recording_id": record["id"], "clip_id": clip_id, "title": title, "duration": duration,
                "start": clip["start_time"] if clip else 0, "end": clip["end_time"] if clip else min(30., duration),
                "video": local_url(source), "segments": [{"start": s["start"], "text": s["text"]} for s in segments],
                "density": density, "titles": "\n".join(metadata.get("title_candidates") or []),
                "cover": metadata.get("cover_text") or "\n".join(core.split_cover_text(title, 2)),
                "sheet": local_url(sheet) if sheet and sheet.is_file() else "",
                "frameTimes": metadata.get("cover_candidate_times", []) if sheet and sheet.is_file() else []}

    @Slot(str, "QVariantMap")
    def perform(self, action, values):
        if not self._begin_action(action):
            return

        def execute():
            message = tr_ui("操作已完成")
            data = {}
            if action == "roomAdd":
                room_id = str(values.get("room_id", "")).strip()
                match = core.re.search(r"live\.bilibili\.com/([0-9]+)", room_id, core.re.I)
                room_id = match.group(1) if match else room_id
                if not core.re.fullmatch(r"\d+", room_id):
                    raise ValueError(tr_ui("请填写数字房间号或 Bilibili 直播间链接"))
                self.db.add_room(room_id, str(values.get("name") or room_id))
            elif action == "roomSave":
                room_id = str(values["room_id"])
                if not self.db.get_room(room_id):
                    raise ValueError(tr_ui("直播间已不存在"))
                uid = str(values.get("uid", "")).strip()
                if uid and not uid.isdigit():
                    raise ValueError(tr_ui("主播 UID 应为数字"))
                account_id = int(values.get("account_id") or 0)
                if account_id and not self.db.cookie_for_account(account_id, "download"):
                    raise ValueError(tr_ui("录制与下载账号不可用"))
                config = {k: str(values.get(k) or "").strip() for k in ("name", "replay_source", "llm_model", "recap_template")}
                if "editorial_profile" in values:
                    config["editorial_profile"] = str(values["editorial_profile"] or "")
                self.db.update_room_config(room_id, **config, uid=uid, account_id=account_id, **{k: int(bool(values.get(k))) for k in ("auto_record", "auto_asr", "auto_slice")})
                data = {"room": self.db.get_room(room_id)}
            elif action in {"roomRemove", "roomToggle", "recordStart", "recordStop", "discover"}:
                room_id = str(values.get("room_id") or "").strip()
                room = self.db.get_room(room_id)
                if not room and action != "discover":
                    raise ValueError(tr_ui("请先选择直播间"))
                if action == "roomRemove":
                    self.service.stop_recording(room_id)
                    self.db.remove_room(room_id)
                    data = {"room_id": room_id}
                elif action == "roomToggle":
                    self.db.set_room_enabled(room_id, not bool(room["enabled"]))
                elif action == "recordStart":
                    self.service.start_recording(room_id)
                elif action == "recordStop":
                    self.service.stop_recording(room_id)
                elif room_id:
                    self.service.discover_replays(room_id)
            elif action == "checkRooms":
                self.service.control_executor.submit(self.service.check_now)
                message = tr_ui("正在检查直播间…")
            elif action == "songConfigure":
                self.service.songs.configure(str(values["room_id"]), bool(values["enabled"]))
                message = tr_ui("直播间歌切设置已保存")
            elif action == "songReference":
                start, end = core.validate_range(values["start"], values["end"])
                self.service.songs.set_reference(str(values["room_id"]), int(values["recording_id"]), start, end)
                message = tr_ui("主播演唱样本已保存")
            elif action == "songScan":
                self.service.songs.scan(int(values["recording_id"]), str(values["room_id"]))
                message = tr_ui("已提交录播歌切检测")
            elif action == "songRender":
                start, end = core.validate_range(values["start"], values["end"])
                self.service.songs.render(int(values["id"]), str(values["title"]).strip(), start, end)
                message = tr_ui("已提交本地歌切生成")
            elif action == "songDismiss":
                self.service.songs.dismiss(int(values["id"]))
                message = tr_ui("候选已忽略")
            elif action == "mediaImport":
                sources = [Path(self.filePath(str(s))) for s in (values.get("sources") or [values.get("source") or ""])]
                if not all(s.is_file() for s in sources):
                    raise ValueError(tr_ui("请选择存在的媒体文件"))
                chat = self.filePath(str(values.get("danmaku") or ""))
                for source in sources:
                    task = self.service.import_media(source, Path(chat) if chat else None, str(values.get("title") or source.stem),
                                                     auto_analyze=bool(values.get("auto_analyze")), hardlink=bool(values.get("hardlink")))
                message = f"媒体导入任务 #{core.format_task_id(task)} 已加入" if len(sources)==1 else f"已加入 {len(sources)} 个媒体导入任务"
            elif action == "selectSearchedUpload":
                upload = self.db.get_upload(int(values["id"]))
                if not upload or upload["archived"]:
                    raise ValueError(tr_ui("投稿记录不存在或已移除"))
                data = {"upload":upload_row(upload)}
                message = ""
            elif action == "openEditor":
                data = self._editor_data(values)
                message = tr_ui("切片编辑器已打开")
            elif action == "editorFrames":
                record = self.db.get_recording(int(values["recording_id"]))
                if not record or record["deleted"]:
                    raise ValueError(tr_ui("录播已删除"))
                start, end = core.validate_range(values["start"], values["end"], record["duration"])
                with core.tempfile.TemporaryDirectory(prefix="streamclip-editor-frames-") as folder:
                    cover = self.service.ffmpeg.review_cover(Path(record["path"]), Path(folder) / "preview.mp4",
                                                            start, end, {"source": "manual"}, lambda _: None)
                    sheet = Path(cover["cover_candidates_path"]).read_bytes()
                data = {"recording_id": record["id"], "start": start, "end": end, "frameTimes": cover["cover_candidate_times"],
                        "sheet": "data:image/jpeg;base64," + base64.b64encode(sheet).decode("ascii")}
                message = tr_ui("候选封面已生成")
            elif action == "renderEditor":
                task = self.service.create_clip(int(values["recording_id"]), values["start"], values["end"], values["title"], edits=values)
                message = f"手动切片已加入任务 #{core.format_task_id(task)}"
            elif action == "replayDownload":
                task = self.service.download_replay(str(values.get("url") or values.get("bvid") or ""), str(values.get("title") or "回放"),
                                                   auto_analyze=bool(values.get("auto_analyze")), account_id=int(values.get("account_id") or 0),
                                                   source_liver_uid=str(values.get("source_liver_uid") or ""), source_liver_name=str(values.get("source_liver_name") or ""))
                message = f"回放下载任务 #{core.format_task_id(task)} 已加入，可在「切片 → 任务」查看进度"
            elif action == "removeUpload":
                data = {"archived": self.db.archive_uploads([values["id"]], completed_only=False)}
                message = tr_ui("已从投稿队列移除，保留本地切片和投稿历史")
            elif action == "cleanup":
                kind, ids = values.get("kind"), values.get("ids")
                if kind == "uploads":
                    archived = self.db.archive_uploads(ids, completed_only=True)
                    data = {"kind": kind, "archived": archived, "message": f"已从队列移除 {len(archived)} 条已完成稿件。", "failed": []}
                    if len(archived) < len(set(ids)):
                        data["message"] += f"另有 {len(set(ids)) - len(archived)} 条已变化或已移除，未作修改。"
                elif kind in {"tasks", "songTasks"}:
                    count = self.db.clear_finished_tasks(ids, songs=kind == "songTasks")
                    data = {"kind": kind, "message": f"已清理 {count} 条已结束任务。", "failed": []}
                    if count < len(set(ids)):
                        data["message"] += f"\n另有 {len(set(ids)) - count} 条已变化或已清理，未作修改。"
                else:
                    data = dict(self.service.delete_media_batch(kind, ids), kind=kind)
                    label = "录播" if kind == "recordings" else "切片"
                    data["message"] = f"已删除 {len(data['deleted'])} 条{label}，未删除 {len(data['failed'])} 条。"
                message = data["message"]
            elif action == "deleteClip":
                clip_id = int(values["id"])
                self.service.delete_clip(clip_id)
                data = {"id": clip_id}
                message = tr_ui("切片及相关本地文件已删除，原录播和投稿历史已保留")
            elif action == "enqueueClip":
                upload_id = self.service.enqueue_upload(int(values["id"]))
                data = {"upload": upload_row(self.db.get_upload(upload_id))}
                message = (f"草稿 #{upload_id} 等待核对，确认后才会提交" if data["upload"]["editable"]
                           else f"该切片已有稿件 #{upload_id}，未重复提交")
            elif action in {"previewUpload", "prepareUpload"}:
                data = self.service.upload_preview(int(values["id"]))
                data["cover"] = local_url(data["cover"]) if Path(data["cover"]).is_file() else ""
                message = tr_ui("已读取投稿预览")
            elif action == "batchUpload":
                self.db.update_upload_batch(values["ids"],values.get("tags"),values.get("tid"))
                selected = int(values.get("selected") or 0)
                if selected in values["ids"]:
                    data["upload"] = upload_row(self.db.get_upload(selected))
                message = f"已更新 {len(set(values['ids']))} 条待投稿稿件"
            elif action == "saveUpload":
                self.db.update_upload_fields(int(values["id"]), str(values.get("title") or ""), str(values.get("description") or ""), str(values.get("tags") or ""), int(values.get("tid") or core.DEFAULT_PUBLISH_TID))
                data = {"upload": upload_row(self.db.get_upload(int(values["id"])))}
                message = tr_ui("投稿字段已保存")
            elif action == "submitUpload":
                upload_id = int(values["id"])
                self.service.confirm_upload(upload_id, str(values.get("confirmation") or ""))
                data = {"upload": upload_row(self.db.get_upload(upload_id))}
                message = tr_ui("已提交任务，已发出的稿件只核对平台回执")
            elif action == "accountSelect":
                role = str(values.get("role"))
                if role not in {"download", "publish"}:
                    raise ValueError(tr_ui("无效账号用途"))
                account_id = int(values.get("id") or 0)
                if account_id and not self.db.cookie_for_account(account_id, role):
                    raise ValueError(tr_ui("该账号不可用于所选用途，请重新登录或选择账号"))
                self._save_account_defaults(**{f"{role}_account_id": account_id})
                message = tr_ui("账号选择已保存")
            elif action == "accountRemove":
                account_id = int(values["id"])
                self._save_account_defaults(**{f"{role}_account_id": 0 for role in ("download", "publish") if getattr(self.settings, f"{role}_account_id") == account_id})
                self.db.remove_cookie_account(account_id)
            elif action == "checkLogin":
                self.service.check_login(int(values.get("id") or 0) or None)
                message = tr_ui("正在检查账号登录…")
            elif action == "settingsSave":
                settings = validated_settings(self.settings, values, self._model_credentials, self._models,
                                              self._asr_model_credentials, self._asr_models)
                settings.save(self.settings_path)
                self.settings.__dict__.update(settings.__dict__)
                if self._storage_blocked:
                    self._start_service()
                self._model_credentials = (settings.llm_endpoint, settings.llm_api_key)
                message = tr_ui("设置已保存，新任务立即生效")
            elif action in {"testBrave","testTavily","testBilibili"}:
                if action == "testBilibili":
                    client = core.BilibiliClient(lambda: self.service._credentials_for("publish"), self.service._bili_backoff)
                    if not client.check_login().get("ok"):
                        raise ValueError(tr_ui("Bilibili 登录已失效，请重新扫码"))
                    message = tr_ui("Bilibili 登录有效")
                else:
                    brave = action == "testBrave"
                    field = "brave_api_key" if brave else "tavily_api_key"
                    settings = replace(self.settings, mcp_enabled=True, **{field:str(values.get(field) or "").strip()})
                    search = core.SearchTools(settings)
                    search.call("web_search" if brave else "tavily_search",
                                json.dumps({"query":"StreamClip","count":1,"max_results":1}))
                    message = ("Brave" if brave else "Tavily") + " 搜索验证成功"
                data = {"message":message}
            elif action == "diagnostics":
                data = {"text":diagnostics.report(self.service, core.runtime_root())}
                message = tr_ui("诊断完成")
            elif action == "importFont":
                source = Path(self.filePath(str(values.get("path") or "")))
                if not source.is_file() or source.suffix.lower() not in core.FONT_FILE_SUFFIXES:
                    raise ValueError(tr_ui("请选择有效的字体文件"))
                family = core.font_family_name(source)
                if not family:
                    raise ValueError(tr_ui("无法识别字体家族"))
                destination = self.settings.data_path / "fonts" / source.name
                destination.parent.mkdir(parents=True, exist_ok=True)
                if source.resolve() != destination.resolve():
                    core.shutil.copy2(source, destination)
                data = {"render_font_name": family, "render_font_path": str(destination)}
                message = tr_ui("字体已导入，保存设置后生效")
            elif action == "glossaryTerm":
                store = self.db.glossary
                scope = str(values.get("scope") or "")
                entry = next((e for e in store.entries(scope) if e["id"] == int(values.get("id") or 0)), None)
                entry_id = store.upsert(scope, str(values.get("term") or ""), str(values.get("canonical") or ""), str(values.get("category") or ""), bool(values.get("enabled", True)), entry_id=entry["id"] if entry else None)
                data = {"entry": next(e for e in store.entries(scope) if e["id"] == entry_id)}
                message = tr_ui("词条已保存")
            elif action == "glossaryKnowledge":
                from hikami_glossary import build_streamer_knowledge
                scope = str(values.get("scope") or "")
                channel = next((item for item in self.db.glossary.channels() if item["channel_id"] == scope), {})
                settings = replace(self.settings)
                room = self.db.get_room(str(channel.get("room_id") or "")) or {}
                settings.llm_model = str(room.get("llm_model") or settings.llm_model)
                if not settings.llm_model.strip():
                    raise ValueError(tr_ui("请先在“语音与 AI”配置 AI 模型。"))
                def progress(text):
                    self.service.emit("info", text)
                client = core.LLMClient(replace(settings, mcp_enabled=False), progress)
                note = build_streamer_knowledge(channel, str(values.get("note") or ""), client.chat, progress)
                data = {"scope": scope, "summary": knowledge_parts(note)[1]}
                message = tr_ui("已生成百科草稿，检查后再保存")
            elif action.startswith("glossary"):
                message = self._glossary_action(action, values)
            else:
                raise ValueError(tr_ui("未知操作"))
            return {"action": action, "message": message, "data": data}
        self._submit("perform", execute, network=action in {"songReference", "cleanup", "glossaryKnowledge", "diagnostics", "testBrave", "testTavily", "testBilibili"}, action=action)

    def _glossary_action(self, action, values):
        store = self.db.glossary
        scope = str(values.get("scope") or "")
        if action == "glossaryChange":
            ids = [int(i) for i in values.get("ids", [])]
            selected = {e["id"]: e for e in store.entries("") + store.entries(scope)}
            operation = str(values.get("operation"))
            chosen = [selected[i] for i in ids if i in selected]
            if operation not in {"enable", "disable", "delete"}:
                raise ValueError(tr_ui("无效词条操作"))
            if operation == "delete" and any(e["channel_id"] != scope for e in chosen):
                raise ValueError(tr_ui("全局词条请切换到全局术语删除；主播范围可以停用它"))
            for entry in chosen:
                if entry["channel_id"] == scope:
                    store.change_entries(scope, [entry["id"]], operation)
                else:
                    store.upsert(scope, entry["term"], entry["canonical"], entry["category"], operation == "enable")
        elif action == "glossaryNote":
            store.set_note(scope, knowledge_note(str(values.get("note") or ""), str(values.get("summary") or "")))
            return "知识库已保存"
        elif action == "glossaryBind":
            store.bind_recording(int(values["recording_id"]), scope)
        elif action == "glossaryImport":
            path = Path(self.filePath(str(values.get("path") or "")))
            if path.stat().st_size > 2_000_000:
                raise ValueError(tr_ui("导入文件不能超过 2 MB"))
            count = store.import_text(scope, path.read_text(encoding="utf-8-sig"), "json" if path.suffix.lower() == ".json" else "markdown")
            return f"已导入 {count} 条术语"
        elif action == "glossaryExport":
            core.write_json_atomic(Path(self.filePath(str(values["path"]))), store.export_json(scope))
        elif action == "glossaryApprove":
            ids = [int(i) for i in values.get("ids", [])]
            store.approve(scope, ids, values.get("edit") if len(ids) == 1 else None)
        elif action == "glossaryReject":
            store.reject(scope, [int(i) for i in values.get("ids", [])])
        elif action == "glossaryJob":
            recording_id = int(values.get("recording_id") or 0) or None
            mode = str(values.get("mode"))
            if mode not in {"discover", "review"}:
                raise ValueError(tr_ui("无效术语任务"))
            settings = replace(self.settings)
            if recording_id:
                record = self.db.get_recording(recording_id) or {}
                room = self.db.get_room(str(record.get("room_id") or "")) or {}
                settings.llm_model = str(room.get("llm_model") or settings.llm_model)
            started = self.service._start_glossary_job(scope, recording_id, mode, settings)
            return "术语任务已开始，可继续使用软件" if started else "相同术语任务正在运行"
        else:
            raise ValueError(tr_ui("未知术语操作"))
        return "术语修改已保存"

    @Slot(str, str)
    @Slot(str, str, str)
    def command(self, action, value, scope="tasks"):
        if scope not in {"tasks", "songTasks"}:
            self.error.emit(tr_ui("未知任务范围"))
            return
        songs = scope == "songTasks"
        if action not in {"analyze", "retranscribe", "recover", "deleteRecording", "cancel", "retry", "retryFailed"}:
            self.error.emit(tr_ui("未知操作"))
            return
        if not self._begin_action(action):
            return

        def execute():
            if action == "retryFailed":
                count = self.service.retry_failed_tasks(songs=songs)
                return f"已重新排队 {count} 个失败的歌切任务。" if songs else f"已重新排队 {count} 个失败的切片任务，已取消任务和手动投稿除外。"
            target = int(value)
            if action == "deleteRecording":
                self.service.delete_recording(target)
                return "录播及相关文件已删除，已有切片和投稿记录已保留。"
            if action == "recover":
                return f"恢复任务 #{core.format_task_id(self.service.recover_recording(target))} 已加入，原文件将保留。"
            if action in {"analyze", "retranscribe"}:
                record = self.db.get_recording(target)
                if not record:
                    raise ValueError(tr_ui("录播已不存在，请刷新后重试。"))
                if core.RecorderService.recovery_inputs(record):
                    raise ValueError(tr_ui("请先恢复录播，再进行处理。"))
                if record["status"] in {"recording", "starting", "stopping"}:
                    raise ValueError(tr_ui("录播仍在写入，请结束录制后再操作。"))
                if not Path(record["path"]).is_file():
                    raise ValueError(tr_ui("录播文件不存在，请先补导入录播。"))
                if action == "retranscribe":
                    task_id = self.service.analyze_recording(target, force=True, asr_only=True)
                    return f"重新识别任务 #{core.format_task_id(task_id)} 已加入。"
                task_id = self.service.analyze_recording(target, force=True, reuse_transcript=core.can_reuse_transcript(record), run_pipeline=True)
                return f"AI 总结切片任务 #{core.format_task_id(task_id)} 已加入；进行中的任务不会重复启动。"
            task = self.db.get_task(target)
            if not task or task["archived"] or (task["kind"] in SONG_TASK_KINDS) != songs:
                raise ValueError(tr_ui("当前列表中没有此任务，请刷新后重试。"))
            if action == "retry" and task["status"] not in {"error", "cancelled"}:
                raise ValueError(tr_ui("只能重试失败或已取消的任务。"))
            if action == "cancel" and task["status"] not in {"queued", "retry", "running"}:
                raise ValueError(tr_ui("该任务当前不能取消。"))
            getattr(self.service, action + "_task")(target)
            return "任务操作已提交。"

        self._submit("command", execute, action=action)

    @Slot(str, object)
    def _receive(self, kind, result):
        if kind == "refresh":
            self._refreshing = False
            if self._refresh_pending and not self._closing:
                self._refresh_pending = False
                self.refresh()
            if result is None:
                return
        if kind in {"command", "perform"}:
            action, result = result
            self._pending.discard(action)
        if kind == "close":
            if isinstance(result, Exception):
                self.service._update_pending = False
                if self._update_installer is not None and self._update_installer.poll() is None:
                    self._update_installer.terminate()
                    self._update_installer = None
                    self._update.update(state="ready", error="退出失败，更新已停止；可以重试。")
                    self.updateChanged.emit()
                self._closing = False
                self._status = "退出未完成，请再次关闭以重试：" + str(result)
                self.timer.start()
                self.update_timer.start()
                self.error.emit(str(result))
                self.changed.emit()
                return
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._network.shutdown(wait=False, cancel_futures=True)
            self.closed.emit()
            return
        if self._closing:
            return
        if kind.startswith("update"):
            self._receive_update(kind, result)
            return
        if kind == "qr":
            if result and result.get("request_id") == self._qr_id and self._qr_cancel and not self._qr_cancel.is_set():
                previous_image = self._qr["image"]
                self._qr = result
                if result["state"] in {"waiting", "confirming"}:
                    self._qr["image"] = previous_image
                self.qrChanged.emit()
            return
        if kind == "models":
            if result.get("request") == self._models_request:
                if not result.get("error"):
                    self._model_credentials, self._models = tuple(result["credentials"]), result["models"]
                self.modelsReady.emit(result)
            return
        if kind == "asr_models":
            if result.get("request") == self._asr_models_request:
                if not result.get("error"):
                    self._asr_model_credentials, self._asr_models = result["credentials"], result["models"]
                self.asrModelsReady.emit(result)
            return
        if kind in {"localAsrProgress", "localAsr"}:
            provider, result = result
            state = self._local_asr[provider]
            if kind == "localAsrProgress":
                state["message"] = result
            elif isinstance(result, Exception):
                state.update(state="error", message=tr_ui("部署失败，") + core._redact_secret(result))
            else:
                state.update(state="ready", message=tr_ui("模型已就绪，加载测试通过。"))
            self.localAsrChanged.emit()
            return
        if kind in {"mediaSearch", "tools"} and not isinstance(result, Exception):
            self.actionDone.emit(kind, result)
            return
        if kind == "replays":
            self._workspace["replays"] = result
            self.workspaceChanged.emit()
            self.actionDone.emit("replays", {"items": result})
            return
        if kind == "logBatch":
            self._status = result[-1]
            self._workspace["logs"] = (self._workspace["logs"] + result)[-300:]
            self.workspaceChanged.emit()
            self.changed.emit()
            return
        if isinstance(result, Exception):
            self._status = "操作失败：" + str(result)
            if kind != "refresh":
                self.error.emit(str(result))
        elif kind == "refresh":
            records, tasks, selected, detail, workspace = result
            songs = workspace.pop("songLibrary", None)
            if self._songs_open and songs is not None and songs != self._songs:
                self._songs = songs
                self.songsChanged.emit()
            if records is not self.recordings._all_rows:
                self.recordings.sync(records)
            self.tasks.sync(tasks)
            self.song_tasks.sync(workspace.pop("songTaskRows"))
            self.rooms.sync(workspace.pop("rooms"))
            clips = workspace.pop("clips")
            if clips is not self.clips._all_rows:
                self.clips.sync(clips)
            self.uploads.sync(workspace.pop("uploads"))
            self._completed_upload_ids = workspace.pop("completedUploadIds")
            workspace["completedUploadCount"] = len(self._completed_upload_ids)
            glossary = workspace.pop("glossary")
            if glossary and glossary["scope"] == self._glossary_scope and glossary["filter"] == self._glossary_filter and glossary != self._glossary:
                self._glossary = glossary
                self.glossaryChanged.emit()
            if workspace.pop("clipSelection") != self._selected_clip:
                workspace["clip"] = self._workspace.get("clip", {})
                self.refresh()
            workspace["replays"] = self._workspace["replays"]
            workspace["logs"] = self._workspace["logs"]
            if workspace != self._workspace:
                self._workspace = workspace
                self.workspaceChanged.emit()
            if selected == self._selected:
                if self._detail != detail:
                    self._detail = detail
                    self.detailChanged.emit()
            else:
                self.refresh()  # 过期选择结果不覆盖用户的新选择。
            if self.timer.interval() in (800, 2400):
                running = workspace["activeRooms"] or any(t["state"] in {"queued", "running", "retry"} for group in (tasks, self.song_tasks.rows) for t in group)
                self.timer.setInterval(800 if running else 2400)
            if self._status == "正在读取录播…":
                self._status = "就绪"
        elif kind == "command":
            self._status = str(result)
            self.completed.emit(str(result))
            self.refresh()
        elif kind == "perform":
            self._status = result["message"]
            data = result["data"]
            deleted_clips = [data["id"]] if result["action"] == "deleteClip" else data.get("deleted", []) if data.get("kind") == "clips" else []
            if self._selected_clip in deleted_clips:
                self._selected_clip = 0
                self._workspace["clip"] = {}
                self.workspaceChanged.emit()
            if result["action"] == "cleanup" and data.get("kind") == "recordings" and self._selected in data["deleted"]:
                self._selected = 0
                self._detail = recording_detail(None)
                self.detailChanged.emit()
            if result["action"] == "settingsSave":
                self.settingsChanged.emit()
            self.actionDone.emit(result["action"], result["data"])
            self.refresh()
        self.changed.emit()

    @Slot()
    def close(self):
        if self._closing:
            return
        self._closing = True
        self.update_timer.stop()
        self.update_startup.stop()
        self._update_cancel.set()
        self.cancelQr()
        self._status = "正在保存录播分段并停止媒体进程…"
        self.timer.stop()
        self.changed.emit()

        def stop_services():
            try:
                result = self.service.stop(fast=True)
                for renderer in tuple(self._tool_checks):
                    renderer.cancel()
            except Exception as exc:
                logging.exception("Qt Quick close failed")
                result = exc
            self._result.emit("close", result)

        threading.Thread(target=stop_services, name="quick-close", daemon=True).start()


def create_engine(bridge):
    QGuiApplication.setApplicationName(core.APP_NAME)
    QGuiApplication.setApplicationDisplayName(core.APP_NAME)
    QGuiApplication.setApplicationVersion(app_updates.VERSION)
    if sys.platform == "win32":
        # 本机 D3D11 flip 交换链会在快扩窗时补黑；OpenGL 可使用原生类背景刷补边。
        # basic 避免 OpenGL 调整尺寸时 GUI/渲染线程互等，后台 I/O 仍在工作线程。
        os.environ.setdefault("QSG_RENDER_LOOP", "basic")
        QQuickWindow.setGraphicsApi(QSGRendererInterface.OpenGL)
        # 由 DWM 合成，避免 Present 再次等待；不使用持续渲染线程动画。
        surface = QSurfaceFormat.defaultFormat()
        surface.setSwapInterval(0)
        QSurfaceFormat.setDefaultFormat(surface)
    engine = QQmlApplicationEngine()
    engine.ui_theme = UiTheme(bridge.db.path.parent / "appearance.json", engine)
    engine.ui_theme.error.connect(bridge.error)
    context = engine.rootContext()
    context.setContextProperty("uiTheme", engine.ui_theme)
    context.setContextProperty("bridge", bridge)
    context.setContextProperty("recordingModel", bridge.recordings)
    context.setContextProperty("taskModel", bridge.tasks)
    context.setContextProperty("songTaskModel", bridge.song_tasks)
    context.setContextProperty("roomModel", bridge.rooms)
    context.setContextProperty("clipModel", bridge.clips)
    context.setContextProperty("uploadModel", bridge.uploads)
    context.setContextProperty("artRoot", QUrl.fromLocalFile(str(Path(__file__).resolve().parents[3] / "assets" / "ui") + "/"))
    engine.load(QUrl.fromLocalFile(str(Path(__file__).resolve().parents[3] / "recordings.qml")))
    if not engine.rootObjects():
        raise RuntimeError("Qt Quick 界面加载失败")
    if sys.platform == "win32":
        import ctypes
        user = ctypes.WinDLL("user32", use_last_error=True)
        gdi = ctypes.WinDLL("gdi32", use_last_error=True)
        user.SetClassLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        user.SetClassLongPtrW.restype = ctypes.c_void_p
        gdi.CreateSolidBrush.argtypes = [ctypes.c_uint32]
        gdi.CreateSolidBrush.restype = ctypes.c_void_p
        gdi.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi.DeleteObject.restype = ctypes.c_int
        window = engine.rootObjects()[0]
        brushes = []

        def update_background():
            color = window.color()
            brush = gdi.CreateSolidBrush(color.red() | color.green() << 8 | color.blue() << 16)
            if not brush:
                raise ctypes.WinError(ctypes.get_last_error())
            ctypes.set_last_error(0)
            previous = user.SetClassLongPtrW(int(window.winId()), -10, brush)  # GCLP_HBRBACKGROUND
            error = ctypes.get_last_error()
            if not previous and error:
                gdi.DeleteObject(brush)
                raise ctypes.WinError(error)
            # Only delete our replaced brush; Windows owns the currently installed one.
            if brushes and previous == brushes[0]:
                gdi.DeleteObject(previous)
            brushes[:] = [brush]

        update_background()
        window.colorChanged.connect(update_background)
    return engine


def _instance_lock(data_path):
    lock = QLockFile(str(Path(data_path).resolve() / "streamclip.lock"))
    lock.setStaleLockTime(0)
    return lock if lock.tryLock(0) else None


def run():
    QQuickStyle.setStyle("Basic")
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon
    application = QApplication(sys.argv)
    application.setWindowIcon(QIcon(str(Path(__file__).resolve().parents[3] / "assets/ui/app-icon.png")))
    settings = core.Settings.load(core.runtime_root() / "data/config.json")
    lock = _instance_lock(settings.data_path)
    if lock is None:
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.warning(None, core.APP_NAME, "此数据目录已在使用或无法加锁，请检查已打开的窗口和目录写入权限。")
        return
    handler = RotatingFileHandler(settings.data_path / "logs/quick-ui.log", maxBytes=8*1024**2, backupCount=3, encoding="utf-8")
    logging.basicConfig(handlers=[handler], level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db = core.Database(settings.data_path / "app.db", reuse_connections=True)
    bridge = Bridge(settings, db, core.RecorderService(settings, db, queue.Queue()), settings_path=core.runtime_root() / "data/config.json")
    engine = create_engine(bridge)
    tray = QSystemTrayIcon(application.windowIcon(), application)
    if QSystemTrayIcon.isSystemTrayAvailable():
        tray.setToolTip(core.APP_NAME)
        tray.show()
        bridge.desktopNotification.connect(lambda message: tray.showMessage(core.APP_NAME, message))
        tray.activated.connect(lambda reason: engine.rootObjects()[0].requestActivate() if reason==QSystemTrayIcon.Trigger else None)
    bridge.closed.connect(application.quit)
    bridge.start()
    try:
        application.exec()
    finally:
        bridge.timer.stop()
        bridge.update_timer.stop()
        bridge.update_startup.stop()
        bridge._update_cancel.set()
        if not bridge._closing:
            bridge.service.stop()
            bridge._pool.shutdown(wait=True)
            bridge._network.shutdown(wait=True, cancel_futures=True)
        engine.deleteLater()
        logging.shutdown()
        if bridge._closing and (bridge.service.active_room_ids() or
                                any(thread.is_alive() for executor in (bridge.service.executor, bridge.service.asr_executor, bridge.service.control_executor, bridge._pool, bridge._network)
                                    for thread in executor._threads)):
            # After recorder data and managed children are settled, stalled
            # network threads must not keep the windowed process invisible.
            os._exit(0)
        db.close()
        lock.unlock()


if __name__ == "__main__":
    run()

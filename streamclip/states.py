"""SQLite workflow states and atomic transitions shared by workers and the UI."""

from enum import StrEnum
from sqlite3 import Connection


class State(StrEnum):
    label: str
    successors: frozenset[str]

    def __new__(cls, value: str, label: str, successors: str = ""):
        member = str.__new__(cls, value)
        member._value_ = value
        member.label = label
        member.successors = frozenset(successors.split())
        return member


SONG_TASK_KINDS = ("song_scan", "song_render")


class TaskState(State):
    QUEUED = "queued", "排队中", "running retry waiting complete success error cancelled"
    RUNNING = "running", "处理中", "queued retry waiting complete success error cancelled"
    RETRY = "retry", "重试中", "queued running cancelled error"
    WAITING = "waiting", "等待平台确认", "queued complete success error cancelled"
    COMPLETE = "complete", "已完成", "queued waiting error"
    SUCCESS = "success", "平台已确认", "queued waiting error"
    ERROR = "error", "失败", "queued waiting"
    CANCELLED = "cancelled", "已取消", "queued"


class RecordingState(State):
    STARTING = "starting", "准备中", "recording stopping recorded complete error"
    RECORDING = "recording", "录制中", "stopping recorded complete error"
    STOPPING = "stopping", "收尾中", "recorded complete error"
    RECORDED = "recorded", "待分析", "complete error"
    COMPLETE = "complete", "已完成", "error"
    ERROR = "error", "失败", "starting recorded complete"


class ClipState(State):
    PENDING = "pending", "待处理", "processing complete error"
    PROCESSING = "processing", "处理中", "complete error"
    COMPLETE = "complete", "已完成", "processing error"
    ERROR = "error", "失败", "processing"


class UploadState(State):
    # A receipt can arrive after restart, cancellation or a late platform review.
    PENDING = "pending", "待处理", "uploading processing success rejected visibility_mismatch error"
    UPLOADING = "uploading", "上传中", "submitting pending uncertain processing error"
    SUBMITTING = (
        "submitting",
        "提交中",
        "processing pending uncertain rejected visibility_mismatch success error",
    )
    PROCESSING = "processing", "处理中", "uncertain rejected visibility_mismatch success error"
    UNCERTAIN = "uncertain", "结果待核对", "processing rejected visibility_mismatch success error"
    REJECTED = "rejected", "已拒绝", "processing uncertain visibility_mismatch success error"
    VISIBILITY_MISMATCH = "visibility_mismatch", "可见性异常", "processing uncertain rejected success error"
    SUCCESS = "success", "平台已确认", "processing uncertain rejected visibility_mismatch error"
    ERROR = "error", "失败", "uploading processing uncertain rejected visibility_mismatch success"


class ClipReview(State):
    CANDIDATE = "candidate", "候选"
    FACT_CHECKED = "fact_checked", "待渲染"
    RENDERED = "rendered", "待封面"
    COVER_CHECKED = "cover_checked", "封面已检查"
    READY = "ready", "可投稿"
    MANUAL_REVIEW = "manual_review", "仅限私密投稿"
    APPROVED = "approved", "审核通过"
    REJECTED = "rejected", "已拒绝"
    PUBLISHED = "published", "已发布"


TABLES: dict[type[State], str] = {
    TaskState: "tasks",
    RecordingState: "recordings",
    ClipState: "clips",
    UploadState: "uploads",
}
LABEL_STATES: tuple[type[State], ...] = (*TABLES, ClipReview)
STATUS_LABELS = {state.value: state.label for entity in LABEL_STATES for state in entity}


def transition(
    conn: Connection,
    target: State,
    where: str,
    keys: tuple,
    assignments: str = "",
    values: tuple = (),
) -> int:
    """Check and write under one SQLite writer lock, including any accompanying fields."""
    states = type(target)
    table = TABLES[states]
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    for (stored,) in conn.execute(f"SELECT DISTINCT status FROM {table} WHERE {where}", keys):
        previous = next((state for state in states if state == stored), None)
        if previous is None:
            # Historic free-text rows stay readable and may be explicitly recovered.
            if target in {"queued", "error"}:
                continue
            raise ValueError(f"{table} 的历史状态 {stored!r} 需要先重试或标记失败")
        if previous != target and target not in previous.successors:
            raise ValueError(f"{table} 不支持从 {previous.label} 切换到 {target.label}")
    suffix = ", " + assignments if assignments else ""
    return conn.execute(f"UPDATE {table} SET status=?{suffix} WHERE {where}", (target, *values, *keys)).rowcount

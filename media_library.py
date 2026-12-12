"""SQLite-backed pages for large recording and clip libraries."""

from collections import Counter
import json


class LibraryPage(list):
    def __init__(self, rows, request, filters, ids, all_ids):
        super().__init__(rows)
        self.request = request
        self.filters = filters
        self.ids = ids
        self.all_ids = all_ids


class MediaCatalog:
    PAGE_SIZE = 200
    # Small libraries filter immediately in the existing Qt model.
    THRESHOLD = 600
    VISIBLE_CLIPS = """c.deleted=0 AND CASE WHEN c.review_status='rejected' AND json_valid(c.metadata_json)
                        THEN COALESCE(json_extract(c.metadata_json,'$.source'),'')!='heuristic' ELSE 1 END"""
    FINISHED = "r.deleted=0 AND r.status NOT IN ('starting','recording','stopping')"

    def __init__(self, db, kind, rooms, origin):
        self.db, self.kind = db, kind
        fields = """r.id,r.room_id,r.started_at,CASE WHEN json_valid(r.metadata_json)
                    THEN json_object('source_liver_uid', json_extract(r.metadata_json,'$.source_liver_uid'),
                                     'source_name', json_extract(r.metadata_json,'$.source_name')) END AS metadata_json"""
        if kind == "recordings":
            sql = f"SELECT {fields},json_array(r.id) AS ids FROM recordings r WHERE {self.FINISHED}"
        else:
            sql = f"""SELECT {fields},g.ids FROM recordings r JOIN
                      (SELECT c.recording_id,json_group_array(c.id) ids FROM clips c
                       WHERE {self.VISIBLE_CLIPS} GROUP BY c.recording_id) g ON r.id=g.recording_id"""
        with db._connect() as conn:
            groups = [(r["id"], origin(dict(r), rooms), json.loads(r["ids"])) for r in conn.execute(sql)]
        self.origins = {rid: source for rid, source, _ in groups}
        self.groups = {rid: ids for rid, _, ids in groups}
        self.all_ids = frozenset(item for _, _, ids in groups for item in ids)
        names = {s["streamerKey"]: s["streamerName"] for _, s, _ in sorted(groups, key=lambda group: max(group[2]))}
        counts = Counter(names.values())
        self.choices = [{"key": "", "label": "全部主播"}] + [
            {"key": key, "label": name + ("（" + key.split(":", 1)[1] + "）" if counts[name] > 1 and ":" in key else "")}
            for key, name in sorted(names.items(), key=lambda pair: (pair[1], pair[0]))]

    def page(self, request, format_row):
        streamer, day, limit = request
        if streamer and not any(item["key"] == streamer for item in self.choices):
            streamer = day = ""
        sources = [rid for rid, origin in self.origins.items() if not streamer or origin["streamerKey"] == streamer]
        days = sorted({self.origins[rid]["date"] for rid in sources}, key=lambda d: (d != "日期未知", d), reverse=True)
        if day not in days:
            day = ""
        sources = [rid for rid in sources if not day or self.origins[rid]["date"] == day]
        ids = frozenset(item for rid in sources for item in self.groups[rid]) if streamer or day else self.all_ids
        filters = {"streamer": streamer, "date": day, "streamers": self.choices, "dates": ["全部日期", *days],
                   "count": len(ids), "total": len(self.all_ids), "hasMore": len(ids) > limit}
        if self.kind == "recordings":
            sql = f"""SELECT r.id,r.id AS recording_id,r.title,r.status,r.duration,r.source_type,r.room_id,r.started_at,
                             r.error,r.task_id,r.transcript_path<>'' AS has_transcript,r.summary<>'' AS has_summary
                      FROM recordings r WHERE {self.FINISHED}"""
            source_column = "r.id"
        else:
            sql = f"SELECT c.id,c.recording_id,c.title,c.status,c.start_time,c.end_time FROM clips c WHERE {self.VISIBLE_CLIPS}"
            source_column = "c.recording_id"
        params = []
        if streamer or day:
            sql += f" AND {source_column} IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sources))
        with self.db._connect() as conn:
            rows = [format_row(row, self.origins[row["recording_id"]])
                    for row in conn.execute(sql + " ORDER BY id DESC LIMIT ?", [*params, limit])
                    if row["id"] in ids and row["recording_id"] in self.origins]
        return LibraryPage(rows, request, filters, ids, self.all_ids)

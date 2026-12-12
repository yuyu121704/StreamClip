import json

import pytest

import app
from hikami_glossary import Discoverer


@pytest.mark.unit
def test_recommendations_are_distinct_recording_corrections(tmp_path):
    db = app.Database(tmp_path / "terms.db")
    store = db.glossary
    store.upsert("", "水松绿", "小松绿")
    item = {"term": "小棕绿", "canonical": "小松绿"}
    candidate = store.upsert_candidate("88", "1", item)
    store.upsert_candidate("88", "1", item)
    store.upsert_candidate("88", "2", {**item, "term": "晓松绿"})
    assert not store.candidates("88", "recommended")
    assert Discoverer(store, pytest.fail, print).review("88") == 0
    for session in ("2", "3", "2", "1"):
        store.upsert_candidate("88", session, item)
        for term, canonical in (("同名", "同名"), ("原文", "原 文！"), ("水松绿", "其他写法")):
            store.upsert_candidate("88", session, {"term": term, "canonical": canonical})
    assert len(store.candidates("88")) == 5
    assert [(r["id"], r["session_count"]) for r in store.candidates("88", "recommended")] == [(candidate, 3)]

    def review(prompt, system):
        assert [r["id"] for r in json.loads(prompt.split("\n\n")[-1])] == [candidate]
        return json.dumps([{"id": candidate, "canonical": "小松绿", "confidence": 0.9}])

    assert Discoverer(store, review, print).review("88") == 1
    store.approve("88", [candidate])
    assert not store.candidates("88", "recommended") and len(store.candidates("88", "all")) == 5


@pytest.mark.unit
def test_recommendations_preserve_spoken_nicknames(tmp_path):
    store = app.Database(tmp_path / "aliases.db").glossary
    for session in ("21", "22"):
        for term, canonical, reason in (
            ("老头环", "艾尔登法环", "常用简称"),
            ("星露谷", "星露谷物语", "正在说这个游戏"),
            ("邦多利", "BanG Dream!", "指向这个企划"),
            ("苏巴恰", "Super Chat", "感谢付费留言时音近误识别"),
        ):
            store.upsert_candidate("88", session, {"term": term, "canonical": canonical, "reason": reason})
    assert [r["term"] for r in store.candidates("88", "recommended")] == ["苏巴恰"]
    assert len(store.candidates("88")) == 4


@pytest.mark.unit
def test_discovery_requires_a_real_source_spelling(tmp_path):
    store = app.Database(tmp_path / "discovery.db").glossary
    items = [{"term": term, "canonical": canonical} for term, canonical in (
        ("小松绿", "小松绿"), ("编造", "名字"), ("00:00", "零点"), ("头文字d", "头文字D"),
    )]
    discoverer = Discoverer(store, lambda *_: json.dumps({"items": items}), print)
    assert discoverer.discover("88", "5", [{"start": 0, "text": "小松绿在说头文字d"}]) == 1
    assert [r["term"] for r in store.candidates("88")] == ["头文字d"]

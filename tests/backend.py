"""Offline end-to-end checks for the original public API."""

import time

from streamclip.recording_files import recording_sidecar

from app import (
    Any, AudioTypeDetector, BilibiliUploader, Callable, DEFAULT_PUBLISH_TAGS, DashScopeTranscriber,
    Database, FFmpeg, Image, Path, QWEN3_FILETRANS_MODEL, QWEN_AUDIO_FILETRANS_MODEL,
    REFERENCE_FONT_PRESET, RENDER_SETTING_FIELDS, RecorderService, SECRET_SETTING_FIELDS,
    SENSEVOICE_MODEL, Settings, _audio_type_for_interval, _bili_packet, _normalize_language,
    _normalize_tag_list, _redact_secret, _split_subtitle_cues, _split_text, asdict,
    asr_timeline_signature, ass_color, bilibili_visibility_flag, build_clip_srt,
    build_cloud_non_speech_intervals, build_dashscope_submit_body, build_markdown_recap,
    build_publish_description, build_publish_package, build_srt_from_segments,
    choose_representative_timestamp, classify_audio_frame, clip_render_signature,
    convert_bilibili_danmaku, cookie_to_netscape, corrected_segments, danmaku_stats,
    dashscope_language_hint_limit, dashscope_model_capabilities, dashscope_request_mode,
    decrypt_cookie, encrypt_cookie, enrich_highlights_for_publish, export_static_recap_bundle,
    extract_dashscope_audio_events, extract_dashscope_content_metrics, find_dashscope_result_url,
    font_family_name, hashlib, heuristic_highlights, infer_text_language, iter_bili_packets, json,
    math, normalize_audio_intervals, normalize_audio_type, normalize_clip_bounds,
    normalize_danmaku_events, normalize_dashscope_model, normalize_emotion, normalize_font_name,
    normalize_hex_color, normalize_highlights, normalize_publish_visibility, normalize_speaker_count,
    now_text, os, parse_danmaku_message, parse_dashscope_transcription, parse_language_hints,
    parse_rich_audio_text, parse_silencedetect_output, parse_timecode, queue, re,
    remap_trimmed_intervals, remap_trimmed_segments, render_filename, replace, replay_source_id,
    review_flags_for_candidate, score_event_completeness, select_publish_candidates, split_cover_text,
    suggest_event_title, summarize_speakers, tempfile, text_display_units, threading, urllib,
    validate_range, validate_replay_url, wave, write_json_atomic, zlib,
)


def run_self_test() -> None:
    from update_test import run as check_updates
    check_updates()
    from security_test import run as check_credential_protection
    check_credential_protection()
    from danmaku_test import run as check_danmaku_connection
    check_danmaku_connection()
    resource_dir = Path(__file__).resolve().parents[1]
    for name in ("wallpaper-day.png", "wallpaper-night.png", "app-icon-source.png"):
        with Image.open(resource_dir / "assets" / "ui" / name) as artwork:
            assert artwork.format == "PNG" and min(artwork.size) >= 512
            artwork.verify()
    assert "17e30777bc34fc12652df107c84502a9f85d0679" in (resource_dir / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert hashlib.sha256((resource_dir / "licenses" / "hikami-go-LICENSE").read_text(encoding="utf-8").encode("utf-8")).hexdigest() == "e57f1c320b8cf8798a7d2ff83a6f9e06a33a03585f6e065fea97f1d86db84052"
    assert parse_timecode("01:02:03.5") == 3723.5
    assert normalize_hex_color("123456", "#FFFFFF") == "#123456"
    assert normalize_hex_color("#12zz56", "#FFFFFF") == "#FFFFFF"
    assert normalize_publish_visibility("公开") == "public"
    assert normalize_publish_visibility("私密") == "self"
    assert bilibili_visibility_flag("public") == 0 and bilibili_visibility_flag("self") == 1
    assert ass_color("#123456") == "&H00563412"
    assert render_filename("标题'逗号,分号;括号[x]%#&=") == "标题_逗号_分号_括号_x_____"
    assert normalize_font_name("  Arial   ") == "Arial"
    assert normalize_font_name("bad,font") == "Microsoft YaHei"
    assert normalize_font_name("bad='value'") == "Microsoft YaHei"
    assert normalize_font_name("bad\x00value") == "Microsoft YaHei"
    system_font = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
    if system_font.is_file():
        assert font_family_name(system_font) == "Arial"
    cover_source = "这是一个很长的中文标题，用来测试自动换行不会丢失字符。"
    cover_lines = split_cover_text(cover_source)
    assert len(cover_lines) == 2
    assert "".join(cover_lines).replace(" ", "") == cover_source.replace(" ", "")
    assert split_cover_text("主动回消息\n简直纯纯暗恋") == ["主动回消息", "简直纯纯暗恋"]
    assert split_cover_text("第一行\r\n第二行\n第三行") == ["第一行", "第二行 第三行"]
    assert split_cover_text("\n   \n") == []
    assert split_cover_text("短标题") == ["短标题"]
    assert split_cover_text("什么才算小众歌这门槛也太高了吧") == ["什么才算小众歌", "这门槛也太高了吧"]
    assert split_cover_text("上海国际电影节金爵奖") == ["上海国际电影节金爵奖"]
    assert split_cover_text("唱到这里，结果忘词了") == ["唱到这里，", "结果忘词了"]
    assert split_cover_text("第一行\n第二行", 1) == ["第一行 第二行"]
    assert normalize_highlights([{"start": 0, "end": 5, "cover_text": "场景\n结果"}], 10)[0]["cover_text"] == "场景\n结果"
    assert enrich_highlights_for_publish(
        [{"start": 0, "end": 5, "title": "标题", "cover_text": "场景\n结果"}],
        {"duration": 10, "source_id": "test"}, [], [], Settings(),
    )[0]["cover_text"] == "场景\n结果"
    assert normalize_clip_bounds(100, 110, 600) == (82.5, 127.5)
    event_segments = [
        {"start": 100, "end": 112, "text": "为什么要挑战这个？"},
        {"start": 112, "end": 130, "text": "结果最后终于成功了，哈哈！"},
    ]
    completeness = score_event_completeness(90, 150, event_segments, [{"offset": 120, "text": "哈哈"}], 600)
    assert 0.3 < completeness <= 1.0
    clean_candidate = {"start": 90, "end": 150, "title": "挑战成功", "reason": "结果反转", "score": 80}
    assert "fact_evidence_missing" not in review_flags_for_candidate(clean_candidate, event_segments, [], {"source_id": "stream-1"}, completeness)
    risky_candidate = {"start": 90, "end": 150, "title": "不要剪辑我的手机号", "reason": "请勿传播"}
    risky_flags = review_flags_for_candidate(risky_candidate, event_segments, [], {"source_id": "stream-1"}, completeness)
    assert "do_not_publish" in risky_flags and "privacy" in risky_flags
    pool = [{"start": index * 60, "end": index * 60 + 20, "title": str(index), "score": 100 - index} for index in range(10)]
    picked_a = select_publish_candidates(pool, 5, 0.35, 0.10, 42)
    picked_b = select_publish_candidates(pool, 5, 0.35, 0.10, 42)
    assert [item["title"] for item in picked_a] == [item["title"] for item in picked_b]
    assert "挑战" in suggest_event_title(event_segments, 90, 150)
    assert 100 <= choose_representative_timestamp(90, 150, event_segments, [{"offset": 120, "text": "好耶"}]) <= 130
    subtitle_segments = [
        {"start": 0.5, "end": 2.0, "text": "前段", "speaker_id": 1, "language": "zh"},
        {"start": 2.5, "end": 5.0, "text": "后段", "speaker_id": 2},
        {"start": 8.0, "end": 7.0, "text": "无效"},
    ]
    clip_srt = build_clip_srt(subtitle_segments, 1.0, 4.0)
    assert "00:00:00,000 --> 00:00:01,000" in clip_srt
    assert "00:00:01,500 --> 00:00:03,000" in clip_srt
    assert "说话人" not in clip_srt and "\n" in clip_srt
    assert "后段" in clip_srt
    sentence_segment = {"start": 10, "end": 24, "text": "先说第一句话，再说第二句话。最后一句！", "words": [
        {"start": 10, "end": 10.5, "text": "先说"},
        {"start": 11.1, "end": 11.5, "text": "第一"},
        {"start": 11.5, "end": 12, "text": "句话", "punctuation": "，"},
        {"start": 14, "end": 15, "text": "再说"},
        {"start": 15, "end": 17, "text": "第二句话", "punctuation": "。"},
        {"start": 20, "end": 23, "text": "最后一句", "punctuation": "！"},
    ]}
    sentence_before = json.dumps(sentence_segment, ensure_ascii=False)
    assert build_clip_srt([sentence_segment], 11, 21) == (
        "1\n00:00:00,000 --> 00:00:01,000\n先说第一句话，\n\n"
        "2\n00:00:03,000 --> 00:00:06,000\n再说第二句话。\n\n"
        "3\n00:00:09,000 --> 00:00:10,000\n最后一句！\n"
    )
    assert build_clip_srt([sentence_segment], 12, 14) == ""
    assert build_clip_srt([sentence_segment], 14, 17) == "1\n00:00:00,000 --> 00:00:03,000\n再说第二句话。\n"
    assert build_clip_srt([sentence_segment], 11, 21, [("第一句话", "小松绿Viridis"), ("再说第二句话", "再见")]) == (
        "1\n00:00:00,000 --> 00:00:01,000\n先说小松绿Viridis，\n\n"
        "2\n00:00:03,000 --> 00:00:06,000\n再见。\n\n"
        "3\n00:00:09,000 --> 00:00:10,000\n最后一句！\n"
    )
    split_name = {"text": "啊" * 17 + "水松绿来了小岁岁", "start": 0, "end": 10}
    fixed = build_clip_srt([split_name], 0, 10, [("水松绿", "小松绿"), ("小岁", "小岁岁")])
    assert "".join(block.splitlines()[2] for block in fixed.split("\n\n")) == "啊" * 17 + "小松绿来了小岁岁"
    assert json.dumps(sentence_segment, ensure_ascii=False) == sentence_before
    assert sentence_segment["text"] in build_srt_from_segments([sentence_segment])
    paused = {"text": "前一句 后一句", "words": [{"start": 1, "end": 2, "text": "前一句"}, {"start": 4, "end": 5, "text": "后一句"}]}
    assert _split_subtitle_cues(paused, 0, 6) == [{"start": 1, "end": 2, "text": "前一句"}, {"start": 4, "end": 5, "text": "后一句"}]
    for invalid_words in (None, 5, {}, [None], sentence_segment["words"][:1], [{"text": "先说", "start": float("nan"), "end": 12}], [{"text": "不匹配", "start": 10, "end": 12}]):
        estimated = _split_subtitle_cues(dict(sentence_segment, words=invalid_words), 10, 24)
        assert [cue["text"] for cue in estimated] == ["先说第一句话，", "再说第二句话。", "最后一句！"]
        assert estimated[0]["start"] == 10 and estimated[-1]["end"] == 24
        assert all(left["end"] <= right["start"] for left, right in zip(estimated, estimated[1:], strict=False))
    for long_text in ("这是一段没有标点的很长字幕需要逐句显示" * 3, "测" * 18 + "。", "English subtitles must keep every word when a long sentence needs several short cues."):
        short_cues = _split_subtitle_cues({"text": long_text}, 0, 30)
        assert "".join("".join(cue["text"].split()) for cue in short_cues) == "".join(long_text.split())
        assert len(short_cues) > 1 or len(long_text) == 19
        assert all(any(character.isalnum() for character in cue["text"]) for cue in short_cues)
        assert all(text_display_units(cue["text"]) <= 19 for cue in short_cues)
    assert [cue["text"] for cue in _split_subtitle_cues({"text": '数值3.14，时间12:30。她说“好！”\n下一句。'}, 0, 10)] == ['数值3.14，', '时间12:30。', '她说“好！”', '下一句。']
    signature_settings = Settings(base_dir=tempfile.mkdtemp(prefix="liveclip-render-signature-"))
    signature_a = clip_render_signature(signature_settings)
    legacy_render_payload = {name: getattr(signature_settings, name) for name in RENDER_SETTING_FIELDS}
    legacy_signature = hashlib.sha256(json.dumps(legacy_render_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:20]
    assert signature_a != legacy_signature
    legacy_render_payload["render_version"] = 5
    assert signature_a != hashlib.sha256(json.dumps(legacy_render_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:20]
    signature_settings.subtitle_color = "#00FF00"
    assert clip_render_signature(signature_settings) != signature_a
    signature_font = Path(signature_settings.base_dir) / "font.ttf"
    signature_font.write_bytes(b"a")
    signature_settings.render_font_path = str(signature_font)
    signature_b = clip_render_signature(signature_settings)
    signature_font.write_bytes(b"ab")
    assert clip_render_signature(signature_settings) != signature_b
    assert validate_replay_url("BV1xx411c7mD").startswith("https://www.bilibili.com/video/")
    assert replay_source_id("https://www.bilibili.com/video/BV1xx411c7mD?p=1") == "BV1XX411C7MD"
    normalized_confidence = normalize_highlights([{"start": 1, "end": 3, "confidence": 0.8}], 10)
    assert normalized_confidence[0]["confidence"] == 0.8 and "score" not in normalized_confidence[0]
    try:
        validate_replay_url("https://example.com/video")
    except ValueError:
        pass
    else:
        raise AssertionError("non-Bilibili replay URL accepted")
    protected = encrypt_cookie("SESSDATA=test; bili_jct=csrf")
    assert protected.startswith("dpapi:") and "SESSDATA" not in protected
    assert decrypt_cookie(protected) == "SESSDATA=test; bili_jct=csrf"
    assert "SESSDATA\ttest" in cookie_to_netscape("SESSDATA=test; bili_jct=csrf")
    with tempfile.TemporaryDirectory(prefix="liveclip-config-secret-") as folder:
        folder = str(Path(folder).resolve())
        config_path = Path(folder) / "config.json"
        secret_settings = Settings(base_dir=folder, bili_cookie="SESSDATA=private; bili_jct=csrf")
        secret_settings.render_font_name = "Arial"
        secret_settings.subtitle_color = "#123456"
        secret_settings.subtitle_margin_l = 42
        secret_settings.subtitle_margin_r = 54
        secret_settings.cover_position = "bottom_center"
        secret_settings.uploader_uid = "uploader-1"
        secret_settings.download_account_id = 8
        secret_settings.publish_account_id = 9
        secret_settings.dashscope_api_key = "offline-asr-key"
        secret_settings.llm_api_key = "offline-ai-key"
        secret_settings.brave_api_key = "offline-brave-key"
        secret_settings.tavily_api_key = "offline-tavily-key"
        secret_settings.candidate_top_fraction = 0.4
        secret_settings.recordings_dir = str(Path(folder) / "recorded-media")
        secret_settings.clips_dir = str(Path(folder) / "published-clips")
        secret_settings.publish_visibility = "public"
        secret_settings.save(config_path)
        raw_config = config_path.read_text(encoding="utf-8")
        assert '"bili_cookie": ""' in raw_config and "SESSDATA=private" not in raw_config
        for name in SECRET_SETTING_FIELDS:
            assert getattr(secret_settings, name) not in raw_config
            assert json.loads(raw_config)[name].startswith("dpapi:")
        loaded_settings = Settings.load(config_path)
        assert all(getattr(loaded_settings, name) == getattr(secret_settings, name) for name in SECRET_SETTING_FIELDS)
        assert loaded_settings.bili_cookie == "SESSDATA=private; bili_jct=csrf"
        assert loaded_settings.settings_version == 12 and loaded_settings.render_font_name == "Arial"
        assert loaded_settings.subtitle_color == "#123456" and loaded_settings.cover_position == "bottom_center"
        assert loaded_settings.subtitle_margin_l == 42 and loaded_settings.subtitle_margin_r == 54
        assert loaded_settings.clip_min_duration == 45 and loaded_settings.clip_max_duration == 240
        assert loaded_settings.uploader_uid == "uploader-1" and loaded_settings.candidate_top_fraction == 0.4
        assert loaded_settings.publish_interval_seconds == 0
        assert loaded_settings.publish_visibility == "public"
        assert loaded_settings.recordings_path == Path(folder) / "recorded-media"
        assert loaded_settings.clips_path == Path(folder) / "published-clips"
        assert loaded_settings.recordings_path.is_dir() and loaded_settings.clips_path.is_dir()
        assert (Path(folder) / "fonts").is_dir()
        publish_legacy_path = Path(folder) / "legacy-publish.json"
        publish_legacy_values = json.loads(raw_config)
        publish_legacy_values.update(settings_version=10, default_tid=17, default_tags="旧标签", default_desc="旧固定简介")
        publish_legacy_path.write_text(json.dumps(publish_legacy_values), encoding="utf-8")
        publish_migrated = Settings.load(publish_legacy_path)
        assert asdict(publish_migrated) == dict(asdict(loaded_settings), publish_visibility="self"), "publishing migration changed unrelated settings"
        publish_migrated.save(publish_legacy_path)
        assert not {"default_tid", "default_tags", "default_desc"} & json.loads(publish_legacy_path.read_text(encoding="utf-8")).keys()
        legacy_removed_settings = {
            "notify_enabled": True, "notify_events": "*",
            "notify_webhook_url": "https://unused.example/webhook",
            "notify_bark_url": "https://unused.example/bark",
            "notify_serverchan_url": "https://unused.example/serverchan",
            "archive_enabled": True, "archive_backend": "webdav",
            "archive_webdav_url": "https://unused.example/archive",
            "archive_webdav_user": "archive-check", "archive_webdav_password": "archive-check-password",
            "archive_rclone_path": "unused-rclone", "archive_rclone_remote": "unused:clips",
            "archive_after_upload": True, "archive_delete_local": True,
            "api_enabled": True, "api_host": "0.0.0.0", "api_port": "invalid-old-port", "api_token": "local-api-check-token",
        }
        config_path.write_text(json.dumps({**json.loads(raw_config), **legacy_removed_settings}), encoding="utf-8")
        removed_settings = Settings.load(config_path)
        assert asdict(removed_settings) == asdict(loaded_settings), "removing retired settings changed unrelated settings"
        removed_settings.save(config_path)
        assert not legacy_removed_settings.keys() & json.loads(config_path.read_text(encoding="utf-8")).keys()
        invalid_config = Path(folder) / "invalid.json"
        invalid_config.write_text(json.dumps({"base_dir": str(folder), "render_font_name": "bad,font", "subtitle_color": "oops", "subtitle_font_size": 999, "cover_position": "invalid"}), encoding="utf-8")
        normalized = Settings.load(invalid_config)
        assert normalized.render_font_name == REFERENCE_FONT_PRESET and normalized.subtitle_color == "#FFFFFF"
        assert normalized.subtitle_font_size == 240 and normalized.cover_position == "reference"
        legacy_path = Path(folder) / "legacy-render.json"
        legacy_values = {
            "base_dir": folder, "settings_version": 8, "subtitle_font_size": 32,
            "subtitle_outline_width": 2, "subtitle_margin_v": 36, "cover_font_size": 68,
            "cover_accent_color": "#ffd54f", "cover_outline_color": "#000000",
            "cover_outline_width": 6, "cover_shadow_x": 3, "cover_shadow_y": 3,
            "cover_position": "top_left", "publish_visibility": "public",
            "recordings_dir": str(Path(folder) / "recorded-media"), "llm_model": "user-choice",
        }
        legacy_path.write_text(json.dumps(legacy_values), encoding="utf-8")
        migrated = Settings.load(legacy_path)
        defaults = Settings()
        assert all(getattr(migrated, name) == getattr(defaults, name) for name in RENDER_SETTING_FIELDS)
        assert migrated.recordings_dir == legacy_values["recordings_dir"]
        assert migrated.publish_visibility == "self" and migrated.llm_model == "user-choice"
        migrated.save(legacy_path)
        reloaded = Settings.load(legacy_path)
        assert reloaded.settings_version == 12
        assert all(getattr(reloaded, name) == getattr(migrated, name) for name in RENDER_SETTING_FIELDS)
        legacy_values.update({
            "render_font_name": "Arial", "subtitle_font_size": 40, "subtitle_outline_width": 4,
            "subtitle_margin_v": 48, "subtitle_margin_l": 40, "subtitle_margin_r": 50,
            "cover_font_size": 80, "cover_position": "bottom_center", "cover_accent_color": "#123456",
        })
        legacy_path.write_text(json.dumps(legacy_values), encoding="utf-8")
        custom_migrated = Settings.load(legacy_path)
        assert custom_migrated.render_font_name == "Arial" and custom_migrated.subtitle_font_size == 100
        assert custom_migrated.subtitle_outline_width == 10 and custom_migrated.subtitle_margin_v == 120
        assert custom_migrated.subtitle_margin_l == 100 and custom_migrated.subtitle_margin_r == 125
        assert custom_migrated.cover_font_size == 80 and custom_migrated.cover_position == "bottom_center"
        assert custom_migrated.cover_accent_color == "#123456"
        custom_migrated.save(legacy_path)
        assert Settings.load(legacy_path).subtitle_font_size == 100
        legacy_values.update({
            "settings_version": 9, "render_font_name": "Microsoft YaHei",
            "render_font_path": "", "cover_font_size": 102, "cover_position": "reference",
        })
        legacy_path.write_text(json.dumps(legacy_values), encoding="utf-8")
        calibrated = Settings.load(legacy_path)
        assert calibrated.render_font_name == REFERENCE_FONT_PRESET and calibrated.cover_font_size == 103
        assert calibrated.subtitle_font_size == 40 and calibrated.subtitle_margin_v == 48
        assert calibrated.cover_accent_color == "#123456" and calibrated.publish_visibility == "self"
        legacy_values["render_font_path"] = "fonts/user-choice.ttf"
        legacy_path.write_text(json.dumps(legacy_values), encoding="utf-8")
        imported = Settings.load(legacy_path)
        assert imported.render_font_name == "Microsoft YaHei" and imported.render_font_path == "fonts/user-choice.ttf"
        assert imported.cover_font_size == 102
    description_record = {
        "title": "谁是厂长？", "source_type": "live", "started_at": "2026-09-03 21:10:00",
        "metadata_json": json.dumps({"live_started_at": "2026-09-03 21:03:19"}),
    }
    assert build_publish_description(description_record, 7420, 7527, "犬绒Mofu", "发现对方主动回消息。") == (
        "直播切片\n发现对方主动回消息。\n\n来源：犬绒Mofu 直播《谁是厂长？》\n"
        "直播开始时间：2026-09-03 21:03:19\n\n切片时间：02:03:40 - 02:05:27（原视频开始后第123分钟）"
    )
    for invalid_metadata in ("{}", "{invalid", "[]", '{"live_started_at":"0000-00-00 00:00:00"}'):
        description_record["metadata_json"] = invalid_metadata
        value = build_publish_description(description_record, 86390, 86420, "测试主播", summary="片段摘要")
        assert "录制开始时间：2026-09-03 21:10:00" in value and "直播开始时间" not in value
        assert "23:59:50 - 24:00:20" in value and "片段摘要" in value
    description_record["started_at"] = "invalid"
    assert "开始时间" not in build_publish_description(description_record, 0, 60)
    description_record["started_at"] = "2026-09-08 12:00:00"
    for source_type, label in (("local", "本地媒体"), ("replay", "回放")):
        description_record["source_type"] = source_type
        value = build_publish_description(description_record, 60, 120, "实际主播", summary="真实内容")
        assert f"来源：实际主播 {label}《谁是厂长？》" in value
        assert "2026-09-08" not in value and "00:01:00 - 00:02:00" in value
    assert _normalize_tag_list(DEFAULT_PUBLISH_TAGS, "AI切片") == ["直播切片", "虚拟主播", "VUP", "AI切片"]
    assert _normalize_tag_list(DEFAULT_PUBLISH_TAGS, "本地媒体") == ["直播切片", "虚拟主播", "VUP", "AI切片"]
    assert _normalize_tag_list(["直播切片", "主播 Name", "直播切片"]) == ["直播切片", "主播 Name"]
    assert _normalize_tag_list("直播切片,主播 Name") == ["直播切片", "主播 Name"]
    silence_map = parse_silencedetect_output(
        "[silencedetect] silence_start: 0\n[silencedetect] silence_end: 1.200 | silence_duration: 1.200\n[silencedetect] silence_start: 4.000\n[silencedetect] silence_end: 5.000 | silence_duration: 1.000",
        8.0,
        -35.0,
        0.8,
        0.1,
    )
    assert silence_map["silences"] == [{"start": 0.0, "end": 1.2, "duration": 1.2}, {"start": 4.0, "end": 5.0, "duration": 1.0}]
    assert silence_map["speech_intervals"] == [{"start": 1.1, "end": 4.1}, {"start": 4.9, "end": 8.0}]
    glossary_result, glossary_report = corrected_segments([{"text": "初音未来和miku"}], [{"term": "miku", "canonical": "初音未来", "category": "人名", "enabled": 1}])
    assert glossary_report["changed_segments"] == 1 and glossary_result[0]["text"] == "初音未来和初音未来"
    assert normalize_dashscope_model("") == "fun-asr"
    assert normalize_dashscope_model("fun-asr-multilingual") == "fun-asr-mtl"
    assert normalize_dashscope_model("qwen-asr") == QWEN3_FILETRANS_MODEL
    assert normalize_dashscope_model("qwen3-asr-flash-filetrans") == QWEN3_FILETRANS_MODEL
    assert normalize_dashscope_model("qwen-audio-3.0-asr-flash-filetrans") == QWEN_AUDIO_FILETRANS_MODEL
    assert normalize_dashscope_model("sensevoice") == SENSEVOICE_MODEL
    assert dashscope_request_mode(QWEN3_FILETRANS_MODEL) == "file_url"
    assert dashscope_request_mode(QWEN_AUDIO_FILETRANS_MODEL) == "file_urls"
    assert dashscope_language_hint_limit("fun-asr") == 1
    assert dashscope_language_hint_limit(QWEN_AUDIO_FILETRANS_MODEL) == 4
    assert dashscope_language_hint_limit(QWEN3_FILETRANS_MODEL) == 1
    capabilities = dashscope_model_capabilities("fun-asr-mtl")
    assert capabilities["multilingual"] and capabilities["speaker_diarization"] and capabilities["singing_recognition"] and capabilities["noise_rejection"]
    assert normalize_speaker_count(1) == 2 and normalize_speaker_count(101) == 100
    assert parse_language_hints("zh, en；ja ko 自动") == ["zh", "en", "ja", "ko"]
    assert parse_language_hints("中文 英语 日语") == ["zh", "en", "ja"]
    assert _normalize_language("英语") == "en"
    assert infer_text_language("hello world") == "en"
    assert infer_text_language("你好世界") == "zh"
    assert infer_text_language("你好 hello") == "mixed"
    assert normalize_emotion("fear") == "fearful" and normalize_emotion("惊讶") == "surprised"
    assert "secret" not in _redact_secret("Authorization: Bearer secret", "secret")
    cloud_settings = Settings(base_dir=tempfile.mkdtemp(prefix="liveclip-settings-"))
    cloud_settings.dashscope_language_hints = "zh,en,ja"
    cloud_settings.dashscope_speaker_count = 3
    cloud_settings.dashscope_vocabulary_id = "vocab-1"
    cloud_body = build_dashscope_submit_body(cloud_settings, "oss://example/audio.wav")
    assert cloud_body["model"] == "fun-asr"
    assert cloud_body["input"]["file_urls"] == ["oss://example/audio.wav"]
    assert cloud_body["parameters"]["language_hints"] == ["zh"]
    assert cloud_body["parameters"]["diarization_enabled"] is True
    assert cloud_body["parameters"]["speaker_count"] == 3
    assert cloud_body["parameters"]["vocabulary_id"] == "vocab-1"
    assert "audio_event_detection_enabled" not in cloud_body["parameters"]
    qwen_settings = Settings(base_dir=tempfile.mkdtemp(prefix="liveclip-qwen-"))
    qwen_settings.dashscope_model = QWEN_AUDIO_FILETRANS_MODEL
    qwen_settings.dashscope_language_hints = "zh,en,ja,ko,fr"
    qwen_settings.dashscope_speaker_count = 4
    qwen_body = build_dashscope_submit_body(qwen_settings, "oss://example/audio.wav")
    assert qwen_body["input"]["file_urls"] == ["oss://example/audio.wav"]
    assert qwen_body["parameters"]["language_hints"] == ["zh", "en", "ja", "ko"]
    assert qwen_body["parameters"]["diarization_enabled"] is True
    assert qwen_body["parameters"]["speaker_count"] == 4
    assert "vocabulary_id" not in qwen_body["parameters"]
    qwen3_settings = Settings(base_dir=tempfile.mkdtemp(prefix="liveclip-qwen3-"))
    qwen3_settings.dashscope_model = "qwen3-asr-flash-filetrans"
    qwen3_settings.dashscope_language_hints = "zh,en,ja"
    qwen3_settings.dashscope_diarization_enabled = True
    qwen3_body = build_dashscope_submit_body(qwen3_settings, "oss://example/audio.wav")
    assert qwen3_body["input"]["file_url"] == "oss://example/audio.wav"
    assert "file_urls" not in qwen3_body["input"]
    assert qwen3_body["parameters"]["language"] == "zh"
    assert qwen3_body["parameters"]["enable_itn"] is False
    assert qwen3_body["parameters"]["enable_words"] is True
    assert "diarization_enabled" not in qwen3_body["parameters"]
    assert find_dashscope_result_url({"output": {"result": {"transcription_url": "https://result/qwen3.json"}}}) == "https://result/qwen3.json"
    sense_settings = Settings(base_dir=tempfile.mkdtemp(prefix="liveclip-sensevoice-"))
    sense_settings.dashscope_model = "sensevoice-v1"
    sense_settings.dashscope_diarization_enabled = True
    sense_body = build_dashscope_submit_body(sense_settings, "https://example/audio.wav")
    assert sense_body["input"]["file_urls"] == ["https://example/audio.wav"]
    assert "diarization_enabled" not in sense_body["parameters"]
    asr_result = parse_dashscope_transcription(
        {
            "transcripts": [
                {
                    "channel_id": 0,
                    "language": "zh",
                    "sentences": [
                        {"begin_time": 1200, "end_time": 2500, "text": "你好", "speaker_id": 1, "emotion": "happy", "words": [{"begin_time": 1200, "end_time": 1600, "text": "你"}, {"begin_time": 1600, "end_time": 2500, "text": "好"}]},
                        {"begin_time": 3000, "end_time": 4200, "text": "hello", "speaker_id": "spk-2", "language": "en", "emotion": "surprised"},
                    ],
                }
            ]
        },
        10,
        [{"start": 0, "end": 2, "audio_type": "speech", "confidence": 0.9}],
    )
    assert len(asr_result) == 2 and asr_result[0]["start"] == 1.2
    assert asr_result[0]["speaker_id"] == 1 and asr_result[1]["language"] == "en"
    assert asr_result[0]["audio_type"] == "speech"
    assert asr_result[0]["emotion"] == "happy" and len(asr_result[0]["words"]) == 2
    assert asr_result[1]["emotion"] == "surprised"
    assert asr_result[0]["language_source"] == "dashscope"
    words_only = parse_dashscope_transcription(
        {"transcripts": [{"sentences": [{"begin_time": 0, "end_time": 1000, "words": [{"begin_time": 0, "end_time": 500, "text": "hello "}, {"begin_time": 500, "end_time": 1000, "text": "world"}]}]}]},
        2,
    )
    assert words_only[0]["text"] == "hello world"
    clean_rich, rich_type, rich_events, rich_emotions = parse_rich_audio_text("<|Speech|>你好<|/Speech|><|BGM|>song<|/BGM|><|HAPPY|>")
    assert clean_rich == "你好 song" and rich_type == "speech"
    assert rich_events == ["speech", "music"] and rich_emotions == ["happy"]
    rich_result = parse_dashscope_transcription(
        {"transcripts": [{"sentences": [{"begin_time": 0, "end_time": 2000, "text": "<|BGM|>歌曲<|/BGM|>"}]}]},
        3,
    )
    assert rich_result[0]["text"] == "歌曲" and rich_result[0]["audio_type"] == "music"
    assert rich_result[0]["audio_events"] == ["music"]
    plain_rich_result = parse_dashscope_transcription(
        {"transcripts": [{"sentences": [{"begin_time": 0, "end_time": 2000, "text": "<|BGM|>歌曲<|/BGM|>"}]}]},
        3,
        include_rich_events=False,
    )
    assert plain_rich_result[0]["text"] == "歌曲" and plain_rich_result[0]["audio_type"] == "speech"
    rich_events_from_payload = extract_dashscope_audio_events(
        {"transcripts": [{"sentences": [{"begin_time": 0, "end_time": 2000, "text": "<|BGM|>歌曲<|/BGM|>"}]}]},
        3,
    )
    assert rich_events_from_payload and rich_events_from_payload[0]["audio_type"] == "music"
    assert normalize_audio_intervals([{"label": "music", "start_ms": 0, "end_ms": 1000}])[0]["audio_type"] == "music"
    assert extract_dashscope_audio_events({"audio_events": [{"event_type": "music", "begin_time": 1000, "end_time": 2500}]})[0]["audio_type"] == "music"
    generic_event = extract_dashscope_audio_events({"audioEvent": {"type": "歌曲", "start_time": 1.0, "end_time": 2.0}}, 10)
    assert generic_event[0]["audio_type"] == "music" and generic_event[0]["start"] == 1.0 and generic_event[0]["end"] == 2.0
    event_ms = extract_dashscope_audio_events({"events": [{"type": "music", "start_time": 500, "end_time": 1000}]}, 3600)
    assert event_ms[0]["start"] == 0.5 and event_ms[0]["end"] == 1.0
    cloud_metrics = extract_dashscope_content_metrics(
        {
            "properties": {"original_duration_in_milliseconds": 5000, "channels": [0]},
            "transcripts": [{"channel_id": 0, "content_duration_in_milliseconds": 3200}],
            "usage": {"duration": 3.2},
        },
        99,
    )
    assert cloud_metrics["original_duration_seconds"] == 5.0
    assert cloud_metrics["content_duration_seconds"] == 3.2
    assert cloud_metrics["rejected_non_speech_seconds"] == 1.8
    duplicate_metrics = extract_dashscope_content_metrics(
        {"output": {"transcripts": [{"channel_id": 0, "content_duration_in_milliseconds": 3200}]}, "transcripts": [{"channel_id": 0, "content_duration_in_milliseconds": 3200}]},
        5,
    )
    assert duplicate_metrics["content_duration_seconds"] == 3.2
    cloud_gaps = build_cloud_non_speech_intervals(
        [{"start": 1.0, "end": 2.0, "text": "speech"}, {"start": 3.0, "end": 4.0, "text": "speech"}],
        5.0,
        cloud_metrics,
    )
    assert [(item["start"], item["end"], item["audio_type"]) for item in cloud_gaps] == [(0.0, 1.0, "nonSpeech"), (2.0, 3.0, "nonSpeech"), (4.0, 5.0, "nonSpeech")]
    speaker_stats = summarize_speakers([
        {"start": 0, "end": 2, "text": "你好", "speaker_id": 1, "language": "zh"},
        {"start": 2, "end": 5, "text": "hello", "speaker_id": 2, "language": "en"},
        {"start": 5, "end": 6, "text": "继续", "speaker_id": 1, "language": "zh"},
    ])
    assert len(speaker_stats) == 2 and {str(item["speaker_id"]) for item in speaker_stats} == {"1", "2"}
    assert all(item["duration_seconds"] == 3.0 for item in speaker_stats)
    generic_ms = parse_dashscope_transcription(
        {"segments": [{"start_time": 1200, "end_time": 2500, "text": "generic"}]},
        10,
    )
    assert generic_ms[0]["start"] == 1.2 and generic_ms[0]["end"] == 2.5
    long_generic_ms = parse_dashscope_transcription(
        {"segments": [{"start_time": 1200, "end_time": 2500, "text": "long"}]},
        3600,
    )
    assert long_generic_ms[0]["start"] == 1.2 and long_generic_ms[0]["end"] == 2.5
    canonical_float_ms = parse_dashscope_transcription(
        {"transcripts": [{"sentences": [{"begin_time": 500.0, "end_time": 1000.0, "text": "half"}]}]},
        10,
    )
    assert canonical_float_ms[0]["start"] == 0.5 and canonical_float_ms[0]["end"] == 1.0
    assert normalize_audio_type("歌曲") == "music" and normalize_audio_type("噪声") == "noise"
    assert classify_audio_frame([0.0] * 1000, 16000)[0] == "noEnergy"
    assert classify_audio_frame([math.sin(2 * math.pi * 220 * index / 16000) for index in range(8000)], 16000)[0] == "music"
    assert classify_audio_frame([(-1.0 if index % 2 else 1.0) * 0.25 for index in range(8000)], 16000)[0] == "noise"
    remapped = remap_trimmed_segments(
        [{"start": 0.5, "end": 1.5, "text": "speech", "words": [{"start": 0.5, "end": 0.8, "text": "sp"}]}],
        [{"original_start": 10.0, "original_end": 12.0, "trimmed_start": 0.0, "trimmed_end": 2.0}],
        20,
    )
    assert remapped[0]["start"] == 10.5 and remapped[0]["end"] == 11.5
    assert remapped[0]["words"][0]["start"] == 10.5 and remapped[0]["words"][0]["end"] == 10.8
    assert remap_trimmed_segments([{"start": "bad", "end": "bad", "text": "keep"}], [{"original_start": 0.0, "original_end": 1.0, "trimmed_start": 0.0, "trimmed_end": 1.0}])
    remapped_events = remap_trimmed_intervals(
        [{"start": 2.1, "end": 2.8, "audio_type": "music"}],
        [
            {"original_start": 10.0, "original_end": 12.0, "trimmed_start": 0.0, "trimmed_end": 2.0},
            {"original_start": 20.0, "original_end": 23.0, "trimmed_start": 2.0, "trimmed_end": 5.0},
        ],
        30,
    )
    assert remapped_events[0]["start"] == 20.1 and remapped_events[0]["end"] == 20.8
    split_events = remap_trimmed_intervals(
        [{"start": 1.5, "end": 2.5, "audio_type": "nonSpeech"}],
        [
            {"original_start": 10.0, "original_end": 12.0, "trimmed_start": 0.0, "trimmed_end": 2.0},
            {"original_start": 20.0, "original_end": 23.0, "trimmed_start": 2.0, "trimmed_end": 5.0},
        ],
        30,
    )
    assert [(item["start"], item["end"]) for item in split_events] == [(11.5, 12.0), (20.0, 20.5)]
    assert not build_cloud_non_speech_intervals([], 5.0, {"content_duration_seconds": 3.2})
    container_speaker = parse_dashscope_transcription(
        {"transcripts": [{"speaker_id": 7, "sentences": [{"begin_time": 0, "end_time": 1000, "text": "speaker"}]}]},
        2,
    )
    assert container_speaker[0]["speaker_id"] == 7
    assert _audio_type_for_interval(
        [{"start": 0, "end": 5, "audio_type": "music"}, {"start": 2, "end": 4, "audio_type": "speech"}],
        0,
        5,
    )[0] == "speech"
    class _FakeFFmpeg(FFmpeg):
        def duration(self, _path: Path) -> float:
            return 20.0

        def _run(self, args: list[str], timeout: int | None = None) -> tuple[int, str, str]:
            del timeout
            output = Path(args[-1])
            output.parent.mkdir(parents=True, exist_ok=True)
            with wave.open(str(output), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16000)
                audio.writeframes(b"\x00\x00" * 16000)
            return 0, "", ""

    with tempfile.TemporaryDirectory(prefix="liveclip-ffmpeg-") as folder:
        source = Path(folder) / "source.mp4"
        source.write_bytes(b"video")
        fake_ffmpeg = _FakeFFmpeg(Settings(base_dir=folder))
        extracted = fake_ffmpeg.extract_audio(source, Path(folder) / "audio.asr.wav")
        with wave.open(str(extracted), "rb") as audio:
            assert audio.getnchannels() == 1 and audio.getframerate() == 16000 and audio.getsampwidth() == 2
        compressed = fake_ffmpeg.compress_asr_audio(extracted, Path(folder) / "audio.upload.mp3")
        assert compressed.exists() and compressed.stat().st_size > 0
        detected = AudioTypeDetector(Settings(base_dir=folder))._detect_energy(extracted)
        assert detected and detected[0]["audio_type"] == "noEnergy"
        speech_timeline = fake_ffmpeg.extract_speech_audio(
            source,
            Path(folder) / "speech.wav",
            [
                {"start": 0, "end": 5, "audio_type": "music"},
                {"start": 5, "end": 7, "audio_type": "speech"},
                {"start": 7.1, "end": 9, "audio_type": "speech"},
            ],
        )
        assert speech_timeline == [{"original_start": 5.0, "original_end": 9.0, "trimmed_start": 0.0, "trimmed_end": 4.0}]

    class _BadFFmpeg(_FakeFFmpeg):
        def _run(self, args: list[str], timeout: int | None = None) -> tuple[int, str, str]:
            del args, timeout
            return 1, "", "fake failure"

    with tempfile.TemporaryDirectory(prefix="liveclip-ffmpeg-bad-") as folder:
        source = Path(folder) / "source.mp4"
        source.write_bytes(b"video")
        try:
            _BadFFmpeg(Settings(base_dir=folder)).extract_audio(source, Path(folder) / "audio.wav")
        except RuntimeError:
            pass
        else:
            raise AssertionError("invalid FFmpeg output accepted")

    class _CaptureRenderFFmpeg(FFmpeg):
        def __init__(self, settings: Settings):
            super().__init__(settings)
            self.calls: list[list[str]] = []
            self.font_directories: list[Path] = []
            self.font_contents: list[list[bytes]] = []

        def media_info(self, path: Path) -> dict[str, Any]:
            return {"duration": 2.0, "streams": [{"codec_type": "video", "width": 1280, "height": 720}, {"codec_type": "audio"}]}

        def _run(self, args: list[str], timeout: int | None = None) -> tuple[int, str, str]:
            del timeout
            self.calls.append(list(args))
            if "-vf" in args:
                font_match = re.search(r"fontsdir='([^']+)'", args[args.index("-vf") + 1])
                if font_match:
                    directory = Path(font_match.group(1).replace(r"\:", ":"))
                    self.font_directories.append(directory)
                    self.font_contents.append([item.read_bytes() for item in directory.iterdir() if item.is_file()])
            output = Path(args[-1])
            output.parent.mkdir(parents=True, exist_ok=True)
            if output.name == "frame.png" and output.parent.name.startswith(".reference-cover-"):
                Image.new("RGB", (1920, 1080), "#444444").save(output)
            else:
                output.write_bytes(b"rendered")
            return 0, "", ""

    with tempfile.TemporaryDirectory(prefix="liveclip-render-") as folder:
        render_settings = Settings(base_dir=folder)
        render_settings.render_font_name = "Arial"
        custom_font = Path(folder) / "custom.ttf"
        custom_font.write_bytes(b"font")
        render_settings.render_font_path = str(custom_font)
        render_settings.subtitle_color = "#123456"
        render_settings.subtitle_outline_color = "#654321"
        render_settings.subtitle_outline_width = 4
        render_settings.subtitle_alignment = 10
        render_settings.subtitle_margin_v = 48
        render_settings.subtitle_margin_l = 40
        render_settings.subtitle_margin_r = 50
        render_settings.cover_primary_color = "#12AB34"
        render_settings.cover_accent_color = "#CD5678"
        render_settings.cover_outline_color = "#010203"
        render_settings.cover_position = "bottom_center"
        source = Path(folder) / "source.mp4"
        source.write_bytes(b"video")
        subtitle = Path(folder) / "字幕.srt"
        subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\n测试\n", encoding="utf-8")
        renderer = _CaptureRenderFFmpeg(render_settings)
        destination = Path(folder) / "clip.mp4"
        renderer.clip(source, destination, 0, 2, subtitle)
        clip_args = renderer.calls[-1]
        assert "-vf" in clip_args
        clip_filter = clip_args[clip_args.index("-vf") + 1]
        assert "FontName=Arial" in clip_filter and "PrimaryColour=&H00563412" in clip_filter
        assert "Bold=1" in clip_filter and "PlayResX=1280,PlayResY=720" in clip_filter
        assert "OutlineColour=&H00214365" in clip_filter and "Alignment=10" in clip_filter
        assert "MarginL=40" in clip_filter and "MarginR=50" in clip_filter
        landscape_filter = renderer.subtitle_filter(subtitle)
        for width, height in ((640, 360), (1920, 1080), (1440, 1080), (1080, 1080)):
            assert renderer.subtitle_filter(subtitle, video_stream={"width": width, "height": height}) == landscape_filter
            assert renderer._portrait_panel_width({"width": width, "height": height}) == 0
        portrait_filter = renderer.subtitle_filter(subtitle, video_stream={"width": 1080, "height": 1920})
        assert portrait_filter == landscape_filter.replace("PrimaryColour=&H00563412", "PrimaryColour=&H00FFFFFF").replace("OutlineColour=&H00214365", "OutlineColour=&H0068A394").replace("MarginL=40", "MarginL=445")
        for video in (
            {"width": 360, "height": 640},
            {"width": 720, "height": 1280, "sample_aspect_ratio": "0:1"},
            {"width": 540, "height": 1920, "sample_aspect_ratio": "2:1"},
            {"width": 1920, "height": 1080, "side_data_list": [{"rotation": -90}]},
            {"width": 1920, "height": 1080, "tags": {"rotate": "90"}},
        ):
            assert renderer.subtitle_filter(subtitle, video_stream=video) == portrait_filter, video
            assert renderer._portrait_panel_width(video) == 608, video
        assert renderer.subtitle_filter(subtitle, video_stream={"width": 1080, "height": 1920, "side_data_list": [{"rotation": 90}]}) == landscape_filter
        for width, height in ((0, 1920), (1080, -1)):
            try:
                renderer.subtitle_filter(subtitle, video_stream={"width": width, "height": height})
            except ValueError:
                pass
            else:
                raise AssertionError("invalid subtitle dimensions accepted")
        assert renderer.font_contents == [[b"font"]]
        assert renderer.font_directories[0] != custom_font.parent
        assert not renderer.font_directories[0].exists(), "isolated font directory leaked"
        cover = Path(folder) / "cover.jpg"
        renderer.thumbnail(source, cover, 0, "第一行标题 第二行标题 第三行标题")
        thumbnail_args = renderer.calls[-1]
        thumbnail_filter = thumbnail_args[thumbnail_args.index("-vf") + 1]
        assert thumbnail_filter.count("drawtext=") == 2
        assert "fontcolor=0x12AB34" in thumbnail_filter and "fontcolor=0xCD5678" in thumbnail_filter
        assert "textfile=" in thumbnail_filter and "expansion=none" in thumbnail_filter and "bottom_center" not in thumbnail_filter
        assert not list(Path(folder).glob("cover.cover-line-*.txt"))
        tall = _CaptureRenderFFmpeg(replace(render_settings, cover_font_size=180, cover_position="bottom_center"))
        tall.thumbnail(source, cover, 0, "请问今天\n谁又立了旗\n我没有\n真没有")
        vf = tall.calls[-1][tall.calls[-1].index("-vf") + 1]
        sizes = [int(n) for n in re.findall(r"fontsize=(\d+)", vf)]
        positions = [int(n) for n in re.findall(r":y=(\d+)", vf)]
        assert len(sizes) == len(positions) == 4 and len(set(sizes)) == 1
        assert positions[-1] + sizes[-1] <= 670 and positions[0] >= 30
        custom_reference = _CaptureRenderFFmpeg(replace(render_settings, render_font_name=REFERENCE_FONT_PRESET, cover_position="reference"))
        assert custom_reference._configured_font_file(cover_header=True) == custom_font.resolve()
        custom_reference.thumbnail(source, cover, 0, "自定义字体\n保留用户选择")
        custom_filter = custom_reference.calls[-1][custom_reference.calls[-1].index("-vf") + 1]
        assert custom_filter.count("drawtext=") == 2, "custom font must keep its existing renderer"
        assert custom_filter.count("fontfile=") == 2 and "crop=1280:720" in custom_filter
        old_cover = cover.read_bytes()
        try:
            _BadFFmpeg(Settings(base_dir=folder)).thumbnail(source, cover, 0, "背景提取失败测试")
        except RuntimeError as exc:
            assert "提取参考封面背景失败" in str(exc)
        else:
            raise AssertionError("failed cover extraction accepted")
        assert cover.read_bytes() == old_cover, "failed rendering must not replace the existing cover"
        assert not list(Path(folder).glob(".reference-cover-*"))
        windows_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        if os.name == "nt" and all((windows_fonts / name).is_file() for name in ("msyhbd.ttc", "Dengb.ttf")):
            reference_renderer = _CaptureRenderFFmpeg(Settings(base_dir=folder))
            reference_renderer.thumbnail(source, cover, 0, "主动回消息\n简直纯纯暗恋")
            reference_args = reference_renderer.calls[-1]
            reference_filter = reference_args[reference_args.index("-vf") + 1]
            assert reference_filter == "scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080"
            assert reference_renderer._configured_font_file().name == "msyhbd.ttc"
            assert reference_renderer._configured_font_file(cover_header=True).name == "Dengb.ttf"
            assert "FontName=Microsoft YaHei," in reference_renderer.subtitle_filter(subtitle)
            assert REFERENCE_FONT_PRESET not in reference_renderer.subtitle_filter(subtitle)
            with Image.open(cover) as generated:
                assert generated.size == (1280, 720)
            assert not list(Path(folder).glob(".reference-cover-*"))

    class _ServiceRenderFake:
        def __init__(self):
            self.clip_calls: list[tuple[Path, Path | None]] = []
            self.thumbnail_calls: list[Path] = []
            self.thumbnail_sources: list[tuple[Path, float]] = []
            self.thumbnail_layouts: list[tuple[str, str]] = []

        def has_video(self, _source: Path) -> bool:
            return True

        def review_cover(self, _source: Path, _destination: Path, _start: float, _end: float, candidate: dict, _progress: Callable, *, on_usage: Callable | None = None) -> dict:
            return candidate

        def clip(self, _source: Path, destination: Path, _start: float, _end: float, subtitle_path: Path | None = None) -> None:
            self.clip_calls.append((destination, subtitle_path))
            destination.write_bytes(b"clip")

        def thumbnail(self, _source: Path, destination: Path, _timestamp: float = 0.0, _title: str = "", *, layout: str = "reference", text_side: str = "left") -> None:
            self.thumbnail_layouts.append((layout, text_side))
            self.thumbnail_calls.append(destination)
            self.thumbnail_sources.append((_source, _timestamp))
            Image.new("RGB", (1280, 720), "#445566").save(destination)

    with tempfile.TemporaryDirectory(prefix="liveclip-service-render-") as folder:
        render_settings = Settings(base_dir=folder)
        render_settings.ensure_dirs()
        render_db = Database(Path(folder) / "app.db")
        render_db.add_room("render-room", "渲染测试")
        source = Path(folder) / "recording.mp4"
        source.write_bytes(b"video")
        recording_id = render_db.create_recording(
            "render-room",
            "render-live",
            "渲染录播",
            str(source),
            now_text(),
            source_url="https://live.bilibili.com/123",
            source_id="stream-1",
        )
        render_db.finish_recording(recording_id, "complete", str(source), now_text(), 4)
        transcript_path = recording_sidecar(source, ".transcript.json")
        transcript_path.write_text(
            json.dumps(
                {
                    "asr_metadata": {"audio_timeline_signature": asr_timeline_signature(source)},
                    "segments": [
                        {"start": 0.5, "end": 1.5, "text": "为什么要挑战这个问题？", "speaker_id": 1},
                        {"start": 1.5, "end": 2.5, "text": "我们继续分析，然后尝试解决。", "speaker_id": 1},
                        {"start": 2.5, "end": 3.5, "text": "结果最后终于成功了，哈哈！", "speaker_id": 1},
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        render_db.update_recording_analysis(recording_id, str(transcript_path), "", [], "", "")
        render_service = RecorderService(render_settings, render_db, queue.Queue())
        render_fake = _ServiceRenderFake()
        render_service.ffmpeg = render_fake
        clip_id = render_service._create_clip_sync(recording_id, 1, 3, "渲染标题", False)
        clip_row = render_db.get_clip(clip_id) or {}
        sidecar = Path(str(clip_row["path"])).with_suffix(".srt")
        metadata = Path(str(clip_row["path"])).with_suffix(".render.json")
        assert sidecar.is_file() and "说话人" not in sidecar.read_text(encoding="utf-8")
        assert metadata.is_file() and json.loads(metadata.read_text(encoding="utf-8"))["subtitle_burned"] is True
        assert len(render_fake.clip_calls) == 1 and render_fake.clip_calls[0][1] == sidecar
        assert render_fake.thumbnail_sources[0][0] == source
        assert 1 <= render_fake.thumbnail_sources[0][1] <= 3
        assert render_fake.thumbnail_layouts[0] == ("stack", "left"), "V-circle clips use the stacked cover"
        assert render_service._create_clip_sync(recording_id, 1, 3, "渲染标题", False) == clip_id
        assert len(render_fake.clip_calls) == 1
        render_settings.cover_primary_color = "#00FF00"
        assert render_service._create_clip_sync(recording_id, 1, 3, "渲染标题", False) == clip_id
        assert len(render_fake.clip_calls) == 1 and len(render_fake.thumbnail_calls) == 2
        changed_copy = {"start": 1, "end": 3, "title_candidates": ["渲染标题"], "cover_text": "封面文字改了", "cover_text_side": "right"}
        assert render_service._create_clip_sync(recording_id, 1, 3, "渲染标题", False, candidate=changed_copy) == clip_id
        assert len(render_fake.clip_calls) == 1 and len(render_fake.thumbnail_calls) == 3, "same title and timestamps must not reuse a cover with different text"
        assert render_fake.thumbnail_layouts[-1] == ("stack", "right"), "the chosen text side reaches the cover"
        assert json.loads(metadata.read_text(encoding="utf-8"))["cover_text"] == "封面文字改了"
        assert render_service._create_clip_sync(recording_id, 1, 3, "渲染标题", False, candidate=changed_copy) == clip_id
        assert len(render_fake.clip_calls) == 1 and len(render_fake.thumbnail_calls) == 3
        moved = {**changed_copy, "cover_text_side": "left"}
        assert render_service._create_clip_sync(recording_id, 1, 3, "渲染标题", False, candidate=moved) == clip_id
        assert len(render_fake.clip_calls) == 1 and len(render_fake.thumbnail_calls) == 4
        assert render_fake.thumbnail_layouts[-1] == ("stack", "left")
        edited = dict(moved, editor_key="cover-only", editor_original_id=clip_id)
        edit_id = render_service._create_clip_sync(recording_id, 1, 3, "新标题", False, candidate=edited)
        assert len(render_fake.clip_calls) == 1 and edit_id != clip_id
        edited_video = Path(render_db.get_clip(edit_id)["path"])
        assert edited_video.read_bytes() == b"clip" and not edited_video.samefile(clip_row["path"])
        render_settings.subtitle_font_size += 1
        assert render_service._create_clip_sync(recording_id, 1, 3, "渲染标题", False, candidate=moved) == clip_id
        assert len(render_fake.clip_calls) == 2
        Path(clip_row["path"]).write_bytes(b"truncated")
        render_service._create_clip_sync(recording_id, 1, 3, "渲染标题", False, candidate=moved)
        assert len(render_fake.clip_calls) == 3 and Path(clip_row["path"]).read_bytes() == b"clip"
        payload = {"recording_id": recording_id, "title": "渲染标题", "start": 1, "end": 3, "candidate": moved,
                   "render_signature": render_service._clip_render_context(render_db.get_recording(recording_id))[0]}
        tid, fresh = render_service._queue_clip_task("cache", payload)
        assert fresh and render_db.claim_task(tid)
        assert render_db.complete_task_if_active(tid, "done", {"clip_id": clip_id})
        assert render_service._queue_clip_task("cache", payload) == (tid, False)
        assert render_service._queue_clip_task("cache", dict(payload, candidate=changed_copy)) == (tid, True)
        queued_upload = render_service.enqueue_upload(clip_id, start=False)
        queued_row = render_db.get_upload(queued_upload) or {}
        assert queued_row.get("status") == "pending" and queued_row.get("title")
        assert queued_row["tid"] == 21 and queued_row["tags"] == "直播切片,虚拟主播,VUP,AI切片,渲染测试"
        assert "来源：渲染测试 直播《渲染录播》" in queued_row["description"] and "00:00:01 - 00:00:03" in queued_row["description"]
        queued_metadata = json.loads(str(queued_row.get("metadata_json") or "{}"))
        assert isinstance(queued_metadata.get("review_flags"), list)
        assert queued_metadata.get("visibility") == "self"
        # Old clips without a publish package must receive the same defaults.
        render_db.update_recording_metadata(recording_id, {"source_name": "实际主播 Name"})
        for account_id, empty_fields in enumerate(({}, {"description": "", "tags": [], "category_suggestion": None}), 1):
            render_db.set_clip_review(clip_id, "ready", [], empty_fields)
            fallback_row = render_db.get_upload(render_service.enqueue_upload(clip_id, start=False, account_id=account_id)) or {}
            assert fallback_row["tid"] == 21 and fallback_row["tags"] == "直播切片,虚拟主播,VUP,AI切片,实际主播 Name"
            assert "渲染标题" in fallback_row["description"] and "来源：实际主播 Name 直播《渲染录播》" in fallback_row["description"]
        publish_title = '为什么? 主播说: "不亏" A/B.'
        edited_package_path = recording_sidecar(source, ".publish.json")
        write_json_atomic(edited_package_path, {"candidates": [{
            "render_interval": {"start": 1, "end": 3}, "title_candidates": [publish_title],
            "description": "逐稿简介", "tags": ["自选标签", "主播 Name"], "category_suggestion": 171,
        }]})
        edited_row = render_db.get_upload(render_service.enqueue_upload(clip_id, start=False, account_id=3)) or {}
        edited_preview = render_service.upload_preview(edited_row["id"])
        assert (edited_row["title"], edited_row["description"], edited_row["tags"], edited_row["tid"]) == (publish_title, "逐稿简介", "自选标签,主播 Name", 171)
        explicit_row = render_db.get_upload(render_service.enqueue_upload(clip_id, title="显式标题", description="显式简介", tags="显式标签", tid=27, start=False, account_id=4)) or {}
        assert (explicit_row["title"], explicit_row["description"], explicit_row["tags"], explicit_row["tid"]) == ("显式标题", "显式简介", "显式标签", 27)
        render_db.update_upload_fields(explicit_row["id"], publish_title + "\t\x00\x7f" + "尾" * 100, "显式简介", "显式标签", 27)
        manual_title = render_db.get_upload(explicit_row["id"])["title"]
        assert manual_title == (publish_title + " " + "尾" * 100)[:80]
        edited_package_path.unlink()
        auto_uploads: list[tuple[int, dict[str, Any]]] = []
        original_enqueue_upload = render_service.enqueue_upload

        auto_uploaded = threading.Event()

        def _capture_auto_upload(queued_clip_id: int, **kwargs: Any) -> int:
            auto_uploads.append((queued_clip_id, kwargs))
            auto_uploaded.set()
            return 999

        render_service.enqueue_upload = _capture_auto_upload  # type: ignore[method-assign]
        render_service.settings.auto_slice = True
        render_service.settings.auto_submit = False
        render_service._auto_slice(
            render_db.get_recording(recording_id) or {},
            [{"start": 1, "end": 3, "title": "渲染标题", "score": 80}],
            {},
        )
        assert auto_uploaded.wait(5)
        assert auto_uploads and auto_uploads[0][0] == clip_id and auto_uploads[0][1]["auto"] is True
        raw_transcript = transcript_path.read_bytes()
        render_db.glossary.save_channel("83", "渲染主播")
        render_db.glossary.bind_recording(recording_id, "83")
        render_db.glossary.upsert("", "这个问题", "全局写法")
        render_db.glossary.upsert("83", "这个问题", "主播专属写法")

        def render_again():
            task_id = render_service.create_clip(recording_id, 1, 3, "渲染标题")
            deadline = time.monotonic() + 5
            while render_db.get_task(task_id)["status"] in ("queued", "running") and time.monotonic() < deadline:
                time.sleep(0.02)
            assert render_db.get_task(task_id)["status"] == "complete"
            return sidecar.read_text(encoding="utf-8")

        assert "主播专属写法" in render_again()
        render_db.glossary.upsert("83", "这个问题", "主播专属写法", enabled=False)
        assert "这个问题" in render_again()
        render_db.glossary.upsert("83", "这个问题", "主播专属写法")
        assert "主播专属写法" in render_again()
        assert transcript_path.read_bytes() == raw_transcript and len(auto_uploads) == 1
        render_service.enqueue_upload = original_enqueue_upload  # type: ignore[method-assign]
        # Risk flags remain a hard safety gate, but they are not an approval
        # workflow.  A clean clip is queued directly above.
        render_db.set_clip_review(clip_id, "ready", ["privacy"], {})
        try:
            render_service.enqueue_upload(clip_id, start=False)
        except RuntimeError as exc:
            assert "隐私" in str(exc)
        else:
            raise AssertionError("带隐私风险标记的切片进入投稿队列")
        render_service.stop()
    class _FakeResponse:
        def __init__(self, payload: Any, status: int = 200, headers: dict[str, str] | None = None):
            self.payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.status = status
            self.headers = headers or {}

        def __enter__(self) -> "_FakeResponse":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def read(self, _size: int = -1) -> bytes:
            return self.payload

    bilibili_profiles: list[dict[str, Any]] = []

    def _fake_bilibili_urlopen(request: urllib.request.Request, timeout: int = 0) -> _FakeResponse:
        del timeout
        url = request.full_url
        method = request.get_method()
        if "cover/up" in url:
            return _FakeResponse({"code": 0, "data": {"url": "https://i0.hdslb.com/cover.jpg"}})
        if "preupload" in url:
            return _FakeResponse(
                {
                    "code": 0,
                    "data": {
                        "endpoint": "https://upload.local",
                        "upos_uri": "upos://bucket/clip.mp4",
                        "auth": "auth",
                        "biz_id": 99,
                        "chunk_size": 10,
                    },
                }
            )
        if "upload.local" in url and method == "POST" and "uploadId" not in url:
            return _FakeResponse({"upload_id": "upload-1"})
        if "upload.local" in url and method == "PUT":
            return _FakeResponse({}, headers={"ETag": '"etag-1"'})
        if "upload.local" in url and method == "POST":
            return _FakeResponse({"code": 0, "data": {"key": "bucket/clip.mp4"}})
        if "add/v3" in url and method == "POST":
            bilibili_profiles.append(json.loads((request.data or b"{}").decode("utf-8")))
            return _FakeResponse({"code": 0, "data": {"bvid": "BV-test"}})
        raise AssertionError(f"unexpected fake Bilibili request: {method} {url}")

    with tempfile.TemporaryDirectory(prefix="liveclip-bilibili-visibility-") as folder:
        video_path = Path(folder) / "clip.mp4"
        video_path.write_bytes(b"video")
        cover_path = video_path.with_suffix(".jpg")
        Image.new("RGB", (1280, 720), "#445566").save(cover_path)
        original_urlopen = urllib.request.urlopen
        urllib.request.urlopen = _fake_bilibili_urlopen  # type: ignore[assignment]
        try:
            uploader = BilibiliUploader(lambda: "SESSDATA=test; bili_jct=csrf")
            assert uploader.upload(video_path, edited_row["title"], queued_row["description"], queued_row["tags"], queued_row["tid"], cover_path, visibility="public") == "BV-test"
            assert uploader.upload(video_path, manual_title, "", "直播切片 AI切片 虚拟主播", 21, cover_path, visibility="self") == "BV-test"
            assert uploader.upload(video_path, edited_row["title"], edited_row["description"], edited_row["tags"], edited_row["tid"],
                                   cover_path, visibility=json.loads(edited_row["metadata_json"])["visibility"]) == "BV-test"
            sent = bilibili_profiles.pop()
            assert all(sent[key] == edited_preview[key] for key in ("title","copyright","tid","tag","desc","is_only_self"))
            assert "dtime" not in sent and "dtime" not in edited_preview
        finally:
            urllib.request.urlopen = original_urlopen
        assert [profile["is_only_self"] for profile in bilibili_profiles] == [0, 1]
        assert [profile["title"] for profile in bilibili_profiles] == [publish_title, manual_title]
        assert bilibili_profiles[0]["tid"] == 21 and bilibili_profiles[0]["desc"] == queued_row["description"]
        assert bilibili_profiles[0]["tag"] == "直播切片,虚拟主播,VUP,AI切片,渲染测试"
        assert bilibili_profiles[1]["tag"] == "直播切片,AI切片,虚拟主播"

    fake_requests: list[tuple[str, str, dict[str, str]]] = []

    def _fake_opener(request: urllib.request.Request, timeout: int = 0) -> _FakeResponse:
        del timeout
        fake_requests.append((request.get_method(), request.full_url, dict(request.header_items())))
        if "uploads" in request.full_url:
            return _FakeResponse({"data": {"policy": "p", "signature": "s", "upload_dir": "tmp", "upload_host": "http://upload.local", "oss_access_key_id": "ak"}})
        if request.get_method() == "POST":
            return _FakeResponse({"output": {"task_id": "task-1"}})
        if "tasks" in request.full_url:
            return _FakeResponse({"output": {"task_status": "SUCCEEDED", "results": [{"transcription_url": "https://result.local/r.json"}]}})
        return _FakeResponse({"transcripts": [{"sentences": [{"begin_time": 0, "end_time": 1000, "text": "test", "speaker_id": 1}]}]})

    uploaded: list[str] = []

    def _fake_uploader(_url: str, _fields: dict[str, str], file_path: Path, _timeout: int, _secret: str) -> None:
        uploaded.append(file_path.name)

    with tempfile.TemporaryDirectory(prefix="liveclip-dashscope-") as folder:
        audio_path = Path(folder) / "audio.asr.wav"
        audio_path.write_bytes(b"audio")
        fake_settings = Settings(base_dir=folder)
        fake_settings.dashscope_api_key = "test-secret"
        fake_settings.dashscope_uploads_url = "https://dashscope.test/api/v1/uploads"
        fake_settings.dashscope_asr_url = "https://dashscope.test/api/v1/services/audio/asr/transcription"
        fake_settings.dashscope_tasks_url = "https://dashscope.test/api/v1/tasks"
        fake_settings.dashscope_poll_interval = 0
        fake_settings.audio_type_detection = False
        fake_transcriber = DashScopeTranscriber(fake_settings, opener=_fake_opener, uploader=_fake_uploader)
        fake_segments = fake_transcriber.transcribe(audio_path, lambda _message: None)
        assert uploaded == ["audio.asr.wav"] and fake_segments[0]["speaker_id"] == 1
        result_requests = [item for item in fake_requests if "result.local" in item[1]]
        assert result_requests and all("test-secret" not in str(item[2]) for item in result_requests)
        checkpoint_path = fake_transcriber._task_checkpoint_path(audio_path)
        fake_transcriber._save_task_checkpoint(audio_path, "task-check", [{"original_start": 1.0, "original_end": 2.0, "trimmed_start": 0.0, "trimmed_end": 1.0}])
        checkpoint = fake_transcriber._load_task_checkpoint(audio_path)
        assert checkpoint and checkpoint["task_id"] == "task-check"
        fake_transcriber._clear_task_checkpoint(audio_path)
        assert not checkpoint_path.exists()

    qwen3_bodies: list[dict[str, Any]] = []

    def _fake_qwen3_opener(request: urllib.request.Request, timeout: int = 0) -> _FakeResponse:
        del timeout
        if "uploads" in request.full_url:
            return _FakeResponse({"data": {"policy": "p", "signature": "s", "upload_dir": "tmp", "upload_host": "http://upload.local", "oss_access_key_id": "ak"}})
        if request.get_method() == "POST":
            qwen3_bodies.append(json.loads((request.data or b"{}").decode("utf-8")))
            return _FakeResponse({"output": {"task_id": "qwen3-task"}})
        if "tasks" in request.full_url:
            return _FakeResponse({"output": {"task_status": "SUCCEEDED", "result": {"transcription_url": "https://result.qwen3.local/r.json"}}})
        return _FakeResponse({"transcripts": [{"sentences": [{"begin_time": 0, "end_time": 1000, "text": "hello", "language": "en", "emotion": "happy", "words": [{"begin_time": 0, "end_time": 1000, "text": "hello"}]}]}]})

    with tempfile.TemporaryDirectory(prefix="liveclip-qwen3-flow-") as folder:
        audio_path = Path(folder) / "audio.asr.wav"
        audio_path.write_bytes(b"audio")
        qwen3_flow_settings = Settings(base_dir=folder)
        qwen3_flow_settings.dashscope_api_key = "test-secret"
        qwen3_flow_settings.dashscope_model = QWEN3_FILETRANS_MODEL
        qwen3_flow_settings.dashscope_uploads_url = "https://dashscope.test/api/v1/uploads"
        qwen3_flow_settings.dashscope_asr_url = "https://dashscope.test/api/v1/services/audio/asr/transcription"
        qwen3_flow_settings.dashscope_tasks_url = "https://dashscope.test/api/v1/tasks"
        qwen3_flow_settings.dashscope_poll_interval = 0
        qwen3_flow_settings.audio_type_detection = False
        qwen3_flow_transcriber = DashScopeTranscriber(qwen3_flow_settings, opener=_fake_qwen3_opener, uploader=_fake_uploader)
        qwen3_segments = qwen3_flow_transcriber.transcribe(audio_path, lambda _message: None)
        assert qwen3_bodies and qwen3_bodies[0]["input"]["file_url"].startswith("oss://")
        assert "file_urls" not in qwen3_bodies[0]["input"]
        assert qwen3_segments[0]["language"] == "en" and qwen3_segments[0]["emotion"] == "happy"
    assert validate_range("00:00:01", "00:00:03", 10) == (1.0, 3.0)
    try:
        validate_range(5, 4, 10)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid range accepted")
    highlights = normalize_highlights(
        [
            {"start": "00:00:05", "end": "00:00:20", "title": "前段"},
            {"start": "00:46:55", "end": "00:48:27", "title": "后段"},
            {"start": 5, "end": 4, "title": "invalid"},
        ],
        3600,
    )
    assert len(highlights) == 2 and highlights[1]["start"] == 2815
    message_body = json.dumps(["DANMU_MSG", "哈哈！", [123, "测试用户"]], ensure_ascii=False).encode("utf-8")
    packet = _bili_packet(message_body, 5)
    compressed_packet = _bili_packet(zlib.compress(packet), 5, 2)
    assert list(iter_bili_packets(packet))[0][1] == 5
    assert list(iter_bili_packets(compressed_packet))[0][2] == message_body
    assert parse_danmaku_message(5, message_body)["uid"] == "123"
    modern_body = json.dumps({"cmd": "DANMU_MSG", "info": [[0], "现代弹幕", [456, "新用户"]]}, ensure_ascii=False).encode("utf-8")
    assert parse_danmaku_message(5, modern_body)["text"] == "现代弹幕"
    events = normalize_danmaku_events(
        [
            {"offset": 10, "text": "普通", "uid": "1"},
            {"offset": 10.01, "text": "普通", "uid": "1"},
            *[{"offset": 2818 + index * 0.4, "text": f"精彩反转{index}", "uid": str(index + 2)} for index in range(18)],
        ],
        3600,
    )
    assert len(events) == 19
    stats = danmaku_stats(events, 3600)
    assert stats["peak_per_window"] >= 10 and stats["burst_multiplier"] > 1
    speech = [{"start": 2815 + index * 8, "end": 2822 + index * 8, "text": "精彩反转！哈哈没想到吧？"} for index in range(10)]
    ranked = heuristic_highlights(speech, 3600, 24, events)
    assert ranked and any(item["start"] <= 2815 and item["end"] >= 2890 for item in ranked)
    assert heuristic_highlights([], 600, 10, [{"offset": 20, "text": "只有一条", "uid": "1"}]) == []
    assert [len(piece) for piece in _split_text("x" * 60000, 28000)] == [28000, 28000, 4000]
    with tempfile.TemporaryDirectory(prefix="liveclip-selftest-") as folder:
        settings = Settings(base_dir=folder)
        settings.ensure_dirs()
        db = Database(Path(folder) / "app.db")
        db.add_room("123", "测试")
        recording_id = db.create_recording("123", "live-1", "测试录播", str(Path(folder) / "recordings" / "a.mp4"), now_text())
        db.finish_recording(recording_id, "complete", str(Path(folder) / "recordings" / "a.mp4"), now_text(), 120)
        assert db.get_recording(recording_id)["status"] == "complete"
        assert "danmaku_path" in db.get_recording(recording_id)
        db.set_recording_publish_package_path(recording_id, str(Path(folder) / "recordings" / "a.publish.json"))
        assert db.get_recording(recording_id)["publish_package_path"].endswith("a.publish.json")
        db.update_recording_analysis(recording_id, "transcript.json", "总结", [], "", "danmaku.jsonl")
        assert db.get_recording(recording_id)["danmaku_path"] == "danmaku.jsonl"
        assert "source_type" in db.get_recording(recording_id) and "recap_path" in db.get_recording(recording_id)
        clip_id = db.create_clip(recording_id, "高光", 5, 20, str(Path(folder) / "clips" / "a.mp4"), metadata={"title_candidates": ["【测试】高光"], "description": "直播切片", "tags": ["直播切片"]}, review_status="ready")
        db.set_clip_status(clip_id, "complete")
        assert db.clip_review(clip_id)[0] == "ready" and db.clip_review(clip_id)[2]["title_candidates"][0].startswith("【测试】")
        upload_id = db.create_upload(clip_id, "高光", "", "直播切片", 17)
        assert db.get_upload(upload_id)["status"] == "pending"
        account_id = db.upsert_cookie_account("测试账号", "SESSDATA=x; bili_jct=y", "both")
        assert db.cookie_for_account(account_id, "download") == "SESSDATA=x; bili_jct=y"
        db.glossary.upsert("", "错别字", "标准词")
        assert db.glossary.entries("")[0]["canonical"] == "标准词"
        task_id, created = db.create_task("analysis", "one", {"recording_id": recording_id})
        assert created and db.claim_task(task_id)
        db.update_task(task_id, progress=50, message="half")
        assert db.get_task(task_id)["status"] == "running" and db.get_task(task_id)["progress"] == 50
        db.update_task(task_id, status="complete", progress=100, result={"ok": True})
        same_task_id, created_again = db.create_task("analysis", "one", {"recording_id": recording_id})
        assert same_task_id == task_id and not created_again
        assert db.clear_finished_tasks([task_id]) == 1
        assert db.list_tasks() == [] and db.stats()["tasks"] == 0
        assert json.loads(db.get_task(task_id)["result_json"]) == {"ok": True}
        assert db.create_task("analysis", "one", {"recording_id": recording_id}) == (task_id, False)
        assert db.create_task("analysis", "one", {"recording_id": recording_id}, force=True) == (task_id, True)
        assert db.get_task(task_id)["archived"] == 0 and len(db.list_tasks()) == 1
        assert db.clear_finished_tasks([task_id]) == 0
        recap = build_markdown_recap("测试录播", 120, "总结", [{"start": 5, "end": 20, "title": "高光", "reason": "反转", "score": 88}], [{"start": 6, "text": "一句话", "speaker_id": 1}], [], {"model": "fun-asr"})
        assert "# 测试录播" in recap and "## 精彩片段" in recap and "00:00:05" in recap
        package_record = {
            "id": recording_id,
            "room_id": "123",
            "live_id": "live-1",
            "title": "测试录播",
            "source_type": "live",
            "source_id": "stream-1",
            "source_url": "https://live.bilibili.com/123",
            "started_at": now_text(),
            "duration": 120,
            "summary": "总结",
            "metadata_json": json.dumps({"uploader_uid": "uploader-1"}),
        }
        package = build_publish_package(
            package_record,
            [{"start": 5, "end": 20, "title": "挑战成功", "reason": "结果反转", "score": 88}],
            [{"start": 5, "end": 20, "text": "为什么挑战？结果最后成功了，哈哈"}],
            [{"offset": 10, "text": "好耶"}],
            Settings(base_dir=folder),
            {"name": "测试主播", "uid": "source-1"},
        )
        assert package["schema_version"] == 1 and package["source"]["source_liver_uid"] == "source-1"
        assert package["candidates"][0]["category_suggestion"] == 21
        assert package["candidates"][0]["tags"] == ["直播切片", "虚拟主播", "VUP", "AI切片", "测试主播"]
        assert "直播切片\n结果反转\n\n来源：测试主播 直播《测试录播》" in package["candidates"][0]["description"]
        assert package["candidates"][0]["render_interval"]["end"] - package["candidates"][0]["render_interval"]["start"] >= 45
        package_path = write_json_atomic(Path(folder) / "package.publish.json", package)
        assert json.loads(package_path.read_text(encoding="utf-8"))["candidates"]
        package_record["recap_path"] = str(Path(folder) / "recap.md")
        package_record["transcript_path"] = str(Path(folder) / "stream.srt")
        package_record["danmaku_path"] = str(Path(folder) / "chat.jsonl")
        package_record["publish_package_path"] = str(package_path)
        for artifact, content in (("recap.md", "# 回顾"), ("stream.srt", "1"), ("chat.jsonl", "{}")):
            (Path(folder) / artifact).write_text(content, encoding="utf-8")
        bundle_dir = export_static_recap_bundle(package_record, Path(folder) / "static")
        manifest = json.loads((Path(folder) / "static" / "streams.json").read_text(encoding="utf-8"))
        assert bundle_dir.is_dir() and manifest[0]["highlights"].endswith("highlights.md")
        xml_path = Path(folder) / "sample.danmaku.xml"
        xml_path.write_text('<i><d p="2.5,1,25,16777215,1720000000,0,abc,123">弹幕</d></i>', encoding="utf-8")
        sidecar = Path(folder) / "sample.danmaku.jsonl"
        assert convert_bilibili_danmaku(xml_path, sidecar, 10) == 1 and "弹幕" in sidecar.read_text(encoding="utf-8")
    print("self-test passed")

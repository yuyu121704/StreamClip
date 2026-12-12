"""Offline Qt editor checks with real media, isolated from the user's library."""
from pathlib import Path
import json
import os
import subprocess
import tempfile
from unittest.mock import patch

from quick_ui_test import Qt, QTest, QEvent, QMediaPlayer, QObject, QGuiApplication, QQuickStyle, QUrl, qml_call, wait_for, ui


def check_upload_preview(application, window, bridge, db, clip_id, click):
    uid = db.create_upload(clip_id, "已完成稿件", "", "", 21)
    db.update_upload(uid, "success", bvid="BV1ab411c7mD")
    qml_call(window, "window.page = WorkspacePages.Uploads")

    # The editor fixture is a short clip with risk flags. A public default must still preview as private.
    bridge.settings.publish_visibility = "public"
    account = db.upsert_cookie_account("离线预览账号", "SESSDATA=offline", "publish")
    pending = db.create_upload(clip_id, "标题", "简介", " 直播,直播 ", 21, account_id=account, metadata={"auto":True,"visibility":"public"})
    preview = bridge.service.upload_preview(pending)
    assert preview["title"] == "标题" and preview["tag"] == "直播" and preview["is_only_self"] == 1 and preview["copyright"] == 1
    assert Path(preview["cover"]).is_file() and preview["tid"] == 21 and "dtime" not in preview
    try:
        db.update_upload_batch([pending,uid], "不能部分保存", 44)
    except ValueError:
        pass
    else:
        raise AssertionError("A completed upload was edited")
    assert db.get_upload(pending)["tid"] == 21
    db.update_upload_batch([pending], "新标签", 44)
    assert bridge.service.upload_preview(pending)["tag"] == "新标签" and db.get_upload(pending)["tid"] == 44
    bridge.refresh()
    wait_for(application, lambda: bridge.workspace["stats"].get("uploads", 0) >= 2)
    pages = window.findChild(QObject, "workspacePages")
    qml_call(pages, f"selectedUpload = ({{id:{pending}}})")
    click("previewUploadButton")
    dialog = window.findChild(QObject,"uploadPreview")
    wait_for(application, lambda: dialog.property("opened"))
    assert qml_call(dialog, "details.account")[0] == "离线预览账号"
    assert qml_call(dialog, "details.tid")[0] == 44
    assert qml_call(dialog, "details.is_only_self")[0] == 1
    assert window.findChild(QObject, "openPrivateReview") is None
    assert window.findChild(QObject, "privateReview") is None
    qml_call(dialog, "close()")


def check_editor(application):
    with tempfile.TemporaryDirectory(prefix="streamclip-editor-") as folder:
        root = Path(folder)
        ffmpeg = Path(os.environ.get("LIVECLIP_TEST_FFMPEG", str(Path(ui.__file__).parent / "tools/ffmpeg.exe")))
        settings = ui.core.Settings(base_dir=folder, ffmpeg_path=str(ffmpeg), ffprobe_path=str(ffmpeg.with_name("ffprobe.exe")),
                                    auto_slice=False, subtitle_burn_enabled=False, cover_text_enabled=False)
        settings.ensure_dirs()
        source = root / "source.mp4"
        subprocess.run([str(ffmpeg), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10:d=5",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(source)], check=True)
        db = ui.core.Database(root / "app.db")
        service = ui.core.RecorderService(settings, db, ui.queue.Queue())
        bridge = ui.Bridge(settings, db, service, settings_path=root / "config.json")
        rid = db.create_recording("room", "editor", "编辑测试", str(source), ui.core.now_text())
        db.finish_recording(rid, "complete", str(source), ui.core.now_text(), 5)
        transcript = source.with_suffix(".transcript.json")
        transcript.write_text(json.dumps({"segments": [{"start": 1, "end": 2, "text": "这句从一秒开始"}]}), encoding="utf-8")
        chat = source.with_suffix(".danmaku.jsonl")
        chat.write_text('{"offset":1.5,"text":"高光"}\n', encoding="utf-8")
        db.update_recording_analysis(rid, str(transcript), "", [], danmaku_path=str(chat))
        engine = ui.create_engine(bridge)
        editor_errors = []
        engine.warnings.connect(lambda warnings: editor_errors.extend(
            warning.toString() for warning in warnings if "RangeError" in warning.description()))
        window = engine.rootObjects()[0]
        def click(name):
            button = window.findChild(QObject, name)
            assert button is not None and button.property("enabled"), name
            qml_call(button, "clicked()")
        try:
            bridge.selectRecording(rid)
            wait_for(application, lambda: bridge.detail["canAnalyze"])
            qml_call(window, "window.page = WorkspacePages.Recordings")
            click("openRecordingEditor")
            editor = window.findChild(QObject, "clipEditor")
            wait_for(application, lambda: editor.property("opened"))
            assert qml_call(editor, "clock(90000)")[0] == "25:00:00.00"
            player = editor.findChild(QMediaPlayer, "editorPlayer")
            wait_for(application, lambda: player and player.videoSink().videoFrame().isValid())
            assert not editor_errors, editor_errors
            cover = editor.findChild(QObject, "editorCoverText")
            render = editor.findChild(QObject, "editorRender")
            multiline = "第一行\n第二行\n第三行\n第四行"
            cover.setProperty("text", multiline + "\n第五行")
            assert not render.property("enabled")
            cover.setProperty("text", multiline)
            assert render.property("enabled")
            assert qml_call(editor, "draft.segments[0].text")[0] == "这句从一秒开始"
            assert qml_call(editor, "draft.density.reduce((a,b)=>a+b,0)")[0] == 1
            qml_call(editor, "setRange(0.5,3.5)")
            with patch.object(ui.core.LLMClient, "vision", side_effect=AssertionError("manual edit called AI")):
                click("editorRender")
                wait_for(application, lambda: not editor.property("opened"))
                wait_for(application, lambda: any(row["status"] == "complete" for row in db.list_clips()), 30)
                first = db.list_clips()[0]
                assert first["start_time"] == .5 and first["end_time"] == 3.5 and not db.list_uploads()
                assert abs(service.ffmpeg.duration(Path(first["path"])) - 3) < .3
                original = Path(first["path"]).read_bytes()
                bridge.selectClip(first["id"])
                wait_for(application, lambda: bridge.workspace["clip"].get("id") == first["id"])
                qml_call(window, "window.page = WorkspacePages.Clips")
                playback = window.findChild(QMediaPlayer,"clipPlayer")
                window.requestActivate()
                wait_for(application, lambda: playback.duration()>0)
                QTest.keyClick(window, Qt.Key_Space)
                wait_for(application, lambda: playback.position()>100)
                QTest.keyClick(window, Qt.Key_Space)
                wait_for(application, lambda: playback.playbackState()==QMediaPlayer.PausedState)
                click("openExistingEditor")
                wait_for(application, lambda: editor.property("opened"))
                wait_for(application, lambda: player.playbackState() == QMediaPlayer.PausedState and player.position() == 500)
                assert cover.property("text") == multiline
                qml_call(editor, "seek(2.5)")
                wait_for(application, lambda: player.position() == 2500)
                assert qml_call(editor, "draft.frameTimes.length > 0")[0]
                qml_call(editor, "chooseFrame(0)")
                click("editorEndLater")
                click("editorRender")
                wait_for(application, lambda: len([row for row in db.list_tasks() if row["status"] == "complete"]) == 2, 30)
                edited = db.list_clips()[0]
                assert edited["end_time"] == 4 and edited["path"] != first["path"]
                meta = db.clip_review(edited["id"])[2]
                assert meta["cover_text"] == multiline and not editor_errors, editor_errors
                assert meta["representative_timestamp"] == meta["editor_frame_time"]
                assert meta["tags"] == db.clip_review(first["id"])[2]["tags"], "re-rendering keeps the clip's tags"
                assert Path(first["path"]).read_bytes() == original and not db.list_uploads()
            check_upload_preview(application, window, bridge, db, first["id"], click)
        finally:
            bridge.timer.stop()
            bridge._pool.shutdown(wait=True)
            bridge._network.shutdown(wait=True)
            service.stop()
            window.hide()
            for player in window.findChildren(QMediaPlayer):
                player.stop()
                player.setSource(QUrl())
            engine.deleteLater()
            application.sendPostedEvents(None, QEvent.DeferredDelete)


if __name__ == "__main__":
    QQuickStyle.setStyle("Basic")
    check_editor(QGuiApplication([]))

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtMultimedia

Item {
    id: page
    objectName: "songCutsPage"
    signal openClip(int clipId)
    readonly property var library: bridge.songLibrary
    property string roomId: ""
    property real candidateId: 0
    property string statusFilter: ""
    readonly property var room: library.rooms.find(r => r.id === roomId) || ({})
    readonly property var candidates: library.candidates.filter(r => String(r.room_id) === roomId && (!statusFilter || r.status === statusFilter))
    readonly property var selected: candidates.find(r => r.id === candidateId) || ({})
    readonly property var states: ({"live":qsTr("录制中"), "review":qsTr("待确认"), "queued":qsTr("排队中"), "rendering":qsTr("生成中"), "complete":qsTr("已生成"), "removed":qsTr("成品已删除")})

    function stamp(seconds) {
        const ms = Math.round(Math.max(0, Number(seconds) || 0) * 1000)
        const sec = Math.floor(ms / 1000)
        const whole = Math.floor(sec / 3600) + ":" + String(Math.floor(sec / 60) % 60).padStart(2, "0") + ":" + String(sec % 60).padStart(2, "0")
        return ms % 1000 ? whole + "." + String(ms % 1000).padStart(3, "0").replace(/0+$/, "") : whole
    }
    function seconds(value) {
        const text = String(value).trim()
        if (!/^(?:\d+:){0,2}\d+(?:[.,]\d+)?$/.test(text)) return NaN
        return text.replace(",", ".").split(":").reduce((n, part) => n * 60 + Number(part), 0)
    }
    function syncSelection() {
        if (!library.rooms.some(r => r.id === roomId)) roomId = library.rooms.length ? library.rooms[0].id : ""
        if (!candidates.some(c => c.id === candidateId)) candidateId = candidates.length ? candidates[0].id : 0
    }
    property var loadedCandidate: ({})
    function loadEditor() {
        const old = loadedCandidate
        loadedCandidate = selected
        if (old.id !== selected.id || old.status !== selected.status || old.source_path !== selected.source_path) {
            songTitle.text = selected.title || ""
            reviewRange.reset(selected.start || 0, selected.end || 0)
        } else if (editable) {
            // 重扫只同步未改动的字段，正在试听的区间保持原样。
            if (old.title !== selected.title && songTitle.text === old.title && !songTitle.inputMethodComposing)
                songTitle.text = selected.title
            if (old.start !== selected.start && reviewRange.startText === stamp(old.start)) {
                reviewRange.startText = stamp(selected.start)
                if (reviewRange.cursor === old.start && reviewRange.pending < 0 && !reviewRange.playing)
                    reviewRange.cursor = selected.start
            }
            if (old.end !== selected.end && reviewRange.endText === stamp(old.end))
                reviewRange.endText = stamp(selected.end)
        }
    }
    Timer { id: selectionUpdate; interval: 0; onTriggered: page.syncSelection() }
    Timer { id: editorUpdate; interval: 0; onTriggered: page.loadEditor() }
    onLibraryChanged: selectionUpdate.restart()
    onCandidatesChanged: selectionUpdate.restart()
    onSelectedChanged: editorUpdate.restart()
    readonly property string candidateStatus: selected.status || ""
    readonly property bool editable: candidateStatus === "review" || candidateStatus === "removed"
    Component.onCompleted: syncSelection()

    component Group: Rectangle {
        radius: 14
        color: uiTheme.current.colors.surface
    }
    component Caption: Label {
        textFormat: Text.PlainText
        color: uiTheme.current.colors.muted
        wrapMode: Text.Wrap
    }

    component RangeEditor: ColumnLayout {
        id: editor
        property string mediaPath: ""
        property real length: 0
        property real cursor: 0
        property real pending: -1
        property real stopAt: -1
        readonly property bool playing: audioPlayer.playbackState === MediaPlayer.PlayingState
        property alias startText: startField.text
        property alias endText: endField.text
        readonly property real first: page.seconds(startField.text)
        readonly property real last: page.seconds(endField.text)
        readonly property bool valid: first >= 0 && last - first >= 1 && last <= length + 0.25
        function reset(start, end) {
            release()
            startField.text = page.stamp(start)
            endField.text = page.stamp(end)
            cursor = start
        }
        function release() {
            pending = -1
            stopAt = -1
            audioPlayer.stop()
            audioPlayer.source = ""
        }
        Component.onDestruction: release()
        function startAt(position, end) {
            if (!mediaPath || !isFinite(position)) return
            audioPlayer.pause()
            pending = Math.round(position * 1000)
            stopAt = end
            const url = bridge.mediaUrl(mediaPath)
            if (audioPlayer.error !== MediaPlayer.NoError) audioPlayer.source = ""
            if (audioPlayer.source.toString() !== url) audioPlayer.source = url
            playPending()
        }
        function playPending() {
            if (pending < 0 || !audioPlayer.seekable) return
            const ms = pending
            pending = -1
            audioPlayer.setPosition(ms)
            audioPlayer.play()
        }
        Timer { id: pendingPlayback; interval: 0; onTriggered: editor.playPending() }
        MediaPlayer {
            id: audioPlayer
            audioOutput: AudioOutput { volume: 0.8 }
            onSeekableChanged: pendingPlayback.restart()
            onMediaStatusChanged: if (mediaStatus === MediaPlayer.LoadedMedia || mediaStatus === MediaPlayer.BufferedMedia) pendingPlayback.restart()
            onPositionChanged: (position) => {
                if (playbackState !== MediaPlayer.PlayingState) return
                if (!timeline.pressed) editor.cursor = position / 1000
                if (editor.stopAt >= 0 && position >= editor.stopAt * 1000) pause()
            }
            onErrorOccurred: editor.pending = -1
        }
        RowLayout {
            Layout.fillWidth: true
            Label { text: qsTr("起点") }
            RoundedField { id: startField; Layout.fillWidth: true; Layout.minimumWidth: 62; Accessible.name: qsTr("区间起点"); selectByMouse: true }
            Label { text: qsTr("终点") }
            RoundedField { id: endField; Layout.fillWidth: true; Layout.minimumWidth: 62; Accessible.name: qsTr("区间终点"); selectByMouse: true }
        }
        Slider {
            id: timeline
            Layout.fillWidth: true
            from: 0; to: Math.max(1, editor.length)
            value: editor.cursor
            enabled: editor.length > 0
            Accessible.name: qsTr("原录播播放位置")
            onMoved: {
                audioPlayer.pause()
                editor.pending = -1
                editor.cursor = value
            }
        }
        RowLayout {
            Layout.fillWidth: true
            Caption { Layout.fillWidth: true; text: page.stamp(editor.cursor) }
            ActionButton { flat: true; text: qsTr("设为起点"); enabled: editor.length > 0; onClicked: startField.text = page.stamp(editor.cursor) }
            ActionButton { flat: true; text: qsTr("设为终点"); enabled: editor.length > 0; onClicked: endField.text = page.stamp(editor.cursor) }
        }
        RowLayout {
            ActionButton {
                text: qsTr("试听区间"); symbol: "play"; enabled: editor.valid && !!editor.mediaPath
                onClicked: editor.startAt(editor.first, editor.last)
            }
            ActionButton {
                objectName: "songListenEnd"; text: qsTr("听结尾"); enabled: editor.valid && !!editor.mediaPath
                onClicked: editor.startAt(Math.max(editor.first, editor.last - 6), editor.last)
            }
            ActionButton {
                text: editor.playing ? qsTr("暂停") : qsTr("从此处听")
                enabled: !!editor.mediaPath
                onClicked: {
                    if (editor.playing) audioPlayer.pause()
                    else editor.startAt(editor.cursor, -1)
                }
            }
        }
        Caption {
            Layout.fillWidth: true
            visible: !!text
            text: audioPlayer.error !== MediaPlayer.NoError ? qsTr("试听失败 · ") + audioPlayer.errorString :
                  !editor.valid && editor.length > 0 ? qsTr("请填写录播时长内的起止时间，区间至少一秒。") : ""
        }
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 10
        RowLayout {
            Layout.fillWidth: true
            ChoiceBox {
                id: roomChoice
                objectName: "songRoomChoice"
                Layout.preferredWidth: 190
                model: page.library.rooms
                textRole: "label"
                currentIndex: page.library.rooms.findIndex(r => r.id === page.roomId)
                displayText: currentIndex >= 0 ? currentText : qsTr("暂无直播间")
                Accessible.name: qsTr("歌切直播间")
                onActivated: index => { page.roomId = model[index].id }
            }
            ToggleSwitch {
                objectName: "songRoomEnabled"
                text: qsTr("自动歌切")
                enabled: !!page.roomId && !bridge.locked && !bridge.pending.songConfigure
                checked: !!page.room.enabled
                onClicked: {
                    const requested = checked
                    checked = Qt.binding(() => !!page.room.enabled)
                    bridge.perform("songConfigure", {room_id:page.roomId, enabled:requested})
                }
            }
            Item { Layout.fillWidth: true }
            ActionButton {
                text: qsTr("声音样本"); enabled: !!page.roomId && !bridge.locked
                onClicked: sourceDialog.choose(true)
            }
            ActionButton {
                text: qsTr("检测已有录播"); symbol: "search"; enabled: !!page.roomId && !bridge.locked
                onClicked: sourceDialog.choose(false)
            }
        }
        Caption {
            Layout.fillWidth: true
            text: !page.roomId ? qsTr("请先在「直播间」添加主播。") : page.room.reference ?
                  qsTr("本人演唱样本 · 录播 #") + page.room.reference + " · " + page.stamp(page.room.start) + " — " + page.stamp(page.room.end) :
                  qsTr("请从已有录播标记一段主播本人演唱，供自动歌切核对声音。")
        }
        RowLayout {
            Layout.fillWidth: true; Layout.fillHeight: true
            spacing: 10
            Group {
                Layout.preferredWidth: Math.min(355, page.width * 0.36)
                Layout.fillHeight: true
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: 12
                    RowLayout {
                        Layout.fillWidth: true
                        Label { text: qsTr("演唱候选"); font.weight: Font.DemiBold; Layout.fillWidth: true }
                        ChoiceBox {
                            Layout.preferredWidth: 116
                            model: [{label:qsTr("全部状态"),key:""}].concat(Object.keys(page.states).map(key => ({label:page.states[key], key:key})))
                            textRole: "label"
                            Accessible.name: qsTr("筛选歌切状态")
                            onActivated: index => { page.statusFilter = model[index].key }
                        }
                    }
                    ListView {
                        id: songList
                        objectName: "songCandidateList"
                        Layout.fillWidth: true; Layout.fillHeight: true
                        model: page.candidates
                        clip: true; spacing: 2
                        ScrollBar.vertical: ScrollBar {}
                        delegate: ListEntry {
                            required property var modelData
                            width: ListView.view.width; height: 74
                            highlighted: modelData.id === page.candidateId
                            text: (modelData.title || qsTr("未识别曲目")) + " · " + (page.states[modelData.status] || modelData.status) +
                                  "\n" + page.stamp(modelData.start) + " — " + page.stamp(modelData.end)
                            onClicked: page.candidateId = modelData.id
                        }
                        Caption { anchors.centerIn: parent; width: parent.width; horizontalAlignment: Text.AlignHCenter; visible: !songList.count; text: qsTr("暂无演唱候选") }
                    }
                }
            }
            Group {
                Layout.fillWidth: true; Layout.fillHeight: true
                Caption { anchors.centerIn: parent; visible: !page.candidateId; text: qsTr("选择演唱候选以查看或试听。") }
                ScrollView {
                    anchors.fill: parent; anchors.margins: 16
                    visible: !!page.candidateId
                    clip: true; contentWidth: availableWidth
                    ColumnLayout {
                        width: parent.width
                        spacing: 9
                        Label { Layout.fillWidth: true; textFormat: Text.PlainText; wrapMode: Text.Wrap; font.pixelSize: 17; font.weight: Font.DemiBold; text: page.selected.recording_title || "" }
                        Caption { Layout.fillWidth: true; text: (page.states[page.candidateStatus] || "") + (page.selected.reason ? " · " + page.selected.reason : "") }
                        Caption {
                            Layout.fillWidth: true
                            visible: page.candidateStatus === "removed" || page.candidateStatus === "queued"
                            text: page.candidateStatus === "removed" ? qsTr("录播仍保留，可手动重新生成。重新检测不会自动恢复已删除的成品。") :
                                  qsTr("如需修改歌名或区间，请先到任务页取消排队。")
                        }
                        Label { text: qsTr("歌名"); visible: page.editable }
                        RoundedField {
                            id: songTitle; objectName: "songEditTitle"; Layout.fillWidth: true
                            placeholderText: qsTr("填写歌名"); Accessible.name: qsTr("歌名"); visible: page.editable
                        }
                        RangeEditor {
                            id: reviewRange; objectName: "songReviewRange"; Layout.fillWidth: true
                            mediaPath: page.selected.source_path || ""
                            length: Number(page.selected.duration || 0)
                            visible: page.editable
                        }
                        RowLayout {
                            visible: page.editable
                            ActionButton {
                                objectName: "songRenderButton"; operation: "songRender"; primary: true; symbol: "scissors"
                                text: page.candidateStatus === "removed" ? qsTr("重新生成本地歌切") : qsTr("生成本地歌切")
                                enabled: page.editable && !bridge.locked && !working && !bridge.pending.songDismiss && reviewRange.valid && songTitle.text.trim().length > 0
                                onClicked: { reviewRange.release(); bridge.perform("songRender", {id:page.candidateId, title:songTitle.text.trim(), start:reviewRange.first, end:reviewRange.last}) }
                            }
                            ActionButton { text: qsTr("忽略候选"); operation: "songDismiss"; enabled: !bridge.locked && !working && !bridge.pending.songRender; onClicked: { dismissDialog.targetId = page.candidateId; dismissDialog.open() } }
                        }
                        ActionButton {
                            objectName: "songOpenClip"; text: qsTr("查看成品"); primary: true; symbol: "play"
                            visible: page.candidateStatus === "complete"; enabled: !!page.selected.clip_id
                            onClicked: page.openClip(page.selected.clip_id)
                        }
                    }
                }
            }
        }
    }
    AppDialog {
        id: sourceDialog; objectName: "songSourceDialog"
        anchors.centerIn: parent
        width: Math.min(590, page.width - 24)
        modal: true
        property bool referenceMode: false
        property int recordingId: 0
        readonly property var options: page.library.recordings
        readonly property var record: options.find(r => r.id === recordingId) || ({})
        title: referenceMode ? qsTr("主播本人演唱样本") : qsTr("检测已有录播")
        function choose(reference) {
            reviewRange.release()
            referenceMode = reference
            const own = options.find(r => r.room === page.roomId)
            const previous = reference && options.find(r => r.id === page.room.reference)
            selectRecord((previous || own || options[0] || {}).id || 0)
            open()
        }
        function selectRecord(id) {
            recordingId = id
            if (id && id === page.room.reference) sampleRange.reset(page.room.start, page.room.end)
            else sampleRange.reset(0, Math.min(30, record.duration || 0))
        }
        onClosed: sampleRange.release()
        ColumnLayout {
            width: parent.width; spacing: 9
            Label { Layout.fillWidth: true; textFormat: Text.PlainText; text: qsTr("主播 · ") + (page.room.label || "") }
            ChoiceBox {
                objectName: "songSourceChoice"; Layout.fillWidth: true
                model: sourceDialog.options; textRole: "label"
                currentIndex: sourceDialog.options.findIndex(r => r.id === sourceDialog.recordingId)
                displayText: currentIndex < 0 ? qsTr("暂无可选录播") : currentText
                Accessible.name: qsTr("选择录播")
                onActivated: index => sourceDialog.selectRecord(model[index].id)
            }
            Caption { Layout.fillWidth: true; visible: !sourceDialog.options.length; text: qsTr("先完成一次录制，或在「切片 → 录播素材」导入本地媒体。") }
            Caption { Layout.fillWidth: true; visible: sourceDialog.referenceMode && sourceDialog.options.length > 0; text: qsTr("选取 8～60 秒这位主播独唱的录音，尽量避开原唱、合唱和聊天。") }
            RangeEditor {
                id: sampleRange; objectName: "songSampleRange"; Layout.fillWidth: true
                mediaPath: sourceDialog.record.path || ""; length: Number(sourceDialog.record.duration || 0)
                visible: sourceDialog.referenceMode && sourceDialog.options.length > 0
            }
            RowLayout {
                Layout.alignment: Qt.AlignRight
                ActionButton { text: qsTr("关闭"); onClicked: sourceDialog.close() }
                ActionButton {
                    objectName: "songSourceSubmit"; operation: sourceDialog.referenceMode ? "songReference" : "songScan"; text: sourceDialog.referenceMode ? qsTr("保存声音样本") : qsTr("开始检测")
                    primary: true; enabled: !bridge.locked && !working && !!sourceDialog.record.id && (!sourceDialog.referenceMode ||
                        (sampleRange.valid && sampleRange.last - sampleRange.first >= 8 && sampleRange.last - sampleRange.first <= 60))
                    onClicked: {
                        sampleRange.release()
                        const values = {room_id:page.roomId, recording_id:sourceDialog.recordingId}
                        if (sourceDialog.referenceMode) {
                            values.start = sampleRange.first
                            values.end = sampleRange.last
                        }
                        bridge.perform(sourceDialog.referenceMode ? "songReference" : "songScan", values)
                    }
                }
            }
        }
    }
    AppDialog {
        id: dismissDialog
        property int targetId: 0
        title: qsTr("忽略这条候选？")
        anchors.centerIn: parent; modal: true
        standardButtons: Dialog.Yes | Dialog.No
        onAccepted: { reviewRange.release(); bridge.perform("songDismiss", {id:targetId}) }
    }
    Connections {
        target: bridge
        function onActionDone(action, data) {
            if (action === "songScan" || action === "songReference") sourceDialog.close()
        }
    }
}

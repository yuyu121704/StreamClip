import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtMultimedia

AppDialog {
    id: editor
    objectName: "clipEditor"
    title: draft.clip_id ? qsTr("编辑切片") : qsTr("手动切片")
    modal: true
    property var draft: ({})
    property real first: 0
    property real last: 0
    property real point: 0
    property real coverTime: -1
    property bool previewing: false
    function setRange(a, b) {
        first = Math.max(0, Math.min(Number(a), draft.duration - 1))
        last = Math.max(first + 1, Math.min(Number(b), draft.duration))
        if (coverTime < first || coverTime > last - 0.05) coverTime = -1
    }
    function seek(t) {
        point = Math.max(0, Math.min(t, draft.duration))
        media.setPosition(Math.round(point * 1000))
    }
    function chooseFrame(index) {
        const stamp = draft.frameTimes[index]
        if (stamp >= first && stamp <= last - 0.05) { coverTime = stamp; seek(stamp) }
    }
    function clock(t) {
        const centiseconds = Math.round(Math.max(0, t) * 100)
        const pad = function(n) { return String(n).padStart(2, "0") }
        return pad(Math.floor(centiseconds/360000)) + ":" + pad(Math.floor(centiseconds/6000)%60)
                + ":" + pad(Math.floor(centiseconds/100)%60) + "." + pad(centiseconds%100)
    }
    function markIn() { setRange(Math.min(point, last - 1), last) }
    function markOut() { setRange(first, Math.max(point, first + 1)) }
    onClosed: { media.initialPositionPending = false; previewing = false; media.stop(); draft = ({}) }
    Connections {
        target: bridge
        function onActionDone(action, data) {
            if (action === "openEditor") {
                editor.draft = data
                editor.coverTime = -1
                editor.setRange(data.start, data.end)
                titleField.text = data.title
                titlesField.text = data.titles
                coverField.text = data.cover
                editor.point = editor.first
                media.initialPositionPending = true
                editor.open()
                media.positionWhenReady()
            } else if (action === "renderEditor" && editor.opened) editor.close()
            else if (action === "editorFrames" && editor.opened && data.recording_id === editor.draft.recording_id &&
                     data.start === editor.first && data.end === editor.last)
                editor.draft = Object.assign({}, editor.draft, {sheet:data.sheet, frameTimes:data.frameTimes})
        }
    }
    Shortcut { sequence:"I"; enabled:editor.opened && !titleField.activeFocus && !titlesField.activeFocus && !coverField.activeFocus; onActivated:editor.markIn() }
    Shortcut { sequence:"O"; enabled:editor.opened && !titleField.activeFocus && !titlesField.activeFocus && !coverField.activeFocus; onActivated:editor.markOut() }
    MediaPlayer {
        id: media; objectName:"editorPlayer"; source:editor.draft.video || ""; videoOutput: video; audioOutput:AudioOutput {}
        onPositionChanged: {
            if (playbackState === MediaPlayer.PlayingState) editor.point = position / 1000
            if (editor.previewing && position >= editor.last * 1000) { pause(); editor.previewing = false }
        }
        property bool initialPositionPending: false
        function positionWhenReady() {
            if (!initialPositionPending || mediaStatus !== MediaPlayer.LoadedMedia) return
            // Pausing and seeking can synchronously emit LoadedMedia again.
            initialPositionPending = false
            pause()
            editor.seek(editor.point)
        }
        onMediaStatusChanged: positionWhenReady()
    }
    RowLayout {
        anchors.fill:parent; spacing:18
        ColumnLayout {
            Layout.preferredWidth:560; Layout.fillWidth:true; Layout.fillHeight:true
            Rectangle {
                Layout.fillWidth:true; Layout.fillHeight:true; color:"#17191c"; radius:8; clip:true
                VideoOutput { id:video; anchors.fill:parent; fillMode:VideoOutput.PreserveAspectFit }
                Label { anchors.centerIn:parent; color:"white"; visible:media.error !== MediaPlayer.NoError; text:media.errorString; wrapMode:Text.Wrap; width:parent.width-20 }
            }
            Label { text:qsTr("弹幕密度"); color:uiTheme.current.colors.muted; font.pixelSize:12 }
            Row {
                id: strip; Layout.fillWidth:true; Layout.preferredHeight:24
                readonly property real peak: Math.max(1, ...editor.draft.density || [])
                Repeater {
                    model:editor.draft.density || []
                    Rectangle {
                        required property int modelData
                        width:strip.width/72; height:Math.max(1, strip.height*modelData/strip.peak)
                        anchors.bottom:parent.bottom; color:uiTheme.current.colors.primary
                    }
                }
            }
            Slider { Layout.fillWidth:true; Accessible.name:qsTr("录播时间轴"); from:0; to:editor.draft.duration || 1; value:editor.point; onMoved:editor.seek(value) }
            Label { text:qsTr("播放头  ")+editor.clock(editor.point); color:uiTheme.current.colors.muted }
            RowLayout {
                ActionButton { text:qsTr("设为入点 (I)"); onClicked:editor.markIn() }
                ActionButton { text:qsTr("设为出点 (O)"); onClicked:editor.markOut() }
                ActionButton { text:editor.previewing?qsTr("暂停"):qsTr("预览片段"); symbol:"play"; onClicked:{
                    if (editor.previewing) { media.pause(); editor.previewing=false }
                    else { editor.seek(editor.first); editor.previewing=true; media.play() }
                } }
            }
            GridLayout {
                columns:3
                Label { text:qsTr("入点  ")+editor.clock(editor.first) }
                ActionButton { text:qsTr("−0.5 秒"); Accessible.name:qsTr("入点提前半秒"); onClicked:editor.setRange(Math.max(0,editor.first-.5),editor.last) }
                ActionButton { text:qsTr("+0.5 秒"); Accessible.name:qsTr("入点延后半秒"); onClicked:editor.setRange(Math.min(editor.first+.5,editor.last-1),editor.last) }
                Label { text:qsTr("出点  ")+editor.clock(editor.last) }
                ActionButton { text:qsTr("−0.5 秒"); Accessible.name:qsTr("出点提前半秒"); onClicked:editor.setRange(editor.first,editor.last-.5) }
                ActionButton { objectName:"editorEndLater"; text:qsTr("+0.5 秒"); Accessible.name:qsTr("出点延后半秒"); onClicked:editor.setRange(editor.first,editor.last+.5) }
            }
            Label { text:qsTr("逐字稿"); font.bold:true }
            ListView {
                Layout.fillWidth:true; Layout.preferredHeight:100; clip:true; model:editor.draft.segments || []
                ScrollBar.vertical:ScrollBar {}
                Label { visible:parent.count===0; color:uiTheme.current.colors.muted; text:qsTr("暂无逐字稿") }
                delegate:ItemDelegate {
                    required property var modelData
                    width:ListView.view.width
                    text:editor.clock(modelData.start)+"   "+modelData.text
                    onClicked:editor.seek(modelData.start)
                }
            }
        }
        ScrollView {
            Layout.preferredWidth:300; Layout.fillHeight:true; contentWidth:availableWidth; clip:true
            ColumnLayout {
                width:parent.width; spacing:7
                Label { text:qsTr("标题"); font.bold:true }
                RoundedField { id:titleField; Layout.fillWidth:true; Accessible.name:qsTr("切片标题"); maximumLength:80; selectByMouse:true }
                Label { text:qsTr("备选标题（每行一条）") }
                TextArea {
                    id:titlesField; Layout.fillWidth:true; Layout.preferredHeight:62; wrapMode:TextEdit.Wrap; selectByMouse:true; Accessible.name:qsTr("备选标题")
                    background:Rectangle { radius:8; color:uiTheme.current.colors.surface; border.color:titlesField.activeFocus?uiTheme.current.colors.primary:uiTheme.current.colors.fieldBorder }
                }
                Label { text:qsTr("封面文字（最多四行，每行一句）") }
                TextArea {
                    id:coverField; objectName:"editorCoverText"; Layout.fillWidth:true; Layout.preferredHeight:96; wrapMode:TextEdit.Wrap; selectByMouse:true; Accessible.name:qsTr("封面文字")
                    background:Rectangle { radius:8; color:uiTheme.current.colors.surface; border.color:coverField.activeFocus?uiTheme.current.colors.primary:uiTheme.current.colors.fieldBorder }
                }
                Label { text:qsTr("封面帧"); font.bold:true }
                Image { source:editor.draft.sheet || ""; Layout.fillWidth:true; Layout.preferredHeight:visible ? 150 : 0; visible:!!source.toString(); fillMode:Image.PreserveAspectFit }
                Flow {
                    Layout.fillWidth:true; spacing:4
                    Repeater {
                        model:editor.draft.frameTimes || []
                        ActionButton {
                            required property int index; required property real modelData
                            text:String(index+1); Accessible.name:qsTr("候选封面 ")+(index+1)
                            enabled:modelData>=editor.first && modelData<=editor.last-.05
                            primary:editor.coverTime===modelData; onClicked:editor.chooseFrame(index)
                        }
                    }
                }
                ActionButton { text:qsTr("按当前区间取样"); enabled:!bridge.busy; onClicked:bridge.perform("editorFrames",{recording_id:editor.draft.recording_id,start:editor.first,end:editor.last}) }
                ActionButton { text:qsTr("选用播放头画面"); enabled:editor.point>=editor.first && editor.point<=editor.last-.05; onClicked:editor.coverTime=editor.point }
                Label { text:editor.coverTime>=0 ? qsTr("已选  ")+editor.clock(editor.coverTime) : qsTr("将按画面清晰度选择封面"); color:uiTheme.current.colors.muted }
            }
        }
    }
    footer:DialogButtonBox {
        ActionButton { text:qsTr("取消"); onClicked:editor.close() }
        ActionButton {
            objectName:"editorRender"; primary:true; text:editor.draft.clip_id?qsTr("生成编辑副本"):qsTr("生成切片")
            enabled:editor.opened && !!titleField.text.trim() && coverField.text.trim().split("\n").length<=4 && !bridge.busy
            onClicked:bridge.perform("renderEditor",{recording_id:editor.draft.recording_id,clip_id:editor.draft.clip_id,
                start:editor.first,end:editor.last,title:titleField.text,titles:titlesField.text,cover_text:coverField.text,
                frame_time:editor.coverTime>=0 ? editor.coverTime : null})
        }
    }
}

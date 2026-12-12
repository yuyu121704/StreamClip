import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs
import QtMultimedia

Item {
    id: pages
    objectName: "workspacePages"
    enabled: !bridge.locked
    enum Page { Recordings, Tasks, Rooms, Clips, Uploads, Accounts, Settings, Version, Songs }
    property int page: WorkspacePages.Rooms
    property var selectedRoom: ({})
    property var selectedUpload: ({})
    property int settingsCategory: 0
    readonly property string settingsQuery:settingsSearch.text.trim().toLowerCase()
    readonly property bool cloudAsr: settingsForm.values.transcription_provider === "dashscope"
    property string advancedDetail: ""
    readonly property bool advanced: settingsCategory===3 && !settingsQuery
    readonly property bool overview: advanced && !advancedDetail
    readonly property bool showTerms: overview || (!!settingsQuery && "术语管理 候选审核 主播知识库 易错词纠正 字幕纠错 待确认新词 词条".includes(settingsQuery))
    readonly property bool showChecks: overview || (!!settingsQuery && "系统诊断 测试 Bilibili 登录".toLowerCase().includes(settingsQuery))
    onSettingsCategoryChanged: { advancedDetail=""; toolPaths.checked=false }
    function filteredSettings() {
        if (advanced) return bridge.forms.settings[3].filter(field => {
            if (advancedDetail==="search") return field.kind==="secret" || field.key==="mcp_max_tool_rounds"
            if (overview && toolPaths.checked) return field.kind==="file"
            return advancedDetail==="notifications" && field.key.startsWith("notify_")
        })
        if (!settingsQuery) return bridge.forms.settings[settingsCategory]
        const matches=[]
        for (const group of bridge.forms.settings) for (const field of group) {
            let terms=field.label+" "+field.key
            if (field.key.startsWith("notify_")) terms+=" 桌面通知"
            if (field.key==="ffmpeg_path" || field.key==="ffprobe_path") terms+=" 媒体工具 工具路径 ffmpeg_path ffprobe_path"
            if (field.key==="transcription_provider") {
                terms+=" ASR 一键部署 "+field.choices.map(c=>c.label).join(" ")
                if (!cloudAsr) terms+=" "+group.filter(f=>f.key.startsWith("dashscope_")).map(f=>f.label+" "+f.key).join(" ")
            }
            if ((cloudAsr || !field.key.startsWith("dashscope_")) && terms.toLowerCase().includes(settingsQuery)) matches.push(field)
        }
        return matches
    }
    property var modelOptions: bridge.formSettings.llm_model ? [bridge.formSettings.llm_model] : []
    property bool modelsLoading: false
    property var asrModelOptions: [bridge.formSettings.dashscope_model]
    property bool asrModelsLoading: false
    property string asrModelsMessage: ""
    property int deletingClipId: 0
    property string modelsMessage: qsTr("填好地址和 Key 后，连接并获取模型。")
    property bool mediaDetails: false
    property bool showVideo: false
    property int qrAccount: 0
    property string pendingAction: ""
    property var pendingValues: ({})
    signal navigate(int page)
    signal cleanupRequested(string kind)
    function confirm(title, message, action, values) {
        confirmation.title=title; confirmationText.text=message
        pendingAction=action; pendingValues=values; confirmation.open()
    }
    function addRoom() { roomId.text=""; roomName.text=""; addRoomDialog.open() }
    function importMedia(paths) {
        importDialog.sources=paths || []
        importForm.reset({source:importDialog.sources[0] || "",danmaku:"",title:"",hardlink:false,auto_analyze:false})
        importDialog.open()
    }
    function selectUpload(row) {
        if (uploadForm.dirty && row.id!==selectedUpload.id) { confirm("尚未保存","放弃当前稿件字段的修改？","selectUpload",row); return }
        if (uploadForm.dirty) return
        selectedUpload=Object.assign({},row); uploadForm.reset(row)
    }
    function removeUpload(row) {
        const unsaved = uploadForm.dirty && selectedUpload.id === row.id
        confirm("从投稿队列移除", "移除 #" + row.id + "「" + row.title + "」？" +
                (unsaved ? "\n当前未保存的修改将丢失。" : "") +
                "\n\n仅从本地队列移除，保留切片、BV 号和投稿历史，不会删除 B 站稿件。", "removeUpload", {id:row.id})
    }
    function togglePlayback() {
        if (!player.source.toString()) return
        showVideo=true
        if (player.playbackState===MediaPlayer.PlayingState) player.pause()
        else { if(player.mediaStatus===MediaPlayer.EndOfMedia) player.setPosition(0); player.play() }
    }
    function saveEdits() {
        if (page===WorkspacePages.Settings && settingsForm.dirty && settingsSave.enabled) settingsSave.clicked()
        if (page===WorkspacePages.Uploads && uploadForm.dirty && uploadSave.enabled) uploadSave.clicked()
    }
    function deleteSelectedClip() { if (clipDelete.enabled) clipDelete.clicked() }
    signal rowContext(string kind, var row)
    function startLogin(id) { qrAccount=id; qrDialog.open(); bridge.startQr(id) }
    function timeText(milliseconds) { const s=Math.floor(milliseconds/1000); return Math.floor(s/60)+":"+String(s%60).padStart(2,"0") }
    function hasUnsaved() { return settingsForm.dirty || uploadForm.dirty || (roomDialog.opened && roomForm.dirty) || (importDialog.opened && importForm.dirty) || glossaryPanel.hasUnsaved() }
    function pauseVideo() { player.pause() }
    AppDialog {
        id:previewUpload; objectName:"uploadPreview"; title:qsTr("投稿预览"); modal:true; anchors.centerIn:parent
        width:Math.min(pages.width-24,700); height:Math.min(pages.height-24,560)
        property var details:({})
        property bool preparing:false
        ScrollView {
            anchors.fill:parent; contentWidth:availableWidth; clip:true
            ColumnLayout {
                width:parent.width; spacing:8
                Image { source:previewUpload.details.cover || ""; visible:!!source.toString(); Layout.fillWidth:true; Layout.preferredHeight:135; fillMode:Image.PreserveAspectFit }
                Label { text:previewUpload.details.title || ""; font.bold:true; textFormat:Text.PlainText; wrapMode:Text.Wrap; Layout.fillWidth:true }
                Label { text:qsTr("账号  ")+(previewUpload.details.account || "")+"    ·    "+(previewUpload.details.visibility || "")+qsTr("    ·    自制"); textFormat:Text.PlainText; wrapMode:Text.Wrap; Layout.fillWidth:true }
                Label { text:qsTr("分区  ")+(previewUpload.details.tid || "")+qsTr("    ·    无定时发布"); textFormat:Text.PlainText }
                Label { text:qsTr("标签  ")+(previewUpload.details.tag || qsTr("无")); textFormat:Text.PlainText; wrapMode:Text.Wrap; Layout.fillWidth:true }
                Label { text:qsTr("简介  ")+(previewUpload.details.desc || qsTr("无")); textFormat:Text.PlainText; wrapMode:Text.Wrap; Layout.fillWidth:true }
                Label { visible:!!text; text:previewUpload.details.warning || ""; wrapMode:Text.Wrap; textFormat:Text.PlainText; Layout.fillWidth:true; color:uiTheme.current.colors.warning }
                Label { visible:!!text; text:previewUpload.details.blocked || (previewUpload.details.receiptOnly ? qsTr("只核对平台回执，不会再次投稿。") : ""); wrapMode:Text.Wrap; textFormat:Text.PlainText; Layout.fillWidth:true; color:uiTheme.current.colors.warning }
                Label { visible:!previewUpload.details.cover; text:qsTr("封面文件缺失"); color:uiTheme.current.colors.warning }
            }
        }
        footer:DialogButtonBox {
            ActionButton { text:qsTr("关闭"); onClicked:previewUpload.close() }
            ActionButton {
                objectName:"confirmUploadButton"; operation:"submitUpload"; primary:true
                visible:previewUpload.preparing && !!previewUpload.details.confirmation
                enabled:visible && !bridge.locked && !working && !uploadForm.dirty && previewUpload.details.id===pages.selectedUpload.id
                text:previewUpload.details.receiptOnly ? qsTr("核对回执") : (previewUpload.details.is_only_self ? qsTr("确认私密投稿") : qsTr("确认公开投稿"))
                onClicked:bridge.perform("submitUpload",{id:previewUpload.details.id,confirmation:previewUpload.details.confirmation})
            }
        }
    }
    AppDialog {
        id:batchUpload; objectName:"batchUploadDialog"; title:qsTr("批量编辑待投稿稿件"); modal:true; anchors.centerIn:parent
        width:Math.min(pages.width-24,720); height:Math.min(pages.height-24,510)
        property var ids:[]
        ColumnLayout {
            anchors.fill:parent
            ListView {
                Layout.fillWidth:true; Layout.fillHeight:true; model:uploadModel; clip:true; ScrollBar.vertical:ScrollBar {}
                delegate:CheckBox {
                    required property var rowData; width:ListView.view.width
                    text:"#"+rowData.id+"  "+rowData.title+" · "+rowData.state; enabled:!!rowData.editable
                    checked:batchUpload.ids.includes(rowData.id)
                    onToggled:batchUpload.ids=checked ? batchUpload.ids.concat([rowData.id]) : batchUpload.ids.filter(x=>x!==rowData.id)
                }
            }
            RowLayout {
                CheckBox { id:editTags; text:qsTr("修改标签") }
                RoundedField { id:bulkTags; enabled:editTags.checked; placeholderText:qsTr("用逗号分隔，留空可清除"); Layout.fillWidth:true }
            }
            RowLayout {
                CheckBox { id:editCategory; text:qsTr("修改分区") }
                RoundedField { id:bulkTid; enabled:editCategory.checked; placeholderText:qsTr("分区 ID"); Layout.fillWidth:true; validator:IntValidator { bottom:1 } }
            }
        }
        footer:DialogButtonBox {
            ActionButton { text:qsTr("取消"); onClicked:batchUpload.close() }
            ActionButton { primary:true; operation:"batchUpload"; text:qsTr("保存 ")+batchUpload.ids.length+qsTr(" 条")
                enabled:!working && batchUpload.ids.length>0 && (editTags.checked || editCategory.checked) && (!editCategory.checked || bulkTid.acceptableInput)
                onClicked:{ const v={ids:batchUpload.ids,selected:pages.selectedUpload.id || 0}; if(editTags.checked)v.tags=bulkTags.text; if(editCategory.checked)v.tid=Number(bulkTid.text); bridge.perform("batchUpload",v) }
            }
        }
    }
    AppDialog {
        id:diagnosticDialog; objectName:"diagnosticDialog"; title:qsTr("系统诊断"); anchors.centerIn:parent; modal:true
        width:Math.min(650,pages.width-20); height:Math.min(560,pages.height-20)
        ColumnLayout {
            anchors.fill:parent
            ScrollView {
                Layout.fillWidth:true; Layout.fillHeight:true; contentWidth:availableWidth
                TextArea { id:diagnosticOutput; readOnly:true; selectByMouse:true; wrapMode:TextEdit.Wrap; textFormat:TextEdit.PlainText }
            }
            ActionButton { text:qsTr("复制诊断信息"); objectName:"copyDiagnostics"; onClicked:bridge.copyDiagnostic(diagnosticOutput.text) }
        }
    }
    function releaseCleanupClip(ids) {
        if (ids.indexOf(bridge.workspace.clip.id) >= 0) pages.deletingClipId = bridge.workspace.clip.id
    }
    onPageChanged: {
        if (page !== WorkspacePages.Clips) player.pause()
        if (page !== WorkspacePages.Settings) toolPaths.checked=false
    }
    onShowVideoChanged: if (!showVideo) player.pause()

    Connections {
        target: bridge
        function onError(message) { if (!bridge.pending.cleanup && !bridge.pending.deleteClip) pages.deletingClipId=0 }
        function onSettingsChanged() {
            settingsForm.reset(bridge.formSettings)
            tools.checkSaved()
            if (!pages.cloudAsr) {
                pages.asrModelOptions=[bridge.formSettings.dashscope_model]
                pages.asrModelsMessage=""
            }
        }
        function onModelsReady(result) {
            if (result.credentials[0] !== String(settingsForm.values.llm_endpoint).trim() || result.credentials[1] !== String(settingsForm.values.llm_api_key).trim()) return
            pages.modelsLoading=false
            pages.modelsMessage=result.error || (qsTr("已获取 ")+result.models.length+qsTr(" 个模型，选择后保存。"))
            if (!result.error) {
                pages.modelOptions=result.models
                if (result.models.indexOf(settingsForm.values.llm_model)<0) settingsForm.setValue("llm_model",result.models.length===1?result.models[0]:"")
            }
        }
        function onAsrModelsReady(result) {
            if (result.credentials !== String(settingsForm.values.dashscope_api_key).trim()) return
            pages.asrModelsLoading=false
            pages.asrModelsMessage=result.error || (qsTr("已加载 ")+result.models.length+qsTr(" 个录音文件 ASR 模型"))
            if (!result.error) {
                pages.asrModelOptions=result.models
                if (result.models.indexOf(settingsForm.values.dashscope_model)<0)
                    settingsForm.setValue("dashscope_model",result.models.length===1?result.models[0]:"")
            }
        }
        function onActionDone(action, data) {
            if (action === "deleteClip" || action === "cleanup") pages.deletingClipId=0
            if (action === "roomAdd") addRoomDialog.close()
            if (action === "roomRemove" && data.room_id === pages.selectedRoom.room_id) pages.selectedRoom={}
            if (action === "roomSave") { pages.selectedRoom=data.room; roomForm.reset(data.room); roomDialog.close() }
            if (action === "mediaImport") { importDialog.close(); if (pages.page === WorkspacePages.Recordings) pages.navigate(WorkspacePages.Tasks) }
            if (action === "replayDownload") replayDialog.close()
            if ((action === "removeUpload" || action === "cleanup") && data.archived && data.archived.includes(pages.selectedUpload.id)) {
                pages.selectedUpload={}
                uploadForm.reset({})
            }
            if (action === "enqueueClip") { pages.navigate(WorkspacePages.Uploads); pages.selectUpload(data.upload) }
            if (action === "saveUpload") { pages.selectedUpload=data.upload; uploadForm.reset(data.upload) }
            if (action === "selectSearchedUpload") pages.selectUpload(data.upload)
            if (action === "previewUpload" || action === "prepareUpload") {
                previewUpload.preparing=action==="prepareUpload"
                previewUpload.details=data
                previewUpload.open()
            }
            if (action === "submitUpload") { previewUpload.close(); pages.selectUpload(data.upload) }
            if (action === "batchUpload") { batchUpload.close(); if (data.upload) { pages.selectedUpload=data.upload; uploadForm.reset(data.upload) } }
            if (action === "importFont") { settingsForm.setValue("render_font_name",data.render_font_name); settingsForm.setValue("render_font_path",data.render_font_path) }
            if (action === "replays") { if (data.items.length) replayDialog.open(); else { noticeText.text=qsTr("没有找到可用回放。"); notice.open() } }
            if (action === "diagnostics") { diagnosticOutput.text=data.text; diagnosticDialog.open() }
            if (action === "tools" && data.key === tools.checking) { tools.checking=""; tools.result=data }
        }
        function onQrChanged() { if (bridge.qr.state === "success") qrDialog.close() }
    }
    component SettingCaption: ColumnLayout {
        property alias title: heading.text
        property alias hint: description.text
        Layout.fillWidth:true
        spacing:4
        Label { id:heading; font.pixelSize:16; font.weight:Font.DemiBold; color:uiTheme.current.colors.ink }
        Label { id:description; Layout.fillWidth:true; wrapMode:Text.Wrap; color:uiTheme.current.colors.muted; textFormat:Text.PlainText }
    }
    component SettingLine: Rectangle {
        Layout.fillWidth:true; implicitHeight:1; color:uiTheme.current.colors.controlBorder; opacity:0.55
    }
    component DetailButton: ActionButton {
        required property string section
        objectName:"advanced_"+section
        symbol:"chevron-right"
        onClicked:pages.advancedDetail=section
    }
    component Panel: Rectangle { color:uiTheme.current.colors.surface; radius:16 }
    component Empty: Label { textFormat: Text.PlainText; anchors.centerIn:parent; width:parent.width-30; horizontalAlignment:Text.AlignHCenter; wrapMode:Text.Wrap; color:uiTheme.current.colors.muted }

    StackLayout {
        anchors.fill: parent
        // 外层切到录播/任务时仍保留本页状态，不能给原生 StackLayout 传 -2。
        currentIndex: Math.max(0, pages.page-WorkspacePages.Rooms)
        // 直播间
        ColumnLayout {
            RowLayout {
                ActionButton { text:qsTr("添加直播间"); symbol:"plus"; primary:true; onClicked:pages.addRoom() }
                ActionButton { objectName:"checkRooms"; visible:rooms.count>0; text:qsTr("立即检查"); operation:"checkRooms"; enabled:!bridge.locked && !working; onClicked:bridge.perform("checkRooms",{}) }
                ActionButton { text:qsTr("发现回放"); onClicked:{ discoverRoom.text=pages.selectedRoom.room_id||""; discoverDialog.open() } }
            }
            Panel {
                Layout.fillWidth:true; Layout.fillHeight:true
                ListView {
                    id:rooms
                    objectName:"roomList"
                    anchors.fill:parent; anchors.margins:12; clip:true; reuseItems:true; model:roomModel
                    ScrollBar.vertical:ScrollBar {}
                    delegate:ListEntry {
                        id:roomEntry
                        required property var rowData
                        width:ListView.view.width; height:84
                        highlighted:rowData.room_id===pages.selectedRoom.room_id
                        onClicked:pages.selectedRoom=Object.assign({},rowData)
                        contentItem:RowLayout {
                            ColumnLayout {
                                Layout.fillWidth:true
                                Label { textFormat: Text.PlainText; text:rowData.name+" · "+rowData.room_id; font.bold:true; Layout.fillWidth:true; elide:Text.ElideRight }
                                Label { textFormat: Text.PlainText; text:rowData.status+qsTr(" · 监控")+(rowData.enabled?qsTr("已启用"):qsTr("已停用"))+" · "+(rowData.last_title||qsTr("暂无直播标题")); Layout.fillWidth:true; elide:Text.ElideRight }
                                Label { textFormat: Text.PlainText; text:rowData.last_checked||qsTr("尚未检查"); color:uiTheme.current.colors.muted; font.pixelSize:12 }
                            }
                            RowLayout {
                                objectName:"roomActions"
                                visible:roomEntry.highlighted
                                ActionButton { text:qsTr("主播配置"); onClicked:{ roomForm.reset(rowData); roomDialog.open() } }
                                ActionButton { text:rowData.enabled?qsTr("停用监控"):qsTr("启用监控"); operation:"roomToggle"; enabled:!working; onClicked:bridge.perform(operation,rowData) }
                                ActionButton { text:qsTr("开始录制"); operation:"recordStart"; enabled:!working; onClicked:bridge.perform(operation,rowData) }
                                ActionButton { text:qsTr("停止录制"); operation:"recordStop"; enabled:!working; onClicked:bridge.perform(operation,rowData) }
                                ActionButton { text:qsTr("移除"); symbol:"trash"; destructive:true; display:AbstractButton.IconOnly; operation:"roomRemove"; enabled:!working; onClicked:pages.confirm("移除直播间","移除房间 "+rowData.room_id+"？历史录播会保留。",operation,rowData) }
                            }
                        }
                    }
                    Empty { visible:rooms.count===0; text:qsTr("还没有直播间，点击上方添加。") }
                }
            }
        }
        // 切片成品
        ColumnLayout {
            MediaFilters { visible: clipModel.filters.total > 0; Layout.fillWidth:true; library:clipModel; namePrefix:"clip" }
            LibraryEmpty {
                objectName: "clipEmpty"; visible: !clipModel.filters.count
                Layout.fillWidth: true; Layout.fillHeight: true
                symbol: clipModel.filters.total ? "search" : "scissors"
                heading: clipModel.filters.total ? qsTr("没有匹配的成品") : qsTr("还没有切片成品")
                description: clipModel.filters.total ? qsTr("更换主播或日期，或清除筛选查看全部成品。") : qsTr("从录播中剪出第一条片段，完成后就能在这里预览和投稿。")
                actionText: clipModel.filters.total ? qsTr("清除筛选") : qsTr("选择录播素材")
                onActionRequested: if (clipModel.filters.total) clipModel.setFilter("", ""); else pages.navigate(WorkspacePages.Recordings)
            }
            RowLayout {
                visible: clipModel.filters.count > 0
                ActionButton {
                    id:clipDelete; objectName:"deleteClipButton"; visible:!!bridge.workspace.clip.id; text:qsTr("删除切片")
                    symbol:"trash"; destructive:true
                    operation: "deleteClip"
                    enabled:!!bridge.workspace.clip.canDelete&&!bridge.locked && !working
                    onClicked:pages.confirm("删除切片","删除「"+bridge.workspace.clip.title+"」及其本地视频、封面、字幕和预览文件？此操作无法撤销。\n原录播和投稿历史会保留，已发布的平台稿件不会删除。","deleteClip",{id:bridge.workspace.clip.id})
                }
                ActionButton {
                    objectName:"clearClipsButton"; text:qsTr("批量删除"); flat:true
                    symbol:"trash"; destructive:true
                    operation: "cleanup"
                    enabled:clipModel.filters.count>0&&!bridge.locked && !working
                    ToolTip.visible:hovered
                    ToolTip.text:qsTr("删除当前筛选范围内的切片及相关文件")
                    onClicked:pages.cleanupRequested("clips")
                }
                Item { Layout.fillWidth:true }
                ActionButton { visible:!!bridge.workspace.clip.canSubmit; text:qsTr("加入投稿队列"); symbol:"send"; primary:true; operation:"enqueueClip"; enabled:visible&&!bridge.locked && !working; onClicked:bridge.perform("enqueueClip",{id:bridge.workspace.clip.id}) }
            }
            RowLayout {
                visible: clipModel.filters.count > 0
                Layout.fillWidth:true; Layout.fillHeight:true
                spacing:14
                Panel {
                    Layout.preferredWidth:380; Layout.minimumWidth:320; Layout.fillHeight:true
                    ListView {
                        id:clips
                        objectName:"clipList"
                        anchors.fill:parent; anchors.margins:12; clip:true; model:clipModel; reuseItems:true
                        ScrollBar.vertical:ScrollBar {}
                        delegate:ListEntry {
                            required property var rowData
                            id:clipRow
                            TapHandler { acceptedButtons:Qt.RightButton; onTapped:pages.rowContext("clips",clipRow.rowData) }
                            Accessible.name:rowData.title+" · "+rowData.streamerName+" · "+rowData.date
                            width:ListView.view.width; height:96
                            highlighted:rowData.id===bridge.workspace.clip.id
                            contentItem:ColumnLayout {
                                spacing:4
                                Label { textFormat:Text.PlainText; text:"#"+clipRow.rowData.id+"  "+clipRow.rowData.title; wrapMode:Text.Wrap; maximumLineCount:2; elide:Text.ElideRight; Layout.fillWidth:true }
                                Label { textFormat:Text.PlainText; text:clipRow.rowData.duration+" · "+clipRow.rowData.state; color:uiTheme.current.colors.muted; elide:Text.ElideRight; Layout.fillWidth:true }
                                Label { textFormat:Text.PlainText; text:clipRow.rowData.streamerName+" · "+clipRow.rowData.date; color:uiTheme.current.colors.muted; font.pixelSize:12; elide:Text.ElideRight; Layout.fillWidth:true }
                            }
                            onClicked:bridge.selectClip(rowData.id)
                        }
                    }
                }
                ColumnLayout {
                    Layout.fillWidth:true; Layout.minimumWidth:350; Layout.fillHeight:true
                    Label { Layout.fillWidth:true; Layout.fillHeight:true; visible:!bridge.workspace.clip.id; horizontalAlignment:Text.AlignHCenter; verticalAlignment:Text.AlignVCenter; color:uiTheme.current.colors.muted; text:qsTr("选择左侧成品，查看封面或播放视频。") }
                    SegmentedBar {
                        visible:!!bridge.workspace.clip.id; Layout.fillWidth:true; currentIndex:pages.showVideo?1:0
                        onCurrentIndexChanged: if (currentIndex >= 0) pages.showVideo=currentIndex===1
                        PageTab { text:qsTr("成品预览") }
                        PageTab { text:qsTr("视频播放") }
                    }
                    StackLayout {
                        visible:!!bridge.workspace.clip.id; Layout.fillWidth:true; Layout.fillHeight:true; currentIndex:pages.showVideo?1:0
                        ScrollView {
                            contentWidth:availableWidth; clip:true
                            ColumnLayout {
                                width:parent.width; spacing:10
                                Image { source:bridge.workspace.clip.cover||""; fillMode:Image.PreserveAspectFit; asynchronous:true; Layout.fillWidth:true; Layout.preferredHeight:200; visible:source.toString().length>0 }
                                Label { textFormat: Text.PlainText; text:bridge.workspace.clip.title||qsTr("选择左侧切片"); font.bold:true; wrapMode:Text.Wrap; Layout.fillWidth:true }
                                Label { textFormat: Text.PlainText; text:bridge.workspace.clip.info||qsTr("查看封面、选题依据与视频。"); wrapMode:Text.Wrap; Layout.fillWidth:true }
                                RowLayout {
                                    ActionButton { objectName:"openExistingEditor"; text:qsTr("编辑切片"); symbol:"scissors"; enabled:!!bridge.workspace.clip.id&&!bridge.busy; onClicked:bridge.perform("openEditor",{clip_id:bridge.workspace.clip.id}) }
                                    ActionButton { text:qsTr("播放视频"); symbol:"play"; enabled:!!bridge.workspace.clip.video; onClicked:{ pages.showVideo=true; player.play() } }
                                    ActionButton { text:qsTr("候选画面"); enabled:!!bridge.workspace.clip.id; onClicked:{ if (bridge.workspace.clip.candidates) coverDialog.open(); else { noticeText.text=qsTr("这条切片还没有候选画面拼图。"); notice.open() } } }
                                }
                                TextArea { text:bridge.workspace.clip.evidence||""; readOnly:true; selectByMouse:true; wrapMode:TextEdit.Wrap; Layout.fillWidth:true; background:null }
                            }
                        }
                        ColumnLayout {
                            Rectangle {
                                color:"#10151E"; Layout.fillWidth:true; Layout.fillHeight:true
                                VideoOutput { id:video; anchors.fill:parent; fillMode:VideoOutput.PreserveAspectFit }
                                Label { textFormat: Text.PlainText; anchors.centerIn:parent; width:parent.width-24; horizontalAlignment:Text.AlignHCenter; wrapMode:Text.Wrap; color:"white"; text:player.error!==MediaPlayer.NoError ? qsTr("视频无法播放：")+player.errorString : !player.source.toString()?qsTr("切片文件不存在或尚未选择"):"" }
                            }
                            Slider { id:seek; Layout.fillWidth:true; from:0; to:Math.max(1,player.duration); value:player.position; enabled:player.seekable; onMoved:player.setPosition(value) }
                            RowLayout {
                                ActionButton { text:player.playbackState===MediaPlayer.PlayingState?qsTr("暂停"):qsTr("播放"); symbol:player.playbackState===MediaPlayer.PlayingState?"pause":"play"; display:AbstractButton.IconOnly; enabled:!!player.source.toString(); onClicked:{ if(player.playbackState===MediaPlayer.PlayingState) player.pause(); else { if(player.mediaStatus===MediaPlayer.EndOfMedia) player.setPosition(0); player.play() } } }
                                Label { textFormat: Text.PlainText; text:pages.timeText(player.position)+" / "+pages.timeText(player.duration) }
                                Item { Layout.fillWidth:true }
                                Label { textFormat: Text.PlainText; text:qsTr("音量") }
                                Slider { Layout.preferredWidth:100; from:0; to:1; value:0.8; onMoved:audio.volume=value }
                            }
                        }
                    }
                }
            }
        }
        // 投稿队列
        ColumnLayout {
            id: uploadPage
            readonly property bool hasUploads: (bridge.workspace.stats.uploads || 0) > 0
            LibraryEmpty {
                objectName: "uploadEmpty"; visible: !uploadPage.hasUploads
                Layout.fillWidth: true; Layout.fillHeight: true
                symbol: "send"; heading: qsTr("投稿队列为空")
                description: qsTr("从切片成品中选择要投稿的片段，加入队列后在这里核对稿件。")
                actionText: qsTr("查看切片成品"); onActionRequested: pages.navigate(WorkspacePages.Clips)
            }
            RowLayout {
                visible: uploadPage.hasUploads
                ActionButton { text:qsTr("批量编辑"); enabled:!uploadForm.dirty; onClicked:{ batchUpload.ids=[]; editTags.checked=false; editCategory.checked=false; bulkTags.text=""; bulkTid.text=""; batchUpload.open() } }
                ActionButton { objectName:"prepareUploadButton"; text:qsTr("核对并提交"); symbol:"upload"; primary:true; operation:"prepareUpload"
                    enabled:!!pages.selectedUpload.id&&!uploadForm.dirty&&!bridge.locked&&!working&&!bridge.pending.saveUpload&&!bridge.pending.batchUpload
                    onClicked:bridge.perform("prepareUpload",{id:pages.selectedUpload.id}) }
                ActionButton { text:qsTr("检查投稿账号"); operation:"checkLogin"; enabled:!bridge.locked && !working; onClicked:bridge.perform("checkLogin",{}) }
                Label { textFormat: Text.PlainText; text:uploadForm.dirty?qsTr("请先保存投稿字段。"):qsTr("手动稿件需核对并确认，收到 BV 号后等待平台回执。"); color:uiTheme.current.colors.muted; Layout.fillWidth:true; wrapMode:Text.Wrap }
                ActionButton {
                    objectName:"clearUploadsButton"; text:qsTr("清理已完成"); operation:"cleanup"
                    visible:(bridge.workspace.completedUploadCount || 0)>0
                    enabled:!working && !bridge.pending.removeUpload && !uploadForm.dirty
                    onClicked:pages.cleanupRequested("uploads")
                }
            }
            RowLayout {
                visible: uploadPage.hasUploads
                Layout.fillWidth:true; Layout.fillHeight:true
                spacing:14
                Panel {
                    Layout.preferredWidth:380; Layout.minimumWidth:260; Layout.fillHeight:true
                    ListView {
                        id:uploads
                        objectName:"uploadList"
                        anchors.fill:parent; anchors.margins:12; clip:true; model:uploadModel; reuseItems:true
                        ScrollBar.vertical:ScrollBar {}
                        delegate:ListEntry {
                            required property var rowData
                            width:ListView.view.width; height:98
                            id:uploadRow
                            TapHandler { acceptedButtons:Qt.RightButton; onTapped:pages.rowContext("uploads",uploadRow.rowData) }
                            highlighted:rowData.id===pages.selectedUpload.id
                            text:"#"+rowData.id+"  "+rowData.title+"\n"+rowData.state+" · "+(rowData.bvid||qsTr("等待回执"))+qsTr(" · 切片 #")+rowData.clip_id+" · "+rowData.attempts+qsTr(" 次\n")+(rowData.error||rowData.review_warning||"")
                            onClicked:pages.selectUpload(rowData)
                        }
                    }
                }
                ColumnLayout {
                    Layout.fillWidth:true; Layout.minimumWidth:310; Layout.fillHeight:true
                    Label { Layout.fillWidth:true; Layout.fillHeight:true; visible:!pages.selectedUpload.id; horizontalAlignment:Text.AlignHCenter; verticalAlignment:Text.AlignVCenter; color:uiTheme.current.colors.muted; text:qsTr("选择左侧稿件，核对投稿信息。") }
                    ScrollView {
                        visible: !!pages.selectedUpload.id
                        Layout.fillWidth:true; Layout.fillHeight:true; contentWidth:availableWidth; clip:true
                        Column {
                            width:parent.width; spacing:12
                            Label { objectName:"uploadReviewWarning"; width:parent.width; visible:!!text; text:pages.selectedUpload.review_warning||""; textFormat:Text.PlainText; wrapMode:Text.Wrap; color:uiTheme.current.colors.warning }
                        FormFields { id:uploadForm; objectName:"uploadForm"; width:parent.width; fields:bridge.forms.upload; enabled:!!pages.selectedUpload.editable && !bridge.pending.saveUpload && !bridge.pending.prepareUpload }
                        }
                    }
                    RowLayout {
                        visible: !!pages.selectedUpload.id; Layout.alignment:Qt.AlignRight
                        ActionButton { objectName:"previewUploadButton"; text:qsTr("投稿预览"); operation:"previewUpload"; enabled:!!pages.selectedUpload.id&&!uploadForm.dirty&&!working
                            ToolTip.text:uploadForm.dirty?qsTr("先保存字段以预览实际投稿内容"):qsTr("预览已保存的投稿内容"); onClicked:bridge.perform("previewUpload",{id:pages.selectedUpload.id}) }
                        ActionButton { id:uploadSave; text:qsTr("保存投稿字段"); symbol:"save"; primary:true; operation:"saveUpload"; enabled:!!pages.selectedUpload.editable&&uploadForm.dirty&&!bridge.locked && !working; onClicked:bridge.perform("saveUpload",uploadForm.values) }
                    }
                }
            }
        }
        // 账号
        ColumnLayout {
            RowLayout {
                ActionButton { text:qsTr("添加账号"); symbol:"plus"; primary:true; onClicked:pages.startLogin(0) }
                Label { textFormat: Text.PlainText; text:qsTr("用 Bilibili App 扫码，登录信息仅在本机加密保存。"); color:uiTheme.current.colors.muted; wrapMode:Text.Wrap; Layout.fillWidth:true }
            }
            GridLayout {
                columns:2; Layout.fillWidth:true
                Repeater {
                    model:[{role:"download",label:"录制与下载账号"},{role:"publish",label:"投稿账号"}]
                    RowLayout {
                        required property var modelData
                        Layout.fillWidth:true
                        Label { textFormat: Text.PlainText; text:modelData.label }
                        ChoiceBox {
                            Layout.fillWidth:true; textRole:"label"; valueRole:"value"
                            model:[{value:0,label:"未选择"}].concat(bridge.workspace.accounts.filter(a=>a.enabled&&["both",modelData.role].indexOf(a.role)>=0).map(a=>({value:a.id,label:a.name})))
                            currentIndex:{ const selected=modelData.role==="download"?bridge.workspace.downloadAccount:bridge.workspace.publishAccount; for(let i=0;i<model.length;i++) if(model[i].value===selected)return i; return 0 }
                            onActivated:bridge.perform("accountSelect",{role:modelData.role,id:currentValue})
                        }
                    }
                }
            }
            Panel {
                Layout.fillWidth:true; Layout.fillHeight:true
                ListView {
                    id:accounts
                    objectName:"accountList"
                    anchors.fill:parent; anchors.margins:16; clip:true; model:bridge.workspace.accounts; reuseItems:true
                    ScrollBar.vertical:ScrollBar {}
                    delegate:RowLayout {
                        required property var modelData
                        width:ListView.view.width; height:100; spacing:14
                        Rectangle {
                            width:64; height:64; radius:32; color:uiTheme.current.colors.selection
                            RoundedImage { anchors.fill:parent; radius:32; source:modelData.avatar||""; fillMode:Image.PreserveAspectFit; visible:source.toString().length>0 }
                            Label { textFormat: Text.PlainText; anchors.centerIn:parent; text:modelData.name.slice(0,1); font.pixelSize:26; visible:!modelData.avatar }
                        }
                        ColumnLayout {
                            Layout.fillWidth:true
                            Label { textFormat: Text.PlainText; text:modelData.name; font.bold:true; Layout.fillWidth:true; elide:Text.ElideRight }
                            Label { textFormat: Text.PlainText; text:"UID "+(modelData.uid||qsTr("待重新登录"))+" · "+(modelData.last_status||qsTr("尚未检查")); color:uiTheme.current.colors.muted; wrapMode:Text.Wrap; Layout.fillWidth:true }
                        }
                        ActionButton { text:qsTr("检查登录"); operation:"checkLogin"; enabled:!bridge.locked && !working; onClicked:bridge.perform("checkLogin",{id:modelData.id}) }
                        ActionButton { text:qsTr("重新扫码"); onClicked:pages.startLogin(modelData.id) }
                        ActionButton { text:qsTr("移除"); symbol:"trash"; destructive:true; display:AbstractButton.IconOnly; operation:"accountRemove"; enabled:!bridge.locked && !working; onClicked:pages.confirm("移除账号","移除「"+modelData.name+"」的本机登录状态？","accountRemove",{id:modelData.id}) }
                    }
                    Empty { visible:accounts.count===0; text:qsTr("还没有登录账号，点击上方添加账号。") }
                }
            }
        }
        // 设置
        ColumnLayout {
            RoundedField { id:settingsSearch; objectName:"settingsSearch"; Layout.fillWidth:true; placeholderText:qsTr("搜索所有设置（名称或字段）"); Accessible.name:placeholderText }
            Label { visible:!!pages.settingsQuery && !settingsForm.fields.length && !pages.showTerms && !pages.showChecks; text:qsTr("没有匹配的设置") }
            SegmentedBar {
                visible:!pages.settingsQuery
                objectName:"settingsTabs"
                Layout.fillWidth:true
                currentIndex:pages.settingsCategory
                onCurrentIndexChanged: if (currentIndex >= 0) pages.settingsCategory=currentIndex
                Repeater {
                    model:["基础与自动化","字幕与封面","语音与 AI","高级设置"]
                    PageTab { required property string modelData; text:modelData }
                }
            }
            Panel {
                Layout.fillWidth:true; Layout.fillHeight:true
                ScrollView {
                    id:settingsScroll
                    Connections {
                        target:pages
                        function onAdvancedDetailChanged() { settingsScroll.contentItem.contentY=0 }
                        function onSettingsCategoryChanged() { settingsScroll.contentItem.contentY=0 }
                        function onSettingsQueryChanged() { settingsScroll.contentItem.contentY=0 }
                    }
                    anchors.fill:parent; anchors.margins:18; clip:true; contentWidth:availableWidth
                    ColumnLayout {
                        id:settingsBody
                        readonly property int rowGap:pages.overview && settingsScroll.availableHeight<390 ? 8 : 12
                        width:parent.width; spacing:rowGap
                        RowLayout {
                            visible:pages.settingsCategory!==3 && !pages.settingsQuery
                            Layout.fillWidth:true; spacing:8
                            Label { textFormat: Text.PlainText; text:pages.settingsCategory===0?qsTr("可见性同时用于自动和手动投稿。自动投稿发现风险时仅自己可见。"):pages.settingsCategory===1?qsTr("默认沿用参考封面和字幕样式，日常使用无需调整排版。"):qsTr("语音识别与 AI"); color:uiTheme.current.colors.muted; Layout.fillWidth:pages.settingsCategory!==2; wrapMode:Text.Wrap }
                            ActionButton {
                                objectName:"aliyunApiKeyLink"
                                visible:pages.settingsCategory===2 && pages.cloudAsr
                                text:qsTr("获取 API Key（bailian.console.aliyun.com）")
                                flat:true; font.pixelSize:12; font.underline:true
                                implicitHeight:28; padding:4; leftPadding:6; rightPadding:6
                                ToolTip.visible:hovered
                                ToolTip.text:qsTr("在浏览器中打开阿里云百炼 API Key 管理页面")
                                HoverHandler { cursorShape:Qt.PointingHandCursor }
                                onClicked:Qt.openUrlExternally("https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key")
                            }
                            Item { visible:pages.settingsCategory===2; Layout.fillWidth:true }
                        }
                        ToggleSwitch { text:qsTr("自定义字体与排版"); visible:!pages.settingsQuery && pages.settingsCategory===1; checked:pages.mediaDetails; onToggled:pages.mediaDetails=checked }
                        RowLayout {
                            visible:pages.showTerms; Layout.minimumHeight:60
                            SettingCaption { title:qsTr("主播知识库"); hint:qsTr("记录常用梗和标题偏好，纠正字幕里常写错的名字。") }
                            ActionButton { objectName:"openGlossary"; text:qsTr("管理知识库"); primary:true; onClicked:glossaryPanel.open() }
                        }
                        ColumnLayout {
                            visible:pages.overview; Layout.fillWidth:true; spacing:settingsBody.rowGap
                            SettingLine {}
                            RowLayout {
                                Layout.minimumHeight:52; spacing:18
                                SettingCaption {
                                    title:qsTr("联网查词")
                                    readonly property var services: [String(settingsForm.values.brave_api_key||"").trim()?"Brave":"",String(settingsForm.values.tavily_api_key||"").trim()?"Tavily":""].filter(Boolean)
                                    hint: services.length ? services.join("、")+qsTr(" 已填密钥 · 最多 %1 轮").arg(settingsForm.values.mcp_max_tool_rounds) : qsTr("用 Brave 或 Tavily 核实专有名词，可从环境变量读取密钥。")
                                }
                                ToggleSwitch {
                                    objectName:"toggle_mcp_enabled"; Accessible.name:qsTr("启用联网查词")
                                    checked:!!settingsForm.values.mcp_enabled
                                    onToggled:settingsForm.setValue("mcp_enabled",checked)
                                }
                                DetailButton { section:"search"; text:qsTr("配置查词") }
                            }
                            SettingLine {}
                            RowLayout {
                                id:tools
                                readonly property var values:({ffmpeg_path:settingsForm.values.ffmpeg_path,ffprobe_path:settingsForm.values.ffprobe_path,media_profile:settingsForm.values.media_profile})
                                readonly property string key:JSON.stringify(values)
                                readonly property bool current:result.key===key
                                readonly property bool expanded:pages.overview ? toolPaths.checked :
                                    !!pages.settingsQuery && settingsForm.fields.some(f=>f.key==="ffmpeg_path" || f.key==="ffprobe_path")
                                readonly property bool active:pages.page===WorkspacePages.Settings && (pages.overview || expanded)
                                property var result:({})
                                property string checking:""
                                function check() {
                                    if (key===checking) return
                                    checking=key
                                    bridge.checkTools(key,values)
                                }
                                function checkSaved() {
                                    // Never run an unsaved executable until the user explicitly checks it.
                                    if (!active) return
                                    const saved = bridge.formSettings
                                    if ((values.ffmpeg_path==="ffmpeg" && values.ffprobe_path==="ffprobe")
                                            || (values.ffmpeg_path===saved.ffmpeg_path && values.ffprobe_path===saved.ffprobe_path)) check()
                                }
                                onActiveChanged:checkSaved()
                                onKeyChanged:checkSaved()
                                function revealPaths() {
                                    if (!toolPaths.checked || !pages.overview) return
                                    if (pathActions.y+pathActions.height > settingsScroll.contentItem.contentY+settingsScroll.availableHeight)
                                        settingsScroll.contentItem.contentY = tools.mapToItem(settingsBody,0,0).y
                                }
                                Layout.minimumHeight:52; spacing:18
                                SettingCaption {
                                    title:qsTr("媒体处理")
                                    hint:tools.checking===tools.key ? qsTr("正在检查媒体工具…") :
                                        !tools.current ? qsTr("路径已更改，建议先检查再保存。") :
                                        tools.result.error ? qsTr("媒体工具不可用，请检查路径。") : tools.result.message
                                }
                                ChoiceBox {
                                    objectName:"advancedProfile"; Accessible.name:qsTr("媒体处理性能模式")
                                    Layout.preferredWidth:132; textRole:"label"; valueRole:"value"
                                    model:bridge.forms.settings[3].find(f=>f.key==="media_profile").choices
                                    currentIndex:model.findIndex(c=>c.value===settingsForm.values.media_profile)
                                    onActivated:settingsForm.setValue("media_profile",currentValue)
                                }
                                ActionButton {
                                    id:toolPaths; objectName:"advanced_media"; checkable:true
                                    symbol:checked ? "chevron-down" : "chevron-right"
                                    text:checked ? qsTr("收起路径") : tools.current && tools.result.error ? qsTr("修复路径") : qsTr("工具路径")
                                    onClicked:Qt.callLater(tools.revealPaths)
                                }
                            }
                        }
                        RowLayout {
                            visible:pages.advanced && !!pages.advancedDetail; spacing:16
                            ActionButton { objectName:"advancedBack"; symbol:"chevron-left"; text:qsTr("高级设置"); onClicked:pages.advancedDetail="" }
                            SettingCaption {
                                title:pages.advancedDetail==="search"?qsTr("联网查词"):qsTr("桌面通知")
                                hint:pages.advancedDetail==="search"?qsTr("Brave 和 Tavily 任选一个即可。搜索轮次是每次请求的上限，测试会发送一次公开搜索。")
                                    :qsTr("选择需要在桌面提醒的事件。")
                            }
                        }
                        FormFields {
                            id:settingsForm
                            objectName:"settingsForm"
                            Layout.fillWidth:true
                            fields:pages.filteredSettings()
                            visible:tools.expanded || (!pages.overview && (!!pages.settingsQuery||pages.settingsCategory!==1||pages.mediaDetails))
                            Layout.maximumWidth:pages.advanced && pages.advancedDetail==="search" ? 600 : Infinity
                            models:pages.modelOptions
                            asrModels:pages.asrModelOptions
                            asrModelsLoading:pages.asrModelsLoading
                            asrModelsMessage:pages.asrModelsMessage
                            onLoadAsrModels:{ pages.asrModelsLoading=true; bridge.fetchAsrModels(values) }
                            Component.onCompleted:reset(bridge.formSettings)
                            onEdited:function(key) {
                                if(key==="llm_endpoint"||key==="llm_api_key") { pages.modelOptions=[]; pages.modelsLoading=false; pages.modelsMessage=qsTr("地址或 Key 已改变，请重新获取模型。"); setValue("llm_model","") }
                                if(key==="transcription_provider" && !pages.cloudAsr && pages.asrModelsLoading) {
                                    bridge.invalidateAsrModels()
                                    pages.asrModelsLoading=false
                                }
                                if(key==="dashscope_api_key") {
                                    bridge.invalidateAsrModels()
                                    pages.asrModelsLoading=false
                                    pages.asrModelsMessage=qsTr("ASR Key 已改变，模型列表待重新加载。")
                                    pages.asrModelOptions=[bridge.formSettings.dashscope_model]
                                    setValue("dashscope_model",bridge.formSettings.dashscope_model)
                                }
                            }
                        }
                        ActionButton { id:testAI; objectName:"testAI"; Accessible.description:qsTr("测试 AI 连接与密钥，读取模型列表"); text:pages.modelsLoading?qsTr("连接中…"):qsTr("连接并获取模型"); visible:pages.settingsCategory===2 && (!pages.settingsQuery || settingsForm.fields.some(f=>f.key.startsWith("llm_"))); enabled:!pages.modelsLoading; primary:true; onClicked:{ pages.modelsLoading=true; bridge.fetchModels(settingsForm.values) } }
                        Label { textFormat: Text.PlainText; text:pages.modelsMessage; visible:testAI.visible && !!text; color:uiTheme.current.colors.muted; wrapMode:Text.Wrap; Layout.fillWidth:true }
                        RowLayout {
                            visible:pages.advanced && pages.advancedDetail==="search"
                            Repeater {
                                model:[["Brave","testBrave"],["Tavily","testTavily"]]
                                ActionButton {
                                    required property var modelData
                                    objectName:modelData[1]; text:qsTr("测试 ")+modelData[0]; operation:modelData[1]; enabled:!bridge.locked&&!working
                                    ToolTip.text:qsTr("发送一次公开测试搜索")
                                    onClicked:bridge.perform(modelData[1],settingsForm.values)
                                }
                            }
                        }
                        RowLayout {
                            visible:!pages.settingsQuery && pages.settingsCategory===1&&pages.mediaDetails
                            Label { textFormat: Text.PlainText; text:qsTr("系统字体") }
                            ChoiceBox { Layout.fillWidth:true; model:bridge.forms.fonts; editable:true; onActivated:settingsForm.setValue("render_font_name",currentText) }
                            ActionButton { text:qsTr("使用系统字体"); onClicked:settingsForm.setValue("render_font_path","") }
                        }
                        RowLayout {
                            id:pathActions
                            visible:tools.expanded; Layout.fillWidth:true; spacing:12
                            ActionButton {
                                objectName:"checkTools"; text:tools.checking===tools.key ? qsTr("检查中…") : qsTr("检查媒体工具")
                                enabled:!tools.checking; onClicked:tools.check()
                            }
                            ActionButton {
                                objectName:"resetTools"; text:qsTr("恢复自动查找"); flat:true
                                onClicked:{
                                    settingsForm.setValue("ffmpeg_path","ffmpeg")
                                    settingsForm.setValue("ffprobe_path","ffprobe")
                                    tools.check()
                                }
                            }
                            Label {
                                objectName:"mediaToolStatus"; Layout.fillWidth:true; wrapMode:Text.WrapAnywhere; textFormat:Text.PlainText
                                color:tools.current && tools.result.error ? uiTheme.current.colors.warning : uiTheme.current.colors.muted
                                text:tools.checking===tools.key ? "" : tools.current && tools.result.error ? tools.result.error :
                                    tools.current && pages.settingsQuery ? tools.result.message : qsTr("自动查找会优先使用随附工具。")
                            }
                        }
                        ColumnLayout {
                            visible:pages.overview; Layout.fillWidth:true; spacing:settingsBody.rowGap
                            SettingLine {}
                            RowLayout {
                                Layout.minimumHeight:52
                                SettingCaption {
                                    title:qsTr("桌面通知")
                                    readonly property var options:bridge.forms.settings[3].filter(f=>f.key.startsWith("notify_"))
                                    hint:qsTr("已开启 %1 / %2 项，涵盖录制、投稿、登录和磁盘空间。").arg(options.filter(f=>settingsForm.values[f.key]).length).arg(options.length)
                                }
                                DetailButton { section:"notifications"; text:qsTr("选择通知") }
                            }
                            SettingLine {}
                        }
                        RowLayout {
                            visible:pages.showChecks; Layout.minimumHeight:52
                            SettingCaption { title:qsTr("故障排查"); hint:qsTr("检查投稿账号或查看系统诊断报告。") }
                            ActionButton { objectName:"testBilibili"; text:qsTr("测试 Bilibili 登录"); operation:"testBilibili"; enabled:!bridge.locked&&!working; onClicked:bridge.perform(operation,settingsForm.values) }
                            ActionButton { objectName:"openDiagnostics"; text:qsTr("系统诊断"); operation:"diagnostics"; enabled:!bridge.locked&&!working; onClicked:bridge.perform("diagnostics",{}) }
                        }
                    }
                }
            }
            RowLayout {
                Item { Layout.fillWidth:true }
                Label { textFormat: Text.PlainText; text:settingsForm.dirty?qsTr("有未保存的修改"):qsTr("设置已同步"); color:uiTheme.current.colors.muted }
                ActionButton { objectName:"restoreDefaultsButton"; text:qsTr("恢复默认"); symbol:"rotate-ccw"; enabled:!bridge.locked; onClicked:pages.confirm("恢复默认设置","恢复表单的安全默认值，保存后生效；不会删除录播和任务。","defaults",{}) }
                ActionButton {
                    id:settingsSave; objectName:"saveSettingsButton"; text:qsTr("保存设置"); symbol:"save"; primary:true; operation:"settingsSave"
                    enabled:!bridge.locked && !working && !pages.modelsLoading && !pages.asrModelsLoading
                        && bridge.localAsr[settingsForm.values.transcription_provider]?.state !== "working"
                    onClicked:bridge.perform("settingsSave",settingsForm.values)
                }
            }
        }
    }
    MediaPlayer { id:player; objectName:"clipPlayer"; source:pages.deletingClipId===bridge.workspace.clip.id ? "" : bridge.workspace.clip.video||""; videoOutput:video; audioOutput:AudioOutput { id:audio; volume:0.8 } onSourceChanged:stop() }
    AppDialog {
        id:confirmation; objectName:"workspaceConfirmation"; anchors.centerIn:parent; width:Math.min(510,pages.width-24); modal:true; standardButtons:Dialog.Yes|Dialog.No
        destructive:["deleteClip","roomRemove","accountRemove","removeUpload"].indexOf(pages.pendingAction)>=0
        onOpened:{ standardButton(Dialog.Yes).text=qsTr("确认"); standardButton(Dialog.No).text=qsTr("取消"); standardButton(Dialog.No).forceActiveFocus() }
        onAccepted:{
            if(pages.pendingAction==="selectUpload") { pages.selectedUpload=pages.pendingValues; uploadForm.reset(pages.pendingValues) }
            else if(pages.pendingAction==="defaults") {
                bridge.invalidateAsrModels()
                settingsForm.reset(bridge.defaultSettings); settingsForm.dirty=true
                pages.modelOptions=[]; settingsForm.setValue("llm_model","")
                pages.asrModelOptions=[bridge.defaultSettings.dashscope_model]
                pages.asrModelsLoading=false; pages.asrModelsMessage=""
            }
            else if(pages.pendingAction==="deleteClip") { pages.deletingClipId=pages.pendingValues.id; bridge.perform(pages.pendingAction,pages.pendingValues) }
            else bridge.perform(pages.pendingAction,pages.pendingValues)
        }
        Label { textFormat: Text.PlainText; id:confirmationText; width:parent.width; wrapMode:Text.Wrap }
    }
    AppDialog {
        id:addRoomDialog; title:qsTr("添加直播间"); anchors.centerIn:parent; width:440; modal:true
        ColumnLayout {
            width:parent.width
            Label { textFormat: Text.PlainText; text:qsTr("Bilibili 房间号或直播间链接") }
            RoundedField { id:roomId; Layout.fillWidth:true; selectByMouse:true; Accessible.name:qsTr("Bilibili 房间号或直播间链接") }
            Label { textFormat: Text.PlainText; text:qsTr("显示名称（可选）") }
            RoundedField { id:roomName; Layout.fillWidth:true; selectByMouse:true; Accessible.name:qsTr("显示名称") }
            ActionButton { text:qsTr("添加"); primary:true; operation:"roomAdd"; enabled:!bridge.locked && !working&&roomId.text.trim().length>0; Layout.alignment:Qt.AlignRight; onClicked:bridge.perform("roomAdd",{room_id:roomId.text,name:roomName.text}) }
        }
    }
    AppDialog {
        id:roomDialog; title:qsTr("主播配置"); anchors.centerIn:parent; width:Math.min(590,pages.width-20); height:Math.min(620,pages.height-20); modal:true
        ColumnLayout {
            anchors.fill:parent
            ScrollView { Layout.fillWidth:true; Layout.fillHeight:true; contentWidth:availableWidth; clip:true; FormFields { id:roomForm; width:parent.width; fields:bridge.forms.room; accounts:bridge.workspace.accounts } }
            ActionButton { text:qsTr("保存主播配置"); primary:true; operation:"roomSave"; enabled:!bridge.locked && !working; Layout.alignment:Qt.AlignRight; onClicked:bridge.perform("roomSave",roomForm.values) }
        }
    }
    AppDialog {
        id:importDialog; objectName:"importMediaDialog"; property var sources:[]; title:qsTr("导入本地媒体"); parent:Overlay.overlay; anchors.centerIn:parent; width:Math.min(600,parent ? parent.width-32 : 600); modal:true
        ColumnLayout {
            width:parent.width
            Label { visible:importDialog.sources.length>1; text:importDialog.sources.join("\n"); textFormat:Text.PlainText; wrapMode:Text.WrapAnywhere; maximumLineCount:8; elide:Text.ElideRight; Layout.fillWidth:true }
            FormFields { id:importForm; Layout.fillWidth:true; property var linkField:({key:"hardlink",label:"同盘使用硬链接（节省空间，修改原文件会同步）",kind:"bool"}); property var analysisField:({key:"auto_analyze",label:"导入后自动分析，按设置切片并"+(bridge.formSettings.publish_visibility==="public"?"公开":"私密")+"投稿（可能收费）",kind:"bool"}); fields:importDialog.sources.length>1 ? [linkField,analysisField] : [{key:"source",label:"媒体文件",kind:"file"},{key:"danmaku",label:"弹幕文件（可选）",kind:"file"},{key:"title",label:"标题（可留空）",kind:"text"},linkField,analysisField] }
            ActionButton { text:qsTr("导入"); primary:true; operation:"mediaImport"; enabled:!bridge.locked && !working; Layout.alignment:Qt.AlignRight; onClicked:bridge.perform("mediaImport",importDialog.sources.length>1 ? {sources:importDialog.sources,hardlink:importForm.values.hardlink,auto_analyze:importForm.values.auto_analyze} : importForm.values) }
        }
    }
    AppDialog {
        id:discoverDialog; title:qsTr("发现历史回放"); anchors.centerIn:parent; width:430; modal:true
        ColumnLayout { width:parent.width; Label { textFormat: Text.PlainText; text:qsTr("直播间号") } RoundedField { id:discoverRoom; Layout.fillWidth:true; Accessible.name:qsTr("直播间号") } ActionButton { text:qsTr("查找回放"); symbol:"search"; primary:true; operation:"discover"; enabled:!bridge.locked && !working&&discoverRoom.text.trim().length>0; onClicked:{ bridge.perform("discover",{room_id:discoverRoom.text}); discoverDialog.close() } } }
    }
    AppDialog {
        id:replayDialog; title:qsTr("选择回放"); anchors.centerIn:parent; width:Math.min(650,pages.width-20); height:Math.min(500,pages.height-20); modal:true
        onAboutToShow: replayAnalyze.checked=false
        ColumnLayout {
            anchors.fill:parent
            CheckBox { id:replayAnalyze; objectName:"replayAnalyze"; text:bridge.formSettings.publish_visibility==="public" ? qsTr("下载后自动分析、切片并公开投稿（风险稿私密，可能收费）") : qsTr("下载后自动分析、切片并私密投稿（可能收费）") }
            ListView { Layout.fillWidth:true; Layout.fillHeight:true; model:bridge.workspace.replays; clip:true; ScrollBar.vertical:ScrollBar {} delegate:ListEntry { required property var modelData; width:ListView.view.width; height:62; text:(modelData.title||modelData.id)+" · "+(modelData.length||qsTr("未知时长")); enabled:!bridge.locked&&!bridge.pending.replayDownload; onClicked:bridge.perform("replayDownload",Object.assign({},modelData,{auto_analyze:replayAnalyze.checked})) } }
        }
    }
    AppDialog {
        id:qrDialog; title:pages.qrAccount?qsTr("重新扫码登录"):qsTr("添加账号"); anchors.centerIn:parent; width:360; modal:true; onClosed:bridge.cancelQr()
        ColumnLayout {
            width:parent.width
            Label { textFormat: Text.PlainText; text:qsTr("使用 Bilibili App 扫码"); Layout.alignment:Qt.AlignHCenter }
            Image { source:bridge.qr.image; Layout.preferredWidth:270; Layout.preferredHeight:270; Layout.alignment:Qt.AlignHCenter; fillMode:Image.PreserveAspectFit; smooth:false; cache:false }
            Label { textFormat: Text.PlainText; text:bridge.qr.message; Layout.fillWidth:true; wrapMode:Text.Wrap; horizontalAlignment:Text.AlignHCenter }
            RowLayout { Layout.alignment:Qt.AlignHCenter; ActionButton { text:qsTr("刷新二维码"); enabled:bridge.qr.state!=="loading"; onClicked:bridge.startQr(pages.qrAccount) } ActionButton { text:qsTr("取消"); onClicked:qrDialog.close() } }
        }
    }
    AppDialog { id:coverDialog; title:qsTr("候选画面"); anchors.centerIn:parent; width:Math.min(pages.width-20,900); height:Math.min(pages.height-20,620); modal:true; Image { anchors.fill:parent; source:bridge.workspace.clip.candidates||""; fillMode:Image.PreserveAspectFit; asynchronous:true } }
    AppDialog { id:notice; title:qsTr("提示"); anchors.centerIn:parent; width:440; modal:true; standardButtons:Dialog.Ok; onOpened:standardButton(Dialog.Ok).text=qsTr("确定"); Label { textFormat: Text.PlainText; id:noticeText; width:parent.width; wrapMode:Text.Wrap } }
    GlossaryDialog { id:glossaryPanel; preferredRoom:pages.selectedRoom.room_id||""; parent:pages; anchors.centerIn:parent; width:Math.min(pages.width-10,1040); height:Math.min(pages.height-10,710) }
}

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

ApplicationWindow {
    id: window
    width: 1280
    height: 820
    minimumWidth: 1020
    minimumHeight: 680
    visible: true
    title: Qt.application.displayName
    color: uiTheme.current.colors.background
    font.family: "Microsoft YaHei UI"
    font.pixelSize: 14
    palette.window: uiTheme.current.colors.background
    palette.active.windowText: uiTheme.current.colors.ink
    palette.inactive.windowText: uiTheme.current.colors.ink
    palette.active.text: uiTheme.current.colors.ink
    palette.inactive.text: uiTheme.current.colors.ink
    palette.active.base: uiTheme.current.colors.surface
    palette.inactive.base: uiTheme.current.colors.surface
    palette.active.button: uiTheme.current.colors.button
    palette.inactive.button: uiTheme.current.colors.button
    palette.active.buttonText: uiTheme.current.colors.primary
    palette.inactive.buttonText: uiTheme.current.colors.primary
    palette.highlight: uiTheme.current.colors.primary
    palette.highlightedText: uiTheme.current.colors.onPrimary
    palette.alternateBase: uiTheme.current.colors.listHover
    palette.light: uiTheme.current.colors.controlHover
    palette.midlight: uiTheme.current.colors.controlPressed
    palette.mid: uiTheme.current.colors.fieldBorder
    palette.dark: uiTheme.current.colors.muted
    palette.shadow: uiTheme.current.colors.shadow
    palette.brightText: uiTheme.current.colors.onPrimary
    palette.accent: uiTheme.current.colors.primary
    palette.link: uiTheme.current.colors.primary
    palette.linkVisited: uiTheme.current.colors.primaryHover
    palette.placeholderText: uiTheme.current.colors.placeholder
    palette.toolTipBase: uiTheme.current.colors.dialog
    palette.toolTipText: uiTheme.current.colors.ink
    palette.disabled.text: uiTheme.current.colors.disabledInk
    palette.disabled.windowText: uiTheme.current.colors.disabledInk
    palette.disabled.buttonText: uiTheme.current.colors.disabledInk
    palette.disabled.base: uiTheme.current.colors.disabled
    palette.disabled.button: uiTheme.current.colors.disabled
    property bool allowClose: false
    property int page: WorkspacePages.Rooms
    property int lastNonTaskPage: WorkspacePages.Rooms
    property int lastContentPage: WorkspacePages.Recordings
    readonly property bool contentVisible: contentPages.includes(lastNonTaskPage)
    readonly property int sidebarPage: contentVisible ? WorkspacePages.Recordings : lastNonTaskPage
    readonly property var contentPages: [WorkspacePages.Recordings, WorkspacePages.Clips, WorkspacePages.Uploads]
    property var pageNames: [qsTr("录播素材"), qsTr("任务"), qsTr("直播间"), qsTr("切片成品"), qsTr("投稿队列"), qsTr("账号"), qsTr("设置"), qsTr("版本"), qsTr("歌切")]
    property bool logsOpen: false
    readonly property var currentTaskDrawer: contentVisible ? taskDrawer : lastNonTaskPage === WorkspacePages.Songs ? songTaskDrawer : null
    function openRecordingTask(id) {
        const index = taskModel.indexOfId(id)
        if (index < 0 || !contentVisible) return
        taskDrawer.open()
        taskDrawer.selectTask(index, id)
    }
    function popupHasFocus() {
        for (let item=activeFocusItem; item; item=item.parent) if (item===Overlay.overlay) return true
        return false
    }
    function editingText() { return activeFocusItem && typeof activeFocusItem.selectAll==="function" && !activeFocusItem.readOnly }
    function openMediaSearch() { searchInput.text=""; mediaSearch.matches=[]; mediaSearch.open(); mediaSearch.lookup("") }
    function deleteRecord(row) {
        if (!row.id || bridge.locked || bridge.pending.deleteRecording) return
        confirmationId=row.id; confirmationTitle=row.title; deleteRecordingDialog.open()
    }
    function openRowMenu(kind, row) { rowMenu.kind=kind; rowMenu.row=row; rowMenu.popup() }
    Shortcut { sequences:[StandardKey.Find]; enabled:window.contentVisible && !window.popupHasFocus(); onActivated:window.openMediaSearch() }
    Shortcut { sequence:"Space"; enabled:window.page===WorkspacePages.Clips && !window.popupHasFocus() && !window.editingText(); onActivated:workspacePages.togglePlayback() }
    Shortcut { sequences:[StandardKey.Save]; enabled:!window.popupHasFocus() && [WorkspacePages.Settings,WorkspacePages.Uploads].includes(window.page); onActivated:workspacePages.saveEdits() }
    Shortcut { sequence:"Del"; enabled:!window.popupHasFocus() && !window.editingText() && [WorkspacePages.Recordings,WorkspacePages.Clips].includes(window.page)
        onActivated:{ if(window.page===WorkspacePages.Clips) workspacePages.deleteSelectedClip(); else if(bridge.detail.canDelete) window.deleteRecord(bridge.detail) } }
    Menu {
        id:rowMenu; objectName:"mediaRowMenu"; property string kind; property var row:({})
        MenuItem { text:rowMenu.kind==="uploads"?qsTr("编辑投稿字段"):qsTr("查看详情")
            onTriggered:{ if(rowMenu.kind==="recordings")bridge.selectRecording(rowMenu.row.id); else if(rowMenu.kind==="clips")bridge.selectClip(rowMenu.row.id); else workspacePages.selectUpload(rowMenu.row) } }
        MenuItem { text:rowMenu.kind==="recordings"?qsTr("创建切片"):rowMenu.kind==="clips"?qsTr("编辑切片"):qsTr("投稿预览")
            onTriggered:{ if(rowMenu.kind==="uploads")bridge.perform("previewUpload",{id:rowMenu.row.id}); else if(rowMenu.kind==="clips")bridge.perform("openEditor",{clip_id:rowMenu.row.id}); else bridge.perform("openEditor",{recording_id:rowMenu.row.id}) } }
        MenuItem {
            objectName: "removeUploadItem"
            visible: rowMenu.kind === "uploads"
            height: visible ? implicitHeight : 0
            text: rowMenu.row.removable ? qsTr("从队列移除") :
                  rowMenu.row.cancellable ? (rowMenu.row.cancelling ? qsTr("正在取消…") : qsTr("取消投稿任务")) : qsTr("等待平台确认，暂不可移除")
            enabled: !bridge.locked && !bridge.pending.removeUpload && !bridge.pending.cleanup && !bridge.pending.cancel &&
                     (!!rowMenu.row.removable || (!!rowMenu.row.cancellable && !rowMenu.row.cancelling))
            onTriggered: {
                if (rowMenu.row.removable) workspacePages.removeUpload(rowMenu.row)
                else if (rowMenu.row.cancellable) bridge.command("cancel", String(rowMenu.row.task_id))
            }
        }
    }
    AppDialog {
        id:mediaSearch; objectName:"mediaSearch"; title:qsTr("搜索")+window.pageNames[window.lastNonTaskPage]; modal:true
        anchors.centerIn:parent; width:Math.min(600,window.width-40); height:400
        property var matches:[]; property int token:0; property int limit:100; property bool more:false
        function lookup(text) {
            if (searchInput.text!==text) searchInput.text=text
            debounce.stop()
            bridge.searchMedia(window.page===WorkspacePages.Recordings?"recordings":window.page===WorkspacePages.Clips?"clips":"uploads",text,limit,++token)
        }
        onOpened:searchInput.forceActiveFocus()
        onClosed:{ token++; debounce.stop(); limit=100 }
        Timer { id:debounce; interval:160; onTriggered:mediaSearch.lookup(searchInput.text) }
        ColumnLayout {
            anchors.fill:parent
            RoundedField { id:searchInput; Layout.fillWidth:true; placeholderText:qsTr("输入标题或编号"); onTextEdited:{ mediaSearch.limit=100; debounce.restart() } onAccepted:mediaSearch.lookup(text) }
            ListView {
                Layout.fillWidth:true; Layout.fillHeight:true; clip:true; model:mediaSearch.matches
                ScrollBar.vertical:ScrollBar {}
                delegate:ItemDelegate {
                    required property var modelData; width:ListView.view.width; text:"#"+modelData.id+"  "+modelData.title
                    onClicked:{ mediaSearch.close(); if(window.page===WorkspacePages.Recordings)bridge.selectRecording(modelData.id); else if(window.page===WorkspacePages.Clips)bridge.selectClip(modelData.id); else bridge.perform("selectSearchedUpload",{id:modelData.id}) }
                }
                Label { anchors.centerIn:parent; visible:parent.count===0; text:qsTr("没有匹配的结果") }
            }
            ActionButton { text:qsTr("显示更多"); visible:mediaSearch.more && mediaSearch.limit<5000; onClicked:{ mediaSearch.limit+=100; mediaSearch.lookup(searchInput.text) } }
        }
    }
    DropArea {
        objectName:"mediaDrop"; anchors.fill:parent; z:100; enabled:!bridge.locked && !window.popupHasFocus()
        function receiveUrls(urls) {
            const files=bridge.droppedMedia(urls)
            if(!files.length) return false
            window.page=WorkspacePages.Recordings; workspacePages.importMedia(files); return true
        }
        onDropped:function(event){ if(receiveUrls(event.urls))event.acceptProposedAction() }
    }
    property int confirmationId: 0
    property string confirmationTitle: ""
    property string confirmationUpdateVersion: ""
    property var cleanupSelection: ({ids: []})
    property var cleanupReport: ({message: "", failed: []})
    function confirmCleanup(kind) {
        const selection = bridge.cleanupSelection(kind)
        if (bridge.locked || bridge.pending.cleanup || !selection.ids || !selection.ids.length) return
        cleanupSelection = selection
        cleanupDialog.open()
    }
    readonly property var navigationOrder: [WorkspacePages.Rooms, WorkspacePages.Recordings, WorkspacePages.Songs, WorkspacePages.Accounts, WorkspacePages.Settings, WorkspacePages.Version]
    readonly property var pageIcons: ["clapperboard", "list-checks", "radio", "scissors", "send", "user-round", "settings-2", "refresh-cw", "play"]
    onActiveChanged: if (active) bridge.refreshMotionPreference()
    onPageChanged: {
        if (page === WorkspacePages.Tasks) {
            if (currentTaskDrawer) currentTaskDrawer.open()
            else page = lastNonTaskPage
            return
        }
        lastNonTaskPage = page
        bridge.setSongsOpen(page === WorkspacePages.Songs)
        if (contentPages.includes(page)) lastContentPage = page
        if (taskDrawer.visible) taskDrawer.close()
        if (songTaskDrawer.visible) songTaskDrawer.close()
        if (skinTransition.busy) skinTransition.finish()
        if (bridge.motionEnabled) pageReveal.restart()
        else { pageReveal.stop(); pageStack.opacity = 1 }
    }
    onWidthChanged: { pageReveal.complete(); logMotion.complete(); navigationMotion.complete(); if (skinTransition.busy) skinTransition.finish() }
    onHeightChanged: { pageReveal.complete(); logMotion.complete(); navigationMotion.complete(); if (skinTransition.busy) skinTransition.finish() }
    onLogsOpenChanged: {
        if (!logsOpen && logText.activeFocus) logsButton.forceActiveFocus()
        logMotion.stop()
        logMotion.to = logsOpen ? 120 : 0
        if (bridge.motionEnabled) logMotion.start()
        else logPanel.extent = logMotion.to
    }

    TaskDrawer { id: taskDrawer; songs: false }
    TaskDrawer { id: songTaskDrawer; songs: true }
    component TaskDrawer: Drawer {
        id: drawer
        required property bool songs
        readonly property string groupName: songs ? "songTasks" : "tasks"
        readonly property var counts: bridge.workspace[groupName] || ({})
        property int selectedTask: 0
        readonly property string selectedState: tasks.currentItem && tasks.currentItem.rowData.id === selectedTask ? tasks.currentItem.rowData.state : ""
        function selectTask(index, id) {
            selectedTask = id
            tasks.currentIndex = index
            tasks.positionViewAtIndex(index, ListView.Contain)
        }
        objectName: songs ? "songTaskDrawer" : "taskDrawer"
        interactive: window.currentTaskDrawer === drawer
        edge: Qt.RightEdge
        width: Math.min(window.width - 40, 720)
        height: window.height
        padding: 18
        onClosed: if (window.page === WorkspacePages.Tasks && window.currentTaskDrawer === drawer) window.page = window.lastNonTaskPage
        contentItem: Item {
            ColumnLayout {
                anchors.fill: parent
                anchors.margins: 16
                spacing: 12
                RowLayout {
                    Label { text: drawer.songs ? qsTr("歌切任务") : qsTr("切片任务"); font.pixelSize: 22; font.weight: Font.DemiBold; Layout.fillWidth: true }
                    Action { text: qsTr("关闭"); onClicked: drawer.close() }
                }
                RowLayout {
                    Action { text: qsTr("刷新"); symbol: "refresh-cw"; display: AbstractButton.IconOnly; enabled: !bridge.locked; onClicked: bridge.refresh() }
                    Action { text: qsTr("取消选中"); operation:"cancel"; enabled: ["queued","retry","running"].includes(drawer.selectedState) && !bridge.locked && !working; onClicked: bridge.command("cancel", String(drawer.selectedTask), drawer.groupName) }
                    Action { text: qsTr("重试选中"); symbol: "rotate-ccw"; operation:"retry"; enabled: ["error","cancelled"].includes(drawer.selectedState) && !bridge.locked && !working; onClicked: bridge.command("retry", String(drawer.selectedTask), drawer.groupName) }
                    Action { text: qsTr("批量重试失败"); operation:"retryFailed"; enabled: !bridge.locked && !working; onClicked: bridge.command("retryFailed", "", drawer.groupName) }
                    Item { Layout.fillWidth: true }
                    Action {
                        objectName: drawer.songs ? "clearSongTasksButton" : "clearTasksButton"
                        text: qsTr("一键清理")
                        symbol: "trash"
                        destructive: true
                        operation: "cleanup"
                        enabled: !bridge.locked && !working && (drawer.counts.finished || 0) > 0
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("清理已完成、失败和已取消的任务记录")
                        onClicked: window.confirmCleanup(drawer.groupName)
                    }
                }
                Label { textFormat: Text.PlainText; text: drawer.songs ? qsTr("显示歌切检测和生成任务。") : qsTr("显示录播恢复、媒体导入、回放下载、分析、切片和投稿任务。"); color: uiTheme.current.colors.muted }
                Panel {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    ListView {
                        id: tasks
                        objectName: drawer.songs ? "songTaskList" : "taskList"
                        anchors.fill: parent
                        anchors.margins: 12
                        clip: true
                        model: drawer.songs ? songTaskModel : taskModel
                        reuseItems: true
                        spacing: 6
                        ScrollBar.vertical: ScrollBar {}
                        delegate: ListEntry {
                            id: taskRow
                            required property var rowData
                            required property int index
                            width: ListView.view.width
                            height: taskContent.implicitHeight + 24
                            highlighted: rowData.id === drawer.selectedTask
                            onClicked: drawer.selectTask(index, rowData.id)
                            contentItem: ColumnLayout {
                                id: taskContent
                                Label { textFormat: Text.PlainText; text: "#" + taskRow.rowData.displayId + "  " + taskRow.rowData.kind + "  ·  " + taskRow.rowData.status + "  " + Number(taskRow.rowData.progress).toFixed(0) + "%"; font.bold: true }
                                Label { textFormat: Text.PlainText; text: taskRow.rowData.message || ""; wrapMode: Text.Wrap; Layout.fillWidth: true }
                                Label { textFormat: Text.PlainText; text: taskRow.rowData.error || ""; color: uiTheme.current.colors.danger; visible: text.length > 0; wrapMode: Text.Wrap; Layout.fillWidth: true }
                                Label { textFormat: Text.PlainText; text: taskRow.rowData.updated + qsTr("  ·  尝试 ") + taskRow.rowData.attempts + qsTr(" 次"); color: uiTheme.current.colors.muted; font.pixelSize: 12 }
                            }
                        }
                        Label { textFormat: Text.PlainText; anchors.centerIn: parent; text: qsTr("暂无任务"); visible: tasks.count === 0; color: uiTheme.current.colors.muted }
                    }
                }
            }
        }
    }

    ClipEditor { anchors.centerIn: parent; width: Math.min(1050, window.width - 40); height: Math.min(735, window.height - 40) }
    onClosing: function(event) {
        if (skinTransition.busy) skinTransition.finish()
        event.accepted = allowClose
        if (!allowClose && !bridge.busy) closeDialog.open()
    }
    Connections {
        target: bridge
        function onError(message) { errorMessage.text = message; errorDialog.open() }
        function onNotice(message) { actionNotice.show(message, 2200) }
        function onClosed() { window.allowClose = true; window.close() }
        function onActionDone(action, data) {
            if (action === "mediaSearch" && data.token===mediaSearch.token) { mediaSearch.matches=data.matches; mediaSearch.more=data.more }
            if (action !== "cleanup") return
            if (data.kind === "tasks") taskDrawer.selectedTask = 0
            if (data.kind === "songTasks") songTaskDrawer.selectedTask = 0
            window.cleanupReport = data
            cleanupResultDialog.open()
        }
        function onMotionChanged() {
            if (!bridge.motionEnabled) {
                pageReveal.complete()
                logMotion.complete()
                navigationMotion.complete()
            }
        }
    }

    component Action: ActionButton {}

    ToolTip {
        id: actionNotice
        parent: Overlay.overlay
        anchors.centerIn: parent
    }

    component Panel: Rectangle {
        color: uiTheme.current.colors.surface
        radius: 16
    }

    NumberAnimation {
        id: pageReveal
        target: pageStack
        property: "opacity"
        from: 0.82; to: 1
        duration: 170
        easing.type: Easing.OutCubic
    }
    NumberAnimation {
        id: navigationMotion
        target: navigationSelection
        property: "y"
        duration: 190
        easing.type: Easing.OutCubic
    }
    NumberAnimation {
        id: logMotion
        target: logPanel
        property: "extent"
        duration: window.logsOpen ? 180 : 140
        easing.type: Easing.OutCubic
    }
    Rectangle {
        id: appSurface
        anchors.fill: parent
        color: window.color
    RowLayout {
        anchors.fill: parent
        anchors.margins: 16
        spacing: 16
        Panel {
            Layout.preferredWidth: 174
            Layout.fillHeight: true
            color: uiTheme.current.colors.rail
            ColumnLayout {
                anchors.fill: parent
                anchors.margins: 14
                spacing: 6
                Image {
                    objectName: "studioIcon"
                    Layout.alignment: Qt.AlignHCenter
                    Layout.preferredHeight: 56
                    Layout.preferredWidth: 56
                    source: artRoot + "app-icon.png"
                    fillMode: Image.PreserveAspectFit
                    asynchronous: true
                }
                Label { objectName: "studioName"; textFormat: Text.PlainText; text: window.title; font.pixelSize: 13; font.weight: Font.DemiBold; Layout.alignment: Qt.AlignHCenter; Layout.topMargin: 4 }
                Label { textFormat: Text.PlainText; text: qsTr("创作流程"); font.pixelSize: 11; font.weight: Font.DemiBold; color: uiTheme.current.colors.muted; Layout.topMargin: 16; Layout.leftMargin: 10 }
                Item {
                    Layout.fillWidth: true
                    implicitHeight: navigation.implicitHeight
                    Rectangle {
                        id: navigationSelection
                        objectName: "navigationSelection"
                        readonly property var entry: navigationItems.itemAt(window.navigationOrder.indexOf(window.sidebarPage))
                        readonly property real destination: entry ? entry.y + (entry.modelData === WorkspacePages.Accounts ? 28 : 0) : 0
                        onDestinationChanged: {
                            navigationMotion.stop()
                            navigationMotion.to = destination
                            if (bridge.motionEnabled) navigationMotion.start()
                            else y = destination
                        }
                        x: 0
                        width: parent.width
                        height: 40
                        radius: 10
                        color: uiTheme.current.colors.navSelected
                    }
                    ColumnLayout {
                        id: navigation
                        width: parent.width
                        spacing: 4
                        Repeater {
                            id: navigationItems
                            model: window.navigationOrder
                            Item {
                                required property int modelData
                                required property int index
                                Layout.fillWidth: true
                                implicitHeight: modelData === WorkspacePages.Accounts ? 68 : 40
                                Label { visible: parent.modelData === WorkspacePages.Accounts; text: qsTr("管理"); x: 10; y: 7; font.pixelSize: 11; font.weight: Font.DemiBold; color: uiTheme.current.colors.muted }
                                Action {
                                    objectName: "navigation_" + modelData
                                    y: parent.modelData === WorkspacePages.Accounts ? 28 : 0
                                    width: parent.width
                                    text: modelData === WorkspacePages.Recordings ? qsTr("切片") : window.pageNames[modelData]
                                    flat: true
                                    symbol: window.pageIcons[modelData]
                                    font.weight: window.sidebarPage === modelData ? Font.DemiBold : Font.Normal
                                    leftPadding: 10
                                    rightPadding: 10
                                    Component.onCompleted: contentItem.alignment = Qt.AlignLeft | Qt.AlignVCenter
                                    onClicked: window.page = modelData === WorkspacePages.Recordings ? window.lastContentPage : modelData
                                    Rectangle {
                                        objectName: "updateBadge"
                                        anchors.right: parent.right
                                        anchors.rightMargin: 9
                                        anchors.verticalCenter: parent.verticalCenter
                                        width: 7; height: 7; radius: 3.5
                                        color: uiTheme.current.colors.primary
                                        visible: modelData === WorkspacePages.Version && bridge.updateInfo.hasUpdate
                                    }
                                    Accessible.role: Accessible.PageTab
                                    Accessible.checkable: true
                                    Accessible.checked: window.sidebarPage === modelData
                                    // Keep the shared moving selection visible below transparent nav buttons.
                                    background: Rectangle {
                                        radius: 10
                                        color: parent.hovered && window.sidebarPage !== modelData ? uiTheme.current.colors.navHover : "transparent"
                                        border.color: uiTheme.current.colors.primary
                                        border.width: parent.activeFocus ? 2 : 0
                                    }
                                }
                            }
                        }
                    }
                }
                Item { Layout.fillHeight: true }
                Action {
                    id: skinButton
                    objectName: "skinButton"
                    Layout.alignment: Qt.AlignHCenter
                    Layout.preferredWidth: 48
                    Layout.preferredHeight: 48
                    text: qsTr("切换皮肤：") + uiTheme.nextName
                    symbol: "palette"
                    display: AbstractButton.IconOnly
                    icon.width: 22
                    icon.height: 22
                    primary: true
                    ToolTip.visible: hovered && !skinTransition.busy
                    Accessible.description: qsTr("当前皮肤：") + uiTheme.current.name
                    HoverHandler { cursorShape: Qt.PointingHandCursor }
                    background: Rectangle {
                        radius: width / 2
                        color: skinButton.down ? uiTheme.current.colors.primaryPressed : skinButton.hovered ? uiTheme.current.colors.primaryHover : uiTheme.current.colors.primary
                        Rectangle {
                            anchors.fill: parent
                            anchors.margins: 3
                            radius: width / 2
                            color: "transparent"
                            border.width: 2
                            border.color: uiTheme.current.colors.onPrimary
                            visible: skinButton.activeFocus
                        }
                    }
                    onClicked: skinTransition.switchFrom(skinButton)
                }
            }
        }
        ColumnLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 12
            Item {
                Layout.fillWidth: true
                Layout.preferredHeight: 64
                RoundedImage { id: headerArtwork; objectName: "headerArtwork"; anchors.fill: parent; source: artRoot + uiTheme.current.header; radius: 16; opacity: 0.6 }
                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 20
                    anchors.rightMargin: 16
                    spacing: 10
                    Label {
                        objectName: "pageTitle"
                        text: window.contentVisible ? qsTr("切片") : window.pageNames[window.lastNonTaskPage]
                        font.pixelSize: 22
                        font.weight: Font.DemiBold
                    }
                    SegmentedBar {
                        id: libraryTabs
                        objectName: "libraryTabs"
                        visible: window.contentVisible
                        Layout.preferredWidth: 280
                        currentIndex: window.contentPages.indexOf(window.lastContentPage)
                        onCurrentIndexChanged: if (visible && currentIndex >= 0 && currentIndex < window.contentPages.length)
                            window.page = window.contentPages[currentIndex]
                        PageTab { text: window.pageNames[WorkspacePages.Recordings] }
                        PageTab { text: window.pageNames[WorkspacePages.Clips] }
                        PageTab { text: window.pageNames[WorkspacePages.Uploads] }
                    }
                    Item { Layout.fillWidth: true }
                    Action {
                        objectName: "importLocalMedia"
                        visible: window.lastNonTaskPage === WorkspacePages.Recordings && recordingPage.hasLibrary
                        enabled: !bridge.locked
                        text: qsTranslate("WorkspacePages", "导入本地媒体")
                        symbol: "folder-open"
                        onClicked: workspacePages.importMedia()
                    }
                    Action { visible:window.contentVisible; text:qsTr("搜索"); symbol:"search"; onClicked:window.openMediaSearch() }
                    Action {
                        id: openTaskDrawer
                        objectName: "openTaskDrawer"
                        visible: !!window.currentTaskDrawer
                        readonly property int pending: window.currentTaskDrawer ? window.currentTaskDrawer.counts.pending || 0 : 0
                        text: pending ? qsTr("任务 · ") + pending : qsTr("任务")
                        symbol: "list-checks"
                        Accessible.description: window.contentVisible ? qsTr("打开切片任务") : qsTr("打开歌切任务")
                        onClicked: window.page = WorkspacePages.Tasks
                    }
                }
            }
            StackLayout {
                id: pageStack
                objectName: "pageStack"
                currentIndex: window.lastNonTaskPage === WorkspacePages.Songs ? 3 : window.lastNonTaskPage === WorkspacePages.Version ? 2 : window.lastNonTaskPage === WorkspacePages.Recordings ? 0 : 1
                Layout.fillWidth: true
                Layout.fillHeight: true
                ColumnLayout {
                    id: recordingPage
                    spacing: 12
                    readonly property bool hasLibrary: recordingModel.filters.total > 0
                    readonly property bool hasMatches: recordingModel.filters.count > 0
                    MediaFilters {
                        visible: recordingPage.hasLibrary
                        Layout.fillWidth: true
                        library: recordingModel; namePrefix: "recording"
                    }
                    LibraryEmpty {
                        objectName: "recordingEmpty"
                        visible: !recordingPage.hasMatches
                        Layout.fillWidth: true; Layout.fillHeight: true
                        symbol: recordingPage.hasLibrary ? "search" : "clapperboard"
                        heading: recordingPage.hasLibrary ? qsTr("没有匹配的录播") : qsTr("还没有录播素材")
                        description: recordingPage.hasLibrary ? qsTr("可以更换主播或日期，也可以清除筛选查看全部录播。") : qsTr("导入本地视频，或从直播间录制、下载回放，即可开始切片。")
                        actionText: recordingPage.hasLibrary ? qsTr("清除筛选") : qsTr("导入本地媒体")
                        secondaryText: recordingPage.hasLibrary ? "" : qsTr("前往直播间")
                        enabled: !bridge.locked
                        onActionRequested: if (recordingPage.hasLibrary) recordingModel.setFilter("", ""); else workspacePages.importMedia()
                        onSecondaryRequested: window.page = WorkspacePages.Rooms
                    }
                    RowLayout {
                        visible: recordingPage.hasMatches
                        Layout.fillWidth: true; Layout.fillHeight: true
                        spacing: 12
                        Panel {
                            Layout.preferredWidth: Math.min(360, Math.round(recordingPage.width * 0.36))
                            Layout.minimumWidth: 276
                            Layout.fillHeight: true
                            ColumnLayout {
                                anchors.fill: parent; anchors.margins: 12
                                spacing: 4
                                RowLayout {
                                    Layout.fillWidth: true
                                    Label { text: qsTr("录播列表"); font.pixelSize: 16; font.weight: Font.DemiBold; Layout.fillWidth: true }
                                    ActionButton {
                                        objectName: "clearRecordingsButton"
                                        text: qsTr("批量删除"); flat: true; destructive: true
                                        operation: "cleanup"
                                        enabled: !bridge.locked && !working && recordingPage.hasMatches
                                        ToolTip.visible: hovered
                                        ToolTip.text: qsTr("删除当前筛选范围内的录播及相关文件")
                                        onClicked: window.confirmCleanup("recordings")
                                    }
                                }
                                ListView {
                                    id: records
                                    objectName: "recordingList"
                                    Layout.fillWidth: true
                                    Layout.fillHeight: true
                                    clip: true
                                    model: recordingModel
                                    reuseItems: true
                                    cacheBuffer: 160
                                    spacing: 4
                                    ScrollBar.vertical: ScrollBar {}
                                    delegate: ListEntry {
                                        id: recordRow
                                        TapHandler { acceptedButtons:Qt.RightButton; onTapped:window.openRowMenu("recordings",recordRow.rowData) }
                                        required property var rowData
                                        required property int index
                                        width: ListView.view.width
                                        height: 96
                                        highlighted: rowData.id === bridge.detail.id
                                        onClicked: { records.currentIndex = index; bridge.selectRecording(rowData.id) }
                                        Accessible.name: rowData.title + " · " + rowData.streamerName
                                        ToolTip.visible: hovered
                                        ToolTip.text: rowData.title
                                        Keys.onReturnPressed: clicked()
                                        Keys.onSpacePressed: clicked()
                                        contentItem: ColumnLayout {
                                            spacing: 4
                                            Label { textFormat: Text.PlainText; text: recordRow.rowData.title; font.weight: Font.DemiBold; maximumLineCount: 2; wrapMode: Text.Wrap; elide: Text.ElideRight; Layout.fillWidth: true }
                                            Label {
                                                textFormat: Text.PlainText
                                                readonly property var stage: recordRow.rowData.currentStage || {}
                                                text: "#" + recordRow.rowData.id + "   " + (stage.name ? stage.name+" · "+stage.status+(stage.state==="running"?" "+stage.progress+"%":"") : recordRow.rowData.status) + "   " + recordRow.rowData.duration + "   " + recordRow.rowData.source
                                                color: uiTheme.current.colors.muted; elide: Text.ElideRight; Layout.fillWidth: true
                                                MouseArea { anchors.fill:parent; enabled:!!parent.stage.taskId; cursorShape:Qt.PointingHandCursor; onClicked:{ bridge.selectRecording(recordRow.rowData.id); window.openRecordingTask(parent.stage.taskId) } }
                                            }
                                            Label { textFormat: Text.PlainText; text: recordRow.rowData.streamerName + "  ·  " + recordRow.rowData.started; color: uiTheme.current.colors.muted; font.pixelSize: 12; elide: Text.ElideRight; Layout.fillWidth: true }
                                        }
                                    }
                                }
                            }
                        }
                        Panel {
                            Layout.minimumWidth: 350
                            Layout.fillWidth: true; Layout.fillHeight: true
                            Label {
                                anchors.centerIn: parent
                                visible: !bridge.detail.id
                                text: qsTr("从左侧选择一条录播，查看总结与高光。")
                                color: uiTheme.current.colors.muted
                            }
                            ColumnLayout {
                                visible: !!bridge.detail.id
                                anchors.fill: parent; anchors.margins: 16
                                spacing: 10
                                Label {
                                    objectName: "recordingDetailTitle"
                                    Layout.fillWidth: true
                                    text: bridge.detail.title; textFormat: Text.PlainText
                                    font.pixelSize: 20; font.weight: Font.DemiBold
                                    wrapMode: Text.Wrap; maximumLineCount: 2; elide: Text.ElideRight
                                }
                                RowLayout {
                                    Layout.fillWidth: true; spacing: 8
                                    ActionButton {
                                        visible: !bridge.detail.canRecover
                                        objectName: "openRecordingEditor"; text: qsTr("手动切片"); symbol: "scissors"; primary: true
                                        enabled: !!bridge.detail.id && !bridge.busy && !bridge.locked
                                        onClicked: bridge.perform("openEditor", {recording_id: bridge.detail.id})
                                    }
                                    ActionButton {
                                        objectName: "recoverRecording"; text: qsTr("恢复录播（保留原件）"); symbol: "refresh-cw"; primary: true
                                        visible: !!bridge.detail.canRecover
                                        operation: "recover"; enabled: !bridge.locked && !working
                                        onClicked: bridge.command("recover", String(bridge.detail.id))
                                    }
                                    ActionButton {
                                        visible: !bridge.detail.canRecover
                                        objectName: "reanalyzeButton"; text: qsTr("AI 总结切片"); symbol: "refresh-cw"
                                        operation: "analyze"; enabled: !bridge.locked && !working && bridge.detail.canAnalyze
                                        onClicked: {
                                            window.confirmationId = bridge.detail.id
                                            window.confirmationTitle = bridge.detail.title
                                            analyzeDialog.open()
                                        }
                                    }
                                    Item { Layout.fillWidth: true }
                                    ActionButton {
                                        objectName: "deleteRecordingButton"; text: qsTr("删除录播"); symbol: "trash"
                                        display: AbstractButton.IconOnly; flat: true; destructive: true
                                        operation: "deleteRecording"
                                        enabled: !bridge.locked && !working && bridge.detail.canDelete
                                        onClicked: window.deleteRecord(bridge.detail)
                                    }
                                }
                                Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: uiTheme.current.colors.segmentBorder }
                                SegmentedBar {
                                    id: detailTabs; objectName: "recordingDetailTabs"
                                    Layout.preferredWidth: 282
                                    PageTab { text: qsTr("直播总结") }
                                    PageTab { text: qsTr("高光") + " · " + (bridge.detail.highlights || []).length }
                                    PageTab { text: qsTr("处理进度") }
                                }
                                StackLayout {
                                    Layout.fillWidth: true; Layout.fillHeight: true
                                    currentIndex: detailTabs.currentIndex
                                    ScrollView {
                                        contentWidth: availableWidth; clip: true
                                        TextArea {
                                            objectName: "summaryText"; text: bridge.detail.summary
                                            readOnly: true; selectByMouse: true
                                            wrapMode: TextEdit.Wrap; textFormat: TextEdit.PlainText
                                            padding: 4; background: null
                                        }
                                    }
                                    ListView {
                                        id: highlights; objectName: "recordingHighlights"
                                        clip: true; reuseItems: true
                                        model: bridge.detail.highlights
                                        spacing: 16; ScrollBar.vertical: ScrollBar {}
                                        delegate: ColumnLayout {
                                            required property var modelData
                                            width: ListView.view.width - 12
                                            Label { textFormat: Text.PlainText; text: modelData.title || qsTr("未命名高光"); font.bold: true; wrapMode: Text.Wrap; Layout.fillWidth: true }
                                            Label { textFormat: Text.PlainText; text: modelData.interval + qsTr("  ·  评分 ") + Number(modelData.score || 0).toFixed(1) + qsTr("  ·  置信度 ") + Number(modelData.confidence || 0).toFixed(2) + "  ·  " + modelData.reviewLabel; color: uiTheme.current.colors.muted; wrapMode: Text.Wrap; Layout.fillWidth: true }
                                            Label { textFormat: Text.PlainText; text: modelData.reason || ""; visible: !!text; wrapMode: Text.Wrap; Layout.fillWidth: true }
                                        }
                                        Label { anchors.centerIn: parent; text: qsTr("这条录播暂无高光"); color: uiTheme.current.colors.muted; visible: highlights.count === 0 }
                                    }
                                    ScrollView {
                                        contentWidth: availableWidth; clip: true
                                        ColumnLayout {
                                            width: parent.width; spacing: 4
                                            Repeater {
                                                id: stageRows
                                                model: bridge.detail.stages || []
                                                RowLayout {
                                                    required property var modelData
                                                    Layout.fillWidth: true; spacing: 12
                                                    Label { text: modelData.name; font.weight: Font.DemiBold; Layout.preferredWidth: 52 }
                                                    Label { text: modelData.status + (modelData.state === "running" ? " · " + modelData.progress + "%" : ""); color: uiTheme.current.colors.muted; Layout.fillWidth: true }
                                                    ActionButton { text: qsTr("查看任务"); flat: true; visible: !!modelData.taskId; onClicked: window.openRecordingTask(modelData.taskId) }
                                                }
                                            }
                                            Label {
                                                Layout.fillWidth: true; wrapMode: Text.Wrap; textFormat: Text.PlainText
                                                readonly property var stage: bridge.detail.currentStage || {}
                                                text: stage.error || (stage.eta ? qsTr("预计剩余 ") + stage.eta : "")
                                                color: stage.error ? uiTheme.current.colors.warning : uiTheme.current.colors.muted
                                                visible: !!text
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
                Item {
                    WorkspacePages {
                        id: workspacePages
                        page: Math.min(WorkspacePages.Settings, window.lastNonTaskPage)
                        // 隐藏的页面保留表单状态，但不随录播/任务页缩放反复布局。
                        property real retainedWidth: 0
                        property real retainedHeight: 0
                        width: window.lastNonTaskPage >= WorkspacePages.Rooms && window.lastNonTaskPage < WorkspacePages.Version ? parent.width : retainedWidth
                        height: window.lastNonTaskPage >= WorkspacePages.Rooms && window.lastNonTaskPage < WorkspacePages.Version ? parent.height : retainedHeight
                        onWidthChanged: if (window.lastNonTaskPage >= WorkspacePages.Rooms && window.lastNonTaskPage < WorkspacePages.Version) retainedWidth = width
                        onHeightChanged: if (window.lastNonTaskPage >= WorkspacePages.Rooms && window.lastNonTaskPage < WorkspacePages.Version) retainedHeight = height
                        onNavigate: function(target) { window.page = target }
                        onRowContext:function(kind,row){ window.openRowMenu(kind,row) }
                        onCleanupRequested: function(kind) { window.confirmCleanup(kind) }
                    }
                }
                VersionPage {
                    onInstallRequested: function(version) {
                        window.confirmationUpdateVersion = version
                        installUpdateDialog.open()
                    }
                }
                Loader {
                    active: window.lastNonTaskPage === WorkspacePages.Songs && !window.allowClose
                    sourceComponent: SongCutsPage {
                        onOpenClip: function(clipId) {
                            bridge.selectClip(clipId)
                            window.page = WorkspacePages.Clips
                            workspacePages.showVideo = true
                        }
                    }
                }
            }
            Panel {
                id: logPanel
                objectName: "logPanel"
                property real extent: 0
                visible: extent > 0
                Layout.fillWidth: true
                Layout.minimumHeight: extent
                Layout.maximumHeight: extent
                Layout.preferredHeight: extent
                clip: true
                ScrollView {
                    anchors.fill: parent
                    anchors.margins: 8
                    contentWidth: availableWidth
                    TextArea { id: logText; text: bridge.workspace.logs.join("\n"); readOnly: true; selectByMouse: true; wrapMode: TextEdit.Wrap; font.family: "Consolas"; font.pixelSize: 12; background: null }
                }
            }
            RowLayout {
                Layout.fillWidth: true
                Label { textFormat: Text.PlainText; text: qsTr("处理中…"); visible: bridge.busy; color: uiTheme.current.colors.primary }
                Label { textFormat: Text.PlainText; text: bridge.status; elide: Text.ElideRight; Layout.fillWidth: true; color: uiTheme.current.colors.muted }
                Action {
                    objectName: "updateNoticeButton"
                    text: qsTr("新版本 ") + bridge.updateInfo.latestVersion
                    symbol: "refresh-cw"
                    visible: bridge.updateInfo.hasUpdate && window.page !== WorkspacePages.Version
                    flat: true
                    implicitHeight: 34
                    onClicked: window.page = WorkspacePages.Version
                }
                Action { id: logsButton; objectName: "logsButton"; text: window.logsOpen ? qsTr("收起日志") : qsTr("运行日志"); symbol: "scroll-text"; flat: true; implicitHeight: 34; onClicked: window.logsOpen = !window.logsOpen }
            }
        }
    }
    }
    SkinTransition {
        id: skinTransition
        anchors.fill: parent
        target: appSurface
        artReady: headerArtwork.status === Image.Ready
    }
    AppDialog {
        id: cleanupDialog
        objectName: "cleanupDialog"
        readonly property bool uploads: window.cleanupSelection.kind === "uploads"
        readonly property bool taskCleanup: ["tasks", "songTasks"].includes(window.cleanupSelection.kind)
        title: uploads ? qsTr("清理已完成投稿") : taskCleanup ? qsTr("清理已结束任务") : qsTr("批量删除") + (window.cleanupSelection.kind === "recordings" ? qsTr("录播") : qsTr("切片"))
        destructive: true
        anchors.centerIn: parent
        width: Math.min(560, window.width - 32)
        modal: true
        standardButtons: Dialog.Yes | Dialog.No
        onOpened: {
            standardButton(Dialog.Yes).text = uploads ? qsTr("从队列移除") : taskCleanup ? qsTr("清理任务记录") : qsTr("删除这些文件")
            standardButton(Dialog.No).text = qsTr("取消")
            standardButton(Dialog.No).forceActiveFocus()
        }
        onAccepted: {
            if (bridge.locked || bridge.pending.cleanup) return
            if (window.cleanupSelection.kind === "clips") workspacePages.releaseCleanupClip(window.cleanupSelection.ids)
            bridge.perform("cleanup", window.cleanupSelection)
        }
        Label {
            objectName: "cleanupConfirmationText"
            width: parent.width
            textFormat: Text.PlainText
            wrapMode: Text.Wrap
            text: qsTr("范围：") + (window.cleanupSelection.scope || "") + qsTr("\n共 ") + window.cleanupSelection.ids.length + qsTr(" 条。\n\n") +
                  (cleanupDialog.uploads
                   ? "仅从本地队列移除已完成稿件，保留切片、BV 号和投稿历史，不会删除 B 站稿件。\n\n草稿、失败、处理中和等待平台回执的稿件保留。"
                   : cleanupDialog.taskCleanup
                   ? "将从任务列表移除已完成、失败和已取消的记录；移除后不能在此列表重试。\n\n录播、切片、投稿历史和内部去重数据保留。排队、运行中和等待确认的任务不清理。"
                   : (window.cleanupSelection.kind === "recordings"
                      ? "将永久删除这些录播的原视频、弹幕、字幕、总结及相关缓存。\n已有切片和投稿历史保留。"
                      : "将永久删除这些切片的本地视频、封面、字幕和预览文件。\n原录播、投稿历史和已发布的平台稿件保留。") +
                     "\n\n文件删除无法撤销。正在处理、被共用或删除失败的项目将保留，并报告原因。")
        }
    }
    AppDialog {
        id: cleanupResultDialog
        objectName: "cleanupResultDialog"
        title: qsTr("清理结果")
        anchors.centerIn: parent
        width: Math.min(560, window.width - 32)
        height: window.cleanupReport.failed.length ? Math.min(420, window.height - 64) : 210
        modal: true
        standardButtons: Dialog.Ok
        onOpened: { standardButton(Dialog.Ok).text = qsTr("确定"); standardButton(Dialog.Ok).forceActiveFocus() }
        ColumnLayout {
            anchors.fill: parent
            Label { Layout.fillWidth: true; text: window.cleanupReport.message; textFormat: Text.PlainText; wrapMode: Text.Wrap }
            ScrollView {
                Layout.fillWidth: true
                Layout.fillHeight: true
                visible: window.cleanupReport.failed.length > 0
                contentWidth: availableWidth
                clip: true
                TextArea {
                    readOnly: true
                    selectByMouse: true
                    textFormat: TextEdit.PlainText
                    wrapMode: TextEdit.Wrap
                    text: window.cleanupReport.failed.map(item => "#" + item.id + "：" + item.error).join("\n\n")
                    background: null
                }
            }
        }
    }
    AppDialog {
        id: deleteRecordingDialog
        objectName: "deleteRecordingDialog"
        title: qsTr("删除录播")
        destructive: true
        anchors.centerIn: parent
        width: 520
        modal: true
        standardButtons: Dialog.Yes | Dialog.No
        onOpened: {
            standardButton(Dialog.Yes).text = qsTr("删除录播和文件")
            standardButton(Dialog.No).text = qsTr("取消")
            standardButton(Dialog.No).forceActiveFocus()
        }
        onAccepted: bridge.command("deleteRecording", String(window.confirmationId))
        Label { textFormat: Text.PlainText; width: parent.width; wrapMode: Text.Wrap; text: qsTr("确定删除「") + window.confirmationTitle + qsTr("」？\n\n将删除录播原视频、弹幕、字幕、总结及相关缓存文件，无法撤销。\n已有切片文件和投稿记录会保留。") }
    }
    AppDialog {
        id: analyzeDialog
        title: qsTr("重新 AI 总结切片")
        anchors.centerIn: parent
        width: 520
        modal: true
        standardButtons: Dialog.Yes | Dialog.No
        onOpened: {
            asrOnly.checked = false
            standardButton(Dialog.Yes).text = qsTr("是，重新处理")
            standardButton(Dialog.No).text = qsTr("取消")
            standardButton(Dialog.No).forceActiveFocus()
        }
        onAccepted: bridge.command(asrOnly.checked ? "retranscribe" : "analyze", String(window.confirmationId))
        contentItem: ColumnLayout {
            Label {
                textFormat: Text.PlainText; Layout.fillWidth: true; wrapMode: Text.Wrap
                text: asrOnly.checked ? qsTr("将重新识别「") + window.confirmationTitle + qsTr("」并更新字幕，保留原有总结和高光。不会生成切片或投稿。\n\n")
                    + (["local", "moss"].includes(bridge.formSettings.transcription_provider) ? qsTr("将在本机识别语音。") : qsTr("将上传音频至阿里云识别，可能产生 ASR 费用。"))
                    : qsTr("是否重新对「") + window.confirmationTitle + qsTr("」进行 AI 总结切片？\n\n将更新总结与高光。")
                    + (bridge.formSettings.publish_visibility === "public" ? qsTr("新切片将自动公开投稿，有风险时仅自己可见。") : qsTr("新切片将自动私密投稿。"))
                    + qsTr("已有成片和稿件会保留。\n仅复用已校验时间轴的转写。")
                    + (["local", "moss"].includes(bridge.formSettings.transcription_provider) ? qsTr("无法复用时在本机识别语音，AI 总结仍会向所选接口发送转写文本。")
                    : bridge.formSettings.transcription_provider === "none" ? qsTr("语音识别已关闭，无法复用时将跳过转写。")
                    : qsTr("无法复用时将上传音频至阿里云识别，可能产生 ASR 费用。"))
            }
            CheckBox {
                id: asrOnly; objectName: "asrOnly"
                text: qsTr("仅重新识别语音并更新字幕")
                enabled: bridge.formSettings.transcription_provider !== "none"
            }
        }
    }
    AppDialog {
        id: errorDialog
        title: qsTr("操作失败")
        anchors.centerIn: parent
        width: 520
        modal: true
        standardButtons: Dialog.Ok
        onOpened: standardButton(Dialog.Ok).text = qsTr("确定")
        Label { textFormat: Text.PlainText; id: errorMessage; width: parent.width; wrapMode: Text.Wrap }
    }
    AppDialog {
        id: installUpdateDialog
        objectName: "installUpdateDialog"
        title: qsTr("安装更新并重启")
        anchors.centerIn: parent
        width: 520
        modal: true
        standardButtons: Dialog.Yes | Dialog.No
        onOpened: {
            standardButton(Dialog.Yes).text = qsTr("安装并重启")
            standardButton(Dialog.No).text = qsTr("取消")
            standardButton(Dialog.No).forceActiveFocus()
        }
        onAccepted: {
            workspacePages.pauseVideo()
            bridge.installUpdate(window.confirmationUpdateVersion)
        }
        Label {
            objectName: "installUpdateMessage"
            width: parent.width
            text: qsTr("安装 v") + window.confirmationUpdateVersion + qsTr(" 后将关闭并重新打开 StreamClip。\n\n只替换程序，保留旧版备份；账号、设置、录播及媒体工具不会被覆盖。更新前请备份数据，不要用旧版程序打开已升级的数据。\n\n") +
                  (workspacePages.hasUnsaved() ? "仍有未保存的表单修改，重启后将丢失。\n\n" : "") +
                  "有录制或处理任务时暂不安装。"
            wrapMode: Text.Wrap
            textFormat: Text.PlainText
        }
    }
    AppDialog {
        id: closeDialog
        title: qsTr("确认退出")
        anchors.centerIn: parent
        width: 440
        modal: true
        standardButtons: Dialog.Yes | Dialog.No
        onOpened: {
            standardButton(Dialog.Yes).text = qsTr("退出")
            standardButton(Dialog.No).text = qsTr("取消")
            standardButton(Dialog.No).forceActiveFocus()
        }
        onAccepted: { workspacePages.pauseVideo(); bridge.close() }
        Label { textFormat: Text.PlainText; width: parent.width; wrapMode: Text.Wrap; text: qsTr("退出会停止当前录制和后台服务。") + (workspacePages.hasUnsaved() ? qsTr("未保存的表单修改将丢失。") : "") + qsTr("确定退出？") }
    }
}

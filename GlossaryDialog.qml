import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs

AppDialog {
    id: dialog
    objectName: "glossaryDialog"
    title: !editing ? "主播知识库" : reviewing ? (pendingReview ? "确认新词" : "新词详情")
                                           : termForm.values.id ? "修改纠正规则" : "添加易错词"
    modal: true
    closePolicy: Popup.NoAutoClose
    property string scope: ""
    property string preferredRoom: ""
    property bool pickRoom: false
    property string candidateStatus: "recommended"
    property var termIds: []
    property var candidateIds: []
    property string noteBaseline: ""
    property string summaryBaseline: ""
    readonly property bool knowledgeDirty: note.text !== noteBaseline || summary.text !== summaryBaseline
    property var discardAction: null
    property int sourceRecording: 0
    property bool editing: false
    property string feedback: ""
    readonly property bool reviewing: tabs.currentIndex === 2
    readonly property bool pendingReview: reviewing && ["recommended", "pending"].includes(candidateStatus)
    readonly property var selected: reviewing ? candidateIds : termIds
    readonly property bool ready: bridge.glossary.scope === scope && bridge.glossary.filter === candidateStatus
    readonly property bool working: bridge.locked || Object.keys(bridge.pending).some(key => key.startsWith("glossary"))
    readonly property bool inherited: !!scope && bridge.glossary.entries.some(e => !e.channel_id && termIds.includes(e.id))

    function hasUnsaved() { return opened && (termForm.dirty || candidateForm.dirty || knowledgeDirty) }
    function guard(action, editorOnly = false) {
        if (editorOnly ? !termForm.dirty && !candidateForm.dirty : !hasUnsaved()) { action(); return }
        discard.editorOnly = editorOnly
        discardAction = function() {
            if (!editorOnly) {
                cancelEdit()
                note.text = noteBaseline
                summary.text = summaryBaseline
            }
            action()
        }
        discard.open()
    }
    function requestClose() { if (!working) guard(function() { dialog.close() }) }
    function selectScope(value) {
        if (value === scope || working) return
        guard(function() {
            scope = value
            termIds = []; candidateIds = []; search.clear()
            feedback = ""; noteBaseline = ""; note.text = ""
            summaryBaseline = ""; summary.text = ""
            candidateStatus = "recommended"
            bridge.setGlossary(scope, candidateStatus, true)
        })
    }
    function scopeIndex() { return Math.max(0, scopeCombo.model.findIndex(c => c.value === scope)) }
    function toggleId(values, id, enabled) { return enabled ? values.filter(v => v !== id).concat([id]) : values.filter(v => v !== id) }
    function editTerm(data) {
        termIds = []
        termForm.reset(data)
        editing = true
    }
    function editCandidate(data) {
        candidateIds = []
        candidateForm.reset(data)
        editing = true
    }
    function cancelEdit() {
        termForm.reset({enabled:true})
        candidateForm.reset({})
        editing = false
    }
    function perform(action, values) { bridge.perform(action, Object.assign({scope:scope}, values)) }
    function loadKnowledge() {
        const data = bridge.glossary
        if (data.scope !== scope || data.filter !== candidateStatus) return
        if (pickRoom) {
            pickRoom = false
            const channel = data.channels.find(c => preferredRoom && c.room_id === preferredRoom)
                || data.channels.find(c => c.channel_id === scope) || data.channels[0]
            if (channel && channel.channel_id !== scope) { selectScope(channel.channel_id); return }
        }
        if (!knowledgeDirty) {
            noteBaseline = data.note
            note.text = noteBaseline
            summaryBaseline = data.summary
            summary.text = summaryBaseline
        }
        if (!data.recordings.some(r => r.id === sourceRecording))
            sourceRecording = data.recordings.length ? data.recordings[0].id : 0
    }
    onAboutToShow: {
        feedback = ""
        tabs.currentIndex = 0
        candidateStatus = "recommended"
        pickRoom = true
        bridge.setGlossary(scope, candidateStatus, true)
        loadKnowledge()
    }
    onClosed: {
        cancelEdit()
        termIds = []; candidateIds = []
        search.clear()
        recordingTools.checked = false
        bridge.setGlossary(scope, candidateStatus, false)
    }
    Shortcut {
        sequence: "Escape"
        enabled: dialog.opened && !discard.visible && !deleteDialog.visible && !dialog.working
        onActivated: dialog.editing ? dialog.guard(dialog.cancelEdit, true) : dialog.requestClose()
    }
    Connections {
        target: bridge
        function onGlossaryChanged() { dialog.loadKnowledge() }
        function onActionDone(action, data) {
            if (!action.startsWith("glossary")) return
            dialog.feedback = bridge.status
            if (action === "glossaryKnowledge" && data.scope === dialog.scope) summary.text = data.summary
            if (action === "glossaryTerm" && data.entry.channel_id === dialog.scope) {
                termForm.reset(data.entry)
                dialog.editing = false
                dialog.termIds = []
            }
            if (action === "glossaryNote") {
                dialog.noteBaseline = note.text
                dialog.summaryBaseline = summary.text
            }
            if (action === "glossaryApprove" || action === "glossaryReject") {
                candidateForm.reset({})
                dialog.editing = false
                dialog.candidateIds = []
            }
            if (action === "glossaryChange" || action === "glossaryImport") dialog.termIds = []
        }
    }

    header: RowLayout {
        spacing: 12
        Label {
            text: dialog.title
            font.pixelSize: 18
            font.weight: Font.DemiBold
            color: uiTheme.current.colors.ink
            Layout.fillWidth: true
            Layout.leftMargin: 22
            Layout.topMargin: 14
        }
        Label { text: "适用范围"; color: uiTheme.current.colors.muted; Layout.topMargin: 14 }
        ChoiceBox {
            id: scopeCombo
            objectName: "glossaryScope"
            Accessible.name: "适用范围"
            enabled: !dialog.working && !dialog.editing
            Layout.preferredWidth: Math.min(380, dialog.width * 0.45)
            Layout.rightMargin: 22
            Layout.topMargin: 14
            textRole: "label"; valueRole: "value"
            model: [{value:"", label:"全局"}].concat(bridge.glossary.channels.map(c =>
                ({value:c.channel_id, label:c.name + (c.room_id ? " · 直播间 " + c.room_id : " · UID " + c.channel_id)})))
            currentIndex: dialog.scopeIndex()
            onActivated: { dialog.selectScope(currentValue); currentIndex = Qt.binding(dialog.scopeIndex) }
        }
    }
    ColumnLayout {
        anchors.fill: parent
        spacing: 12
        enabled: !bridge.locked
        SegmentedBar {
            id: tabs
            objectName: "glossaryTabs"
            Layout.fillWidth: true
            visible: !dialog.editing
            enabled: !dialog.working
            onCurrentIndexChanged: dialog.feedback = ""
            PageTab { text: "主播资料" + (dialog.knowledgeDirty ? " · 未保存" : "") }
            PageTab { text: "易错词纠正" }
            PageTab { text: "待确认新词" }
        }

        ColumnLayout {
            Layout.fillWidth: true; Layout.fillHeight: true
            visible: !dialog.editing && tabs.currentIndex !== 0
            enabled: dialog.ready && !dialog.working
            spacing: 10
            RowLayout {
                visible: !dialog.reviewing
                spacing: 8
                RoundedField {
                    id: search
                    objectName: "glossarySearch"
                    placeholderText: "搜索原始写法、规范写法或分类"
                    Accessible.name: placeholderText
                    Layout.fillWidth: true
                    onTextChanged: dialog.termIds = []
                }
                ActionButton {
                    text: "导入 / 导出"; flat: true; symbol: "chevron-down"
                    onClicked: transferMenu.open()
                    Menu {
                        id: transferMenu
                        y: parent.height
                        MenuItem { text: "导入 JSON 或 Markdown"; onTriggered: openFile.open() }
                        MenuItem { text: "导出为 JSON"; onTriggered: saveFile.open() }
                    }
                }
                ActionButton {
                    objectName: "glossaryNewTerm"
                    text: "添加易错词"; primary: true; symbol: "plus"
                    onClicked: dialog.editTerm({enabled:true})
                }
            }
            RowLayout {
                visible: dialog.reviewing
                spacing: 8
                ChoiceBox {
                    id: statusFilter
                    objectName: "glossaryStatus"
                    Accessible.name: "审核状态"
                    Layout.preferredWidth: 150
                    textRole: "label"; valueRole: "value"
                    model: [{label:"跨场推荐",value:"recommended"},{label:"全部待确认",value:"pending"},
                            {label:"已通过",value:"approved"},{label:"已拒绝",value:"rejected"}]
                    currentIndex: model.findIndex(item => item.value === dialog.candidateStatus)
                    onActivated: {
                        dialog.candidateStatus = currentValue
                        dialog.candidateIds = []
                        dialog.feedback = ""
                        bridge.setGlossary(dialog.scope, dialog.candidateStatus, true)
                    }
                }
                Item { Layout.fillWidth: true }
                ActionButton {
                    id: recordingTools
                    objectName: "glossaryRecordingTools"
                    text: checked ? "收起录播工具" : "录播工具"
                    checkable: true
                    symbol: "clapperboard"
                }
                ActionButton {
                    text: "AI 复核推荐项"
                    operation: "glossaryJob"
                    visible: dialog.candidateStatus === "recommended" && !!dialog.scope && rows.count > 0
                    enabled: rows.count > 0
                    onClicked: dialog.perform("glossaryJob", {mode:"review"})
                }
            }
            RowLayout {
                visible: dialog.reviewing && recordingTools.checked
                ChoiceBox {
                    id: recording
                    textRole: "label"; valueRole: "value"
                    Accessible.name: "选择已转写的录播"
                    Layout.fillWidth: true
                    enabled: count > 0
                    model: bridge.glossary.recordings.map(r => ({value:r.id,label:"#" + r.id + " · " + r.title}))
                    displayText: count > 0 ? currentText : "暂无已转写的录播"
                    currentIndex: indexOfValue(dialog.sourceRecording)
                    onActivated: dialog.sourceRecording = currentValue
                }
                ActionButton {
                    text: dialog.scope ? "关联当前主播" : "恢复自动匹配"
                    enabled: dialog.sourceRecording > 0
                    onClicked: dialog.perform("glossaryBind", {recording_id:dialog.sourceRecording})
                }
                ActionButton {
                    text: "AI 提取易错词"; primary: true
                    visible: !!dialog.scope
                    enabled: dialog.sourceRecording > 0
                    onClicked: dialog.perform("glossaryJob", {mode:"discover", recording_id:dialog.sourceRecording})
                }
            }

            Label {
                visible: !dialog.reviewing || (dialog.candidateStatus === "recommended" && !!dialog.scope)
                Layout.fillWidth: true; wrapMode: Text.Wrap
                color: uiTheme.current.colors.muted
                text: dialog.reviewing ? "优先看多场录播中重复的错写。确认后才会用于字幕和文案。"
                    : "启用后用于新生成的录播字幕、切片字幕和文案。两栏写法相同的词只作识别和写作参考。"
            }
            component Cell: Label {
                textFormat: Text.PlainText
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                elide: Text.ElideRight
            }
            RowLayout {
                Layout.fillWidth: true
                Layout.leftMargin: 10; Layout.rightMargin: 22
                spacing: 12
                visible: rows.count > 0
                Item { Layout.preferredWidth: 32; visible: !dialog.reviewing || dialog.pendingReview }
                Cell { text: "原始写法"; color: uiTheme.current.colors.muted }
                Cell { text: dialog.reviewing ? "建议写法" : "规范写法"; color: uiTheme.current.colors.muted }
                Cell { text: "分类"; color: uiTheme.current.colors.muted }
                Cell { text: dialog.reviewing ? "置信度" : "来源"; color: uiTheme.current.colors.muted; Layout.fillWidth: false; Layout.preferredWidth: 80 }
                Cell { text: dialog.reviewing ? "录播场数" : "状态"; color: uiTheme.current.colors.muted; Layout.fillWidth: false; Layout.preferredWidth: 80 }
                Item { Layout.preferredWidth: 40 }
            }
            Rectangle { visible: rows.count > 0; color: uiTheme.current.colors.segmentBorder; Layout.fillWidth: true; implicitHeight: 1 }
            ListView {
                id: rows
                objectName: dialog.reviewing ? "glossaryCandidates" : "glossaryTerms"
                Layout.fillWidth: true; Layout.fillHeight: true
                clip: true; reuseItems: true
                readonly property string query: search.text.trim().toLowerCase()
                model: !dialog.ready ? [] : dialog.reviewing ? bridge.glossary.candidates :
                    bridge.glossary.entries.filter(e => !query || [e.term,e.canonical,e.category].some(s => s.toLowerCase().includes(query)))
                ScrollBar.vertical: ScrollBar {}
                delegate: ListEntry {
                    id: entry
                    required property var modelData
                    width: ListView.view.width
                    height: !dialog.reviewing && modelData.ruleHint ? 72 : 50
                    highlighted: dialog.selected.includes(modelData.id)
                    rightPadding: 22
                    Accessible.name: modelData.term + "，" + modelData.canonical
                    onClicked: dialog.reviewing ? dialog.editCandidate(modelData) : dialog.editTerm(modelData)
                    contentItem: ColumnLayout {
                        spacing: 2
                        RowLayout {
                            spacing: 12
                            CheckBox {
                                Layout.preferredWidth: 32
                                visible: !dialog.reviewing || dialog.pendingReview
                                Accessible.name: "选择 " + entry.modelData.term
                                checked: entry.highlighted
                                onToggled: {
                                    const ids = dialog.toggleId(dialog.selected, entry.modelData.id, checked)
                                    if (dialog.reviewing) dialog.candidateIds = ids
                                    else dialog.termIds = ids
                                }
                            }
                            Cell { text: entry.modelData.term }
                            Cell { text: entry.modelData.canonical; font.weight: Font.DemiBold }
                            Cell { text: entry.modelData.category || "未分类"; color: uiTheme.current.colors.muted }
                            Cell {
                                Layout.fillWidth: false; Layout.preferredWidth: 80
                                text: dialog.reviewing ? Number(entry.modelData.confidence * 100).toFixed(0) + "%" : entry.modelData.channel_id ? "主播" : "全局"
                                color: uiTheme.current.colors.muted
                            }
                            Cell {
                                Layout.fillWidth: false; Layout.preferredWidth: 80
                                text: dialog.reviewing ? entry.modelData.session_count + " 场" : entry.modelData.enabled ? "启用" : "停用"
                                color: dialog.reviewing || !entry.modelData.enabled ? uiTheme.current.colors.muted : uiTheme.current.colors.primary
                            }
                            Cell {
                                Layout.fillWidth: false; Layout.preferredWidth: 40
                                text: dialog.reviewing ? (dialog.pendingReview ? "审核" : "查看") : "编辑"
                                color: uiTheme.current.colors.primary
                            }
                        }
                        Cell {
                            visible: !dialog.reviewing && text.length > 0
                            text: entry.modelData.ruleHint || ""
                            Layout.leftMargin: 44
                            color: uiTheme.current.colors.warning
                        }
                    }
                }
                Label {
                    anchors.centerIn: parent
                    visible: rows.count === 0
                    color: uiTheme.current.colors.muted
                    text: !dialog.ready ? "正在加载术语…" :
                        !dialog.reviewing ? (rows.query ? "没有匹配的词条，试试其他写法或分类" : "还没有词条，可以新建或从文件导入") :
                        !dialog.scope ? "在右上角选择主播，查看待确认的新词" :
                        dialog.candidateStatus === "recommended" ? "暂无跨场推荐，可切换到「全部待确认」或从录播中提取" :
                        dialog.pendingReview ? "暂无待确认的新词" : "暂无" + statusFilter.currentText + "的词条"
                }
            }
        }

        ColumnLayout {
            visible: !dialog.editing && tabs.currentIndex === 0
            Layout.fillWidth: true; Layout.fillHeight: true
            enabled: dialog.ready
            spacing: 10
            RowLayout {
                spacing: 10
                Label { font.weight: Font.DemiBold; text: dialog.scope ? "手工补充" : "全局备注" }
                Label {
                    Layout.fillWidth: true; wrapMode: Text.Wrap; color: uiTheme.current.colors.muted
                    text: dialog.scope ? "选片和写标题时优先参考，重新整理百科会保留这里的内容。"
                                       : "选择主播后，可单独维护该主播的资料和标题偏好。"
                }
            }
            ScrollView {
                Layout.fillWidth: true; Layout.fillHeight: true
                Layout.preferredHeight: 110
                contentWidth: availableWidth; clip: true
                TextArea {
                    id: note
                    objectName: "knowledgeEditor"
                    Accessible.name: dialog.scope ? "主播知识库" : "全局备注"
                    textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap
                    selectByMouse: true; readOnly: dialog.working
                    placeholderText: "昵称和粉丝称呼\n常联动的人、常用梗和适用场合\n标题喜欢什么口吻，哪些说法要避开"
                    padding: 14
                    background: Rectangle {
                        radius: 10; color: uiTheme.current.colors.surface
                        border.color: note.activeFocus ? uiTheme.current.colors.primary : uiTheme.current.colors.fieldBorder
                    }
                }
            }
            RowLayout {
                visible: !!dialog.scope
                spacing: 10
                Label { text: "百科摘要"; font.weight: Font.DemiBold }
                Label {
                    Layout.fillWidth: true; wrapMode: Text.Wrap; color: uiTheme.current.colors.muted
                    text: summary.text !== dialog.summaryBaseline ? "草稿尚未保存，请核对内容。"
                        : "只读取该主播的萌娘百科词条，无需搜索密钥。"
                }
                ActionButton {
                    objectName: "fillKnowledge"
                    text: working ? "正在整理…" : summary.text ? "AI 重新整理" : "AI 整理百科"
                    operation: "glossaryKnowledge"
                    enabled: !!dialog.scope && !dialog.working && dialog.ready
                    onClicked: dialog.perform("glossaryKnowledge", {note:note.text})
                }
            }
            ScrollView {
                visible: !!summary.text || summary.activeFocus
                Layout.fillWidth: true; Layout.fillHeight: true
                Layout.preferredHeight: 110
                contentWidth: availableWidth; clip: true
                TextArea {
                    id: summary
                    objectName: "knowledgeSummary"
                    Accessible.name: "百科摘要"
                    textFormat: TextEdit.PlainText; wrapMode: TextEdit.Wrap
                    selectByMouse: true; readOnly: dialog.working
                    padding: 14
                    background: Rectangle {
                        radius: 10; color: uiTheme.current.colors.surface
                        border.color: summary.activeFocus ? uiTheme.current.colors.primary : uiTheme.current.colors.fieldBorder
                    }
                }
            }
        }

        ScrollView {
            id: editor
            visible: dialog.editing
            Layout.fillWidth: true; Layout.fillHeight: true
            contentWidth: availableWidth; clip: true
            onVisibleChanged: if (visible) contentItem.contentY = 0
            ColumnLayout {
                width: Math.min(editor.availableWidth - 20, 620)
                x: (editor.availableWidth - width) / 2
                spacing: 12
                Label {
                    visible: !dialog.reviewing && !!dialog.scope
                    Layout.fillWidth: true; wrapMode: Text.Wrap
                    text: "主播的同名词条优先。停用后，该主播也不会使用对应的全局词条。"
                    color: uiTheme.current.colors.muted
                }
                FormFields {
                    id: termForm
                    objectName: "termEditor"
                    Layout.fillWidth: true
                    visible: !dialog.reviewing
                    values: ({enabled:true})
                    fields: [{key:"term",label:"原始写法",kind:"text"},{key:"canonical",label:"规范写法",kind:"text"},
                             {key:"category",label:"分类（可选）",kind:"text"},{key:"enabled",label:"启用词条",kind:"bool"}]
                }
                FormFields {
                    id: candidateForm
                    objectName: "candidateEditor"
                    Layout.fillWidth: true
                    visible: dialog.reviewing
                    fields: [{key:"term",label:"原始写法",kind:"text",readOnly:!dialog.pendingReview},
                             {key:"canonical",label:"规范写法",kind:"text",readOnly:!dialog.pendingReview},
                             {key:"category",label:"分类（可选）",kind:"text",readOnly:!dialog.pendingReview}]
                }
                TextArea {
                    visible: dialog.reviewing && !!candidateForm.values.id
                    Layout.fillWidth: true
                    textFormat: TextEdit.PlainText
                    readOnly: true; selectByMouse: true; wrapMode: TextEdit.Wrap
                    padding: 0; background: null
                    readonly property var item: candidateForm.values
                    text: !item.id ? "" : "综合分 " + Number(item.score * 100).toFixed(0) + "% · 置信度 " + Number(item.confidence * 100).toFixed(0)
                        + "% · 约 " + item.occurrence_count + " 次 · " + item.session_count + " 场 · 来源 #" + item.first_session_id + " → #" + item.last_session_id
                        + "\n\n候选依据　" + (item.reason || "暂无") + "\n\nAI 复核　" + (item.ai_review || "尚未复核")
                }
            }
        }

        RowLayout {
            spacing: 8
            Layout.fillWidth: true
            Label {
                Layout.fillWidth: true
                textFormat: Text.PlainText; elide: Text.ElideRight; color: uiTheme.current.colors.muted
                text: dialog.editing ? "" : batch.visible ? "已选 " + dialog.selected.length + " 条" :
                    tabs.currentIndex === 0 && dialog.knowledgeDirty ? "内容尚未保存" :
                    dialog.feedback || (tabs.currentIndex === 0 || !rows.count ? "" : "共 " + rows.count + " 条")
            }
            RowLayout {
                id: batch
                objectName: dialog.reviewing ? "glossaryBatchCandidates" : "glossaryBatchTerms"
                visible: !dialog.editing && tabs.currentIndex !== 0 && dialog.selected.length > 0
                enabled: !dialog.working
                ActionButton { text: "取消选择"; flat: true; onClicked: { dialog.termIds = []; dialog.candidateIds = [] } }
                ActionButton {
                    visible: !dialog.reviewing
                    text: "启用"; onClicked: dialog.perform("glossaryChange", {ids:dialog.termIds, operation:"enable"})
                }
                ActionButton {
                    visible: !dialog.reviewing
                    text: "停用"; onClicked: dialog.perform("glossaryChange", {ids:dialog.termIds, operation:"disable"})
                }
                ActionButton {
                    visible: !dialog.reviewing
                    destructive: true; text: "删除"; enabled: !dialog.inherited
                    ToolTip.visible: hovered && dialog.inherited
                    ToolTip.text: "请切换到全局术语删除全局词条"
                    onClicked: deleteDialog.open()
                }
            }
            ActionButton {
                visible: tabs.currentIndex === 0
                objectName: "saveKnowledge"
                text: "保存知识库"; primary: true; operation: "glossaryNote"
                enabled: !dialog.working && dialog.ready && dialog.knowledgeDirty
                onClicked: dialog.perform("glossaryNote", {note:note.text, summary:summary.text})
            }
            ActionButton {
                objectName: "glossaryCancelTerm"
                visible: dialog.editing
                enabled: !dialog.working
                text: dialog.reviewing && !dialog.pendingReview ? "返回列表" : "取消"
                onClicked: dialog.guard(dialog.cancelEdit, true)
            }
            ActionButton {
                visible: dialog.editing && !dialog.reviewing
                text: "保存词条"; primary: true; operation: "glossaryTerm"
                enabled: !dialog.working && !!String(termForm.values.term || "").trim() && !!String(termForm.values.canonical || "").trim()
                onClicked: dialog.perform("glossaryTerm", termForm.values)
            }
            ActionButton {
                visible: dialog.pendingReview && (dialog.editing || batch.visible)
                text: "拒绝"; destructive: true; operation: "glossaryReject"
                enabled: !dialog.working
                onClicked: dialog.perform("glossaryReject", {ids:dialog.editing ? [candidateForm.values.id] : dialog.candidateIds})
            }
            ActionButton {
                visible: dialog.pendingReview && (dialog.editing || batch.visible)
                text: dialog.editing ? "通过并用于纠正" : "按建议通过"
                primary: true; operation: "glossaryApprove"
                enabled: !dialog.working
                onClicked: dialog.perform("glossaryApprove", dialog.editing ?
                    {ids:[candidateForm.values.id], edit:candidateForm.values} : {ids:dialog.candidateIds})
            }
            ActionButton { visible: !dialog.editing; enabled: !dialog.working; text: "关闭"; onClicked: dialog.requestClose() }
        }
    }
    AppDialog {
        id: discard
        objectName: "glossaryDiscard"
        property bool editorOnly: false
        title: "尚未保存"
        anchors.centerIn: parent; width: 380; modal: true
        standardButtons: Dialog.Yes | Dialog.No
        onOpened: { standardButton(Dialog.Yes).text = "放弃修改"; standardButton(Dialog.No).text = "继续编辑" }
        onAccepted: if (dialog.discardAction) dialog.discardAction()
        Label { text: discard.editorOnly ? "放弃对当前词条的修改？" : "放弃尚未保存的词条或知识库修改？"; width: parent.width; wrapMode: Text.Wrap }
    }
    AppDialog {
        id: deleteDialog
        title: "删除词条"; destructive: true
        anchors.centerIn: parent; width: 360; modal: true
        standardButtons: Dialog.Yes | Dialog.No
        onOpened: { standardButton(Dialog.Yes).text = "删除"; standardButton(Dialog.No).text = "取消" }
        onAccepted: dialog.perform("glossaryChange", {ids:dialog.termIds, operation:"delete"})
        Label { text: "删除选中的 " + dialog.termIds.length + " 条词条？" }
    }
    FileDialog {
        id: openFile
        title: "导入术语表"
        nameFilters: ["术语表 (*.json *.md *.markdown)"]
        onAccepted: {
            const path = selectedFile.toString()
            dialog.guard(function() { dialog.perform("glossaryImport", {path:path}) })
        }
    }
    FileDialog { id: saveFile; title: "导出术语表"; fileMode: FileDialog.SaveFile; defaultSuffix: "json"; nameFilters: ["JSON (*.json)"]; onAccepted: dialog.perform("glossaryExport", {path:selectedFile.toString()}) }
}

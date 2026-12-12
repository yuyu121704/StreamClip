import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs

ColumnLayout {
    id: form
    enabled: !bridge.busy
    property var fields: []
    property var values: ({})
    property var accounts: []
    property var models: []
    property var asrModels: []
    property bool asrModelsLoading: false
    property string asrModelsMessage: ""
    property bool dirty: false
    property string pickerKey: ""
    property string pickerKind: ""
    signal edited(string key)
    signal loadAsrModels()
    spacing: 14
    function setValue(key, value) {
        let next = Object.assign({}, values)
        next[key] = value
        values = next
        dirty = true
        edited(key)
    }
    function reset(data) { values = Object.assign({}, data); dirty = false }
    Repeater {
        model: form.fields
        delegate: ColumnLayout {
            id: row
            required property var modelData
            readonly property string key: modelData.key
            readonly property string kind: modelData.kind
            visible: !key.startsWith("dashscope_") || form.values.transcription_provider === "dashscope"
            Layout.fillWidth: true
            spacing: 6
            Label { textFormat: Text.PlainText; text: row.modelData.label; font.pixelSize: 12; font.weight: Font.DemiBold; color: uiTheme.current.colors.muted; visible: row.kind !== "bool"; Layout.fillWidth: true; wrapMode: Text.Wrap }
            Label {
                visible:!!row.modelData.maxChars; Layout.fillWidth:true; wrapMode:Text.Wrap
                readonly property int count:Array.from(String(form.values[row.key] || "")).length
                text:visible ? count+" / "+row.modelData.maxChars+(count>row.modelData.maxChars?qsTr(" · 超出部分将在保存时截断"):"") : ""
                color:count>row.modelData.maxChars?uiTheme.current.colors.warning:uiTheme.current.colors.muted
            }
            ToggleSwitch {
                objectName: "toggle_" + row.key
                visible: row.kind === "bool"
                text: row.modelData.label
                checked: Boolean(form.values[row.key])
                onToggled: form.setValue(row.key, checked)
                Layout.fillWidth: true
            }
            ChoiceBox {
                id: choice
                objectName: "choice_" + row.key
                Accessible.name: row.modelData.label
                visible: ["choice", "account", "model", "asr_model"].indexOf(row.kind) >= 0
                Layout.fillWidth: true
                textRole: "label"
                valueRole: "value"
                model: row.kind === "account" ? [{value:0, label:"使用全局录制账号"}].concat(form.accounts.filter(a => a.enabled && ["both","download"].indexOf(a.role)>=0).map(a => ({value:a.id,label:a.name}))) : row.kind === "asr_model" ? form.asrModels.map(m => ({value:m,label:m})) : row.kind === "model" ? form.models.map(m => ({value:m,label:m})) : (row.modelData.choices || [])
                currentIndex: {
                    for (let i=0; i<model.length; ++i) if (String(model[i].value) === String(form.values[row.key])) return i
                    return -1
                }
                onActivated: form.setValue(row.key, currentValue)
            }
            Loader {
                Layout.fillWidth: true
                active: row.key === "transcription_provider" && ["local", "moss"].includes(form.values.transcription_provider)
                visible: active
                sourceComponent: ColumnLayout {
                    id: localModel
                    readonly property bool moss: form.values.transcription_provider === "moss"
                    readonly property var deployment: moss ? bridge.localAsr.moss : bridge.localAsr.local
                    readonly property string status: deployment.state
                    spacing: 10
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        color: uiTheme.current.colors.muted
                        text: (localModel.moss
                            ? qsTr("适合多人对话，按句标注时间和匿名说话人。跨段时编号可能不一致。需要 Windows 64 位和 AVX2。")
                            : qsTr("适合普通话和中英混说，支持自动标点和逐字时间戳，不区分说话人。"))
                            + "\n" + qsTr("本机 CPU 离线识别，无需 ASR Key，不上传音频。AI 总结仍会向所选接口发送转写文本。")
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 12
                        ActionButton {
                            objectName: "deployLocalAsrButton"
                            enabled: localModel.status !== "working"
                            primary: localModel.status === "missing" || localModel.status === "error"
                            symbol: localModel.status === "missing" ? "download" : "refresh-cw"
                            text: localModel.status === "working" ? qsTr("部署中…")
                                : localModel.status === "missing" ? qsTr("一键部署本地模型")
                                : localModel.status === "error" ? qsTr("重新部署") : qsTr("校验并修复模型")
                            onClicked: bridge.deployLocalAsr(form.values.transcription_provider)
                        }
                        Label {
                            objectName: "localAsrStatus"
                            Layout.fillWidth: true
                            wrapMode: Text.Wrap
                            textFormat: Text.PlainText
                            color: localModel.status === "error" ? uiTheme.current.colors.danger : uiTheme.current.colors.muted
                            text: localModel.deployment.message || (localModel.status === "installed"
                                ? qsTr("已安装，可离线识别。")
                                : localModel.moss ? qsTr("首次联网下载最多约 646 MB，可复用已有的歌切声纹模型。")
                                : qsTr("首次下载约 286 MiB，包含语音识别、语音检测和标点模型。"))
                        }
                    }
                }
            }
            ActionButton {
                objectName: row.kind === "asr_model" ? "loadAsrModelsButton" : ""
                visible: row.kind === "asr_model"
                text: form.asrModelsLoading ? qsTr("加载中…") : qsTr("测试并加载 ASR 模型")
                enabled: !form.asrModelsLoading
                onClicked: form.loadAsrModels()
            }
            Label {
                visible: row.kind === "asr_model" && text.length > 0
                text: form.asrModelsMessage
                textFormat: Text.PlainText
                color: uiTheme.current.colors.muted
                wrapMode: Text.Wrap
                Layout.fillWidth: true
            }
            ScrollView {
                visible: row.kind === "multiline"
                Layout.fillWidth: true
                Layout.preferredHeight: 115
                contentWidth: availableWidth
                TextArea {
                    id: multiline
                    Accessible.name: row.modelData.label
                    text: String(form.values[row.key] || "")
                    wrapMode: TextEdit.Wrap
                    selectByMouse: true
                    readOnly: Boolean(row.modelData.readOnly)
                    onTextChanged: if (activeFocus) form.setValue(row.key, text)
                    padding: 12
                    background: Rectangle { radius: 10; color: uiTheme.current.colors.surface; border.color: multiline.activeFocus ? uiTheme.current.colors.primary : uiTheme.current.colors.fieldBorder; border.width: multiline.activeFocus ? 2 : 1 }
                }
            }
            RowLayout {
                visible: ["bool","choice","account","model","asr_model","multiline"].indexOf(row.kind) < 0
                Layout.fillWidth: true
                RoundedField {
                    objectName: "input_" + row.key
                    Accessible.name: row.modelData.label
                    Layout.fillWidth: true
                    readOnly: Boolean(row.modelData.readOnly)
                    text: form.values[row.key] === undefined ? "" : String(form.values[row.key])
                    selectByMouse: true
                    echoMode: row.kind === "secret" ? TextInput.Password : TextInput.Normal
                    inputMethodHints: row.kind === "secret" ? Qt.ImhSensitiveData | Qt.ImhNoPredictiveText : Qt.ImhNone
                    onTextEdited: form.setValue(row.key, text)
                }
                ActionButton {
                    Accessible.name: qsTr("选择") + row.modelData.label
                    text: qsTr("选择…")
                    symbol: row.kind === "color" ? "" : "folder-open"
                    display: row.kind === "color" ? AbstractButton.TextOnly : AbstractButton.IconOnly
                    ToolTip.text: qsTr("选择") + row.modelData.label
                    visible: ["folder","file","font","color"].indexOf(row.kind) >= 0
                    onClicked: {
                        form.pickerKey = row.key; form.pickerKind = row.kind
                        if (row.kind === "folder") directory.open()
                        else if (row.kind === "color") { colorDialog.selectedColor = form.values[row.key] || "#FFFFFF"; colorDialog.open() }
                        else {
                            file.nameFilters = row.key === "danmaku" ? ["弹幕 (*.xml *.jsonl *.json)", "所有文件 (*)"]
                                : row.kind === "font" ? ["字体 (*.ttf *.otf *.ttc *.otc)"] : ["所有文件 (*)"]
                            file.open()
                        }
                    }
                }
            }
        }
    }
    FolderDialog { id: directory; title: qsTr("选择保存目录"); onAccepted: form.setValue(form.pickerKey, bridge.filePath(selectedFolder.toString())) }
    FileDialog {
        id: file
        title: qsTr("选择文件")
        onAccepted: {
            const path = bridge.filePath(selectedFile.toString())
            if (form.pickerKind === "font") bridge.perform("importFont", {path:path})
            else form.setValue(form.pickerKey, path)
        }
    }
    ColorDialog { id: colorDialog; title: qsTr("选择颜色"); onAccepted: form.setValue(form.pickerKey, selectedColor.toString()) }
}

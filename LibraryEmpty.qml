import QtQuick
import QtQuick.Controls
import QtQuick.Controls.impl
import QtQuick.Layouts

Rectangle {
    id: empty
    required property string heading
    required property string description
    required property string symbol
    required property string actionText
    property string secondaryText: ""
    signal actionRequested()
    signal secondaryRequested()
    color: uiTheme.current.colors.surface
    radius: 16

    ColumnLayout {
        anchors.centerIn: parent
        width: Math.min(440, parent.width - 48)
        spacing: 8
        Rectangle {
            Layout.alignment: Qt.AlignHCenter
            Layout.bottomMargin: 8
            implicitWidth: 60; implicitHeight: 60; radius: 16
            color: uiTheme.current.colors.selection
            IconImage {
                anchors.centerIn: parent
                width: 30; height: 30
                source: artRoot + "icons/" + empty.symbol + ".svg"
                color: uiTheme.current.colors.selectionInk
            }
        }
        Label {
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            font.pixelSize: 22; font.weight: Font.DemiBold
            text: empty.heading; wrapMode: Text.Wrap
        }
        Label {
            Layout.fillWidth: true
            horizontalAlignment: Text.AlignHCenter
            color: uiTheme.current.colors.muted
            text: empty.description; wrapMode: Text.Wrap
        }
        RowLayout {
            Layout.alignment: Qt.AlignHCenter
            Layout.topMargin: 12
            spacing: 8
            ActionButton { objectName: empty.objectName + "Action"; text: empty.actionText; primary: true; onClicked: empty.actionRequested() }
            ActionButton { text: empty.secondaryText; visible: !!text; flat: true; onClicked: empty.secondaryRequested() }
        }
    }
}

"""Compatibility entry point for the Qt desktop application."""
import sys

from streamclip.ui.qt import bridge

if __name__ == "__main__":
    sys.modules["quick_ui"] = bridge
    bridge.run()
else:
    sys.modules[__name__] = bridge

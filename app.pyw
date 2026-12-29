"""Entry point: the tray app, or a window with --history / --settings. Run with pythonw.exe so no console window appears."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if "--history" in sys.argv:
    from camsync.window import main
elif "--settings" in sys.argv:
    from camsync.settings import main
else:
    from camsync.tray import main

main()

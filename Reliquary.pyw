# Double-click this file to open Reliquary without a console window.
# Keep it in the same folder as reliquary_gui.py and reliquary_core.py.
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import reliquary_gui  # noqa: E402

reliquary_gui.main()

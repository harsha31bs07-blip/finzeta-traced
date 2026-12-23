"""The tests and demos use the desk's default models, whatever this shell is set to: the desk reads these on import."""

import os

os.environ["DESK_SIGNATURES"] = "1"
for _name in ("DESK_FAST_MODEL", "DESK_STRONG_MODEL", "DESK_RPM", "DESK_STRONG_RPM", "DESK_OPEN_BASE_URL"):
    os.environ.pop(_name, None)

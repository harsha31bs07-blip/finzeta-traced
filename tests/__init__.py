"""The tests and demos use the desk's default models, whatever this shell is set to: the desk reads these on import."""

import os
import sys

import desk  # noqa: F401 - load any local .env before pinning the tests and demos

for _name in list(os.environ):
    if _name == "SENTRY_DSN" and "--send" in sys.argv[1:]:
        continue  # the demos' explicit opt-in
    if _name.startswith(("DESK_", "SENTRY_")):
        del os.environ[_name]
os.environ["DESK_LLM"] = "replay"
os.environ["DESK_OFFLINE"] = "1"
os.environ["DESK_SIGNATURES"] = "1"

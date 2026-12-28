"""AirPlay receiver supervisor.

UxPlay (derived from RPiPlay, GPLv3) does the AirPlay work. This daemon keeps
it running, switches between HDMI (kmssink) and headless (audio-only) modes on
hotplug, follows settings changes when idle, reports the live session to the
dashboard, and falls back to software decoding / audio-only if a pipeline keeps
crashing on real hardware.
"""

from __future__ import annotations

import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from typing import Any

from . import __version__, audio, config, display, hardware, paths, state
from .util import FileLogger, now_iso, read_text, tail_lines

UXPLAY_DEFAULT = "/usr/bin/uxplay"
MAX_QUICK_FAILURES = 4
REQUEST_RE = re.compile(r"connection request from (.+?) \((.*?)\) with deviceID = (.*)")

GST_ELEMENTS = {
    "v4l2": "v4l2h264dec",
    "avdec": "avdec_h264",
    "kmssink": "kmssink",
    "alsasink": "alsasink",
}


def probe_gst() -> dict[str, bool]:
    """Check which GStreamer elements exist on this system."""
    result = {key: False for key in GST_ELEMENTS}
    inspect = shutil.which("gst-inspect-1.0")
    if not inspect:
        return result
    for key, element in GST_ELEMENTS.items():
        try:
            proc = subprocess.run([inspect, element], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=6, check=False)
            result[key] = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            result[key] = False
    return result


def _stream_request(decoder: str, stream_cap: str, display_settings: dict[str, Any], display_state: dict[str, Any] | None, hw: dict[str, Any]) -> tuple[dict[str, int], str]:
    """Pick a sensible AirPlay stream size that the Pi can decode and the display can show."""
    if stream_cap == "720p":
        return {"width": 1280, "height": 720, "refresh": 60}, "720p cap"

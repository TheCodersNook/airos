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
    if stream_cap == "1080p":
        return {"width": 1920, "height": 1080, "refresh": 60}, "1080p cap"
    if decoder == "software" and hw.get("is_pi3", False):
        return {"width": 1280, "height": 720, "refresh": 60}, "software decoding on Pi 3 is capped to 720p for stable playback"
    mode = display_settings.get("mode") if isinstance(display_settings, dict) else None
    if not mode and isinstance(display_state, dict):
        mode = display_state.get("current_mode") or (display_state.get("settings") or {}).get("mode")
    if mode and int(mode.get("width", 0)) > 0:
        width, height = int(mode["width"]), int(mode["height"])
        refresh = min(60, max(24, int(mode.get("refresh") or 60)))
        if width > 1920 or height > 1080:
            width, height = 1920, 1080
        return {"width": width, "height": height, "refresh": refresh}, "matches the display mode"
    return {"width": 1920, "height": 1080, "refresh": 60}, "default 1080p request"


def plan_airplay(
    *,
    uxplay: str,
    config_data: dict[str, Any],
    display_settings: dict[str, Any],
    display_state: dict[str, Any] | None,
    hw: dict[str, Any],
    gst: dict[str, bool],
    hdmi_connected: bool,
    audio_sink: str,
    audio_output: dict[str, Any] | None,
    force_software: bool = False,
    force_video_off: bool = False,
) -> dict[str, Any]:
    """Build the UxPlay argv and describe the selected pipeline (pure function)."""
    notes: list[str] = []
    airplay_cfg = config_data.get("airplay", {}) if isinstance(config_data, dict) else {}
    receiver_name = config_data.get("receiver_name", "AirScreen") if isinstance(config_data, dict) else "AirScreen"
    requested_decoder = airplay_cfg.get("client", "auto")
    if requested_decoder == "auto":
        requested_decoder = display_settings.get("decoder", "auto") if isinstance(display_settings, dict) else "auto"
    if force_software:
        decoder = "software"
        notes.append("software decoding forced after repeated hardware-pipeline failures")
    elif requested_decoder == "software":
        decoder = "software"
    elif requested_decoder == "hardware":
        if gst.get("v4l2"):
            decoder = "hardware"
        else:
            decoder = "software"
            notes.append("hardware H.264 decoder (v4l2h264dec) is not available; using software decoding")
    else:
        if gst.get("v4l2"):
            decoder = "hardware"
        else:
            decoder = "software"
            notes.append("v4l2h264dec is not available in GStreamer; using software decoding (avdec_h264)")

    cap = airplay_cfg.get("stream_cap", "auto")
    if cap == "auto" and isinstance(display_settings, dict) and display_settings.get("stream_cap") in ("720p", "1080p"):
        cap = display_settings["stream_cap"]
    request, request_reason = _stream_request(decoder, cap, display_settings, display_state, hw)
    if request_reason:
        notes.append(f"AirPlay stream request: {request['width']}x{request['height']}@{request['refresh']} ({request_reason})")

    video_enabled = bool(hdmi_connected and gst.get("kmssink") and not force_video_off)
    if hdmi_connected and not gst.get("kmssink"):
        notes.append("kmssink is not available in GStreamer; running AirPlay in audio-only mode")
    if hdmi_connected and force_video_off:
        notes.append("video output disabled for this boot after repeated kmssink failures; audio-only mode")
    keep_aspect = bool(video_enabled and isinstance(display_settings, dict) and display_settings.get("aspect") == "keep")
    video_sink = ("kmssink force-aspect-ratio=true" if keep_aspect else "kmssink") if video_enabled else "0"
    if keep_aspect:
        notes.append("kmssink keeps the source aspect ratio (letterbox or pillarbox when needed)")

    if audio_sink and audio_sink != "0":
        as_arg = audio_sink
        audio_name = (audio_output or {}).get("device_string", audio_sink)
    else:
        as_arg = "0"
        audio_name = "disabled (no output)"
        notes.append("no usable ALSA output; AirPlay audio is disabled")

    args: list[str] = [uxplay, "-n", str(receiver_name), "-nh", "-vs", video_sink, "-as", as_arg, "-nofreeze"]
    if video_enabled:
        args.append("-fs")
    if decoder == "hardware":
        # Keep V4L2 H.264 hardware decoding, but use GStreamer videoconvert
        # after the decoder instead of v4l2convert. On Pi 3 / Debian Trixie,
        # v4l2convert can advertise RGBx/sRGB caps that do not link to the
        # decoder output, causing UxPlay gst_parse_launch to fail before video.
        # UxPlay -vd/-vc lets us select the hardware decoder and a compatible
        # software converter independently; this preserves sharpness while
        # avoiding the broken V4L2 conversion stage.
        args += ["-vd", "v4l2h264dec", "-vc", "videoconvert", "-bt709"]
    elif gst.get("avdec"):
        args += ["-avdec"]
    else:
        notes.append("avdec_h264 is missing; UxPlay will use GStreamer's default decodebin")
    args += ["-s", f"{request['width']}x{request['height']}@{request['refresh']}"]
    pin = str(airplay_cfg.get("pin", "") or "")
    if re.fullmatch(r"[0-9]{4}", pin) and pin != "0000":
        args += ["-pin", pin]
    vsync = True if not isinstance(display_settings, dict) else bool(display_settings.get("vsync", True))
    args += ["-vsync"] if vsync else ["-vsync", "no"]
    try:
        latency_ms = int(display_settings.get("audio_latency_ms", 250)) if isinstance(display_settings, dict) else 250
    except (TypeError, ValueError):
        latency_ms = 250
    latency_ms = max(50, min(1000, latency_ms))
    args += ["-al", f"{latency_ms / 1000:.2f}"]
    return {
        "args": args, "decoder": decoder, "video_enabled": video_enabled, "video_sink": video_sink,
        "audio_sink": audio_name, "audio_arg": as_arg, "stream": request, "notes": notes,
        "hdmi_connected": hdmi_connected, "receiver_name": str(receiver_name), "vsync": vsync, "latency_ms": latency_ms,
        "aspect": "keep" if keep_aspect else ("auto" if isinstance(display_settings, dict) else "auto"),
    }


class AirPlayDaemon:
    def __init__(self, *, logger: FileLogger | None = None) -> None:
        self.log = logger or FileLogger("airscreen-airplay")
        self.stop = threading.Event()
        self.child: subprocess.Popen[str] | None = None
        self.child_plan: dict[str, Any] | None = None
        self.lines: "queue.Queue[str]" = queue.Queue()
        self.running = False
        self.session_active = False
        self.client_name = ""
        self.pending_client = ""
        self.last_error = ""
        self.ready = False
        self.restarts = 0
        self.quick_failures = 0
        self.child_started_at = 0.0
        self.force_software = False
        self.force_video_off = False
        self.last_session_end = 0.0
        self.started_at = time.time()
        self._gst: dict[str, bool] | None = None
        self._audio_cache: tuple[str, dict[str, Any] | None, float, str] = ("", None, 0.0, "")
        self._display_state_cache: tuple[float, dict[str, Any] | None] = (0.0, None)
        self._config_cache: tuple[tuple[int, int], float, dict[str, Any]] = ((0, 0), 0.0, config.load_config())
        self._pending_signature: tuple[str, ...] | None = None
        self._pending_signature_since = 0.0

    # -- dependency probes -------------------------------------------------
    def gst(self) -> dict[str, bool]:
        if self._gst is None:
            override = os.environ.get("AIRSCREEN_FAKE_GST", "")
            if override:
                values = {key: False for key in GST_ELEMENTS}
                for part in override.split(","):
                    if "=" in part:
                        key, value = part.split("=", 1)
                        if key in values:
                            values[key] = value == "1"
                self._gst = values
            else:
                self._gst = probe_gst()
            self.log.info(f"GStreamer capabilities: {self._gst}")
        return self._gst

    def uxplay_path(self) -> str:
        return os.environ.get("AIRSCREEN_UXPLAY") or UXPLAY_DEFAULT

    def current_config(self) -> dict[str, Any]:
        fp = config.config_fingerprint()
        now = time.monotonic()
        if fp != self._config_cache[0] or now - self._config_cache[1] > 5.0:
            self._config_cache = (fp, now, config.load_config())
        return self._config_cache[2]

    def display_snapshot(self) -> tuple[bool, dict[str, Any] | None, dict[str, Any]]:
        """Return (hdmi_connected, display_state_or_none, active_display_settings)."""
        now = time.monotonic()
        hw = hardware.detect_hardware()
        connected = display.hdmi_connected()
        if not connected:
            settings, _ = display.active_settings()
            return False, None, settings
        if now - self._display_state_cache[0] > 4.0:
            connector = display.find_hdmi_connector()
            state_snapshot: dict[str, Any] = {"connected": True, "current_mode": None, "connector": (connector or {}).get("connector", display.CONNECTOR_DEFAULT)}
            # Avoid running modetest on every poll: use EDID + framebuffer state for planning.
            edid_bytes = display.read_edid()
            edid_info = display.parse_edid(edid_bytes) if edid_bytes else None
            if edid_info and edid_info.get("valid"):
                state_snapshot["monitor"] = {"hash": edid_info["hash"], "preferred": edid_info["preferred"]}
                state_snapshot["edid"] = {"audio": edid_info.get("audio")}
            size = display.read_framebuffer_size()
            if size:
                state_snapshot["current_mode"] = {"width": size[0], "height": size[1], "refresh": 60}
            elif display.parse_mode_from_cmdline(state_snapshot["connector"]):
                state_snapshot["current_mode"] = display.parse_mode_from_cmdline(state_snapshot["connector"])
            elif edid_info and edid_info.get("preferred"):
                state_snapshot["current_mode"] = edid_info["preferred"]
            self._display_state_cache = (now, state_snapshot)
        state_snapshot = self._display_state_cache[1]
        edid_hash = ((state_snapshot or {}).get("monitor") or {}).get("hash", "")
        settings, _ = display.active_settings(edid_hash=edid_hash)
        return True, state_snapshot, settings

    def audio_plan(self, cfg: dict[str, Any], connected: bool, display_state: dict[str, Any] | None) -> tuple[str, dict[str, Any] | None]:
        preference = (cfg.get("audio") or {}).get("output", "auto")
        now = time.monotonic()
        cached_pref, cached_output, cached_at, cached_sink = self._audio_cache
        if cached_pref == preference and now - cached_at < 6.0 and not (connected and cached_sink == "0"):
            return cached_sink, cached_output
        if os.environ.get("AIRSCREEN_FAKE_AUDIO_SINK"):
            fake = os.environ["AIRSCREEN_FAKE_AUDIO_SINK"]
            output = {"device_string": fake, "name": "Test output", "kind": "other", "id": "test"} if fake != "0" else None
            self._audio_cache = (preference, output, now, fake)
            return fake, output
        # Prefer the current HDMI/EDID knowledge when auto-selecting.
        probe_state = {"connected": connected, "edid": (display_state or {}).get("edid")} if connected else {"connected": False, "edid": None}
        outputs = audio.list_outputs()
        resolved = audio.resolve_output(preference, outputs=outputs, state=probe_state)
        sink = f"alsasink device={resolved['device_string']}" if resolved else "0"
        self._audio_cache = (preference, resolved, now, sink)
        return sink, resolved

    # -- process handling --------------------------------------------------
    def build_plan(self) -> tuple[dict[str, Any], dict[str, Any]]:
        cfg = self.current_config()
        hw = hardware.detect_hardware()
        connected, display_state, display_settings = self.display_snapshot()
        sink, output = self.audio_plan(cfg, connected, display_state)
        plan = plan_airplay(
            uxplay=self.uxplay_path(), config_data=cfg, display_settings=display_settings,
            display_state=display_state, hw=hw, gst=self.gst(), hdmi_connected=connected,
            audio_sink=sink, audio_output=output, force_software=self.force_software,
            force_video_off=self.force_video_off,
        )
        return plan, cfg

    def _reader(self, proc: subprocess.Popen[str], lines: "queue.Queue[str]") -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line.rstrip("\n"))
        except (OSError, ValueError):
            pass
        finally:
            lines.put("__EOF__")

    def start_child(self, plan: dict[str, Any]) -> None:
        executable = plan["args"][0]
        if not os.path.exists(executable):
            raise FileNotFoundError(f"UxPlay executable not found: {executable}")
        env = os.environ.copy()
        env["AIRSCREEN_EVENTS"] = "1"
        env.setdefault("HOME", "/root")
        self.child = subprocess.Popen(
            plan["args"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1, env=env, start_new_session=True,
        )
        self.child_plan = plan
        self.child_started_at = time.time()
        self.ready = False
        self.session_active = False
        self.client_name = ""
        self.pending_client = ""
        self.last_error = ""
        lines: "queue.Queue[str]" = queue.Queue()
        self.lines = lines
        self.running = True
        threading.Thread(target=self._reader, args=(self.child, lines), daemon=True, name="uxplay-log").start()
        self.log.info(f"Started UxPlay pid={self.child.pid}: {' '.join(plan['args'][1:])}")
        self.write_state("starting")

    def stop_child(self) -> None:
        proc = self.child
        if proc is None:
            return
        self.log.info(f"Stopping UxPlay pid={proc.pid}")
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        self.child = None
        self.child_plan = None
        self.running = False
        self.ready = False
        self.session_active = False
        self.client_name = ""

    # -- state -------------------------------------------------------------
    def mode(self, plan: dict[str, Any] | None) -> str:
        if not plan:
            return "disabled"
        if self.session_active:
            return "mirroring" if plan.get("video_enabled") else "headless-session"
        return "idle" if plan.get("hdmi_connected") else "headless"

    def write_state(self, service: str | None = None, *, timestamp: bool = True) -> None:
        plan = self.child_plan or {}
        data = {
            "service": service or ("running" if self.running else "stopped"),
            "enabled": bool(self.current_config().get("airplay", {}).get("enabled", True)),
            "pid": self.child.pid if self.child else 0,
            "mode": self.mode(self.child_plan) if self.child_plan else ("disabled" if not self.current_config().get("airplay", {}).get("enabled", True) else "starting"),
            "session_active": self.session_active,
            "client": self.client_name,
            "receiver_name": plan.get("receiver_name", self.current_config().get("receiver_name", "AirScreen")),
            "hdmi_connected": bool(plan.get("hdmi_connected", display.hdmi_connected())),
            "video_enabled": bool(plan.get("video_enabled", False)),
            "video_sink": plan.get("video_sink", "0"),
            "audio_sink": plan.get("audio_sink", "unavailable"),
            "decoder": plan.get("decoder", "unknown"),
            "stream": plan.get("stream"),
            "notes": plan.get("notes", []),
            "error": self.last_error,
            "restarts": self.restarts,
            "quick_failures": self.quick_failures,
            "force_software": self.force_software,
            "force_video_off": self.force_video_off,
            "daemon_version": __version__,
            "daemon_started_at": self.started_at,
            "session_started_at": getattr(self, "_session_started_at", 0.0),
            "last_session_end": self.last_session_end,
            "updated": now_iso(),
        }
        if timestamp:
            data["heartbeat"] = time.time()
        state.write_state("airplay", data)

    # -- event loop --------------------------------------------------------
    def handle_line(self, line: str) -> None:
        if line == "__EOF__":
            return
        if line:
            self.log.info(f"uxplay: {line}")
        if line.startswith("UxPlay ") or "Initialized server" in line:
            self.ready = True
        request = REQUEST_RE.search(line)
        if request:
            self.pending_client = request.group(1).strip()
            return
        if "AIRSCREEN_SESSION_START" in line:
            self.session_active = True
            self.client_name = self.pending_client or "AirPlay device"
            self._session_started_at = time.time()
            self.log.info(f"AirPlay session started: {self.client_name}")
            self.write_state("running")
            return
        if "AIRSCREEN_SESSION_END" in line:
            self.session_active = False
            self.client_name = ""
            self.pending_client = ""
            self.last_session_end = time.time()
            self.log.info("AirPlay session ended")
            self.write_state("running")
            return
        if "AIRSCREEN_SESSION" in line:
            return
        if "*** ERROR" in line or "error" in line.lower():
            self.last_error = line.strip()[:240]

    def on_signal(self, *_: Any) -> None:
        self.stop.set()

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self.on_signal)
        signal.signal(signal.SIGINT, self.on_signal)
        self.write_state("starting")
        backoff = 1.0
        next_start = 0.0
        last_heartbeat = 0.0
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                plan, cfg = self.build_plan()
                enabled = bool(cfg.get("airplay", {}).get("enabled", True))
                if not enabled:
                    if self.child:
                        self.stop_child()
                    self.write_state("disabled")
                    self.stop.wait(0.5)
                    continue
                # Drain UxPlay output.
                while True:
                    try:
                        line = self.lines.get_nowait()
                    except queue.Empty:
                        break
                    self.handle_line(line)
                # Detect child exit.
                if self.child is not None and self.child.poll() is not None:
                    code = self.child.returncode
                    ran_for = time.time() - self.child_started_at
                    was_ready = self.ready
                    old_plan = self.child_plan or {}
                    self.child = None
                    self.running = False
                    self.ready = False
                    self.session_active = False
                    self.client_name = ""
                    self.child_plan = None
                    self.lines = queue.Queue()
                    self.restarts += 1
                    if ran_for < 12.0:
                        self.quick_failures += 1
                    else:
                        self.quick_failures = 0
                    if not self.last_error:
                        self.last_error = f"UxPlay exited with code {code} after {ran_for:.1f}s"
                    self.log.error(f"UxPlay exited code={code} after {ran_for:.1f}s quick_failures={self.quick_failures}")
                    if self.quick_failures >= MAX_QUICK_FAILURES:
                        if old_plan.get("decoder") == "hardware" and not self.force_software:
                            self.force_software = True
                            self.log.warning("Repeated hardware decoder failures: switching to software decoding")
                        elif old_plan.get("video_enabled") and not self.force_video_off:
                            self.force_video_off = True
                            self.log.warning("Repeated kmssink failures: switching to audio-only mode")
                        self.quick_failures = 0
                    backoff = min(10.0, backoff * 2 if ran_for < 12.0 else 1.0)
                    next_start = now + backoff
                    self.write_state("backoff")
                    self.stop.wait(0.2)
                    continue
                if self.child is None:
                    if now < next_start:
                        self.write_state("backoff")
                        self.stop.wait(0.25)
                        continue
                    try:
                        self.start_child(plan)
                        backoff = 1.0
                    except (OSError, FileNotFoundError) as exc:
                        self.last_error = str(exc)
                        self.log.error(f"Cannot start UxPlay: {exc}")
                        next_start = now + 5.0
                        self.write_state("error")
                        self.stop.wait(0.5)
                    continue
                # Child is running.
                signature = tuple(plan["args"][1:])
                current_signature = tuple((self.child_plan or {}).get("args", [""])[1:])
                if not self.session_active and signature != current_signature:
                    if self._pending_signature != signature:
                        self._pending_signature = signature
                        self._pending_signature_since = now
                    elif now - self._pending_signature_since >= 1.2:
                        self.log.info("Idle receiver settings changed; restarting UxPlay")
                        self._pending_signature = None
                        self.stop_child()
                        next_start = 0.0
                        self.write_state("restarting")
                        continue
                else:
                    self._pending_signature = None
                # Defer config changes during a session until it ends.
                if self.session_active and signature != current_signature:
                    self.log.info("Settings changed during an active session; restart deferred until it ends")
                if not self.session_active and self._pending_signature is None:
                    # Session just ended and settings differ: restart now.
                    if signature != current_signature:
                        self.stop_child()
                        self.write_state("restarting")
                        continue
                    if self.ready and not self.quick_failures:
                        backoff = 1.0
                if now - last_heartbeat >= 5.0:
                    self.write_state("running")
                    last_heartbeat = now
                self.stop.wait(0.25)
        finally:
            self.stop_child()
            self.write_state("stopped")
        return 0


def main() -> int:
    return AirPlayDaemon().run()


if __name__ == "__main__":
    raise SystemExit(main())

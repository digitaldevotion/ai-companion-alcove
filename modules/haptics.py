# ============================================
# Alcove — haptics.py
# Haptic (Buttplug) device control manager
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================
#
# Client side of Alcove's haptic hardware integration. Alcove talks to an
# Intiface Central server (https://intiface.com/central) over a local
# websocket using the Buttplug protocol (https://buttplug.io); all
# Bluetooth/USB/hardware specifics live server-side. Devices are controlled
# by the companion through the <haptic> tool directive (directives.py) and
# managed by users through !haptics / !noHaptics (commands.py) — a persisted
# per-channel setting, with HAPTIC_ENABLED in config.py as the default for
# channels that have never set it (see enabled_for below).
#
# DESIGN NOTES
# - The `buttplug` pip package is an OPTIONAL dependency (installed by
#   utils/install_deps.py). It is imported lazily so a bot running with
#   haptics disabled never touches it — and never needs it installed.
# - HapticsManager is a module-level singleton living on the bot's existing
#   asyncio loop (no threads, no extra loops). The buttplug library's event
#   callbacks are dispatched on that same loop, so plain sync callbacks and
#   dict mutation are safe.
# - NOTHING in this module ever raises at its API boundary: every public
#   method returns (success: bool, message: str) so a haptic failure can
#   never crash the bot or a directive round.
# - Safety model (layered, in order):
#     1. Intensity is clamped to HAPTIC_MAX_INTENSITY (0-100). Position
#        commands (stroker axes) instead clamp to the physical 0-100 axis
#        range — a location, not a power level.
#     2. Every vibration/position command self-terminates: a per-device
#        dead-man task fires after the command's duration, hard-capped by
#        HAPTIC_AUTO_STOP_SECONDS. Devices can never run indefinitely even
#        if the bot process dies mid-command.
#     3. stop_all fires on server disconnect, !noHaptics/!haptics stop, and
#       the !restart path (os.execv skips atexit, so restart stops devices
#       explicitly before re-exec).
#     4. panic_stop_all() is an atexit backstop: on interpreter exit it
#        opens a fresh short-lived connection and stops everything.
# - vibrate()/position() are fire-and-forget by default (they return as
#   soon as the command is sent; the dead-man timers keep running in the
#   background). The <haptic> directive path passes wait=True instead:
#   the call completes only after the command's full lifecycle —
#   duration elapsed AND the auto-stop command delivered — so
#   successive <haptic> calls in one LLM reply serialize instead of
#   clobbering each other.
# - Connection attempts are backed off (minimum RETRY_SECONDS between
#   attempts) so a down Intiface server can't be hammered on every turn.

import asyncio
import atexit
import time

import config

# Minimum seconds between (re)connect attempts when the server is down.
_RETRY_SECONDS = 30

# Module-level singleton (created lazily by get_manager()).
_manager = None

# Guard so the atexit panic-stop runs at most once per process.
_panic_done = False


def get_manager():
    """Return the HapticsManager singleton, creating it on first use.

    Only call this from async context (the manager binds an asyncio.Lock /
    schedules tasks on the running loop).
    """
    global _manager
    if _manager is None:
        _manager = HapticsManager()
    return _manager


def enabled_for(db=None, channel_name=None):
    """Effective haptics state for a channel — single source of truth for
    all three enforcement points (prompt-side tool hide, directive executor
    gate, !haptics status).

    Pure per-channel override: the "haptics_enabled" channel setting wins
    when present (written by !haptics / !noHaptics, commands.py); channels
    with no setting fall back to the global HAPTIC_ENABLED config default.
    A missing db/channel_name (no channel context available) also falls
    back to the config default."""
    if db is not None and channel_name:
        from .database import get_channel_setting
        raw = get_channel_setting(db, channel_name, "haptics_enabled")
        if raw is not None:
            return raw == "1"
    return bool(getattr(config, "HAPTIC_ENABLED", False))


def is_library_installed():
    try:
        import buttplug  # noqa: F401
        return True
    except ImportError:
        return False


class HapticsManager:
    def __init__(self):
        self._client = None            # buttplug.ButtplugClient when connected
        self._connect_lock = asyncio.Lock()
        self._auto_stop_tasks = {}     # (device index, feature idx|None) -> dead-man asyncio.Task
        self._next_connect_at = 0.0    # monotonic time gate for retries
        self._ever_connected = False   # True once any connect succeeded
        self._last_error = None
        # Lazy buttplug module cache
        self._bp = None
        self._bp_checked = False

    # ------------------------------------------------------------------
    # Small config/state helpers
    # ------------------------------------------------------------------

    def _library(self):
        """Lazily import the buttplug package; cache the result. Returns
        the module or None when it is not installed."""
        if not self._bp_checked:
            try:
                import buttplug
                self._bp = buttplug
            except ImportError:
                self._bp = None
            self._bp_checked = True
        return self._bp

    def _url(self):
        return str(getattr(config, "HAPTIC_SERVER_WS", "ws://127.0.0.1:12345"))

    def _max_intensity(self):
        try:
            v = int(getattr(config, "HAPTIC_MAX_INTENSITY", 100))
        except (TypeError, ValueError):
            v = 100
        return max(0, min(100, v))

    def _auto_stop_cap(self):
        try:
            v = float(getattr(config, "HAPTIC_AUTO_STOP_SECONDS", 30))
        except (TypeError, ValueError):
            v = 30
        return max(1.0, v)

    def _normalize_duration(self, raw):
        """Parse and clamp a duration exactly as vibrate()/position()
        treat it: a number of seconds, must be positive, hard-capped by
        HAPTIC_AUTO_STOP_SECONDS. Returns (err, duration, clamped, cap):
        err is None on success or a ready-to-return error message;
        clamped reports whether the cap reduced the value."""
        try:
            d = float(raw)
        except (TypeError, ValueError):
            return "Invalid duration — use a number of seconds.", None, False, None
        if d <= 0:
            return "Duration must be a positive number of seconds.", None, False, None
        cap = self._auto_stop_cap()
        clamped = d > cap
        if clamped:
            d = cap
        return None, d, clamped, cap

    @property
    def connected(self):
        try:
            return bool(self._client is not None and self._client.connected)
        except Exception:
            return False

    def _dev_label(self, device):
        try:
            return getattr(device, "display_name", None) or device.name
        except Exception:
            return "unknown device"

    @staticmethod
    def _fmt_secs(d):
        # Whole seconds for >= 0.95; one decimal for sub-second commands
        # (int(round(0.4)) == 0 would read as "for 0s" — confusing).
        return str(int(round(d))) if d >= 0.95 else f"{d:.1f}"

    def _resolve_devices(self, device_ref):
        """Resolve the optional device attribute (name, display name, or
        numeric index) to a list of ButtplugDevice objects. None/empty
        matches ALL connected devices."""
        if self._client is None:
            return []
        devices = list(self._client.devices.values())
        if devices and isinstance(devices[0], tuple):
            # Defensive: if devices ever iterates as (index, device) pairs.
            devices = [d for _, d in devices]
        if not device_ref:
            return devices
        ref = str(device_ref).strip().lower()
        if not ref:
            return devices
        if ref.isdigit():
            idx = int(ref)
            d = self._client.devices.get(idx)
            return [d] if d is not None else []
        # Exact name/display_name match first, then substring match.
        for d in devices:
            names = [str(getattr(d, "name", "") or "").lower()]
            display = getattr(d, "display_name", None)
            if display:
                names.append(str(display).lower())
            if any(n == ref for n in names):
                return [d]
        matched = []
        for d in devices:
            haystack = (str(getattr(d, "name", "") or "") + " "
                        + str(getattr(d, "display_name", "") or "")).lower()
            if ref in haystack:
                matched.append(d)
        return matched

    def _no_devices_msg(self, device_ref):
        if not device_ref:
            return ("No haptic devices are connected. Ask the user to turn on / pair "
                    "their device in Intiface Central, or to run `!haptics scan`.")
        # Smart hint: the roster prints feature (motor) names alongside device
        # names, so a failed device match may actually be a feature name —
        # surface the distinction instead of a dead-end error.
        ref = str(device_ref).strip().casefold()
        if self.connected and self._client is not None:
            for d in self._client.devices.values():
                for f in (d.features or {}).values():
                    desc = (f.description or "").strip()
                    if desc and ref in desc.casefold():
                        return (f"{device_ref!r} is a motor/feature of "
                                f"{self._dev_label(d)} (a device), not a device name. "
                                f'Target the device — device="{self._dev_label(d)}" — '
                                f'optionally adding feature="{desc}" to drive just '
                                "that motor.")
        return (f"No connected haptic device matches {device_ref!r}. "
                "Ask the user to check their device names in Intiface Central.")

    def _resolve_feature(self, device, feature_ref):
        """Resolve a feature reference (index or name) within ONE device.
        Returns (feature, None) on success, or (None, error_message) — the
        error lists the device's available features so the model can
        self-correct."""
        ref = str(feature_ref).strip()
        feats = device.features or {}
        if not ref:
            return None, "Empty feature reference."
        if ref.isdigit():
            feat = feats.get(int(ref))
            if feat is not None:
                return feat, None
            return None, self._feature_list_err(device, ref)
        # Exact description match first, then substring (case-insensitive) —
        # mirrors device resolution.
        for f in feats.values():
            if (f.description or "").strip().casefold() == ref.casefold():
                return f, None
        for f in feats.values():
            if ref.casefold() in (f.description or "").casefold():
                return f, None
        return None, self._feature_list_err(device, ref)

    def _feature_list_err(self, device, ref):
        feats = device.features or {}
        names = ", ".join(f'{f.index}:"{f.description or "unnamed"}"'
                          for f in feats.values())
        base = f"no feature matching {ref!r}" if ref else "no features"
        return (f"{base} — available features: {names or '(none)'}")

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def _install_callbacks(self, client):
        # Callbacks MUST be set before connect(): the buttplug handshake
        # includes the initial device list, so on_device_added fires during
        # await connect(). All callbacks are sync (cheap state/prints) —
        # the library dispatches them on our loop, inline.
        def _on_added(device):
            print(f"💠 haptics: device connected: {self._dev_label(device)}")

        def _on_removed(device):
            print(f"💠 haptics: device disconnected: {self._dev_label(device)}")
            self._cancel_auto_stops(getattr(device, "index", None))

        def _on_scan_finished():
            print("💠 haptics: scanning finished")

        def _on_disconnect():
            print("💠 haptics: server connection lost — clearing device state")
            self._cancel_auto_stops()
            self._client = None

        def _on_error(exc):
            print(f"💠 haptics: server error: {exc}")

        client.on_device_added = _on_added
        client.on_device_removed = _on_removed
        client.on_scanning_finished = _on_scan_finished
        client.on_server_disconnect = _on_disconnect
        client.on_error = _on_error

    async def _ensure_connected(self):
        """Make sure a live client connection exists. Returns None on
        success, or an error message string. Never raises.

        Deliberately NOT gated on enablement: haptics are enabled per
        channel (enabled_for above) and the manager is channel-agnostic —
        the directive executor (directives.py) is the enforcement point,
        and it resolves the caller's channel before reaching the manager."""
        bp = self._library()
        if bp is None:
            print("💠 haptics: refusing action — buttplug library not installed")
            return ("The buttplug haptic client library is not installed. "
                    "Ask the user to re-run utils/install_deps.py.")
        if self.connected:
            return None
        if time.monotonic() < self._next_connect_at:
            print(f"💠 haptics: refusing action — connect backoff active "
                  f"(last error: {self._last_error or 'connection failed'})")
            return (f"Not connected to the haptic server (Intiface); retrying soon. "
                    f"Last error: {self._last_error or 'connection failed'}")
        async with self._connect_lock:
            # Re-check after acquiring the lock (another coroutine may have
            # connected while we waited).
            if self.connected:
                return None
            client = bp.ButtplugClient("Alcove")
            self._install_callbacks(client)
            try:
                await client.connect(self._url())
            except Exception as e:
                self._last_error = str(e)
                self._next_connect_at = time.monotonic() + _RETRY_SECONDS
                print(f"💠 haptics: connect to {self._url()} failed: {e}")
                return (f"Could not connect to the haptic server (Intiface) at "
                        f"{self._url()}: {e}. Is Intiface Central running with "
                        "its server started?")
            self._client = client
            self._ever_connected = True
            self._last_error = None
            print(f"💠 haptics: connected to server ({client.server_name}) at {self._url()}")
            # Best-effort background scan so devices that are paired
            # server-side but not yet connected get discovered. Devices
            # already connected were reported during the handshake.
            asyncio.get_running_loop().create_task(self._bg_scan(client))
            return None

    async def _bg_scan(self, client):
        try:
            await client.start_scanning()
            print("💠 haptics: background scan started")
        except Exception as e:
            print(f"💠 haptics: background scan failed: {e}")

    async def _refresh_roster(self):
        """Re-request the authoritative device list from the server.

        Belt-and-suspenders against stale event state: the server can
        swap devices at the same index without broadcasting any event
        (observed with multiple simulated devices — an upstream bug), so
        the client's event-maintained roster can silently diverge from
        ground truth. Acting on a stale roster could drive the WRONG
        hardware, so every command path re-pulls before resolving
        targets.

        Uses the library's _request_device_list() — private but stable
        (connect() itself uses it for the handshake); it updates
        client._devices and fires on_device_added/removed callbacks.
        Fails soft: on any error we keep the event state and log.
        """
        if not self.connected or self._client is None:
            return
        try:
            await self._client._request_device_list()
            print("💠 haptics: roster re-pulled from server")
        except Exception as e:
            print(f"💠 haptics: roster re-pull failed (using event state): {e}")

    # ------------------------------------------------------------------
    # Dead-man auto-stop timers
    # ------------------------------------------------------------------

    # Timers are keyed (device_index, feature_index_or_None). A whole-device
    # command uses feature_index None; a per-feature command targets one motor.
    # Semantics:
    #   - A whole-device command replaces ALL of that device's timers (the
    #     entire device is re-commanded; its clock fully resets).
    #   - A single-feature command replaces only that feature's timer and
    #     coexists with any whole-device timer (each stops its own scope):
    #     vibrate whole device for 5s, then Motor 1 for 3s → Motor 1 stops at
    #     +3s, Motor 2 at +5s.

    def _cancel_auto_stops(self, device_index=None):
        """Cancel dead-man timers: every one of them, or just one device's."""
        if device_index is None:
            for task in list(self._auto_stop_tasks.values()):
                task.cancel()
            self._auto_stop_tasks.clear()
            return
        for key in [k for k in self._auto_stop_tasks if k[0] == device_index]:
            task = self._auto_stop_tasks.pop(key)
            task.cancel()

    def _cancel_auto_stop(self, device_index, feature_index):
        """Cancel one specific (device, feature) timer, if armed."""
        task = self._auto_stop_tasks.pop((device_index, feature_index), None)
        if task:
            task.cancel()

    def _arm_auto_stop(self, device_index, feature_index, duration):
        """Arm the dead-man timer for one command scope. Returns the created
        asyncio.Task so wait=True callers can await the command's full
        lifecycle (the task completes only after its stop command has been
        sent)."""
        if feature_index is None:
            # Whole-device command: full reset of the device's timers.
            self._cancel_auto_stops(device_index)
        else:
            # Feature command: replace only this feature's timer; leave any
            # whole-device timer (and other features) running on their own
            # clocks.
            self._cancel_auto_stop(device_index, feature_index)
        key = (device_index, feature_index)
        task = asyncio.get_running_loop().create_task(
            self._auto_stop(device_index, feature_index, duration)
        )
        self._auto_stop_tasks[key] = task
        return task

    async def _auto_stop(self, device_index, feature_index, duration):
        try:
            await asyncio.sleep(duration)
            client = self._client
            if client is not None and client.connected:
                device = client.devices.get(device_index)
                if device is not None:
                    if feature_index is None:
                        await device.stop()
                        print(f"💠 haptics: auto-stop fired for {self._dev_label(device)}")
                    else:
                        feature = (device.features or {}).get(feature_index)
                        if feature is not None:
                            await feature.stop()
                            print(f"💠 haptics: auto-stop fired for "
                                  f"{self._dev_label(device)} feature {feature_index} "
                                  f"({feature.description or 'unnamed'})")
        except asyncio.CancelledError:
            pass  # superseded by a newer command or an explicit stop
        except Exception as e:
            print(f"💠 haptics: auto-stop failed for device {device_index}: {e}")
        finally:
            # Only remove OUR entry — a newer command may have armed its own
            # timer for this device/feature in the meantime.
            key = (device_index, feature_index)
            if self._auto_stop_tasks.get(key) is asyncio.current_task():
                self._auto_stop_tasks.pop(key, None)

    # ------------------------------------------------------------------
    # Public API — every method returns (success: bool, message: str)
    # ------------------------------------------------------------------

    def preview_duration(self, raw):
        """The effective (clamped) duration a vibrate/position call with
        this raw duration value will actually run for, or None when the
        value is invalid. Lets the <haptic> directive path count down the
        TRUE command duration (including the HAPTIC_AUTO_STOP_SECONDS
        cap) — it cannot drift from real behavior because it runs the
        same normalizer the command paths use."""
        err, d, _clamped, _cap = self._normalize_duration(raw)
        return None if err else d

    async def vibrate(self, intensity, duration, device=None, feature=None, wait=False):
        """Vibrate one or all devices. intensity: 0-100 (clamped to
        HAPTIC_MAX_INTENSITY); duration: seconds (capped by
        HAPTIC_AUTO_STOP_SECONDS); device: optional name/index filter;
        feature: optional index/name of ONE motor within the device
        (requires device to be set) — omit to drive all of the device's
        vibration features together. wait=True holds the call open until
        the command's full lifecycle completes — duration elapsed and
        the auto-stop command delivered — so successive commands
        serialize; the <haptic> directive path uses this. The default
        (wait=False) returns immediately after the command is sent."""
        if feature is not None and device is None:
            return False, ("Vibrating a single motor requires its device — "
                           'add device="..." (names from action="list").')
        err = await self._ensure_connected()
        if err:
            return False, err
        await self._refresh_roster()
        try:
            intensity = float(intensity)
        except (TypeError, ValueError):
            return False, "Invalid intensity — use a number from 0 to 100."
        dur_err, duration, clamped_d, cap = self._normalize_duration(duration)
        if dur_err:
            return False, dur_err

        bp = self._library()
        max_i = self._max_intensity()
        clamped_i = intensity > max_i
        if intensity < 0:
            intensity = 0.0
        if clamped_i:
            intensity = float(max_i)
        value = max(0.0, min(1.0, intensity / 100.0))

        targets = self._resolve_devices(device)
        if not targets:
            return False, self._no_devices_msg(device)

        stopped_ok, failures, armed = [], [], []
        for d in targets:
            try:
                if feature is not None:
                    # Per-feature targeting: resolve and command ONE motor.
                    feat, feat_err = self._resolve_feature(d, feature)
                    if feat is None:
                        print(f"💠 haptics: vibrate skipped — {self._dev_label(d)}: {feat_err}")
                        failures.append(f"{self._dev_label(d)}: {feat_err}")
                        continue
                    if not feat.has_output(bp.OutputType.VIBRATE):
                        m = (f'feature {feat.index} ("{feat.description or "unnamed"}") '
                             "has no vibration output")
                        print(f"💠 haptics: vibrate skipped — {self._dev_label(d)}: {m}")
                        failures.append(f"{self._dev_label(d)}: {m}")
                        continue
                    await feat.run_output(bp.DeviceOutputCommand(bp.OutputType.VIBRATE, value))
                    print(f"💠 haptics: vibrate -> {self._dev_label(d)} feature "
                          f'{feat.index} ("{feat.description or "unnamed"}"): '
                          f"{int(round(intensity))}% for {self._fmt_secs(duration)}s")
                    armed.append(self._arm_auto_stop(d.index, feat.index, duration))
                    stopped_ok.append(f"{self._dev_label(d)}/{feat.description or feat.index}")
                else:
                    # Whole-device: drive all vibration features together.
                    if not d.has_output(bp.OutputType.VIBRATE):
                        print(f"💠 haptics: vibrate skipped — {self._dev_label(d)} has no vibration output")
                        failures.append(f"{self._dev_label(d)} has no vibration output")
                        continue
                    await d.run_output(bp.DeviceOutputCommand(bp.OutputType.VIBRATE, value))
                    print(f"💠 haptics: vibrate -> {self._dev_label(d)}: "
                          f"{int(round(intensity))}% for {self._fmt_secs(duration)}s")
                    armed.append(self._arm_auto_stop(d.index, None, duration))
                    stopped_ok.append(self._dev_label(d))
            except Exception as e:
                print(f"💠 haptics: vibrate FAILED for {self._dev_label(d)}: {e}")
                failures.append(f"{self._dev_label(d)}: {e}")

        if not stopped_ok:
            return False, "Vibration failed: " + "; ".join(failures)
        if wait and armed:
            # Synchronous mode (the <haptic> directive path): hold the call
            # open until every armed dead-man timer has fired AND its stop
            # command has been delivered, so the next haptic command cannot
            # begin mid-command and clobber this one. return_exceptions: a
            # timer cancelled by an explicit stop / server disconnect ends
            # the wait early instead of raising.
            await asyncio.gather(*armed, return_exceptions=True)
        unit = "motor(s)/feature(s)" if feature is not None else "device(s)"
        msg = (f"Vibrating {len(stopped_ok)} {unit} at {int(round(intensity))}% "
               f"for {self._fmt_secs(duration)}s: {', '.join(stopped_ok)}.")
        if clamped_i:
            msg += f" (intensity capped at {max_i}% by HAPTIC_MAX_INTENSITY)"
        if clamped_d:
            msg += f" (duration capped at {int(cap)}s by HAPTIC_AUTO_STOP_SECONDS)"
        if failures:
            msg += " | Not vibrating: " + "; ".join(failures)
        return True, msg

    async def _run_position(self, target, value, duration):
        """Send one position command to a target (DeviceFeature or
        ButtplugDevice), preferring a timed glide — POSITION_WITH_DURATION,
        the axis moves to the target over `duration` — over an immediate
        POSITION jump. Returns (mode, None) on success where mode is
        "glide" or "set", or (None, error_message) when the target has no
        position outputs. Send failures raise; the caller's per-device
        handler reports them."""
        bp = self._library()
        if target.has_output(bp.OutputType.POSITION_WITH_DURATION):
            # Glide: the server clamps the ms to the axis's allowed range.
            await target.run_output(bp.DeviceOutputCommand(
                bp.OutputType.POSITION_WITH_DURATION, value,
                int(round(duration * 1000))))
            return "glide", None
        if target.has_output(bp.OutputType.POSITION):
            # Immediate set: the axis jumps to the position; duration only
            # bounds the dead-man timer.
            await target.run_output(bp.DeviceOutputCommand(
                bp.OutputType.POSITION, value))
            return "set", None
        return None, "has no position/linear output"

    async def position(self, position, duration, device=None, feature=None, wait=False):
        """Move a stroker/linear device to a target position. position:
        0-100 (percent along the stroke axis, 0 = bottom / retracted,
        100 = top / extended) — deliberately NOT capped by
        HAPTIC_MAX_INTENSITY (it is a location, not a power level:
        capping it would make the top of the stroke unreachable);
        duration: seconds (capped by HAPTIC_AUTO_STOP_SECONDS) — the
        glide time on POSITION_WITH_DURATION devices, otherwise just the
        dead-man stop deadline; device/feature targeting mirrors
        vibrate(). wait=True mirrors vibrate()'s synchronous mode: the
        call completes only after the deadline has fully elapsed and the
        auto-stop command is delivered."""
        if feature is not None and device is None:
            return False, ("Positioning a single axis requires its device — "
                           'add device="..." (names from action="list").')
        err = await self._ensure_connected()
        if err:
            return False, err
        await self._refresh_roster()
        try:
            position = float(position)
        except (TypeError, ValueError):
            return False, "Invalid position — use a number from 0 to 100."
        dur_err, duration, clamped_d, cap = self._normalize_duration(duration)
        if dur_err:
            return False, dur_err

        position = max(0.0, min(100.0, position))
        value = position / 100.0

        targets = self._resolve_devices(device)
        if not targets:
            return False, self._no_devices_msg(device)

        moved_ok, failures, modes, armed = [], [], set(), []
        for d in targets:
            try:
                if feature is not None:
                    # Per-feature targeting: resolve and command ONE axis.
                    feat, feat_err = self._resolve_feature(d, feature)
                    if feat is None:
                        print(f"💠 haptics: position skipped — {self._dev_label(d)}: {feat_err}")
                        failures.append(f"{self._dev_label(d)}: {feat_err}")
                        continue
                    feat_label = f'feature {feat.index} ("{feat.description or "unnamed"}")'
                    mode, cmd_err = await self._run_position(feat, value, duration)
                    if cmd_err:
                        m = f"{feat_label} {cmd_err}"
                        print(f"💠 haptics: position skipped — {self._dev_label(d)}: {m}")
                        failures.append(f"{self._dev_label(d)}: {m}")
                        continue
                    tail = (f"over {self._fmt_secs(duration)}s" if mode == "glide"
                            else f"(immediate; auto-stop in {self._fmt_secs(duration)}s)")
                    print(f"💠 haptics: position -> {self._dev_label(d)} feature "
                          f'{feat.index} ("{feat.description or "unnamed"}"): '
                          f"{int(round(position))}% {tail}")
                    armed.append(self._arm_auto_stop(d.index, feat.index, duration))
                    moved_ok.append(f"{self._dev_label(d)}/{feat.description or feat.index}")
                else:
                    # Whole-device: drive every position-capable axis.
                    mode, cmd_err = await self._run_position(d, value, duration)
                    if cmd_err:
                        m = f"{self._dev_label(d)} {cmd_err}"
                        print(f"💠 haptics: position skipped — {m}")
                        failures.append(m)
                        continue
                    tail = (f"over {self._fmt_secs(duration)}s" if mode == "glide"
                            else f"(immediate; auto-stop in {self._fmt_secs(duration)}s)")
                    print(f"💠 haptics: position -> {self._dev_label(d)}: "
                          f"{int(round(position))}% {tail}")
                    armed.append(self._arm_auto_stop(d.index, None, duration))
                    moved_ok.append(self._dev_label(d))
                modes.add(mode)
            except Exception as e:
                print(f"💠 haptics: position FAILED for {self._dev_label(d)}: {e}")
                failures.append(f"{self._dev_label(d)}: {e}")

        if not moved_ok:
            return False, "Position failed: " + "; ".join(failures)
        if wait and armed:
            # Synchronous mode (the <haptic> directive path): hold the call
            # open until every armed dead-man timer has fired AND its stop
            # command has been delivered, so the next haptic command cannot
            # begin mid-command and clobber this one. return_exceptions: a
            # timer cancelled by an explicit stop / server disconnect ends
            # the wait early instead of raising.
            await asyncio.gather(*armed, return_exceptions=True)
        unit = "axis/feature(s)" if feature is not None else "device(s)"
        if modes == {"glide"}:
            motion = f"over {self._fmt_secs(duration)}s"
        elif modes == {"set"}:
            motion = f"immediately (auto-stop in {self._fmt_secs(duration)}s)"
        else:
            motion = (f"over {self._fmt_secs(duration)}s (immediate-set on some axes; "
                      f"auto-stop in {self._fmt_secs(duration)}s)")
        msg = (f"Moving {len(moved_ok)} {unit} to {int(round(position))}% {motion}: "
               + ", ".join(moved_ok) + ".")
        if clamped_d:
            msg += f" (duration capped at {int(cap)}s by HAPTIC_AUTO_STOP_SECONDS)"
        if failures:
            msg += " | Not moving: " + "; ".join(failures)
        return True, msg

    async def stop(self, device=None, feature=None):
        """Stop one feature of one device, one whole device, or everything
        (device=None, feature=None). Never attempts a (re)connect — if we
        have no server connection, nothing we control is running, which is
        itself the stopped state."""
        if feature is not None and device is None:
            return False, ("Stopping a single motor requires its device — "
                           'add device="..." (names from action="list").')
        if not self.connected:
            self._cancel_auto_stops()
            return True, "No haptic devices to stop (not connected to a haptic server)."
        await self._refresh_roster()

        # Feature-level stop: stop ONE motor of each matched device.
        if feature is not None:
            targets = self._resolve_devices(device)
            if not targets:
                return False, self._no_devices_msg(device)
            stopped, failures = [], []
            for d in targets:
                feat, feat_err = self._resolve_feature(d, feature)
                if feat is None:
                    failures.append(f"{self._dev_label(d)}: {feat_err}")
                    continue
                try:
                    await feat.stop()
                    self._cancel_auto_stop(d.index, feat.index)
                    print(f"💠 haptics: stop -> {self._dev_label(d)} feature "
                          f'{feat.index} ("{feat.description or "unnamed"}")')
                    stopped.append(f"{self._dev_label(d)}/{feat.description or feat.index}")
                except Exception as e:
                    print(f"💠 haptics: stop FAILED for {self._dev_label(d)} "
                          f"feature {feat.index}: {e}")
                    failures.append(f"{self._dev_label(d)}: {e}")
            if stopped:
                msg = f"Stopped {len(stopped)} motor(s)/feature(s): " + ", ".join(stopped) + "."
                if failures:
                    msg += " | Failed: " + "; ".join(failures)
                return True, msg
            return False, "Stop failed: " + "; ".join(failures)

        # Whole-device stop.
        if device is None:
            # Stopping everything: all timers go too.
            self._cancel_auto_stops()
        targets = self._resolve_devices(device)
        if not targets:
            if device:
                return False, self._no_devices_msg(device)
            # "stop everything" with nothing connected is itself the
            # stopped state — success, not an error.
            return True, "No haptic devices to stop (none connected)."
        failures = []
        for d in targets:
            try:
                await d.stop()
                # Only this device's timers go — other devices keep their
                # own dead-man clocks (they may still be vibrating).
                self._cancel_auto_stops(d.index)
                print(f"💠 haptics: stop -> {self._dev_label(d)}")
            except Exception as e:
                print(f"💠 haptics: stop FAILED for {self._dev_label(d)}: {e}")
                failures.append(f"{self._dev_label(d)}: {e}")
        if failures:
            return False, "Stop failed: " + "; ".join(failures)
        return True, f"Stopped {len(targets)} device(s): " + ", ".join(self._dev_label(d) for d in targets) + "."

    async def stop_all(self):
        """Stop every connected device. Deliberately does NOT check
        enablement — a stop must always work (e.g. !noHaptics stops
        devices before flipping the channel's setting)."""
        self._cancel_auto_stops()
        if not self.connected:
            return True, "No haptic devices to stop (not connected to a haptic server)."
        try:
            await self._client.stop_all_devices()
            print("💠 haptics: stop_all_devices sent to server")
            return True, "All haptic devices stopped."
        except Exception as e:
            print(f"💠 haptics: stop_all_devices FAILED: {e}")
            return False, f"Stop-all failed: {e}"

    async def battery(self, device=None):
        """Read battery levels for one or all devices with a battery sensor."""
        err = await self._ensure_connected()
        if err:
            return False, err
        await self._refresh_roster()
        targets = self._resolve_devices(device)
        if not targets:
            return False, self._no_devices_msg(device)
        readings, no_sensor = [], []
        for d in targets:
            try:
                if d.has_battery():
                    level = await d.battery()
                    print(f"💠 haptics: battery <- {self._dev_label(d)}: {int(round(level * 100))}%")
                    readings.append(f"{self._dev_label(d)}: {int(round(level * 100))}%")
                else:
                    no_sensor.append(self._dev_label(d))
            except Exception as e:
                print(f"💠 haptics: battery read FAILED for {self._dev_label(d)}: {e}")
                no_sensor.append(f"{self._dev_label(d)} (read failed: {e})")
        if not readings:
            if no_sensor:
                return False, "No battery readings — devices without sensors: " + ", ".join(no_sensor)
            return False, "No battery readings available."
        msg = "Battery: " + ", ".join(readings)
        if no_sensor:
            msg += " | No battery sensor: " + ", ".join(no_sensor)
        return True, msg

    async def scan(self):
        """Ask the server to scan for devices (user-initiated via
        !haptics scan). Found devices arrive via on_device_added."""
        err = await self._ensure_connected()
        if err:
            return False, err
        try:
            await self._client.start_scanning()
            print("💠 haptics: start_scanning sent to server")
            return True, ("Scanning for haptic devices — turn on / pair the device in "
                          "Intiface Central; connected devices report as they appear.")
        except Exception as e:
            print(f"💠 haptics: start_scanning FAILED: {e}")
            return False, f"Could not start scanning: {e}"

    async def scan_and_report(self, wait=5.0):
        """Start a scan, give the device managers a moment to discover
        hardware, then build a user-facing report for !haptics scan.
        Returns (success: bool, report: str).

        Client-side scanning only triggers Intiface's own device
        managers — a device the server cannot see (not powered, not
        paired, wrong manager enabled, not in the device config) will
        never appear no matter how often we scan, so the empty result
        carries the Intiface setup guidance."""
        err = await self._ensure_connected()
        if err:
            return False, err
        # Ground-truth baseline before the scan (event state may be stale
        # — see _refresh_roster).
        await self._refresh_roster()
        before = set(self.device_names())
        ok, msg = await self.scan()
        if not ok:
            return False, msg
        await asyncio.sleep(wait)
        # Ground-truth roster after the discovery window: both the diff
        # and the reported roster come from the server, not events.
        await self._refresh_roster()
        after = set(self.device_names())
        new = sorted(after - before)
        print(f"💠 haptics: scan report — {len(after)} device(s) connected, "
              f"{len(new)} new during scan")
        lines = []
        if new:
            lines.append(f"Found {len(new)} new device(s): {', '.join(new)}")
            lines.append(self.list_devices())
        else:
            lines.append("No new devices found during the scan.")
            if after:
                lines.append(self.list_devices())
            else:
                lines.append("No haptic devices are currently connected.")
                lines.append(
                    "If your device isn't showing up: it must first be connected/paired "
                    "in Intiface Central — check that it's powered on, in pairing mode, "
                    "and its Device Manager is enabled (App Modes → Engine). For testing "
                    "without hardware, enable Simulated Devices under App Modes → Engine → "
                    "Advanced settings, then run `!haptics scan` again."
                )
        return True, "\n".join(lines)

    # ------------------------------------------------------------------
    # Status / introspection
    # ------------------------------------------------------------------

    def device_names(self):
        """Labels of currently connected devices (sync; used by
        scan_and_report's before/after diff and status displays)."""
        if not self.connected or self._client is None:
            return []
        return [self._dev_label(d) for d in self._client.devices.values()]

    async def device_list(self):
        """Connected-device roster with a connection check first — used by
        <haptic action="list"> so the model can discover device names and
        capabilities before targeting a specific device. Re-pulls the
        authoritative roster so the reported state is ground truth, not
        possibly-stale event state. Returns (success: bool, report: str)."""
        err = await self._ensure_connected()
        if err:
            return False, err
        await self._refresh_roster()
        return True, self.list_devices()

    async def status_report(self):
        """Connectivity-verifying status for !haptics status: connect first
        (the connection is otherwise lazy, so a fresh process would always
        report "not connected"), bypassing the retry backoff because the
        user explicitly asked, then re-pull the authoritative roster and
        return the status text. A failed connect is not an error here —
        it is recorded in _last_error and shown by status()."""
        if not self.connected:
            self._next_connect_at = 0.0
            await self._ensure_connected()
        await self._refresh_roster()
        return self.status()

    def status(self):
        """One-screen status summary for !haptics status. The manager is
        channel-agnostic, so this reports the global config default; the
        per-channel effective state is prepended by commands.py."""
        lines = [f"Config default (HAPTIC_ENABLED): {'yes' if enabled_for() else 'no'}"]
        lines.append(f"Library (buttplug): {'installed' if is_library_installed() else 'NOT installed — re-run utils/install_deps.py'}")
        if self.connected and self._client is not None:
            server = getattr(self._client, "server_name", None) or "unknown"
            lines.append(f"Server: {server} ({self._url()})")
            devices = list(self._client.devices.values())
            if devices:
                lines.append("Devices:")
                lines.append(self.list_devices())
            else:
                lines.append("Devices: none connected (run `!haptics scan` after pairing in Intiface Central)")
        else:
            lines.append(f"Server: not connected ({self._url()})")
            if self._last_error:
                lines.append(f"Last error: {self._last_error}")
        active = len(self._auto_stop_tasks)
        if active:
            lines.append(f"Active auto-stop timers: {active}")
        lines.append("Max intensity / auto-stop: "
                     f"{self._max_intensity()}% / {int(self._auto_stop_cap())}s")
        return "\n".join(lines)

    def list_devices(self):
        """Device roster with full capability detail for the tool result /
        status output. Capabilities come straight from the server-reported
        feature set: output types with counts and feature descriptions
        (real hardware names them things like "Clitoral Stimulator"), plus
        battery presence. Raw value ranges are deliberately NOT shown —
        they are internal step counts (e.g. [0-20]) that the model could
        mistake for intensity values; the tool is percent-based and clamps
        regardless."""
        if not self.connected or self._client is None:
            return "No haptic devices (not connected to a haptic server)."
        devices = list(self._client.devices.values())
        if not devices:
            return ("No haptic devices connected. The user should turn on / pair a "
                    "device in Intiface Central (or run `!haptics scan`).")
        parts = [f"{len(devices)} haptic device(s) connected:"]
        for d in devices:
            # Capability summary: output type -> [(feature index, name)],
            # plus any inputs (battery). Feature indexes are shown so the
            # feature attribute can target them by index as well as by name.
            output_features = {}  # "Vibrate" -> [(0, "Motor 1"), ...]
            for feature in (d.features or {}).values():
                for out_name in (feature.outputs or {}):
                    output_features.setdefault(out_name, []).append(
                        (feature.index, feature.description or "?")
                    )
            segs = []
            for out_name, feats in output_features.items():
                segs.append(f"{out_name} ×{len(feats)} ("
                            + ", ".join(f'{i}:"{n}"' for i, n in feats) + ")")
            try:
                if d.has_battery():
                    segs.append("Battery")
            except Exception:
                pass
            caps = "; ".join(segs) if segs else "no reported capabilities"
            vibe_note = "" if "Vibrate" in output_features else " — no vibration"
            pos_note = ("" if ("Position" in output_features
                               or "HwPositionWithDuration" in output_features)
                        else " — no position")
            parts.append(f"- {self._dev_label(d)} (index {d.index}): {caps}{vibe_note}{pos_note}")
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # Shutdown paths
    # ------------------------------------------------------------------

    async def shutdown(self):
        """Clean shutdown: stop all devices, then disconnect the client.
        Used by the !restart path (os.execv skips atexit, so this is the
        only clean-stop opportunity there)."""
        self._cancel_auto_stops()
        client = self._client
        self._client = None
        if client is None:
            return
        try:
            if client.connected:
                await client.stop_all_devices()
            await client.disconnect()
            print("💠 haptics: shut down cleanly (all devices stopped)")
        except Exception as e:
            print(f"💠 haptics: shutdown error: {e}")

    async def _panic_stop_async(self):
        # Fresh, short-lived client: by the time this runs the original
        # event loop (and its websocket) is gone, so we reconnect purely to
        # deliver a stop-all.
        bp = self._library()
        if bp is None:
            return
        client = bp.ButtplugClient("Alcove Shutdown")
        await client.connect(self._url())
        await client.stop_all_devices()
        await client.disconnect()

    def panic_stop_all(self):
        """Synchronous atexit backstop: best-effort stop of all devices via
        a fresh connection (the bot's loop is already closed at exit time).
        No-op unless the manager ever connected during this process."""
        global _panic_done
        if _panic_done:
            return
        _panic_done = True
        mgr = _manager
        if mgr is None or not mgr._ever_connected:
            return
        try:
            asyncio.run(mgr._panic_stop_async())
            print("💠 haptics: panic stop-all delivered on exit")
        except Exception as e:
            print(f"💠 haptics: panic stop-all failed (dead-man timers apply): {e}")


def panic_stop_all():
    mgr = _manager
    if mgr is not None:
        mgr.panic_stop_all()


async def shutdown():
    """Module-level clean shutdown (stop all + disconnect) for the restart
    path. Safe to call unconditionally — no-ops when haptics were never
    used."""
    if _manager is not None:
        await _manager.shutdown()


# Backstop for every interpreter-exit path that runs Python cleanup
# (Ctrl+C, exceptions). os.execv (!restart) skips this — the restart
# handler calls shutdown() explicitly before re-exec. SIGKILL skips
# everything — the per-command dead-man timers are the final layer.
atexit.register(panic_stop_all)

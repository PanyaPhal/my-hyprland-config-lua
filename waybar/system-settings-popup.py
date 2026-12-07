#!/usr/bin/python3
"""Compact Waybar settings panels backed by NetworkManager, BlueZ and PipeWire."""

from __future__ import annotations

import json
import os
import pty
import re
import select
import shlex
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

# GTK Layer Shell only works on a Wayland GDK display. Waybar sessions often
# export DISPLAY as well, so select the backend explicitly before importing GTK.
os.environ["GDK_BACKEND"] = "wayland"

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GtkLayerShell", "0.1")
from gi.repository import Gdk, GLib, Gtk, GtkLayerShell


LOG_PATH = "/tmp/waybar-system-settings-popup.log"
_LOG_LOCK = threading.Lock()


def log_event(message: str) -> None:
    """Append click/startup/runtime diagnostics for Waybar-launched instances."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} {message}\n"
    try:
        with _LOG_LOCK:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 512 * 1024:
                with open(LOG_PATH, "w", encoding="utf-8"):
                    pass
            with open(LOG_PATH, "a", encoding="utf-8") as stream:
                stream.write(line)
                stream.flush()
    except OSError as exc:
        print(f"popup diagnostic log failed: {exc}", file=sys.stderr, flush=True)
    print(line.rstrip(), file=sys.stderr, flush=True)


def startup_elapsed_ms() -> float | None:
    try:
        origin = int(os.environ["WAYBAR_POPUP_REQUEST_NS"])
        return round((time.monotonic_ns() - origin) / 1_000_000, 1)
    except (KeyError, ValueError):
        return None


def cursor_position(display: Gdk.Display) -> tuple[int, int, str] | None:
    """Query cursor coordinates over Hyprland IPC without spawning hyprctl."""
    try:
        runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        socket_path = os.path.join(runtime, "hypr", signature, ".socket.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as ipc:
            ipc.settimeout(0.06)
            ipc.connect(socket_path)
            ipc.sendall(b"j/cursorpos")
            ipc.shutdown(socket.SHUT_WR)
            response = bytearray()
            while len(response) < 4096:
                try:
                    chunk = ipc.recv(4096 - len(response))
                except socket.timeout:
                    break
                if not chunk:
                    break
                response.extend(chunk)
                try:
                    position = json.loads(response.decode("utf-8"))
                    return int(position["x"]), int(position["y"]), "hyprland-socket"
                except (ValueError, KeyError, TypeError):
                    continue
            position = json.loads(response.decode("utf-8"))
            return int(position["x"]), int(position["y"]), "hyprland-socket"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log_event(f"Hyprland cursor query failed: {exc!r}")
    try:
        _screen, x, y = display.get_default_seat().get_pointer().get_position()
        if x >= 0 and y >= 0:
            return int(x), int(y), "GDK"
    except Exception as exc:
        log_event(f"GDK cursor query failed: {exc!r}")
    return None


CSS = b"""
window#settings-popup { background: transparent; border: none; box-shadow: none; }
.settings-card { background: #101010; color: #fff; border: 2px solid rgba(255,255,255,.8); border-radius: 14px; padding: 20px 14px; }
.settings-title { color: #fff; font: bold 12px 'JetBrains Mono Nerd Font', monospace; }
.settings-label { color: #fff; font: 11px 'JetBrains Mono Nerd Font', monospace; }
.settings-value { color: #fff; font: bold 22px 'JetBrains Mono Nerd Font', monospace; }
.settings-detail { color: #aaa; font: 10px 'JetBrains Mono Nerd Font', monospace; }
.settings-muted { color: #aaa; font: 10px 'JetBrains Mono Nerd Font', monospace; }
.settings-error { color: #ff9f9f; font: 10px 'JetBrains Mono Nerd Font', monospace; }
.settings-card button, .settings-card entry, .settings-card combobox, .settings-card scale { color: #fff; background-color: #101010; }
.settings-card button { border: 1px solid #626262; border-radius: 5px; padding: 2px 7px; background-image: none; box-shadow: none; }
.settings-card button:hover, .settings-card button:active, .settings-card button:focus { color:#fff; background:#202020; background-image:none; box-shadow:none; }
.settings-card separator { background-color: rgba(255,255,255,.22); min-height: 1px; }
.settings-card switch { color: #fff; background-color: #454545; min-width: 34px; min-height: 18px; }
.settings-card switch slider { min-width: 14px; min-height: 14px; }
.settings-card switch:checked { background-color: #5d8068; }
"""


def call(args: list[str], timeout: int = 12) -> str:
    command = shlex.join(args)
    try:
        result = subprocess.run(
            args, text=True, capture_output=True, timeout=timeout, check=False,
            env=os.environ.copy(),
        )
    except Exception as exc:
        log_event(f"command launch failed: {command}: {exc!r}")
        raise RuntimeError(f"Could not run {command}: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout or f"{args[0]} failed").strip()
        log_event(f"command failed exit={result.returncode}: {command}: {detail}")
        raise RuntimeError(f"{command} failed: {detail}")
    return result.stdout.strip()


def fields(line: str) -> list[str]:
    """Split nmcli's escaped terse output at unescaped colons."""
    out, field, escaped = [], [], False
    for char in line:
        if escaped:
            field.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            out.append("".join(field)); field = []
        else:
            field.append(char)
    out.append("".join(field))
    return out


def wifi_snapshot() -> dict:
    enabled = call(["nmcli", "-t", "-f", "WIFI", "radio"]) == "enabled"
    devices = [fields(line) for line in call(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status"]).splitlines()]
    wifi_row = next((d for d in devices if len(d) > 1 and d[1] == "wifi"), None)
    wifi_device = wifi_row[0] if wifi_row else None
    device_state = wifi_row[2] if wifi_row and len(wifi_row) > 2 else "unknown"
    active = wifi_row[3] if wifi_row and len(wifi_row) > 3 and device_state == "connected" else ""
    managed = None
    if wifi_device:
        details = call(["nmcli", "-t", "-f", "GENERAL.NM-MANAGED", "device", "show", wifi_device])
        value = fields(details.splitlines()[0]) if details else []
        managed = value[-1].lower() == "yes" if value else None
    networks = []
    if enabled and wifi_device and managed is not False:
        raw = call(["nmcli", "-t", "--escape", "yes", "-f", "IN-USE,SSID,BSSID,SIGNAL,SECURITY", "device", "wifi", "list"])
        log_event(f"module=wifi nmcli SSIDs={[fields(line)[1] if len(fields(line)) > 1 else '' for line in raw.splitlines()]!r}")
        unique_networks: dict[tuple[str, str, str], dict] = {}
        for line in raw.splitlines():
            row = fields(line)
            if len(row) >= 5:
                network = {"active": row[0] == "*", "ssid": row[1] or "(hidden network)", "bssid": row[2], "signal": row[3], "security": row[4]}
                if network["bssid"] and network["signal"].isdigit():
                    # Keep each distinct access point/security combination;
                    # collapse only duplicate records for the same BSSID.
                    key = (network["ssid"], network["security"], network["bssid"])
                    previous = unique_networks.get(key)
                    if (
                        previous is None
                        or (network["active"] and not previous["active"])
                        or (network["active"] == previous["active"] and int(network["signal"]) > int(previous["signal"]))
                    ):
                        unique_networks[key] = network
                else:
                    log_event(f"module=wifi rejected malformed nmcli network row={row!r}")
        networks = sorted(
            unique_networks.values(),
            key=lambda network: (not network["active"], -int(network["signal"]), network["ssid"].casefold()),
        )
        log_event(f"module=wifi parsed network objects={networks!r}")
    return {"enabled": enabled, "device": wifi_device, "device_state": device_state, "managed": managed, "active": active, "networks": networks}


def scan_wifi() -> tuple[dict, str]:
    """Request a fresh NM scan, then read the current NM access point list."""
    scan_error = ""
    try:
        call(["nmcli", "device", "wifi", "rescan"], timeout=12)
    except Exception as exc:
        scan_error = str(exc)
    try:
        state = wifi_snapshot()
    except Exception as exc:
        raise RuntimeError(scan_error + ("; " if scan_error else "") + str(exc)) from exc
    if not state["enabled"]:
        return state, "Wi-Fi is disabled; enable it to scan for networks."
    if not state["device"]:
        return state, "NetworkManager does not report a Wi-Fi device."
    if state["managed"] is False:
        return state, f"Wi-Fi device {state['device']} is unmanaged by NetworkManager."
    if state["device_state"] == "unavailable":
        return state, f"Wi-Fi device {state['device']} is unavailable; check hardware or rfkill status."
    if scan_error:
        return state, scan_error
    if not state["networks"]:
        return state, "No nearby networks found. Check Wi-Fi signal and scan again."
    return state, ""


def bluetooth_snapshot() -> dict:
    info = call(["bluetoothctl", "show"])
    powered = bool(re.search(r"^\s*Powered:\s*yes\s*$", info, re.M | re.I))
    scanning = bool(re.search(r"^\s*Discovering:\s*yes\s*$", info, re.M | re.I))
    devices = []
    for line in call(["bluetoothctl", "devices"]).splitlines():
        match = re.match(r"Device\s+([0-9A-F:]{17})\s+(.+)", line)
        if not match:
            continue
        address, name = match.groups()
        details = call(["bluetoothctl", "info", address])
        connected = bool(re.search(r"^\s*Connected:\s*yes\s*$", details, re.M | re.I))
        paired = bool(re.search(r"^\s*Paired:\s*yes\s*$", details, re.M | re.I))
        signal = re.search(r"^\s*RSSI:\s*(-?\d+)", details, re.M)
        devices.append({"address": address, "name": name, "connected": connected, "paired": paired, "signal": signal.group(1) if signal else None})
    return {"powered": powered, "scanning": scanning, "devices": devices}


def audio_snapshot() -> dict:
    sinks = json.loads(call(["pactl", "-f", "json", "list", "sinks"]))
    sources = json.loads(call(["pactl", "-f", "json", "list", "sources"]))
    sources = [source for source in sources if not source.get("name", "").endswith(".monitor")]
    default_sink = call(["pactl", "get-default-sink"])
    try:
        default_source = call(["pactl", "get-default-source"])
    except RuntimeError:
        default_source = ""
    defaults = {"sink": default_sink, "source": default_source}
    return {"sinks": sinks, "sources": sources, "defaults": defaults}


def parse_upower_device(output: str) -> dict[str, str]:
    values = {}
    for line in output.splitlines():
        match = re.match(r"^\s*([^:]+):\s*(.*?)\s*$", line)
        if match:
            values[re.sub(r"[\s-]+", "_", match.group(1).lower())] = match.group(2)
    return values


def battery_snapshot() -> dict:
    """Read battery and line power state from UPower, with a sysfs fallback."""
    try:
        paths = call(["upower", "-e"]).splitlines()
        devices = [(path, parse_upower_device(call(["upower", "-i", path]))) for path in paths]
        battery = next((
            data for path, data in devices
            if data.get("type", "").lower() == "battery" or "/battery" in path.lower()
        ), None)
        line_power = any(
            (data.get("type", "").lower().replace("-", "_") == "line_power" or "line_power" in path.lower() or "line-power" in path.lower())
            and data.get("online", "").lower() == "yes"
            for path, data in devices
        )
        if battery:
            state = battery.get("state", "unknown").replace("_", " ").replace("-", " ").lower()
            percent = battery.get("percentage", "—")
            health = battery.get("capacity")
            if not health:
                try:
                    full = float(battery["energy_full"].split()[0])
                    design = float(battery["energy_full_design"].split()[0])
                    health = f"{round(full / design * 100)}%" if design > 0 else None
                except (KeyError, ValueError, IndexError, ZeroDivisionError):
                    health = None
            time_left = battery.get("time_to_empty") if state == "discharging" else battery.get("time_to_full")
            return {
                "available": True,
                "percentage": percent,
                "state": state,
                "plugged": line_power or state in {"charging", "fully charged", "pending charge"},
                "time": time_left,
                "health": health,
                "energy_rate": battery.get("energy_rate"),
                "energy_full": battery.get("energy_full"),
                "energy_full_design": battery.get("energy_full_design"),
                "voltage": battery.get("voltage"),
                "model": battery.get("model"),
            }
    except (OSError, RuntimeError) as exc:
        log_event(f"module=battery UPower query failed: {exc!r}; trying sysfs")

    for supply in Path("/sys/class/power_supply").glob("*"):
        try:
            if (supply / "type").read_text().strip().lower() != "battery":
                continue
            read = lambda name: (supply / name).read_text().strip()
            percentage = read("capacity") + "%"
            state = read("status").lower()
            health = None
            for full_name, design_name in (("energy_full", "energy_full_design"), ("charge_full", "charge_full_design")):
                try:
                    health = f"{round(int(read(full_name)) / int(read(design_name)) * 100)}%"
                    break
                except (OSError, ValueError, ZeroDivisionError):
                    continue
            return {"available": True, "percentage": percentage, "state": state, "plugged": state in {"charging", "full"}, "time": None, "health": health}
        except OSError:
            continue
    return {"available": False}


def pair_bluetooth(address: str) -> None:
    # Register a per-process BlueZ pairing agent so pairing is not dependent
    # on Blueman being open. KeyboardDisplay covers common passkey devices.
    call(["bluetoothctl", "--agent", "KeyboardDisplay", "--timeout", "25", "pair", address], 30)


def nm_connect(bssid: str, device: str, password: str | None = None) -> None:
    """Connect without putting a Wi-Fi secret in argv or the environment."""
    master, slave = pty.openpty()
    process = subprocess.Popen(
        ["nmcli", "--ask", "device", "wifi", "connect", bssid, "ifname", device],
        stdin=slave, stdout=slave, stderr=slave, close_fds=True, env=os.environ.copy(),
    )
    os.close(slave)
    output = bytearray()
    sent_password = False
    try:
        while process.poll() is None:
            readable, _, _ = select.select([master], [], [], 0.2)
            if not readable:
                continue
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            output.extend(chunk)
            if password is not None and not sent_password and re.search(rb"(?i)(password|psk)[^\r\n]*:", output[-512:]):
                os.write(master, password.encode("utf-8") + b"\n")
                sent_password = True
        code = process.wait(timeout=3)
    finally:
        os.close(master)
    if code:
        message = output.decode("utf-8", "replace").replace("\r", " ").strip()
        raise RuntimeError(message or f"NetworkManager connection failed ({code})")


def volume_percent(node: dict) -> int:
    volumes = node.get("volume", {}).values()
    values = [v.get("value_percent", "0%") for v in volumes if isinstance(v, dict)]
    return round(float(values[0].rstrip("%"))) if values else 0


class Panel:
    def __init__(self, mode: str):
        self.mode = mode
        log_event(f"module={mode} creating GTK window")
        self.busy = False
        self.error = ""
        self._updating_wifi_switch = False
        self._updating_bluetooth_switch = False
        self._updating_audio_controls = False
        self.audio_controls: dict[str, Gtk.Widget] = {}
        self.audio_device_ids: dict[str, list[str]] = {}
        self.audio_dragging: set[str] = set()
        self.audio_pending: dict[str, dict] = {}
        self.snapshot: dict = {}
        self.widgets: dict[str, Gtk.Widget] = {}
        self.window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.window.set_decorated(False)
        self.window.set_skip_taskbar_hint(True)
        self.window.set_name("settings-popup")
        self.window.connect("key-press-event", self.key_press)
        self.window.connect("realize", self.on_realize)
        self.window.connect("map-event", self.on_map)
        self.window.connect("destroy", self.on_destroy)
        GtkLayerShell.init_for_window(self.window)
        log_event(f"module={mode} GtkLayerShell.init_for_window succeeded")
        GtkLayerShell.set_layer(self.window, GtkLayerShell.Layer.TOP)
        GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.TOP, True)
        GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.RIGHT, True)
        GtkLayerShell.set_keyboard_mode(self.window, GtkLayerShell.KeyboardMode.ON_DEMAND)
        GtkLayerShell.set_exclusive_zone(self.window, 0)
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.TOP, 10)
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.RIGHT, 10)
        right_margin = 10
        display = Gdk.Display.get_default()
        if display and display.get_n_monitors():
            monitor = display.get_primary_monitor() or display.get_monitor(0)
            position = cursor_position(display)
            if position:
                px, py, source = position
                at_pointer = display.get_monitor_at_point(px, py)
                if at_pointer:
                    monitor = at_pointer
                    geometry = monitor.get_geometry()
                    # Waybar starts this process on the click. Align the
                    # popup's right edge with the pointer's monitor-local x.
                    right_gap = max(4, geometry.x + geometry.width - px - 8)
                    right_margin = right_gap
                    GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.RIGHT, right_gap)
                    log_event(f"module={mode} pointer=({px},{py}) source={source} monitor_geometry=({geometry.x},{geometry.y},{geometry.width},{geometry.height}) right_margin={right_gap}")
            else:
                log_event(f"module={mode} pointer position unavailable; using primary monitor and default right margin")
            GtkLayerShell.set_monitor(self.window, monitor)
            geometry = monitor.get_geometry()
            log_event(f"module={mode} selected GDK monitor geometry=({geometry.x},{geometry.y},{geometry.width},{geometry.height})")
        else:
            log_event(f"module={mode} no GDK monitor reported")
        log_event(f"module={mode} layer anchors=top,right exclusive_zone=0 top_margin=10 right_margin={right_margin}")
        provider = Gtk.CssProvider(); provider.load_from_data(CSS)
        if Gdk.Screen.get_default():
            Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        self.card.get_style_context().add_class("settings-card")
        self.window.add(self.card)
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        title = Gtk.Label(label={"wifi": "Wi-Fi", "bluetooth": "Bluetooth", "audio": "Audio", "battery": "Battery"}.get(mode, mode), xalign=0)
        title.get_style_context().add_class("settings-title")
        header.pack_start(title, True, True, 0)
        if mode in {"wifi", "bluetooth"}:
            toggle = Gtk.Switch()
            toggle.set_valign(Gtk.Align.CENTER)
            toggle.set_tooltip_text(f"Turn {mode.capitalize()} on or off")
            toggle.connect(
                "notify::active",
                self.wifi_switch_changed if mode == "wifi" else self.bluetooth_switch_changed,
            )
            if mode == "wifi":
                self.wifi_switch = toggle
            else:
                self.bluetooth_switch = toggle
            header.pack_end(toggle, False, False, 0)
        self.spinner = Gtk.Spinner()
        self.spinner.set_no_show_all(True)
        if mode == "wifi":
            self.spinner.set_no_show_all(False)
            header.pack_end(self.spinner, False, False, 0)
        self.status = Gtk.Label(label="Loading…", xalign=1); self.status.get_style_context().add_class("settings-muted")
        header.pack_end(self.status, False, False, 0); self.card.pack_start(header, False, False, 0)
        self.scroll = Gtk.ScrolledWindow(); self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_min_content_height(120); self.scroll.set_max_content_height(360); self.scroll.set_propagate_natural_height(True)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6); self.scroll.add(self.body)
        self.card.pack_start(self.scroll, False, False, 0)
        self.error_label = Gtk.Label(xalign=0, wrap=True); self.error_label.get_style_context().add_class("settings-error")
        self.card.pack_start(self.error_label, False, False, 0)
        self.rebuild()
        log_event(f"module={mode} GTK window and controls created")

    def on_realize(self, window):
        log_event(f"module={self.mode} window realized allocation={window.get_allocation().width}x{window.get_allocation().height}")

    def on_map(self, window, _event):
        allocation = window.get_allocation()
        log_event(f"module={self.mode} window mapped allocation={allocation.width}x{allocation.height} click_to_map_ms={startup_elapsed_ms()}")
        return False

    def on_destroy(self, _window):
        log_event(f"module={self.mode} popup window destroyed")

    def key_press(self, _window, event):
        if event.keyval == Gdk.KEY_Escape:
            Gtk.main_quit(); return True
        return False

    def act(self, label: str, fn, refresh=True):
        if self.busy: return
        self.busy = True; self.error = ""; self.status.set_text(label + "…")
        log_event(f"module={self.mode} operation started: {label}")
        def worker():
            try:
                fn(); error = ""
                log_event(f"module={self.mode} operation succeeded: {label}")
            except Exception as exc:
                error = str(exc)
                log_event(f"module={self.mode} operation failed: {label}: {exc!r}")
            GLib.idle_add(self.finished, error, refresh)
        threading.Thread(target=worker, daemon=True).start()

    def finished(self, error: str, refresh: bool):
        self.busy = False; self.error = error
        if error: self.status.set_text("Error")
        else: self.status.set_text("Updated")
        self.error_label.set_text(error)
        if refresh: self.load()
        return GLib.SOURCE_REMOVE

    def load(self):
        if self.busy:
            return
        focused = self.window.get_focus()
        if self.mode != "audio" and isinstance(focused, Gtk.Scale) and focused.has_focus():
            return
        self.status.set_text("Loading…")
        getter = {"wifi": wifi_snapshot, "bluetooth": bluetooth_snapshot, "audio": audio_snapshot, "battery": battery_snapshot}[self.mode]
        def worker():
            try: state = getter(); error = ""
            except Exception as exc:
                state, error = {}, str(exc)
                log_event(f"module={self.mode} state refresh failed: {exc!r}")
            else:
                if self.mode == "wifi":
                    summary = f"enabled={state['enabled']} networks={len(state['networks'])} connected={bool(state['active'])}"
                elif self.mode == "bluetooth":
                    summary = f"powered={state['powered']} devices={len(state['devices'])} scanning={state['scanning']}"
                elif self.mode == "battery":
                    summary = f"available={state.get('available')} percentage={state.get('percentage')} state={state.get('state')}"
                else:
                    summary = f"sinks={len(state['sinks'])} sources={len(state['sources'])}"
                log_event(f"module={self.mode} state refresh succeeded: {summary}")
            GLib.idle_add(self.loaded, state, error)
        threading.Thread(target=worker, daemon=True).start()

    def loaded(self, state: dict, error: str):
        self.log_main_thread("loaded")
        self.snapshot = state; self.error = error
        if self.mode == "wifi":
            self.spinner.stop()
            self._updating_wifi_switch = True
            self.wifi_switch.set_active(bool(state.get("enabled", False)))
            self._updating_wifi_switch = False
        elif self.mode == "bluetooth":
            self._updating_bluetooth_switch = True
            self.bluetooth_switch.set_active(bool(state.get("powered", False)))
            self._updating_bluetooth_switch = False
        self.status.set_text("Unavailable" if error else "")
        self.status.set_visible(bool(error))
        self.error_label.set_text(error)
        if self.mode == "audio" and self.audio_controls and self.update_audio_controls(state):
            pass
        else:
            self.rebuild()
        if self.mode == "wifi":
            log_event(
                f"module=wifi UI refreshed: network_rows={len(state.get('networks', []))} "
                f"gtk_rows={len(self.body.get_children())} visible_children={sum(child.get_visible() for child in self.body.get_children())} "
                f"scroll_child_is_body={self.body.get_parent() is not None} "
                f"scroll_height={self.scroll.get_allocated_height()} body_height={self.body.get_allocated_height()} error={error!r}"
            )
        return GLib.SOURCE_REMOVE

    def clear(self):
        for child in self.body.get_children(): self.body.remove(child)
        self.widgets.clear()
        if self.mode == "audio":
            self.audio_controls.clear()
            self.audio_device_ids.clear()

    def log_main_thread(self, callback: str):
        is_main = GLib.MainContext.default().is_owner()
        if not is_main:
            log_event(f"module={self.mode} ERROR GTK callback {callback} is not on the owning main context")
        else:
            log_event(f"module={self.mode} GTK callback {callback} on main context")

    def row(self, parent, label: str, control: Gtk.Widget):
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        text = Gtk.Label(label=label, xalign=0); text.get_style_context().add_class("settings-label")
        line.pack_start(text, True, True, 0); line.pack_end(control, False, False, 0)
        parent.pack_start(line, False, False, 0)

    def button(self, label, action):
        b = Gtk.Button(label=label); b.connect("clicked", lambda *_: self.act(label, action)); return b

    def rebuild(self):
        self.clear()
        s = self.snapshot
        if self.mode == "wifi":
            enabled = s.get("enabled", False)
            scan = Gtk.Button(label="Refresh")
            scan.connect("clicked", lambda *_: self.start_wifi_scan())
            self.body.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
            section = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            heading = Gtk.Label(label="Available Networks", xalign=0)
            heading.get_style_context().add_class("settings-label")
            section.pack_start(heading, True, True, 0)
            section.pack_end(scan, False, False, 0)
            self.body.pack_start(section, False, False, 0)
            self.body.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
            if s.get("active"):
                log_event(f"module=wifi active connection={s['active']!r}")
            if not enabled:
                self.row(self.body, "", Gtk.Label(label="Wi-Fi is disabled", xalign=0))
            elif not s.get("device"):
                self.row(self.body, "", Gtk.Label(label="No Wi-Fi device detected", xalign=0))
            elif s.get("managed") is False:
                self.row(self.body, "", Gtk.Label(label=f"{s['device']} is unmanaged", xalign=0))
            for net in s.get("networks", []):
                strength = (net["signal"] or "?") + "%"
                name = net["ssid"]
                control = Gtk.Button(label="Disconnect" if net["active"] else "Connect")
                control.connect("clicked", self.network_action, net)
                suffix = "  ✓ connected" if net["active"] else ""
                security = net["security"] if net["security"] and net["security"] != "--" else "open"
                self.row(self.body, f"{name}  ·  {strength}  ·  {security}{suffix}", control)
            if enabled and s.get("device") and s.get("managed") is not False and not s.get("networks") and not self.busy and not self.error:
                self.row(self.body, "", Gtk.Label(label="No nearby networks found", xalign=0))
        elif self.mode == "bluetooth":
            scanning = s.get("scanning", False)
            self.body.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
            section = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            heading = Gtk.Label(label="Nearby Devices", xalign=0)
            heading.get_style_context().add_class("settings-label")
            section.pack_start(heading, True, True, 0)
            section.pack_end(self.button("Stop scan" if scanning else "Scan", lambda: call(["bluetoothctl", "scan", "off" if scanning else "on"])), False, False, 0)
            self.body.pack_start(section, False, False, 0)
            self.body.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 0)
            for dev in s.get("devices", []):
                action = "Disconnect" if dev["connected"] else ("Connect" if dev["paired"] else "Pair")
                operation = (lambda d=dev: pair_bluetooth(d["address"])) if action == "Pair" else (lambda d=dev, a=action: call(["bluetoothctl", a.lower(), d["address"]]))
                b = self.button(action, operation)
                suffix = " · connected" if dev["connected"] else (" · paired" if dev["paired"] else "")
                if dev.get("signal"): suffix += " · " + dev["signal"] + " dBm"
                self.row(self.body, dev["name"] + suffix, b)
        elif self.mode == "audio":
            self.audio_group("Output", "sink", s.get("sinks", []))
            self.audio_group("Microphone", "source", s.get("sources", []))
        elif self.mode == "battery":
            if not s.get("available"):
                self.row(self.body, "", Gtk.Label(label="Battery information unavailable", xalign=0))
            else:
                percentage = Gtk.Label(label=s.get("percentage", "—"), xalign=0)
                percentage.get_style_context().add_class("settings-value")
                self.body.pack_start(percentage, False, False, 0)
                state = s.get("state", "unknown")
                plugged = s.get("plugged", False)
                state_label = state.replace("fully charged", "Full").capitalize()
                if plugged:
                    state_label = "Plugged in · " + state_label
                self.row(self.body, "Status", Gtk.Label(label=state_label, xalign=1))
                if s.get("time"):
                    self.row(self.body, "Time remaining", Gtk.Label(label=s["time"], xalign=1))
                if s.get("health"):
                    self.row(self.body, "Battery health", Gtk.Label(label=s["health"], xalign=1))
                if s.get("energy_rate"):
                    self.row(self.body, "Power", Gtk.Label(label=s["energy_rate"], xalign=1))
                if s.get("energy_full") and s.get("energy_full_design"):
                    self.row(self.body, "Full / design capacity", Gtk.Label(label=f"{s['energy_full']} / {s['energy_full_design']}", xalign=1))
                if s.get("voltage"):
                    self.row(self.body, "Voltage", Gtk.Label(label=s["voltage"], xalign=1))
                if s.get("model"):
                    self.row(self.body, "Battery", Gtk.Label(label=s["model"], xalign=1))
        self.error_label.set_text(self.error)
        self.error_label.set_visible(bool(self.error))
        # Rebuilds happen after the window's initial show_all(), so explicitly
        # reveal rows created during asynchronous refreshes.
        self.body.show_all()

    def wifi_switch_changed(self, switch: Gtk.Switch, _property) -> None:
        if self._updating_wifi_switch:
            return
        if self.busy:
            self._updating_wifi_switch = True
            switch.set_active(bool(self.snapshot.get("enabled", False)))
            self._updating_wifi_switch = False
            return
        enabled = switch.get_active()
        self.act(
            "Turning Wi-Fi on" if enabled else "Turning Wi-Fi off",
            lambda: call(["nmcli", "radio", "wifi", "on" if enabled else "off"]),
            refresh=True,
        )

    def bluetooth_switch_changed(self, switch: Gtk.Switch, _property) -> None:
        if self._updating_bluetooth_switch:
            return
        if self.busy:
            self._updating_bluetooth_switch = True
            switch.set_active(bool(self.snapshot.get("powered", False)))
            self._updating_bluetooth_switch = False
            return
        enabled = switch.get_active()
        self.act(
            "Turning Bluetooth on" if enabled else "Turning Bluetooth off",
            lambda: call(["bluetoothctl", "power", "on" if enabled else "off"]),
            refresh=True,
        )

    def network_action(self, _button, net):
        device = self.snapshot.get("device")
        if net["active"] and device:
            self.act("Disconnecting", lambda: call(["nmcli", "device", "disconnect", device])); return
        if net["security"]:
            dialog = Gtk.Dialog(title="Connect to " + net["ssid"], transient_for=self.window, modal=True)
            dialog.add_button("Cancel", Gtk.ResponseType.CANCEL); dialog.add_button("Connect", Gtk.ResponseType.OK)
            entry = Gtk.Entry(); entry.set_visibility(False); entry.set_placeholder_text("Wi-Fi password")
            dialog.get_content_area().pack_start(entry, True, True, 8); dialog.show_all()
            response = dialog.run(); password = entry.get_text(); dialog.destroy()
            if response != Gtk.ResponseType.OK: return
            self.act("Connecting", lambda: nm_connect(net["bssid"], device or "", password), refresh=True)
        else:
            self.act("Connecting", lambda: nm_connect(net["bssid"], device or ""), refresh=True)

    def start_wifi_scan(self):
        if self.busy:
            return
        self.busy = True
        self.error = ""
        self.status.set_text("Scanning…")
        self.spinner.start()
        self.error_label.set_text("")
        self.error_label.set_visible(False)
        log_event("module=wifi scan started: nmcli device wifi rescan")

        def worker():
            try:
                state, error = scan_wifi()
            except Exception as exc:
                state, error = {}, str(exc)
                log_event(f"module=wifi scan/refresh failed: {exc!r}")
            else:
                log_event(
                    f"module=wifi scan finished: enabled={state['enabled']} "
                    f"device={state['device']!r} state={state['device_state']!r} "
                    f"managed={state['managed']} connected={state['active']!r} "
                    f"networks={len(state['networks'])} error={error!r}"
                )
            GLib.idle_add(self.finish_wifi_scan, state, error)

        threading.Thread(target=worker, daemon=True).start()

    def finish_wifi_scan(self, state: dict, error: str):
        self.log_main_thread("finish_wifi_scan")
        self.busy = False
        self.snapshot = state
        self.error = error
        self.spinner.stop()
        self.status.set_text("Scan failed" if error else "")
        self.status.set_visible(bool(error))
        self.error_label.set_text(error)
        self.rebuild()
        log_event(
            f"module=wifi scan UI refreshed: network_rows={len(state.get('networks', []))} "
            f"gtk_rows={len(self.body.get_children())} visible_children={sum(child.get_visible() for child in self.body.get_children())} "
            f"scroll_child_is_body={self.body.get_parent() is not None} "
            f"scroll_height={self.scroll.get_allocated_height()} body_height={self.body.get_allocated_height()} error={error!r}"
        )
        return GLib.SOURCE_REMOVE

    def audio_group(self, heading: str, kind: str, nodes: list[dict]):
        if not nodes: return
        default = self.snapshot.get("defaults", {}).get(kind, "")
        combo = Gtk.ComboBoxText()
        for node in nodes: combo.append(node["name"], node.get("description", node["name"]))
        combo.set_active_id(default)
        self.audio_controls[f"{kind}_combo"] = combo
        self.audio_device_ids[kind] = [node["name"] for node in nodes]
        combo_handler = combo.connect("changed", lambda widget, k=kind: self.audio_device_changed(widget, k))
        self.audio_controls[f"{kind}_combo_handler"] = combo_handler
        self.row(self.body, heading + " device", combo)
        node = next((item for item in nodes if item["name"] == default), nodes[0])
        is_source = kind == "source"
        mute = bool(node.get("mute", False))
        mute_switch = Gtk.Switch()
        mute_switch.set_active(mute)
        mute_handler = mute_switch.connect("notify::active", lambda switch, _prop, k=kind: self.audio_mute_changed(switch, k))
        self.audio_controls[f"{kind}_mute"] = mute_switch
        self.audio_controls[f"{kind}_mute_handler"] = mute_handler
        self.row(self.body, "Microphone mute" if is_source else "Output mute", mute_switch)
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 150, 1)
        scale.set_value(volume_percent(node)); scale.set_draw_value(True); scale.set_value_pos(Gtk.PositionType.RIGHT)
        scale.set_digits(0)
        scale.set_tooltip_text("Drag or scroll to adjust level")
        scale.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
        scale.connect("scroll-event", self.audio_scale_scrolled)
        self.audio_controls[f"{kind}_scale"] = scale
        self.audio_controls[f"{kind}_node"] = node["name"]
        scale.connect("button-press-event", lambda *_args, k=kind: self.audio_dragging.add(k) or False)
        scale.connect("button-release-event", lambda *_args, k=kind: self.audio_dragging.discard(k) or False)
        pending = self.audio_pending.setdefault(kind, {"timer": 0, "target": None, "inflight": False})
        def queue_volume(widget, k=kind):
            if self._updating_audio_controls:
                return
            pending["node"] = self.snapshot.get("defaults", {}).get(k, node["name"])
            pending["target"] = round(widget.get_value())
            if pending["timer"]:
                GLib.source_remove(pending["timer"])
            pending["timer"] = GLib.timeout_add(80, self.send_audio_volume, k)
        scale.connect("value-changed", queue_volume)
        level_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        level_label = Gtk.Label(label="Mic level" if is_source else "Level", xalign=0)
        level_label.get_style_context().add_class("settings-label")
        level_line.pack_start(level_label, False, False, 0)
        scale.set_hexpand(True)
        scale.set_size_request(180, -1)
        level_line.pack_start(scale, True, True, 0)
        self.body.pack_start(level_line, False, True, 0)

    def audio_scale_scrolled(self, scale: Gtk.Scale, event: Gdk.EventScroll) -> bool:
        if event.direction == Gdk.ScrollDirection.UP:
            change = 3
        elif event.direction == Gdk.ScrollDirection.DOWN:
            change = -3
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            _success, _dx, dy = event.get_scroll_deltas()
            change = round(-dy * 3)
        else:
            return False
        if change:
            scale.set_value(max(scale.get_lower(), min(scale.get_upper(), scale.get_value() + change)))
        return True

    def audio_device_changed(self, widget: Gtk.ComboBoxText, kind: str) -> None:
        if self._updating_audio_controls or not widget.get_active_id():
            return
        name = widget.get_active_id()
        self.act("Changing audio device", lambda: call(["pactl", "set-default-" + kind, name]), refresh=True)

    def audio_mute_changed(self, switch: Gtk.Switch, kind: str) -> None:
        if self._updating_audio_controls:
            return
        if self.busy:
            active_node = next(
                (node for node in self.snapshot.get("sinks" if kind == "sink" else "sources", [])
                 if node["name"] == self.snapshot.get("defaults", {}).get(kind)),
                {},
            )
            self._updating_audio_controls = True
            switch.set_active(bool(active_node.get("mute", False)))
            self._updating_audio_controls = False
            return
        active_key = self.snapshot.get("defaults", {}).get(kind, "")
        command_kind = "source" if kind == "source" else "sink"
        muted = switch.get_active()
        self.act(
            "Updating mute",
            lambda: call(["pactl", f"set-{command_kind}-mute", active_key, "1" if muted else "0"]),
            refresh=True,
        )

    def send_audio_volume(self, kind: str) -> bool:
        pending = self.audio_pending[kind]
        pending["timer"] = 0
        if pending["inflight"] or pending["target"] is None:
            return GLib.SOURCE_REMOVE
        pending["inflight"] = True
        value = pending["target"]
        name = pending.get("node") or self.snapshot.get("defaults", {}).get(kind, "")

        def worker():
            try:
                call(["pactl", f"set-{kind}-volume", name, f"{value}%"])
                error = ""
            except Exception as exc:
                error = str(exc)
            GLib.idle_add(self.audio_volume_finished, kind, value, error)

        threading.Thread(target=worker, daemon=True).start()
        return GLib.SOURCE_REMOVE

    def audio_volume_finished(self, kind: str, sent_value: int, error: str) -> bool:
        pending = self.audio_pending[kind]
        pending["inflight"] = False
        if error:
            self.error = error
            self.error_label.set_text(error)
            self.error_label.set_visible(True)
        elif pending["target"] != sent_value and not pending["timer"]:
            pending["timer"] = GLib.timeout_add(0, self.send_audio_volume, kind)
        self.load()
        return GLib.SOURCE_REMOVE

    def update_audio_controls(self, state: dict) -> bool:
        for kind, nodes_key in (("sink", "sinks"), ("source", "sources")):
            nodes = state.get(nodes_key, [])
            if [node["name"] for node in nodes] != self.audio_device_ids.get(kind, []):
                return False
        self._updating_audio_controls = True
        try:
            for kind, nodes_key in (("sink", "sinks"), ("source", "sources")):
                nodes = state.get(nodes_key, [])
                default = state.get("defaults", {}).get(kind, "")
                combo = self.audio_controls.get(f"{kind}_combo")
                if combo:
                    combo.handler_block(self.audio_controls[f"{kind}_combo_handler"])
                    combo.set_active_id(default)
                    combo.handler_unblock(self.audio_controls[f"{kind}_combo_handler"])
                node = next((item for item in nodes if item["name"] == default), nodes[0] if nodes else None)
                if node:
                    mute = self.audio_controls.get(f"{kind}_mute")
                    mute_handler = self.audio_controls.get(f"{kind}_mute_handler")
                    if mute and mute_handler:
                        mute.handler_block(mute_handler)
                        mute.set_active(bool(node.get("mute", False)))
                        mute.handler_unblock(mute_handler)
                    scale = self.audio_controls.get(f"{kind}_scale")
                    pending = self.audio_pending.get(kind, {})
                    if scale and kind not in self.audio_dragging and not pending.get("inflight") and not pending.get("timer"):
                        scale.set_value(volume_percent(node))
                    self.audio_controls[f"{kind}_node"] = node["name"]
            self.snapshot = state
        finally:
            self._updating_audio_controls = False
        return True

    def run(self):
        self.window.show_all()
        self.window.present()
        log_event(f"module={self.mode} present requested; entering GTK main loop")
        if self.mode == "wifi":
            self.start_wifi_scan()
        else:
            self.load()
        GLib.timeout_add_seconds(4, self.poll)
        Gtk.main()
        log_event(f"module={self.mode} GTK main loop exited")

    def poll(self):
        self.load()
        return GLib.SOURCE_CONTINUE


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {"wifi", "bluetooth", "audio", "battery"}:
        raise SystemExit("Usage: system-settings-popup.py {wifi|bluetooth|audio|battery}")
    mode = sys.argv[1]
    log_event(
        f"click entry module={mode} command={' '.join(sys.argv)} "
        f"GDK_BACKEND={os.environ.get('GDK_BACKEND')!r} "
        f"WAYLAND_DISPLAY={os.environ.get('WAYLAND_DISPLAY')!r} "
        f"XDG_RUNTIME_DIR={os.environ.get('XDG_RUNTIME_DIR')!r} "
        f"DBUS_SESSION_BUS_ADDRESS={os.environ.get('DBUS_SESSION_BUS_ADDRESS')!r} "
        f"HYPRLAND_INSTANCE_SIGNATURE={os.environ.get('HYPRLAND_INSTANCE_SIGNATURE')!r} "
        f"startup_ms={startup_elapsed_ms()}"
    )
    initialized, _remaining = Gtk.init_check([])
    log_event(f"module={mode} GTK init_check={initialized}")
    if not initialized:
        log_event(f"module={mode} startup failed: GTK could not connect to the Wayland display")
        raise RuntimeError("GTK could not connect to the Wayland display")
    try:
        Panel(mode).run()
    except BaseException as exc:
        log_event(f"module={mode} fatal startup/runtime error: {exc!r}\n{traceback.format_exc()}")
        raise


if __name__ == "__main__":
    main()

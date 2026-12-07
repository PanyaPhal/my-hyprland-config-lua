#!/usr/bin/python3
"""Small Hyprland monitor scale popup for Waybar."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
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


DIAGNOSTIC_LOG = Path("/tmp/waybar-system-settings-popup.log")
_DIAGNOSTIC_LOCK = threading.Lock()


def diagnostic(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} module=monitor-scale {message}\n"
    try:
        with _DIAGNOSTIC_LOCK:
            if DIAGNOSTIC_LOG.exists() and DIAGNOSTIC_LOG.stat().st_size > 512 * 1024:
                DIAGNOSTIC_LOG.write_text("", encoding="utf-8")
            with DIAGNOSTIC_LOG.open("a", encoding="utf-8") as stream:
                stream.write(line)
                stream.flush()
    except OSError as exc:
        print(f"monitor popup diagnostic log failed: {exc}", file=sys.stderr, flush=True)
    print(line.rstrip(), file=sys.stderr, flush=True)


def startup_elapsed_ms() -> float | None:
    try:
        origin = int(os.environ["WAYBAR_POPUP_REQUEST_NS"])
        return round((time.monotonic_ns() - origin) / 1_000_000, 1)
    except (KeyError, ValueError):
        return None


CONFIG = Path.home() / ".config/hypr/hyprland.lua"
SCALE_BACKUP = CONFIG.with_name("hyprland.lua.monitor-scale.bak")
MAKO_CONFIG = Path.home() / ".config/mako/config"
SCALE_VALUES = (0.8, 1.0, 1.25, 1.5)
BEGIN_MARKER = "-- BEGIN WAYBAR MANAGED MONITOR SCALES"
END_MARKER = "-- END WAYBAR MANAGED MONITOR SCALES"
JSON_MARKER = "-- monitor-scale-json: "

CSS = b"""
window#monitor-scale-overlay {
  background-color: transparent;
  border: none;
  box-shadow: none;
  outline-style: none;
}
.monitor-scale-card {
  padding: 10px 20px;
  border: 2px solid rgba(255, 255, 255, 0.8);
  border-radius: 14px;
  background-color: #101010;
  box-shadow: 0 0 2px #101010;
  outline-style: none;
}
.monitor-scale-title {
  color: #ffffff;
  font-family: "JetBrains Mono Nerd Font", "Symbols Nerd Font", sans-serif;
  font-size: 12px;
  font-weight: bold;
}
.monitor-scale-secondary {
  color: #a6a6a6;
  font-size: 11px;
}
.monitor-scale-value {
  color: #ffffff;
  font-family: "JetBrains Mono Nerd Font", "Symbols Nerd Font", sans-serif;
  font-size: 12px;
  font-weight: bold;
  min-width: 54px;
}
button.monitor-scale-button:not(.active),
button.monitor-scale-button:not(.active):hover,
button.monitor-scale-button:not(.active):active,
button.monitor-scale-button:not(.active):focus,
button.monitor-scale-button:not(.active):disabled,
button.monitor-scale-button:not(.active):backdrop,
button.monitor-scale-button:not(.active):hover:active,
button.monitor-scale-button:not(.active):focus:hover {
  min-height: 24px;
  padding: 1px 6px;
  border: 1px solid #626262;
  border-radius: 6px;
  color: #ffffff;
  font-family: "JetBrains Mono Nerd Font", "Symbols Nerd Font", sans-serif;
  font-size: 12px;
  font-weight: bold;
  background-color: #101010;
  background-image: none;
  box-shadow: none;
  text-shadow: none;
  outline-style: none;
}
button.monitor-scale-button.active,
button.monitor-scale-button.active:hover,
button.monitor-scale-button.active:active,
button.monitor-scale-button.active:focus,
button.monitor-scale-button.active:disabled,
button.monitor-scale-button.active:backdrop,
button.monitor-scale-button.active:hover:active,
button.monitor-scale-button.active:focus:hover {
  min-height: 24px;
  padding: 1px 6px;
  border-color: #ffffff;
  color: #000000;
  font-family: "JetBrains Mono Nerd Font", "Symbols Nerd Font", sans-serif;
  font-size: 12px;
  font-weight: bold;
  background-color: #ffffff;
  background-image: none;
  box-shadow: none;
  text-shadow: none;
  outline-style: none;
}
combobox.monitor-scale-picker,
combobox.monitor-scale-picker button {
  color: #aaaaaa;
  background-color: #101010;
  box-shadow: none;
}
.monitor-scale-error {
  color: #b8b8b8;
  font-size: 10px;
}
"""


def hyprctl(*args: str) -> str:
    result = subprocess.run(
        ["hyprctl", *args], text=True, capture_output=True, check=False, timeout=8
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "Hyprland command failed"
        raise RuntimeError(detail)
    return result.stdout.strip()


def directional_values(value: str, default: int) -> tuple[int, int, int, int]:
    """Parse Mako's CSS-style 1-4 value margins as top/right/bottom/left."""
    try:
        values = [int(part.strip()) for part in value.split(",")]
    except ValueError:
        return (default, default, default, default)
    if len(values) == 1:
        top = right = bottom = left = values[0]
    elif len(values) == 2:
        top = bottom = values[0]
        right = left = values[1]
    elif len(values) == 3:
        top, horizontal, bottom = values
        right = left = horizontal
    elif len(values) == 4:
        top, right, bottom, left = values
    else:
        return (default, default, default, default)
    return top, right, bottom, left


def notification_layer_margins() -> tuple[int, int]:
    """Return the visible top/right gaps used by Mako's top-right notifications."""
    # Mako defaults to margin=10 and outer-margin=0. Its per-notification
    # margin sits inside the layer surface, so add it to the outer layer margin.
    outer = (0, 0, 0, 0)
    notification = (10, 10, 10, 10)
    if MAKO_CONFIG.is_file():
        try:
            for line in MAKO_CONFIG.read_text(encoding="utf-8").splitlines():
                line = line.split("#", 1)[0].strip()
                if not line or line.startswith("[") or "=" not in line:
                    continue
                key, value = (part.strip() for part in line.split("=", 1))
                if key == "outer-margin":
                    outer = directional_values(value, 0)
                elif key == "margin":
                    notification = directional_values(value, 10)
        except OSError:
            pass
    return outer[0] + notification[0], outer[1] + notification[1]


def list_monitors() -> list[dict]:
    monitors = json.loads(hyprctl("monitors", "-j"))
    if not isinstance(monitors, list) or not monitors:
        raise RuntimeError("Hyprland did not report an active monitor")
    return monitors


def monitor_record(monitor: dict, scale: float | None = None) -> dict:
    name = monitor.get("name")
    width, height = monitor.get("width"), monitor.get("height")
    refresh = monitor.get("refreshRate")
    if not name or not width or not height or not refresh:
        raise RuntimeError("Could not read the monitor's active mode")

    current_format = str(monitor.get("currentFormat", ""))
    bitdepth = 10 if re.search(r"10(?:10)?", current_format) else 8
    record = {
        "output": name,
        "mode": f"{int(width)}x{int(height)}@{float(refresh):.5f}",
        "position": f"{int(monitor.get('x', 0))}x{int(monitor.get('y', 0))}",
        "scale": float(monitor.get("scale", 1.0) if scale is None else scale),
        "transform": int(monitor.get("transform", 0)),
        "bitdepth": bitdepth,
        "cm": str(monitor.get("colorManagementPreset", "srgb")),
        "sdr_eotf": str(monitor.get("sdrEotf", "default")),
        "vrr": 1 if monitor.get("vrr", False) else 0,
        "sdrbrightness": float(monitor.get("sdrBrightness", 1.0)),
        "sdrsaturation": float(monitor.get("sdrSaturation", 1.0)),
        "sdr_min_luminance": float(monitor.get("sdrMinLuminance", 0.2)),
        "sdr_max_luminance": int(monitor.get("sdrMaxLuminance", 80)),
    }
    mirror = monitor.get("mirrorOf")
    if mirror and mirror != "none":
        record["mirror"] = mirror
    return record


def lua_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def lua_number(value: int | float) -> str:
    if isinstance(value, int):
        return str(value)
    return format(value, ".8g")


def rule_source(record: dict) -> str:
    fields = (
        "output", "mode", "position", "scale", "transform", "mirror", "bitdepth",
        "cm", "sdr_eotf", "vrr", "sdrbrightness", "sdrsaturation",
        "sdr_min_luminance", "sdr_max_luminance",
    )
    lines = ["hl.monitor({"]
    for key in fields:
        if key not in record:
            continue
        value = record[key]
        value_source = lua_string(value) if isinstance(value, str) else lua_number(value)
        lines.append(f"    {key} = {value_source},")
    lines.append("})")
    return "\n".join(lines)


def managed_records(text: str) -> tuple[str, str, list[dict], str]:
    if text.count(BEGIN_MARKER) != 1 or text.count(END_MARKER) != 1:
        raise RuntimeError("Managed monitor section is missing or duplicated")
    before, rest = text.split(BEGIN_MARKER, 1)
    body, after = rest.split(END_MARKER, 1)
    records = []
    for line in body.splitlines():
        if line.startswith(JSON_MARKER):
            records.append(json.loads(line[len(JSON_MARKER):]))
    return before, body, records, after


def updated_config_text(record: dict) -> str:
    text = CONFIG.read_text(encoding="utf-8")
    before, _body, records, after = managed_records(text)
    by_output = {item["output"]: item for item in records}
    by_output[record["output"]] = record
    entries = []
    for output in sorted(by_output):
        item = by_output[output]
        metadata = json.dumps(item, ensure_ascii=False, sort_keys=True)
        entries.extend((f"{JSON_MARKER}{metadata}", rule_source(item)))
    body = "\n\n" + "\n\n".join(entries) + "\n" if entries else "\n"
    return before + BEGIN_MARKER + body + END_MARKER + after


def atomic_write_config(text: str) -> None:
    if not SCALE_BACKUP.exists():
        shutil.copy2(CONFIG, SCALE_BACKUP)
    mode = CONFIG.stat().st_mode & 0o777
    fd, temp_name = tempfile.mkstemp(prefix=".hyprland.lua.", dir=CONFIG.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, CONFIG)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def same_preserved_state(before: dict, after: dict, target_scale: float) -> bool:
    if after.get("name") != before.get("name"):
        return False
    for key in ("width", "height", "x", "y", "transform"):
        if after.get(key) != before.get(key):
            return False
    if not math.isclose(
        float(after.get("refreshRate", 0)), float(before.get("refreshRate", 0)), abs_tol=0.01
    ):
        return False
    return math.isclose(float(after.get("scale", 0)), target_scale, abs_tol=0.005)


def current_output(monitors: list[dict], name: str) -> dict:
    for monitor in monitors:
        if monitor.get("name") == name:
            return monitor
    raise RuntimeError(f"Monitor {name} is no longer active")


def apply_rule(record: dict) -> None:
    hyprctl("eval", rule_source(record))


def change_scale(monitor: dict, target_scale: float) -> None:
    if target_scale not in SCALE_VALUES:
        raise RuntimeError("Unsupported scale value")
    old_record = monitor_record(monitor)
    next_record = monitor_record(monitor, target_scale)
    apply_rule(next_record)

    try:
        after = current_output(list_monitors(), monitor["name"])
        if not same_preserved_state(monitor, after, target_scale):
            raise RuntimeError("Hyprland changed another monitor setting; the old scale was restored")

        previous_text = CONFIG.read_text(encoding="utf-8")
        new_text = updated_config_text(next_record)
        atomic_write_config(new_text)
        try:
            hyprctl("reload")
            refreshed = current_output(list_monitors(), monitor["name"])
            if not same_preserved_state(monitor, refreshed, target_scale):
                raise RuntimeError("Monitor state changed during config reload")
        except Exception:
            atomic_write_config(previous_text)
            try:
                hyprctl("reload")
                apply_rule(old_record)
            except Exception:
                pass
            raise
    except Exception:
        try:
            apply_rule(old_record)
        except Exception:
            pass
        raise


class ScalePopup:
    def __init__(self) -> None:
        self.monitors: list[dict] = []
        self.selected: dict | None = None
        self.error: str | None = None

        self.window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.window.set_decorated(False)
        self.window.set_skip_taskbar_hint(True)
        self.window.set_skip_pager_hint(True)
        self.window.set_app_paintable(True)
        self.window.set_name("monitor-scale-overlay")
        diagnostic("creating GTK window")
        self.window.connect("key-press-event", self.on_key_press)
        self.window.connect("delete-event", self.on_delete)
        self.window.connect("realize", self.on_realize)
        self.window.connect("map-event", self.on_map)
        self.window.connect("destroy", lambda *_args: diagnostic("popup window destroyed"))

        GtkLayerShell.init_for_window(self.window)
        diagnostic("GtkLayerShell.init_for_window succeeded")
        GtkLayerShell.set_layer(self.window, GtkLayerShell.Layer.TOP)
        GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.TOP, True)
        GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.RIGHT, True)
        GtkLayerShell.set_keyboard_mode(self.window, GtkLayerShell.KeyboardMode.ON_DEMAND)
        # A zero exclusive zone asks the compositor to place this surface below
        # Waybar's reserved area. Match Mako's visible outer gap on top/right.
        GtkLayerShell.set_exclusive_zone(self.window, 0)
        top_margin, right_margin = notification_layer_margins()
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.TOP, top_margin)
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.RIGHT, right_margin)
        diagnostic(f"layer anchors=top,right exclusive_zone=0 top_margin={top_margin} right_margin={right_margin}")
        if self.selected:
            self.set_layer_monitor(self.selected)

        self.root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.card.get_style_context().add_class("monitor-scale-card")
        self.card.set_halign(Gtk.Align.END)
        self.card.set_valign(Gtk.Align.START)
        self.root.pack_start(self.card, False, False, 0)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.set_halign(Gtk.Align.FILL)
        self.card.pack_start(header, False, False, 0)

        title = Gtk.Label(label="Monitor Scaling", xalign=0)
        title.get_style_context().add_class("monitor-scale-title")
        header.pack_start(title, True, True, 0)

        self.current_label = Gtk.Label(xalign=1)
        self.current_label.get_style_context().add_class("monitor-scale-value")
        header.pack_end(self.current_label, False, False, 0)

        self.picker: Gtk.ComboBoxText | None = Gtk.ComboBoxText()
        self.picker.get_style_context().add_class("monitor-scale-picker")
        self.picker.set_no_show_all(True)
        self.picker_changed_handler: int | None = None
        self.card.pack_start(self.picker, False, False, 0)

        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        controls.set_halign(Gtk.Align.CENTER)
        self.card.pack_start(controls, False, False, 0)
        self.scale_buttons: dict[float, Gtk.Button] = {}
        for scale in SCALE_VALUES:
            button = Gtk.Button(label=f"{round(scale * 100)}%")
            button.get_style_context().add_class("monitor-scale-button")
            button.connect("clicked", self.on_scale_clicked, scale)
            controls.pack_start(button, False, False, 0)
            self.scale_buttons[scale] = button

        self.error_label = Gtk.Label(xalign=0, wrap=True)
        self.error_label.get_style_context().add_class("monitor-scale-error")
        self.card.pack_start(self.error_label, False, False, 0)

        style = Gtk.CssProvider()
        style.load_from_data(CSS)
        screen = Gdk.Screen.get_default()
        if screen:
            Gtk.StyleContext.add_provider_for_screen(
                screen, style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        self.window.add(self.root)
        self.update_labels()
        diagnostic("GTK window and controls created")

    @staticmethod
    def on_realize(window: Gtk.Window) -> None:
        allocation = window.get_allocation()
        diagnostic(f"window realized allocation={allocation.width}x{allocation.height}")

    @staticmethod
    def on_map(window: Gtk.Window, _event: Gdk.Event) -> bool:
        allocation = window.get_allocation()
        diagnostic(f"window mapped allocation={allocation.width}x{allocation.height} click_to_map_ms={startup_elapsed_ms()}")
        return False

    def set_layer_monitor(self, hypr_monitor: dict | None) -> None:
        display = Gdk.Display.get_default()
        if not display or not hypr_monitor:
            return
        gdk_count = display.get_n_monitors()
        if gdk_count <= 0:
            return

        # GDK's Wayland monitor objects do not expose Hyprland connector names.
        # The common single-monitor case is unambiguous, so use that object
        # directly. For multiple monitors, compare the metadata both APIs do
        # expose, then fall back to GDK's primary monitor if it is inconclusive.
        if gdk_count == 1:
            GtkLayerShell.set_monitor(self.window, display.get_monitor(0))
            return

        def normalized(value: object) -> str:
            return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())

        def metadata_match(gdk_value: object, hypr_value: object) -> bool:
            left, right = normalized(gdk_value), normalized(hypr_value)
            return bool(left and right and (left == right or left in right or right in left))

        target_make = hypr_monitor.get("make", "")
        target_model = hypr_monitor.get("model", "")
        target_x, target_y = hypr_monitor.get("x"), hypr_monitor.get("y")
        target_width, target_height = hypr_monitor.get("width"), hypr_monitor.get("height")
        try:
            target_scale = float(hypr_monitor.get("scale", 1.0))
        except (TypeError, ValueError):
            target_scale = 1.0

        candidates: list[tuple[int, object]] = []
        for index in range(gdk_count):
            gdk_monitor = display.get_monitor(index)
            score = 0
            manufacturer = gdk_monitor.get_manufacturer()
            model = gdk_monitor.get_model()
            if metadata_match(manufacturer, target_make):
                score += 4
            if metadata_match(model, target_model):
                score += 6

            geometry = gdk_monitor.get_geometry()
            if target_x is not None and target_y is not None and (geometry.x, geometry.y) == (target_x, target_y):
                score += 3
            if target_width and target_height:
                possible_sizes = {
                    (int(target_width), int(target_height)),
                    (round(int(target_width) / target_scale), round(int(target_height) / target_scale)),
                }
                if (geometry.width, geometry.height) in possible_sizes:
                    score += 3
            candidates.append((score, gdk_monitor))

        best_score, best_monitor = max(candidates, key=lambda item: item[0])
        if best_score:
            GtkLayerShell.set_monitor(self.window, best_monitor)
            return
        GtkLayerShell.set_monitor(
            self.window, display.get_primary_monitor() or display.get_monitor(0)
        )

    def update_labels(self) -> None:
        if self.selected:
            percent = round(float(self.selected.get("scale", 1.0)) * 100)
            self.current_label.set_text(f"{percent}%")
            scale = float(self.selected.get("scale", 1.0))
            for value, button in self.scale_buttons.items():
                button.set_sensitive(True)
                if math.isclose(value, scale, abs_tol=0.001):
                    button.get_style_context().add_class("active")
                else:
                    button.get_style_context().remove_class("active")
        else:
            self.current_label.set_text("—")
            for button in self.scale_buttons.values():
                button.set_sensitive(False)
        self.error_label.set_text(self.error or "")
        self.error_label.set_visible(bool(self.error))

    def load_monitor_state(self) -> None:
        try:
            monitors = list_monitors()
            selected = next((m for m in monitors if m.get("focused")), monitors[0])
            error = None
        except Exception as exc:
            monitors, selected, error = [], None, str(exc)
        GLib.idle_add(self.on_monitor_state_loaded, monitors, selected, error)

    def on_monitor_state_loaded(
        self, monitors: list[dict], selected: dict | None, error: str | None
    ) -> bool:
        self.monitors = monitors
        self.selected = selected
        self.error = error
        if self.selected:
            self.set_layer_monitor(self.selected)
        if self.picker:
            self.picker.remove_all()
            if len(self.monitors) > 1:
                for monitor in self.monitors:
                    self.picker.append(monitor["name"], monitor["name"])
                self.picker.set_active_id(self.selected["name"] if self.selected else None)
                if self.picker_changed_handler is None:
                    self.picker_changed_handler = self.picker.connect(
                        "changed", self.on_monitor_changed
                    )
                self.picker.set_no_show_all(False)
                self.picker.show_all()
            else:
                self.picker.hide()
        self.update_labels()
        return GLib.SOURCE_REMOVE

    def on_scale_clicked(self, _button: Gtk.Button, target: float) -> None:
        if not self.selected:
            return
        try:
            change_scale(self.selected, target)
            self.selected = current_output(list_monitors(), self.selected["name"])
            self.monitors = list_monitors()
            self.error = None
        except Exception as error:
            self.error = str(error)
            try:
                self.selected = current_output(list_monitors(), self.selected["name"])
            except Exception:
                pass
        self.update_labels()

    def on_monitor_changed(self, picker: Gtk.ComboBoxText) -> None:
        name = picker.get_active_id()
        self.selected = next((m for m in self.monitors if m.get("name") == name), None)
        self.error = None
        if self.selected:
            try:
                self.selected = current_output(list_monitors(), name)
                self.set_layer_monitor(self.selected)
            except Exception as error:
                self.error = str(error)
        self.update_labels()

    def on_key_press(self, _window: Gtk.Window, event: Gdk.EventKey) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            self.window.destroy()
            Gtk.main_quit()
            return True
        return False

    @staticmethod
    def on_delete(*_args) -> bool:
        Gtk.main_quit()
        return False

    def run(self) -> None:
        self.window.show_all()
        if self.picker:
            self.picker.hide()
        if self.error:
            self.update_labels()
        self.window.present()
        self.window.grab_focus()
        diagnostic("present requested; entering GTK main loop")
        threading.Thread(target=self.load_monitor_state, daemon=True).start()
        Gtk.main()
        diagnostic("GTK main loop exited")


def main() -> None:
    diagnostic(
        f"click entry command={' '.join(sys.argv)} "
        f"GDK_BACKEND={os.environ.get('GDK_BACKEND')!r} "
        f"WAYLAND_DISPLAY={os.environ.get('WAYLAND_DISPLAY')!r} "
        f"XDG_RUNTIME_DIR={os.environ.get('XDG_RUNTIME_DIR')!r} "
        f"DBUS_SESSION_BUS_ADDRESS={os.environ.get('DBUS_SESSION_BUS_ADDRESS')!r} "
        f"HYPRLAND_INSTANCE_SIGNATURE={os.environ.get('HYPRLAND_INSTANCE_SIGNATURE')!r} "
        f"startup_ms={startup_elapsed_ms()}"
    )
    initialized, _remaining = Gtk.init_check([])
    diagnostic(f"GTK init_check={initialized}")
    if not initialized:
        diagnostic("startup failed: GTK could not connect to the Wayland display")
        raise RuntimeError("GTK could not connect to the Wayland display")
    try:
        popup = ScalePopup()
        popup.run()
    except BaseException as exc:
        diagnostic(f"fatal startup/runtime error: {exc!r}\n{traceback.format_exc()}")
        raise


if __name__ == "__main__":
    main()

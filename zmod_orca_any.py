# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Z-Mod Printer Agent"
# description = "LAN printing and filament mapping for Flashforge printers with Z-Mod"
# author = "ghzserg"
# version = "0.0.0"
# ///
"""Printer Agent для Z-Mod, без собственного интерфейса и сторонних библиотек."""
import concurrent.futures
from contextlib import closing, contextmanager
import copy
import hashlib
import http.client
import json
import math
import os
import posixpath
import queue
import re
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile

import orca

sys.dont_write_bytecode = True
pa = orca.printer_agent
AGENT_ID = "zmod"
NAME = "Z-Mod (Moonraker)"
VERSION = "0.0.0"
OK, FAILED = 0, -1
# Обычные AMS-треи Orca: биты 0–15; старшие биты используются другими типами AMS.
MAX_AMS_SLOTS = 16
CHUNK = 256 * 1024
PRINT_START_TIMEOUT = 14400  # Как в orca_ff, ожидание только в отдельном потоке.
CHAMBER_MAX_TEMP = 65  # Штатный предел активного нагрева Creator 5 Pro.
MODEL_IDS = {
    "Flashforge Adventurer 5M": "Flashforge-Adventurer-5M",
    "Flashforge Adventurer 5M Pro": "Flashforge-Adventurer-5M-Pro",
    "Flashforge AD5X": "Flashforge-AD5X",
    "Flashforge Creator 5": "Flashforge-Creator-5",
    "Flashforge Creator 5 Pro": "Flashforge-Creator-5-Pro",
}
# OrcaSlicer #18146: новые идентификаторы в ветке 2.6.0-dev с 04.12.2026.
MODEL_IDS_26 = {
    "Flashforge Adventurer 5M": "flashforge-flashforge-adventurer-5m",
    "Flashforge Adventurer 5M Pro": "flashforge-flashforge-adventurer-5m-pro",
    "Flashforge AD5X": "flashforge-flashforge-ad5x",
    "Flashforge Creator 5": "flashforge-flashforge-creator-5",
    "Flashforge Creator 5 Pro": "flashforge-flashforge-creator-5-pro",
}

# Auto PA поддерживается только Creator 5 / Pro, независимо от версии Orca.
AUTO_PA_MODELS = {ids[name] for ids in (MODEL_IDS, MODEL_IDS_26)
                  for name in ("Flashforge Creator 5", "Flashforge Creator 5 Pro")}
AD5X_MODELS = {ids["Flashforge AD5X"] for ids in (MODEL_IDS, MODEL_IDS_26)}


def printer_model_id(model, version=""):
    match = re.match(r"^(\d+)\.(\d+)", version)
    ids = MODEL_IDS_26 if match and tuple(map(int, match.groups())) >= (2, 6) else MODEL_IDS
    for name in MODEL_IDS:
        if model in (name, MODEL_IDS[name], MODEL_IDS_26[name]):
            return ids[name]
    return ""


def installed_model_id(model, version):
    # Версия приложения не определяет версию установленных профилей.
    name = next((name for name in MODEL_IDS
                 if model in (name, MODEL_IDS[name], MODEL_IDS_26[name])), None)
    if name is None:
        return ""
    try:
        printers = orca.host.preset_bundle().printers
        for index in range(printers.size()):
            preset = printers.preset(index)
            if not preset.is_system or str(preset.config_value("printer_model") or "").strip('"') != name:
                continue
            directory = os.path.dirname(preset.file)
            vendor = os.path.dirname(directory)
            if (not os.path.isabs(directory) or os.path.basename(directory) != "machine"
                    or os.path.basename(vendor) != "Flashforge"):
                continue
            try:
                with open(os.path.join(directory, name + ".json"), encoding="utf-8") as stream:
                    profile = json.load(stream)
                if (profile.get("type") == "machine_model" and profile.get("name") == name
                        and profile.get("model_id") in (MODEL_IDS[name], MODEL_IDS_26[name])):
                    return profile["model_id"]
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            # В сборках с бинарными профилями JSON может отсутствовать.
            # OPC v2 хранит строки с 64-битной длиной: имя, имя модели, ID.
            # Версия профилей не определяет формат ID.
            try:
                with open(os.path.join(os.path.dirname(vendor), "Flashforge.opc"), "rb") as stream:
                    data = stream.read()
                if data[:8] == b"ZCRO\x02\x00\x00\x00":
                    encoded = name.encode("utf-8")
                    field = len(encoded).to_bytes(8, "little") + encoded
                    for model_id in (MODEL_IDS[name], MODEL_IDS_26[name]):
                        encoded_id = model_id.encode("utf-8")
                        if field + field + len(encoded_id).to_bytes(8, "little") + encoded_id in data:
                            return model_id
            except OSError:
                pass
            break
    except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
        print("[zmod] model profile lookup:", type(exc).__name__)
    # Если API/файлы недоступны, не подменяем явный ID модели.
    if model in (MODEL_IDS[name], MODEL_IDS_26[name]):
        return model
    return MODEL_IDS[name]


def probe_endpoint(value, port=""):
    parsed = urllib.parse.urlsplit(value if "://" in value else "http://" + value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
            or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("Unsupported Moonraker host")
    port = int(port) if port else parsed.port or 7125
    if not 1 <= port <= 65535:
        raise ValueError("Invalid Moonraker port")
    return parsed.hostname, port, parsed.scheme == "https"


def endpoint_address(host, port=None, secure=False):
    # IPv6 в адресе Orca должен оставаться в квадратных скобках.
    address = f"[{host}]" if ":" in host else host
    if port is not None:
        address += f":{port}"
    return "https://" + address if secure else address


def has_zmod_macros(names):
    names = set(names)
    return ("gcode_macro ZFLASH" in names and
            bool({"gcode_macro _ZSDCARD_PRINT_FILE", "gcode_macro _PRINT_FILE"} & names))


def slot_color(value):
    color = str(value or "").lstrip("#").upper()
    return color + "FF" if re.fullmatch(r"[0-9A-F]{6}", color) else "FFFFFFFF"


def read_slots(status):
    """Физические слоты Z-Mod нумеруются с 1, независимо от текущего mapping."""
    color = status.get("zmod_color")
    if color is None:
        if "AFC" in status:
            raise ValueError("AFC is present without zmod_color")
        return {}
    count = int(color.get("color_limit") or 0)
    if not 1 <= count <= MAX_AMS_SLOTS:
        raise ValueError(f"Z-Mod reports {count} slots; Orca AMS mapping supports up to {MAX_AMS_SLOTS} in this agent")
    result = {}
    for item in color.get("slots", []):
        slot = int(item["ID"])
        if not 1 <= slot <= count or slot in result:
            raise ValueError("Invalid Z-Mod slot layout")
        lane = status.get(f"AFC_stepper lane{slot}", status.get(f"AFC_lane lane{slot}", {}))
        material = str(lane.get("material") or item.get("Material") or "").strip().upper()
        loaded = item.get("hasFilament") is True
        if lane:
            loaded = loaded and lane.get("prep") is True and lane.get("load") is True
        result[slot] = {
            "loaded": loaded and material not in ("", "?"),
            "material": material,
            "color": slot_color(lane.get("color") or item.get("HEX")),
            "spool": lane.get("spool_id"),
        }
    if set(result) != set(range(1, count + 1)):
        raise ValueError("Incomplete Z-Mod slot status")
    return result


def native_filament_color(color, palette):
    # Creator хранит индекс палитры; выбираем ближайший цвет по ΔE76, как zmod_afc.
    if color in palette:
        return color

    def lab(hex_color):
        rgb = [int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        r, g, b = [((v + 0.055) / 1.055) ** 2.4 if v > 0.04045 else v / 12.92 for v in rgb]
        xyz = [(r * 0.4124564 + g * 0.3575761 + b * 0.1804375) / 0.95047,
               r * 0.2126729 + g * 0.7151522 + b * 0.0721750,
               (r * 0.0193339 + g * 0.1191920 + b * 0.9503041) / 1.08883]
        x, y, z = [v ** (1 / 3) if v > 0.008856 else 7.787 * v + 16 / 116 for v in xyz]
        return 116 * y - 16, 500 * (x - y), 200 * (y - z)

    target = lab(color)
    return min(palette, key=lambda value: sum((a - b) ** 2 for a, b in zip(target, lab(value))))


def ams_payload(slots):
    units, exists = [], 0
    count = max(slots, default=0)
    for first in range(1, count + 1, 4):
        trays = []
        for slot in range(first, min(first + 4, count + 1)):
            data = slots[slot]
            tray = {"id": str(slot - first), "tag_uid": "0000000000000000"}
            if data["loaded"]:
                exists |= 1 << (slot - 1)
                tray.update(tray_type=data["material"], tray_color=data["color"],
                            tray_info_idx="ZMOD_" + data["material"])
            else:
                tray.update(tray_type="", tray_color="00000000", tray_info_idx="",
                            tray_slot_placeholder="1")
            trays.append(tray)
        units.append({"id": str(len(units)), "info": "0002", "tray": trays})
    return {"ams": units, "ams_exist_bits": format((1 << len(units)) - 1, "X"),
            "tray_exist_bits": format(exists, "X")}


def tools_parameter(mapping, used, slots):
    """Сохраняем индексы T, пропуски не сдвигают последующие инструменты."""
    if not used or min(used) < 0 or max(used) >= 32:
        raise ValueError("Cannot determine the used filaments")
    if not slots:
        if used != {0}:
            raise ValueError("Multiple filaments on a single-tool printer")
        return None
    values = json.loads(mapping or "[]")
    if not isinstance(values, list):
        raise ValueError("Invalid filament mapping")
    tools = [""] * (max(used) + 1)
    for tool in used:
        tray = values[tool] if tool < len(values) else None
        if type(tray) is not int or tray < 0:
            raise ValueError(f"T{tool} is not mapped")
        slot = tray + 1
        if not slots.get(slot, {}).get("loaded"):
            raise ValueError(f"T{tool}: slot {slot} is unavailable")
        tools[tool] = str(slot)
    return ",".join(tools)


def print_source(path, plate):
    """Проверяем выбранную пластину и реальные использованные филаменты."""
    archive = zipfile.is_zipfile(path)
    if archive:
        if plate < 1:
            raise ValueError("Invalid plate index")
        with zipfile.ZipFile(path) as job:
            with job.open(f"Metadata/plate_{plate}.gcode") as stream:
                used = used_filaments(stream)
    else:
        with open(path, "rb") as stream:
            used = used_filaments(stream)
    return archive, used


def used_filaments(stream):
    used = set()
    found = False
    for line in stream:
        match = re.match(rb"^;\s*filament used \[(?:g|mm)\]\s*=\s*(.+?)\s*$", line)
        if not match:
            continue
        weights = [float(value) for value in re.split(rb"[,;]", match[1])]
        if not weights or any(not math.isfinite(w) or w < 0 for w in weights):
            raise ValueError("Invalid filament usage")
        found = True
        used.update(i for i, weight in enumerate(weights) if weight > 0)
    if not found or not used:
        raise ValueError("Missing filament usage in the sliced G-code")
    return used


class Moonraker:
    def __init__(self, host, port, secure):
        self.host = host
        self.port = int(port or 7125) or 7125
        self.secure = secure
        self.metadata_name = ""
        self.metadata_state = ""
        self.metadata = {}
        self.metadata_retry = 0

    def web_url(self):
        # На обычном Z-Mod Moonraker работает на 7125, веб-интерфейс и /webcam — на 80.
        port = None if self.port == 7125 and not self.secure else self.port
        return ("https://" if self.secure else "http://") + endpoint_address(self.host, port)

    def print_metadata(self, filename, state=""):
        # При повторной печати того же файла он мог быть перезаписан.
        if filename != self.metadata_name or (state == "printing" and self.metadata_state == "complete"):
            self.metadata_name, self.metadata, self.metadata_retry = filename, {}, 0
        self.metadata_state = state
        if filename and not self.metadata and time.monotonic() >= self.metadata_retry:
            self.metadata_retry = time.monotonic() + 15
            try:
                self.metadata = self.request("GET", "/server/files/metadata?" +
                                             urllib.parse.urlencode({"filename": filename}), timeout=3)
                if not isinstance(self.metadata, dict):
                    self.metadata = {}
            except Exception:
                pass
        return self.metadata

    def connection(self, timeout=15):
        cls = http.client.HTTPSConnection if self.secure else http.client.HTTPConnection
        return cls(self.host, self.port, timeout=timeout)

    def request(self, method, path, data=None, timeout=15, connect_timeout=None):
        headers = {}
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()
        with closing(self.connection(timeout if connect_timeout is None else connect_timeout)) as conn:
            if connect_timeout is not None:
                conn.connect()
                conn.sock.settimeout(timeout)
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        if response.status >= 300:
            raise RuntimeError(f"Moonraker HTTP {response.status}: {path.split('?')[0]}")
        payload = json.loads(raw)
        if "error" in payload or "result" not in payload:
            raise RuntimeError("Invalid Moonraker response")
        return payload["result"]

    def status(self):
        names = self.request("GET", "/printer/objects/list")["objects"]
        if not ({"gcode_macro _ZSDCARD_PRINT_FILE", "gcode_macro _PRINT_FILE"} & set(names)):
            raise ValueError("Z-Mod print macros not found")
        wanted = {"print_stats", "virtual_sdcard", "toolhead", "extruder",
                  "heater_bed", "zmod_color", "AFC", "gcode_move", "display_status",
                  "fan", "fan_generic fanM106", "led chamber_led", "idle_timeout",
                  "heater_generic chamber_heater", "gcode_macro _T_HEATER"}
        wanted.update(name for name in names if re.fullmatch(r"extruder[1-3]", name))
        objects = [name for name in names if name in wanted or
                   re.fullmatch(r"AFC_(?:stepper|lane) lane[1-9][0-9]*", name)]
        query = "&".join(urllib.parse.quote(name, safe="") for name in objects)
        status = self.request("GET", "/printer/objects/query?" + query)["status"]
        if "print_stats" not in status or ("zmod_color" in names and "zmod_color" not in status):
            raise ValueError("Incomplete printer status")
        return status

    def upload(self, path, filename, plate, progress, cancelled, directory=""):
        # Каталог должен быть относительным, без нормализации опасных компонентов.
        if (not isinstance(directory, str) or
                (directory and (any(c in '\\:"\u0023;*<>?|' or ord(c) < 32 or ord(c) == 127 for c in directory)
                                or any(part in ("", ".", "..") or part != part.strip(" ")
                                       for part in directory.split("/"))))):
            raise ValueError("Invalid upload directory")
        if (not filename or filename in (".", "..") or
                any(c in '/\\"' or ord(c) < 32 or ord(c) == 127 for c in filename)):
            raise ValueError("Invalid upload filename")
        expected = posixpath.join(directory, filename)
        boundary = uuid.uuid4().hex
        fields = {"root": "gcodes", "print": "false"}
        if directory:
            fields["path"] = directory
        if plate is not None:
            fields["plateindex"] = str(plate)
        prefix = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
                         for key, value in fields.items())
        prefix += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                   'Content-Type: application/octet-stream\r\n\r\n')
        head, tail = prefix.encode(), f"\r\n--{boundary}--\r\n".encode()
        with open(path, "rb") as stream, closing(self.connection(600)) as conn:
            size = os.fstat(stream.fileno()).st_size
            conn.putrequest("POST", "/server/files/upload")
            conn.putheader("Content-Type", "multipart/form-data; boundary=" + boundary)
            conn.putheader("Content-Length", str(len(head) + size + len(tail)))
            conn.endheaders()
            conn.send(head)
            sent = 0
            while chunk := stream.read(CHUNK):
                if cancelled.is_set():
                    raise RuntimeError("Upload cancelled")
                conn.send(chunk)
                sent += len(chunk)
                progress.put(min(100, sent * 100 // max(1, size)))
            conn.send(tail)
            response = conn.getresponse()
            raw = response.read()
        if response.status >= 300:
            raise RuntimeError(f"Upload failed: HTTP {response.status}")
        result = json.loads(raw)
        result = result.get("result", result)
        if "error" in result or result.get("print_started") or result.get("print_queued"):
            raise RuntimeError("Unexpected upload response")
        item = result.get("item", {})
        remote = item.get("path")
        if remote != expected or item.get("root") not in (None, "gcodes"):
            raise RuntimeError("Moonraker did not confirm the requested upload path")
        return remote


def status_payload(status, slots, model="", metadata=None, web_url=""):
    stats = status.get("print_stats", {})
    state = {"printing": "RUNNING", "paused": "PAUSE", "complete": "FINISH",
             "error": "FAILED", "cancelled": "FAILED"}.get(stats.get("state"), "IDLE")
    homed = status.get("toolhead", {}).get("homed_axes", "").lower()
    auto_pa = model in AUTO_PA_MODELS
    color = status.get("zmod_color", {})
    auto_refill = bool(slots) and (auto_pa or (model in AD5X_MODELS and bool(color.get("ifs"))))
    report = {"command": "push_status", "msg": 0, "support_mqtt_alive": True,
              "gcode_state": state, "mc_print_stage": {"RUNNING": 1, "PAUSE": 2, "FINISH": 3, "FAILED": 4}.get(state, 0),
              "mc_print_error_code": 0, "print_error": 0, "home_flag": 256 | (int(auto_pa) << 16) | (int(auto_refill) << 10) | sum(1 << i for i, a in enumerate("xyz") if a in homed),
              "sdcard": True, "support_send_to_sd": True, "support_bed_leveling": 1,
              "support_flow_calibration": auto_pa, "support_timelapse": False,
              "gcode_file": stats.get("filename", ""), "subtask_name": stats.get("filename", ""),
              "print_type": "local", "project_id": "0", "profile_id": "0", "subtask_id": "0",
              "ams": ams_payload(slots)}
    # AD5M/Pro и AD5X без IFS сохраняют ручную подачу; C5/Pro используют физические инструменты.
    report["support_external_spool"] = not (auto_pa or
        (model in AD5X_MODELS and bool(slots) and bool(color.get("ifs"))))
    report["support_filament_backup"] = auto_refill
    groups = {}
    if auto_refill:
        # Прошивка ищет аналог по родному типу/цвету, а не по цвету катушки AFC.
        for item in color.get("slots", []):
            slot = int(item["ID"])
            material, hex_color = item.get("Material"), item.get("HEX")
            if (not slots.get(slot, {}).get("loaded") or
                    not isinstance(material, str) or material in ("", "?") or
                    not isinstance(hex_color, str) or not re.fullmatch(r"[0-9A-Fa-f]{6}", hex_color)):
                continue
            key = (material, hex_color.upper())
            groups[key] = groups.get(key, 0) | (1 << (slot - 1))
    report["filam_bak"] = [mask for mask in groups.values() if mask & (mask - 1)]
    active_slot = status.get("zmod_color", {}).get("active_tool_id")
    if type(active_slot) is int:
        if active_slot + 1 in slots:
            report["ams"]["tray_now"] = str(active_slot)
        elif active_slot == -1:
            report["ams"]["tray_now"] = "255"
    if model:
        report["printer_type"] = model
    active = status.get("toolhead", {}).get("extruder", "extruder")
    for obj, prefix in ((active, "nozzle"), ("heater_bed", "bed")):
        heater = status.get(obj, {})
        if "temperature" in heater:
            report[prefix + "_temper"] = heater["temperature"]
        if "target" in heater:
            report[prefix + "_target_temper"] = heater["target"]
    chamber = status.get("heater_generic chamber_heater", {})
    has_chamber = model in AUTO_PA_MODELS and type(chamber.get("temperature")) in (int, float)
    can_heat = has_chamber and type(chamber.get("target")) in (int, float) and "gcode_macro _T_HEATER" in status
    report.update(support_chamber=has_chamber, support_chamber_temp_display=has_chamber,
                  support_chamber_temp_edit=can_heat)
    if has_chamber:
        report["chamber_temper"] = chamber["temperature"]
    if can_heat:
        report["ctt"] = chamber["target"]
        report["support_chamber_temp_edit_range"] = [0, CHAMBER_MAX_TEMP]
    progress = status.get("virtual_sdcard", {}).get("progress", 0)
    report["mc_percent"] = max(0, min(100, round(progress * 100)))
    metadata = metadata or {}
    info = stats.get("info") or {}
    report["layer_num"] = int(info.get("current_layer") or 0)
    layers = info.get("total_layer") or metadata.get("layer_count") or 0
    report["total_layer_num"] = int(layers) if isinstance(layers, (int, float)) and math.isfinite(layers) else 0
    duration = stats.get("print_duration") or 0
    estimated = metadata.get("estimated_time") or 0
    if not isinstance(estimated, (int, float)) or not math.isfinite(estimated):
        estimated = 0
    if state in ("RUNNING", "PAUSE"):
        if 0 < progress < 1 and duration > 0:
            remaining = duration * (1 - progress) / progress
        elif estimated > duration:
            remaining = estimated - duration
        else:
            remaining = -60
        report["mc_remaining_time"] = math.ceil(remaining / 60)
    else:
        report["mc_remaining_time"] = 0
    fan = status.get("fan_generic fanM106", status.get("fan", {}))
    if "speed" in fan:
        report["fan_gear"] = max(0, min(255, round(fan["speed"] * 255)))
    speed = status.get("gcode_move", {}).get("speed_factor")
    if speed is not None:
        report["spd_mag"] = round(speed * 100)
    led = status.get("led chamber_led", {}).get("color_data")
    if led and led[0]:
        report["lights_report"] = [{"node": "chamber_light",
                                    "mode": "on" if any(led[0]) else "off"}]
    report["thumbnail_url"] = ""
    if web_url and state in ("RUNNING", "PAUSE", "FINISH"):
        # relative_path в ответе Moonraker отсчитывается от каталога файла.
        thumbnails = metadata.get("thumbnails")
        thumbnails = thumbnails if isinstance(thumbnails, list) else []
        for thumb in sorted((item for item in thumbnails if isinstance(item, dict)),
                            key=lambda item: item.get("width") if isinstance(item.get("width"), (int, float)) else 0,
                            reverse=True):
            relative = thumb.get("relative_path")
            if not isinstance(relative, str) or relative.startswith("/") or "\\" in relative:
                continue
            path = posixpath.normpath(posixpath.join(posixpath.dirname(stats.get("filename", "")), relative))
            if path == ".." or path.startswith("../") or path.startswith("/"):
                continue
            report["thumbnail_url"] = web_url + "/server/files/gcodes/" + urllib.parse.quote(path)
            break
    return {"print": report, "t_utc": int(time.time() * 1000)}


def preset_value(key):
    preset = orca.host.preset_bundle().current_printer_preset()
    return str(preset.config_value(key) or "").strip('"')


def auto_preset_snapshot():
    # Копируем параметры, не сохраняем ссылку на изменяемый объект профиля.
    preset = orca.host.preset_bundle().current_printer_preset()
    if not preset.is_user():
        return None
    model, host, agent, port = (
        str(preset.config_value(option) or "").strip('"')
        for option in ("printer_model", "print_host", "printer_agent", "printhost_port")
    )
    if not printer_model_id(model) or not host or agent not in ("", "orca", "moonraker"):
        return None
    return preset.name, model, host, agent, port


def assign_verified_preset(snapshot, still_current):
    name, model, host, agent, port = snapshot
    client = Moonraker(*probe_endpoint(host, port))
    if not has_zmod_macros(client.request("GET", "/printer/objects/list", timeout=4)["objects"]):
        return False
    if not still_current() or auto_preset_snapshot() != snapshot:
        return False
    # Не выбираем профиль по имени: иначе можно переключить пользователя обратно на старый.
    tx = orca.host.preset.printer.begin_update()
    if tx.target_name != name or not still_current() or auto_preset_snapshot() != snapshot:
        return False
    tx.set("printer_agent", AGENT_ID)
    tx.commit()
    print("[zmod] assigned agent to preset:", name)
    return True


class ZModAgent(pa.PrinterAgentBase):
    def __init__(self):
        super().__init__()
        self.callbacks = {}
        self.lock = threading.RLock()
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix=AGENT_ID)
        self.operation_lock = threading.Lock()
        self.control_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="zmod-control")
        self.preset_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="zmod-preset")
        self.preset_generation = 0
        self.unloading = False
        self.client = None
        self.generation = 0
        self.stop = threading.Event()
        self.dev_id = self.selected = self.model = ""
        self.status = {}
        self.metadata = {}
        self.slots = {}
        self.connected = False
        self.refresh_future = None
        self.pending_starts = {}  # По устройствам, в том числе при переподключении.

    def on_load(self):
        self._schedule_preset()

    def on_lifecycle_event(self, event, ctx):
        if event == orca.LifecycleEvent.PresetSelected and ctx.msg == "printer":
            self._schedule_preset()

    def _schedule_preset(self):
        # Быстрая смена профилей отменяет ожидающие проверки, не затрагивая печать.
        self.preset_generation += 1
        generation = self.preset_generation
        if self.unloading:
            return
        try:
            if not hasattr(orca.host, "preset") or not hasattr(orca.host.preset.printer, "begin_update"):
                return
            snapshot = auto_preset_snapshot()
        except Exception as exc:
            print("[zmod] preset not ready:", type(exc).__name__)
            return
        if snapshot is None:
            return

        def work():
            def current():
                return not self.unloading and self.preset_generation == generation
            if not current():
                return
            try:
                assign_verified_preset(snapshot, current)
            except Exception as exc:
                print("[zmod] automatic agent selection:", type(exc).__name__)

        self.preset_pool.submit(work)

    def supports_upload_directories(self):
        return True

    def get_name(self):
        return AGENT_ID

    def get_agent_info(self):
        return pa.AgentInfo(AGENT_ID, NAME, VERSION, "Z-Mod LAN printing and filament mapping")

    def _emit(self, name, *args):
        callback = self.callbacks.get(name)
        if callback is not None:
            callback(*args)

    def _callback(self, name, fn):
        self.callbacks[name] = fn
        return OK

    def set_on_ssdp_msg_fn(self, fn): return self._callback("ssdp", fn)
    def set_on_local_connect_fn(self, fn): return self._callback("connect", fn)
    def set_on_local_message_fn(self, fn): return self._callback("local", fn)
    def set_on_printer_connected_fn(self, fn): return self._callback("printer", fn)
    def set_on_subscribe_failure_fn(self, fn): return self._callback("subscribe_failure", fn)
    def set_on_message_fn(self, fn): return self._callback("message", fn)
    def set_on_user_message_fn(self, fn): return self._callback("user_message", fn)
    def set_queue_on_main_fn(self, fn): return self._callback("queue_on_main", fn)
    def set_server_callback(self, fn): return self._callback("server_error", fn)

    def start_discovery(self, start, sending):
        if not start:
            return True
        value, port_value = preset_value("print_host"), preset_value("printhost_port")
        try:
            host, port, secure = probe_endpoint(value, port_value)
            parsed = urllib.parse.urlsplit(value if "://" in value else "http://" + value)
        except ValueError:
            return False
        version = orca.host.app_info()["version"]
        model = installed_model_id(preset_value("printer_model"), version)
        if not model:
            return False
        # GUI_App::select_machine использует порт из профиля либо из print_host.
        dev_id = endpoint_address(host, port if port_value or parsed.port is not None else None)
        address = endpoint_address(host, port, secure)
        print("[zmod] discovery:", dev_id, "address:", address, "model:", model, "Orca:", version)
        with self.lock:
            if self.client is None:
                self.dev_id, self.model = dev_id, model
            self.selected = dev_id
        self._announce(dev_id, address, model)
        return True

    def _announce(self, dev_id, host, model):
        self._emit("ssdp", json.dumps({"dev_name": "Z-Mod " + host,
                   "dev_id": dev_id, "dev_ip": host, "dev_type": model,
                   "connect_type": "lan", "bind_state": "free", "sec_link": "secure",
                   "dev_signal": "0", "ssdp_version": "v1"}))

    def get_user_selected_machine(self):
        return self.selected

    def set_user_selected_machine(self, dev_id):
        self.selected = dev_id or ""
        return OK

    def connect_printer(self, params):
        if not params.host:
            return FAILED
        # При восстановлении сохранённого соединения discovery мог ещё не вызываться.
        version = orca.host.app_info()["version"]
        model = installed_model_id(preset_value("printer_model"), version)
        try:
            host, port, secure = probe_endpoint(preset_value("print_host"), preset_value("printhost_port"))
        except ValueError:
            host, port, secure = "", 0, False
        if not model or (host, port, secure) != (
                params.host.lower(), int(params.port or port), bool(params.use_ssl)):
            print("[zmod] connect: selected preset does not match the printer endpoint")
            return FAILED
        print("[zmod] connect:", params.host, params.port, "TLS:", params.use_ssl,
              "model:", model, "dev_id:", params.dev_id or params.host)
        self.disconnect_printer()
        with self.lock:
            self.model = model
            self.client = Moonraker(host, port, secure)
            self.dev_id = params.dev_id or params.host
            self.stop = threading.Event()
            generation, client, stop = self.generation, self.client, self.stop
        try:
            threading.Thread(target=self._poll, args=(generation, client, stop),
                             name="zmod-status", daemon=True).start()
        except Exception:
            self.disconnect_printer()
            raise
        return OK

    def disconnect_printer(self):
        with self.lock:
            self.stop.set()
            self.generation += 1
            self.client = None
            self.connected = False
            self.status, self.slots, self.metadata = {}, {}, {}
            self.refresh_future = None
        return OK

    def on_unload(self):
        self.unloading = True
        self.preset_generation += 1
        self.preset_pool.shutdown(wait=False, cancel_futures=True)
        self.disconnect_printer()
        self.control_pool.shutdown(wait=False, cancel_futures=True)
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _publish(self, generation, status, metadata=None):
        slots = read_slots(status)
        with self.lock:
            if generation != self.generation:
                return False
            if status.get("print_stats", {}).get("filename") != self.status.get("print_stats", {}).get("filename"):
                self.metadata = {}
            self.status, self.slots = status, slots
            if metadata is not None:
                self.metadata = metadata
            if not self.connected:
                # Обновляем сохранённую запись Orca до уведомления о подключении.
                self.connected = True
                self._announce(self.dev_id, endpoint_address(self.client.host, self.client.port,
                                                               self.client.secure), self.model)
                self._emit("connect", 0, self.dev_id, "0")
                self._emit("printer", self.dev_id)
                print("[zmod] connected:", self.dev_id, "slots:", len(slots),
                      "loaded:", sum(slot["loaded"] for slot in slots.values()))
            self._emit("local", self.dev_id, json.dumps(status_payload(
                status, slots, self.model, self.metadata, self.client.web_url())))
        return True

    def _poll(self, generation, client, stop):
        while not stop.is_set():
            try:
                with self.lock:
                    if generation != self.generation:
                        return
                    dev_id = self.dev_id
                    pending = self.pending_starts.get(dev_id)
                status = client.status()
                if pending is not None:
                    self._confirm_print_start(dev_id, pending, status)
                stats = status.get("print_stats", {})
                filename = stats.get("filename", "") if stats.get("state") in ("printing", "paused", "complete") else ""
                if not self._publish(generation, status, client.print_metadata(filename, stats.get("state", ""))):
                    return
            except Exception as exc:
                with self.lock:
                    if generation != self.generation:
                        return
                    if self.connected:
                        self.connected = False
                        self.status, self.slots, self.metadata = {}, {}, {}
                        self._emit("connect", FAILED, self.dev_id, "0")
                print("[zmod] status:", exc)
            stop.wait(3)

    def get_camera_url(self):
        with self.lock:
            return self.client.web_url() + "/webcam/?action=stream" if self.connected and self.client else ""

    def get_camera_stream_mode(self):
        url = self.get_camera_url()
        if not url:
            return pa.CameraStreamMode.None_
        return pa.CameraStreamMode.HTTPS if url.startswith("https:") else pa.CameraStreamMode.HTTP

    def get_printer_web_url(self, dev_id):
        with self.lock:
            return self.client.web_url() if self.connected and self.client and dev_id == self.dev_id else ""

    def get_filament_sync_mode(self):
        return pa.FilamentSyncMode.Pull

    def fetch_filament_info(self, dev_id, sync_mode):
        with self.lock:
            generation, client = self.generation, self.client
        if client is None:
            return False
        try:
            status = self.pool.submit(client.status).result(timeout=40)
            print("[zmod] filament sync:", dev_id, "slots:", len(read_slots(status)))
            return self._publish(generation, status)
        except Exception as exc:
            print("[zmod] filament sync:", exc)
            return False

    def send_message(self, dev_id, json_str, qos, flag):
        message = json.loads(json_str)
        with self.lock:
            if not self.connected or dev_id != self.dev_id:
                return FAILED
            if message.get("pushing", {}).get("command") == "pushall":
                self._emit("local", self.dev_id, json.dumps(status_payload(
                    self.status, self.slots, self.model, self.metadata, self.client.web_url())))
                return OK
            if message.get("system", {}).get("command") == "get_access_code":
                self._emit("local", self.dev_id, json.dumps({"system": {"command": "get_access_code",
                           "access_code": "88888888"}}))
                return OK
            if message.get("info", {}).get("command") == "get_version":
                self._emit("local", self.dev_id, json.dumps({"info": {"command": "get_version",
                           "result": "success", "module": [{"name": "ota", "sw_ver": VERSION,
                           "product_name": "Z-Mod"}]}}))
                return OK
        command = message.get("print", {})
        action = command.get("command")
        if action in ("pause", "resume", "stop"):
            endpoint = {"pause": "pause", "resume": "resume", "stop": "cancel"}[action]
            return self._control(dev_id, endpoint=endpoint)
        if action == "ams_filament_setting":
            unit, slot, tray = (command.get(key) for key in ("ams_id", "slot_id", "tray_id"))
            material, color = command.get("tray_type"), command.get("tray_color")
            if (not all(type(value) is int for value in (unit, slot, tray)) or
                    not 0 <= unit < MAX_AMS_SLOTS // 4 or not 0 <= slot < 4 or tray != slot or
                    not isinstance(material, str) or not material.strip() or
                    not isinstance(color, str) or not re.fullmatch(r"[0-9A-Fa-f]{8}", color)):
                return FAILED
            # Один физический слот Z-Mod имеет один цвет.
            cols = command.get("cols", [])
            if not isinstance(cols, list) or any(
                    not isinstance(c, str) or not re.fullmatch(r"[0-9A-Fa-f]{8}", c) or
                    c[:6].upper() != color[:6].upper() for c in cols):
                return FAILED
            return self._control(dev_id, filament_settings=(unit * 4 + slot + 1,
                                 material.strip().upper(), color[:6].upper()))
        if action == "ams_change_filament":
            unit, slot, target = (command.get(key) for key in ("ams_id", "slot_id", "target"))
            if not all(type(value) is int for value in (unit, slot, target)):
                return FAILED
            if not 0 <= unit < MAX_AMS_SLOTS // 4:
                return FAILED
            if slot == target == 255:
                return self._control(dev_id, filament=("unload", unit, None))
            if 0 <= slot < 4 and target == unit * 4 + slot:
                return self._control(dev_id, filament=("load", unit, target + 1))
            return FAILED
        if action == "set_ctt":
            temp = command.get("ctt_val")
            if type(temp) is not int or not 0 <= temp <= CHAMBER_MAX_TEMP:
                return FAILED
            return self._control(dev_id, script=f"_T_HEATER TEMP={temp}", during_print=True)
        if action == "print_speed":
            speed = {"1": 50, "2": 100, "3": 124, "4": 166}.get(str(command.get("param")))
            if speed is not None:
                return self._control(dev_id, script=f"M220 S{speed}", during_print=True)
        if action == "gcode_line":
            # Только основной вентилятор; номера Bambu нельзя переносить на Z-Mod вслепую.
            match = re.fullmatch(r"M106 P1 S(\d{1,3})\s*", str(command.get("param", "")))
            if match and int(match[1]) <= 255:
                return self._control(dev_id, script=f"M106 S{int(match[1])}", during_print=True)
        system = message.get("system", {})
        if system.get("command") == "ledctrl" and system.get("led_node") == "chamber_light":
            mode = system.get("led_mode")
            if mode in ("on", "off"):
                return self._control(dev_id, script="LED_ON" if mode == "on" else "LED_OFF", during_print=True)
        return FAILED

    def _control(self, dev_id, script="", endpoint="", during_print=False, motion=False, axis="", filament=None,
                 filament_settings=None):
        with self.lock:
            client, generation, model = self.client, self.generation, self.model
            if self.unloading or not self.connected or client is None or dev_id != self.dev_id:
                return FAILED

        def work():
            with self.lock:
                if self.unloading or generation != self.generation or not self.connected:
                    return FAILED
            status = client.status()
            state = status["print_stats"].get("state")
            idle = state in ("standby", "complete", "cancelled")
            if endpoint:
                allowed = {"pause": ("printing",), "resume": ("paused",),
                           "cancel": ("printing", "paused")}
                if state not in allowed[endpoint]:
                    return FAILED
                path, data = "/printer/print/" + endpoint, None
            else:
                if not (idle or (motion and state == "paused") or
                        (during_print and state in ("printing", "paused"))):
                    return FAILED
                if idle and status.get("idle_timeout", {}).get("state") == "Printing":
                    return FAILED
                toolhead = status.get("toolhead", {})
                if axis in ("X", "Y", "Z") and set(toolhead.get("homed_axes", "")) != set("xyz"):
                    return FAILED
                if axis == "E" and not status.get(toolhead.get("extruder", ""), {}).get("can_extrude"):
                    return FAILED
                if script.startswith("M104 ") and not toolhead.get("extruder"):
                    return FAILED
                if script.startswith("_T_HEATER "):
                    chamber = status.get("heater_generic chamber_heater", {})
                    if (model not in AUTO_PA_MODELS or
                            "gcode_macro _T_HEATER" not in status or
                            type(chamber.get("temperature")) not in (int, float) or
                            type(chamber.get("target")) not in (int, float)):
                        return FAILED
                command_script = script
                if filament_settings is not None:
                    if not idle or model not in AUTO_PA_MODELS | AD5X_MODELS:
                        return FAILED
                    slot, material, color = filament_settings
                    available = read_slots(status)
                    native = status.get("zmod_color", {})
                    if slot not in available or available[slot]["spool"]:
                        # Катушка Spoolman — источник материала/цвета; не меняем её привязку.
                        return FAILED
                    types = native.get("valid_types", [])
                    if material in ("PLA SILK", "PLA-SILK") and material not in types:
                        material = "SILK"
                    if (not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]*", material) or material not in types or
                            material in native.get("hidden_types", [])):
                        return FAILED
                    if model in AUTO_PA_MODELS:
                        palette = native.get("palette", [])
                        if not palette or any(not isinstance(c, str) or
                                              not re.fullmatch(r"[0-9A-Fa-f]{6}", c) for c in palette):
                            return FAILED
                        color = native_filament_color(color, [c.upper() for c in palette])
                    command_script = (f"CHANGE_ZCOLOR SLOT={slot} TYPE={material} HEX={color}\n"
                                      "RESPOND TYPE=command MSG=action:prompt_end")
                if filament is not None:
                    # Смена инструмента/заправка только в простое: макросы могут перемещать голову.
                    if not idle or model not in AUTO_PA_MODELS | AD5X_MODELS:
                        return FAILED
                    action, unit, slot = filament
                    available = read_slots(status)
                    active = status.get("zmod_color", {}).get("active_tool_id")
                    if action == "unload":
                        # Orca передаёт 255 при выгрузке, а не выбранный слот.
                        if type(active) is not int or active + 1 not in available or active // 4 != unit:
                            return FAILED
                        slot = active + 1
                    if slot not in available:
                        return FAILED
                    if model in AUTO_PA_MODELS:
                        if not 1 <= slot <= 4:
                            return FAILED
                        tool = slot - 1
                        if action == "select":
                            command_script = f"_T_IN T={tool}"
                        elif action == "load":
                            command_script = f"_T_IN_ZCOLOR SLOT={slot} NAPR=1 HIDE=1"
                        else:
                            command_script = "_T_OUT"
                    else:
                        # AD5X: выбор ячейки не должен сам менять канал или тянуть пруток.
                        if action == "select":
                            return OK
                        if action == "load" and not available[slot]["loaded"]:
                            return FAILED
                        command_script = f"IN_ZCOLOR SLOT={slot} NAPR={int(action == 'unload')}"
                path, data = "/printer/gcode/script", {"script": command_script}
            with self.lock:
                if generation != self.generation or not self.connected:
                    return FAILED
            # Даже простая команда может ждать выполнения предыдущих макросов Klipper.
            result = client.request("POST", path, data, timeout=180)
            if result != "ok":
                return FAILED
            if filament_settings is not None:
                # Ответ ok сам по себе не подтверждает сохранение родной прошивкой.
                # Только читаем состояние, команду записи не повторяем.
                for attempt in range(4):
                    if attempt:
                        time.sleep(2)
                    with self.lock:
                        if self.unloading or generation != self.generation or not self.connected:
                            return FAILED
                    fresh = client.status().get("zmod_color", {})
                    if any(str(item.get("ID")) == str(slot) and item.get("Material") == material and
                           str(item.get("HEX", "")).upper() == color for item in fresh.get("slots", [])):
                        return OK
                return FAILED
            return OK

        if not self.operation_lock.acquire(blocking=False):
            return FAILED
        with self.lock:
            if dev_id in self.pending_starts or generation != self.generation:
                self.operation_lock.release()
                return FAILED
        # Не ждём HTTP в потоке Orca. Не накапливаем конфликтующие команды.
        # Отдельный исполнитель не задерживает чтение состояния и проверку связи.
        command = filament_settings if filament_settings is not None else filament if filament is not None else endpoint or script

        def finished(future):
            try:
                if future.result() != OK:
                    print("[zmod] control rejected:", command)
            except Exception as exc:
                print("[zmod] control:", command, exc)
            finally:
                self.operation_lock.release()

        try:
            future = self.control_pool.submit(work)
        except Exception as exc:
            self.operation_lock.release()
            print("[zmod] control submit:", command, exc)
            return FAILED
        future.add_done_callback(finished)
        return OK

    def command_ams_refresh_rfid(self, dev_id, ams_id, slot_id, sequence_id, lan_mode):
        # Кнопка A1–A4 с круговой стрелкой: обновление данных Z-Mod, без RFID и движения.
        if ams_id == -1:
            slot = slot_id + 1
        elif 0 <= ams_id < MAX_AMS_SLOTS // 4 and 0 <= slot_id < 4:
            slot = ams_id * 4 + slot_id + 1
        else:
            return FAILED
        with self.lock:
            client, generation = self.client, self.generation
            if (self.unloading or not self.connected or client is None or
                    dev_id != self.dev_id or slot not in self.slots):
                return FAILED
            if self.refresh_future is not None and not self.refresh_future.done():
                return OK

            def work():
                try:
                    status = client.status()
                    self._publish(generation, status)
                except Exception as exc:
                    print("[zmod] filament refresh:", exc)

            try:
                self.refresh_future = self.pool.submit(work)
            except Exception as exc:
                print("[zmod] filament refresh submit:", exc)
                return FAILED
        print("[zmod] refresh tray:", slot)
        return OK

    def command_ams_select_tray(self, dev_id, tray_id, sequence_id, lan_mode):
        print("[zmod] select tray:", dev_id, tray_id)
        if not isinstance(tray_id, str) or not re.fullmatch(r"[0-9]{1,2}", tray_id):
            return FAILED
        tray = int(tray_id)
        if not 0 <= tray < MAX_AMS_SLOTS:
            return FAILED
        return self._control(dev_id, filament=("select", tray // 4, tray + 1))

    def command_xyz_abs(self, dev_id, sequence_id, lan_mode):
        return self._control(dev_id, script="G90")

    def command_axis_control(self, dev_id, axis, unit, input_val, speed, is_core_xy,
                             supports_mqtt_axis_control, sequence_id, lan_mode):
        distance = unit * input_val
        if axis not in ("X", "Y", "Z", "E") or not math.isfinite(distance) or not 0 < abs(distance) <= 100:
            return FAILED
        if not is_core_xy and axis in ("Y", "Z"):
            distance = -distance
        if not 0 < speed <= 30000:
            return FAILED
        return self._control(dev_id, script=f"_CLIENT_LINEAR_MOVE {axis}={distance:.3f} F={speed}",
                             motion=True, axis=axis)

    def command_go_home(self, dev_id, is_printing, supports_mqtt_homing, sequence_id, lan_mode):
        return FAILED if is_printing else self._control(dev_id, script="G28")

    def command_set_bed(self, dev_id, temp, supports_mqtt_bed_ctrl, sequence_id, lan_mode):
        if not 0 <= temp <= 110:
            return FAILED
        return self._control(dev_id, script=f"M140 S{temp}", during_print=True)

    def command_set_nozzle(self, dev_id, temp, sequence_id, lan_mode):
        if not 0 <= temp <= 280:
            return FAILED
        return self._control(dev_id, script=f"M104 S{temp}", during_print=True)

    def send_message_to_printer(self, dev_id, json_str, qos, flag):
        return self.send_message(dev_id, json_str, qos, flag)

    def bind_detect(self, dev_ip, sec_link, detect):
        detect.dev_id = self.dev_id or dev_ip
        detect.dev_name = "Z-Mod " + dev_ip
        detect.model_id = self.model
        return OK

    def check_cert(self): return OK
    def ping_bind(self, ping_code): return OK
    def bind(self, dev_ip, dev_id, dev_model, sec_link, timezone, improved, update_fn): return OK
    def unbind(self, dev_id): return OK
    def request_bind_ticket(self): return (OK, "")

    def _confirm_print_start(self, dev_id, pending, status):
        stats = status.get("print_stats", {})
        if stats.get("state") not in ("printing", "paused") or stats.get("filename") not in pending:
            return False
        with self.lock:
            if self.pending_starts.get(dev_id) is not pending:
                return False
            del self.pending_starts[dev_id]
        print("[zmod] print start confirmed by status:", stats["filename"])
        return True

    def _run_print_start(self, client, generation, dev_id, pending, data):
        error = None
        try:
            with self.lock:
                if self.unloading or generation != self.generation or not self.connected:
                    raise RuntimeError("Printer disconnected before print start")
            if client.request("POST", "/printer/print/start", data, timeout=PRINT_START_TIMEOUT,
                              connect_timeout=10) != "ok":
                raise RuntimeError("Printer did not confirm print start")
        except Exception as exc:
            # При потере ответа печать могла начаться. Проверяем состояние, не повторяем POST.
            with self.lock:
                waiting = self.pending_starts.get(dev_id) is pending
            if waiting:
                try:
                    self._confirm_print_start(dev_id, pending, client.status())
                except Exception:
                    pass
            error = str(exc)
        with self.lock:
            if self.pending_starts.get(dev_id) is not pending:
                # Статус уже подтвердил именно это задание; поздний ответ не влияет на новое.
                return
            del self.pending_starts[dev_id]
            notify = not self.unloading and generation == self.generation and self.connected
        if error is not None:
            message = f"Z-Mod: print start unconfirmed ({data['filename']}): {error}. Check the printer before retrying."
            print("[zmod]", message)
            if notify:
                try:
                    ui = orca.host.ui
                    ui.push_notification(ui.NotificationLevel.WarningNotificationLevel, message)
                except Exception as exc:
                    print("[zmod] print start notification:", exc)

    def _job(self, params, update_fn, cancel_fn, start):
        with self.lock:
            client, generation, shown = self.client, self.generation, dict(self.slots)
            model, dev_id = self.model, self.dev_id
            if self.unloading or not self.connected or client is None:
                return FAILED
        progress = queue.SimpleQueue()
        cancelled = threading.Event()
        path = params.filename
        use_3mf = orca.host.preset_bundle().current_printer_preset().config_value("use_3mf") == "1"
        plate = int(params.plate_index or 1)
        mapping = params.ams_mapping
        # До #18225 ftp_folder имел другое назначение; не используем его в старых сборках.
        directory = getattr(params, "ftp_folder", "") if hasattr(pa.PrinterAgentBase, "supports_upload_directories") else ""
        if start:
            script = f"SAVE_VARIABLE VARIABLE=print_leveling VALUE={int(bool(params.task_bed_leveling))}"
            if model in AUTO_PA_MODELS:
                script += f"\nSAVE_VARIABLE VARIABLE=print_autopa VALUE={int(bool(params.task_flow_cali))}"
        name = params.project_name or os.path.basename(path)
        # Имя multipart не должно содержать управляющих символов и кавычек.
        name = re.sub(r"(?:\.gcode|\.3mf)+$", "", name, flags=re.I)
        name = "".join(c if c.isalnum() or c in " -_.+()" else "_" for c in name).strip(" .") or "job"

        def work():
            archive, used = print_source(path, plate)
            if cancelled.is_set():
                raise RuntimeError("Cancelled")
            if start:
                status = client.status()
                if (status["print_stats"].get("state") not in ("standby", "complete", "cancelled", "error") or
                        status.get("idle_timeout", {}).get("state") == "Printing"):
                    raise RuntimeError("Printer is busy or its state is unknown")
                current = read_slots(status)
                if current != shown:
                    raise RuntimeError("Filament slots changed; reopen the print dialog")
                tools = tools_parameter(mapping, used, current)
            send_archive = archive and use_3mf
            with prepared_zmod_upload(path, archive, cancelled, plate if archive and not send_archive else None) as upload_path:
                remote = client.upload(upload_path, name + (".gcode.3mf" if send_archive else ".gcode"),
                                       plate if send_archive else None, progress, cancelled, directory)
            if not start:
                return
            fresh = client.status()
            if read_slots(fresh) != shown:
                raise RuntimeError("Filament slots changed during upload")
            if (fresh["print_stats"].get("state") not in ("standby", "complete", "cancelled", "error") or
                    fresh.get("idle_timeout", {}).get("state") == "Printing"):
                raise RuntimeError("Printer is busy or its state is unknown")
            data = {"filename": remote}
            if send_archive:
                data["plateindex"] = str(plate)
            if tools is not None:
                data["tools"] = tools
            with self.lock:
                if cancelled.is_set() or generation != self.generation:
                    raise RuntimeError("Print cancelled or printer disconnected")
            # Как в orca_ff: применяем выбор после загрузки и проверки состояния.
            if client.request("POST", "/printer/gcode/script", {"script": script}, timeout=30) != "ok":
                raise RuntimeError("Printer did not confirm print options")
            # Z-Mod распаковывает выбранную плату с сохранением вложенного каталога.
            pending = {remote}
            if send_archive:
                remote_directory, filename = posixpath.split(remote)
                stem = filename[:-4]
                if stem.lower().endswith(".gcode"):
                    stem = stem[:-6]
                extracted = stem + ("" if plate == 1 else f"_{plate}") + ".gcode"
                pending.add(posixpath.join("3mf_print", remote_directory, extracted))
            with self.lock:
                if cancelled.is_set() or self.unloading or generation != self.generation or not self.connected:
                    raise RuntimeError("Print cancelled or printer disconnected")
                self.pending_starts[dev_id] = pending
                try:
                    threading.Thread(target=self._run_print_start,
                                     args=(client, generation, dev_id, pending, data),
                                     name="zmod-print-start", daemon=True).start()
                except Exception:
                    del self.pending_starts[dev_id]
                    raise
            # Окно отправки больше не ждёт выполнения стартовых макросов.

        if not self.operation_lock.acquire(blocking=False):
            return FAILED
        try:
            with self.lock:
                if dev_id in self.pending_starts or generation != self.generation:
                    raise RuntimeError("Printer is busy starting a print or disconnected")
            if update_fn:
                update_fn(0, 0, "Preparing...")
            future = self.pool.submit(work)
            while not future.done():
                if cancel_fn and cancel_fn():
                    cancelled.set()
                try:
                    value = progress.get(timeout=0.1)
                    if update_fn:
                        update_fn(1, value, "Uploading...")
                except queue.Empty:
                    pass
            future.result()
            if update_fn:
                update_fn(6, 100, "Print start requested" if start else "File uploaded")
            return OK
        except Exception as exc:
            cancelled.set()
            print("[zmod] job:", exc)
            if update_fn:
                update_fn(3, 0, str(exc))
            return FAILED
        finally:
            self.operation_lock.release()

    def start_local_print(self, params, update_fn, cancel_fn):
        return self._job(params, update_fn, cancel_fn, True)

    def start_local_print_with_record(self, params, update_fn, cancel_fn, wait_fn):
        return self.start_local_print(params, update_fn, cancel_fn)

    def start_send_gcode_to_sdcard(self, params, update_fn, cancel_fn, wait_fn):
        if params.project_name == "verify_job":
            with self.lock:
                client = self.client
            try:
                if client is not None:
                    self.pool.submit(client.status).result(timeout=40)
                    return OK
            except Exception as exc:
                print("[zmod] connection check:", exc)
            return FAILED
        return self._job(params, update_fn, cancel_fn, False)


# G-code из документации Z-Mod: Setup, Main и TimeLapse.
ZMOD_HEADER = (
    "; estimated printing time (normal mode) = {print_time_day}d {print_time_hour}h {print_time_minute}m {print_time_sec}s",
    "; ZMOD_BOUNDS {first_layer_print_min[0]} {first_layer_print_min[1]} {first_layer_print_max[0]} {first_layer_print_max[1]}",
)
ZMOD_GCODE = {
    "machine_start_gcode": (
        "START_PRINT EXTRUDER_TEMP=[nozzle_temperature_initial_layer] BED_TEMP=[bed_temperature_initial_layer_single] MESH=[bed_temperature_initial_layer_single]\n"
        '{single_extruder_multi_material ? "; T0" : "T" + initial_extruder}\n'
        "M190 S[bed_temperature_initial_layer_single]\n"
        "M104 S[nozzle_temperature_initial_layer] T{single_extruder_multi_material ? 0 : initial_extruder}\n"
        "SET_PRINT_STATS_INFO TOTAL_LAYER=[total_layer_count]"
    ),
    "machine_end_gcode": "END_PRINT",
    "before_layer_change_gcode": "SET_PRINT_STATS_INFO CURRENT_LAYER={layer_num + 1}",
    "time_lapse_gcode": "TIMELAPSE_TAKE_FRAME",
}
GCODE_LABELS = {
    "machine_start_gcode": "Start G-code",
    "machine_end_gcode": "End G-code",
    "before_layer_change_gcode": "Before layer change G-code",
    "file_start_gcode": "File header G-code",
    "time_lapse_gcode": "Timelapse G-code",
    "use_3mf": "Use 3MF instead of G-code",
}


def serialize_gcode(code):
    # ConfigOptionString использует C-style escaping, а не JSON.
    return code.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")


def deserialize_gcode(code):
    return re.sub(r'\\([nr"\\])', lambda m: {"n": "\n", "r": "\r", '"': '"', "\\": "\\"}[m[1]], code)


def zmod_gcode_updates(current):
    desired = dict(ZMOD_GCODE, use_3mf="1")
    header = deserialize_gcode(current["file_start_gcode"])
    # Сохраняем остальные строки заголовка; исправляем старые строки метаданных без дубликатов.
    lines = header.splitlines(keepends=True)
    for prefix, line in zip(("; estimated printing time (normal mode)", "; ZMOD_BOUNDS"), ZMOD_HEADER):
        matches = [i for i, old in enumerate(lines) if old.lstrip().startswith(prefix)]
        if matches:
            first = matches[0]
            lines[first] = line + ("\n" if lines[first].endswith(("\r", "\n")) else "")
            for i in reversed(matches[1:]):
                del lines[i]
        else:
            if lines and not lines[-1].endswith(("\r", "\n")):
                lines[-1] += "\n"
            lines.append(line + "\n")
    desired["file_start_gcode"] = "".join(lines)
    return {key: serialize_gcode(value) for key, value in desired.items()
            if deserialize_gcode(current[key]).rstrip("\r\n") != value.rstrip("\r\n")}


def gcode_profile_snapshot():
    preset = orca.host.preset_bundle().current_printer_preset()
    if not preset.is_user():
        raise ValueError("Select a saved user printer profile first.")
    model, host, port = (str(preset.config_value(key) or "").strip('"')
                         for key in ("printer_model", "print_host", "printhost_port"))
    if not printer_model_id(model) or not host:
        raise ValueError("Select a supported Flashforge profile with a Z-Mod printer address.")
    values = {key: preset.config_value(key) for key in GCODE_LABELS}
    if any(value is None for value in values.values()):
        raise ValueError("This OrcaSlicer build does not expose all required G-code settings.")
    return preset.name, model, host, port, values


class ConfigureZModGcode(orca.script.ScriptPluginCapabilityBase):
    def get_name(self):
        return "Configure Z-Mod G-code"

    def execute(self):
        try:
            snapshot = gcode_profile_snapshot()
            name, model, host, port, current = snapshot
            client = Moonraker(*probe_endpoint(host, port))
            names = client.request("GET", "/printer/objects/list", timeout=4)["objects"]
            if not has_zmod_macros(names):
                raise ValueError("Z-Mod print macros not found.")
            ui = orca.host.ui
            updates = zmod_gcode_updates(current)
            if not updates:
                return orca.ExecutionResult.success("Z-Mod G-code is already configured.")
            preview = "\n\n".join(GCODE_LABELS[key] + ":\n" + ("Enabled" if key == "use_3mf" else deserialize_gcode(value))
                                  for key, value in updates.items())
            if ui.message(f'Update printer profile "{name}"?\nChanged fields will be replaced as shown.'
                          f'\n\n{preview}\n\nSave the profile after applying the changes.',
                          self.get_name(), "yes_no", "warning") != "yes":
                return orca.ExecutionResult.success("No changes applied.")
            if gcode_profile_snapshot() != snapshot:
                raise RuntimeError("Printer profile changed; run the action again.")
            tx = orca.host.preset.printer.begin_update()
            if tx.target_name != name or gcode_profile_snapshot() != snapshot:
                raise RuntimeError("Printer profile changed; run the action again.")
            for key, value in updates.items():
                tx.set(key, value)
            tx.commit()
            return orca.ExecutionResult.success("Z-Mod G-code updated. Save the printer profile and slice again.")
        except Exception as exc:
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, str(exc))



def spool_number(value):
    # Spoolman ID — положительное целое, не filament_id Orca.
    value = str(value)
    return value.lstrip("0") if re.fullmatch(r"[0-9]+", value) else ""


def spoolman_presets(slots, rows, presets, overwrite=False):
    # В режиме Mapping номера проекта не совпадают с физическими слотами.
    # Не угадываем по номеру, одинаковому цвету или частичному совпадению материала.
    planned = {}
    # При полной перезаписи пустые физические слоты Z-Mod передаются как placeholders.
    # Если число и порядок не подтверждаются, используем только однозначные совпадения.
    direct = overwrite and len(rows) == len(slots) and all(
        not data["loaded"] or rows[slot - 1][1:] == (data["material"], data["color"][:6])
        for slot, data in slots.items())
    for index, (name, material, color) in enumerate(rows, 1):
        if direct:
            if not slots[index]["loaded"]:
                continue
            spool = spool_number(slots[index]["spool"])
        else:
            matching = [data for data in slots.values() if data["loaded"]
                        and data["material"] == material and data["color"] == color + "FF"]
            if len(matching) != 1 or sum(row[1:] == (material, color) for row in rows) != 1:
                continue
            spool = spool_number(matching[0]["spool"])
        if not spool:
            continue
        candidates = [preset_name for preset_name, preset_material in presets
                      if preset_material == material
                      and (match := re.match(r"^\(#([0-9]+)\)", preset_name))
                      and spool_number(match[1]) == spool]
        if len(candidates) == 1 and candidates[0] != name:
            planned[index] = candidates[0]
    return planned


def spoolman_project():
    bundle = orca.host.preset_bundle()
    printer = bundle.current_printer_preset()
    fields = tuple(str(printer.config_value(key) or "").strip('"')
                   for key in ("printer_model", "print_host", "printhost_port", "printer_agent"))
    names = bundle.current_filament_preset_names()
    colors = str(bundle.full_config_value("filament_colour") or "").split(";")
    if len(names) != len(colors):
        raise ValueError("Cannot determine the project filament colours.")
    rows = []
    for name, color in zip(names, colors):
        preset = bundle.filaments.find_preset(name)
        material = str(preset.config_value("filament_type") or "").strip('"').upper() if preset else ""
        color = color.strip('"').lstrip("#").upper()
        rows.append((name, material, color if re.fullmatch(r"[0-9A-F]{6}", color) else ""))
    return (printer.name, *fields, orca.host.model().id()), rows


class SyncSpoolmanPresets(orca.script.ScriptPluginCapabilityBase):
    def get_name(self):
        return "Sync Spoolman presets"

    def execute(self):
        try:
            editor = getattr(getattr(orca.host, "preset", None), "filament", None)
            if not callable(getattr(editor, "begin_update", None)):
                raise ValueError("This OrcaSlicer build does not support filament preset selection.")
            identity, rows = spoolman_project()
            _, model, host, port, agent, _ = identity
            if not printer_model_id(model) or agent != AGENT_ID or not host:
                raise ValueError("Select a Z-Mod printer profile with a configured address.")
            endpoint = probe_endpoint(host, port)
            client = Moonraker(*endpoint)
            slots = read_slots(client.status())
            if not any(data["loaded"] and spool_number(data["spool"]) for data in slots.values()):
                return orca.ExecutionResult.success("No loaded Spoolman spools found.")
            if spoolman_project() != (identity, rows):
                raise RuntimeError("Project changed; run the action again.")

            tools = getattr(orca.host, "tools", None)
            commands = {entry["name"] for entry in tools.list()} if callable(getattr(tools, "list", None)) else set()
            native = callable(getattr(tools, "call", None)) and {
                "filament_sync_ams", "filament_set_colour", "printer_status", "preferences_get"} <= commands
            ui = orca.host.ui
            mode = None
            if native:
                proposed_mode = "map" if orca.host.model().object_count() else "overwrite"
                if ui.message(f"Synchronize filaments from {endpoint_address(*endpoint)} ({proposed_mode}) first?\n"
                              "No: select Spoolman presets after manual synchronization.",
                              self.get_name(), "yes_no", "question") == "yes":
                    mode = proposed_mode
            if mode:
                # Не синхронизируем другой принтер той же модели.
                device = tools.call("printer_status")
                if not device.get("connected") or device.get("name") != "Z-Mod " + endpoint_address(*endpoint):
                    raise ValueError("Connect the configured Z-Mod printer on the Device tab first.")
                if spoolman_project() != (identity, rows) or read_slots(client.status()) != slots:
                    raise RuntimeError("Project or printer slots changed; run the action again.")
                settings = tools.call("preferences_get", {"keys": ["sync_ams_filament_mode"]})
                if not any(item["key"] == "sync_ams_filament_mode" and str(item["value"]) == "0"
                           for item in settings.get("items", [])):
                    raise ValueError("Set OrcaSlicer filament sync mode to Filament & Color first.")
                result = tools.call("filament_sync_ams", {"mode": mode})
                if result.get("mode") != mode or not isinstance(result.get("filaments"), list):
                    raise RuntimeError("Native sync did not finish; check OrcaSlicer before retrying.")
                current_identity, rows = spoolman_project()
                if (current_identity != identity or read_slots(client.status()) != slots
                        or [(entry["filament_slot"], entry["preset"], entry.get("colour", "").upper())
                            for entry in result["filaments"]] !=
                        [(slot, row[0], "#" + row[2]) for slot, row in enumerate(rows, 1)]):
                    raise RuntimeError("Project or printer slots changed during synchronization.")

            collection = orca.host.preset_bundle().filaments
            presets = []
            for index in range(collection.size()):
                preset = collection.preset(index)
                if preset.is_user() and preset.is_compatible and preset.is_visible:
                    presets.append((preset.name, str(preset.config_value("filament_type") or "").strip('"').upper()))
            planned = spoolman_presets(slots, rows, presets, mode == "overwrite")
            if not planned:
                return orca.ExecutionResult.success("No unique matching Spoolman presets to select.")
            preview = "\n".join(f"{slot}: {name}" for slot, name in planned.items())
            prompt = ("" if mode else "Synchronize filaments manually first (Filament & Color).\n") + (
                      f"Use these Spoolman presets from {endpoint_address(*endpoint)}?\n\n{preview}\n\n"
                      f"Other project slots: {len(rows) - len(planned)} unchanged. Slice again after applying.")
            if ui.message(prompt, self.get_name(), "yes_no", "question") != "yes":
                return orca.ExecutionResult.success("No Spoolman presets changed.")
            if native and not mode:
                # Запрос разрешения до изменения профилей, если позже потребуется восстановить цвет.
                tools.call("printer_status")
            if spoolman_project() != (identity, rows) or read_slots(client.status()) != slots:
                raise RuntimeError("Project or printer slots changed; run the action again.")
            for slot, name in planned.items():
                if spoolman_project() != (identity, rows) or read_slots(client.status()) != slots:
                    raise RuntimeError("Project or printer slots changed; stop selecting presets.")
                editor.begin_update(slot, name).commit()
                _, material, color = rows[slot - 1]
                updated_identity, updated = spoolman_project()
                if (updated_identity != identity or len(updated) != len(rows)
                        or updated[:slot - 1] != rows[:slot - 1] or updated[slot:] != rows[slot:]
                        or updated[slot - 1][:2] != (name, material)):
                    raise RuntimeError("Project changed; stop selecting presets.")
                if native and updated[slot - 1][2] != color:
                    # Выбор профиля в main может заменить уже синхронизированный цвет.
                    result = tools.call("filament_set_colour", {"filament_slot": slot, "colour": "#" + color})
                    if result.get("colour", "").upper() != "#" + color:
                        raise RuntimeError("Could not restore the synced filament colour.")
                rows[slot - 1] = (name, material, color)
                if spoolman_project() != (identity, rows):
                    raise RuntimeError("Preset or colour changed unexpectedly; check the project.")
            return orca.ExecutionResult.success(f"Selected {len(planned)} Spoolman presets. Slice again.")
        except Exception as exc:
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, str(exc))


# Формат заголовков совместим с ghzserg/zmod_preprocess.
def insert_gcode_bytes(stream, offset, data, cancelled=None):
    # Сдвигаем хвост с конца, не загружая G-code целиком в память.
    end = stream.seek(0, os.SEEK_END)
    while end > offset:
        check_preprocess_cancelled(cancelled)
        start = max(offset, end - CHUNK)
        stream.seek(start)
        block = stream.read(end - start)
        stream.seek(start + len(data))
        stream.write(block)
        end = start
    stream.seek(offset)
    stream.write(data)


def preprocess_zmod_gcode(path, cancelled=None):
    with open(path, "rb") as stream:
        first = stream.readline()
        if not first:
            raise ValueError("Empty G-code file")
        md5_header = re.fullmatch(rb"; MD5:[0-9a-f]{32}\r?\n", first, re.IGNORECASE)
        body_start = len(first) if md5_header else 0
        eol = b"\r\n" if first.endswith(b"\r\n") else b"\n"
        stream.seek(body_start)
        color_exists = False
        header_end = None
        offset = body_start
        # Обычно читаем только заголовок; без маркера ищем до EOF.
        for line in stream:
            check_preprocess_cancelled(cancelled)
            normalized = line.strip().lower()
            if normalized.startswith(b"; header_block_end"):
                header_end = offset
                break
            if normalized.startswith(b"; zmod_color_data ="):
                color_exists = True
            offset += len(line)
        if md5_header and color_exists:
            return False

        color_line = b""
        if not color_exists:
            # Инструменты находятся в командах, а параметры филаментов часто в конце файла.
            tools = {}
            colors, types = [], []
            stream.seek(body_start)
            for raw in stream:
                check_preprocess_cancelled(cancelled)
                line = raw.strip()
                if line[:1].lower() == b"t":
                    command = line.split(b";", 1)[0].split(b" ", 1)[0].strip()
                    if re.fullmatch(rb"[+-]?[0-9]+", command[1:]):
                        tools[int(command[1:])] = None
                elif line.startswith(b";"):
                    key, _, value = line.partition(b"=")
                    key = key.strip().lower()
                    if key in (b"; filament_colour", b"; filament_type"):
                        value = value.strip().decode("utf-8", "surrogateescape").casefold()
                        entries = value.split(";") if value else []
                        if key == b"; filament_colour":
                            colors = entries
                        else:
                            types = entries
            if not tools:
                tools[0] = None
            count = max(tools) + 1
            colors += [""] * max(0, count - len(colors))
            types += [""] * max(0, count - len(types))
            data = ",".join(map(str, tools)) + "|" + ",".join(colors) + "|" + ",".join(types)
            color_line = b"; zmod_color_data = " + data.encode("utf-8", "surrogateescape") + eol

    with open(path, "r+b") as stream:
        if color_line:
            insert_gcode_bytes(stream, header_end if header_end is not None else body_start, color_line, cancelled)
        if not md5_header:
            insert_gcode_bytes(stream, 0, b"; MD5:" + b"0" * 32 + eol, cancelled)
        # MD5 включает все байты после первой строки, уже с новым цветовым заголовком.
        stream.seek(0)
        stream.readline()
        digest = hashlib.md5(usedforsecurity=False)
        while block := stream.read(CHUNK):
            check_preprocess_cancelled(cancelled)
            digest.update(block)
        stream.seek(len(b"; MD5:"))
        stream.write(digest.hexdigest().encode("ascii"))
    return True


def check_preprocess_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise RuntimeError("Cancelled")


def has_zmod_headers(stream, cancelled):
    first = stream.readline()
    if not re.fullmatch(rb"; MD5:[0-9a-f]{32}\r?\n", first, re.IGNORECASE):
        return False
    for line in stream:
        check_preprocess_cancelled(cancelled)
        normalized = line.strip().lower()
        if normalized.startswith(b"; header_block_end"):
            return False
        if normalized.startswith(b"; zmod_color_data ="):
            return True
    return False


def copy_preprocess_stream(source, target, cancelled, digest=None):
    while block := source.read(CHUNK):
        check_preprocess_cancelled(cancelled)
        target.write(block)
        if digest is not None:
            digest.update(block)


@contextmanager
def prepared_zmod_upload(path, archive, cancelled, extract_plate=None):
    # Исходный файл Orca не изменяем, временные файлы удаляем и при отмене.
    check_preprocess_cancelled(cancelled)
    if not archive:
        with open(path, "rb") as source:
            ready = has_zmod_headers(source, cancelled)
        if ready:
            yield path
            return
        with tempfile.TemporaryDirectory(prefix="zmod-upload-", dir=os.path.dirname(os.path.abspath(__file__))) as directory:
            target = os.path.join(directory, "job.gcode")
            with open(path, "rb") as source, open(target, "wb") as output:
                copy_preprocess_stream(source, output, cancelled)
            preprocess_zmod_gcode(target, cancelled)
            check_preprocess_cancelled(cancelled)
            yield target
        return

    if archive and extract_plate is not None:
        with tempfile.TemporaryDirectory(prefix="zmod-upload-", dir=os.path.dirname(os.path.abspath(__file__))) as directory:
            target = os.path.join(directory, "job.gcode")
            with zipfile.ZipFile(path) as source, source.open(f"Metadata/plate_{extract_plate}.gcode") as stream, open(target, "wb") as output:
                copy_preprocess_stream(stream, output, cancelled)
            preprocess_zmod_gcode(target, cancelled)
            check_preprocess_cancelled(cancelled)
            yield target
        return

    with zipfile.ZipFile(path) as source:
        plates = [entry for entry in source.infolist()
                  if re.fullmatch(r"Metadata/plate_[0-9]+\.gcode", entry.filename)]
        changed = []
        for entry in plates:
            with source.open(entry) as stream:
                if not has_zmod_headers(stream, cancelled):
                    changed.append(entry.filename)
        if not changed:
            yield path
            return
        with tempfile.TemporaryDirectory(prefix="zmod-upload-", dir=os.path.dirname(os.path.abspath(__file__))) as directory:
            target = os.path.join(directory, "job.gcode.3mf")
            plate_path = os.path.join(directory, "plate.gcode")
            checksums = {}
            with zipfile.ZipFile(target, "w", allowZip64=True) as output:
                output.comment = source.comment
                for entry in source.infolist():
                    check_preprocess_cancelled(cancelled)
                    if entry.filename in changed:
                        with source.open(entry) as stream, open(plate_path, "wb") as temp:
                            copy_preprocess_stream(stream, temp, cancelled)
                        preprocess_zmod_gcode(plate_path, cancelled)
                        digest = hashlib.md5(usedforsecurity=False)
                        with open(plate_path, "rb") as temp, output.open(copy.copy(entry), "w", force_zip64=True) as dest:
                            copy_preprocess_stream(temp, dest, cancelled, digest)
                        checksums[entry.filename + ".md5"] = digest.hexdigest().upper().encode("ascii")
                    elif entry.filename not in {name + ".md5" for name in changed}:
                        with source.open(entry) as stream, output.open(copy.copy(entry), "w", force_zip64=True) as dest:
                            copy_preprocess_stream(stream, dest, cancelled)
                for name, digest in checksums.items():
                    output.writestr(name, digest)
            check_preprocess_cancelled(cancelled)
            yield target


@orca.plugin
class ZModPlugin(orca.base):
    def register_capabilities(self):
        root = tempfile.gettempdir().rstrip("/\\")
        if hasattr(os, "getuid"):
            root = os.path.join(root, f"orcaslicer_{os.getuid()}")
        # В OrcaSlicer 2.5.4 нет orca.host.tools и аргумента tools.
        permissions = dict(fs_read=[os.path.join(root, "orcaslicer_model", "*")], threading=True)
        if hasattr(orca.host, "tools"):
            permissions["tools"] = True
        orca.request_permissions(**permissions)
        orca.register_capability(ZModAgent)
        orca.register_capability(ConfigureZModGcode)
        orca.register_capability(SyncSpoolmanPresets)

from contextlib import nullcontext
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import types
import unittest
import zipfile
from unittest.mock import MagicMock, patch

sys.modules["orca"] = types.SimpleNamespace(
    printer_agent=types.SimpleNamespace(PrinterAgentBase=object,
        CameraStreamMode=types.SimpleNamespace(None_=0, HTTP=1, HTTPS=2)),
    script=types.SimpleNamespace(ScriptPluginCapabilityBase=object),
    host=types.SimpleNamespace(preset_bundle=lambda: types.SimpleNamespace(current_printer_preset=lambda: types.SimpleNamespace(config_value=lambda key: "1"))),
    base=object, plugin=lambda cls: cls)
import zmod_orca_any as plugin


def status(count=4):
    return {"zmod_color": {"color_limit": count, "slots": [
        {"ID": str(i), "Material": "PLA", "HEX": "112233", "hasFilament": True}
        for i in range(1, count + 1)
    ]}}




class ZModPreprocessTests(unittest.TestCase):
    def process(self, data):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "test.gcode")
            with open(path, "wb") as stream:
                stream.write(data)
            changed = plugin.preprocess_zmod_gcode(path)
            with open(path, "rb") as stream:
                result = stream.read()
            self.assertFalse(plugin.preprocess_zmod_gcode(path))
            with open(path, "rb") as stream:
                self.assertEqual(stream.read(), result)
            return changed, result

    def signed(self, body, eol=b"\n"):
        return b"; MD5:" + hashlib.md5(body).hexdigest().encode("ascii") + eol + body

    def test_both_headers_fast_exit(self):
        class HeaderOnly(io.BytesIO):
            def __next__(self):
                if self.tell() == len(header):
                    raise AssertionError("Read past header_block_end")
                return super().__next__()

        header = (b"; MD5:" + b"0" * 32 + b"\n"
                  b"; zmod_color_data = 0|#ffffff|pla\n; header_block_end\n")
        with patch.object(plugin, "open", return_value=HeaderOnly(header + b"G1 X1\n"), create=True) as opened:
            with patch.object(plugin.hashlib, "md5", side_effect=AssertionError("Unexpected MD5")):
                self.assertFalse(plugin.preprocess_zmod_gcode("test.gcode"))
            opened.assert_called_once_with("test.gcode", "rb")

    def test_missing_both_legacy_format_and_untouched_body(self):
        marker = b"; header_block_end\n"
        tail = (b"T2\nT0 ; comment\nT2\n"
                b"EXCLUDE_OBJECT_DEFINE NAME=one POLYGON=[[0,0],[1,1],[2,2],[3,3],[4,4]]\n"
                b"; filament_colour = #AABBCC;;#001122\n"
                b"; filament_type = PLA;;PETG\n; raw \xff")
        body = b"; header_block_start\n" + marker + tail
        expected = (b"; header_block_start\n; zmod_color_data = 2,0|#aabbcc,,#001122|pla,,petg\n"
                    + marker + tail)
        changed, result = self.process(body)
        self.assertTrue(changed)
        self.assertEqual(result, self.signed(expected))

    def test_existing_color_only_streamed_md5(self):
        body = b"; zmod_color_data = 0|#ABCDEF|PLA\r\n; header_block_end\r\n" + b"G1 X1\r\n" * 100
        with patch.object(plugin, "CHUNK", 13):
            changed, result = self.process(body)
        self.assertTrue(changed)
        self.assertEqual(result, self.signed(body, b"\r\n"))

    def test_existing_md5_only_recalculated(self):
        body = b"; header_block_end\r\nT3\r\n; filament_type = PLA\r\nG1 X1"
        expected = b"; zmod_color_data = 3|,,,|pla,,,\r\n" + body
        changed, result = self.process(self.signed(body, b"\r\n"))
        self.assertTrue(changed)
        self.assertEqual(result, self.signed(expected, b"\r\n"))

    def test_both_no_marker_preserve_even_stale_md5(self):
        data = b"; MD5:" + b"0" * 32 + b"\nG1 X1\n; zmod_color_data = 0||\n"
        self.assertEqual(self.process(data), (False, data))

    def test_no_marker_existing_color_in_footer(self):
        body = b"G1 X1\n; zmod_color_data = 5|custom|custom"
        self.assertEqual(self.process(body), (True, self.signed(body)))

    def test_no_marker_default_tool(self):
        body = b"G1 X1\n; filament_colour = ;#112233\n"
        expected = b"; zmod_color_data = 0|,#112233|\n" + body
        self.assertEqual(self.process(body), (True, self.signed(expected)))

    def test_upload_gcode_preserves_original_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "original.gcode")
            body = b"; header_block_end\nT0\n"
            with open(path, "wb") as stream:
                stream.write(body)
            with plugin.prepared_zmod_upload(path, False, threading.Event()) as target:
                self.assertNotEqual(path, target)
                self.assertEqual(os.path.dirname(os.path.dirname(target)), os.path.dirname(os.path.abspath(plugin.__file__)))
                with open(target, "rb") as stream:
                    data = stream.read()
                first, rest = data.split(b"\n", 1)
                self.assertEqual(first, self.signed(rest).split(b"\n", 1)[0])
                self.assertIn(b"; zmod_color_data =", rest)
                with plugin.prepared_zmod_upload(target, False, threading.Event()) as ready:
                    self.assertEqual(ready, target)
            self.assertFalse(os.path.exists(target))
            with open(path, "rb") as stream:
                self.assertEqual(stream.read(), body)

    def test_upload_archive_all_plates(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "original.3mf")
            with zipfile.ZipFile(path, "w") as archive:
                for plate in (1, 2):
                    archive.writestr(f"Metadata/plate_{plate}.gcode", b"; header_block_end\nT0\n")
                    archive.writestr(f"Metadata/plate_{plate}.gcode.md5", b"old")
                archive.writestr("other", b"unchanged")
            with open(path, "rb") as stream:
                original = stream.read()
            with plugin.prepared_zmod_upload(path, True, threading.Event()) as target:
                self.assertNotEqual(path, target)
                with zipfile.ZipFile(target) as archive:
                    self.assertEqual(archive.read("other"), b"unchanged")
                    for plate in (1, 2):
                        name = f"Metadata/plate_{plate}.gcode"
                        data = archive.read(name)
                        first, rest = data.split(b"\n", 1)
                        self.assertEqual(first, self.signed(rest).split(b"\n", 1)[0])
                        self.assertIn(b"; zmod_color_data =", rest)
                        self.assertEqual(archive.read(name + ".md5"), hashlib.md5(data).hexdigest().upper().encode())
                with plugin.prepared_zmod_upload(target, True, threading.Event()) as ready:
                    self.assertEqual(ready, target)
            self.assertFalse(os.path.exists(target))
            with open(path, "rb") as stream:
                self.assertEqual(stream.read(), original)

    def test_agent_upload_formats(self):
        for setting in ("0", "1"):
            for start in (False, True):
                with self.subTest(setting=setting, start=start), tempfile.TemporaryDirectory() as root:
                    path = os.path.join(root, "source.3mf")
                    with zipfile.ZipFile(path, "w") as archive:
                        archive.writestr("Metadata/plate_1.gcode", b"; header_block_end\nT0\n; filament used [g] = 1\n")
                        archive.writestr("Metadata/plate_3.gcode", b"; header_block_end\nT0\n; filament used [g] = 1\n")
                    agent = plugin.ZModAgent()
                    self.addCleanup(agent.on_unload)
                    agent.connected = True
                    fresh = {"print_stats": {"state": "standby"}}
                    calls = []
                    done = threading.Event()
                    def upload(target, name, plate, *args):
                        self.assertEqual(zipfile.is_zipfile(target), setting == "1")
                        self.assertEqual(plate, 3 if setting == "1" else None)
                        self.assertEqual(name, "Cube.gcode.3mf" if setting == "1" else "Cube.gcode")
                        if setting == "0":
                            with open(target, "rb") as stream:
                                first, body = stream.read().split(b"\n", 1)
                            self.assertEqual(first, self.signed(body).split(b"\n", 1)[0])
                        return name
                    def request(method, endpoint, data, **kwargs):
                        calls.append((endpoint, data))
                        return "ok"
                    agent.client = types.SimpleNamespace(status=lambda: fresh, upload=upload, request=request)
                    params = types.SimpleNamespace(filename=path, project_name="Cube", plate_index=3,
                        ams_mapping="", task_bed_leveling=False, task_flow_cali=False)
                    def worker(client, generation, dev_id, pending, data):
                        calls.append(("/printer/print/start", data))
                        done.set()
                    preset = types.SimpleNamespace(config_value=lambda key: setting)
                    with patch.object(plugin.orca.host, "preset_bundle", return_value=types.SimpleNamespace(
                            current_printer_preset=lambda: preset)), patch.object(agent, "_run_print_start", side_effect=worker):
                        self.assertEqual(agent._job(params, None, None, start), plugin.OK)
                        if start:
                            self.assertTrue(done.wait(5))
                    if start:
                        expected = {"filename": "Cube.gcode.3mf", "plateindex": "3"} if setting == "1" else {"filename": "Cube.gcode"}
                        self.assertEqual(calls[-1], ("/printer/print/start", expected))
                    else:
                        self.assertEqual(calls, [])

    def test_extract_selected_plate(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "original.3mf")
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("Metadata/plate_1.gcode", b"; header_block_end\nT0\n")
                archive.writestr("Metadata/plate_3.gcode", b"; header_block_end\nT2\n")
            with plugin.prepared_zmod_upload(path, True, threading.Event(), 3) as target:
                with open(target, "rb") as stream:
                    data = stream.read()
                first, body = data.split(b"\n", 1)
                self.assertEqual(first, self.signed(body).split(b"\n", 1)[0])
                self.assertIn(b"; zmod_color_data = 2|", body)
                self.assertNotIn(b"T0", body)
            self.assertFalse(os.path.exists(target))
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.read("Metadata/plate_3.gcode"), b"; header_block_end\nT2\n")

    def test_upload_cancelled(self):
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(RuntimeError):
            with plugin.prepared_zmod_upload("unused", False, cancelled):
                self.fail("Unexpected upload")



class GcodeSetupTests(unittest.TestCase):
    def test_documented_gcode_and_idempotence(self):
        current = dict.fromkeys(plugin.GCODE_LABELS, "")
        current["file_start_gcode"] = plugin.serialize_gcode("; custom\n; ZMOD_BOUNDS old\n; ZMOD_BOUNDS duplicate")
        updates = plugin.zmod_gcode_updates(current)
        self.assertEqual(plugin.deserialize_gcode(updates["machine_start_gcode"]), plugin.ZMOD_GCODE["machine_start_gcode"])
        self.assertIn(" MESH=[bed_temperature_initial_layer_single]", plugin.deserialize_gcode(updates["machine_start_gcode"]).splitlines()[0])
        self.assertEqual(updates["machine_end_gcode"], "END_PRINT")
        self.assertEqual(updates["before_layer_change_gcode"], "SET_PRINT_STATS_INFO CURRENT_LAYER={layer_num + 1}")
        self.assertEqual(updates["time_lapse_gcode"], "TIMELAPSE_TAKE_FRAME")
        self.assertEqual(updates["use_3mf"], "1")
        header = plugin.deserialize_gcode(updates["file_start_gcode"])
        self.assertIn("; custom", header)
        self.assertEqual(header.count("; ZMOD_BOUNDS"), 1)
        self.assertTrue(all(line in header for line in plugin.ZMOD_HEADER))
        current.update(updates)
        self.assertEqual(plugin.zmod_gcode_updates(current), {})

    def test_timelapse_replacement_and_escaping(self):
        current = dict.fromkeys(plugin.GCODE_LABELS, "")
        current["time_lapse_gcode"] = "existing"
        raw = '; custom "quote" \\ literal\n; keep\r\n'
        self.assertEqual(plugin.deserialize_gcode(plugin.serialize_gcode(raw)), raw)
        current["file_start_gcode"] = plugin.serialize_gcode(raw)
        updates = plugin.zmod_gcode_updates(current)
        self.assertEqual(updates["time_lapse_gcode"], "TIMELAPSE_TAKE_FRAME")
        self.assertEqual(updates["use_3mf"], "1")
        current["use_3mf"] = "1"
        self.assertNotIn("use_3mf", plugin.zmod_gcode_updates(current))
        self.assertTrue(plugin.deserialize_gcode(updates["file_start_gcode"]).startswith(raw))


class MappingTests(unittest.TestCase):
    def test_mapping_preserves_holes_and_one_based_slots(self):
        slots = plugin.read_slots(status(8))
        self.assertEqual(plugin.tools_parameter("[7,-1,0]", {0, 2}, slots), "8,,1")

    def test_unmapped_and_invalid(self):
        slots = plugin.read_slots(status())
        for mapping in ("[]", "[-1]", "[4]", "[true]", '["1"]', "{}"):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                plugin.tools_parameter(mapping, {0}, slots)

    def test_empty_slot(self):
        data = status()
        data["zmod_color"]["slots"][0]["hasFilament"] = False
        with self.assertRaises(ValueError):
            plugin.tools_parameter("[0]", {0}, plugin.read_slots(data))

    def test_exact_afc_color(self):
        data = status()
        data["AFC_stepper lane1"] = {"prep": True, "load": True, "color": "#ABCDEF",
                                    "material": "PETG", "spool_id": 7}
        self.assertEqual(plugin.read_slots(data)[1]["color"], "ABCDEFFF")
        self.assertEqual(plugin.read_slots(data)[1]["material"], "PETG")

    def test_two_ams_units(self):
        data = status(8)
        data["zmod_color"]["slots"][4]["hasFilament"] = False
        ams = plugin.ams_payload(plugin.read_slots(data))
        self.assertEqual(ams["ams_exist_bits"], "3")
        self.assertEqual(ams["tray_exist_bits"], "EF")
        self.assertEqual(ams["ams"][1]["tray"][0]["id"], "0")
        self.assertEqual(ams["ams"][1]["tray"][0]["tray_type"], "")

    def test_ifs_jacker_dynamic_topology(self):
        for count in (4, 8, 12, 16):
            with self.subTest(count=count):
                slots = plugin.read_slots(status(count))
                ams = plugin.ams_payload(slots)
                self.assertEqual(len(ams["ams"]), count // 4)
                self.assertEqual(ams["tray_exist_bits"], format((1 << count) - 1, "X"))
                self.assertEqual(plugin.tools_parameter(f"[{count - 1},-1,0]", {0, 2}, slots),
                                 f"{count},,1")
        with self.assertRaises(ValueError):
            plugin.read_slots(status(17))

    def test_ifs_jacker_two_digit_lane(self):
        data = status(16)
        data["AFC_stepper lane12"] = {"prep": True, "load": True, "color": "#ABCDEF",
                                     "material": "PETG", "spool_id": 12}
        slots = plugin.read_slots(data)
        self.assertEqual(slots[12]["color"], "ABCDEFFF")
        self.assertEqual(plugin.tools_parameter("[11]", {0}, slots), "12")

    def test_ifs_jacker_queries_two_digit_lanes(self):
        client = plugin.Moonraker("localhost", 7125, False)
        calls = []

        def request(method, path):
            calls.append(path)
            if path == "/printer/objects/list":
                return {"objects": ["gcode_macro _PRINT_FILE", "print_stats", "zmod_color",
                                    "AFC_stepper lane9", "AFC_lane lane12", "AFC_stepper lane16"]}
            return {"status": {"print_stats": {}, **status(16)}}

        client.request = request
        client.status()
        for lane in ("AFC_stepper%20lane9", "AFC_lane%20lane12", "AFC_stepper%20lane16"):
            self.assertIn(lane, calls[-1])

    def test_incomplete_status_fails(self):
        data = status()
        data["zmod_color"]["slots"].pop()
        with self.assertRaises(ValueError):
            plugin.read_slots(data)

    def test_single_tool(self):
        self.assertIsNone(plugin.tools_parameter("", {0}, {}))
        with self.assertRaises(ValueError):
            plugin.tools_parameter("", {1}, {})

    def test_used_filaments(self):
        gcode = io.BytesIO(b"; filament used [g] = 2.5, 0, 0\n; filament used [mm] = 100, 0, 0.1\n")
        self.assertEqual(plugin.used_filaments(gcode), {0, 2})
        for bad in (b"G28\n", b"; filament used [g] = 0\n", b"; filament used [g] = nan\n"):
            with self.assertRaises(ValueError):
                plugin.used_filaments(io.BytesIO(bad))

    def test_plate_is_not_silently_substituted(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "job.3mf")
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("Metadata/plate_2.gcode", "; filament used [g] = 0, 2\n")
            self.assertEqual(plugin.print_source(path, 2), (True, {1}))
            with self.assertRaises(KeyError):
                plugin.print_source(path, 1)


class PrintOptionsTests(unittest.TestCase):
    def test_print_capabilities_for_all_models(self):
        for ids in (plugin.MODEL_IDS, plugin.MODEL_IDS_26):
            for name, model in ids.items():
                with self.subTest(model=model):
                    report = plugin.status_payload({}, {}, model)["print"]
                    auto_pa = name in ("Flashforge Creator 5", "Flashforge Creator 5 Pro")
                    self.assertEqual(report["support_bed_leveling"], 1)
                    self.assertIs(report["support_flow_calibration"], auto_pa)
                    self.assertEqual(bool(report["home_flag"] & (1 << 16)), auto_pa)
                    self.assertFalse(report["support_timelapse"])

    def test_external_spool_capability(self):
        for ids in (plugin.MODEL_IDS, plugin.MODEL_IDS_26):
            for name, model in ids.items():
                for ifs in (False, True):
                    data = status()
                    data["zmod_color"]["ifs"] = ifs
                    slots = plugin.read_slots(data)
                    report = plugin.status_payload(data, slots, model)["print"]
                    expected = name not in ("Flashforge Creator 5", "Flashforge Creator 5 Pro")
                    if name == "Flashforge AD5X" and ifs:
                        expected = False
                    self.assertIs(report["support_external_spool"], expected)
            self.assertTrue(plugin.status_payload({}, {}, ids["Flashforge AD5X"])["print"]["support_external_spool"])

    def run_job(self, model, leveling, auto_pa, start=True, script_result="ok"):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        fresh = {"print_stats": {"state": "standby"}}
        calls = []

        def request(method, path, data, **kwargs):
            calls.append((path, data))
            return script_result if path == "/printer/gcode/script" else "ok"

        agent.model = model
        agent.client = types.SimpleNamespace(status=lambda: fresh,
            upload=lambda *args: "job.gcode", request=request)
        agent.connected = True
        params = types.SimpleNamespace(filename="job.gcode", plate_index=1,
            ams_mapping="", project_name="job", task_bed_leveling=leveling,
            task_flow_cali=auto_pa)
        done = threading.Event()
        run = agent._run_print_start
        def worker(*args):
            try:
                run(*args)
            finally:
                done.set()
        with patch.object(agent, "_run_print_start", side_effect=worker), patch.object(
                plugin, "print_source", return_value=(False, {0})), patch.object(plugin, "prepared_zmod_upload", side_effect=lambda path, *args: nullcontext(path)):
            result = agent._job(params, None, None, start)
            if start and result == plugin.OK:
                self.assertTrue(done.wait(5))
        return result, calls

    def test_print_options_on_and_off(self):
        for ids in (plugin.MODEL_IDS, plugin.MODEL_IDS_26):
            for name, model in ids.items():
                for leveling, auto_pa in ((True, True), (False, False), (True, False), (False, True)):
                    with self.subTest(model=model, leveling=leveling, auto_pa=auto_pa):
                        result, calls = self.run_job(model, leveling, auto_pa)
                        script = f"SAVE_VARIABLE VARIABLE=print_leveling VALUE={int(leveling)}"
                        if name in ("Flashforge Creator 5", "Flashforge Creator 5 Pro"):
                            script += f"\nSAVE_VARIABLE VARIABLE=print_autopa VALUE={int(auto_pa)}"
                        self.assertEqual(result, plugin.OK)
                        self.assertEqual(calls, [
                            ("/printer/gcode/script", {"script": script}),
                            ("/printer/print/start", {"filename": "job.gcode"})])

    def test_upload_only_does_not_change_print_options(self):
        result, calls = self.run_job(plugin.MODEL_IDS["Flashforge Creator 5"], True, True, start=False)
        self.assertEqual(result, plugin.OK)
        self.assertEqual(calls, [])

    def test_failed_options_do_not_start_print(self):
        result, calls = self.run_job(plugin.MODEL_IDS["Flashforge Creator 5"], True, True,
                                     script_result="error")
        self.assertEqual(result, plugin.FAILED)
        self.assertEqual([path for path, _ in calls], ["/printer/gcode/script"])


class UploadTests(unittest.TestCase):
    def test_requests_without_authentication(self):
        client = plugin.Moonraker("localhost", 7125, False)
        conn = MagicMock()
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b'{"result":"ok"}'
        with patch.object(client, "connection", return_value=conn):
            self.assertEqual(client.request("GET", "/printer/objects/list"), "ok")
            conn.request.assert_called_once_with("GET", "/printer/objects/list", body=None, headers={})
            conn.request.reset_mock()
            self.assertEqual(client.request("POST", "/printer/print/start", {"filename": "Cube.gcode"}), "ok")
            conn.request.assert_called_once_with("POST", "/printer/print/start",
                body=b'{"filename": "Cube.gcode"}', headers={"Content-Type": "application/json"})

    def test_multipart_relative_directory_and_confirmed_path(self):
        client = plugin.Moonraker("localhost", 7125, False)
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "source")
            with open(path, "wb") as stream:
                stream.write(b"G28")
            for directory, name, plate in (("", "Cube.gcode", None),
                    ("Тест/PETG 1", "Cube.gcode.3mf", 2)):
                with self.subTest(directory=directory):
                    conn = MagicMock()
                    response = conn.getresponse.return_value
                    response.status = 201
                    remote = plugin.posixpath.join(directory, name)
                    response.read.return_value = json.dumps({"item": {"path": remote, "root": "gcodes"},
                        "print_started": False, "print_queued": False}).encode()
                    with patch.object(client, "connection", return_value=conn):
                        result = client.upload(path, name, plate, plugin.queue.SimpleQueue(),
                                               threading.Event(), directory)
                    self.assertEqual(result, remote)
                    self.assertEqual([call.args[0] for call in conn.putheader.call_args_list],
                                     ["Content-Type", "Content-Length"])
                    body = b"".join(call.args[0] for call in conn.send.call_args_list)
                    self.assertIn(b'name="print"\r\n\r\nfalse', body)
                    self.assertIn(('filename="' + name + '"').encode(), body)
                    if directory:
                        self.assertIn(('name="path"\r\n\r\n' + directory).encode(), body)
                        self.assertIn(b'name="plateindex"\r\n\r\n2', body)
                    else:
                        self.assertNotIn(b'name="path"', body)

    def test_invalid_upload_paths_do_not_connect(self):
        client = plugin.Moonraker("localhost", 7125, False)
        with patch.object(client, "connection") as connect:
            for directory in ("/root", "../other", "x/../y", "x//y", "x/", "C:/x",
                              "x\\y", "x\r\ny", "x/.", " x", "x "):
                with self.subTest(directory=directory), self.assertRaises(ValueError):
                    client.upload("unused", "Cube.gcode", None, plugin.queue.SimpleQueue(),
                                  threading.Event(), directory)
            connect.assert_not_called()

    def test_wrong_upload_response_is_rejected(self):
        client = plugin.Moonraker("localhost", 7125, False)
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "source")
            with open(path, "wb") as stream:
                stream.write(b"G28")
            for remote, remote_root in (("Cube.gcode", "gcodes"), ("../Cube.gcode", "gcodes"),
                                        ("Models/Cube.gcode", "config")):
                conn = MagicMock()
                conn.getresponse.return_value.status = 201
                conn.getresponse.return_value.read.return_value = json.dumps(
                    {"item": {"path": remote, "root": remote_root}}).encode()
                with patch.object(client, "connection", return_value=conn), self.assertRaises(RuntimeError):
                    client.upload(path, "Cube.gcode", None, plugin.queue.SimpleQueue(),
                                  threading.Event(), "Models")

    def test_job_directory_and_timeout_without_retry(self):
        for modern, start, state, filename, confirmed in (
                (True, True, "printing", "Тест/Cube.gcode.3mf", True),
                (True, True, "paused", "3mf_print/Тест/Cube_2.gcode", True),
                (True, True, "printing", "3mf_print/other/Cube_2.gcode", False),
                (True, True, "printing", "3mf_print/Тест/Cube.gcode", False),
                (True, True, "standby", "Тест/Cube.gcode.3mf", False),
                (True, False, "standby", "", False),
                (False, True, "printing", "3mf_print/Cube_2.gcode", True)):
            with self.subTest(modern=modern, start=start, state=state, filename=filename):
                agent = plugin.ZModAgent()
                self.addCleanup(agent.on_unload)
                calls, uploads = [], []
                fresh = {"print_stats": {"state": "standby"}}
                done = threading.Event()
                notify = MagicMock()
                ui = types.SimpleNamespace(push_notification=notify,
                    NotificationLevel=types.SimpleNamespace(WarningNotificationLevel=1))

                def upload(path, name, plate, progress, cancelled, directory):
                    uploads.append((name, plate, directory))
                    return plugin.posixpath.join(directory, name)

                def request(method, path, data, **kwargs):
                    calls.append((path, data))
                    if path == "/printer/print/start":
                        self.assertEqual(kwargs["timeout"], plugin.PRINT_START_TIMEOUT)
                        self.assertEqual(kwargs["connect_timeout"], 10)
                        fresh["print_stats"] = {"state": state, "filename": filename}
                        raise TimeoutError("start timeout")
                    return "ok"

                agent.connected = True
                agent.client = types.SimpleNamespace(status=lambda: fresh, upload=upload, request=request)
                params = types.SimpleNamespace(filename="source.3mf", project_name="Cube",
                    plate_index=2, ams_mapping="", ftp_folder="Тест",
                    task_bed_leveling=False, task_flow_cali=False)
                base = types.SimpleNamespace(supports_upload_directories=lambda: True) if modern else object
                run = agent._run_print_start
                def worker(*args):
                    try:
                        run(*args)
                    finally:
                        done.set()
                with patch.object(plugin.orca, "host", types.SimpleNamespace(ui=ui, preset_bundle=plugin.orca.host.preset_bundle), create=True), patch.object(
                        agent, "_run_print_start", side_effect=worker), patch.object(
                        plugin.pa, "PrinterAgentBase", base), patch.object(
                        plugin, "print_source", return_value=(True, {0})), patch.object(plugin, "prepared_zmod_upload", side_effect=lambda path, *args: nullcontext(path)):
                    self.assertEqual(agent._job(params, None, None, start), plugin.OK)
                    if start:
                        self.assertTrue(done.wait(5))
                directory = "Тест" if modern else ""
                self.assertEqual(uploads, [("Cube.gcode.3mf", 2, directory)])
                if start:
                    self.assertEqual(calls[-1], ("/printer/print/start",
                        {"filename": plugin.posixpath.join(directory, "Cube.gcode.3mf"), "plateindex": "2"}))
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(notify.call_count, int(not confirmed))
                    self.assertFalse(agent.pending_starts)
                else:
                    self.assertEqual(calls, [])
                    notify.assert_not_called()
                self.assertTrue(agent.supports_upload_directories())

    def test_print_start_does_not_wait_and_status_releases_reservation(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        fresh = {"print_stats": {"state": "standby"}}
        calls, uploads, updates = [], [], []

        def request(method, path, data, **kwargs):
            calls.append(path)
            if path == "/printer/print/start":
                entered.set()
                release.wait(5)
                raise TimeoutError("late response")
            return "ok"

        def upload(*args):
            uploads.append(args)
            return "folder/Cube.gcode.3mf"

        agent.connected, agent.dev_id = True, "printer"
        agent.client = types.SimpleNamespace(status=lambda: fresh, upload=upload, request=request)
        params = types.SimpleNamespace(filename="source.3mf", project_name="Cube",
            plate_index=2, ams_mapping="", task_bed_leveling=False, task_flow_cali=False)
        run = agent._run_print_start
        def worker(*args):
            try:
                run(*args)
            finally:
                done.set()
        with patch.object(agent, "_run_print_start", side_effect=worker), patch.object(
                plugin, "print_source", return_value=(True, {0})), patch.object(plugin, "prepared_zmod_upload", side_effect=lambda path, *args: nullcontext(path)):
            self.assertEqual(agent._job(params, lambda *args: updates.append(args), None, True), plugin.OK)
            self.assertTrue(entered.wait(2))
            self.assertFalse(done.is_set())
            self.assertEqual(updates[-1], (6, 100, "Print start requested"))
            self.assertEqual(agent._job(params, None, None, True), plugin.FAILED)
            self.assertEqual(agent.command_go_home("printer", False, False, 0, True), plugin.FAILED)
            pending = agent.pending_starts["printer"]
            self.assertFalse(agent._confirm_print_start("printer", pending,
                {"print_stats": {"state": "printing", "filename": "other/Cube.gcode"}}))
            fresh["print_stats"] = {"state": "printing", "filename": "3mf_print/folder/Cube_2.gcode"}
            self.assertTrue(agent._confirm_print_start("printer", pending, fresh))
            self.assertFalse(agent.pending_starts)
            self.assertEqual(agent._job(params, None, None, True), plugin.FAILED)
            self.assertEqual(len(uploads), 1)
            # Поздний ответ старой печати не сбрасывает новую резервацию.
            next_pending = {"next.gcode"}
            agent.pending_starts["printer"] = next_pending
            release.set()
            self.assertTrue(done.wait(5))
            self.assertIs(agent.pending_starts["printer"], next_pending)
            self.assertEqual(calls.count("/printer/print/start"), 1)


class MonitorTests(unittest.TestCase):
    def test_monitor_payload(self):
        data = {"print_stats": {"state": "printing", "filename": "PETG/job.gcode",
                                "print_duration": 120, "info": {"current_layer": 4, "total_layer": 20}},
                "virtual_sdcard": {"progress": .25}, "toolhead": {"extruder": "extruder2"},
                "extruder2": {"temperature": 240, "target": 245},
                "fan_generic fanM106": {"speed": .5}, "gcode_move": {"speed_factor": .8},
                "led chamber_led": {"color_data": [[0, 0, 0, 1]]}}
        report = plugin.status_payload(data, {}, metadata={"thumbnails": [
            {"width": 300, "relative_path": ".thumbs/job 300.png"}]}, web_url="http://printer")["print"]
        self.assertEqual(report["mc_percent"], 25)
        self.assertEqual(report["mc_remaining_time"], 6)
        self.assertEqual((report["layer_num"], report["total_layer_num"]), (4, 20))
        self.assertEqual(report["nozzle_temper"], 240)
        self.assertEqual(report["fan_gear"], 128)
        self.assertEqual(report["spd_mag"], 80)
        self.assertEqual(report["lights_report"][0]["mode"], "on")
        self.assertEqual(report["thumbnail_url"], "http://printer/server/files/gcodes/PETG/.thumbs/job%20300.png")

    def test_camera_url(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        self.assertEqual(agent.get_camera_url(), "")
        agent.client = plugin.Moonraker("192.0.2.1", 7125, False)
        agent.connected = True
        self.assertEqual(agent.get_camera_stream_mode(), plugin.pa.CameraStreamMode.HTTP)
        self.assertEqual(agent.get_camera_url(), "http://192.0.2.1/webcam/?action=stream")
        agent.client = plugin.Moonraker("printer", 443, True)
        self.assertEqual(agent.get_camera_stream_mode(), plugin.pa.CameraStreamMode.HTTPS)
        self.assertEqual(agent.get_camera_url(), "https://printer:443/webcam/?action=stream")

    def test_metadata_cache(self):
        client = plugin.Moonraker("localhost", 7125, False)
        with patch.object(client, "request", return_value={"estimated_time": 60}) as request:
            self.assertEqual(client.print_metadata("PETG/job.gcode"), {"estimated_time": 60})
            client.print_metadata("PETG/job.gcode")
            request.assert_called_once()
            client.print_metadata("other.gcode")
            self.assertEqual(request.call_count, 2)
            client.print_metadata("other.gcode", "complete")
            client.print_metadata("other.gcode", "printing")
            self.assertEqual(request.call_count, 3)
            self.assertEqual(client.print_metadata(""), {})

    def test_control_checks_state_and_device(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        data = {"print_stats": {"state": "printing"}, "toolhead": {"homed_axes": "xyz", "extruder": "extruder"}}
        calls = []
        agent.client = types.SimpleNamespace(status=lambda: data,
            request=lambda method, path, body, **kwargs: calls.append((path, body)) or "ok")
        agent.connected, agent.dev_id = True, "printer"

        def run(command):
            self.assertEqual(command(), plugin.OK)
            agent.control_pool.submit(lambda: None).result(timeout=5)

        run(lambda: agent.command_go_home("printer", False, False, 0, True))
        run(lambda: agent.command_axis_control("printer", "X", 1, 10, 600, True, False, 0, True))
        self.assertEqual(agent._control("other", endpoint="pause"), plugin.FAILED)
        with agent.operation_lock:
            self.assertEqual(agent._control("printer", endpoint="pause"), plugin.FAILED)
        run(lambda: agent._control("printer", endpoint="resume"))
        self.assertEqual(calls, [])
        run(lambda: agent.send_message("printer", '{"print":{"command":"pause"}}', 0, 0))
        self.assertEqual(calls[-1][0], "/printer/print/pause")
        data["print_stats"]["state"] = "paused"
        run(lambda: agent.command_go_home("printer", False, False, 0, True))
        self.assertEqual(len(calls), 1)
        run(lambda: agent.command_axis_control("printer", "X", 1, 10, 600, True, False, 0, True))
        self.assertEqual(calls[-1][1]["script"], "_CLIENT_LINEAR_MOVE X=10.000 F=600")
        run(lambda: agent.command_axis_control("printer", "E", 1, 10, 600, True, False, 0, True))
        self.assertEqual(len(calls), 2)
        run(lambda: agent._control("printer", endpoint="resume"))
        self.assertEqual(calls[-1][0], "/printer/print/resume")

    def test_homing_does_not_block_and_rejects_conflicting_commands(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        calls = []
        def request(method, path, body, **kwargs):
            calls.append(body["script"])
            entered.set()
            release.wait(timeout=5)
            return "ok"

        agent.client = types.SimpleNamespace(status=lambda: {"print_stats": {"state": "standby"}},
                                             request=request)
        agent.connected, agent.dev_id = True, "printer"
        self.assertEqual(agent.command_go_home("printer", False, False, 0, True), plugin.OK)
        self.assertTrue(entered.wait(timeout=2))
        self.assertTrue(agent.operation_lock.locked())
        self.assertEqual(agent.command_go_home("printer", False, False, 0, True), plugin.FAILED)
        self.assertEqual(agent.command_set_bed("printer", 50, False, 0, True), plugin.FAILED)
        self.assertEqual(agent.pool.submit(agent.client.status).result(timeout=2)["print_stats"]["state"], "standby")
        release.set()
        agent.control_pool.submit(lambda: None).result(timeout=5)
        self.assertEqual(calls, ["G28"])
        self.assertFalse(agent.operation_lock.locked())

    def test_auto_refill_capability_and_groups(self):
        data = status(16)
        data["zmod_color"]["ifs"] = True
        items = data["zmod_color"]["slots"]
        for item in items:
            item["Material"], item["HEX"] = "PETG", "AABBCC"
        for index in (0, 3, 15):
            items[index]["Material"], items[index]["HEX"] = "PLA", "112233"
        items[2]["hasFilament"] = False
        items[4]["Material"] = "?"
        items[5]["HEX"] = ""
        # AFC не меняет родной критерий поиска аналога.
        data["AFC_stepper lane4"] = {"prep": True, "load": True,
                                    "material": "PLA", "color": "#998877"}
        slots = plugin.read_slots(data)
        for model in plugin.AD5X_MODELS:
            report = plugin.status_payload(data, slots, model)["print"]
            self.assertTrue(report["support_filament_backup"])
            self.assertTrue(report["home_flag"] & (1 << 10))
            self.assertIn((1 << 0) | (1 << 3) | (1 << 15), report["filam_bak"])
            self.assertIn(sum(1 << i for i in (1, 6, 7, 8, 9, 10, 11, 12, 13, 14)),
                          report["filam_bak"])
        data["zmod_color"]["ifs"] = False
        for model in plugin.AD5X_MODELS:
            report = plugin.status_payload(data, slots, model)["print"]
            self.assertFalse(report["support_filament_backup"])
            self.assertFalse(report["home_flag"] & (1 << 10))
            self.assertEqual(report["filam_bak"], [])
        data = status()
        for model in plugin.AUTO_PA_MODELS:
            report = plugin.status_payload(data, plugin.read_slots(data), model)["print"]
            self.assertTrue(report["support_filament_backup"])
            self.assertEqual(report["filam_bak"], [15])
        for model in (plugin.MODEL_IDS["Flashforge Adventurer 5M"],
                      plugin.MODEL_IDS["Flashforge Adventurer 5M Pro"]):
            report = plugin.status_payload({}, {}, model)["print"]
            self.assertFalse(report["support_filament_backup"])
            self.assertEqual(report["filam_bak"], [])

    def test_chamber_heater_objects(self):
        client = plugin.Moonraker("localhost", 7125, False)
        calls = []
        data = {"print_stats": {}, "heater_generic chamber_heater": {"temperature": 42.5, "target": 50},
                "gcode_macro _T_HEATER": {}}

        def request(method, path):
            calls.append(path)
            if path == "/printer/objects/list":
                return {"objects": ["gcode_macro _PRINT_FILE", *data]}
            return {"status": data}

        client.request = request
        self.assertEqual(client.status(), data)
        self.assertIn("heater_generic%20chamber_heater", calls[-1])
        self.assertIn("gcode_macro%20_T_HEATER", calls[-1])

    def test_chamber_heater_status(self):
        data = {"heater_generic chamber_heater": {"temperature": 42.5, "target": 50},
                "gcode_macro _T_HEATER": {}}
        for model in plugin.AUTO_PA_MODELS:
            report = plugin.status_payload(data, {}, model)["print"]
            self.assertTrue(report["support_chamber"])
            self.assertTrue(report["support_chamber_temp_display"])
            self.assertTrue(report["support_chamber_temp_edit"])
            self.assertEqual(report["support_chamber_temp_edit_range"], [0, 65])
            self.assertEqual(report["chamber_temper"], 42.5)
            self.assertEqual(report["ctt"], 50)
        model = plugin.MODEL_IDS["Flashforge Creator 5 Pro"]
        for report in (plugin.status_payload({}, {}, model)["print"],
                       plugin.status_payload(data, {}, plugin.MODEL_IDS["Flashforge AD5X"])["print"]):
            self.assertFalse(report["support_chamber"])
            self.assertFalse(report["support_chamber_temp_edit"])
            self.assertNotIn("chamber_temper", report)
        del data["gcode_macro _T_HEATER"]
        report = plugin.status_payload(data, {}, model)["print"]
        self.assertTrue(report["support_chamber_temp_display"])
        self.assertFalse(report["support_chamber_temp_edit"])

    def test_chamber_heater_commands(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        agent.model = plugin.MODEL_IDS["Flashforge Creator 5 Pro"]
        data = {"print_stats": {"state": "standby"},
                "heater_generic chamber_heater": {"temperature": 42.5, "target": 50},
                "gcode_macro _T_HEATER": {}}
        calls = []
        agent.client = types.SimpleNamespace(status=lambda: data,
            request=lambda method, path, body, **kwargs: calls.append((path, body["script"])) or "ok")
        agent.connected, agent.dev_id = True, "printer"

        def send(temp, dev_id="printer"):
            return agent.send_message(dev_id, json.dumps({"print": {
                "command": "set_ctt", "ctt_val": temp}}), 0, 0)

        for state in ("standby", "printing", "paused"):
            data["print_stats"]["state"] = state
            for temp in (50, 0, 65):
                self.assertEqual(send(temp), plugin.OK)
                agent.control_pool.submit(lambda: None).result(timeout=5)
        for temp in (-1, 66, True, 50.5, "50", None):
            self.assertEqual(send(temp), plugin.FAILED)
        self.assertEqual(send(50, "other"), plugin.FAILED)
        agent.model = plugin.MODEL_IDS["Flashforge AD5X"]
        self.assertEqual(send(50), plugin.OK)
        agent.control_pool.submit(lambda: None).result(timeout=5)
        agent.model = plugin.MODEL_IDS["Flashforge Creator 5 Pro"]
        del data["gcode_macro _T_HEATER"]
        self.assertEqual(send(50), plugin.OK)
        agent.control_pool.submit(lambda: None).result(timeout=5)
        data["gcode_macro _T_HEATER"] = {}
        del data["heater_generic chamber_heater"]
        self.assertEqual(send(50), plugin.OK)
        agent.control_pool.submit(lambda: None).result(timeout=5)
        self.assertEqual(calls, [("/printer/gcode/script", f"_T_HEATER TEMP={temp}")
                                 for temp in (50, 0, 65) * 3])

    def test_chamber_light_commands(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        data = {"print_stats": {"state": "standby"}}
        calls = []
        agent.client = types.SimpleNamespace(status=lambda: data,
            request=lambda method, path, body, **kwargs: calls.append((path, body["script"])) or "ok")
        agent.connected, agent.dev_id = True, "printer"

        def send(mode, node="chamber_light", dev_id="printer"):
            return agent.send_message(dev_id, json.dumps({"system": {
                "command": "ledctrl", "led_node": node, "led_mode": mode}}), 0, 0)

        for state in ("standby", "printing", "paused"):
            data["print_stats"]["state"] = state
            self.assertEqual(send("on"), plugin.OK)
            agent.control_pool.submit(lambda: None).result(timeout=5)
            self.assertEqual(send("off"), plugin.OK)
            agent.control_pool.submit(lambda: None).result(timeout=5)
        self.assertEqual(send("flashing"), plugin.FAILED)
        self.assertEqual(send("on", "chamber_light2"), plugin.FAILED)
        self.assertEqual(send("off", dev_id="other"), plugin.FAILED)
        self.assertEqual(calls, [("/printer/gcode/script", script)
                                 for script in ("LED_ON", "LED_OFF") * 3])

    def test_chamber_light_state(self):
        for white, mode in ((1, "on"), (0, "off")):
            data = {"led chamber_led": {"color_data": [[0, 0, 0, white]]}}
            self.assertEqual(plugin.status_payload(data, {})["print"]["lights_report"],
                             [{"node": "chamber_light", "mode": mode}])

    def test_no_arbitrary_gcode(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        agent.connected, agent.dev_id = True, "printer"
        self.assertEqual(agent.send_message("printer", '{"print":{"command":"gcode_line","param":"G28"}}', 0, 0), plugin.FAILED)


class FilamentControlTests(unittest.TestCase):
    def setUp(self):
        self.agent = plugin.ZModAgent()
        self.addCleanup(self.agent.on_unload)
        self.data = status()
        self.data["print_stats"] = {"state": "standby"}
        self.data["zmod_color"]["active_tool_id"] = 3
        self.calls = []
        self.agent.client = types.SimpleNamespace(status=lambda: self.data,
            request=lambda method, path, body, **kwargs: self.calls.append(body["script"]) or "ok")
        self.agent.connected, self.agent.dev_id = True, "printer"
        self.agent.model = plugin.MODEL_IDS["Flashforge Creator 5 Pro"]

    def message(self, unit, slot, target):
        return self.agent.send_message("printer", json.dumps({"print": {
            "command": "ams_change_filament", "ams_id": unit, "slot_id": slot, "target": target}}), 0, 0)

    def wait_filament(self):
        self.agent.control_pool.submit(lambda: None).result(timeout=5)

    def test_creator_select_load_unload(self):
        for model in ("Flashforge Creator 5", "Flashforge Creator 5 Pro"):
            self.agent.model = plugin.MODEL_IDS[model]
            self.calls.clear()
            self.assertEqual(self.agent.command_ams_select_tray("printer", "3", 0, True), plugin.OK)
            self.wait_filament()
            self.assertEqual(self.message(0, 3, 3), plugin.OK)
            self.wait_filament()
            self.assertEqual(self.message(0, 255, 255), plugin.OK)
            self.wait_filament()
            self.assertEqual(self.message(0, 0, 0), plugin.OK)
            self.wait_filament()
            self.assertEqual(self.calls, ["_T_IN T=3", "_T_IN_ZCOLOR SLOT=4 NAPR=1 HIDE=1",
                                          "_T_OUT", "_T_IN_ZCOLOR SLOT=1 NAPR=1 HIDE=1"])

    def test_ad5x_jacker_slots(self):
        self.agent.model = plugin.MODEL_IDS_26["Flashforge AD5X"]
        self.data["zmod_color"] = status(16)["zmod_color"]
        self.data["zmod_color"]["active_tool_id"] = 11
        self.assertEqual(self.agent.command_ams_select_tray("printer", "11", 0, True), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.message(2, 3, 11), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.message(2, 255, 255), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, ["IN_ZCOLOR SLOT=12 NAPR=0", "IN_ZCOLOR SLOT=12 NAPR=1"])

    def test_reject_busy_invalid_and_unknown_active_slot(self):
        for state in ("printing", "paused", "error"):
            self.data["print_stats"]["state"] = state
            self.assertEqual(self.agent.command_ams_select_tray("printer", "3", 0, True), plugin.OK)
            self.wait_filament()
            self.assertEqual(self.message(0, 3, 3), plugin.OK)
            self.wait_filament()
            self.assertEqual(self.calls, [])
        self.data["print_stats"]["state"] = "standby"
        self.assertEqual(self.message(0, 3, 2), plugin.FAILED)
        self.assertEqual(self.message(255, 0, 0), plugin.FAILED)
        self.assertEqual(self.message(1, 255, 255), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.agent.command_ams_select_tray("printer", "4", 0, True), plugin.OK)
        self.wait_filament()
        for active in (-1, -2, 16):
            self.data["zmod_color"]["active_tool_id"] = active
            self.assertEqual(self.message(0, 255, 255), plugin.OK)
            self.wait_filament()
        self.assertEqual(self.calls, [])

    def test_filament_does_not_wait_and_blocks_conflicting_commands(self):
        started, release, completed = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def request(method, path, body, **kwargs):
            self.calls.append(body["script"])
            started.set()
            release.wait(timeout=5)
            completed.set()
            return "ok"

        self.agent.client.request = request
        self.assertEqual(self.message(0, 3, 3), plugin.OK)
        self.assertTrue(started.wait(timeout=2))
        self.assertFalse(completed.is_set())
        self.assertEqual(self.message(0, 255, 255), plugin.FAILED)
        self.assertEqual(self.agent.command_go_home("printer", False, False, 0, True), plugin.FAILED)
        self.assertIs(self.agent.pool.submit(self.agent.client.status).result(timeout=2), self.data)
        release.set()
        self.wait_filament()
        self.assertTrue(completed.is_set())
        self.assertEqual(self.message(0, 255, 255), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, ["_T_IN_ZCOLOR SLOT=4 NAPR=1 HIDE=1", "_T_OUT"])

    def test_filament_timeout_is_not_retried_and_releases_lock(self):
        def request(method, path, body, **kwargs):
            self.calls.append(body["script"])
            raise TimeoutError("macro timeout")

        self.agent.client.request = request
        self.assertEqual(self.message(0, 3, 3), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, ["_T_IN_ZCOLOR SLOT=4 NAPR=1 HIDE=1"])
        self.assertFalse(self.agent.operation_lock.locked())

    def test_filament_does_not_send_after_disconnect(self):
        def disconnected_status():
            self.agent.disconnect_printer()
            return self.data

        self.agent.client.status = disconnected_status
        self.assertEqual(self.message(0, 3, 3), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, [])
        self.assertFalse(self.agent.operation_lock.locked())

    def test_edit_native_filament_and_creator_palette(self):
        self.data["zmod_color"].update(valid_types=["PLA", "PETG", "SILK"],
                                        hidden_types=[], palette=["FFFFFF", "000000", "FF0000"])
        def request(method, path, body, **kwargs):
            script = body["script"]
            self.calls.append(script)
            self.data["zmod_color"]["slots"][3].update(Material="SILK", HEX="FF0000")
            return "ok"

        self.agent.client.request = request
        payload = {"command": "ams_filament_setting", "ams_id": 0, "slot_id": 3,
                   "tray_id": 3, "tray_type": "PLA Silk", "tray_color": "FE0102FF"}
        self.assertEqual(self.agent.send_message("printer", json.dumps({"print": payload}), 0, 0), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, ["CHANGE_ZCOLOR SLOT=4 TYPE=SILK HEX=FF0000\n"
                                      "RESPOND TYPE=command MSG=action:prompt_end"])

    def test_edit_jacker_slot_and_reject_invalid_settings(self):
        self.agent.model = plugin.MODEL_IDS["Flashforge AD5X"]
        self.data["zmod_color"] = status(16)["zmod_color"]
        self.data["zmod_color"].update(valid_types=["PLA", "PETG"], hidden_types=[])
        def request(method, path, body, **kwargs):
            self.calls.append(body["script"])
            self.data["zmod_color"]["slots"][11].update(Material="PETG", HEX="123456")
            return "ok"
        self.agent.client.request = request
        payload = {"command": "ams_filament_setting", "ams_id": 2, "slot_id": 3,
                   "tray_id": 3, "tray_type": "PETG", "tray_color": "123456FF"}

        def send(**changes):
            return self.agent.send_message("printer", json.dumps({"print": {**payload, **changes}}), 0, 0)

        self.assertEqual(send(tray_color="123"), plugin.FAILED)
        self.assertEqual(send(tray_id=1), plugin.FAILED)
        self.assertEqual(send(cols=["123456FF", "FFFFFFFF"]), plugin.FAILED)
        self.assertEqual(send(tray_type="PETG\\nG28"), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, [])
        self.data["print_stats"]["state"] = "printing"
        self.assertEqual(send(), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, [])
        self.data["print_stats"]["state"] = "standby"
        self.data["AFC_stepper lane12"] = {"spool_id": 7, "material": "PLA"}
        self.assertEqual(send(), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, [])
        del self.data["AFC_stepper lane12"]
        self.assertEqual(send(), plugin.OK)
        self.wait_filament()
        self.assertEqual(self.calls, ["CHANGE_ZCOLOR SLOT=12 TYPE=PETG HEX=123456\n"
                                      "RESPOND TYPE=command MSG=action:prompt_end"])

    def test_refresh_rfid_updates_slot_data_without_motion(self):
        self.agent.slots = plugin.read_slots(self.data)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def fresh_status():
            entered.set()
            release.wait(timeout=5)
            return self.data

        self.agent.client.status = fresh_status
        with patch.object(self.agent, "_publish") as publish:
            self.assertEqual(self.agent.command_ams_refresh_rfid("printer", -1, 3, 0, True), plugin.OK)
            self.assertTrue(entered.wait(timeout=2))
            self.assertEqual(self.agent.command_ams_refresh_rfid("printer", 0, 3, 0, True), plugin.OK)
            self.assertEqual(self.agent.command_ams_refresh_rfid("other", -1, 3, 0, True), plugin.FAILED)
            self.assertEqual(self.agent.command_ams_refresh_rfid("printer", -1, 4, 0, True), plugin.FAILED)
            self.assertEqual(self.agent.command_ams_refresh_rfid("printer", 0, 4, 0, True), plugin.FAILED)
            publish.assert_not_called()
            release.set()
            self.agent.refresh_future.result(timeout=5)
            publish.assert_called_once_with(self.agent.generation, self.data)
            self.assertEqual(self.agent.command_ams_refresh_rfid("printer", 0, 3, 0, True), plugin.OK)
            self.agent.refresh_future.result(timeout=5)
            self.assertEqual(publish.call_count, 2)
        self.assertEqual(self.calls, [])

    def test_active_tray_report(self):
        slots = plugin.read_slots(self.data)
        self.assertEqual(plugin.status_payload(self.data, slots)["print"]["ams"]["tray_now"], "3")
        self.data["zmod_color"]["active_tool_id"] = -1
        self.assertEqual(plugin.status_payload(self.data, slots)["print"]["ams"]["tray_now"], "255")
        self.data["zmod_color"]["active_tool_id"] = -2
        self.assertNotIn("tray_now", plugin.status_payload(self.data, slots)["print"]["ams"])


class PresetTests(unittest.TestCase):
    def setUp(self):
        self.values = {"printer_model": "Flashforge Creator 5", "print_host": "192.0.2.10",
                       "printer_agent": ""}
        self.preset = types.SimpleNamespace(name="My custom C5", is_user=lambda: True,
                                            config_value=self.values.get)
        self.edits = []
        self.tx = types.SimpleNamespace(target_name=self.preset.name,
            set=lambda k, v: self.edits.append((k, v)), commit=lambda: self.edits.append("commit"))
        self.version = "2.5.3"
        self.host = types.SimpleNamespace(app_info=lambda: {"version": self.version},
            preset_bundle=lambda: types.SimpleNamespace(
            current_printer_preset=lambda: self.preset),
            preset=types.SimpleNamespace(printer=types.SimpleNamespace(begin_update=lambda: self.tx)))
        self.host_patch = patch.object(plugin.orca, "host", self.host, create=True)
        self.host_patch.start()
        self.addCleanup(self.host_patch.stop)

    def test_auto_assignment_reads_only_required_profile_fields(self):
        with patch.object(self.preset, "config_value", wraps=self.values.get) as read:
            self.assertIsNotNone(plugin.auto_preset_snapshot())
        self.assertEqual([call.args[0] for call in read.call_args_list],
                         ["printer_model", "print_host", "printer_agent", "printhost_port"])

    def test_inherited_models(self):
        for model, model_id in plugin.MODEL_IDS.items():
            self.values["printer_model"] = model
            self.assertEqual(plugin.auto_preset_snapshot()[1], model)
            self.assertEqual(plugin.printer_model_id(model), model_id)
        self.assertEqual(plugin.printer_model_id("Flashforge Creator 5", "2.5.3"), "Flashforge-Creator-5")
        self.assertEqual(plugin.printer_model_id("Flashforge Creator 5 Pro", "2.5.3"), "Flashforge-Creator-5-Pro")
        for model, model_id in plugin.MODEL_IDS_26.items():
            self.assertEqual(plugin.printer_model_id(model, "2.6.0-dev"), model_id)
            self.assertEqual(plugin.printer_model_id(model_id, "2.5.3"), plugin.MODEL_IDS[model])
            self.assertEqual(plugin.printer_model_id(plugin.MODEL_IDS[model], "2.6.0-dev"), model_id)

    def test_installed_profile_overrides_orca_version(self):
        for version in ("2.5.3", "2.6.0-dev"):
            for ids in (plugin.MODEL_IDS, plugin.MODEL_IDS_26):
                for name, model_id in ids.items():
                    with self.subTest(version=version, model=model_id), tempfile.TemporaryDirectory() as root:
                        directory = os.path.join(root, "Flashforge", "machine")
                        os.makedirs(directory)
                        with open(os.path.join(directory, name + ".json"), "w", encoding="utf-8") as stream:
                            json.dump({"type": "machine_model", "name": name, "model_id": model_id}, stream)
                        preset = types.SimpleNamespace(is_system=True, file=os.path.join(directory, name + " nozzle.json"),
                                                       config_value=lambda key: name)
                        collection = types.SimpleNamespace(size=lambda: 1, preset=lambda index: preset)
                        bundle = types.SimpleNamespace(printers=collection, current_printer_preset=lambda: self.preset)
                        with patch.object(self.host, "preset_bundle", return_value=bundle):
                            self.values["printer_model"] = name
                            self.version = version
                            agent = plugin.ZModAgent()
                            self.addCleanup(agent.on_unload)
                            events = []
                            agent.callbacks["ssdp"] = lambda payload: events.append(json.loads(payload))
                            self.assertTrue(agent.start_discovery(True, False))
                            self.assertEqual(events[-1]["dev_type"], model_id)
                            params = types.SimpleNamespace(host="192.0.2.10", port=7125,
                                use_ssl=False, dev_id="saved")
                            with patch.object(plugin.threading, "Thread"):
                                self.assertEqual(agent.connect_printer(params), plugin.OK)
                            self.assertEqual(agent.model, model_id)

    def test_cache_only_profiles_override_orca_version(self):
        name = "Flashforge Creator 5 Pro"
        for header_size in (20, 24):
            for stamp, ids in ((b"2.4.0.17", plugin.MODEL_IDS),
                               (b"2.4.0.17", plugin.MODEL_IDS_26)):
                with self.subTest(header_size=header_size, stamp=stamp), tempfile.TemporaryDirectory() as root:
                    directory = os.path.join(root, "Flashforge", "machine")
                    os.makedirs(directory)
                    body = (b"\x02\x00\x00\x00" + (10).to_bytes(8, "little") + b"Flashforge"
                            + len(stamp).to_bytes(8, "little") + stamp)
                    with open(os.path.join(root, "Flashforge.opc"), "wb") as stream:
                        fields = (name, name, ids[name])
                        body += b"".join(len(value.encode()).to_bytes(8, "little") + value.encode()
                                         for value in fields)
                        stream.write(b"ZCRO\x02\x00\x00\x00" + bytes(header_size - 8) + body)
                    preset = types.SimpleNamespace(is_system=True, file=os.path.join(directory, name + " nozzle.json"),
                                                   config_value=lambda key: name)
                    collection = types.SimpleNamespace(size=lambda: 1, preset=lambda index: preset)
                    bundle = types.SimpleNamespace(printers=collection)
                    with patch.object(self.host, "preset_bundle", return_value=bundle):
                        self.assertEqual(plugin.installed_model_id(name, "2.5.3"), ids[name])
                        self.assertEqual(plugin.installed_model_id(name, "2.6.0-dev"), ids[name])

    def test_model_identity_on_saved_connection(self):
        for model, model_id in plugin.MODEL_IDS.items():
            with self.subTest(model=model):
                self.values["printer_model"] = model
                agent = plugin.ZModAgent()
                self.addCleanup(agent.on_unload)
                events = []
                for key in ("ssdp", "connect", "printer", "local"):
                    agent.callbacks[key] = lambda *args, key=key: events.append((key, args))
                params = types.SimpleNamespace(host="192.0.2.10", port=7125,
                    use_ssl=False, dev_id="saved-device")
                with patch.object(plugin.threading, "Thread"):
                    self.assertEqual(agent.connect_printer(params), plugin.OK)
                self.assertTrue(agent._publish(agent.generation, status()))
                self.assertEqual([key for key, _ in events], ["ssdp", "connect", "printer", "local"])
                announced = json.loads(events[0][1][0])
                self.assertEqual(announced["dev_id"], "saved-device")
                self.assertEqual(announced["dev_type"], model_id)
                self.assertEqual(announced["dev_ip"], "192.0.2.10:7125")
                self.assertEqual(json.loads(events[-1][1][1])["print"]["printer_type"], model_id)
                agent.send_message("saved-device", '{"pushing":{"command":"pushall"}}', 0, 0)
                self.assertEqual(json.loads(events[-1][1][1])["print"]["printer_type"], model_id)

    def test_discovery_uses_orca_device_id_and_preserves_port(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        events = []
        agent.callbacks["ssdp"] = lambda payload: events.append(json.loads(payload))
        for value, port, dev_id, address in (
                ("192.0.2.10", "", "192.0.2.10", "192.0.2.10:7125"),
                ("192.0.2.10:7125", "", "192.0.2.10:7125", "192.0.2.10:7125"),
                ("192.0.2.10", "8123", "192.0.2.10:8123", "192.0.2.10:8123"),
                ("https://printer:443", "", "printer:443", "https://printer:443")):
            with self.subTest(value=value, port=port):
                self.values.update(print_host=value, printhost_port=port)
                self.assertTrue(agent.start_discovery(True, False))
                self.assertEqual(events[-1]["dev_id"], dev_id)
                self.assertEqual(events[-1]["dev_ip"], address)
                self.assertEqual(events[-1]["dev_type"], plugin.MODEL_IDS["Flashforge Creator 5"])

    def test_discovery_fallback_uses_standard_model_ids(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        events = []
        agent.callbacks["ssdp"] = lambda payload: events.append(json.loads(payload))
        for version in ("2.5.3", "2.6.0-dev"):
            for name, model_id in plugin.MODEL_IDS.items():
                with self.subTest(version=version, model=name):
                    self.version = version
                    self.values["printer_model"] = name
                    self.assertTrue(agent.start_discovery(True, False))
                    self.assertEqual(events[-1]["dev_type"], model_id)

    def test_required_callbacks_are_registered(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        callback = lambda *args: None
        for method, key in (("set_on_subscribe_failure_fn", "subscribe_failure"),
                            ("set_on_message_fn", "message"),
                            ("set_on_user_message_fn", "user_message"),
                            ("set_queue_on_main_fn", "queue_on_main"),
                            ("set_server_callback", "server_error")):
            self.assertEqual(getattr(agent, method)(callback), plugin.OK)
            self.assertIs(agent.callbacks[key], callback)

    def test_connect_uses_separate_preset_port(self):
        self.values["printhost_port"] = "8123"
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        params = types.SimpleNamespace(host="192.0.2.10", port="8123",
            use_ssl=False, dev_id="192.0.2.10:8123")
        with patch.object(plugin.threading, "Thread"):
            self.assertEqual(agent.connect_printer(params), plugin.OK)
        self.assertEqual(agent.client.port, 8123)

    def test_different_endpoint_is_not_assigned_preset_model(self):
        agent = plugin.ZModAgent()
        self.addCleanup(agent.on_unload)
        params = types.SimpleNamespace(host="192.0.2.11", port=7125,
            use_ssl=False, dev_id="other-device")
        self.assertEqual(agent.connect_printer(params), plugin.FAILED)
        self.assertIsNone(agent.client)

    def test_skip_unrelated_and_custom_agent(self):
        self.values["printer_model"] = "Other printer"
        self.assertIsNone(plugin.auto_preset_snapshot())
        self.values["printer_model"] = "Flashforge Creator 5"
        for agent in ("zmod", "custom"):
            self.values["printer_agent"] = agent
            self.assertIsNone(plugin.auto_preset_snapshot())

    def test_skip_system_and_no_host(self):
        self.preset.is_user = lambda: False
        self.assertIsNone(plugin.auto_preset_snapshot())
        self.preset.is_user = lambda: True
        self.values["print_host"] = ""
        self.assertIsNone(plugin.auto_preset_snapshot())

    def test_verify_zmod_before_assignment(self):
        snapshot = plugin.auto_preset_snapshot()
        with patch.object(plugin.Moonraker, "request", return_value={"objects": [
                "gcode_macro ZFLASH", "gcode_macro _PRINT_FILE"]}) as request:
            self.assertTrue(plugin.assign_verified_preset(snapshot, lambda: True))
            request.assert_called_once_with("GET", "/printer/objects/list", timeout=4)
        self.assertEqual(self.edits, [("printer_agent", "zmod"), "commit"])

    def test_stock_printer_is_untouched(self):
        with patch.object(plugin.Moonraker, "request", return_value={"objects": [
                "gcode_macro _PRINT_FILE"]}):
            self.assertFalse(plugin.assign_verified_preset(plugin.auto_preset_snapshot(), lambda: True))
        self.assertEqual(self.edits, [])

    def test_stale_selection_or_target_is_untouched(self):
        snapshot = plugin.auto_preset_snapshot()
        with patch.object(plugin.Moonraker, "request", return_value={"objects": [
                "gcode_macro ZFLASH", "gcode_macro _ZSDCARD_PRINT_FILE"]}):
            self.assertFalse(plugin.assign_verified_preset(snapshot, lambda: False))
            self.values["print_host"] = "192.0.2.11"
            self.assertFalse(plugin.assign_verified_preset(snapshot, lambda: True))
            self.values["print_host"] = "192.0.2.10"
            self.tx.target_name = "Different profile"
            self.assertFalse(plugin.assign_verified_preset(snapshot, lambda: True))
        self.assertEqual(self.edits, [])

    def test_host_parsing(self):
        self.assertEqual(plugin.probe_endpoint("192.0.2.10"), ("192.0.2.10", 7125, False))
        self.assertEqual(plugin.probe_endpoint("https://printer:443"), ("printer", 443, True))
        self.assertEqual(plugin.probe_endpoint("printer:7125", "8123"), ("printer", 8123, False))
        with self.assertRaises(ValueError):
            plugin.probe_endpoint("printer", "65536")
        self.assertEqual(plugin.probe_endpoint("http://[2001:db8::1]:7125"), ("2001:db8::1", 7125, False))
        for value in ("ftp://printer", "http://user:pass@printer", "http://printer/path"):
            with self.assertRaises(ValueError):
                plugin.probe_endpoint(value)


if __name__ == "__main__":
    unittest.main()


class SpoolmanPresetTests(unittest.TestCase):
    def setUp(self):
        self.slots = {
            1: {"loaded": True, "material": "PLA", "color": "112233FF", "spool": 32},
            2: {"loaded": False, "material": "PLA", "color": "112233FF", "spool": 12},
            3: {"loaded": True, "material": "PLA", "color": "445566FF", "spool": "029"},
        }
        self.rows = [("Generic PLA", "PLA", "112233"), ("Generic PLA", "PLA", "445566")]
        self.presets = [("(#032) Scarlet", "PLA"), ("(#29) Blue", "PLA"), ("(#12) Empty", "PLA")]

    def test_map_by_unique_colour_and_material_not_project_index(self):
        self.assertEqual(plugin.spoolman_presets(self.slots, self.rows[::-1], self.presets),
                         {1: "(#29) Blue", 2: "(#032) Scarlet"})

    def test_missing_duplicate_and_wrong_material_are_skipped(self):
        for value in (None, 0, False, "unknown"):
            self.slots[1]["spool"] = value
            self.assertEqual(plugin.spoolman_presets(self.slots, self.rows, self.presets), {2: "(#29) Blue"})
        self.slots[1]["spool"] = 32
        self.assertEqual(plugin.spoolman_presets(self.slots, self.rows,
                         self.presets + [("(#32) duplicate", "PLA")]), {2: "(#29) Blue"})
        self.assertEqual(plugin.spoolman_presets(self.slots, self.rows, [("(#32) PETG", "PETG")]), {})

    def test_ambiguous_colours_and_duplicate_project_slots(self):
        self.slots[3]["color"] = "112233FF"
        self.assertEqual(plugin.spoolman_presets(self.slots, self.rows, self.presets), {})
        self.slots[3]["color"] = "445566FF"
        self.assertEqual(plugin.spoolman_presets(self.slots, self.rows + self.rows[:1], self.presets),
                         {2: "(#29) Blue"})

    def test_native_overwrite_preserves_physical_holes_and_duplicate_colours(self):
        self.slots[3]["color"] = "112233FF"
        rows = [self.rows[0]] * 3
        self.assertEqual(plugin.spoolman_presets(self.slots, rows, self.presets, overwrite=True),
                         {1: "(#032) Scarlet", 3: "(#29) Blue"})
        self.assertEqual(plugin.spoolman_presets(self.slots, rows[:2], self.presets, overwrite=True), {})

    def test_already_selected(self):
        self.rows[0] = ("(#032) Scarlet", "PLA", "112233")
        self.assertEqual(plugin.spoolman_presets(self.slots, self.rows, self.presets), {2: "(#29) Blue"})

    def run_action(self, native=False, answer="yes", sync_result=None, device_name="Z-Mod 192.0.2.10:7125"):
        identity = ("C5", "Flashforge Creator 5", "192.0.2.10", "7125", "zmod", "")
        rows = list(self.rows)
        presets = [types.SimpleNamespace(name=name, is_user=lambda: True, is_visible=True,
                   is_compatible=True, config_value=lambda key, material=material: material)
                   for name, material in self.presets]
        collection = types.SimpleNamespace(size=lambda: len(presets), preset=presets.__getitem__)
        def select(slot, name):
            def commit():
                rows[slot - 1] = (name, rows[slot - 1][1], "FFFFFF" if native else rows[slot - 1][2])
            return types.SimpleNamespace(commit=commit)
        editor = types.SimpleNamespace(begin_update=MagicMock(side_effect=select))
        host = types.SimpleNamespace(preset=types.SimpleNamespace(filament=editor),
            preset_bundle=lambda: types.SimpleNamespace(filaments=collection),
            ui=types.SimpleNamespace(message=MagicMock(return_value=answer)),
            model=lambda: types.SimpleNamespace(object_count=lambda: 1))
        calls = []
        if native:
            def call(name, args=None):
                calls.append((name, args))
                if name == "printer_status":
                    return {"connected": True, "name": device_name}
                if name == "preferences_get":
                    return {"items": [{"key": "sync_ams_filament_mode", "value": "0"}]}
                if name == "filament_sync_ams":
                    return sync_result if sync_result is not None else {"mode": "map", "filaments": [{"filament_slot": i, "preset": row[0], "colour": "#" + row[2]} for i, row in enumerate(rows, 1)]}
                if name == "filament_set_colour":
                    i = args["filament_slot"] - 1
                    rows[i] = (*rows[i][:2], args["colour"][1:])
                    return {"colour": args["colour"]}
                raise AssertionError(name)
            host.tools = types.SimpleNamespace(call=call, list=lambda: [
                {"name": name} for name in ("printer_status", "preferences_get", "filament_sync_ams", "filament_set_colour")])
        with patch.object(plugin.orca, "host", host), \
                patch.object(plugin.orca, "ExecutionResult", types.SimpleNamespace(
                    success=lambda msg: (True, msg), failure=lambda code, msg: (False, msg)), create=True), \
                patch.object(plugin.orca, "PluginResult", types.SimpleNamespace(RecoverableError=1), create=True), \
                patch.object(plugin, "spoolman_project", side_effect=lambda: (identity, list(rows))), \
                patch.object(plugin, "Moonraker"), patch.object(plugin, "read_slots", return_value=self.slots):
            result = plugin.SyncSpoolmanPresets().execute()
        return result, editor.begin_update, calls, rows

    def test_tools_permission_only_on_builds_with_tools(self):
        for native in (False, True):
            host = types.SimpleNamespace()
            if native:
                host.tools = types.SimpleNamespace()
            with self.subTest(native=native), patch.object(plugin.orca, "host", host), \
                    patch.object(plugin.orca, "request_permissions", create=True) as request, \
                    patch.object(plugin.orca, "register_capability", create=True):
                plugin.ZModPlugin().register_capabilities()
                request.assert_called_once()
                self.assertIs(request.call_args.kwargs.get("tools"), True if native else None)
                self.assertTrue(request.call_args.kwargs["threading"])
                self.assertTrue(request.call_args.kwargs["fs_read"])

    def test_map_with_objects_skips_identical_spools(self):
        self.slots[3]["color"] = self.slots[1]["color"]
        result, select, calls, rows = self.run_action(native=True)
        self.assertTrue(result[0], result)
        self.assertEqual(calls[-1], ("filament_sync_ams", {"mode": "map"}))
        select.assert_not_called()
        self.assertEqual(rows, self.rows)

    def test_legacy_manual_uses_no_native_api(self):
        result, select, calls, rows = self.run_action()
        self.assertTrue(result[0], result)
        self.assertEqual(calls, [])
        self.assertEqual(select.call_count, 2)
        self.assertEqual(rows[1], ("(#29) Blue", "PLA", "445566"))

    def test_main_synchronizes_then_restores_colours(self):
        result, select, calls, rows = self.run_action(native=True)
        self.assertTrue(result[0], result)
        self.assertEqual(calls[2], ("filament_sync_ams", {"mode": "map"}))
        self.assertEqual(calls[3], ("filament_set_colour", {"filament_slot": 1, "colour": "#112233"}))
        self.assertEqual(select.call_count, 2)
        self.assertEqual(rows[1], ("(#29) Blue", "PLA", "445566"))

    def test_cancel_wrong_printer_and_pending_sync_do_not_select(self):
        for kwargs in ({"answer": "no"}, {"native": True, "device_name": "other"},
                       {"native": True, "sync_result": {"status": "running", "job": "123"}}):
            with self.subTest(kwargs=kwargs):
                _, select, _, rows = self.run_action(**kwargs)
                select.assert_not_called()
                self.assertEqual(rows, self.rows)

    def test_project_snapshot_uses_worker_safe_model_id_and_project_colours(self):
        printer = types.SimpleNamespace(name="C5", config_value={
            "printer_model": "Flashforge Creator 5", "print_host": "192.0.2.10",
            "printhost_port": "7125", "printer_agent": "zmod"}.get)
        preset = types.SimpleNamespace(config_value=lambda key: "PLA")
        bundle = types.SimpleNamespace(current_printer_preset=lambda: printer,
            current_filament_preset_names=lambda: ["Generic PLA", "Generic PLA"],
            full_config_value=lambda key: '"#112233";#445566',
            filaments=types.SimpleNamespace(find_preset=lambda name: preset))
        host = types.SimpleNamespace(preset_bundle=lambda: bundle,
            model=lambda: types.SimpleNamespace(id=lambda: 42))
        with patch.object(plugin.orca, "host", host):
            identity, rows = plugin.spoolman_project()
        self.assertEqual(identity, ("C5", "Flashforge Creator 5", "192.0.2.10", "7125", "zmod", 42))
        self.assertEqual(rows, self.rows)

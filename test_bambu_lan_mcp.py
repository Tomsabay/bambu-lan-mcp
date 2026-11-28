import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import bambu_lan_mcp as m


class TestBambuLanMCP(unittest.TestCase):
    def test_mqtt_varint_and_packet(self):
        self.assertEqual(m.encode_remaining_length(0), b"\x00")
        self.assertEqual(m.encode_remaining_length(127), b"\x7f")
        self.assertEqual(m.encode_remaining_length(128), b"\x80\x01")
        pkt = m.build_mqtt_packet(0x10, b"abc")
        self.assertEqual(pkt, b"\x10\x03abc")

    def test_ams_mapping_sparse_filament_ids(self):
        # Single filament with id=2 mapped to slot 0 must pad index 0 with -1
        self.assertEqual(m.build_ams_mapping({2: 0}), [-1, 0])
        self.assertEqual(m.build_ams_mapping({1: 0, 2: 1, 4: 3}), [0, 1, -1, 3])
        with self.assertRaises(ValueError):
            m.build_ams_mapping({0: 0})

    def test_preflight_3mf_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "good.gcode.3mf"
            with zipfile.ZipFile(good, "w") as zf:
                zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="2" type="PLA"/></plate></config>')
                zf.writestr("Metadata/plate_1.gcode", "; header\nM140 S60\nM620 S0A\nG28\n")
            rep = m.preflight_3mf(str(good))
            self.assertTrue(rep["ok"], rep)
            self.assertEqual(rep["filament_ids"], [2])
            self.assertEqual(rep["example_ams_mapping"], [-1, 0])

            bad = Path(td) / "bad.gcode.3mf"
            with zipfile.ZipFile(bad, "w") as zf:
                zf.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" type="PLA"/></plate></config>')
                zf.writestr("Metadata/plate_1.gcode", "; broken template\nM140 S35\nG28\n")
            rep2 = m.preflight_3mf(str(bad))
            self.assertFalse(rep2["ok"])
            self.assertEqual(len(rep2["issues"]), 2)

    def test_mcp_jsonrpc_protocol(self):
        init = m.handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "bambu-lan-mcp")
        tools = m.handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in tools["result"]["tools"]]
        self.assertIn("bambu_preflight_3mf", names)
        call = m.handle_mcp_request({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "bambu_build_ams_mapping", "arguments": {"mapping": {"2": 0, "4": 2}}},
        })
        payload = json.loads(call["result"]["content"][0]["text"])
        self.assertEqual(payload["ams_mapping"], [-1, 0, -1, 2])


if __name__ == "__main__":
    unittest.main()

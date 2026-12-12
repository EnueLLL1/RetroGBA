import json
import unittest
from pathlib import Path

import run_tester


class RunTesterTests(unittest.TestCase):
    def test_synthetic_gba_rom_has_valid_header_and_checksum(self) -> None:
        rom = run_tester.build_synthetic_gba_rom("RETROGBA TST")
        self.assertGreaterEqual(len(rom), 192)
        self.assertEqual(rom[0xA0:0xAC], b"RETROGBA TST")
        self.assertEqual(rom[0xB2], 0x96)
        expected_checksum = (-(sum(rom[0xA0:0xBD]) + 0x19)) & 0xFF
        self.assertEqual(rom[0xBD], expected_checksum)

    def test_parse_ui_hierarchy_extracts_clickable_and_text_nodes(self) -> None:
        sample_xml = """UI hierchary dumped to: /dev/tty
        <hierarchy rotation="0">
          <node text="" content-desc="" clickable="false" scrollable="false" bounds="[0,0][1080,2400]">
            <node text="Carregar Jogo (.gba)" content-desc="" clickable="true" scrollable="false" bounds="[100,200][500,300]" />
            <node text="" content-desc="Biblioteca" clickable="true" scrollable="false" bounds="[0,2200][270,2400]" />
          </node>
        </hierarchy>"""
        nodes = run_tester.parse_ui_hierarchy(sample_xml)
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[0]["text"], "Carregar Jogo (.gba)")
        self.assertEqual((nodes[0]["cx"], nodes[0]["cy"]), (300, 250))
        self.assertEqual(nodes[1]["desc"], "Biblioteca")

    def test_parse_agent_response_strips_code_fences(self) -> None:
        raw = '```json\n{"action": "tap", "x": 100, "y": 200, "bugs": []}\n```'
        parsed = run_tester.parse_agent_response(raw)
        self.assertEqual(parsed["action"], "tap")
        self.assertEqual(parsed["x"], 100)

    def test_build_adb_action_commands_clamps_and_sanitizes(self) -> None:
        cmds = run_tester.build_adb_action_commands({"action": "tap", "x": 9999, "y": -50}, 1080, 2400)
        self.assertEqual(cmds, [["shell", "input", "tap", "1079", "0"]])

        key_cmds = run_tester.build_adb_action_commands({"action": "keyevent", "code": "MALICIOUS; rm -rf /"}, 1080, 2400)
        self.assertEqual(key_cmds, [["shell", "input", "keyevent", "KEYCODE_BACK"]])

        text_cmds = run_tester.build_adb_action_commands({"action": "text", "value": "oi mundo; ls"}, 1080, 2400)
        self.assertEqual(text_cmds, [["shell", "input", "text", "oi%smundo%sls"]])

    def test_personas_json_is_valid_and_renders_report(self) -> None:
        personas_file = Path(__file__).with_name("personas.json")
        personas = json.loads(personas_file.read_text(encoding="utf-8"))
        self.assertIn("casual", personas)
        report = run_tester.render_markdown_report(
            "casual",
            personas["casual"],
            "gemini-2.5-flash",
            5,
            [{"severity": "medium", "step": 2, "title": "Texto cortado", "details": "Botão truncado", "screenshot": "step_02.png"}],
            [],
            "Tudo verificado.",
        )
        self.assertIn("Texto cortado", report)
        self.assertIn("`step_02.png`", report)


if __name__ == "__main__":
    unittest.main()

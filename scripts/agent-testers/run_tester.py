#!/usr/bin/env python3
"""
Autonomous exploratory mobile tester for RetroGBA (inspired by mobile-agent-testers).
Zero external dependencies (Python 3 stdlib only). Works on GitHub Actions emulators
and locally on a physical Android phone over ADB, using Gemini Free Tier (GEMINI_API_KEY).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
ALLOWED_KEYEVENTS = {
    "KEYCODE_BACK",
    "KEYCODE_HOME",
    "KEYCODE_ENTER",
    "KEYCODE_DPAD_UP",
    "KEYCODE_DPAD_DOWN",
    "KEYCODE_DPAD_LEFT",
    "KEYCODE_DPAD_RIGHT",
    "KEYCODE_X",
    "KEYCODE_Z",
    "KEYCODE_Q",
    "KEYCODE_W",
    "KEYCODE_SHIFT_LEFT",
}


def build_synthetic_gba_rom(title: str = "RETROGBA TST") -> bytes:
    """Build a valid 4 KB public-domain GBA test ROM that paints Mode 3 green."""
    rom = bytearray(4096)
    # 0x00: ARM branch to 0xC0 (skip 192-byte header)
    struct.pack_into("<I", rom, 0x00, 0xEA00002E)
    # Header metadata
    encoded_title = title.encode("ascii", errors="ignore")[:12].ljust(12, b"\x00")
    rom[0xA0:0xAC] = encoded_title
    rom[0xAC:0xB0] = b"RTGB"
    rom[0xB0:0xB2] = b"00"
    rom[0xB2] = 0x96  # GBA fixed header marker
    # Header complement checksum at 0xBD
    checksum = (-(sum(rom[0xA0:0xBD]) + 0x19)) & 0xFF
    rom[0xBD] = checksum

    # Minimal ARM routine at 0xC0: set DISPCNT = 0x0403 (Mode 3 + BG2), fill VRAM green, loop
    instructions = (
        0xE3A00301,  # mov r0, #0x04000000 (IO)
        0xE3A01B01,  # mov r1, #0x0400
        0xE3811003,  # orr r1, r1, #0x03 -> 0x0403
        0xE1C010B0,  # strh r1, [r0]
        0xE3A02406,  # mov r2, #0x06000000 (VRAM)
        0xE3A03E3E,  # mov r3, #0x03E0 (RGB555 green)
        0xE3A04905,  # mov r4, #0x14000 (80 KB)
        0xE0C230B2,  # loop: strh r3, [r2], #2
        0xE2544002,  # subs r4, r4, #2
        0x1AFFFFFC,  # bne loop
        0xEAFFFFFE,  # b .
    )
    for idx, word in enumerate(instructions):
        struct.pack_into("<I", rom, 0xC0 + idx * 4, word)
    return bytes(rom)


def find_adb(explicit_adb: str | None = None) -> str:
    """Resolve adb binary from flag, PATH, ANDROID_HOME, or local.properties."""
    if explicit_adb:
        return explicit_adb
    in_path = shutil.which("adb")
    if in_path:
        return in_path

    candidates: list[Path] = []
    for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        sdk = os.environ.get(env_key)
        if sdk:
            candidates.append(Path(sdk) / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb"))

    local_props = Path("local.properties")
    if local_props.is_file():
        for line in local_props.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("sdk.dir="):
                raw_dir = line.split("=", 1)[1].strip().replace("\\:", ":").replace("\\\\", "\\")
                candidates.append(Path(raw_dir) / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb"))

    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return "adb"


def parse_ui_hierarchy(xml_text: str, max_nodes: int = 80) -> list[dict[str, Any]]:
    """Extract compact interactive/visible UI elements and center coords from uiautomator XML."""
    start = xml_text.find("<hierarchy")
    if start == -1:
        return []
    try:
        root = ET.fromstring(xml_text[start:])
    except ET.ParseError:
        return []

    nodes: list[dict[str, Any]] = []
    for elem in root.iter("node"):
        text = (elem.attrib.get("text") or "").strip()
        desc = (elem.attrib.get("content-desc") or "").strip()
        clickable = elem.attrib.get("clickable") == "true"
        scrollable = elem.attrib.get("scrollable") == "true"
        bounds = elem.attrib.get("bounds") or ""
        if not (text or desc or clickable or scrollable):
            continue
        match = BOUNDS_RE.match(bounds)
        if not match:
            continue
        x1, y1, x2, y2 = (int(v) for v in match.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        item: dict[str, Any] = {
            "cx": (x1 + x2) // 2,
            "cy": (y1 + y2) // 2,
            "bounds": [x1, y1, x2, y2],
        }
        if text:
            item["text"] = text[:80]
        if desc and desc != text:
            item["desc"] = desc[:80]
        if clickable:
            item["clickable"] = True
        if scrollable:
            item["scrollable"] = True
        nodes.append(item)
        if len(nodes) >= max_nodes:
            break
    return nodes


def parse_agent_response(raw_text: str) -> dict[str, Any]:
    """Parse JSON decision returned by Gemini, tolerating markdown fences if present."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    data = json.loads(cleaned)
    if not isinstance(data, dict) or "action" not in data:
        raise ValueError("Missing 'action' key in model JSON response")
    return data


def build_adb_action_commands(
    decision: dict[str, Any],
    screen_w: int,
    screen_h: int,
) -> list[list[str]]:
    """Translate a validated model decision into safe adb shell argument lists (no shell=True)."""
    action = str(decision.get("action", "wait")).lower().strip()

    def clamp_x(v: Any) -> str:
        return str(max(0, min(screen_w - 1, int(round(float(v))))))

    def clamp_y(v: Any) -> str:
        return str(max(0, min(screen_h - 1, int(round(float(v))))))

    if action == "tap":
        return [["shell", "input", "tap", clamp_x(decision.get("x", 0)), clamp_y(decision.get("y", 0))]]
    if action == "swipe":
        duration = max(100, min(2000, int(decision.get("duration_ms", 300))))
        return [[
            "shell", "input", "swipe",
            clamp_x(decision.get("x1", screen_w // 2)),
            clamp_y(decision.get("y1", screen_h * 3 // 4)),
            clamp_x(decision.get("x2", screen_w // 2)),
            clamp_y(decision.get("y2", screen_h // 4)),
            str(duration),
        ]]
    if action == "text":
        raw = str(decision.get("value", ""))[:64]
        # Safe ASCII subset for adb input text; spaces become %s
        safe = re.sub(r"[^a-zA-Z0-9._:/ -]", "", raw).replace(" ", "%s")
        return [["shell", "input", "text", safe]] if safe else []
    if action == "keyevent":
        code = str(decision.get("code", "KEYCODE_BACK")).upper().strip()
        if code not in ALLOWED_KEYEVENTS:
            code = "KEYCODE_BACK"
        return [["shell", "input", "keyevent", code]]
    if action == "rotate":
        orient = str(decision.get("orientation", "portrait")).lower().strip()
        rot_val = "1" if orient == "landscape" else "0"
        return [
            ["shell", "settings", "put", "system", "accelerometer_rotation", "0"],
            ["shell", "settings", "put", "system", "user_rotation", rot_val],
        ]
    return []


class AdbClient:
    def __init__(self, adb_bin: str, serial: str | None = None) -> None:
        self.base = [adb_bin] + (["-s", serial] if serial else [])

    def run(self, args: list[str], timeout: int = 30, text: bool = True) -> subprocess.CompletedProcess[Any]:
        return subprocess.run(
            self.base + args,
            capture_output=True,
            text=text,
            timeout=timeout,
            check=False,
        )

    def screen_size(self) -> tuple[int, int]:
        res = self.run(["shell", "wm", "size"])
        m = re.search(r"(\d+)x(\d+)", res.stdout or "")
        if m:
            return int(m.group(1)), int(m.group(2))
        return 1080, 2400

    def screenshot(self, dest: Path) -> bytes:
        res = self.run(["exec-out", "screencap", "-p"], timeout=20, text=False)
        data = res.stdout or b""
        if data:
            dest.write_bytes(data)
        return data

    def dump_ui(self) -> list[dict[str, Any]]:
        res = self.run(["exec-out", "uiautomator", "dump", "/dev/tty"], timeout=20)
        return parse_ui_hierarchy(res.stdout or "")

    def is_app_running(self, app_id: str) -> bool:
        res = self.run(["shell", "pidof", app_id], timeout=10)
        return bool((res.stdout or "").strip())

    def apply_persona_device_setup(self, setup: dict[str, Any]) -> None:
        font_scale = setup.get("font_scale")
        if font_scale is not None:
            self.run(["shell", "settings", "put", "system", "font_scale", str(font_scale)])
        dark_mode = setup.get("dark_mode")
        if dark_mode is not None:
            self.run(["shell", "cmd", "uimode", "night", "yes" if dark_mode else "no"])
        orientation = setup.get("orientation")
        if orientation in ("portrait", "landscape"):
            rot = "1" if orientation == "landscape" else "0"
            self.run(["shell", "settings", "put", "system", "accelerometer_rotation", "0"])
            self.run(["shell", "settings", "put", "system", "user_rotation", rot])

    def launch_app(self, app_id: str) -> None:
        self.run(["shell", "monkey", "-p", app_id, "-c", "android.intent.category.LAUNCHER", "1"])


def call_gemini(
    api_key: str,
    model: str,
    prompt: str,
    screenshot_png: bytes,
    max_retries: int = 4,
) -> dict[str, Any]:
    """Call Gemini REST API with image + text, using header auth and 429 exponential backoff."""
    url = GEMINI_ENDPOINT.format(model=model)
    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {
                    "inline_data": {
                        "mime_type": "image/png",
                        "data": base64.b64encode(screenshot_png).decode("ascii"),
                    }
                },
            ]
        }],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    body = json.dumps(payload).encode("utf-8")
    # Pass API key via header so it never leaks in URLs or exception tracebacks.
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    last_err: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                resp_json = json.loads(resp.read().decode("utf-8"))
            text = resp_json["candidates"][0]["content"]["parts"][0]["text"]
            return parse_agent_response(text)
        except urllib.error.HTTPError as err:
            last_err = err
            if err.code in (429, 500, 503) and attempt < max_retries - 1:
                wait_s = 10 * (2 ** attempt)
                print(f"[retry] Gemini HTTP {err.code}; aguardando {wait_s}s...", flush=True)
                time.sleep(wait_s)
                continue
            detail = err.read().decode("utf-8", errors="ignore")[:300]
            raise RuntimeError(f"Gemini HTTP {err.code}: {detail}") from err
        except (urllib.error.URLError, KeyError, IndexError, ValueError) as err:
            last_err = err
            if attempt < max_retries - 1:
                time.sleep(5)
                continue
            raise RuntimeError(f"Falha ao consultar Gemini: {err}") from err
    raise RuntimeError(f"Gemini falhou após {max_retries} tentativas: {last_err}")


def build_prompt(
    persona: dict[str, Any],
    app_id: str,
    step: int,
    max_steps: int,
    screen_w: int,
    screen_h: int,
    ui_nodes: list[dict[str, Any]],
    history: list[dict[str, Any]],
) -> str:
    recent = history[-6:]
    return (
        f"Você é um testador exploratório autônomo de aplicativos Android.\n"
        f"Persona: {persona['name']} — {persona['description']}\n"
        f"Objetivo: {persona['goal']}\n"
        f"App alvo: {app_id} | Passo {step}/{max_steps} | Tela: {screen_w}x{screen_h}\n\n"
        f"Elementos UI detectados (use cx/cy como referência de toque):\n"
        f"{json.dumps(ui_nodes, ensure_ascii=False)}\n\n"
        f"Últimas ações:\n{json.dumps(recent, ensure_ascii=False)}\n\n"
        "Analise o screenshot + elementos UI e responda APENAS um objeto JSON com o formato:\n"
        "{\n"
        '  "observation": "o que você vê na tela atual (1 frase)",\n'
        '  "action": "tap" | "swipe" | "text" | "keyevent" | "rotate" | "wait" | "done",\n'
        '  "x": 540, "y": 1200,\n'
        '  "x1": 540, "y1": 1600, "x2": 540, "y2": 600, "duration_ms": 300,\n'
        '  "value": "texto para digitar",\n'
        '  "code": "KEYCODE_BACK",\n'
        '  "orientation": "portrait" | "landscape",\n'
        '  "reason": "por que esta ação ajuda no objetivo",\n'
        '  "bugs": [\n'
        '    {"severity": "high"|"medium"|"low", "title": "título curto", "details": "descrição objetiva do bug visual/funcional"}\n'
        "  ],\n"
        '  "summary": "preencha somente quando action=done"\n'
        "}\n"
        "Regras: reporte em 'bugs' SOMENTE problemas reais observáveis (texto cortado, sobreposição, crash, botão que não responde, erro de contraste/layout). Não invente bugs."
    )


def render_markdown_report(
    persona_id: str,
    persona: dict[str, Any],
    model: str,
    steps_run: int,
    bugs: list[dict[str, Any]],
    crashes: list[str],
    summary: str,
) -> str:
    lines = [
        f"# Relatório de Teste — {persona['name']} (`{persona_id}`)",
        "",
        f"- **Modelo:** `{model}`",
        f"- **Passos executados:** {steps_run}",
        f"- **Crashes detectados:** {len(crashes)}",
        f"- **Bugs reportados pelo agente:** {len(bugs)}",
        "",
        "## Resumo",
        summary or "Exploração concluída.",
        "",
    ]
    if crashes:
        lines.append("## Crashes")
        for crash in crashes:
            lines.append(f"- {crash}")
        lines.append("")

    lines.append("## Bugs Encontrados")
    if not bugs:
        lines.append("_Nenhum bug reportado nesta rodada._")
    else:
        lines.append("| Severidade | Passo | Título | Detalhes | Screenshot |")
        lines.append("| :--- | :---: | :--- | :--- | :--- |")
        for bug in bugs:
            sev = str(bug.get("severity", "medium")).upper()
            step = bug.get("step", "-")
            title = str(bug.get("title", "")).replace("|", "/")
            details = str(bug.get("details", "")).replace("|", "/")
            shot = bug.get("screenshot", "-")
            lines.append(f"| {sev} | {step} | {title} | {details} | `{shot}` |")
    lines.append("")
    return "\n".join(lines)


def run_session(args: argparse.Namespace) -> int:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("ERRO: defina a variável de ambiente GEMINI_API_KEY.", file=sys.stderr)
        return 2

    personas_path = Path(args.personas_file)
    personas = json.loads(personas_path.read_text(encoding="utf-8"))
    if args.persona not in personas:
        print(f"ERRO: persona '{args.persona}' não encontrada em {personas_path}.", file=sys.stderr)
        return 2
    persona = personas[args.persona]

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    adb = AdbClient(find_adb(args.adb), serial=args.serial)

    if args.push_test_rom:
        rom_local = out_dir / "retrogba_test.gba"
        rom_local.write_bytes(build_synthetic_gba_rom())
        adb.run(["push", str(rom_local), "/sdcard/Download/retrogba_test.gba"])
        adb.run([
            "shell", "am", "broadcast",
            "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
            "-d", "file:///sdcard/Download/retrogba_test.gba",
        ])

    adb.apply_persona_device_setup(persona.get("device_setup", {}))
    adb.run(["logcat", "-c"])
    adb.launch_app(args.app_id)
    time.sleep(3)

    history: list[dict[str, Any]] = []
    bugs: list[dict[str, Any]] = []
    crashes: list[str] = []
    final_summary = ""
    steps_run = 0

    for step in range(1, args.max_steps + 1):
        steps_run = step
        screen_w, screen_h = adb.screen_size()
        shot_name = f"step_{step:02d}.png"
        shot_path = out_dir / shot_name
        png_bytes = adb.screenshot(shot_path)
        if not png_bytes:
            print(f"[step {step}] Falha ao capturar screenshot via adb.", file=sys.stderr)
            break

        ui_nodes = adb.dump_ui()
        prompt = build_prompt(persona, args.app_id, step, args.max_steps, screen_w, screen_h, ui_nodes, history)
        decision = call_gemini(api_key, args.model, prompt, png_bytes)

        for bug in decision.get("bugs") or []:
            if isinstance(bug, dict) and bug.get("title"):
                bugs.append({
                    "severity": bug.get("severity", "medium"),
                    "title": bug.get("title", ""),
                    "details": bug.get("details", ""),
                    "step": step,
                    "screenshot": shot_name,
                })

        action = str(decision.get("action", "wait")).lower().strip()
        history.append({
            "step": step,
            "action": action,
            "observation": decision.get("observation", ""),
            "reason": decision.get("reason", ""),
        })
        print(f"[{args.persona}] step {step}/{args.max_steps}: {action} — {decision.get('reason', '')}", flush=True)

        if action == "done":
            final_summary = str(decision.get("summary") or decision.get("observation") or "")
            break

        for cmd in build_adb_action_commands(decision, screen_w, screen_h):
            adb.run(cmd)

        time.sleep(max(1.5, float(args.step_delay)))

        if not adb.is_app_running(args.app_id):
            crashes.append(f"Processo `{args.app_id}` não estava rodando após o passo {step} ({action}).")
            adb.launch_app(args.app_id)
            time.sleep(2)

    # Save logcat excerpt and final reports
    logcat = adb.run(["logcat", "-d", "-v", "time", "*:W"], timeout=20).stdout or ""
    (out_dir / "logcat.txt").write_text(logcat[-200_000:], encoding="utf-8")
    (out_dir / "trace.json").write_text(
        json.dumps({"persona": args.persona, "history": history, "bugs": bugs, "crashes": crashes}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    report_md = render_markdown_report(args.persona, persona, args.model, steps_run, bugs, crashes, final_summary)
    (out_dir / "report.md").write_text(report_md, encoding="utf-8")
    print(f"[{args.persona}] Concluído: {len(bugs)} bug(s), {len(crashes)} crash(es). Relatório em {out_dir / 'report.md'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Agente testador exploratório Android para RetroGBA")
    parser.add_argument("--persona", required=True, help="ID da persona em personas.json")
    parser.add_argument("--personas-file", default=str(Path(__file__).with_name("personas.json")))
    parser.add_argument("--app-id", default="com.retro.gba")
    parser.add_argument("--model", default="gemini-2.5-flash")
    parser.add_argument("--max-steps", type=int, default=12)
    parser.add_argument("--step-delay", type=float, default=6.0, help="Pausa (s) entre passos para respeitar Free Tier")
    parser.add_argument("--output", default="agent-results")
    parser.add_argument("--adb", default=None, help="Caminho explícito do binário adb")
    parser.add_argument("--serial", default=None, help="Serial do dispositivo ADB (opcional)")
    parser.add_argument("--push-test-rom", action="store_true", help="Gera e envia retrogba_test.gba para /sdcard/Download")
    args = parser.parse_args()
    return run_session(args)


if __name__ == "__main__":
    raise SystemExit(main())

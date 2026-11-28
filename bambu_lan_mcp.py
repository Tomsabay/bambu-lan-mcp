#!/usr/bin/env python3
"""bambu-lan-mcp: Zero-dependency Local LAN MCP Server & CLI for Bambu Lab 3D Printers.

Features:
- Pure Python 3 stdlib bare MQTT 3.1.1 over TLS (no paho-mqtt, no cloud account)
- Chamber camera JPEG snapshot over port 6000 TLS for visual bed-clearance preflight
- Deterministic preflight validators for 3MF/G-code:
  1. ams_mapping filament-ID alignment guard (prevents silent empty-extrusion prints)
  2. M620 filament-load sequence & bed-type temperature guard
- Strictly configured via environment variables (BAMBU_HOST, BAMBU_SERIAL, BAMBU_ACCESS_CODE).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import ssl
import struct
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any


# ─────────────────────────────────────────────────────────────────────────────
# Environment / Configuration (never hardcoded)
# ─────────────────────────────────────────────────────────────────────────────

def load_config() -> tuple[str, str, str]:
    host = os.environ.get("BAMBU_HOST", "").strip()
    serial = os.environ.get("BAMBU_SERIAL", "").strip()
    code = os.environ.get("BAMBU_ACCESS_CODE", "").strip()
    if not host or not serial or not code:
        raise ValueError(
            "Missing printer credentials in environment. Set BAMBU_HOST, BAMBU_SERIAL, and BAMBU_ACCESS_CODE."
        )
    return host, serial, code


# ─────────────────────────────────────────────────────────────────────────────
# Pure-stdlib MQTT 3.1.1 helpers
# ─────────────────────────────────────────────────────────────────────────────

def encode_mqtt_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def encode_remaining_length(length: int) -> bytes:
    if length < 0:
        raise ValueError("MQTT remaining length must be non-negative")
    out = bytearray()
    n = length
    while True:
        digit = n % 128
        n //= 128
        if n > 0:
            digit |= 0x80
        out.append(digit)
        if n == 0:
            break
    return bytes(out)


def build_mqtt_packet(packet_type: int, body: bytes) -> bytes:
    return bytes([packet_type]) + encode_remaining_length(len(body)) + body


def read_mqtt_packet(sock: ssl.SSLSocket) -> tuple[int | None, bytes | None]:
    header = sock.recv(1)
    if not header:
        return None, None
    multiplier, remaining = 1, 0
    while True:
        nxt = sock.recv(1)
        if not nxt:
            return None, None
        b = nxt[0]
        remaining += (b & 127) * multiplier
        multiplier *= 128
        if not (b & 128):
            break
    body = bytearray()
    while len(body) < remaining:
        chunk = sock.recv(remaining - len(body))
        if not chunk:
            break
        body.extend(chunk)
    return header[0], bytes(body)


def fetch_printer_status(host: str, serial: str, code: str, wait_sec: float = 8.0) -> dict[str, Any]:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection((host, 8883), timeout=10)
    sock = ctx.wrap_socket(raw)
    try:
        connect_body = (
            encode_mqtt_string("MQTT")
            + bytes([4, 0xC2])
            + struct.pack(">H", 60)
            + encode_mqtt_string("bambu-lan-mcp")
            + encode_mqtt_string("bblp")
            + encode_mqtt_string(code)
        )
        sock.sendall(build_mqtt_packet(0x10, connect_body))
        pkt_type, body = read_mqtt_packet(sock)
        if pkt_type != 0x20 or not body or len(body) < 2 or body[1] != 0:
            raise RuntimeError(f"MQTT CONNACK rejected: type={pkt_type} body={body!r}")

        sub_body = struct.pack(">H", 1) + encode_mqtt_string(f"device/{serial}/report") + b"\x00"
        sock.sendall(build_mqtt_packet(0x82, sub_body))
        read_mqtt_packet(sock)

        req_payload = json.dumps({"pushing": {"command": "pushall"}}).encode("utf-8")
        sock.sendall(build_mqtt_packet(0x30, encode_mqtt_string(f"device/{serial}/request") + req_payload))

        sock.settimeout(wait_sec)
        merged: dict[str, Any] = {}
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            try:
                t, b = read_mqtt_packet(sock)
            except socket.timeout:
                break
            if t is None or b is None:
                break
            if (t >> 4) == 3 and len(b) >= 2:
                topic_len = struct.unpack(">H", b[:2])[0]
                payload = b[2 + topic_len :]
                try:
                    msg = json.loads(payload.decode("utf-8", "ignore"))
                except Exception:
                    continue
                pr = msg.get("print", {})
                if isinstance(pr, dict):
                    merged.update(pr)
                    if "gcode_state" in pr and "ams" in pr:
                        break
    finally:
        sock.close()

    ams_root = merged.get("ams", {}) if isinstance(merged.get("ams"), dict) else {}
    trays = []
    for unit in ams_root.get("ams", []) or []:
        for tr in unit.get("tray", []) or []:
            trays.append({
                "id": tr.get("id"),
                "type": tr.get("tray_type"),
                "color": tr.get("tray_color"),
                "remain_pct": tr.get("remain"),
            })
    return {
        "gcode_state": merged.get("gcode_state"),
        "progress_pct": merged.get("mc_percent"),
        "remaining_min": merged.get("mc_remaining_time"),
        "layer": merged.get("layer_num"),
        "total_layers": merged.get("total_layer_num"),
        "nozzle_temp_c": merged.get("nozzle_temper"),
        "bed_temp_c": merged.get("bed_temper"),
        "chamber_temp_c": merged.get("chamber_temper"),
        "tray_now": ams_root.get("tray_now"),
        "tray_tar": ams_root.get("tray_tar"),
        "print_error": merged.get("print_error"),
        "subtask_name": merged.get("subtask_name"),
        "hms": merged.get("hms"),
        "ams_trays": trays,
    }


def grab_chamber_snapshot(host: str, code: str, output_path: str, timeout_sec: float = 15.0) -> dict[str, Any]:
    auth = (
        struct.pack("<IIII", 0x40, 0x3000, 0, 0)
        + b"bblp".ljust(32, b"\x00")
        + code.encode("utf-8").ljust(32, b"\x00")
    )
    if len(auth) != 80:
        raise ValueError("Invalid Bambu camera auth packet length")

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection((host, 6000), timeout=10)
    sock = ctx.wrap_socket(raw)
    try:
        sock.sendall(auth)
        sock.settimeout(timeout_sec)
        buf = bytearray()
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if len(buf) < 16:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                continue
            frame_len = struct.unpack("<I", buf[:4])[0]
            while len(buf) < 16 + frame_len:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
            if len(buf) < 16 + frame_len:
                break
            frame = bytes(buf[16 : 16 + frame_len])
            if frame[:2] == b"\xff\xd8":
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                Path(output_path).write_bytes(frame)
                return {"ok": True, "path": output_path, "bytes": len(frame)}
            del buf[: 16 + frame_len]
    finally:
        sock.close()
    return {"ok": False, "error": f"No JPEG frame received within {timeout_sec}s"}


# ─────────────────────────────────────────────────────────────────────────────
# Deterministic Preflight Validators (works offline — zero hardware needed!)
# ─────────────────────────────────────────────────────────────────────────────

def build_ams_mapping(filament_id_to_slot: dict[int, int]) -> list[int]:
    """Build 1-indexed filament-ID aligned ams_mapping with -1 holes.

    Bambu firmware maps ams_mapping[filament_id - 1] -> physical AMS slot (0-based).
    Passing a dense list like [0] when slice_info.config uses filament id=2 causes
    the printer to ignore the mapping and stall/print air.
    """
    if not filament_id_to_slot:
        return []
    max_id = max(filament_id_to_slot.keys())
    if min(filament_id_to_slot.keys()) < 1:
        raise ValueError("filament IDs in Bambu slice_info.config are 1-indexed (>= 1)")
    mapping = [-1] * max_id
    for fid, slot in filament_id_to_slot.items():
        if slot < -1 or slot > 15:
            raise ValueError(f"AMS slot out of range for filament {fid}: {slot}")
        mapping[fid - 1] = slot
    return mapping


def preflight_3mf(path: str, expected_bed_min_c: int = 45) -> dict[str, Any]:
    """Inspect a sliced .gcode.3mf before sending to printer.

    Checks:
    1. Extracts real <filament id="..."> IDs from Metadata/slice_info.config
    2. Verifies M620 filament-load sequence exists in plate_1.gcode startup block
    3. Checks bed temperature (M140/M190) against expected_bed_min_c (catches 35C Cool Plate trap)
    """
    p = Path(path)
    if not p.exists():
        return {"ok": False, "error": f"File not found: {path}"}

    issues: list[str] = []
    filament_ids: list[int] = []
    has_m620 = False
    bed_temps: list[int] = []
    gcode_member = None

    with zipfile.ZipFile(p, "r") as zf:
        names = zf.namelist()
        if "Metadata/slice_info.config" in names:
            xml_raw = zf.read("Metadata/slice_info.config").decode("utf-8", "ignore")
            try:
                root = ET.fromstring(xml_raw)
                for el in root.iter("filament"):
                    fid = el.attrib.get("id")
                    if fid and fid.isdigit():
                        filament_ids.append(int(fid))
            except ET.ParseError as e:
                issues.append(f"Failed to parse Metadata/slice_info.config: {e}")
        else:
            issues.append("Missing Metadata/slice_info.config (is this a sliced .gcode.3mf?)")

        gcode_candidates = [n for n in names if n.startswith("Metadata/plate_") and n.endswith(".gcode")]
        if gcode_candidates:
            gcode_member = sorted(gcode_candidates)[0]
            head = zf.read(gcode_member)[:65536].decode("utf-8", "ignore")
            has_m620 = bool(re.search(r"(?m)^\s*M620\b", head))
            if not has_m620:
                issues.append("Startup G-code is missing M620 AMS load sequence (risk of dry/air print!)")
            for m in re.finditer(r"(?m)^\s*M(?:140|190)\s+S(\d+)", head):
                bed_temps.append(int(m.group(1)))
            max_bed = max(bed_temps) if bed_temps else 0
            if max_bed < expected_bed_min_c:
                issues.append(
                    f"Startup bed temp {max_bed}°C < {expected_bed_min_c}°C (check Textured PEI Plate profile)"
                )
        else:
            issues.append("No Metadata/plate_*.gcode found inside 3MF archive")

    filament_ids = sorted(set(filament_ids))
    recommended_mapping = (
        build_ams_mapping({fid: idx for idx, fid in enumerate(filament_ids)})
        if filament_ids
        else []
    )
    return {
        "ok": len(issues) == 0,
        "file": str(p),
        "gcode_member": gcode_member,
        "filament_ids": filament_ids,
        "has_m620": has_m620,
        "bed_temps_c": bed_temps,
        "example_ams_mapping": recommended_mapping,
        "issues": issues,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Minimal MCP stdio JSON-RPC 2.0 Server (zero external SDK dependency)
# ─────────────────────────────────────────────────────────────────────────────

MCP_TOOLS = [
    {
        "name": "bambu_get_status",
        "description": "Read live local LAN status (temps, progress, AMS trays, HMS errors) from a Bambu Lab printer over TLS MQTT.",
        "inputSchema": {
            "type": "object",
            "properties": {"wait_sec": {"type": "number", "default": 8.0}},
        },
    },
    {
        "name": "bambu_grab_camera",
        "description": "Capture a JPEG frame from the printer chamber camera (port 6000 TLS) to verify the build plate is clear before printing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "output_path": {"type": "string", "description": "Local path to save the JPEG snapshot"}
            },
            "required": ["output_path"],
        },
    },
    {
        "name": "bambu_preflight_3mf",
        "description": "Offline safety check on a sliced .gcode.3mf: extracts real filament IDs for ams_mapping, checks M620 load command, and verifies bed temp.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "expected_bed_min_c": {"type": "integer", "default": 45},
            },
            "required": ["path"],
        },
    },
    {
        "name": "bambu_build_ams_mapping",
        "description": "Generate a filament-ID-aligned ams_mapping array with -1 holes from a {filament_id: physical_slot} map.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mapping": {
                    "type": "object",
                    "description": "Object mapping 1-indexed filament ID strings (e.g. '2') to 0-indexed AMS slots (0..3).",
                }
            },
            "required": ["mapping"],
        },
    },
]


def handle_mcp_request(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "bambu-lan-mcp", "version": "0.1.0"},
            },
        }
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "bambu_get_status":
                host, serial, code = load_config()
                res = fetch_printer_status(host, serial, code, float(args.get("wait_sec", 8.0)))
            elif name == "bambu_grab_camera":
                host, _, code = load_config()
                res = grab_chamber_snapshot(host, code, args["output_path"])
            elif name == "bambu_preflight_3mf":
                res = preflight_3mf(args["path"], int(args.get("expected_bed_min_c", 45)))
            elif name == "bambu_build_ams_mapping":
                raw_map = {int(k): int(v) for k, v in (args.get("mapping") or {}).items()}
                res = {"ams_mapping": build_ams_mapping(raw_map)}
            else:
                raise ValueError(f"Unknown tool: {name}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]},
            }
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve_stdio() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_mcp_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def main() -> None:
    parser = argparse.ArgumentParser(description="bambu-lan-mcp: Local LAN MCP server & CLI for Bambu Lab printers")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="Run MCP server over stdio")
    sub.add_parser("status", help="Query printer status via BAMBU_* env vars")
    p_cam = sub.add_parser("camera", help="Grab chamber JPEG frame")
    p_cam.add_argument("--out", default="/tmp/bambu_chamber.jpg")
    p_pre = sub.add_parser("preflight", help="Validate sliced .gcode.3mf for M620, bed temp & filament IDs")
    p_pre.add_argument("file")
    p_pre.add_argument("--min-bed", type=int, default=45)
    args = parser.parse_args()

    if args.cmd in (None, "serve"):
        serve_stdio()
    elif args.cmd == "status":
        host, serial, code = load_config()
        print(json.dumps(fetch_printer_status(host, serial, code), ensure_ascii=False, indent=2))
    elif args.cmd == "camera":
        host, _, code = load_config()
        print(json.dumps(grab_chamber_snapshot(host, code, args.out), ensure_ascii=False, indent=2))
    elif args.cmd == "preflight":
        print(json.dumps(preflight_3mf(args.file, args.min_bed), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

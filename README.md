# bambu-lan-mcp

**Zero-dependency Local LAN MCP Server & CLI for Bambu Lab 3D Printers (P1S / X1C / A1 / P1P) — with Chamber Camera Preflight & `ams_mapping` Anti-Air-Print Guard.**

Connect **Claude Code**, **Codex CLI**, **Cursor**, or any MCP client directly to your Bambu Lab printer over your local network — **no `paho-mqtt`, no Bambu Cloud account, pure Python 3 stdlib**.

---

## Why `bambu-lan-mcp`?

Most Bambu scripts either depend on cloud relays or silently break on real prints. `bambu-lan-mcp` encodes three hard-won hardware safety checks straight into MCP tools:

1. **Pure-stdlib TLS MQTT 3.1.1 Status Reader (`bambu_get_status`)**: Reads nozzle/bed/chamber temps, layer progress, HMS alerts, active tray (`tray_now` / `tray_tar`), and every AMS slot color/material/remaining % with zero third-party packages.
2. **Chamber Camera Visual Bed-Clearance Check (`bambu_grab_camera`)**: Authenticates directly to port `6000` TLS (80-byte binary header) and saves a live JPEG frame so your AI agent can visually verify the build plate is empty before starting a print.
3. **Offline `.gcode.3mf` Preflight & `ams_mapping` Guard (`bambu_preflight_3mf`, `bambu_build_ams_mapping`)**:
   - Extracts actual 1-indexed `<filament id="...">` entries from `Metadata/slice_info.config` and builds sparse `-1`-padded `ams_mapping` arrays (e.g. `{2: 0} -> [-1, 0]`) — preventing the notorious silent empty-extrusion bug when MakerWorld 3MF files pin extruder `2`.
   - Verifies the startup G-code includes `M620` filament-load commands and meets minimum bed temperature (catching the silent 35°C Cool Plate default trap on Textured PEI plates).

---

## Quick Start

### 1. Set Environment Variables (never commit credentials)

```bash
export BAMBU_HOST="192.168.1.100"       # Printer LAN IP
export BAMBU_SERIAL="01P00A000000000"   # Printer Serial Number
export BAMBU_ACCESS_CODE="12345678"     # Printer LAN Access Code
```

### 2. Run via CLI

```bash
# Offline safety check on any sliced .gcode.3mf (no printer required)
python3 bambu_lan_mcp.py preflight path/to/plate.gcode.3mf

# Live printer & AMS status
python3 bambu_lan_mcp.py status

# Grab chamber camera JPEG snapshot
python3 bambu_lan_mcp.py camera --out /tmp/bed_check.jpg
```

### 3. Add to Claude Code / Cursor / Codex MCP Config

```json
{
  "mcpServers": {
    "bambu-lan": {
      "command": "python3",
      "args": ["/path/to/bambu-lan-mcp/bambu_lan_mcp.py", "serve"],
      "env": {
        "BAMBU_HOST": "192.168.1.100",
        "BAMBU_SERIAL": "01P00A000000000",
        "BAMBU_ACCESS_CODE": "12345678"
      }
    }
  }
}
```

---

## Available MCP Tools

| Tool | Network Needed? | What It Does |
|---|---|---|
| `bambu_get_status` | LAN (`8883/TLS`) | Live temps, progress, layer count, HMS errors, and AMS tray inventory |
| `bambu_grab_camera` | LAN (`6000/TLS`) | Captures chamber JPEG snapshot for visual build-plate inspection |
| `bambu_preflight_3mf` | **Offline** | Validates `slice_info.config` filament IDs, `M620` load block, and bed temperature |
| `bambu_build_ams_mapping` | **Offline** | Builds firmware-correct 1-indexed `ams_mapping` with `-1` holes |

---

## Run Tests

```bash
python3 -m unittest -v test_bambu_lan_mcp.py
```

---

## Custom Print-Farm Automation & Native macOS Copilot

Need multi-printer LAN fleet monitoring, automated parametric CadQuery → Bambu Studio CLI slicing pipelines, or early access to our native macOS SwiftUI **BambuAICopilot**?

- **Custom Automation Sprints ($299–$1,500, 48h–7d async delivery)**: [Shaofeng Studio](http://47.76.51.218/studio/)
- **Direct Contact**: `zhaoshaofeng892@gmail.com`

---

## License

MIT — see [LICENSE](LICENSE).

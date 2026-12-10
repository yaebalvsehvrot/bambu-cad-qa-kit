#!/usr/bin/env python3
"""
Bambu P1S — Zero-dependency MCP Server for Bambu Lab P1S (Local LAN + Developer Mode).
Protocols:
  - MQTT over TLS (port 8883): telemetry, AMS trays, LED light, print control, start print
  - Implicit FTPS with TLS session reuse (port 990): list/upload .gcode.3mf to SD card
  - Chamber Camera over TLS (port 6000): live JPEG snapshot

Environment variables:
  BAMBU_IP          Printer IP (e.g. 192.168.1.100)
  BAMBU_ACCESS_CODE 8-char LAN Access Code
  BAMBU_SERIAL      15-char printer serial (optional; auto-detected from TLS cert if omitted)
  BAMBU_SNAPSHOT_PATH Default path to save camera JPEG snapshots
"""
import base64
import ftplib
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# Minimal Zero-Dependency MQTT 3.1.1 over TLS Client
# ---------------------------------------------------------------------------
def _enc_rem_len(length: int) -> bytes:
    out = bytearray()
    while True:
        b = length % 128
        length //= 128
        if length > 0:
            b |= 0x80
        out.append(b)
        if length == 0:
            break
    return bytes(out)


def _enc_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def _recv_exact(sock, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Socket closed by printer")
        buf.extend(chunk)
    return bytes(buf)


def _read_mqtt_packet(sock):
    hdr = _recv_exact(sock, 1)[0]
    mult = 1
    rem = 0
    while True:
        b = _recv_exact(sock, 1)[0]
        rem += (b & 0x7F) * mult
        if (b & 0x80) == 0:
            break
        mult *= 128
    pay = _recv_exact(sock, rem) if rem > 0 else b""
    return hdr, pay


def _make_ssl_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _extract_serial_from_der(der: bytes):
    for m in re.findall(rb"[0-9A-Z]{15}", der or b""):
        s = m.decode("ascii", errors="ignore")
        if s.startswith(("01P", "01S", "00M", "030", "039")):
            return s
    return None


class BambuClient:
    def __init__(self, ip: str, code: str, serial: str = ""):
        self.ip = ip
        self.code = code
        self.serial = serial
        self._seq = 100

    def _next_seq(self) -> str:
        self._seq += 1
        return str(self._seq)

    def _mqtt_connect(self, timeout: float = 5.0):
        ctx = _make_ssl_ctx()
        raw = socket.create_connection((self.ip, 8883), timeout=timeout)
        ssock = ctx.wrap_socket(raw, server_hostname=self.ip)
        ssock.settimeout(timeout)

        if not self.serial:
            self.serial = _extract_serial_from_der(ssock.getpeercert(binary_form=True)) or ""

        cid = f"bambu_mcp_{int(time.time() * 1000) % 100000}"
        var_hdr = _enc_str("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", 30)
        payload = _enc_str(cid) + _enc_str("bblp") + _enc_str(self.code)
        body = var_hdr + payload
        ssock.sendall(bytes([0x10]) + _enc_rem_len(len(body)) + body)

        hdr, pay = _read_mqtt_packet(ssock)
        if (hdr >> 4) != 2 or len(pay) < 2 or pay[1] != 0:
            ssock.close()
            raise RuntimeError(f"MQTT auth failed (CONNACK rc={pay[1] if len(pay) > 1 else 'unknown'})")
        return ssock

    def _mqtt_subscribe(self, ssock, topic: str):
        body = struct.pack("!H", 1) + _enc_str(topic) + bytes([0])
        ssock.sendall(bytes([0x82]) + _enc_rem_len(len(body)) + body)
        _read_mqtt_packet(ssock)  # SUBACK

    def _mqtt_publish(self, ssock, topic: str, obj: dict):
        body = _enc_str(topic) + json.dumps(obj, separators=(",", ":")).encode("utf-8")
        ssock.sendall(bytes([0x30]) + _enc_rem_len(len(body)) + body)

    def get_status(self, wait_sec: float = 4.5) -> dict:
        ssock = self._mqtt_connect()
        try:
            topic_sub = f"device/{self.serial}/report" if self.serial else "device/+/report"
            self._mqtt_subscribe(ssock, topic_sub)
            if self.serial:
                self._mqtt_publish(
                    ssock,
                    f"device/{self.serial}/request",
                    {"pushing": {"sequence_id": self._next_seq(), "command": "pushall"}},
                )

            merged = {}
            end = time.time() + wait_sec
            ssock.settimeout(1.5)
            while time.time() < end:
                try:
                    hdr, pay = _read_mqtt_packet(ssock)
                except socket.timeout:
                    if merged:
                        break
                    continue
                if (hdr >> 4) == 3:
                    tlen = struct.unpack("!H", pay[:2])[0]
                    topic = pay[2:2 + tlen].decode("utf-8", errors="ignore")
                    pos = 2 + tlen + (2 if (hdr & 0x06) != 0 else 0)
                    if not self.serial:
                        parts = topic.split("/")
                        if len(parts) >= 2:
                            self.serial = parts[1]
                    try:
                        data = json.loads(pay[pos:].decode("utf-8", errors="ignore"))
                        if isinstance(data.get("print"), dict):
                            merged.update(data["print"])
                            if "nozzle_temper" in merged and "ams" in merged:
                                break
                    except json.JSONDecodeError:
                        pass
            return self._format_status(merged)
        finally:
            try:
                ssock.sendall(b"\xe0\x00")
            except OSError:
                pass
            ssock.close()

    def _format_status(self, m: dict) -> dict:
        ams_units = []
        ams_raw = m.get("ams", {})
        if isinstance(ams_raw, dict):
            for u in ams_raw.get("ams", []) or []:
                trays = []
                for t in u.get("tray", []) or []:
                    ttype = t.get("tray_type") or ""
                    trays.append({
                        "slot_index": int(t.get("id", -1)),
                        "slot_number": int(t.get("id", -1)) + 1 if str(t.get("id", "")).isdigit() else None,
                        "empty": not bool(ttype),
                        "type": ttype or None,
                        "sub_brand": t.get("tray_sub_brands") or None,
                        "color_rgba": t.get("tray_color") or None,
                        "remain_pct": t.get("remain"),
                        "nozzle_temp_min": t.get("nozzle_temp_min"),
                        "nozzle_temp_max": t.get("nozzle_temp_max"),
                        "bed_temp": t.get("bed_temp"),
                        "tag_uid": t.get("tag_uid") or None,
                    })
                ams_units.append({
                    "ams_id": u.get("id"),
                    "humidity_level_1to5": u.get("humidity"),
                    "temp_c": u.get("temp"),
                    "trays": trays,
                })

        lights = {}
        for item in m.get("lights_report", []) or []:
            if isinstance(item, dict) and "node" in item:
                lights[item["node"]] = item.get("mode")

        speed_map = {1: "Silent (50%)", 2: "Standard (100%)", 3: "Sport (124%)", 4: "Ludicrous (166%)"}
        spd_lvl = m.get("spd_lvl")

        return {
            "serial": self.serial,
            "ip": self.ip,
            "gcode_state": m.get("gcode_state"),
            "stage": m.get("stg_cur"),
            "progress_pct": m.get("mc_percent"),
            "remaining_min": m.get("mc_remaining_time"),
            "layer": f"{m.get('layer_num', 0)}/{m.get('total_layer_num', 0)}",
            "current_file": m.get("subtask_name") or m.get("gcode_file"),
            "nozzle_temp_c": m.get("nozzle_temper"),
            "nozzle_target_c": m.get("nozzle_target_temper"),
            "bed_temp_c": m.get("bed_temper"),
            "bed_target_c": m.get("bed_target_temper"),
            "nozzle_type": m.get("nozzle_type"),
            "nozzle_diameter_mm": m.get("nozzle_diameter"),
            "speed_level": spd_lvl,
            "speed_name": speed_map.get(spd_lvl),
            "lights": lights,
            "wifi_signal": m.get("wifi_signal"),
            "sdcard": m.get("sdcard"),
            "hms_errors": m.get("hms", []),
            "print_error": m.get("print_error", 0),
            "ams_tray_now": ams_raw.get("tray_now") if isinstance(ams_raw, dict) else None,
            "ams_units": ams_units,
        }

    def send_command(self, payload: dict, wait_ack: float = 2.0) -> dict:
        ssock = self._mqtt_connect()
        try:
            if not self.serial:
                raise RuntimeError("Printer serial unknown; pass BAMBU_SERIAL")
            topic_sub = f"device/{self.serial}/report"
            topic_pub = f"device/{self.serial}/request"
            self._mqtt_subscribe(ssock, topic_sub)
            self._mqtt_publish(ssock, topic_pub, payload)

            # Listen briefly for command ack / result / rejection
            responses = []
            end = time.time() + wait_ack
            ssock.settimeout(0.8)
            while time.time() < end:
                try:
                    hdr, pay = _read_mqtt_packet(ssock)
                except socket.timeout:
                    break
                if (hdr >> 4) == 3:
                    tlen = struct.unpack("!H", pay[:2])[0]
                    pos = 2 + tlen + (2 if (hdr & 0x06) != 0 else 0)
                    try:
                        data = json.loads(pay[pos:].decode("utf-8", errors="ignore"))
                        for key in ("system", "print", "info"):
                            if isinstance(data.get(key), dict) and (
                                "result" in data[key] or "reason" in data[key] or "err_code" in data[key]
                            ):
                                responses.append(data[key])
                    except json.JSONDecodeError:
                        pass
                    if responses:
                        break
            return {"sent": payload, "ack": responses}
        finally:
            try:
                ssock.sendall(b"\xe0\x00")
            except OSError:
                pass
            ssock.close()

    def set_light(self, on: bool) -> dict:
        return self.send_command({
            "system": {
                "sequence_id": self._next_seq(),
                "command": "ledctrl",
                "led_node": "chamber_light",
                "led_mode": "on" if on else "off",
                "led_on_time": 500,
                "led_off_time": 500,
                "loop_times": 0,
                "interval_time": 0,
            }
        })

    def control_print(self, action: str, speed_level: int = None) -> dict:
        if action in ("pause", "resume", "stop"):
            return self.send_command({
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": action,
                    "param": "",
                }
            })
        elif action == "speed":
            if speed_level not in (1, 2, 3, 4):
                raise ValueError("speed_level must be 1 (Silent), 2 (Standard), 3 (Sport), or 4 (Ludicrous)")
            return self.send_command({
                "print": {
                    "sequence_id": self._next_seq(),
                    "command": "print_speed",
                    "param": str(speed_level),
                }
            })
        raise ValueError(f"Unknown action: {action}")

    def set_temps(self, nozzle_c: int = None, bed_c: int = None) -> dict:
        lines = []
        if nozzle_c is not None:
            if not (0 <= nozzle_c <= 300):
                raise ValueError("nozzle_c must be between 0 and 300")
            lines.append(f"M104 S{int(nozzle_c)}")
        if bed_c is not None:
            if not (0 <= bed_c <= 100):
                raise ValueError("bed_c must be between 0 and 100")
            lines.append(f"M140 S{int(bed_c)}")
        if not lines:
            raise ValueError("Provide nozzle_c and/or bed_c")
        return self.send_command({
            "print": {
                "sequence_id": self._next_seq(),
                "command": "gcode_line",
                "param": "\n".join(lines) + "\n",
            }
        })

    def start_print(
        self,
        filename: str,
        plate: int = 1,
        use_ams: bool = True,
        ams_mapping=None,
        bed_leveling: bool = True,
        timelapse: bool = False,
    ) -> dict:
        fname = filename.lstrip("/")
        # P1P/P1S (serial 01P/01S) use ftp:/// for SD root; X1 uses file:///sdcard/
        if self.serial.startswith(("01P", "01S")):
            url = f"ftp:///{fname}"
        else:
            url = f"file:///sdcard/{fname}"

        param = f"Metadata/plate_{int(plate)}.gcode" if fname.endswith(".3mf") else fname

        payload = {
            "print": {
                "sequence_id": self._next_seq(),
                "command": "project_file",
                "param": param,
                "file": fname,
                "url": url,
                "subtask_id": "0",
                "profile_id": "0",
                "project_id": "0",
                "task_id": "0",
                "subtask_name": os.path.basename(fname),
                "md5": "",
                "bed_type": "auto",
                "timelapse": bool(timelapse),
                "bed_leveling": bool(bed_leveling),
                "flow_cali": False,
                "vibration_cali": False,
                "layer_inspect": False,
                "use_ams": bool(use_ams),
            }
        }
        if ams_mapping is not None:
            payload["print"]["ams_mapping"] = [int(x) for x in ams_mapping]
        return self.send_command(payload, wait_ack=3.5)

    def capture_camera(self, output_path: str) -> bytes:
        ctx = _make_ssl_ctx()
        raw = socket.create_connection((self.ip, 6000), timeout=6.0)
        ssock = ctx.wrap_socket(raw, server_hostname=self.ip)
        ssock.settimeout(6.0)
        try:
            auth = (
                struct.pack("<IIII", 0x40, 0x3000, 0, 0)
                + b"bblp".ljust(32, b"\x00")
                + self.code.encode("utf-8").ljust(32, b"\x00")
            )
            ssock.sendall(auth)
            # P1S ESP32-S3 camera frequently sends 1 stale cached frame first; read 2 frames and keep the fresh one.
            jpeg = None
            for frame_idx in range(2):
                hdr = _recv_exact(ssock, 16)
                jpeg_len, _, _, _ = struct.unpack("<IIII", hdr)
                if jpeg_len <= 0 or jpeg_len > 5_000_000:
                    raise RuntimeError(f"Invalid JPEG length from camera: {jpeg_len}")
                frame = _recv_exact(ssock, jpeg_len)
                if frame[:2] != b"\xff\xd8":
                    raise RuntimeError("Camera frame does not start with JPEG SOI marker")
                jpeg = frame
            os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
            with open(output_path, "wb") as f:
                f.write(jpeg)
            return jpeg
        finally:
            ssock.close()

    def _ftp_connect(self):
        class ImplicitFTP_TLS(ftplib.FTP_TLS):
            def connect(self, host="", port=990, timeout=-999, source_address=None):
                if host != "":
                    self.host = host
                if port > 0:
                    self.port = port
                if timeout != -999:
                    self.timeout = timeout
                self.af = socket.AF_INET
                raw = socket.create_connection((self.host, self.port), self.timeout)
                self.sock = self.context.wrap_socket(raw, server_hostname=self.host)
                self.file = self.sock.makefile("r", encoding=self.encoding)
                self.welcome = self.getresp()
                return self.welcome

            def ntransfercmd(self, cmd, rest=None):
                conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
                if self._prot_p:
                    conn = self.context.wrap_socket(
                        conn,
                        server_hostname=self.host,
                        session=self.sock.session,
                    )
                return conn, size

            def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
                self.voidcmd("TYPE I")
                with self.transfercmd(cmd, rest) as conn:
                    while True:
                        buf = fp.read(blocksize)
                        if not buf:
                            break
                        conn.sendall(buf)
                        if callback:
                            callback(buf)
                    # Bambu BBL-P003 FTP server does not reply to TLS close_notify (conn.unwrap() hangs)
                return self.voidresp()

        ftp = ImplicitFTP_TLS(context=_make_ssl_ctx())
        ftp.connect(self.ip, 990, timeout=30.0)
        ftp.login("bblp", self.code)
        ftp.prot_p()
        return ftp

    def list_files(self, remote_dir: str = "/") -> list:
        ftp = self._ftp_connect()
        try:
            lines = []
            ftp.cwd(remote_dir)
            ftp.retrlines("LIST", lines.append)
            return lines
        finally:
            try:
                ftp.quit()
            except Exception:
                ftp.close()

    def upload_file(self, local_path: str, remote_name: str = "") -> dict:
        if not os.path.isfile(local_path):
            raise FileNotFoundError(f"Local file not found: {local_path}")
        rname = remote_name.lstrip("/") if remote_name else os.path.basename(local_path)
        size = os.path.getsize(local_path)
        ftp = self._ftp_connect()
        try:
            with open(local_path, "rb") as f:
                resp = ftp.storbinary(f"STOR /{rname}", f, blocksize=65536)
            return {"uploaded": f"/{rname}", "bytes": size, "ftp_response": resp}
        finally:
            try:
                ftp.quit()
            except Exception:
                ftp.close()


# ---------------------------------------------------------------------------
# MCP JSON-RPC 2.0 Stdio Server
# ---------------------------------------------------------------------------
TOOLS = [
    {
        "name": "bambu_status",
        "description": "Get live telemetry from the Bambu Lab P1S: print state, progress %, remaining time, layer, nozzle/bed temperatures, lights, HMS errors, and all 4 AMS filament slots (RFID type, brand, color, remaining %).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "bambu_camera_snapshot",
        "description": "Capture a live JPEG photo from the Bambu Lab P1S chamber camera to inspect the build plate (check empty bed before starting, or inspect print quality/adhesion).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "output_path": {
                    "type": "string",
                    "description": "Optional absolute path to save the JPEG. Defaults to workspace snapshots file.",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "bambu_light",
        "description": "Turn the Bambu Lab P1S chamber LED light on or off (requires Developer Mode on firmware 01.08.02+).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": ["on", "off"], "description": "Desired light state."}
            },
            "required": ["state"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bambu_control",
        "description": "Control an active print job: pause, resume, stop, or change speed profile (1=Silent, 2=Standard, 3=Sport, 4=Ludicrous).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["pause", "resume", "stop", "speed"]},
                "speed_level": {
                    "type": "integer",
                    "enum": [1, 2, 3, 4],
                    "description": "Required when action='speed': 1=Silent, 2=Standard, 3=Sport, 4=Ludicrous.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bambu_set_temp",
        "description": "Set nozzle (0-300 C) and/or bed (0-100 C) target temperature on the Bambu Lab P1S.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "nozzle_c": {"type": "integer", "minimum": 0, "maximum": 300},
                "bed_c": {"type": "integer", "minimum": 0, "maximum": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "bambu_list_files",
        "description": "List files on the Bambu Lab P1S MicroSD card over Implicit FTPS.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "remote_dir": {"type": "string", "default": "/", "description": "SD directory, e.g. '/' or '/cache'."}
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "bambu_upload_file",
        "description": "Upload a sliced .gcode.3mf or .gcode file from the Mac to the Bambu Lab P1S SD card via FTPS.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "local_path": {"type": "string", "description": "Absolute path to local .gcode.3mf or .gcode file."},
                "remote_name": {"type": "string", "description": "Optional filename on SD card root (defaults to basename)."},
            },
            "required": ["local_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bambu_start_print",
        "description": "Start printing a sliced .gcode.3mf (or .gcode) already uploaded on the P1S SD card. ALWAYS inspect the camera first and confirm with the user that the build plate is empty before calling!",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "Filename on SD card (e.g. 'test_2cm.gcode.3mf')."},
                "plate": {"type": "integer", "default": 1, "description": "Plate index inside .3mf (default 1)."},
                "use_ams": {"type": "boolean", "default": True},
                "ams_mapping": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Optional AMS tray mapping array, e.g. [0] or [0, -1, -1, -1] (0=Slot 1, 1=Slot 2, 2=Slot 3, 3=Slot 4).",
                },
                "bed_leveling": {"type": "boolean", "default": True},
                "timelapse": {"type": "boolean", "default": False},
            },
            "required": ["filename"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bambu_slice_cli",
        "description": "Slice an .stl or .3mf headlessly for Bambu Lab P1S 0.4mm nozzle using official Bambu Studio profiles (resolving full inherits+include G-code templates) and verify genuine P1S G-code before returning.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_path": {"type": "string", "description": "Absolute path to input .stl or .3mf file."},
                "output_dir": {"type": "string", "description": "Directory for output sliced .gcode.3mf."},
                "output_name": {"type": "string", "description": "Output filename (e.g. 'model.gcode.3mf')."},
                "process_profile": {"type": "string", "default": "P1S Commercial 0.20mm PETG", "description": "Bambu or local profiles/process/ preset name (e.g. '0.20mm Standard @BBL X1C')."},
                "filament_profile": {"type": "string", "default": "P1S Bestfilament PETG", "description": "Bambu or local profiles/filament/ preset name (e.g. 'Bambu PLA Basic @BBL P1S 0.4 nozzle')."},
                "wall_loops": {"type": "integer", "default": 3},
                "infill_density": {"type": "string", "default": "15%"},
                "brim_type": {"type": "string", "default": "no_brim", "enum": ["no_brim", "outer_only", "outer_and_inner", "auto_brim"]},
                "enable_support": {"type": "boolean", "default": False},
            },
            "required": ["input_path", "output_dir", "output_name"],
            "additionalProperties": False,
        },
    },
]


def _read_repo_env_bambu() -> dict:
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env.bambu")
    out = {}
    if not os.path.exists(env_path):
        return out
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip("\"'")
    except Exception:
        pass
    return out


def get_client() -> BambuClient:
    file_env = _read_repo_env_bambu()
    ip = (file_env.get("BAMBU_IP") or os.environ.get("BAMBU_IP", "")).strip()
    code = (file_env.get("BAMBU_ACCESS_CODE") or os.environ.get("BAMBU_ACCESS_CODE", "")).strip()
    serial = (file_env.get("BAMBU_SERIAL") or os.environ.get("BAMBU_SERIAL", "")).strip()
    if not ip or not code:
        raise RuntimeError("BAMBU_IP and BAMBU_ACCESS_CODE must be set in .env.bambu or environment")
    return BambuClient(ip, code, serial)


def _load_tracker():
    try:
        import filament_tracker
        return filament_tracker
    except Exception:
        return None


def _ack_rejected(ack_list) -> bool:
    for item in (ack_list or []):
        if not isinstance(item, dict):
            continue
        res = str(item.get("result", "")).upper()
        if res in ("FAIL", "FAILED", "REJECTED", "ERROR"):
            return True
        err = item.get("err_code")
        if err not in (None, 0, "0", ""):
            return True
    return False


def handle_tool_call(name: str, args: dict):
    client = get_client()
    tracker = _load_tracker()

    if name == "bambu_status":
        res = client.get_status()
        if tracker is not None:
            try:
                sync_info = tracker.check_status_sync(
                    res.get("gcode_state"), res.get("current_file"), res.get("ams_units")
                )
                if sync_info:
                    res["inventory_sync"] = sync_info
            except Exception as e:
                res["inventory_sync_error"] = str(e)
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    if name == "bambu_camera_snapshot":
        default_out = os.environ.get(
            "BAMBU_SNAPSHOT_PATH",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_p1s_cam.jpg"),
        )
        out_path = args.get("output_path") or default_out
        jpeg = client.capture_camera(out_path)
        return [
            {"type": "text", "text": json.dumps({"saved_path": out_path, "bytes": len(jpeg)}, ensure_ascii=False)},
            {"type": "image", "data": base64.b64encode(jpeg).decode("ascii"), "mimeType": "image/jpeg"},
        ]

    if name == "bambu_light":
        res = client.set_light(args["state"] == "on")
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    if name == "bambu_control":
        action = args["action"]
        observer_live = bool(tracker is not None and tracker.is_observer_alive())
        pre_status = None
        if action == "stop" and tracker is not None and not observer_live:
            try:
                pre_status = client.get_status(wait_sec=2.5)
            except Exception:
                pre_status = None

        res = client.control_print(action, args.get("speed_level"))

        if action == "stop" and tracker is not None and not _ack_rejected(res.get("ack")):
            if observer_live:
                res["filament_refund"] = {
                    "status": "deferred_to_observer",
                    "message": "Фоновый bambu_observer активен — спишет ровно фактический % печати после стопа.",
                }
            else:
                try:
                    res["filament_refund"] = tracker.record_print_stop(
                        filename=(pre_status or {}).get("current_file"),
                        progress_pct=(pre_status or {}).get("progress_pct"),
                        reason="Остановлена через bambu_control",
                        source="bambu_mcp",
                    )
                except Exception as e:
                    res["filament_refund_error"] = str(e)
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    if name == "bambu_set_temp":
        res = client.set_temps(args.get("nozzle_c"), args.get("bed_c"))
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    if name == "bambu_list_files":
        files = client.list_files(args.get("remote_dir", "/"))
        return [{"type": "text", "text": "\n".join(files) if files else "(empty directory)"}]

    if name == "bambu_upload_file":
        res = client.upload_file(args["local_path"], args.get("remote_name", ""))
        if tracker is not None:
            try:
                rname = res.get("uploaded", "").lstrip("/") or args.get("remote_name", "")
                idx = tracker.index_3mf(args["local_path"], remote_name=rname)
                p1 = idx.get("plates", {}).get("1") or next(iter(idx.get("plates", {}).values()), None)
                if p1:
                    res["filament_indexed"] = {
                        "total_weight_g": p1.get("total_weight_g"),
                        "filaments": p1.get("filaments"),
                        "prediction_sec": p1.get("prediction_sec"),
                    }
            except Exception as e:
                res["filament_index_error"] = str(e)
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    if name == "bambu_start_print":
        observer_live = bool(tracker is not None and tracker.is_observer_alive())
        ams_units = None
        if tracker is not None and not observer_live:
            try:
                st = client.get_status(wait_sec=2.5)
                ams_units = st.get("ams_units")
            except Exception:
                ams_units = None

        res = client.start_print(
            filename=args["filename"],
            plate=args.get("plate", 1),
            use_ams=args.get("use_ams", True),
            ams_mapping=args.get("ams_mapping"),
            bed_leveling=args.get("bed_leveling", True),
            timelapse=args.get("timelapse", False),
        )

        if tracker is not None:
            if _ack_rejected(res.get("ack")):
                res["filament_accounting"] = {"status": "skipped_print_rejected"}
            elif observer_live:
                try:
                    tracker.save_ams_mapping_hint(
                        filename=args["filename"],
                        plate=args.get("plate", 1),
                        use_ams=args.get("use_ams", True),
                        ams_mapping=args.get("ams_mapping"),
                    )
                except Exception:
                    pass
                res["filament_accounting"] = {
                    "status": "deferred_to_observer",
                    "message": "Фоновый bambu_observer активен — автоматически спишет фактический пластик по завершению/стопу и сделает коммит.",
                }
            else:
                try:
                    res["filament_accounting"] = tracker.record_print_start(
                        filename=args["filename"],
                        plate=args.get("plate", 1),
                        use_ams=args.get("use_ams", True),
                        ams_mapping=args.get("ams_mapping"),
                        ams_units=ams_units,
                        source="bambu_mcp",
                    )
                except Exception as e:
                    res["filament_accounting_error"] = str(e)
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    if name == "bambu_slice_cli":
        import bambu_slice
        res = bambu_slice.slice_for_p1s(
            input_path=args["input_path"],
            output_dir=args["output_dir"],
            output_name=args["output_name"],
            process_profile=args.get("process_profile", bambu_slice.DEFAULT_PROCESS),
            filament_profile=args.get("filament_profile", bambu_slice.DEFAULT_FILAMENT),
            wall_loops=args.get("wall_loops", 3),
            infill_density=args.get("infill_density", "15%"),
            brim_type=args.get("brim_type", "no_brim"),
            enable_support=args.get("enable_support", False),
        )
        if tracker is not None and res.get("output_path"):
            try:
                tracker.index_3mf(res["output_path"])
            except Exception:
                pass
        return [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}]

    raise ValueError(f"Unknown tool: {name}")


def send_rpc(msg: dict):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def run_mcp_stdio():
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}

        # Notifications have no id -> no response required
        if req_id is None:
            continue

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or "2024-11-05"
                send_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "bambu-p1s", "version": "1.0.0"},
                    },
                })
            elif method == "ping":
                send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                tname = params.get("name", "")
                targs = params.get("arguments") or {}
                try:
                    content = handle_tool_call(tname, targs)
                    send_rpc({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": content, "isError": False},
                    })
                except Exception as e:
                    send_rpc({
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Error: {type(e).__name__}: {e}"}],
                            "isError": True,
                        },
                    })
            else:
                send_rpc({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                })
        except Exception as e:
            send_rpc({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"},
            })


def run_self_test():
    c = get_client()
    print("1) Checking live status & AMS...")
    st = c.get_status()
    print(json.dumps(st, ensure_ascii=False, indent=2))

    print("\n2) Testing Developer Mode write control (chamber light OFF -> ON)...")
    r_off = c.set_light(False)
    print("   light OFF ack:", r_off.get("ack"))
    time.sleep(0.8)
    r_on = c.set_light(True)
    print("   light ON ack:", r_on.get("ack"))

    print("\n3) Listing SD card root via Implicit FTPS...")
    files = c.list_files("/")
    for ln in files[:15]:
        print("  ", ln)

    print("\n4) Capturing camera snapshot...")
    snap = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_p1s_cam_test.jpg")
    jpg = c.capture_camera(snap)
    print(f"   Saved {len(jpg)} bytes -> {snap}")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        run_self_test()
    else:
        run_mcp_stdio()

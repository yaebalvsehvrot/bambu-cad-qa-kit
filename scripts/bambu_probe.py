#!/usr/bin/env python3
"""
Zero-dependency local probe for Bambu Lab P1S (MQTT over TLS 8883 + FTPS 990 + Cam 6000).
Reads live telemetry & AMS status without requiring third-party packages.
"""
import argparse
import json
import re
import socket
import ssl
import struct
import time


def encode_remaining_length(length):
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length > 0:
            byte |= 0x80
        out.append(byte)
        if length == 0:
            break
    return bytes(out)


def encode_str(s):
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def build_mqtt_connect(client_id, username, password, keepalive=30):
    var_header = encode_str("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", keepalive)
    payload = encode_str(client_id) + encode_str(username) + encode_str(password)
    body = var_header + payload
    return bytes([0x10]) + encode_remaining_length(len(body)) + body


def build_mqtt_subscribe(pkt_id, topic):
    body = struct.pack("!H", pkt_id) + encode_str(topic) + bytes([0])
    return bytes([0x82]) + encode_remaining_length(len(body)) + body


def build_mqtt_publish(topic, payload_str):
    body = encode_str(topic) + payload_str.encode("utf-8")
    return bytes([0x30]) + encode_remaining_length(len(body)) + body


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Socket closed by peer")
        buf.extend(chunk)
    return bytes(buf)


def read_mqtt_packet(sock):
    header = recv_exact(sock, 1)[0]
    mult = 1
    rem_len = 0
    while True:
        b = recv_exact(sock, 1)[0]
        rem_len += (b & 0x7F) * mult
        if (b & 0x80) == 0:
            break
        mult *= 128
    payload = recv_exact(sock, rem_len) if rem_len > 0 else b""
    return header, payload


def check_port(ip, port, timeout=1.5):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def extract_serial_from_der(der):
    # Bambu P1S serials are 15-char alphanumeric like 01P00A...
    for m in re.findall(rb"[0-9A-Z]{15}", der):
        s = m.decode("ascii", errors="ignore")
        if s.startswith(("01P", "01S", "00M", "030", "039")):
            return s
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", required=True)
    ap.add_argument("--code", required=True)
    ap.add_argument("--wait", type=float, default=6.0)
    args = ap.parse_args()

    print(f"Testing TCP ports on {args.ip}...")
    p8883 = check_port(args.ip, 8883)
    p990 = check_port(args.ip, 990)
    p6000 = check_port(args.ip, 6000)
    print(f"  MQTT 8883: {p8883} | FTPS 990: {p990} | Camera 6000: {p6000}")
    if not p8883:
        print("ERROR: Cannot reach port 8883.")
        return

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    raw = socket.create_connection((args.ip, 8883), timeout=5.0)
    ssock = ctx.wrap_socket(raw, server_hostname=args.ip)
    ssock.settimeout(5.0)

    der = ssock.getpeercert(binary_form=True) or b""
    serial = extract_serial_from_der(der)
    print(f"TLS connected! Serial from cert: {serial}")

    # MQTT CONNECT
    ssock.sendall(build_mqtt_connect("bambu_probe", "bblp", args.code))
    hdr, pay = read_mqtt_packet(ssock)
    if (hdr >> 4) != 2 or len(pay) < 2 or pay[1] != 0:
        print(f"MQTT CONNACK error: hdr=0x{hdr:02x} pay={pay.hex()}")
        ssock.close()
        return
    print("MQTT CONNACK: OK (authenticated!)")

    # Subscribe to report topic
    topic_sub = f"device/{serial}/report" if serial else "device/+/report"
    ssock.sendall(build_mqtt_subscribe(1, topic_sub))
    read_mqtt_packet(ssock)  # SUBACK

    # Request full pushall snapshot if serial known
    if serial:
        pushall = json.dumps({"pushing": {"sequence_id": "1", "command": "pushall"}})
        ssock.sendall(build_mqtt_publish(f"device/{serial}/request", pushall))

    # Listen for telemetry
    merged = {}
    end = time.time() + args.wait
    ssock.settimeout(2.0)
    while time.time() < end:
        try:
            hdr, pay = read_mqtt_packet(ssock)
        except socket.timeout:
            if merged:
                break
            continue
        if (hdr >> 4) == 3:  # PUBLISH
            tlen = struct.unpack("!H", pay[:2])[0]
            topic = pay[2:2 + tlen].decode("utf-8", errors="ignore")
            pos = 2 + tlen
            if (hdr & 0x06) != 0:  # QoS > 0 has 2-byte packet id
                pos += 2
            msg_bytes = pay[pos:]
            if not serial:
                parts = topic.split("/")
                if len(parts) >= 2:
                    serial = parts[1]
            try:
                data = json.loads(msg_bytes.decode("utf-8", errors="ignore"))
                if "print" in data and isinstance(data["print"], dict):
                    merged.update(data["print"])
                    # Stop early once we have a rich pushall payload
                    if "nozzle_temper" in merged and "ams" in merged:
                        break
            except json.JSONDecodeError:
                pass

    ssock.close()

    print("\n=== LIVE P1S TELEMETRY ===")
    print(f"Serial:          {serial}")
    print(f"State:           {merged.get('gcode_state')} (stage={merged.get('stg_cur')})")
    print(f"Nozzle temp:     {merged.get('nozzle_temper')} / {merged.get('nozzle_target_temper')} C")
    print(f"Bed temp:        {merged.get('bed_temper')} / {merged.get('bed_target_temper')} C")
    print(f"Nozzle spec:     {merged.get('nozzle_type')} {merged.get('nozzle_diameter')} mm")
    print(f"Wi-Fi signal:    {merged.get('wifi_signal')}")
    print(f"SD card:         {merged.get('sdcard')}")
    print(f"Progress:        {merged.get('mc_percent')}% | Remaining: {merged.get('mc_remaining_time')} min")
    print(f"Current file:    {merged.get('subtask_name') or merged.get('gcode_file')}")
    ams = merged.get("ams", {})
    ams_list = ams.get("ams", []) if isinstance(ams, dict) else []
    if ams_list:
        print("AMS trays:")
        for unit in ams_list:
            print(f"  AMS #{unit.get('id')} (humidity={unit.get('humidity')}, temp={unit.get('temp')}C):")
            for tray in unit.get("tray", []):
                tid = tray.get("id")
                ttype = tray.get("tray_type") or "(empty)"
                tcol = tray.get("tray_color") or ""
                tsub = tray.get("tray_sub_brands") or ""
                print(f"    Slot {tid}: {ttype} {tsub} #{tcol}")
    else:
        print("AMS trays:       (not reported yet)")


if __name__ == "__main__":
    main()

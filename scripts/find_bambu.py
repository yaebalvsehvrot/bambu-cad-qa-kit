#!/usr/bin/env python3
"""Scan local subnet for Bambu Lab printers (TCP 8883/990/6000 + TLS cert + UDP 2021 SSDP)."""
import concurrent.futures
import ipaddress
import re
import socket
import ssl
import subprocess
import time


def get_local_subnets():
    subnets = set()
    out = subprocess.check_output(["ifconfig"], text=True, errors="ignore")
    for match in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+) netmask (0x[0-9a-fA-F]+)", out):
        ip_str, mask_hex = match.groups()
        if ip_str.startswith("127.") or ip_str.startswith("169.254."):
            continue
        mask_int = int(mask_hex, 16)
        mask_str = str(ipaddress.IPv4Address(mask_int))
        net = ipaddress.IPv4Network(f"{ip_str}/{mask_str}", strict=False)
        # Cap at /24 around local IP if subnet is huge
        if net.num_addresses > 256:
            net = ipaddress.IPv4Network(f"{ip_str}/24", strict=False)
        subnets.add((ip_str, net))
    return sorted(subnets, key=lambda x: x[0])


def check_port(ip, port, timeout=0.45):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_tls_cert_info(ip, port=8883, timeout=1.5):
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((ip, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=ip) as ssock:
                der = ssock.getpeercert(binary_form=True)
                if not der:
                    return ""
                # Extract printable ASCII runs (CN / Bambu / Serial like 01P...)
                ascii_parts = re.findall(rb"[A-Za-z0-9._-]{4,}", der)
                interesting = []
                for p in ascii_parts:
                    s = p.decode("ascii", errors="ignore")
                    if any(k in s.lower() for k in ["bambu", "bbl", "01p", "01s", "00m", "030", "039", "p1s", "x1"]):
                        if s not in interesting:
                            interesting.append(s)
                return ", ".join(interesting[:8])
    except Exception as e:
        return f"tls_err:{e}"


def probe_host(ip):
    if not check_port(ip, 8883, timeout=0.4):
        return None
    p990 = check_port(ip, 990, timeout=0.5)
    p6000 = check_port(ip, 6000, timeout=0.5)
    cert_hint = get_tls_cert_info(ip, 8883)
    return {
        "ip": ip,
        "port_8883_mqtt": True,
        "port_990_ftps": p990,
        "port_6000_cam": p6000,
        "cert_hint": cert_hint,
    }


def listen_ssdp(duration=2.5):
    found = []
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
        sock.settimeout(0.5)
        sock.bind(("", 2021))
        end = time.time() + duration
        while time.time() < end:
            try:
                data, addr = sock.recvfrom(4096)
                txt = data.decode("utf-8", errors="ignore")
                if "bambu" in txt.lower() or "3dprinter" in txt.lower() or "devmodel" in txt.lower():
                    found.append((addr[0], txt.strip()))
                    break
            except socket.timeout:
                continue
        sock.close()
    except OSError as e:
        found.append(("ssdp_err", str(e)))
    return found


def main():
    subnets = get_local_subnets()
    print("Local interfaces/subnets:")
    for my_ip, net in subnets:
        print(f"  Mac IP: {my_ip} -> scanning {net}")

    all_ips = []
    for my_ip, net in subnets:
        for h in net.hosts():
            s = str(h)
            if s != my_ip:
                all_ips.append(s)

    print(f"Probing {len(all_ips)} hosts for Bambu MQTT (8883) + FTPS (990) + Cam (6000)...")
    matches = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=128) as ex:
        for res in ex.map(probe_host, all_ips):
            if res:
                matches.append(res)

    print("\n=== TCP SCAN MATCHES ===")
    if not matches:
        print("  (none found on port 8883)")
    for m in matches:
        print(f"  IP: {m['ip']} | MQTT 8883: {m['port_8883_mqtt']} | FTPS 990: {m['port_990_ftps']} | Cam 6000: {m['port_6000_cam']} | Cert: {m['cert_hint']}")

    print("\n=== BAMBU SSDP (UDP 2021) ===")
    ssdp = listen_ssdp(2.5)
    if not ssdp:
        print("  (no broadcast received within 2.5s)")
    for ip, txt in ssdp:
        print(f"  From {ip}:\n{txt}\n")


if __name__ == "__main__":
    main()

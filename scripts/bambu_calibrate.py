#!/usr/bin/env python3
"""
Bambu P1S — Автоматическая калибровка Bambu Lab P1S (Flow Dynamics K + Flow Rate Pass 1/2).
Использует официальные калибровочные 3MF из Bambu Studio + наши профили из profiles/.

Примеры:
  # 1. Нарезать PA Pattern (K = 0.000..0.080 шаг 0.005) для FIL-01 (Слот 4) и загрузить на P1S:
  python3 scripts/bambu_calibrate.py pa --filament "P1S Bestfilament PETG" --slot 4 --tag fil01_black --upload

  # 2. Запустить уже загруженный PA Pattern на печать (после проверки, что стол пустой!):
  python3 scripts/bambu_calibrate.py start --file pa_fil01_black.gcode.3mf --slot 4

  # 3. Нарезать Flow Rate Pass 1 (-20%..+20%) с найденным K=0.035:
  python3 scripts/bambu_calibrate.py flow1 --filament "P1S Bestfilament PETG" --slot 4 --tag fil01_black --k 0.035 --upload --start

  # 4. Нарезать Flow Rate Pass 2 (0..-9%) после выбора плитки из Pass 1 (например +5):
  python3 scripts/bambu_calibrate.py flow2 --filament "P1S Bestfilament PETG" --slot 4 --tag fil01_black --k 0.035 --pass1-mod 5 --upload --start

  # 5. Зашить итоговые K и Flow Ratio в профиль:
  python3 scripts/bambu_calibrate.py apply --filament "P1S Bestfilament PETG" --k 0.035 --flow 0.96
"""
import argparse
import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import bambu_mcp
import bambu_slice

CALIB_DIR = Path(
    os.environ.get("BAMBU_CALIB_DIR", "/Applications/BambuStudio.app/Contents/Resources/calib")
)
PA_3MF = CALIB_DIR / "pressure_advance" / "pa_pattern.3mf"
FLOW1_3MF = CALIB_DIR / "filament_flow" / "flowrate-test-pass1.3mf"
FLOW2_3MF = CALIB_DIR / "filament_flow" / "flowrate-test-pass2.3mf"

OUT_DIR = ROOT / "models" / "calibration"
PROFILES_FIL_DIR = ROOT / "profiles" / "filament"

# Official object_id -> flow modifier (%) mapping inside Bambu Studio's 3MF files
FLOW1_OBJ_MODS = {
    1: 0,
    3: 10,
    5: 15,
    7: 20,
    9: 5,
    11: -10,
    13: -15,
    15: -20,
    17: -5,
}
FLOW2_OBJ_MODS = {
    1: 0,
    3: -1,
    5: -2,
    7: -3,
    9: -4,
    11: -5,
    13: -6,
    15: -7,
    17: -8,
    19: -9,
}


def get_p1s_client() -> bambu_mcp.BambuClient:
    """Connect using .env.bambu / env, with automatic fallback to BambuStudio.conf access_code."""
    ip = os.environ.get("BAMBU_IP", "").strip()
    serial = os.environ.get("BAMBU_SERIAL", "").strip()
    code = os.environ.get("BAMBU_ACCESS_CODE", "").strip()

    env_file = ROOT / ".env.bambu"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k == "BAMBU_IP" and v and not ip:
                    ip = v
                elif k == "BAMBU_SERIAL" and v and not serial:
                    serial = v
                elif k == "BAMBU_ACCESS_CODE" and v and not code:
                    code = v

    if not ip:
        raise RuntimeError("Не задан BAMBU_IP (добавь в .env.bambu или переменные окружения; найти принтер: python3 scripts/find_bambu.py)")

    if not code:
        bs_conf = Path.home() / "Library/Application Support/BambuStudio/BambuStudio.conf"
        if bs_conf.is_file():
            d = json.loads(bs_conf.read_text(encoding="utf-8"))
            codes = d.get("access_code") or {}
            if serial and serial in codes:
                code = codes[serial]
            elif len(codes) == 1:
                serial, code = next(iter(codes.items()))

    if not code:
        raise RuntimeError("Не найден LAN Access Code (проверь .env.bambu или BambuStudio.conf)")
    return bambu_mcp.BambuClient(ip, code, serial)


def _slice_custom(
    input_3mf: Path,
    out_name: str,
    machine: dict,
    process: dict,
    filament: dict,
    arrange: int = 0,
) -> dict:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bambu_calib_") as tmp:
        mp = os.path.join(tmp, "m.json")
        pp = os.path.join(tmp, "p.json")
        fp = os.path.join(tmp, "f.json")
        json.dump(machine, open(mp, "w", encoding="utf-8"), indent=2)
        json.dump(process, open(pp, "w", encoding="utf-8"), indent=2)
        json.dump(filament, open(fp, "w", encoding="utf-8"), indent=2)

        out_tmp = os.path.join(tmp, "out")
        os.makedirs(out_tmp, exist_ok=True)
        cmd = [
            bambu_slice.BAMBU_STUDIO_BIN,
            "--curr-bed-type", "Textured PEI Plate",
            "--arrange", str(int(arrange)),
            "--orient", "0",
            "--load-settings", f"{mp};{pp}",
            "--load-filaments", fp,
            "--slice", "0",
            "--outputdir", out_tmp,
            "--export-3mf", out_name,
            str(input_3mf),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        built = os.path.join(out_tmp, out_name)
        if proc.returncode != 0 or not os.path.isfile(built):
            raise RuntimeError(f"Slice failed (rc={proc.returncode}): {proc.stderr[-800:] or proc.stdout[-800:]}")

        final_path = OUT_DIR / out_name
        os.replace(built, final_path)

    info = bambu_slice.verify_sliced_3mf(str(final_path))
    try:
        import filament_tracker
        filament_tracker.index_3mf(str(final_path))
    except Exception:
        pass
    return info


def build_pa_pattern(filament_profile: str, tag: str) -> dict:
    """Slice official Bambu PA Pattern (K = 0.000..0.080 step 0.005) at filament's operating temp."""
    m = bambu_slice.flatten_profile("machine", bambu_slice.DEFAULT_MACHINE)
    p = bambu_slice.flatten_profile("process", "0.20mm Standard @BBL X1C")
    f = bambu_slice.flatten_profile("filament", filament_profile)

    # PA Pattern runs all 4 layers at initial_layer temp in Bambu CLI -> set both to operating temp!
    op_temp = f.get("nozzle_temperature", ["245"])
    op_t = op_temp[0] if isinstance(op_temp, list) else str(op_temp)
    f["nozzle_temperature_initial_layer"] = [op_t, op_t]
    f["nozzle_temperature"] = [op_t, op_t]

    out_name = f"pa_{tag}.gcode.3mf"
    info = _slice_custom(PA_3MF, out_name, m, p, f, arrange=0)
    if info["m900_pa_commands"] < 15:
        raise RuntimeError(f"PA Pattern verification failed: expected >=15 M900 commands, got {info['m900_pa_commands']}")
    return info


def _build_flow_3mf_with_per_object_ratios(src_3mf: Path, obj_mods: dict, dst_3mf: Path):
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<config>"]
    for oid, mod_pct in obj_mods.items():
        ratio = round(1.0 + mod_pct / 100.0, 4)
        lines.append(f'  <object id="{oid}">')
        lines.append(f'    <metadata key="print_flow_ratio" value="{ratio}"/>')
        lines.append("  </object>")
    lines.append("</config>")
    ms_xml = "\n".join(lines)

    with zipfile.ZipFile(src_3mf, "r") as zin, zipfile.ZipFile(dst_3mf, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            if item.filename == "Metadata/model_settings.config":
                continue
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("Metadata/model_settings.config", ms_xml)


def _verify_flow_variation(gcode_3mf: Path) -> dict:
    with zipfile.ZipFile(gcode_3mf, "r") as z:
        gc = z.read("Metadata/plate_1.gcode").decode("utf-8", errors="ignore")
    cur = None
    sums = {}
    for line in gc.splitlines():
        if line.startswith("M624 "):
            tok = line.split()[1]
            cur = tok
        elif line.startswith("M625"):
            cur = None
        elif cur and line.startswith("G1 "):
            me = re.search(r" E([+-]?[\d.]+)", line)
            if me and float(me.group(1)) > 0:
                sums[cur] = sums.get(cur, 0.0) + float(me.group(1))
    vals = sorted(round(v, 2) for v in sums.values())
    if len(vals) < 8 or vals[-1] <= vals[0] * 1.05:
        raise RuntimeError(f"Flow Rate verification FAILED — tiles did not vary in extrusion: {vals}")
    return {"tile_count": len(vals), "min_e_mm": vals[0], "max_e_mm": vals[-1], "ratio_max_min": round(vals[-1] / vals[0], 3)}


def build_flow_test(filament_profile: str, tag: str, pass_num: int, k_factor: float = None, pass1_mod: float = None) -> dict:
    m = bambu_slice.flatten_profile("machine", bambu_slice.DEFAULT_MACHINE)
    p = bambu_slice.flatten_profile("process", "0.20mm Standard @BBL X1C")
    # Standard Bambu Flow Calibration process tweaks for clean readable top surface
    p["sparse_infill_pattern"] = "gyroid"
    p["sparse_infill_density"] = "15%"
    p["top_shell_layers"] = "5"
    p["top_surface_pattern"] = "monotonicline"
    p["outer_wall_speed"] = ["80", "80"]
    p["top_surface_speed"] = ["100", "100"]
    p["initial_layer_speed"] = ["35", "35"]

    f = bambu_slice.flatten_profile("filament", filament_profile)
    base_fr_raw = f.get("filament_flow_ratio", ["0.95"])
    base_fr = float(base_fr_raw[0] if isinstance(base_fr_raw, list) else base_fr_raw)

    if pass_num == 1:
        src_3mf = FLOW1_3MF
        obj_mods = FLOW1_OBJ_MODS
        out_name = f"flow1_{tag}.gcode.3mf"
    else:
        src_3mf = FLOW2_3MF
        obj_mods = FLOW2_OBJ_MODS
        if pass1_mod is not None:
            base_fr = round(base_fr * (100.0 + float(pass1_mod)) / 100.0, 4)
            f["filament_flow_ratio"] = [str(base_fr), str(base_fr)]
        out_name = f"flow2_{tag}.gcode.3mf"

    f = bambu_slice.inject_pressure_advance(f, k_override=k_factor)

    with tempfile.TemporaryDirectory(prefix="bambu_flow_src_") as tmp:
        custom_in = Path(tmp) / f"flow_pass{pass_num}_custom.3mf"
        _build_flow_3mf_with_per_object_ratios(src_3mf, obj_mods, custom_in)
        info = _slice_custom(custom_in, out_name, m, p, f, arrange=1)

    info["base_flow_ratio_used"] = base_fr
    info["flow_tile_verification"] = _verify_flow_variation(Path(info["output_path"]))
    return info


def upload_and_optionally_start(local_path: str, slot: int, do_upload: bool, do_start: bool) -> dict:
    out = {}
    if not (do_upload or do_start):
        return out
    client = get_p1s_client()
    rname = os.path.basename(local_path)
    if do_upload:
        out["upload"] = client.upload_file(local_path, rname)
    if do_start:
        ams_map = [slot - 1]
        out["start"] = client.start_print(
            filename=rname,
            plate=1,
            use_ams=True,
            ams_mapping=ams_map,
            bed_leveling=True,
            timelapse=False,
        )
    return out


def apply_calibration(filament_profile: str, k_factor: float = None, flow_ratio: float = None, note: str = "") -> dict:
    prof_path = PROFILES_FIL_DIR / f"{filament_profile}.json"
    if not prof_path.is_file():
        raise FileNotFoundError(f"Profile not found: {prof_path}")
    d = json.loads(prof_path.read_text(encoding="utf-8"))
    cal = d.get("calibration_meta") or {}
    if k_factor is not None:
        d["enable_pressure_advance"] = ["1"]
        d["pressure_advance"] = [f"{k_factor:.4f}"]
        cal["k_factor"] = round(float(k_factor), 4)
    if flow_ratio is not None:
        fr_s = f"{float(flow_ratio):.4f}".rstrip("0").rstrip(".")
        d["filament_flow_ratio"] = [fr_s, fr_s]
        cal["flow_ratio"] = round(float(flow_ratio), 4)
    cal["calibrated"] = bool(cal.get("k_factor") is not None and cal.get("flow_ratio") is not None)
    cal["calibrated_at"] = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    if note:
        cal["notes"] = note
    d["calibration_meta"] = cal
    prof_path.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"profile_path": str(prof_path), "calibration": cal}


def main():
    ap = argparse.ArgumentParser(description="Bambu P1S Calibration Automation")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for cname in ("pa", "flow1", "flow2"):
        p = sub.add_parser(cname)
        p.add_argument("--filament", required=True)
        p.add_argument("--slot", type=int, required=True, help="AMS slot 1..4")
        p.add_argument("--tag", required=True, help="Short file tag, e.g. fil01_black")
        if cname in ("flow1", "flow2"):
            p.add_argument("--k", type=float, default=None, help="Calibrated K-factor")
        if cname == "flow2":
            p.add_argument("--pass1-mod", type=float, required=True, help="Selected Pass 1 tile modifier, e.g. 5 or -5")
        p.add_argument("--upload", action="store_true")
        p.add_argument("--start", action="store_true")

    ps = sub.add_parser("start")
    ps.add_argument("--file", required=True, help="Filename on SD card root, e.g. pa_fil01_black.gcode.3mf")
    ps.add_argument("--slot", type=int, required=True, help="AMS slot 1..4")

    pa = sub.add_parser("apply")
    pa.add_argument("--filament", required=True)
    pa.add_argument("--k", type=float, default=None)
    pa.add_argument("--flow", type=float, default=None)
    pa.add_argument("--note", default="")

    args = ap.parse_args()

    if args.cmd == "pa":
        res = build_pa_pattern(args.filament, args.tag)
        res.update(upload_and_optionally_start(res["output_path"], args.slot, args.upload, args.start))
    elif args.cmd == "flow1":
        res = build_flow_test(args.filament, args.tag, 1, k_factor=args.k)
        res.update(upload_and_optionally_start(res["output_path"], args.slot, args.upload, args.start))
    elif args.cmd == "flow2":
        res = build_flow_test(args.filament, args.tag, 2, k_factor=args.k, pass1_mod=args.pass1_mod)
        res.update(upload_and_optionally_start(res["output_path"], args.slot, args.upload, args.start))
    elif args.cmd == "start":
        client = get_p1s_client()
        res = client.start_print(
            filename=args.file,
            plate=1,
            use_ams=True,
            ams_mapping=[args.slot - 1],
            bed_leveling=True,
            timelapse=False,
        )
    elif args.cmd == "apply":
        res = apply_calibration(args.filament, k_factor=args.k, flow_ratio=args.flow, note=args.note)

    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

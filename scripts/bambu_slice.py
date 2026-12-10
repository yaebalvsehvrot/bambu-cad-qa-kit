#!/usr/bin/env python3
"""
Headless Bambu Studio CLI slicer for Bambu Lab P1S (0.4 mm nozzle).
Properly resolves BOTH 'inherits' AND 'include' chains from local custom profiles
(profiles/{machine,process,filament}/) and Bambu Studio's official system profiles so
machine_start_gcode, change_filament_gcode, layer_change_gcode, Pressure Advance (M900),
and filament temperatures are 100% genuine P1S G-code.
"""
import argparse
import glob
import json
import os
import re
import subprocess
import tempfile
import zipfile

BAMBU_STUDIO_BIN = os.environ.get(
    "BAMBU_STUDIO_BIN", "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"
)
PROFILES_ROOT = os.environ.get(
    "BAMBU_PROFILES_ROOT", "/Applications/BambuStudio.app/Contents/Resources/profiles/BBL"
)
LOCAL_PROFILES_ROOT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "profiles"
)

DEFAULT_MACHINE = "Bambu Lab P1S 0.4 nozzle"
DEFAULT_PROCESS = "P1S Commercial 0.20mm PETG"
DEFAULT_FILAMENT = "P1S Bestfilament PETG"


def _build_index(subdir: str) -> dict:
    idx = {}
    # 1. Official Bambu Studio system profiles
    for p in glob.glob(os.path.join(PROFILES_ROOT, subdir, "*.json")):
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if "name" in d:
                idx[d["name"]] = d
        except Exception:
            pass
    # 2. Local calibrated profiles override/extend system profiles
    local_dir = os.path.join(LOCAL_PROFILES_ROOT, subdir)
    if os.path.isdir(local_dir):
        for p in glob.glob(os.path.join(local_dir, "*.json")):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if "name" in d:
                    idx[d["name"]] = d
            except Exception:
                pass
    return idx


def flatten_profile(subdir: str, name: str) -> dict:
    """Recursively resolve 'inherits' and 'include' chains from local + system profiles."""
    idx = _build_index(subdir)

    def resolve(prof_name: str, visited: set) -> dict:
        if not prof_name or prof_name in visited:
            return {}
        visited.add(prof_name)
        d = idx.get(prof_name)
        if not d:
            raise ValueError(
                f"Profile '{prof_name}' not found in {LOCAL_PROFILES_ROOT}/{subdir} or {PROFILES_ROOT}/{subdir}"
            )

        merged = {}
        # 1. Parent inheritance first (lowest priority)
        parent = d.get("inherits")
        if parent:
            merged.update(resolve(parent, visited))

        # 2. Included template files (e.g. P1S machine_start_gcode, change_filament_gcode)
        includes = d.get("include") or []
        if isinstance(includes, str):
            includes = [includes]
        for inc_name in includes:
            inc_data = resolve(inc_name, visited)
            for k, v in inc_data.items():
                if k not in ("name", "instantiation", "type", "from", "setting_id"):
                    merged[k] = v

        # 3. Direct keys on this profile override inherited/included defaults
        for k, v in d.items():
            if k not in ("inherits", "include", "calibration_meta"):
                merged[k] = v
        return merged

    return resolve(name, set())


def inject_pressure_advance(filament_dict: dict, k_override: float = None) -> dict:
    """
    Bambu Studio CLI does not emit M900 automatically from enable_pressure_advance.
    Inject genuine Bambu P1S Linear/Pressure Advance (`M900 K<val> L1000 M10`) into
    filament_start_gcode when PA is enabled or explicitly overridden.
    """
    f = dict(filament_dict)
    k_val = None
    if k_override is not None:
        k_val = float(k_override)
    else:
        en = f.get("enable_pressure_advance")
        en_flag = en[0] if isinstance(en, list) and en else en
        if str(en_flag) in ("1", "true", "True"):
            pa = f.get("pressure_advance")
            pa_raw = pa[0] if isinstance(pa, list) and pa else pa
            if pa_raw is not None:
                try:
                    k_val = float(pa_raw)
                except ValueError:
                    k_val = None

    if k_val is None or k_val <= 0:
        return f

    m900_cmd = f"M900 K{k_val:.4f} L1000 M10 ; calibrated PA"
    cur = f.get("filament_start_gcode")
    if isinstance(cur, list):
        new_list = []
        for entry in cur:
            txt = str(entry)
            if "M900 K" not in txt:
                txt = txt.rstrip() + "\n" + m900_cmd + "\n"
            new_list.append(txt)
        f["filament_start_gcode"] = new_list if new_list else [m900_cmd + "\n"]
    elif isinstance(cur, str):
        f["filament_start_gcode"] = (
            cur if "M900 K" in cur else cur.rstrip() + "\n" + m900_cmd + "\n"
        )
    else:
        f["filament_start_gcode"] = [m900_cmd + "\n"]
    return f


def slice_for_p1s(
    input_path: str,
    output_dir: str,
    output_name: str,
    machine_profile: str = DEFAULT_MACHINE,
    process_profile: str = DEFAULT_PROCESS,
    filament_profile: str = DEFAULT_FILAMENT,
    bed_type: str = "Textured PEI Plate",
    wall_loops: int = None,
    infill_density: str = None,
    infill_pattern: str = None,
    brim_type: str = "no_brim",
    enable_support: bool = False,
    orient: int = 0,
    arrange: int = 1,
    pressure_advance_k: float = None,
    skip_pa_inject: bool = False,
) -> dict:
    if not os.path.isfile(BAMBU_STUDIO_BIN):
        raise RuntimeError(f"Bambu Studio not found at {BAMBU_STUDIO_BIN}")
    if not os.path.isfile(input_path):
        raise FileNotFoundError(f"Input model not found: {input_path}")

    os.makedirs(output_dir, exist_ok=True)
    m = flatten_profile("machine", machine_profile)
    p = flatten_profile("process", process_profile)
    f = flatten_profile("filament", filament_profile)
    if not skip_pa_inject:
        f = inject_pressure_advance(f, k_override=pressure_advance_k)

    # Apply explicit overrides cleanly
    if wall_loops is not None:
        p["wall_loops"] = str(int(wall_loops))
    if infill_density is not None:
        p["sparse_infill_density"] = str(infill_density)
    if infill_pattern:
        p["sparse_infill_pattern"] = str(infill_pattern)
    if brim_type is not None:
        bt = str(brim_type).strip()
        try:
            bw = float(bt)
        except ValueError:
            bw = None
        if bw is not None:
            if bw > 0:
                p["brim_type"] = "outer_only"
                p["brim_width"] = str(int(bw) if bw.is_integer() else bw)
            else:
                p["brim_type"] = "no_brim"
                p["brim_width"] = "0"
        elif bt:
            p["brim_type"] = bt
    p["enable_support"] = "1" if enable_support else "0"

    # Verify we actually got the genuine P1S start gcode
    start_gc = str(m.get("machine_start_gcode", ""))
    if "P1S" not in start_gc or len(start_gc) < 2000:
        raise RuntimeError(f"Unexpected machine_start_gcode (len={len(start_gc)}) — refusing to slice unsafe G-code!")

    with tempfile.TemporaryDirectory(prefix="bambu_slice_") as tmp:
        mp = os.path.join(tmp, "machine.json")
        pp = os.path.join(tmp, "process.json")
        fp = os.path.join(tmp, "filament.json")
        with open(mp, "w", encoding="utf-8") as fh:
            json.dump(m, fh, indent=2)
        with open(pp, "w", encoding="utf-8") as fh:
            json.dump(p, fh, indent=2)
        with open(fp, "w", encoding="utf-8") as fh:
            json.dump(f, fh, indent=2)

        slice_out_tmp = os.path.join(tmp, "out")
        os.makedirs(slice_out_tmp, exist_ok=True)

        cmd = [
            BAMBU_STUDIO_BIN,
            "--curr-bed-type", bed_type,
            "--arrange", str(int(arrange)),
            "--orient", str(int(orient)),
            "--load-settings", f"{mp};{pp}",
            "--load-filaments", fp,
            "--slice", "0",
            "--outputdir", slice_out_tmp,
            "--export-3mf", output_name,
            input_path,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        tmp_3mf = os.path.join(slice_out_tmp, output_name)
        if proc.returncode != 0 or not os.path.isfile(tmp_3mf):
            raise RuntimeError(
                f"Bambu Studio slice failed (rc={proc.returncode}): {proc.stderr[-800:] or proc.stdout[-800:]}"
            )

        final_3mf = os.path.join(output_dir, output_name)
        os.replace(tmp_3mf, final_3mf)

    # Verify the generated G-code inside the 3MF
    summary = verify_sliced_3mf(final_3mf)
    try:
        import filament_tracker
        filament_tracker.index_3mf(final_3mf)
    except Exception:
        pass
    return summary


def verify_sliced_3mf(path_3mf: str) -> dict:
    with zipfile.ZipFile(path_3mf, "r") as z:
        names = z.namelist()
        if "Metadata/plate_1.gcode" not in names:
            raise RuntimeError("Sliced 3MF is missing Metadata/plate_1.gcode!")
        gcode = z.read("Metadata/plate_1.gcode").decode("utf-8", errors="ignore")

    def grab(pattern):
        m = re.search(pattern, gcode)
        return m.group(1).strip() if m else None

    has_p1s_header = ";===== machine: P1S-0.4" in gcode
    has_ams_load = "M620" in gcode
    has_bed_heat = bool(re.search(r"^M140 S(5[0-9]|6[0-9]|7[0-9]|8[0-9]|9[0-9])", gcode, re.M))
    has_nozzle_heat = bool(re.search(r"^M109 S(19[0-9]|2[0-7][0-9])", gcode, re.M))
    m900_lines = re.findall(r"^M900\s+K[^\n]+", gcode, re.M)

    info = {
        "output_path": path_3mf,
        "size_kb": round(os.path.getsize(path_3mf) / 1024.0, 1),
        "printer_model": grab(r"; printer_model = (.+)"),
        "bed_type": grab(r"; curr_bed_type = (.+)"),
        "layer_height": grab(r"; layer_height = (.+)"),
        "total_layers": grab(r"; total layer number: (\d+)"),
        "max_z_mm": grab(r"; max_z_height: ([\d.]+)"),
        "estimated_time": grab(r"; total estimated time: (.+)"),
        "filament_weight_g": grab(r"; total filament weight \[g\] : ([\d.]+)"),
        "filament_length_mm": grab(r"; total filament length \[mm\] : ([\d.]+)"),
        "nozzle_temp_c": grab(r"; nozzle_temperature = (.+)"),
        "textured_plate_temp_c": grab(r"; textured_plate_temp = (.+)"),
        "filament_flow_ratio": grab(r"; filament_flow_ratio = (.+)"),
        "outer_wall_speed": grab(r"; outer_wall_speed = (.+)"),
        "m900_pa_commands": len(m900_lines),
        "m900_sample": m900_lines[0] if m900_lines else None,
        "genuine_p1s_start_gcode": has_p1s_header,
        "has_ams_load_gcode": has_ams_load,
        "has_bed_heat_cmd": has_bed_heat,
        "has_nozzle_heat_cmd": has_nozzle_heat,
    }
    if not (has_p1s_header and has_ams_load and has_bed_heat and has_nozzle_heat):
        raise RuntimeError(f"G-code safety verification FAILED: {json.dumps(info, ensure_ascii=False)}")
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input_path")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--output-name", required=True)
    ap.add_argument("--process", default=DEFAULT_PROCESS)
    ap.add_argument("--filament", default=DEFAULT_FILAMENT)
    ap.add_argument("--walls", type=int, default=None)
    ap.add_argument("--infill", default=None)
    ap.add_argument("--infill-pattern", default=None)
    ap.add_argument("--brim", default="no_brim")
    ap.add_argument("--support", action="store_true")
    ap.add_argument("--k", type=float, default=None, help="Override Pressure Advance K-factor")
    args = ap.parse_args()

    res = slice_for_p1s(
        input_path=args.input_path,
        output_dir=args.output_dir,
        output_name=args.output_name,
        process_profile=args.process,
        filament_profile=args.filament,
        wall_loops=args.walls,
        infill_density=args.infill,
        infill_pattern=args.infill_pattern,
        brim_type=args.brim,
        enable_support=args.support,
        pressure_advance_k=args.k,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

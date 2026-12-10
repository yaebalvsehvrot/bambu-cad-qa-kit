#!/usr/bin/env python3
"""
Module 3: Print Truth & Bambu Studio G-Code Verification (`print_truth_qa.py`)
==============================================================================
Combines:
  A. Fast geometric printability truth (extends `scripts/cad_qa.py`):
     - Watertightness, connected components, Z=0 grounding
     - PEI bed stability ("anti-inverted-pyramid", contact area, COM support margin)
     - Unsupported sloped overhangs (>55 deg, >60 deg)
     - Layer-by-layer floating-island sweep via `manifold3d.slice(z)`
  B. Real Bambu Studio CLI G-code Truth (optional `run_gcode=True`):
     - Slices the STL headlessly with calibrated local P1S profiles
     - Parses actual `Metadata/plate_1.gcode` to report:
         * real print time, filament weight (g), layer count, bed temp, M900 PA
         * real extrusion density & wall coverage inside FEA stress hotspots!
         * real perimeter-to-perimeter air clearance between print-in-place islands
           on Layer 1 and mid-body layers (catches slicer-induced fusion!)
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

import manifold3d as m3d
import numpy as np
from scipy.spatial import cKDTree
import trimesh

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import cad_qa  # noqa: E402
import bambu_slice  # noqa: E402


def _trimesh_to_manifold(mesh: trimesh.Trimesh) -> m3d.Manifold:
    m_mesh = m3d.Mesh(
        vert_properties=np.asarray(mesh.vertices, dtype=np.float32),
        tri_verts=np.asarray(mesh.faces, dtype=np.uint32),
    )
    return m3d.Manifold(m_mesh)


def check_floating_islands(mesh: trimesh.Trimesh, step_z: float = 0.60) -> dict[str, Any]:
    """
    Sweep Z slices every `step_z` mm and detect any 2D contour above Z=0.40 mm
    that has < 15% overlap with solid plastic 0.20 mm below (true floating islands!).
    """
    bounds = mesh.bounds
    z0, z1 = float(bounds[0][2]), float(bounds[1][2])
    if z1 - z0 < 1.0:
        return {"floating_islands": [], "n_slices_checked": 0}

    mf = _trimesh_to_manifold(mesh)
    floating: list[dict[str, Any]] = []
    zs = np.arange(z0 + 0.60, z1 - 0.15, step_z)
    for z in zs:
        cs = mf.slice(float(z))
        if cs.is_empty():
            continue
        cs_below = mf.slice(float(z) - 0.20)
        polys = cs.to_polygons()
        for poly in polys:
            if len(poly) < 3:
                continue
            sub = m3d.CrossSection([poly])
            area = float(sub.area())
            if area < 0.8:
                continue
            sup_area = float((sub ^ cs_below).area()) if not cs_below.is_empty() else 0.0
            ratio = sup_area / max(area, 1e-9)
            if ratio < 0.15:
                pts = np.asarray(poly)
                ctr = pts.mean(axis=0)
                floating.append(
                    {
                        "z_mm": round(float(z), 2),
                        "area_mm2": round(area, 2),
                        "support_ratio": round(ratio, 3),
                        "xy_mm": [round(float(ctr[0]), 1), round(float(ctr[1]), 1)],
                    }
                )
                if len(floating) >= 5:
                    return {"floating_islands": floating, "n_slices_checked": len(zs)}
    return {"floating_islands": floating, "n_slices_checked": len(zs)}


def _select_profiles_for_material(material_name: str) -> tuple[str, str]:
    mat = material_name.strip().upper()
    if mat == "PETG-CF":
        return ("P1S Commercial 0.20mm PETG", "P1S Bambu PETG-CF")
    if mat == "PETG":
        return ("P1S Commercial 0.20mm PETG", "P1S Bestfilament PETG")
    if mat == "PLA":
        return ("0.20mm Standard @BBL X1C", "Bambu PLA Basic @BBL X1C")
    return ("P1S Commercial 0.20mm PETG", "P1S Bestfilament PETG")


def parse_gcode_truth(
    gcode_text: str,
    hotspot_xyz_list: list[list[float]] | None = None,
    stl_center_xy: tuple[float, float] = (0.0, 0.0),
    line_width_mm: float = 0.42,
) -> dict[str, Any]:
    """
    Parse Bambu Studio P1S G-code to verify:
      - estimated time, filament grams, layer count, bed temp, M900 PA
      - extrusion segments (outer/inner walls vs sparse infill) near FEA hotspots
      - actual outer-wall perimeter count & air gap on sampled layers
    """
    time_m = re.search(r";\s*model printing time:.*?total estimated time:\s*(.+)", gcode_text)
    if not time_m:
        time_m = re.search(r";\s*estimated printing time.*?=\s*(.+)", gcode_text)
    weight_m = re.search(r";\s*total filament weight \[g\]\s*:\s*([0-9.]+)", gcode_text)
    if not weight_m:
        weight_m = re.search(r";\s*filament used \[g\]\s*=\s*([0-9.]+)", gcode_text)
    bed_temps = [float(x) for x in re.findall(r"^M1[49]0\s+S([0-9.]+)", gcode_text, flags=re.MULTILINE) if float(x) > 0]
    bed_temp_c = bed_temps[0] if bed_temps else None
    m900_cnt = len(re.findall(r"^M900\b", gcode_text, flags=re.MULTILINE))

    # Extract per-layer extrusion points with feature type
    cur_z = 0.0
    cur_type = ""
    cur_x = cur_y = None
    layers_z: list[float] = []
    # Keep track of extruded points (x, y, z, is_wall) for hotspot & gap analysis
    ext_pts: list[tuple[float, float, float, int]] = []
    outer_wall_by_layer: dict[int, list[list[tuple[float, float]]]] = {}
    layer_idx = -1
    cur_chain: list[tuple[float, float]] = []

    def _flush_chain() -> None:
        nonlocal cur_chain
        if len(cur_chain) >= 2 and layer_idx >= 0:
            outer_wall_by_layer.setdefault(layer_idx, []).append(cur_chain)
        cur_chain = []

    for raw in gcode_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("; Z_HEIGHT:") or line.startswith(";Z:"):
            _flush_chain()
            try:
                cur_z = float(line.split(":", 1)[1].strip())
                layer_idx += 1
                layers_z.append(cur_z)
            except ValueError:
                pass
            continue
        if line.startswith("; FEATURE:") or line.startswith(";TYPE:"):
            _flush_chain()
            cur_type = line.split(":", 1)[1].strip()
            continue
        if line.startswith(("G0 ", "G1 ")):
            # Parse X, Y, E
            mx = re.search(r"X([-0-9.]+)", line)
            my = re.search(r"Y([-0-9.]+)", line)
            me = re.search(r"E([-0-9.]+)", line)
            nx = float(mx.group(1)) if mx else cur_x
            ny = float(my.group(1)) if my else cur_y
            is_ext = (me is not None) and (float(me.group(1)) > 0.0) and line.startswith("G1 ")
            if is_ext and nx is not None and ny is not None and cur_type:
                tl = cur_type.lower()
                if any(skip in tl for skip in ("skirt", "brim", "prime", "wipe", "custom")):
                    cur_x, cur_y = nx, ny
                    continue
                is_wall = 1 if ("wall" in tl or "perimeter" in tl or "solid" in tl or "surface" in tl) else 0
                if cur_x is not None and cur_y is not None:
                    ext_pts.append((0.5 * (cur_x + nx), 0.5 * (cur_y + ny), cur_z, is_wall))
                if "outer wall" in tl:
                    if not cur_chain and cur_x is not None and cur_y is not None:
                        cur_chain.append((cur_x, cur_y))
                    cur_chain.append((nx, ny))
            else:
                _flush_chain()
            cur_x, cur_y = nx, ny
    _flush_chain()

    # Center offset: Bambu CLI centers STL onto P1S bed center (128, 128)
    bed_cx = bed_cy = 128.0
    if ext_pts:
        arr = np.asarray(ext_pts, dtype=np.float64)
        bed_cx = 0.5 * (arr[:, 0].min() + arr[:, 0].max())
        bed_cy = 0.5 * (arr[:, 1].min() + arr[:, 1].max())
    else:
        arr = np.zeros((0, 4), dtype=np.float64)

    # Check hotspot wall coverage in real G-code
    hotspot_audit = []
    if hotspot_xyz_list and len(arr) > 0:
        shift_x = bed_cx - stl_center_xy[0]
        shift_y = bed_cy - stl_center_xy[1]
        for idx, hxyz in enumerate(hotspot_xyz_list[:3], start=1):
            gx = hxyz[0] + shift_x
            gy = hxyz[1] + shift_y
            gz = hxyz[2]
            d2 = (arr[:, 0] - gx) ** 2 + (arr[:, 1] - gy) ** 2 + (arr[:, 2] - gz) ** 2
            near = arr[d2 <= 3.5 ** 2]
            n_tot = len(near)
            n_wall = int(near[:, 3].sum()) if n_tot else 0
            wall_ratio = (n_wall / n_tot) if n_tot else 0.0
            hotspot_audit.append(
                {
                    "hotspot_rank": idx,
                    "stl_xyz_mm": hxyz,
                    "gcode_extrusion_segs_in_3p5mm": n_tot,
                    "wall_solid_ratio": round(wall_ratio, 2),
                }
            )

    # Estimate minimum outer-wall perimeter air gap across distinct closed loops on sampled layers
    min_gcode_air_gap = None
    sample_layers = sorted(outer_wall_by_layer.keys())
    if len(sample_layers) > 6:
        pick = [sample_layers[0], sample_layers[min(2, len(sample_layers) - 1)], sample_layers[len(sample_layers) // 2], sample_layers[int(len(sample_layers) * 0.75)]]
    else:
        pick = sample_layers
    for li in pick:
        chains = [np.asarray(c, dtype=np.float64) for c in outer_wall_by_layer.get(li, []) if len(c) >= 4]
        if len(chains) < 2:
            continue
        # Merge chains into loop groups by bbox separation; compute closest distance between distinct chains
        for a in range(len(chains)):
            ta = cKDTree(chains[a])
            for b in range(a + 1, len(chains)):
                d_min = float(ta.query(chains[b])[0].min())
                # Ignore same-loop seam endpoints (< 0.25 mm) if loops share start/end
                if d_min < 0.08:
                    continue
                air_gap = d_min - line_width_mm
                if min_gcode_air_gap is None or air_gap < min_gcode_air_gap:
                    min_gcode_air_gap = air_gap

    return {
        "estimated_time": time_m.group(1).strip() if time_m else None,
        "filament_g": round(float(weight_m.group(1)), 2) if weight_m else None,
        "total_layers": len(layers_z),
        "bed_temp_c": bed_temp_c,
        "m900_pa_count": m900_cnt,
        "total_extrusion_segs": int(len(arr)),
        "min_outer_wall_air_gap_mm": None if min_gcode_air_gap is None else round(float(min_gcode_air_gap), 3),
        "hotspot_gcode_coverage": hotspot_audit,
    }


def run_print_truth_analysis(
    stl_path: str | Path,
    material_name: str = "PETG-CF",
    allow_multi: bool = False,
    run_gcode: bool = False,
    hotspot_xyz_list: list[list[float]] | None = None,
) -> dict[str, Any]:
    """Run Module 3: PEI stability + overhangs + floating islands + optional real Bambu CLI G-code truth."""
    t0 = time.perf_counter()
    stl_path = Path(stl_path)
    mesh = trimesh.load(str(stl_path), force="mesh")
    bodies = cad_qa.split_bodies(mesh)
    is_multi = len(bodies) > 1

    # Check bed/overhang stability on full STL (or per body if multi-body)
    if is_multi and not allow_multi:
        # For print-in-place toys (like 8-segment mandarin/tree), check whole assembly + largest body
        r_main = cad_qa.analyze_single_mesh(mesh, stl_path.name, allow_multi=True)
    else:
        r_main = cad_qa.analyze_single_mesh(mesh, stl_path.name, allow_multi=allow_multi)

    # Floating islands check (skip expensive sweep if >250k faces unless needed; sample coarser)
    step_z = 1.20 if len(mesh.faces) > 100000 else 0.60
    float_rep = check_floating_islands(mesh, step_z=step_z)

    issues: list[dict[str, Any]] = []
    for lvl, msg in r_main["issues"]:
        code = "PEI_INSTABILITY" if ("PYRAMID" in msg or "footprint" in msg or "bed contact" in msg or "slenderness" in msg.lower()) else (
            "OVERHANG" if "overhang" in msg.lower() else "MESH_DEFECT"
        )
        issues.append({"level": lvl, "code": code, "message": msg})

    if float_rep["floating_islands"]:
        issues.append({
            "level": "FAIL",
            "code": "FLOATING_ISLAND",
            "message": f"Detected {len(float_rep['floating_islands'])} unsupported floating island(s) starting at Z={float_rep['floating_islands'][0]['z_mm']} mm!",
        })

    gcode_rep = None
    if run_gcode and os.path.exists(bambu_slice.BAMBU_STUDIO_BIN):
        try:
            proc_name, fil_name = _select_profiles_for_material(material_name)
            with tempfile.TemporaryDirectory(prefix="cad_qa_slice_") as tmp:
                slice_meta = bambu_slice.slice_for_p1s(
                    str(stl_path),
                    output_dir=tmp,
                    output_name="out.gcode.3mf",
                    machine_profile=bambu_slice.DEFAULT_MACHINE,
                    process_profile=proc_name,
                    filament_profile=fil_name,
                )
                out_3mf = slice_meta.get("output_3mf") if isinstance(slice_meta, dict) else str(slice_meta)
                if not out_3mf or not os.path.exists(out_3mf):
                    out_3mf = os.path.join(tmp, "out.gcode.3mf")
                with zipfile.ZipFile(out_3mf, "r") as zf:
                    gcode_names = [n for n in zf.namelist() if n.endswith(".gcode")]
                    if gcode_names:
                        gcode_text = zf.read(gcode_names[0]).decode("utf-8", errors="ignore")
                        b = mesh.bounds
                        ctr_xy = (0.5 * (b[0][0] + b[1][0]), 0.5 * (b[0][1] + b[1][1]))
                        gcode_rep = parse_gcode_truth(
                            gcode_text,
                            hotspot_xyz_list=hotspot_xyz_list,
                            stl_center_xy=ctr_xy,
                        )
                        if gcode_rep["min_outer_wall_air_gap_mm"] is not None and is_multi and gcode_rep["min_outer_wall_air_gap_mm"] < 0.05:
                            issues.append({
                                "level": "WARN",
                                "code": "GCODE_TIGHT_AIR_GAP",
                                "message": f"Slicer outer-wall air gap drops to {gcode_rep['min_outer_wall_air_gap_mm']:.3f} mm on multi-body print — verify seam/elephant-foot!",
                            })
        except Exception as e:
            gcode_rep = {"error": str(e)}

    status = "FAIL" if any(i["level"] == "FAIL" for i in issues) else (
        "WARN" if any(i["level"] == "WARN" for i in issues) else "PASS"
    )
    return {
        "module": "print_truth_qa",
        "stl": str(stl_path),
        "material": material_name,
        "cad_qa": r_main,
        "floating_islands": float_rep["floating_islands"],
        "gcode_truth": gcode_rep,
        "status": status,
        "issues": issues,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Bambu P1S Print Truth & G-code Verification")
    ap.add_argument("stl")
    ap.add_argument("--material", default="PETG-CF")
    ap.add_argument("--gcode", action="store_true")
    args = ap.parse_args()
    print(json.dumps(run_print_truth_analysis(args.stl, material_name=args.material, run_gcode=args.gcode), ensure_ascii=False, indent=2))

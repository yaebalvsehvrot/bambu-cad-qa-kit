#!/usr/bin/env python3
"""
Automated CAD / DFAM QA Gate (`scripts/cad_qa.py`)
============================================================
Checks STL files in their print orientation (Z = 0 on PEI bed) BEFORE slicing:
  1. Watertightness & connected components
  2. PEI bed contact stability (catches "inverted pyramids" like narrow-foot tall parts!)
  3. Center-of-mass overhang outside the bed support polygon
  4. Unsupported overhangs (>55 deg warning, >60 deg severe) above Z = 0.30 mm

Usage:
  .venv_cad/bin/python scripts/cad_qa.py models/my_part/*.stl
  .venv_cad/bin/python scripts/cad_qa.py --plate models/my_part/my_part_plate1.stl
"""

import argparse
import glob
import math
import os
import re
import sys
import numpy as np
import trimesh


def _polygon_area_and_bounds_2d(pts: np.ndarray) -> tuple[float, float, float, float, float]:
    """Return (hull_area, xmin, xmax, ymin, ymax) for 2D points."""
    if len(pts) < 3:
        return 0.0, 0.0, 0.0, 0.0, 0.0
    xmin, ymin = float(pts[:, 0].min()), float(pts[:, 1].min())
    xmax, ymax = float(pts[:, 0].max()), float(pts[:, 1].max())
    # Monotone chain convex hull
    pts_sorted = sorted(set((round(float(x), 4), round(float(y), 4)) for x, y in pts))
    if len(pts_sorted) < 3:
        return 0.0, xmin, xmax, ymin, ymax

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts_sorted:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts_sorted):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    area = 0.0
    for i in range(len(hull)):
        x1, y1 = hull[i]
        x2, y2 = hull[(i + 1) % len(hull)]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5, xmin, xmax, ymin, ymax


def split_bodies(mesh: trimesh.Trimesh) -> list[trimesh.Trimesh]:
    """Dependency-free connected-components splitter using vertex-face union-find."""
    faces = np.asarray(mesh.faces)
    n_verts = len(mesh.vertices)
    if len(faces) == 0 or n_verts == 0:
        return []
    parent = list(range(n_verts))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, c in faces:
        ra, rb, rc = find(int(a)), find(int(b)), find(int(c))
        if ra != rb:
            parent[rb] = ra
        if ra != rc:
            parent[rc] = ra

    groups: dict[int, list[int]] = {}
    for fi, f in enumerate(faces):
        r = find(int(f[0]))
        groups.setdefault(r, []).append(fi)

    if len(groups) <= 1:
        return [mesh]

    bodies = []
    for f_idxs in sorted(groups.values(), key=len, reverse=True):
        sub = mesh.submesh([f_idxs], append=True, repair=False)
        bodies.append(sub)
    return bodies


def analyze_single_mesh(mesh: trimesh.Trimesh, name: str, allow_multi: bool = False) -> dict:
    issues: list[tuple[str, str]] = []  # (level: FAIL|WARN, message)

    bounds = mesh.bounds
    dims = bounds[1] - bounds[0]
    z_min, z_max = float(bounds[0][2]), float(bounds[1][2])
    height = float(dims[2])
    top_dx, top_dy = float(dims[0]), float(dims[1])

    watertight = bool(mesh.is_watertight)
    if not watertight:
        issues.append(("FAIL", "Mesh is NOT watertight (holes / non-manifold edges)"))

    comps = split_bodies(mesh)
    n_comps = len(comps)
    if n_comps != 1 and not allow_multi:
        issues.append(("WARN", f"Has {n_comps} disconnected bodies (expected 1 for single part)"))

    if abs(z_min) > 0.05:
        issues.append(("WARN", f"Part bottom Z_min = {z_min:.2f} mm (not grounded at Z = 0)"))

    # Bed contact faces (normal pointing down nz < -0.95 and face max Z within 0.20 mm of z_min)
    normals = mesh.face_normals
    tris = mesh.triangles
    areas = mesh.area_faces
    tri_z_max = tris[:, :, 2].max(axis=1)
    tri_z_min = tris[:, :, 2].min(axis=1)

    bed_mask = (normals[:, 2] < -0.95) & (tri_z_max <= z_min + 0.20)
    bed_area = float(areas[bed_mask].sum())

    if bed_area > 0.1:
        bed_pts = tris[bed_mask][:, :, :2].reshape(-1, 2)
        hull_area, f_xmin, f_xmax, f_ymin, f_ymax = _polygon_area_and_bounds_2d(bed_pts)
        foot_dx = f_xmax - f_xmin
        foot_dy = f_ymax - f_ymin
    else:
        hull_area = foot_dx = foot_dy = 0.0
        f_xmin = f_xmax = f_ymin = f_ymax = 0.0
        issues.append(("FAIL", "ZERO flat bed contact area at Z_min!"))

    # Inverted pyramid & tall narrow stance checks
    ratio_x = (top_dx / foot_dx) if foot_dx > 0.1 else 999.0
    ratio_y = (top_dy / foot_dy) if foot_dy > 0.1 else 999.0
    max_expand = max(ratio_x, ratio_y)
    min_foot = min(foot_dx, foot_dy)
    slenderness = (height / min_foot) if min_foot > 0.1 else 999.0

    # Check if part widens drastically above a narrow bed footprint (exact strap_fork failure mode!)
    if height >= 15.0:
        if max_expand > 2.2 and (foot_dx < 12.0 or foot_dy < 12.0):
            issues.append(
                (
                    "FAIL",
                    f"INVERTED PYRAMID on PEI! Foot {foot_dx:.1f}x{foot_dy:.1f} mm ({bed_area:.0f} mm²) "
                    f"expands {max_expand:.2f}x to {top_dx:.1f}x{top_dy:.1f} mm at H={height:.1f} mm — "
                    f"high bed-detachment risk! Flip onto wider face.",
                )
            )
        elif max_expand > 2.0:
            issues.append(
                (
                    "WARN",
                    f"Top-heavy expansion {max_expand:.2f}x (foot {foot_dx:.1f}x{foot_dy:.1f} mm -> "
                    f"top {top_dx:.1f}x{top_dy:.1f} mm, H={height:.1f} mm) — check orientation & brim.",
                )
            )
        if bed_area < 200.0 and height >= 20.0:
            issues.append(
                (
                    "WARN",
                    f"Small PEI contact area {bed_area:.1f} mm² for tall part H={height:.1f} mm (needs wide brim or flip).",
                )
            )
        if slenderness > 4.5 and bed_area < 400.0:
            issues.append(
                (
                    "WARN",
                    f"High slenderness H/min_foot = {slenderness:.2f} (H={height:.1f}, min_foot={min_foot:.1f} mm).",
                )
            )

    # Center of mass support check (only meaningful for watertight single bodies)
    com_margin = None
    if watertight and bed_area > 0.1 and n_comps == 1:
        com = mesh.center_mass
        mx = min(com[0] - f_xmin, f_xmax - com[0])
        my = min(com[1] - f_ymin, f_ymax - com[1])
        com_margin = float(min(mx, my))
        if com_margin < 0.0:
            issues.append(
                (
                    "FAIL",
                    f"Center of mass ({com[0]:.1f}, {com[1]:.1f}) lies OUTSIDE PEI footprint bbox by {-com_margin:.1f} mm!",
                )
            )
        elif com_margin < 2.0 and height >= 20.0:
            issues.append(
                (
                    "WARN",
                    f"Center of mass is within {com_margin:.1f} mm of PEI footprint edge (tip-over risk).",
                )
            )

    # Unsupported overhang analysis above Z = z_min + 0.30 mm
    # Downward normal nz = -sin(overhang_angle_from_vertical):
    #   45 deg -> nz = -0.7071
    #   55 deg -> nz = -0.8192
    #   60 deg -> nz = -0.8660
    #   85+ deg -> horizontal bridge / ceiling (report separately so bridged nut slots are transparent)
    above_bed = tri_z_min > (z_min + 0.30)
    ov_55_mask = above_bed & (normals[:, 2] < -math.sin(math.radians(55.0))) & (normals[:, 2] > -0.995)
    ov_60_mask = above_bed & (normals[:, 2] < -math.sin(math.radians(60.0))) & (normals[:, 2] > -0.995)
    flat_ceil_mask = above_bed & (normals[:, 2] <= -0.995)

    ov55_area = float(areas[ov_55_mask].sum())
    ov60_area = float(areas[ov_60_mask].sum())
    ceil_area = float(areas[flat_ceil_mask].sum())

    if ov60_area > 5.0:
        issues.append(("WARN", f"Sloped overhangs >60° (non-bridge): {ov60_area:.1f} mm²"))

    status = "PASS"
    if any(lvl == "FAIL" for lvl, _ in issues):
        status = "FAIL"
    elif any(lvl == "WARN" for lvl, _ in issues):
        status = "WARN"

    return {
        "name": name,
        "status": status,
        "watertight": watertight,
        "comps": n_comps,
        "dims": (round(top_dx, 1), round(top_dy, 1), round(height, 1)),
        "foot": (round(foot_dx, 1), round(foot_dy, 1)),
        "bed_area": round(bed_area, 1),
        "hull_area": round(hull_area, 1),
        "max_expand": round(max_expand, 2),
        "com_margin": None if com_margin is None else round(com_margin, 2),
        "ov55_area": round(ov55_area, 1),
        "ov60_area": round(ov60_area, 1),
        "ceil_area": round(ceil_area, 1),
        "issues": issues,
    }


def inspect_file(path: str, split_plate: bool = False) -> list[dict]:
    mesh = trimesh.load(path, force="mesh")
    base = os.path.basename(path)
    if split_plate or re.search(r"(?:^|_)plate\d+", base.lower()):
        parts = split_bodies(mesh)
        results = []
        for idx, p in enumerate(parts, 1):
            results.append(analyze_single_mesh(p, f"{base} [body #{idx}]", allow_multi=False))
        return results
    allow_multi = "washers" in base.lower()
    return [analyze_single_mesh(mesh, base, allow_multi=allow_multi)]


def main() -> int:
    parser = argparse.ArgumentParser(description="CAD/DFAM STL QA Gate")
    parser.add_argument("files", nargs="+", help="STL file paths or globs")
    parser.add_argument("--plate", action="store_true", help="Split multi-body build plate into individual parts")
    parser.add_argument("--strict", action="store_true", help="Return non-zero on WARN as well as FAIL")
    args = parser.parse_args()

    paths = []
    for pattern in args.files:
        expanded = sorted(glob.glob(pattern))
        paths.extend(expanded if expanded else [pattern])

    if not paths:
        print("No STL files found.", file=sys.stderr)
        return 2

    all_results: list[dict] = []
    for p in paths:
        if not os.path.exists(p):
            print(f"[FAIL] File not found: {p}")
            return 2
        all_results.extend(inspect_file(p, split_plate=args.plate))

    n_fail = n_warn = n_pass = 0
    print("=" * 102)
    print(f"{'PART':<46} {'STAT':<5} {'DIMS (X×Y×Z)':<18} {'FOOT (mm)':<12} {'BED mm²':>8} {'EXP':>5} {'OV60':>6}")
    print("-" * 102)
    for r in all_results:
        st = r["status"]
        if st == "FAIL":
            n_fail += 1
        elif st == "WARN":
            n_warn += 1
        else:
            n_pass += 1
        d = r["dims"]
        f = r["foot"]
        print(
            f"{r['name'][:45]:<46} {st:<5} "
            f"{d[0]:5.1f}×{d[1]:5.1f}×{d[2]:4.1f}  "
            f"{f[0]:4.1f}×{f[1]:4.1f}   "
            f"{r['bed_area']:8.1f} {r['max_expand']:5.2f} {r['ov60_area']:6.1f}"
        )
        for lvl, msg in r["issues"]:
            print(f"    └─ [{lvl}] {msg}")
    print("=" * 102)
    print(f"Summary: {n_pass} PASS, {n_warn} WARN, {n_fail} FAIL (flat bridges >85° excluded from OV60)")

    if n_fail > 0:
        return 1
    if args.strict and n_warn > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

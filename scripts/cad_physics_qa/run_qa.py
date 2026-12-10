#!/usr/bin/env python3
"""
Bambu P1S Unified Physics-Grounded CAD & DfAM QA CLI (`scripts/cad_physics_qa/run_qa.py`)
=========================================================================================
Single entry point for both humans and LLM agents:
  - Module 1: Orthotropic Voxel-FEA Worst-Case Weakness Map (with heatmap PNG)
  - Module 2: 6-DOF SDF + RRT Assembly Kinematics, Clearance & Ring Mobility (with storyboard PNG)
  - Module 3: Print Truth (PEI stability, overhangs, floating islands, optional Bambu CLI G-code)

Usage:
  PYTHONPATH=. .venv_cad/bin/python scripts/cad_physics_qa/run_qa.py model.stl \
      --material PETG-CF --cold --out-dir /tmp/qa_out
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import trimesh

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.cad_physics_qa.kinematics_qa import run_kinematics_analysis, split_trimesh_bodies
from scripts.cad_physics_qa.print_truth_qa import run_print_truth_analysis
from scripts.cad_physics_qa.weakness_map import run_weakness_analysis


def run_full_cad_physics_qa(
    stl_paths: str | Path | list[str | Path],
    material: str = "PETG-CF",
    cold_weather: bool = False,
    bonded: bool = False,
    modes: list[str] | None = None,
    run_gcode: bool = False,
    out_dir: str | Path | None = None,
    target_voxels: int = 5000,
    n_pads: int = 24,
) -> dict[str, Any]:
    """
    Run all applicable deterministic physics QA modules on one STL (or assembly of STLs).
    When `bonded=True`, multiple STLs are evaluated individually for printability (PEI/overhangs)
    and as ONE rigidly bonded/bolted unit for Orthotropic FEA strength (skipping moving-part RRT).
    """
    t0 = time.perf_counter()
    if isinstance(stl_paths, (str, Path)):
        paths = [Path(stl_paths)]
    else:
        paths = [Path(p) for p in stl_paths]
    primary_stl = paths[0]

    out_path = Path(out_dir) if out_dir is not None else None
    if out_path is not None:
        out_path.mkdir(parents=True, exist_ok=True)

    # Auto-detect whether STL is multi-body assembly if modes not explicitly specified
    mesh0 = trimesh.load(str(primary_stl), force="mesh")
    n_bodies0 = len(split_trimesh_bodies(mesh0))
    is_assembly = len(paths) > 1 or n_bodies0 >= 2

    if modes is None:
        active_modes = ["print_truth"]
        if bonded:
            active_modes.append("weakness")
        else:
            if is_assembly:
                active_modes.append("kinematics")
            # Always run weakness map on single-body structural parts (skip massive 8-segment fidget toys unless asked)
            if (not is_assembly) or n_bodies0 <= 3:
                active_modes.append("weakness")
    else:
        active_modes = list(modes)

    report: dict[str, Any] = {
        "stls": [str(p) for p in paths],
        "material": material,
        "cold_weather": cold_weather,
        "bonded": bonded,
        "n_bodies_detected": n_bodies0 if len(paths) == 1 else len(paths),
        "modes_run": active_modes,
        "modules": {},
        "artifacts": [],
        "all_issues": [],
    }

    hotspots: list[list[float]] = []

    if "weakness" in active_modes:
        png = (out_path / f"{primary_stl.stem}_weakness_map.png") if out_path else None
        w_res = run_weakness_analysis(
            paths if bonded else primary_stl,
            material_name=material,
            cold_weather=cold_weather,
            bonded=bonded,
            target_voxels=target_voxels,
            n_pads=n_pads,
            render_png_path=png,
        )
        report["modules"]["weakness_map"] = w_res
        if w_res.get("render_png"):
            report["artifacts"].append(w_res["render_png"])
        hotspots = [s["hotspot_xyz_mm"] for s in w_res.get("top_scenarios", [])[:3]]
        if w_res["status"] in ("FAIL", "WARN"):
            s0 = w_res["top_scenarios"][0]
            report["all_issues"].append(
                {
                    "module": "weakness_map",
                    "level": w_res["status"],
                    "code": s0["failure_mode"],
                    "message": (
                        f"Worst breaking load = {s0['break_force_kgf']:.2f} kgf ({s0['failure_mode']}) "
                        f"at {s0['hotspot_xyz_mm']} (t≈{s0['hotspot_local_thick_mm']:.1f} mm, {s0['scenario_type']})"
                    ),
                }
            )

    if "kinematics" in active_modes:
        png = (out_path / f"{primary_stl.stem}_escape_storyboard.png") if out_path else None
        k_res = run_kinematics_analysis(paths, render_png_path=png)
        report["modules"]["kinematics_qa"] = k_res
        if k_res.get("render_png"):
            report["artifacts"].append(k_res["render_png"])
        for iss in k_res.get("issues", []):
            report["all_issues"].append({"module": "kinematics_qa", **iss})

    if "print_truth" in active_modes or run_gcode:
        if bonded and len(paths) > 1:
            per_part = [
                run_print_truth_analysis(
                    p,
                    material_name=material,
                    run_gcode=run_gcode,
                    hotspot_xyz_list=hotspots or None if idx == 0 else None,
                )
                for idx, p in enumerate(paths)
            ]
            p_statuses = [pp["status"] for pp in per_part]
            p_overall = "FAIL" if "FAIL" in p_statuses else ("WARN" if "WARN" in p_statuses else "PASS")
            all_p_issues = []
            for pp in per_part:
                for iss in pp.get("issues", []):
                    tagged = {"part": Path(pp["stl"]).name, **iss}
                    all_p_issues.append(tagged)
                    report["all_issues"].append({"module": "print_truth_qa", **tagged})
            report["modules"]["print_truth_qa"] = {
                "module": "print_truth_qa",
                "status": p_overall,
                "parts": per_part,
                "issues": all_p_issues,
            }
        else:
            p_res = run_print_truth_analysis(
                primary_stl,
                material_name=material,
                run_gcode=run_gcode,
                hotspot_xyz_list=hotspots or None,
            )
            report["modules"]["print_truth_qa"] = p_res
            for iss in p_res.get("issues", []):
                report["all_issues"].append({"module": "print_truth_qa", **iss})

    # Overall deterministic status (strictest of all modules)
    statuses = [m.get("status", "PASS") for m in report["modules"].values()]
    if "FAIL" in statuses:
        overall = "FAIL"
    elif "WARN" in statuses:
        overall = "WARN"
    else:
        overall = "PASS"

    report["overall_status"] = overall
    report["elapsed_sec"] = round(time.perf_counter() - t0, 2)

    if out_path is not None:
        json_path = out_path / f"{primary_stl.stem}_qa_report.json"
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["report_json"] = str(json_path)

    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Bambu P1S Physics-Grounded CAD & DfAM QA Runner")
    ap.add_argument("stls", nargs="+", help="STL file path(s)")
    ap.add_argument("--material", default="PETG-CF", help="PETG-CF | PETG | PLA | TPU")
    ap.add_argument("--cold", action="store_true", help="Apply -25 C winter cold derating")
    ap.add_argument("--bonded", action="store_true", help="Treat multiple STLs as one rigidly bolted/bonded assembly for FEA (each checked separately for printability)")
    ap.add_argument("--modes", nargs="+", choices=["weakness", "kinematics", "print_truth"], default=None)
    ap.add_argument("--gcode", action="store_true", help="Also slice via Bambu Studio CLI and verify G-code")
    ap.add_argument("--out-dir", default=None, help="Directory to write JSON report + heatmap/storyboard PNGs")
    ap.add_argument("--voxels", type=int, default=5000)
    ap.add_argument("--pads", type=int, default=24)
    args = ap.parse_args()

    rep = run_full_cad_physics_qa(
        args.stls,
        material=args.material,
        cold_weather=args.cold,
        bonded=args.bonded,
        modes=args.modes,
        run_gcode=args.gcode,
        out_dir=args.out_dir,
        target_voxels=args.voxels,
        n_pads=args.pads,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep["overall_status"] != "FAIL" else 1


if __name__ == "__main__":
    raise SystemExit(main())

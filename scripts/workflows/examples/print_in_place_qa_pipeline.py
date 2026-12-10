"""
Reference Example Workflow: Print-in-Place Helical Mechanism Forensic & Self-Correcting QA Loop.

Real-world example showing how to combine:
  - Phase 1: 4 parallel read-only forensic auditors (Geometry/Kinematics, Full-Layer G-Code,
    Tribology/Cantilever Binding Physics, and Support-Free Feature Architect)
  - Phase 2: Self-correcting loop (CAD Engineer <-> 3 independent read-only validators:
    Geometry/CAD QA + Full-Layer G-Code QA + Blender Visual Critic) repeating until 3/3 PASS.

Adapt this template when debugging a real printed print-in-place mechanism that binds, fuses, or jams!

Run via `run_workflow`:
  ScriptPath: <repo_root>/scripts/workflows/examples/print_in_place_qa_pipeline.py
  Args: {
    "model_dir": "models/my_helical_fidget",
    "failed_gcode_3mf": "my_fidget_v1.gcode.3mf",
    "reference_stl": "working_reference.stl",
    "max_iters": 3,
    "out_dir": null
  }
"""

import json
import os
from pathlib import Path

ROOT = Path(WORKSPACES[0]) if WORKSPACES else Path.cwd()
MODEL_DIR = ROOT / (args.get("model_dir") or "models/my_helical_fidget")
OUT_DIR = Path(args.get("out_dir") or (MODEL_DIR / "qa_out"))
MAX_ITERS = int(args.get("max_iters", 3))
FAILED_3MF = args.get("failed_gcode_3mf") or ""
REFERENCE_STL = args.get("reference_stl") or ""
BLENDER_BIN = os.environ.get("BLENDER_BIN", "/Applications/Blender.app/Contents/MacOS/Blender")

if not MODEL_DIR.is_dir():
    raise FileNotFoundError(f"Model directory not found: {MODEL_DIR}")

os.makedirs(OUT_DIR, exist_ok=True)

FORENSIC_GEOM_SCHEMA = {
    "type": "object",
    "required": ["root_causes", "comparison_table", "pinch_or_sliver_zones", "recommended_geometry_params", "summary"],
    "properties": {
        "root_causes": {"type": "array", "items": {"type": "string"}},
        "comparison_table": {"type": "string"},
        "pinch_or_sliver_zones": {"type": "array", "items": {"type": "string"}},
        "recommended_geometry_params": {"type": "object"},
        "summary": {"type": "string"},
    },
}

FORENSIC_GCODE_SCHEMA = {
    "type": "object",
    "required": ["root_causes", "fused_or_tight_layers", "slicer_diff", "recommended_slicer_settings", "summary"],
    "properties": {
        "root_causes": {"type": "array", "items": {"type": "string"}},
        "fused_or_tight_layers": {"type": "array", "items": {"type": "string"}},
        "slicer_diff": {"type": "string"},
        "recommended_slicer_settings": {"type": "object"},
        "summary": {"type": "string"},
    },
}

FORENSIC_PHYSICS_SCHEMA = {
    "type": "object",
    "required": ["root_causes", "binding_and_torque_analysis", "stop_lug_diagnosis", "recommended_mechanical_fixes", "summary"],
    "properties": {
        "root_causes": {"type": "array", "items": {"type": "string"}},
        "binding_and_torque_analysis": {"type": "string"},
        "stop_lug_diagnosis": {"type": "string"},
        "recommended_mechanical_fixes": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
}

CAD_BUILD_SCHEMA = {
    "type": "object",
    "required": ["iteration", "version_tag", "changes_implemented", "generated_files", "render_files", "key_metrics", "self_check_notes"],
    "properties": {
        "iteration": {"type": "integer"},
        "version_tag": {"type": "string"},
        "changes_implemented": {"type": "array", "items": {"type": "string"}},
        "generated_files": {"type": "object"},
        "render_files": {"type": "array", "items": {"type": "string"}},
        "key_metrics": {"type": "object"},
        "self_check_notes": {"type": "string"},
    },
}

VALIDATOR_SCHEMA = {
    "type": "object",
    "required": ["validator_name", "verdict", "passed_checks", "critical_defects", "warnings", "required_fixes", "key_numbers"],
    "properties": {
        "validator_name": {"type": "string"},
        "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
        "passed_checks": {"type": "array", "items": {"type": "string"}},
        "critical_defects": {"type": "array", "items": {"type": "string"}},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "required_fixes": {"type": "array", "items": {"type": "string"}},
        "key_numbers": {"type": "object"},
    },
}

phase("1. Multi-Agent Root-Cause Forensics (Print-in-Place Mechanism)")
log("Launching 3 independent read-only forensic agents in parallel...")

prompt_geom = f"""STRICTLY READ-ONLY GEOMETRY & KINEMATICS FORENSIC AUDIT (`{MODEL_DIR}`).
DO NOT modify any repository files. Run read-only Python analysis via `.venv_cad/bin/python -c ...` (`manifold3d`, `trimesh`, `numpy`, `matplotlib`, `PIL`).

Reference STL (if present): `{MODEL_DIR / REFERENCE_STL if REFERENCE_STL else '(none)'}`

Measure quantitatively across Z every 1-2 mm from Z=0.2 mm to top:
1. Connected components, core rod/rail diameter, outer shell thicknesses, and minimum feature sizes.
2. Actual 2D & 3D clearances between ALL adjacent moving bodies (dovetails, gears, threads, stop lugs & pockets in X, Y, AND Z!).
3. Bottom termination (Z=0..3 mm: elephant-foot chamfer/relief?) and top termination (thin sliver hooks or floating overhangs?).
4. Helix pitch / travel stroke and tilted/cocked binding clearance (tilt moving element by 0.5-1.5 deg).

Return exact numbers and recommended geometry parameters via `finish`."""

prompt_gcode = f"""STRICTLY READ-ONLY FULL-LAYER G-CODE & FDM PRINT-IN-PLACE FORENSIC AUDIT (`{MODEL_DIR}`).
DO NOT modify any repository files. Run read-only Python analysis via `.venv_cad/bin/python -c ...`.

Failed printed `.gcode.3mf`: `{MODEL_DIR / FAILED_3MF if FAILED_3MF else '(inspect latest .gcode.3mf in folder)'}`

Inspect **EVERY SINGLE LAYER** and **ALL EXTRUSION FEATURES** (`Outer wall`, `Inner wall`, `Overhang wall`, `Top/Bottom surface`, `Bridge`, `Internal solid infill`, `Gap infill`):
1. Extract slicer config (`wall_generator`, `wall_loops`, line widths, first-layer line width, `elefant_foot_compensation`, `xy_contour_compensation`, `seam_position`, `seam_gap`, overhang cooling/speeds).
2. Group extruded toolpaths into connected islands per layer (excluding prime tower) and detect EVERY layer where islands merge or drop below expected count.
3. Measure true minimum bead-to-bead air gap (centerline distance minus real feature line width) on Layer 1-2, stop-lug ceiling zones, and top tapered zones.
4. Check Z-seam distribution (blobs inside tight clearances weld print-in-place parts!) and travel stringing across narrow gaps.

Return exact layer numbers, Z heights, measured air gaps, root causes, and concrete Bambu Studio slicer settings via `finish`."""

prompt_physics = f"""STRICTLY READ-ONLY MECHANICAL PHYSICS, TRIBOLOGY & BINDING AUDITOR (`{MODEL_DIR}`).
DO NOT modify any repository files. Run read-only Python math via `.venv_cad/bin/python -c ...`.

Analyze all physical reasons a print-in-place sliding/helical mechanism binds or jams right off the P1S bed:
1. Cantilever / drawer-binding ratio (`mu * 2 * e / L_guide`) and torsional/bending stiffness of the core/rails.
2. Helix lead angle vs friction cone and torque-to-axial-force mechanics for real user gestures.
3. FDM stair-stepping ratchet friction on sloped walls, sharp corner ringing/bulge, and closed-ring tolerance stacking.
4. Bidirectional break-free clearance on stop lugs/pockets (never <=0.4 mm vertical gap below an overhang ceiling!).

Return crisp engineering analysis and concrete quantitative fixes via `finish`."""

geom_rep, gcode_rep, phys_rep = await parallel(
    ["geom", "gcode", "physics"],
    lambda kind: (
        agent(prompt_geom, schema=FORENSIC_GEOM_SCHEMA, role="1A. Geometry & Kinematics Forensics")
        if kind == "geom"
        else agent(prompt_gcode, schema=FORENSIC_GCODE_SCHEMA, role="1B. G-Code & FDM Forensics")
        if kind == "gcode"
        else agent(prompt_physics, schema=FORENSIC_PHYSICS_SCHEMA, role="1C. Physics & Binding Auditor")
    ),
)

forensics_bundle = {
    "geometry_forensics": geom_rep,
    "gcode_forensics": gcode_rep,
    "physics_forensics": phys_rep,
}
(OUT_DIR / "phase1_forensics.json").write_text(
    json.dumps(forensics_bundle, ensure_ascii=False, indent=2), encoding="utf-8"
)
log("Phase 1 forensics complete! Saved to phase1_forensics.json")

history = []
final_verdict = "FAIL"
final_build = None
final_validations = None

for it in range(1, MAX_ITERS + 1):
    ver = f"iter{it}"
    phase(f"2.{it} Iteration {it}/{MAX_ITERS}: Build, Slice, Render & 3-Agent Independent QA ({ver})")

    prev_feedback_block = ""
    if history:
        prev_feedback_block = (
            "\n\nPREVIOUS ITERATION FAILED INDEPENDENT QA — FIX EVERY SINGLE DEFECT BELOW:\n"
            + json.dumps(history[-1]["validations"], ensure_ascii=False, indent=2)
        )

    cad_prompt = f"""CAD & SLICING ENGINEER — Iteration {it}/{MAX_ITERS} (`{ver}`, `{MODEL_DIR}`).

STRICT SCOPE:
- Only create/modify files inside `{MODEL_DIR}/` and diagnostic outputs/renders in `{OUT_DIR}/`.
- DO NOT touch `inventory.md`, git, printer MCP tools, or any other `models/` folder.

READ FIRST:
1. `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md`
2. Existing build/verify/slice scripts in `{MODEL_DIR}/`
3. Phase 1 Forensics:
{json.dumps(forensics_bundle, ensure_ascii=False, indent=2)}
{prev_feedback_block}

MANDATORY REQUIREMENTS:
1. Eliminate ALL welding, elephant-foot fusing, Z-seam bridging, cantilever binding, and sliver defects identified in Phase 1.
2. Export a fast 1:1 functional test coupon (`15-25 mm` tall capturing real bottom chamfer + joints + stop lug, ~12-25 g) so the user can test smooth motion before printing the full model.
3. Run `.venv_cad/bin/python {ROOT}/scripts/cad_qa.py` (`--plate` for multi-body STLs) -> 0 FAIL.
4. Slice full model & coupon via `{ROOT}/scripts/bambu_slice.py` (or local slice script) and audit EVERY layer for bead-to-bead air gap >= 0.22 mm and exact island separation.
5. Render crisp diagnostic views (Blender `{BLENDER_BIN}` + matplotlib layer-gap/cross-section plots) into `{OUT_DIR}/` and inspect them via `read_file` before calling `finish`.

Return structured JSON summary via `finish`."""

    build_res = await agent(cad_prompt, schema=CAD_BUILD_SCHEMA, role=f"2.{it}A CAD & Slicing Engineer ({ver})")
    final_build = build_res

    val_geom_prompt = f"""STRICTLY READ-ONLY INDEPENDENT QA VALIDATOR #1: GEOMETRY, KINEMATICS & CAD_QA ({ver}).
DO NOT trust self-reports! Independently run `scripts/cad_qa.py` and Python checks on the ACTUAL exported STLs. Do NOT edit files.

CAD Engineer report:
{json.dumps(build_res, ensure_ascii=False, indent=2)}

Phase 1 root causes:
{json.dumps(forensics_bundle["geometry_forensics"]["root_causes"] + forensics_bundle["physics_forensics"]["root_causes"], ensure_ascii=False, indent=2)}

Verify: 0 `cad_qa.py` FAIL, exact component count, 0 collisions, real 3D gaps across all Z bands (Layer 1, stops, top), generous stop-lug vertical clearance, no thin slivers, and valid 1:1 test coupon. Return PASS only if 100% clean."""

    val_gcode_prompt = f"""STRICTLY READ-ONLY INDEPENDENT QA VALIDATOR #2: FULL-LAYER G-CODE & FDM PRINTABILITY ({ver}).
DO NOT trust self-reports! Independently parse EVERY SINGLE LAYER and ALL extrusion features of the generated `.gcode.3mf` files. Do NOT edit files.

CAD Engineer report:
{json.dumps(build_res, ensure_ascii=False, indent=2)}

Phase 1 G-code root causes:
{json.dumps(forensics_bundle["gcode_forensics"]["root_causes"], ensure_ascii=False, indent=2)}

Verify valid P1S `.gcode.3mf` safety headers, exact island separation on EVERY layer, worst-case bead-to-bead air gap >= 0.22 mm (accounting for real line widths!), safe Z-seam placement, and zero unintended mid-air extrusions. Return PASS only if 100% print-in-place safe."""

    val_visual_prompt = f"""STRICTLY READ-ONLY INDEPENDENT QA VALIDATOR #3: VISUAL & MECHANISM CRITIC ({ver}).
DO NOT edit files. Inspect ALL `render_files` and diagnostic plots in `{OUT_DIR}/` using `read_file`!

CAD Engineer report:
{json.dumps(build_res, ensure_ascii=False, indent=2)}

Evaluate overall proportions, top/bottom finish, stretched/assembled mechanical coherence, PEI print-plate orientation, and cross-section/layer-gap plots. Return PASS only if visually and mechanically solid."""

    v_geom, v_gcode, v_vis = await parallel(
        ["val_geom", "val_gcode", "val_visual"],
        lambda kind: (
            agent(val_geom_prompt, schema=VALIDATOR_SCHEMA, role=f"2.{it}B Geometry & Kinematics QA")
            if kind == "val_geom"
            else agent(val_gcode_prompt, schema=VALIDATOR_SCHEMA, role=f"2.{it}C Full-Layer G-Code QA")
            if kind == "val_gcode"
            else agent(val_visual_prompt, schema=VALIDATOR_SCHEMA, role=f"2.{it}D Visual Critic")
        ),
    )

    validations = {"geometry_qa": v_geom, "gcode_qa": v_gcode, "visual_qa": v_vis}
    final_validations = validations
    history.append({"iteration": it, "version": ver, "build": build_res, "validations": validations})
    (OUT_DIR / f"iteration_{it}_report.json").write_text(
        json.dumps(history[-1], ensure_ascii=False, indent=2), encoding="utf-8"
    )

    verdicts = {k: v["verdict"] for k, v in validations.items()}
    log(f"Iteration {it} QA verdicts: {verdicts}")
    if all(v == "PASS" for v in verdicts.values()):
        final_verdict = "PASS"
        log(f"ALL 3 INDEPENDENT VALIDATORS PASSED ON ITERATION {it} ({ver})!")
        break

phase("3. Final Pipeline Summary")
summary_payload = {
    "final_verdict": final_verdict,
    "iterations_run": len(history),
    "out_dir": str(OUT_DIR),
    "phase1_root_causes": {
        "geometry": geom_rep["root_causes"],
        "gcode": gcode_rep["root_causes"],
        "physics": phys_rep["root_causes"],
    },
    "final_build": final_build,
    "final_validations": final_validations,
}
(OUT_DIR / "final_pipeline_summary.json").write_text(
    json.dumps(summary_payload, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(json.dumps(summary_payload, ensure_ascii=False, indent=2))

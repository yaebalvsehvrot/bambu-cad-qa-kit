"""
Universal Self-Correcting Multi-Agent CAD + G-Code + Visual QA Pipeline (run_workflow).

Designed for complex functional parts, print-in-place mechanisms, snap-fits, and high-precision assemblies
where a single CAD pass isn't enough.

Architecture:
  Phase 1 — 3 Parallel Independent Read-Only Forensic Agents:
    1A. Geometry, Clearances & Kinematics Forensics (2D Z-slices, 3D gaps, thin walls/slivers, escape-sweeps)
    1B. Full-Layer G-Code & FDM Printability Forensics (ALL layers & ALL extrusion features in .gcode.3mf,
        true bead-to-bead air gaps accounting for line widths, Layer-1 elephant foot, Z-seams, overhangs)
    1C. Mechanical Physics, Tribology & Binding Auditor (cantilever/drawer binding, lever wobble, friction,
        preload vs clearance, layer-line shear orientation, material shrinkage)

  Phase 2 — Iterative Fix & Independent 3-Agent Validation Loop (repeats up to max_iters until 3/3 PASS):
    - CAD & Slicing Engineer implements fixes, exports STLs + 1:1 test coupon, slices .gcode.3mf,
      and (optionally) renders orthographic/macro/print-plate views in headless Blender.
    - 3 Parallel Independent Read-Only Validators verify every iteration WITHOUT trusting self-reports:
        A. Geometry, Kinematics & cad_qa.py Validator
        B. Full-Layer G-Code & Slicer Validator (ALL layers, real bead gaps, P1S G-code safety)
        C. Visual & Ergonomic Critic (inspects actual renders & diagnostic plots via `read_file`)
    - If ANY validator != PASS -> structured defect report is fed straight back to CAD Engineer!

Run via `run_workflow`:
  ScriptPath: <repo_root>/scripts/workflows/cad_review_loop_pipeline.py
  Args: {
    "part": "my_mechanism",
    "problem_statement": "Describe the physical failure mode or design requirements",
    "material": "PLA",                   # "PLA" | "PETG" | "PETG-CF" | "TPU"
    "max_iters": 3,
    "enable_blender_renders": true,
    "reference_stl": null,               # optional working reference STL path (relative to models/<part>/)
    "printed_3mf": null,                 # optional failed .gcode.3mf path (relative to models/<part>/)
    "out_dir": null                      # defaults to models/<part>/qa_out
  }
"""

import json
import os
from pathlib import Path

ROOT = Path(WORKSPACES[0]) if WORKSPACES else Path.cwd()
part = args.get("part")
if not part:
    raise ValueError("Args['part'] is required (directory name under models/)")

MODEL_DIR = ROOT / "models" / part
if not MODEL_DIR.is_dir():
    raise FileNotFoundError(f"Model directory not found: {MODEL_DIR}")

PROBLEM = args.get("problem_statement") or "Full DfAM, tolerance, printability, and visual QA review."
MATERIAL = args.get("material", "PLA")
MAX_ITERS = int(args.get("max_iters", 3))
ENABLE_BLENDER = bool(args.get("enable_blender_renders", True))
REFERENCE_STL = args.get("reference_stl")
PRINTED_3MF = args.get("printed_3mf")
OUT_DIR = Path(args.get("out_dir") or (MODEL_DIR / "qa_out"))
BLENDER_BIN = os.environ.get("BLENDER_BIN", "/Applications/Blender.app/Contents/MacOS/Blender")

os.makedirs(OUT_DIR, exist_ok=True)

FORENSIC_GEOM_SCHEMA = {
    "type": "object",
    "required": [
        "root_causes",
        "measured_clearances_mm",
        "sliver_or_pinch_zones",
        "recommended_geometry_params",
        "summary",
    ],
    "properties": {
        "root_causes": {"type": "array", "items": {"type": "string"}},
        "measured_clearances_mm": {"type": "object"},
        "sliver_or_pinch_zones": {"type": "array", "items": {"type": "string"}},
        "recommended_geometry_params": {"type": "object"},
        "summary": {"type": "string"},
    },
}

FORENSIC_GCODE_SCHEMA = {
    "type": "object",
    "required": [
        "root_causes",
        "fused_or_tight_layers",
        "slicer_findings",
        "recommended_slicer_settings",
        "summary",
    ],
    "properties": {
        "root_causes": {"type": "array", "items": {"type": "string"}},
        "fused_or_tight_layers": {"type": "array", "items": {"type": "string"}},
        "slicer_findings": {"type": "string"},
        "recommended_slicer_settings": {"type": "object"},
        "summary": {"type": "string"},
    },
}

FORENSIC_PHYSICS_SCHEMA = {
    "type": "object",
    "required": [
        "root_causes",
        "binding_or_load_analysis",
        "tolerance_and_shrinkage_diagnosis",
        "recommended_mechanical_fixes",
        "summary",
    ],
    "properties": {
        "root_causes": {"type": "array", "items": {"type": "string"}},
        "binding_or_load_analysis": {"type": "string"},
        "tolerance_and_shrinkage_diagnosis": {"type": "string"},
        "recommended_mechanical_fixes": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
}

CAD_BUILD_SCHEMA = {
    "type": "object",
    "required": [
        "iteration",
        "changes_implemented",
        "generated_stls",
        "generated_3mfs",
        "render_files",
        "coupon_file",
        "key_metrics",
        "self_check_notes",
    ],
    "properties": {
        "iteration": {"type": "integer"},
        "changes_implemented": {"type": "array", "items": {"type": "string"}},
        "generated_stls": {"type": "array", "items": {"type": "string"}},
        "generated_3mfs": {"type": "array", "items": {"type": "string"}},
        "render_files": {"type": "array", "items": {"type": "string"}},
        "coupon_file": {"type": ["string", "null"]},
        "key_metrics": {"type": "object"},
        "self_check_notes": {"type": "string"},
    },
}

VALIDATOR_SCHEMA = {
    "type": "object",
    "required": [
        "validator_name",
        "verdict",
        "passed_checks",
        "critical_defects",
        "warnings",
        "required_fixes",
        "key_numbers",
    ],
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

ref_note = f"\nWorking reference STL: `{MODEL_DIR / REFERENCE_STL}`" if REFERENCE_STL else ""
gcode_note = f"\nActual printed/sliced 3MF to inspect: `{MODEL_DIR / PRINTED_3MF}`" if PRINTED_3MF else ""

# ---------------------------------------------------------------------------
# Phase 1: 3 Parallel Independent Read-Only Forensic Agents
# ---------------------------------------------------------------------------
phase(f"1. Multi-Agent Root-Cause Forensics ({part})")
log(f"Launching 3 parallel read-only forensic auditors for `{part}` (material={MATERIAL})...")

prompt_geom = f"""STRICTLY READ-ONLY GEOMETRY, CLEARANCES & KINEMATICS FORENSICS for `{part}` (`{MODEL_DIR}`).
DO NOT modify, create, or delete any files in the repository. Run read-only Python scripts via `.venv_cad/bin/python -c ...`.

Problem / goal:
{PROBLEM}{ref_note}

Tasks:
1. Read `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md` and all CAD scripts/STLs inside `{MODEL_DIR}`.
2. Run `.venv_cad/bin/python {ROOT}/scripts/cad_qa.py` on existing STLs (`--plate` for multi-body meshes).
3. Write quantitative Python checks (using `trimesh`, `manifold3d`, `numpy`):
   - Separate connected components, bounding boxes, and wall thicknesses across Z bands.
   - Slice 2D cross-sections every 1-2 mm from Z=0.2 mm to top: measure real 2D & 3D clearances between moving/mating parts, flex-slot continuity (check nothing bridges a flex slot!), thin slivers (<0.8 mm walls), and bottom/top terminations.
   - If mating/captive inserts or moving mechanisms exist: test 6-axis escape-sweep, full kinematic travel stroke, and tilted/cocked clearance (+-0.5 to 1.5 deg).
   - Compare against reference STL if provided.

Return crisp, concrete numbers and recommended geometry parameters via `finish`."""

prompt_gcode = f"""STRICTLY READ-ONLY FULL-LAYER G-CODE & FDM PRINTABILITY FORENSICS for `{part}` (`{MODEL_DIR}`).
DO NOT modify, create, or delete any files in the repository. Run read-only Python scripts via `.venv_cad/bin/python -c ...`.

Problem / goal:
{PROBLEM}
Target material: `{MATERIAL}` (Bambu Lab P1S, 0.4 mm nozzle){gcode_note}

Tasks:
1. Inspect existing `.gcode.3mf` / `.gcode` files and slicing scripts inside `{MODEL_DIR}` (and profiles in `{ROOT}/profiles/`).
2. If `.gcode.3mf` exists, write a Python script that parses **EVERY SINGLE LAYER** (not just a handful of sample layers!) and **ALL EXTRUSION FEATURES** (`Outer wall`, `Inner wall`, `Overhang wall`, `Top surface`, `Bottom surface`, `Internal solid infill`, `Gap infill`, `Bridge`):
   - Extract slicer config (wall_generator classic vs arachne, wall_loops, line widths, first-layer width, elephant foot compensation, xy_contour_compensation, seam_position, speeds, cooling, supports).
   - Group extruded toolpaths into connected islands per layer (excluding prime tower) and check for merged islands or unintended fusions.
   - Measure **true minimum bead-to-bead air gap** (centerline distance minus real feature line width) across ALL layers, especially Layer 1-2 (elephant foot) and overhang/stop zones.
   - Inspect Z-seam placement (flag seams clustered inside tight clearances!) and unsupported mid-air loops.
3. If no `.gcode.3mf` exists yet, audit the slicing script/profile settings and identify FDM printability traps for the existing STLs.

Return exact layer numbers, Z heights, measured air gaps, root causes, and concrete Bambu Studio slicer settings via `finish`."""

prompt_physics = f"""STRICTLY READ-ONLY MECHANICAL PHYSICS, TRIBOLOGY & TOLERANCE AUDITOR for `{part}` (`{MODEL_DIR}`).
DO NOT modify, create, or delete any files in the repository. Run read-only Python math via `.venv_cad/bin/python -c ...`.

Problem / goal:
{PROBLEM}
Target material: `{MATERIAL}` (Bambu Lab P1S, 0.4 mm nozzle)

Tasks:
1. Read `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md` and all CAD scripts inside `{MODEL_DIR}`.
2. Analyze physical failure modes quantitatively:
   - Cantilever / drawer-binding ratio (`mu * 2 * e / L_guide`) for sliding/helical/rail mechanisms.
   - Lever-arm wobble (`tip_wobble = real_play * (1 + L_arm / L_rail)`) and preload vs friction separation (Gate 2).
   - Layer-line shear / tensile weakness vs real user loads (15-25 N pull, twist, or impact).
   - Real material shrinkage & FDM stair-stepping friction (`PLA` vs `PETG` vs `PETG-CF` vs `TPU 95A`).
   - Effective latch/snap interference after shrinkage (`effective_interference >= 0.25 mm` for PETG).
3. Propose concrete, quantitative mechanical fixes and specify what a fast 1:1 R&D test coupon (10-35 g) should capture.

Return crisp engineering analysis and actionable fixes via `finish`."""

geom_rep, gcode_rep, phys_rep = await parallel(
    ["geom", "gcode", "physics"],
    lambda kind: (
        agent(prompt_geom, schema=FORENSIC_GEOM_SCHEMA, role="1A. Geometry & Kinematics Forensics")
        if kind == "geom"
        else agent(prompt_gcode, schema=FORENSIC_GCODE_SCHEMA, role="1B. Full-Layer G-Code Forensics")
        if kind == "gcode"
        else agent(prompt_physics, schema=FORENSIC_PHYSICS_SCHEMA, role="1C. Physics & Tolerance Auditor")
    ),
)

forensics_bundle = {
    "part": part,
    "material": MATERIAL,
    "problem_statement": PROBLEM,
    "geometry_forensics": geom_rep,
    "gcode_forensics": gcode_rep,
    "physics_forensics": phys_rep,
}
(OUT_DIR / "phase1_forensics.json").write_text(
    json.dumps(forensics_bundle, ensure_ascii=False, indent=2), encoding="utf-8"
)
log("Phase 1 forensics complete! Saved to phase1_forensics.json")
log("  Geometry root causes:", len(geom_rep["root_causes"]))
log("  G-code root causes:", len(gcode_rep["root_causes"]))
log("  Physics root causes:", len(phys_rep["root_causes"]))

# ---------------------------------------------------------------------------
# Phase 2: Iterative CAD Fix -> Verification -> 3-Agent Independent QA Loop
# ---------------------------------------------------------------------------
history = []
final_verdict = "FAIL"
final_build = None
final_validations = None

for it in range(1, MAX_ITERS + 1):
    phase(f"2.{it} Iteration {it}/{MAX_ITERS}: CAD Fix, Slice & 3-Agent Independent QA")
    log(f"Starting CAD Engineer (iteration {it}/{MAX_ITERS})...")

    prev_feedback = ""
    if history:
        prev_feedback = (
            "\n\nPREVIOUS ITERATION FAILED INDEPENDENT QA — FIX EVERY SINGLE DEFECT BELOW:\n"
            + json.dumps(history[-1]["validations"], ensure_ascii=False, indent=2)
        )

    blender_block = (
        f"""5. **Visual Diagnostic Renders (Blender / Matplotlib):**
   - Render crisp PNGs into `{OUT_DIR}/` (hero 3/4 views, exploded view if multi-part, and PEI print-plate orientation) using `{BLENDER_BIN} --factory-startup --background --python {ROOT}/scripts/blender_stl_studio.py -- ...` (see `.agents/skills/blender-stl-studio/SKILL.md`) if Blender is installed, plus 2D cross-section / layer-gap plots via `matplotlib`.
   - Inspect your own PNG renders via `read_file` before calling `finish`!"""
        if ENABLE_BLENDER
        else f"""5. **Diagnostic Plots:**
   - Generate crisp 2D cross-section, clearance, and layer-gap plots via `matplotlib` into `{OUT_DIR}/` and inspect them via `read_file` before calling `finish`."""
    )

    cad_prompt = f"""CAD & SLICING ENGINEER — Iteration {it}/{MAX_ITERS} for `{part}` (material: `{MATERIAL}`).

MISSION:
{PROBLEM}

STRICT SCOPE:
- Only edit/create files inside `{MODEL_DIR}/` and diagnostic outputs inside `{OUT_DIR}/`.
- DO NOT touch `inventory.md`, git, printer MCP tools, or any other `models/` directory.
- Do NOT delete any original reference STLs/3MFs.

READ FIRST:
1. `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md`
2. All CAD/verification/slicing scripts in `{MODEL_DIR}/`
3. Phase 1 3-Agent Forensics below:
{json.dumps(forensics_bundle, ensure_ascii=False, indent=2)}
{prev_feedback}

MANDATORY REQUIREMENTS:
1. **Fix ALL Root Causes** from Geometry, G-Code, and Physics forensics cleanly in code (reproducible parametric script).
2. **1:1 Functional R&D Test Coupon (Gate 1):** if any moving/mating/snap joint changed, generate and slice a compact 1:1 test coupon (`10-35 g`, fast R&D profile at `0.20 mm` layer height) so tolerances can be verified physically before full print.
3. **Automated CAD QA (`scripts/cad_qa.py`):** run `.venv_cad/bin/python {ROOT}/scripts/cad_qa.py` on ALL generated STLs (`--plate` for multi-body plates) — MUST achieve **0 FAIL** and eliminate unintended sloped overhangs `OV60`.
4. **Headless Slicing & Full-Layer G-Code Self-Check:** slice the model(s) via `{ROOT}/scripts/bambu_slice.py` (or the part's slicing script) and audit **EVERY layer** for real bead-to-bead gaps, island count, Z-seams, and genuine P1S G-code safety.
{blender_block}

Return structured JSON summary of changes, generated STLs/3MFs, render paths, and metrics via `finish`."""

    build_res = await agent(
        cad_prompt,
        schema=CAD_BUILD_SCHEMA,
        role=f"2.{it}A CAD & Slicing Engineer",
    )
    final_build = build_res
    log(f"CAD Engineer finished iteration {it}. Launching 3 independent QA validators in parallel...")

    val_geom_prompt = f"""STRICTLY READ-ONLY INDEPENDENT QA VALIDATOR #1: GEOMETRY, KINEMATICS & CAD_QA (Iteration {it}).
DO NOT trust the CAD Engineer's self-report! Independently run Python tests and `scripts/cad_qa.py` on the ACTUAL exported STL files. Do NOT edit any files.

CAD Engineer report:
{json.dumps(build_res, ensure_ascii=False, indent=2)}

Phase 1 Geometry & Physics root causes to verify fixed:
{json.dumps(forensics_bundle["geometry_forensics"]["root_causes"] + forensics_bundle["physics_forensics"]["root_causes"], ensure_ascii=False, indent=2)}

Independent checks via `.venv_cad/bin/python`:
1. Run `.venv_cad/bin/python {ROOT}/scripts/cad_qa.py` on ALL generated STLs (`--plate` for multi-body STLs). Confirm 0 FAIL and inspect every WARN/OV60.
2. Independently inspect exported STLs with `trimesh`/`manifold3d`: watertightness, expected component count, 0 unintended collisions, real 2D/3D clearances across Z bands, wall thickness (no fragile slivers), flex-slot/escape-sweep checks, and 1:1 coupon validity.

Be ruthless and objective. Return `verdict: "PASS"` ONLY if ALL critical checks pass with zero fatal risks; otherwise `verdict: "FAIL"` with exact `required_fixes`."""

    val_gcode_prompt = f"""STRICTLY READ-ONLY INDEPENDENT QA VALIDATOR #2: FULL-LAYER G-CODE & PRINTABILITY (Iteration {it}).
DO NOT trust the CAD Engineer's audit! Independently parse the ACTUAL `.gcode.3mf` files across EVERY SINGLE LAYER and ALL extrusion features. Do NOT edit any files.

CAD Engineer report:
{json.dumps(build_res, ensure_ascii=False, indent=2)}

Phase 1 G-code root causes to verify fixed:
{json.dumps(forensics_bundle["gcode_forensics"]["root_causes"], ensure_ascii=False, indent=2)}

Independent checks via `.venv_cad/bin/python`:
1. Verify valid Bambu Lab P1S `.gcode.3mf` structure (`Metadata/plate_1.gcode`, `;===== machine: P1S-0.4`, `M140`/`M190` bed temp, `M109` nozzle temp, `M900` PA if calibrated, expected print time & weight, no unwanted supports).
2. Parse ALL extruding `G1` segments across ALL features (`Outer wall`, `Inner wall`, `Overhang wall`, `Top/Bottom surface`, `Bridge`, `Internal solid infill`, `Gap infill`) on EVERY layer:
   - Check island separation on print-in-place / multi-part plates (no fused Layer 1 or overhang layers).
   - Report true worst-case bead-to-bead air gap and exact layer number / Z height.
   - Check Z-seam distribution and unsupported mid-air extrusions.

Be ruthless and objective. Return `verdict: "PASS"` ONLY if the real sliced G-code is safe and ready for P1S; otherwise `verdict: "FAIL"` with exact layer numbers and `required_fixes`."""

    val_visual_prompt = f"""STRICTLY READ-ONLY INDEPENDENT QA VALIDATOR #3: VISUAL & ERGONOMIC CRITIC (Iteration {it}).
DO NOT edit any files. You MUST visually inspect the actual renders and diagnostic plots using `read_file`!

CAD Engineer report:
{json.dumps(build_res, ensure_ascii=False, indent=2)}

Inspect ALL files listed in `render_files` (plus any PNG plots inside `{OUT_DIR}/`) using `read_file`:
1. Evaluate physical aesthetics, proportions, sharp overhangs/steps, and surface transitions like a picky product engineer holding the real printed part.
2. Verify PEI print-plate orientation visually (no precarious overhangs, clean bed contact, sensible orientation relative to mechanical loads).
3. Inspect cross-section / layer-gap diagnostic plots for uniform clearances and hidden pinch points.

Be ruthless and objective. Return `verdict: "PASS"` ONLY if visual, structural, and diagnostic evidence is solid; otherwise `verdict: "FAIL"` with concrete `required_fixes`."""

    v_geom, v_gcode, v_vis = await parallel(
        ["val_geom", "val_gcode", "val_visual"],
        lambda kind: (
            agent(val_geom_prompt, schema=VALIDATOR_SCHEMA, role=f"2.{it}B Geometry & CAD QA")
            if kind == "val_geom"
            else agent(val_gcode_prompt, schema=VALIDATOR_SCHEMA, role=f"2.{it}C Full-Layer G-Code QA")
            if kind == "val_gcode"
            else agent(val_visual_prompt, schema=VALIDATOR_SCHEMA, role=f"2.{it}D Visual & Ergonomic Critic")
        ),
    )

    validations = {
        "geometry_qa": v_geom,
        "gcode_qa": v_gcode,
        "visual_qa": v_vis,
    }
    final_validations = validations
    history.append({"iteration": it, "build": build_res, "validations": validations})

    (OUT_DIR / f"iteration_{it}_report.json").write_text(
        json.dumps(history[-1], ensure_ascii=False, indent=2), encoding="utf-8"
    )

    verdicts = {k: v["verdict"] for k, v in validations.items()}
    log(f"Iteration {it} QA verdicts: {verdicts}")

    if all(v == "PASS" for v in verdicts.values()):
        final_verdict = "PASS"
        log(f"ALL 3 INDEPENDENT VALIDATORS PASSED ON ITERATION {it}!")
        break
    else:
        log(f"Iteration {it} FAILED validation -> looping to fix defects...")
        for k, v in validations.items():
            if v["verdict"] != "PASS":
                log(f"  [{k} FAIL] critical_defects={v['critical_defects']}")

phase("3. Final Pipeline Summary")
summary_payload = {
    "part": part,
    "material": MATERIAL,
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

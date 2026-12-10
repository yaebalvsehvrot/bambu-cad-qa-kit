"""
Universal Multi-Agent Pre-CAD Design Audit & CAD Update Pipeline (run_workflow).

Runs a strict two-phase engineering workflow for one or more 3D-printed parts under `models/<part>/`:
  Phase 1 (Parallel per part, 2 independent read-only auditors):
    - 1A. Hardware, Fit & Ergonomics Researcher:
          verifies real-world mating object geometry, clearance hazards, ports/feet, and ergonomic edge cases.
    - 1B. Physics, Fasteners & DfAM Auditor:
          runs `scripts/cad_qa.py`, checks tip-over/cantilever/lever-wobble math, fastener stacks,
          escape-sweeps, overhangs, and Bambu Lab P1S 256x256 bed zones (cutter + purge line Y < 12 mm).
  Phase 2 (Parallel per part, when mode == "audit_and_update"):
    - 2. CAD Engineer:
          updates ONLY `models/<part>/`, enforces `.agents/skills/cad-dfam-qa/SKILL.md`,
          generates a 1:1 fit test coupon if new joints exist, and gates on `scripts/cad_qa.py` (0 FAIL).
  Phase 3:
    - Aggregates structured JSON report + concise before/after summary.

Run via `run_workflow`:
  ScriptPath: <repo_root>/scripts/workflows/part_design_audit_pipeline.py
  Args: {
    "parts": ["my_bracket_or_stand"],
    "mode": "audit_and_update",          # or "audit_only"
    "material": "PETG-CF",               # "PETG-CF" | "PETG" | "PLA" | "TPU"
    "target_device": "Optional description of real-world mating device/object",
    "extra_requirements": "Optional list/string of custom constraints"
  }
"""

import json
from pathlib import Path

ROOT = Path(WORKSPACES[0]) if WORKSPACES else Path.cwd()

parts = args.get("parts") or args.get("skus") or []
mode = args.get("mode", "audit_and_update")
material = args.get("material", "PETG-CF")
target_device = args.get("target_device", "")
extra_requirements = args.get("extra_requirements", "")

if not isinstance(parts, list) or not parts:
    raise ValueError("Args['parts'] must be a non-empty list of directory names under models/")
if mode not in ("audit_only", "audit_and_update"):
    raise ValueError(f"Unsupported mode: {mode!r} (expected 'audit_only' or 'audit_and_update')")

for part in parts:
    model_dir = ROOT / "models" / part
    if not model_dir.is_dir():
        raise FileNotFoundError(f"Model directory not found: {model_dir}")

FIT_SCHEMA = {
    "type": "object",
    "required": [
        "part",
        "mating_object_summary",
        "key_dimensions_mm",
        "interference_and_port_hazards",
        "recommended_geometry_changes",
        "critical_findings",
    ],
    "properties": {
        "part": {"type": "string"},
        "mating_object_summary": {"type": "string"},
        "key_dimensions_mm": {"type": "object"},
        "interference_and_port_hazards": {"type": "array", "items": {"type": "string"}},
        "recommended_geometry_changes": {"type": "array", "items": {"type": "string"}},
        "critical_findings": {"type": "array", "items": {"type": "string"}},
    },
}

PHYSICS_DFAM_SCHEMA = {
    "type": "object",
    "required": [
        "part",
        "cad_qa_current_status",
        "stability_and_load_analysis",
        "clearance_and_wobble_analysis",
        "fastener_or_joint_check",
        "p1s_bed_layout_ok",
        "critical_issues",
        "recommended_fixes",
    ],
    "properties": {
        "part": {"type": "string"},
        "cad_qa_current_status": {"type": "string"},
        "stability_and_load_analysis": {"type": "string"},
        "clearance_and_wobble_analysis": {"type": "string"},
        "fastener_or_joint_check": {"type": "string"},
        "p1s_bed_layout_ok": {"type": "boolean"},
        "critical_issues": {"type": "array", "items": {"type": "string"}},
        "recommended_fixes": {"type": "array", "items": {"type": "string"}},
    },
}

UPDATE_SCHEMA = {
    "type": "object",
    "required": [
        "part",
        "cad_qa_pass",
        "cad_qa_fails",
        "cad_qa_warns",
        "max_ov60_mm2",
        "p1s_bed_ok",
        "coupon_stl_generated",
        "generated_files",
        "changes_applied",
        "open_risks",
    ],
    "properties": {
        "part": {"type": "string"},
        "cad_qa_pass": {"type": "boolean"},
        "cad_qa_fails": {"type": "integer"},
        "cad_qa_warns": {"type": "integer"},
        "max_ov60_mm2": {"type": "number"},
        "p1s_bed_ok": {"type": "boolean"},
        "coupon_stl_generated": {"type": "boolean"},
        "generated_files": {"type": "array", "items": {"type": "string"}},
        "changes_applied": {"type": "array", "items": {"type": "string"}},
        "open_risks": {"type": "array", "items": {"type": "string"}},
    },
}


def build_fit_prompt(part: str) -> str:
    dev_note = f"\nTarget mating device / context: {target_device}" if target_device else ""
    extra_note = f"\nExtra requirements: {extra_requirements}" if extra_requirements else ""
    return f"""STRICTLY READ-ONLY HARDWARE, FIT & ERGONOMICS AUDIT for `{part}` (material: `{material}`).
DO NOT create, edit, or delete any repository files. Do NOT run git commands.{dev_note}{extra_note}

Read first:
1. `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md`
2. All Python/OpenSCAD scripts (`*.py`, `*.scad`), spec JSONs, and notes inside `{ROOT}/models/{part}/`.

Verify real-world physical fit (using `search_web` if mating with commercial hardware):
1. Exact physical dimensions, mass, chamfers/bevels, rubber feet, and underside/side reliefs of the mating object (if any).
2. Every port, button, cable bend radius, vent, battery door, or moving clearance hazard.
3. Real-world ergonomic & mechanical pain points (wobble, scratching, blocked ports, fragile tabs, hard-to-assemble fasteners).
4. Concrete, numeric geometry recommendations (exact mm values) to make the part fit cleanly and feel rock-solid.

Return ONLY structured data via the `finish` tool matching the required JSON schema. Keep strings concise and factual."""


def build_physics_prompt(part: str) -> str:
    extra_note = f"\nExtra requirements: {extra_requirements}" if extra_requirements else ""
    return f"""STRICTLY READ-ONLY PHYSICS, TOLERANCES & DfAM AUDIT for `{part}` (target material: `{material}`).
DO NOT modify, create, or delete any repository files. You MAY run read-only Python/QA commands (`.venv_cad/bin/python -c ...`, `scripts/cad_qa.py`).{extra_note}

Read first:
1. `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md`
2. All CAD scripts (`*.py`, `*.scad`) and `*_spec.json` inside `{ROOT}/models/{part}/`.

Run quantitative checks in Python (`.venv_cad/bin/python`):
1. **Current STL QA:** run `.venv_cad/bin/python {ROOT}/scripts/cad_qa.py` on existing individual STLs and `--plate` on any multi-body build plates inside `models/{part}/`.
2. **Mechanical stability & load path:**
   - Check load direction vs FDM layer lines (avoid tensile/cantilever stress across Z layers).
   - Check tip-over / lateral roll stability under realistic user forces (`15-25 N`) if freestanding.
   - Check cantilever/lever play: `tip_wobble = (2 * clearance + shrinkage) * (1 + L_arm / L_rail)`.
3. **Joints, latches, flex slots & fasteners (Gates 2 & 3 of `cad-dfam-qa`):**
   - Verify real effective interference accounting for material shrinkage (`PETG` +0.08..0.20 mm, `PETG-CF` +0.03..0.08 mm, `PLA` ~0.05..0.10 mm).
   - Verify 6-axis escape-sweep for captive inserts and 2D cross-sections for any flex slots / clamps (ensure 1 connected island & unbridged flex gaps).
   - Verify bolt/nut thread engagement, Voron stepped bridges / 45-deg teardrops for support-free holes.
4. **Bambu Lab P1S 256x256 mm build plate safety:**
   - Check cutter exclusion zone (`X in [0, 25]`, `Y in [0, 35]`), front purge line (`Y < 12 mm`), and prime tower zone if multicolor.

Return ONLY structured data via the `finish` tool matching the required JSON schema. Keep strings concise and factual."""


def build_update_prompt(part: str, fit_report: dict, phys_report: dict) -> str:
    extra_note = f"\nExtra requirements: {extra_requirements}" if extra_requirements else ""
    return f"""CAD ENGINEER TASK: Upgrade `{part}` (`models/{part}/`) to pass ALL DfAM & fit requirements for `{material}`.{extra_note}

STRICT SCOPE RULES:
- You may ONLY edit/create files inside `{ROOT}/models/{part}/`.
- DO NOT touch any other `models/` folder, `inventory.md`, printer MCP tools, or `git`.
- DO NOT start printing; generate verified CAD scripts, STLs, 1:1 fit test coupon (when new mating/moving joints are changed), and updated `*_spec.json`.

Read first:
1. `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md`
2. All existing CAD scripts and `*_spec.json` inside `{ROOT}/models/{part}/`.

PHASE 1 INDEPENDENT AUDIT INPUTS (reconcile BOTH carefully!):
--- HARDWARE & FIT AUDIT ---
{json.dumps(fit_report, ensure_ascii=False, indent=2)}

--- PHYSICS & DfAM AUDIT ---
{json.dumps(phys_report, ensure_ascii=False, indent=2)}

MANDATORY ENGINEERING & VERIFICATION STEPS (re-run after EVERY edit — Gate 5 Re-Audit Rule!):
1. Fix EVERY critical finding from both audits (fit clearances, port/foot clearances, support-free overhangs/teardrops/Voron bridges, fastener stack, PEI stability, P1S bed zones `Y >= 13 mm` and outside cutter `[0..25, 0..35]`).
2. If any mating/moving joint tolerance or latch changed, export a fast 1:1 test coupon STL (`*fit_coupon*.stl`, 10-35 g, full 1:1 scale — Gate 1).
3. Run the CAD generator with `.venv_cad/bin/python`.
4. Run `.venv_cad/bin/python {ROOT}/scripts/cad_qa.py` on ALL individual part STLs AND `--plate` on any multi-body plate STLs.
5. Eliminate ALL `FAIL`s and any unintended sloped overhangs `OV60 > 0.0` (verify all `ceil_area` bridges are intentional short bridges).
6. Programmatically check affected 2D cross-sections, collisions (`== 0`), escape-sweeps, and save updated metrics into `*_spec.json`.

Return ONLY structured data via the `finish` tool matching the required JSON schema."""


phase("1. Pre-CAD Hardware/Fit & Physics/DfAM Audit")
log(f"Starting Phase 1 audit for {len(parts)} part(s): {parts} (mode={mode}, material={material})")


async def audit_one_part(part: str) -> dict:
    fit_res, phys_res = await parallel(
        ["fit", "physics"],
        lambda kind: (
            agent(build_fit_prompt(part), schema=FIT_SCHEMA, role=f"1A. Fit & Ergonomics: {part}")
            if kind == "fit"
            else agent(build_physics_prompt(part), schema=PHYSICS_DFAM_SCHEMA, role=f"1B. Physics & DfAM: {part}")
        ),
    )
    log(
        f"[AUDIT {part}] fit_findings={len(fit_res['critical_findings'])} | "
        f"phys_issues={len(phys_res['critical_issues'])} | "
        f"cad_qa={phys_res['cad_qa_current_status']} | p1s_bed_ok={phys_res['p1s_bed_layout_ok']}"
    )
    return {"part": part, "fit": fit_res, "physics": phys_res}


audit_results = await parallel(parts, audit_one_part)

update_results = []
if mode == "audit_and_update":
    phase("2. CAD Update & Automated cad_qa.py Gate")
    log(f"Starting Phase 2 CAD upgrade for {len(audit_results)} part(s)...")

    update_results = await parallel(
        audit_results,
        lambda item: agent(
            build_update_prompt(item["part"], item["fit"], item["physics"]),
            schema=UPDATE_SCHEMA,
            role=f"2. CAD Engineer: {item['part']}",
        ),
    )

    for u in update_results:
        log(
            f"[CAD {u['part']}] cad_qa={'PASS' if u['cad_qa_pass'] else 'FAIL'} "
            f"(F={u['cad_qa_fails']}, W={u['cad_qa_warns']}, ov60={u['max_ov60_mm2']}) | "
            f"p1s_bed_ok={u['p1s_bed_ok']} | coupon={u['coupon_stl_generated']}"
        )

phase("3. Summary")
summary = {
    "mode": mode,
    "material": material,
    "audits": audit_results,
    "updates": update_results,
}
print(json.dumps(summary, ensure_ascii=False, indent=2))

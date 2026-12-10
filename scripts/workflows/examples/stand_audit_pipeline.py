"""
Reference Example Workflow: Synth/Audio Stand Pre-CAD Audit & v1.2.2 CAD Update Pipeline.

Concrete battle-tested example of `part_design_audit_pipeline.py` tuned for modular PETG-CF / PETG
desktop stands for synthesizers, grooveboxes, drum machines, mixers, and audio interfaces.

Run via `run_workflow`:
  ScriptPath: <repo_root>/scripts/workflows/examples/stand_audit_pipeline.py
  Args: {
    "skus": ["korg_volca_2tier", "roland_sp404_mk2_stand"],
    "mode": "audit_and_update",   # or "audit_only"
    "material": "PETG-CF"         # or "PETG"
  }

Architecture:
  Phase 1 (Parallel per SKU, 2 independent read-only auditors per SKU):
    - Hardware & Fit Researcher: rubber feet map, ports/hazards, narrow-frame widths, ergonomic issues.
    - Physics & DfAM Auditor: tip-over/slip/lateral roll math, M4x20 fastener stack, P1S bed zones, v1.2.2 gaps.
  Phase 2 (Parallel per SKU, when mode == "audit_and_update"):
    - CAD Engineer updates ONLY models/<sku>/ to v1.2.2 standard and gates on `scripts/cad_qa.py` (0 FAIL).
  Phase 3:
    - Aggregates structured JSON + concise comparison table ("was -> became").
"""

import json
from pathlib import Path

ROOT = Path(WORKSPACES[0]) if WORKSPACES else Path.cwd()

skus = args.get("skus") or []
mode = args.get("mode", "audit_and_update")
material = args.get("material", "PETG-CF")

if not isinstance(skus, list) or not skus:
    raise ValueError("Args['skus'] must be a non-empty list of model directory names under models/")
if mode not in ("audit_only", "audit_and_update"):
    raise ValueError(f"Unsupported mode: {mode!r} (expected 'audit_only' or 'audit_and_update')")
if material not in ("PETG-CF", "PETG"):
    raise ValueError(f"Unsupported material: {material!r} (expected 'PETG-CF' or 'PETG')")

for sku in skus:
    model_dir = ROOT / "models" / sku
    if not model_dir.is_dir():
        raise FileNotFoundError(f"Model directory not found: {model_dir}")

HARDWARE_SCHEMA = {
    "type": "object",
    "required": [
        "sku",
        "device_name",
        "device_w_mm",
        "device_d_mm",
        "device_h_mm",
        "device_weight_kg",
        "rubber_feet_map",
        "ports_and_hazards",
        "reference_stands_width",
        "current_outer_width_mm",
        "recommended_outer_width_mm",
        "recommended_angle_deg",
        "recommended_rail_len_mm",
        "recommended_lip_h_mm",
        "width_rationale",
        "critical_findings",
    ],
    "properties": {
        "sku": {"type": "string"},
        "device_name": {"type": "string"},
        "device_w_mm": {"type": "number"},
        "device_d_mm": {"type": "number"},
        "device_h_mm": {"type": "number"},
        "device_weight_kg": {"type": "number"},
        "rubber_feet_map": {"type": "string"},
        "ports_and_hazards": {"type": "array", "items": {"type": "string"}},
        "reference_stands_width": {"type": "string"},
        "current_outer_width_mm": {"type": "number"},
        "recommended_outer_width_mm": {"type": "number"},
        "recommended_angle_deg": {"type": "number"},
        "recommended_rail_len_mm": {"type": "number"},
        "recommended_lip_h_mm": {"type": "number"},
        "width_rationale": {"type": "string"},
        "critical_findings": {"type": "array", "items": {"type": "string"}},
    },
}

PHYSICS_SCHEMA = {
    "type": "object",
    "required": [
        "sku",
        "min_safe_outer_width_mm",
        "max_safe_outer_width_mm",
        "p1s_bed_ok",
        "bolt_stack_ok",
        "critical_issues",
        "v122_gaps",
        "recommended_fixes",
    ],
    "properties": {
        "sku": {"type": "string"},
        "min_safe_outer_width_mm": {"type": "number"},
        "max_safe_outer_width_mm": {"type": "number"},
        "p1s_bed_ok": {"type": "boolean"},
        "bolt_stack_ok": {"type": "boolean"},
        "critical_issues": {"type": "array", "items": {"type": "string"}},
        "v122_gaps": {"type": "array", "items": {"type": "string"}},
        "recommended_fixes": {"type": "array", "items": {"type": "string"}},
    },
}

UPDATE_SCHEMA = {
    "type": "object",
    "required": [
        "sku",
        "old_outer_width_mm",
        "new_outer_width_mm",
        "device_w_mm",
        "width_ratio_pct",
        "old_crossbar_len_mm",
        "new_crossbar_len_mm",
        "est_total_weight_g",
        "cad_qa_pass",
        "cad_qa_fails",
        "cad_qa_warns",
        "max_ov60_mm2",
        "p1s_bed_ok",
        "changes_applied",
        "open_risks",
    ],
    "properties": {
        "sku": {"type": "string"},
        "old_outer_width_mm": {"type": "number"},
        "new_outer_width_mm": {"type": "number"},
        "device_w_mm": {"type": "number"},
        "width_ratio_pct": {"type": "number"},
        "old_crossbar_len_mm": {"type": "number"},
        "new_crossbar_len_mm": {"type": "number"},
        "est_total_weight_g": {"type": "number"},
        "cad_qa_pass": {"type": "boolean"},
        "cad_qa_fails": {"type": "integer"},
        "cad_qa_warns": {"type": "integer"},
        "max_ov60_mm2": {"type": "number"},
        "p1s_bed_ok": {"type": "boolean"},
        "changes_applied": {"type": "array", "items": {"type": "string"}},
        "open_risks": {"type": "array", "items": {"type": "string"}},
    },
}


def build_hardware_prompt(sku: str) -> str:
    return f"""STRICTLY READ-ONLY HARDWARE & FIT AUDIT for `{sku}`.
DO NOT create, edit, or delete any project files. Do NOT run git commands.

Read first:
1. `{ROOT}/.agents/skills/synth-stand-engineering/SKILL.md`
2. All `*_spec.json` and `generate_*.py` files inside `{ROOT}/models/{sku}/`

Then run focused web searches (`search_web`) to verify the REAL physical hardware for this device:
1. Exact official chassis dimensions (W x D x H without knobs and with knobs), weight, underside material/contour (flat steel, plastic ribs, battery cover, tilt feet).
2. Exact underside rubber feet layout (positions from left/right & front/rear edges, diameter & height). Check underside photos, manuals, teardowns, Printables/Thingiverse stand specs.
3. Every port & mechanical hazard on front, underside, sides, and rear (headphones 3.5/6.3 mm, SD slot, USB, MIDI, power, vents, battery door, cable routing clips, Decksaver compatibility).
4. Reference stands (3DWaves, Fonik, Analog Cases, Headliner, Printables): what outer width do they use relative to device width, what angle & lip height, and what are common user complaints?
5. Recommend the optimal narrow `outer_width` (cheeks sitting cleanly BETWEEN the device's rubber feet with >=6-15 mm clearance so the flat bottom rests dead-solid on foam pads, while clearing all front/bottom ports AND preserving lateral stability when pressing outermost pads/keys).

Return ONLY structured data via the `finish` tool matching the required JSON schema."""


def build_physics_prompt(sku: str) -> str:
    return f"""STRICTLY READ-ONLY PHYSICS, FASTENERS & DfAM AUDIT for `{sku}` (target material: `{material}`).
DO NOT modify, create, or delete any files in the repository. You MAY run read-only commands (`.venv_cad/bin/python -c ...`, `scripts/cad_qa.py`).

Read first:
1. `{ROOT}/.agents/skills/synth-stand-engineering/SKILL.md`
2. `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md`
3. All `*_spec.json` and `generate_*.py` inside `{ROOT}/models/{sku}/`

Perform concrete quantitative checks using Python (`.venv_cad/bin/python`):
1. **Current STL QA:** run `.venv_cad/bin/python {ROOT}/scripts/cad_qa.py` on existing individual STLs and `--plate` on `*plate*.stl` inside `models/{sku}/`.
2. **Stability math:**
   - Backward tip-over margin under 20 N downward press at top edge (or top tier for 2-tier stands) relative to rear silicone foot X.
   - Lateral roll stability (`min_safe_outer_width_mm` and `max_safe_outer_width_mm`) when pressing 15-20 N on the outermost pad/knob/key of the device.
   - Forward slip margin: `lip_h - 2.0 mm` (compressed foam) vs front chassis bevel/ports.
3. **Fastener stack (`M4x20 DIN 933` + `DIN 934` nut):** verify cheek wall, crossbar `nut_wall`, nut engagement range, and bore depth.
4. **Bambu Lab P1S 256x256 mm real bed layout (`--arrange 0`):** check cutter zone `[0..25, 0..35]`, purge line **`Y < 12 mm`**, prime tower window (`>=35x20 mm`), and pairwise part collisions.
5. **Exact v1.2.2 DfAM gaps:** `nut_af/nut_thick` (7.00x3.22 for PETG-CF vs 7.12x3.38 for PETG), 60-deg V-cradle nut slot, 100% flat-bottom crossbar (no sagging bottom bridge), 45-deg self-supporting foam groove (`foam_d=0.8`), `knob_hex_af=7.05 / knob_hex_depth=2.75`, 1:1 `fit_coupon` export.

Return ONLY structured data via the `finish` tool matching the required JSON schema."""


def build_update_prompt(sku: str, hw_report: dict, ph_report: dict) -> str:
    nut_spec = "nut_af=7.00, nut_thick=3.22" if material == "PETG-CF" else "nut_af=7.12, nut_thick=3.38"
    return f"""CAD ENGINEER TASK: Upgrade `{sku}` to the v1.2.2 narrow-frame standard for `{material}`.

STRICT SCOPE RULES:
- You may ONLY edit/create files inside `{ROOT}/models/{sku}/`.
- DO NOT touch any other `models/` folder, `inventory.md`, printer tools, or `git`.
- DO NOT slice `.gcode.3mf` files yet (only update CAD generator, STLs, `*_spec.json`, `*_preview.png`).

Read first:
1. `{ROOT}/.agents/skills/synth-stand-engineering/SKILL.md`
2. `{ROOT}/.agents/skills/cad-dfam-qa/SKILL.md`
3. `{ROOT}/models/{sku}/generate_*.py` and `{ROOT}/models/{sku}/*_spec.json`

PHASE 1 INDEPENDENT AUDIT INPUTS (reconcile BOTH carefully!):
--- HARDWARE & FIT AUDIT ---
{json.dumps(hw_report, ensure_ascii=False, indent=2)}

--- PHYSICS & DfAM AUDIT ---
{json.dumps(ph_report, ensure_ascii=False, indent=2)}

MANDATORY UPGRADES TO IMPLEMENT IN `{ROOT}/models/{sku}/generate_*.py`:
1. **Optimal Narrow Width:** choose `outer_width` satisfying BOTH rubber-feet & port clearance from Hardware Audit AND `[min_safe_outer_width_mm, max_safe_outer_width_mm]` lateral stability from Physics Audit.
2. **Exact v1.2.2 Fasteners & DfAM ({material}):**
   - `{nut_spec}` with **60-deg V-cradle** coaxial M4 nut slot and `nut_wall=7.0` (verify bolt engagement!).
   - **100% flat-bottom crossbar** on PEI (remove any sagging bottom cable bridge cutouts).
   - **45-deg self-supporting upper chamfer** on ALL foam grooves (`foam_w=15.4`, `foam_d=0.8`) so `OV60 == 0.0 mm²`.
   - **Voron 2-layer stepped bridge** in M4 counterbores + 45-deg teardrop horizontal bolt bores -> zero supports.
   - **M4 knobs:** `knob_hex_af=7.05`, `knob_hex_depth=2.75`.
   - **Maximized silicone foot wheelbase (`foot_xs`):** `foot_d=10.6`, `foot_depth=0.8`.
   - **Real P1S 256x256 bed coordinates (`--arrange 0`):** shift layout so `Y >= 13.0 mm` (clears purge line `Y<12`), clears cutter zone `[0..25, 0..35]`, leaves a clean `>=35x20 mm` prime tower zone, and asserts ZERO overlaps in code.
   - **1:1 Fit Coupon export:** ensure a compact 1:1 fit coupon STL (`*fit_coupon*.stl`) is generated.
   - **Save `fit_audit` block in `*_spec.json`:** record `old_outer_width_mm`, `new_outer_width_mm`, rubber feet clearance, port clearance, tip-over & lateral roll verdict.

MANDATORY VERIFICATION BEFORE FINISHING (re-run after EVERY edit!):
1. Run the generator script with `.venv_cad/bin/python`.
2. Run `.venv_cad/bin/python {ROOT}/scripts/cad_qa.py` on ALL individual part STLs AND `--plate` on `*plate*.stl`.
3. Fix ANY `FAIL` or unintended sloped overhang `OV60 > 0.0`.
4. Run a quick Python sanity check confirming updated tip-over margin, lateral roll margin, and bolt engagement.

Return ONLY structured data via the `finish` tool matching the required JSON schema."""


phase("1. Pre-CAD Hardware & Physics Audit")
log(f"Starting Phase 1 audit for {len(skus)} SKU(s): {skus} (mode={mode}, material={material})")


async def audit_one_sku(sku: str) -> dict:
    hw_task, ph_task = await parallel(
        ["hardware", "physics"],
        lambda kind: (
            agent(
                build_hardware_prompt(sku),
                schema=HARDWARE_SCHEMA,
                role=f"Hardware & Fit: {sku}",
            )
            if kind == "hardware"
            else agent(
                build_physics_prompt(sku),
                schema=PHYSICS_SCHEMA,
                role=f"Physics & DfAM: {sku}",
            )
        ),
    )
    log(
        f"[AUDIT {sku}] device_w={hw_task['device_w_mm']}mm | "
        f"cur_w={hw_task['current_outer_width_mm']}mm -> rec_w={hw_task['recommended_outer_width_mm']}mm "
        f"(safe_range={ph_task['min_safe_outer_width_mm']}..{ph_task['max_safe_outer_width_mm']}mm) | "
        f"p1s_ok={ph_task['p1s_bed_ok']}"
    )
    return {"sku": sku, "hardware": hw_task, "physics": ph_task}


audit_results = await parallel(skus, audit_one_sku)

update_results = []
if mode == "audit_and_update":
    phase("2. CAD Update (v1.2.2) & cad_qa.py Gate")
    log(f"Starting Phase 2 v1.2.2 CAD update for {len(audit_results)} SKU(s)...")

    update_results = await parallel(
        audit_results,
        lambda item: agent(
            build_update_prompt(item["sku"], item["hardware"], item["physics"]),
            schema=UPDATE_SCHEMA,
            role=f"CAD v1.2.2: {item['sku']}",
        ),
    )

    for u in update_results:
        log(
            f"[CAD {u['sku']}] width: {u['old_outer_width_mm']} -> {u['new_outer_width_mm']}mm "
            f"({u['width_ratio_pct']:.0f}% of {u['device_w_mm']}mm) | "
            f"bar: {u['old_crossbar_len_mm']} -> {u['new_crossbar_len_mm']}mm | "
            f"cad_qa={'PASS' if u['cad_qa_pass'] else 'FAIL'} "
            f"(F={u['cad_qa_fails']}, W={u['cad_qa_warns']}, ov60={u['max_ov60_mm2']})"
        )

phase("3. Summary")
summary = {
    "mode": mode,
    "material": material,
    "audits": audit_results,
    "updates": update_results,
}
print(json.dumps(summary, ensure_ascii=False, indent=2))

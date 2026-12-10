"""
Bambu P1S Physics-Grounded Adversarial CAD Audit Pipeline (`scripts/workflows/cad_audit_pipeline.py`)
=====================================================================================================
Run via `run_workflow`:
  ScriptPath: /abs/path/to/bambu-cad-qa-kit/scripts/workflows/cad_audit_pipeline.py
  Args: {
    "stls": ["/abs/path/to/part.stl"],
    "product_brief": "Short description of what this part does and how humans use/abuse it",
    "material": "PETG-CF",
    "cold_weather": true,
    "run_gcode": false,
    "out_dir": "/abs/path/to/audit_out"
  }

Architecture:
  Phase 1: Deterministic Physics Engine (`scripts/cad_physics_qa/run_qa.py`) — 0 LLM guesswork.
           Generates JSON metrics + Orthotropic Weakness Map PNG + 6-DOF Escape Storyboard PNG.
  Phase 2: Independent Read-Only LLM Prosecutor inspects JSON + rendered PNGs against product brief.
           Cannot override deterministic FAILs without concrete engineering proof (e.g., cosmetic tip).
  Phase 3: Optional targeted Scenario FEA (`run_scenario_fea`) if Prosecutor requests a clamped load test.
"""
import json
import subprocess
from pathlib import Path

ROOT = Path(WORKSPACES[0]) if WORKSPACES else Path.cwd()
VENV_PY = str(ROOT / ".venv_cad" / "bin" / "python")

stls = args.get("stls") or []
if isinstance(stls, str):
    stls = [stls]
if not stls:
    raise ValueError("Args['stls'] must be a non-empty list of STL paths")

product_brief = args.get("product_brief", "3D-printed functional FDM part for Bambu Lab P1S.")
material = args.get("material", "PETG-CF")
cold_weather = bool(args.get("cold_weather", False))
run_gcode = bool(args.get("run_gcode", False))
modes = args.get("modes")
out_dir = Path(args.get("out_dir") or (ROOT / "logs" / "cad_audit_out"))
out_dir.mkdir(parents=True, exist_ok=True)

PROSECUTOR_SCHEMA = {
    "type": "object",
    "required": [
        "verdict",
        "failure_classes",
        "critical_findings",
        "dismissed_cosmetic_or_artifact_warnings",
        "recommended_cad_fixes",
        "optional_scenario_fea_request",
        "summary_ru",
    ],
    "properties": {
        "verdict": {"type": "string", "enum": ["PASS", "FAIL"]},
        "failure_classes": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": [
                    "Z_DELAMINATION",
                    "XY_FRACTURE",
                    "WEAK_PROTRUSION",
                    "KINEMATIC_ESCAPE",
                    "RING_DEADLOCK_JAM",
                    "CLEARANCE_FUSION",
                    "STATIC_COLLISION",
                    "PEI_INSTABILITY",
                    "FLOATING_ISLAND",
                    "OVERHANG_DEFECT",
                ],
            },
        },
        "critical_findings": {"type": "array", "items": {"type": "string"}},
        "dismissed_cosmetic_or_artifact_warnings": {"type": "array", "items": {"type": "string"}},
        "recommended_cad_fixes": {"type": "array", "items": {"type": "string"}},
        "optional_scenario_fea_request": {
            "type": ["object", "null"],
            "properties": {
                "fixed_boxes": {"type": "array"},
                "load_boxes": {"type": "array"},
                "force_vectors_n": {"type": "array"},
                "reason": {"type": "string"},
            },
        },
        "summary_ru": {"type": "string"},
    },
}

# ---------------------------------------------------------------------------
# Phase 1: Deterministic Physics Engine
# ---------------------------------------------------------------------------
phase("1. Deterministic Physics Engine (Weakness Map + 6-DOF Kinematics + Print Truth)")
cmd = [
    VENV_PY,
    str(ROOT / "scripts" / "cad_physics_qa" / "run_qa.py"),
    *stls,
    "--material",
    material,
    "--out-dir",
    str(out_dir),
]
if cold_weather:
    cmd.append("--cold")
if run_gcode:
    cmd.append("--gcode")
if modes:
    cmd.extend(["--modes", *modes])

log(f"Running physics engine on {stls} ({material}, cold={cold_weather}, gcode={run_gcode})...")
proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
if proc.returncode not in (0, 1):
    raise RuntimeError(f"Physics QA runner crashed (exit {proc.returncode}):\n{proc.stderr}\n{proc.stdout}")

qa_report = json.loads(proc.stdout)
log(
    f"Physics engine done in {qa_report.get('elapsed_sec')}s -> "
    f"overall_status={qa_report.get('overall_status')}, issues={len(qa_report.get('all_issues', []))}"
)

# ---------------------------------------------------------------------------
# Phase 2: Independent Adversarial LLM Prosecutor
# ---------------------------------------------------------------------------
phase("2. Independent LLM Physics Prosecutor Review")
artifacts_list = qa_report.get("artifacts", [])
report_json_path = qa_report.get("report_json", "")

prosecutor_prompt = f"""STRICTLY READ-ONLY ADVERSARIAL CAD & PHYSICS AUDIT.
You are an independent Mechanical & DfAM Prosecutor reviewing a 3D-printed part BEFORE it goes to a Bambu Lab P1S.
DO NOT edit any files. DO NOT run git commands.

PRODUCT BRIEF:
{product_brief}

MATERIAL & CONDITIONS:
- Material: {material} (0.4 mm nozzle, printed in STL Z-up orientation)
- Cold weather (-20..-25 C): {cold_weather}

DETERMINISTIC PHYSICS REPORT (read full JSON if needed at `{report_json_path}`):
```json
{json.dumps(qa_report, ensure_ascii=False, indent=2)}
```

RENDERED DIAGNOSTIC IMAGES (YOU MUST INSPECT EVERY ONE USING `read_file` BEFORE DECIDING!):
{json.dumps(artifacts_list, ensure_ascii=False, indent=2)}

STRICT PROSECUTOR RULES (ZERO WISHFUL THINKING!):
1. Inspect every image in the list above with `read_file` to see WHERE the red fracture hotspot / escape path actually sits on the part.
2. HARD NO-OVERRIDE RULES:
   - If `kinematics_qa` reports `KINEMATIC_ESCAPE` or `RING_DEADLOCK_JAM` or `STATIC_COLLISION` on a non-separable print-in-place mechanism -> verdict MUST be `FAIL`!
   - If `print_truth_qa` reports `PEI_INSTABILITY` (inverted pyramid) or `FLOATING_ISLAND` -> verdict MUST be `FAIL`!
   - If `weakness_map` reports breaking load `< 8.0 kgf` with `Z_DELAMINATION` on a **load-bearing structural feature** (mounting ear, GoPro prong, cable spool roller, structural latch, bracket flange) -> verdict MUST be `FAIL`!
3. CONTEXT FILTERING (when you MAY mark `PASS` despite a low free-body number):
   - ONLY when visual inspection + product brief proves the low-force spot is either:
     (a) purely cosmetic / non-load-bearing (e.g. decorative leaf), OR
     (b) a light-duty hand tool whose XY fracture strength (~4 kgf) far exceeds its actual tiny working torque (e.g. a 2.5 mm plastic hex key for hand-tightening M4 screws, printed flat with `XY_FRACTURE` and zero Z-delamination), OR
     (c) a thin unbolted single half-plate whose thin step is fully backed/clamped in service (in which case note that bolted-assembly verification is required).
4. Give concrete, actionable CAD redesign fixes in Russian (`recommended_cad_fixes`) referencing real geometry (e.g. lay flat on XY, add R5+ root fillets, widen flange from 3.6 to 6 mm, add 360° dovetail interlock, make stop pocket symmetric for ±10 mm bidirectional travel, flip pyramid-up on PEI).

Return ONLY structured JSON via the `finish` tool matching the required schema."""

prosecutor = agent(prosecutor_prompt, role="CAD Physics Prosecutor", type_name="self")
verdict = await prosecutor(prosecutor_prompt, PROSECUTOR_SCHEMA)

# ---------------------------------------------------------------------------
# Phase 3: Optional Targeted Scenario FEA Re-check
# ---------------------------------------------------------------------------
req = verdict.get("optional_scenario_fea_request")
if isinstance(req, dict) and req.get("fixed_boxes") and req.get("load_boxes") and req.get("force_vectors_n"):
    phase("3. Targeted Scenario FEA Verification")
    log(f"Running targeted scenario FEA requested by Prosecutor: {req.get('reason', '')}")
    code = f"""
import json
from scripts.cad_physics_qa.weakness_map import run_scenario_fea
res = run_scenario_fea(
    {json.dumps(stls[0])},
    fixed_boxes={json.dumps(req['fixed_boxes'])},
    load_boxes={json.dumps(req['load_boxes'])},
    force_vectors_n={json.dumps(req['force_vectors_n'])},
    material_name={json.dumps(material)},
    cold_weather={repr(cold_weather)},
)
print(json.dumps(res))
"""
    s_proc = subprocess.run([VENV_PY, "-c", code], cwd=str(ROOT), capture_output=True, text=True)
    if s_proc.returncode == 0:
        scen_res = json.loads(s_proc.stdout)
        log(f"Scenario FEA result: {json.dumps(scen_res['scenarios'])}")
        verdict = await prosecutor(
            f"Targeted Scenario FEA completed:\n```json\n{json.dumps(scen_res, indent=2)}\n```\n"
            f"Update and finalize your verdict (set `optional_scenario_fea_request` to null).",
            PROSECUTOR_SCHEMA,
        )
        verdict["scenario_fea_result"] = scen_res
    else:
        log(f"Scenario FEA failed (skipping): {s_proc.stderr[:300]}")

del prosecutor

final_out = {
    "physics_overall_status": qa_report.get("overall_status"),
    "prosecutor_verdict": verdict,
    "artifacts": artifacts_list,
    "report_json": report_json_path,
}
(out_dir / "final_audit_verdict.json").write_text(json.dumps(final_out, ensure_ascii=False, indent=2), encoding="utf-8")
log(f"FINAL VERDICT: {verdict['verdict']} | classes={verdict['failure_classes']} | {verdict['summary_ru']}")
print(json.dumps(final_out, ensure_ascii=False, indent=2))

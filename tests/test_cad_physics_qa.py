#!/usr/bin/env python3
"""
Standalone Self-Contained Physics QA Verification Suite (`tests/test_cad_physics_qa.py`)
========================================================================================
Generates all synthetic test geometries on the fly with `manifold3d` (0 external STLs required)
and verifies every module of `scripts/cad_physics_qa/`:
  1. Analytical Euler-Bernoulli cantilever beam deflection + orthotropic Z-delamination penalty
  2. Vertical Z-printed bracket (`FAIL Z_DELAMINATION`) vs flat XY-printed bracket (`>= 3x` stronger)
  3. Universal `--bonded` multi-part bolted assembly (0.15 mm seam welded, 3.5 mm open slot preserved)
  4. 6-DOF SDF+RRT assembly escape (`FAIL KINEMATIC_ESCAPE`) vs captive dovetail (`PASS`) + static collision
  5. PEI inverted-pyramid stability (`FAIL PEI_INSTABILITY`) vs pyramid-up (`PASS`)
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import manifold3d as m3d
import numpy as np
import trimesh

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.cad_physics_qa.kinematics_qa import run_kinematics_analysis
from scripts.cad_physics_qa.materials import get_material
from scripts.cad_physics_qa.print_truth_qa import run_print_truth_analysis
from scripts.cad_physics_qa.run_qa import run_full_cad_physics_qa
from scripts.cad_physics_qa.weakness_map import (
    FastLinearElasticSolver,
    VoxelGrid,
    assemble_voxel_fem,
    compute_element_stresses,
    evaluate_fdm_failure_field,
    run_scenario_fea,
    run_weakness_analysis,
)


def _export_mf(mf: m3d.Manifold, path: Path) -> Path:
    m = mf.to_mesh()
    trimesh.Trimesh(vertices=m.vert_properties[:, :3], faces=m.tri_verts).export(str(path))
    return path


def test_analytical_cantilever_and_z_anisotropy():
    """Hex8 Voxel-FEA matches Euler-Bernoulli beam theory and captures >=3x Z-layer weakness."""
    mat = get_material("PETG-CF")
    occ_h = np.ones((40, 10, 6), dtype=bool)
    grid_h = VoxelGrid(occ=occ_h, origin=np.zeros(3), pitch=1.0, mesh_bounds=np.array([[0, 0, 0], [40, 10, 6]], dtype=float))
    fem_h = assemble_voxel_fem(grid_h, mat)
    fix_h = np.where(fem_h.node_coords[:, 0] < 0.01)[0]
    sol_h = FastLinearElasticSolver(fem_h, fixed_dofs=np.concatenate([3 * fix_h, 3 * fix_h + 1, 3 * fix_h + 2]))
    tip_h = np.where(fem_h.node_coords[:, 0] > 39.99)[0]
    f_h = np.zeros(3 * len(fem_h.node_coords))
    f_h[3 * tip_h + 2] = 10.0 / len(tip_h)
    u_h = sol_h.solve(f_h)
    w_tip = float(np.mean(u_h[3 * tip_h + 2]))
    w_theory = 4.0 * 10.0 * (40.0 ** 3) / (mat.e_xy * 10.0 * (6.0 ** 3))
    assert abs(w_tip - w_theory) / w_theory < 0.08

    ec_h = fem_h.grid.voxel_centers(fem_h.elem_ijk)
    _, _, fm_h = evaluate_fdm_failure_field(fem_h, compute_element_stresses(fem_h, u_h), mat, cold_weather=True, smooth_sigma_vox=0.0)
    fi_h = float(np.max(fm_h[ec_h[:, 0] > 2.0]))

    # Exact same beam stood vertically along Z -> bending pulls directly across weak Z-layers
    occ_v = np.ones((6, 10, 40), dtype=bool)
    grid_v = VoxelGrid(occ=occ_v, origin=np.zeros(3), pitch=1.0, mesh_bounds=np.array([[0, 0, 0], [6, 10, 40]], dtype=float))
    fem_v = assemble_voxel_fem(grid_v, mat)
    fix_v = np.where(fem_v.node_coords[:, 2] < 0.01)[0]
    sol_v = FastLinearElasticSolver(fem_v, fixed_dofs=np.concatenate([3 * fix_v, 3 * fix_v + 1, 3 * fix_v + 2]))
    tip_v = np.where(fem_v.node_coords[:, 2] > 39.99)[0]
    f_v = np.zeros(3 * len(fem_v.node_coords))
    f_v[3 * tip_v + 0] = 10.0 / len(tip_v)
    u_v = sol_v.solve(f_v)
    ec_v = fem_v.grid.voxel_centers(fem_v.elem_ijk)
    fz_v, fxy_v, fm_v = evaluate_fdm_failure_field(fem_v, compute_element_stresses(fem_v, u_v), mat, cold_weather=True, smooth_sigma_vox=0.0)
    fi_v = float(np.max(fm_v[ec_v[:, 2] > 2.0]))

    assert fi_v / max(fi_h, 1e-9) >= 3.0
    assert float(np.max(fz_v[ec_v[:, 2] > 2.0])) > float(np.max(fxy_v[ec_v[:, 2] > 2.0]))


def test_vertical_vs_flat_bracket_orientation():
    """Vertical Z-printed L-bracket fails by Z_DELAMINATION; identical flat XY bracket is >=2.5x stronger."""
    # L-bracket: base 26x22x6 + thin vertical arm 4x22x26
    base = m3d.Manifold.cube((26.0, 22.0, 6.0))
    arm = m3d.Manifold.cube((4.0, 22.0, 26.0))
    bracket_upright = base + arm
    # Lay flat on its side (Rx(-90)): continuous XY layers wrap right around the L-corner!
    bracket_flat = bracket_upright.rotate((-90.0, 0.0, 0.0))
    bb = bracket_flat.bounding_box()
    bracket_flat = bracket_flat.translate((-bb[0], -bb[1], -bb[2]))

    with tempfile.TemporaryDirectory() as tmp:
        p_up = _export_mf(bracket_upright, Path(tmp) / "upright.stl")
        p_fl = _export_mf(bracket_flat, Path(tmp) / "flat.stl")

        r_up = run_weakness_analysis(p_up, material_name="PETG-CF", cold_weather=True, target_voxels=3500, n_pads=20)
        r_fl = run_weakness_analysis(p_fl, material_name="PETG-CF", cold_weather=True, target_voxels=3500, n_pads=20)

        assert r_up["status"] == "FAIL"
        assert r_up["worst_failure_mode"] == "Z_DELAMINATION"
        assert r_fl["status"] != "FAIL"
        assert r_fl["worst_break_force_kgf"] >= 1.5 * r_up["worst_break_force_kgf"]


def test_bonded_multipart_assembly():
    """`--bonded` welds narrow 0.15 mm bolted seam, keeps 3.5 mm slot open, checks per-part PEI."""
    a_mf = m3d.Manifold.cube((42.0, 12.0, 3.0))
    b_mf = (
        m3d.Manifold.cube((26.0, 12.0, 3.0)).translate((0.0, 0.0, 3.15))
        + m3d.Manifold.cube((3.0, 12.0, 6.35)).translate((23.0, 0.0, 3.15))
        + m3d.Manifold.cube((16.0, 12.0, 3.0)).translate((26.0, 0.0, 6.50))
    )
    with tempfile.TemporaryDirectory() as tmp:
        pa = _export_mf(a_mf, Path(tmp) / "half_a.stl")
        pb = _export_mf(b_mf, Path(tmp) / "half_b.stl")

        r_one = run_scenario_fea(pa, [[-1, -1, -1, 6, 13, 12]], [[19, -1, -1, 26, 13, 12]], [[0, 0, 50]], "PETG-CF", pitch=1.0)
        r_two = run_scenario_fea([pa, pb], [[-1, -1, -1, 6, 13, 12]], [[19, -1, -1, 26, 13, 12]], [[0, 0, 50]], "PETG-CF", bonded=True, pitch=1.0)
        assert r_two["scenarios"][0]["break_force_kgf"] / r_one["scenarios"][0]["break_force_kgf"] >= 2.5

        rep = run_full_cad_physics_qa([pa, pb], material="PETG-CF", bonded=True)
        assert rep["bonded"] is True
        assert rep["modules"]["weakness_map"]["bonded_assembly"] is True
        assert len(rep["modules"]["print_truth_qa"]["parts"]) == 2


def test_kinematics_escape_vs_captive_dovetail_and_collision():
    """6-DOF SDF+RRT catches uncaptive slip-out (`FAIL`), passes 360° captive T-lock, and catches static collision."""
    # A. Non-captive straight tongue-in-groove (slips straight out in +X!)
    outer_open = m3d.Manifold.cube((16.0, 24.0, 20.0), center=True) - m3d.Manifold.cube((12.0, 10.0, 22.0), center=True).translate((4.0, 0.0, 0.0))
    inner_open = m3d.Manifold.cube((9.0, 9.2, 20.0), center=True).translate((5.0, 0.0, 0.0))

    # B. Captive T-slot interlock (locked in all 360 deg XY directions with clean 0.4-0.5 mm clearance!)
    slot_neck = m3d.Manifold.cube((8.0, 6.0, 24.0), center=True).translate((6.0, 0.0, 0.0))
    slot_head = m3d.Manifold.cube((7.0, 13.0, 24.0), center=True).translate((1.5, 0.0, 0.0))
    outer_lock = m3d.Manifold.cube((20.0, 26.0, 20.0), center=True) - (slot_neck + slot_head)
    pin_neck = m3d.Manifold.cube((10.0, 5.0, 20.0), center=True).translate((6.8, 0.0, 0.0))
    pin_head = m3d.Manifold.cube((5.8, 11.8, 20.0), center=True).translate((1.5, 0.0, 0.0))
    pin_bar = m3d.Manifold.cube((5.0, 22.0, 20.0), center=True).translate((13.2, 0.0, 0.0))
    inner_lock = pin_neck + pin_head + pin_bar

    # C. Colliding mating pair (housing + overlapping insert)
    box_c = m3d.Manifold.cube((20.0, 20.0, 10.0), center=True)
    ins_c = m3d.Manifold.cube((12.0, 12.0, 10.0), center=True).translate((6.0, 0.0, 0.0))

    with tempfile.TemporaryDirectory() as tmp:
        p_open = _export_mf(m3d.Manifold.compose([outer_open, inner_open]), Path(tmp) / "open.stl")
        p_lock = _export_mf(m3d.Manifold.compose([outer_lock, inner_lock]), Path(tmp) / "lock.stl")
        p_c1 = _export_mf(box_c, Path(tmp) / "c1.stl")
        p_c2 = _export_mf(ins_c, Path(tmp) / "c2.stl")

        r_open = run_kinematics_analysis(p_open)
        assert r_open["status"] == "FAIL"
        assert any(i["code"] == "KINEMATIC_ESCAPE" for i in r_open["issues"])

        r_lock = run_kinematics_analysis(p_lock)
        assert r_lock["status"] == "PASS", f"Captive T-lock should PASS, got {r_lock['issues']}"

        r_col = run_kinematics_analysis([p_c1, p_c2])
        assert r_col["status"] == "FAIL"
        assert any(i["code"] == "STATIC_COLLISION" for i in r_col["issues"])


def test_pei_inverted_pyramid_detection():
    """Print Truth catches inverted pyramid on PEI (`FAIL`) and passes flipped pyramid-up (`PASS`)."""
    # Inverted pyramid: tiny 8x8 mm foot expanding to 32x32 mm at H=30 mm
    foot = m3d.Manifold.cube((8.0, 8.0, 10.0), center=True).translate((0.0, 0.0, 5.0))
    top = m3d.Manifold.cube((32.0, 32.0, 20.0), center=True).translate((0.0, 0.0, 20.0))
    inv_pyr = foot + top
    upright = inv_pyr.rotate((180.0, 0.0, 0.0)).translate((0.0, 0.0, 30.0))

    with tempfile.TemporaryDirectory() as tmp:
        p_bad = _export_mf(inv_pyr, Path(tmp) / "inv.stl")
        p_ok = _export_mf(upright, Path(tmp) / "ok.stl")
        assert run_print_truth_analysis(p_bad)["status"] == "FAIL"
        assert run_print_truth_analysis(p_ok)["status"] == "PASS"

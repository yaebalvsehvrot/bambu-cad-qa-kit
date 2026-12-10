#!/usr/bin/env python3
"""
Module 2: 6-DOF SDF + RRT Assembly Kinematics, Clearance & Escape Engine (`kinematics_qa.py`)
=============================================================================================
Detects non-fracture mechanical failures that FEA cannot see:
  1. Print-in-place fusion / binding (exact `manifold3d.min_gap` < 0.25 mm on 0.4 mm nozzle)
  2. Assembly falling apart in hand (6-DOF RRT escape search with tilts & twists under
     realistic FDM shrinkage/flex tolerance `-0.15 mm` / `-0.25 mm`, tested for:
       - single component vs all others,
       - single joint lock vs neighbor,
       - two-hand ring split `{left half}` vs `{right half}`)
  3. Excess free-play wobble (max 6-DOF shift & angular tilt before wall contact)
  4. Renders a 3-frame Escape Storyboard PNG whenever a part escapes so the LLM Prosecutor
     sees *literally how* the mechanism falls apart!
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
from matplotlib.path import Path as MplPath
import matplotlib.pyplot as plt
import manifold3d as m3d
import numpy as np
from scipy import ndimage
from scipy.spatial.transform import Rotation
import trimesh


# ---------------------------------------------------------------------------
# 1. Exact Multi-Body Splitting & Fast 3D SDF Construction
# ---------------------------------------------------------------------------
def split_trimesh_bodies(mesh: trimesh.Trimesh) -> list[trimesh.Trimesh]:
    """Split an STL into connected watertight solid components sorted by volume desc."""
    parts = mesh.split(only_watertight=False)
    parts = [p for p in parts if len(p.faces) >= 4 and abs(float(p.volume)) > 0.1]
    parts.sort(key=lambda m: abs(float(m.volume)), reverse=True)
    return parts


def trimesh_to_manifold(mesh: trimesh.Trimesh) -> m3d.Manifold:
    m_mesh = m3d.Mesh(
        vert_properties=np.asarray(mesh.vertices, dtype=np.float32),
        tri_verts=np.asarray(mesh.faces, dtype=np.uint32),
    )
    return m3d.Manifold(m_mesh)


@dataclass
class VolumeSDF:
    sdf: np.ndarray        # float32 (nx, ny, nz), mm (+ outside, - inside)
    origin: np.ndarray     # (3,) float64 mm
    pitch: float           # mm
    bounds: np.ndarray     # (2, 3) float64 mm

    def query(self, pts: np.ndarray) -> np.ndarray:
        """
        Fast trilinearly interpolated signed distance (mm) for (M, 3) world points.
        Points outside the padded grid return a conservative positive distance.
        """
        nx, ny, nz = self.sdf.shape
        rel = (pts - self.origin[None, :]) / self.pitch - 0.5
        out = np.full(len(pts), 50.0, dtype=np.float64)

        in_box = (
            (rel[:, 0] >= 0.0) & (rel[:, 0] <= nx - 1.0001)
            & (rel[:, 1] >= 0.0) & (rel[:, 1] <= ny - 1.0001)
            & (rel[:, 2] >= 0.0) & (rel[:, 2] <= nz - 1.0001)
        )
        if not np.any(in_box):
            # Exact distance outside bounding box
            dx = np.maximum(0.0, np.maximum(self.bounds[0, 0] - pts[:, 0], pts[:, 0] - self.bounds[1, 0]))
            dy = np.maximum(0.0, np.maximum(self.bounds[0, 1] - pts[:, 1], pts[:, 1] - self.bounds[1, 1]))
            dz = np.maximum(0.0, np.maximum(self.bounds[0, 2] - pts[:, 2], pts[:, 2] - self.bounds[1, 2]))
            return np.sqrt(dx * dx + dy * dy + dz * dz)

        r = rel[in_box]
        i0 = np.floor(r[:, 0]).astype(np.int32)
        j0 = np.floor(r[:, 1]).astype(np.int32)
        k0 = np.floor(r[:, 2]).astype(np.int32)
        fx = r[:, 0] - i0
        fy = r[:, 1] - j0
        fz = r[:, 2] - k0

        s = self.sdf
        c000 = s[i0, j0, k0]
        c100 = s[i0 + 1, j0, k0]
        c010 = s[i0, j0 + 1, k0]
        c110 = s[i0 + 1, j0 + 1, k0]
        c001 = s[i0, j0, k0 + 1]
        c101 = s[i0 + 1, j0, k0 + 1]
        c011 = s[i0, j0 + 1, k0 + 1]
        c111 = s[i0 + 1, j0 + 1, k0 + 1]

        c00 = c000 * (1.0 - fx) + c100 * fx
        c10 = c010 * (1.0 - fx) + c110 * fx
        c01 = c001 * (1.0 - fx) + c101 * fx
        c11 = c011 * (1.0 - fx) + c111 * fx
        c0 = c00 * (1.0 - fy) + c10 * fy
        c1 = c01 * (1.0 - fy) + c11 * fy
        out[in_box] = c0 * (1.0 - fz) + c1 * fz

        if not np.all(in_box):
            p_out = pts[~in_box]
            dx = np.maximum(0.0, np.maximum(self.bounds[0, 0] - p_out[:, 0], p_out[:, 0] - self.bounds[1, 0]))
            dy = np.maximum(0.0, np.maximum(self.bounds[0, 1] - p_out[:, 1], p_out[:, 1] - self.bounds[1, 1]))
            dz = np.maximum(0.0, np.maximum(self.bounds[0, 2] - p_out[:, 2], p_out[:, 2] - self.bounds[1, 2]))
            out[~in_box] = np.maximum(self.pitch, np.sqrt(dx * dx + dy * dy + dz * dz))
        return out


def build_volume_sdf(mf: m3d.Manifold, pitch: float = 0.35, pad_mm: float = 3.0) -> VolumeSDF:
    """
    Build exact signed distance field (+ outside, - inside, in mm) for a Manifold
    by Z-slice rasterization + 3D Euclidean Distance Transform.
    """
    bb = mf.bounding_box()
    bmin = np.array([bb[0], bb[1], bb[2]], dtype=np.float64)
    bmax = np.array([bb[3], bb[4], bb[5]], dtype=np.float64)
    origin = bmin - pad_mm
    dims = (bmax - bmin) + 2.0 * pad_mm
    nx = int(math.ceil(dims[0] / pitch))
    ny = int(math.ceil(dims[1] / pitch))
    nz = int(math.ceil(dims[2] / pitch))

    occ = np.zeros((nx, ny, nz), dtype=bool)
    xs = origin[0] + (np.arange(nx, dtype=np.float64) + 0.5) * pitch
    ys = origin[1] + (np.arange(ny, dtype=np.float64) + 0.5) * pitch
    gx, gy = np.meshgrid(xs, ys, indexing="ij")

    for iz in range(nz):
        z_w = origin[2] + (iz + 0.5) * pitch
        if z_w <= bmin[2] + 1e-5 or z_w >= bmax[2] - 1e-5:
            continue
        cs = mf.slice(float(z_w))
        if cs.is_empty():
            continue
        polys = cs.to_polygons()
        if not polys:
            continue
        layer = np.zeros((nx, ny), dtype=bool)
        for poly in polys:
            if len(poly) < 3:
                continue
            pts = np.asarray(poly, dtype=np.float64)
            xmin, ymin = pts[:, 0].min(), pts[:, 1].min()
            xmax, ymax = pts[:, 0].max(), pts[:, 1].max()
            ix0 = max(0, int(math.floor((xmin - origin[0]) / pitch)) - 1)
            ix1 = min(nx, int(math.ceil((xmax - origin[0]) / pitch)) + 1)
            iy0 = max(0, int(math.floor((ymin - origin[1]) / pitch)) - 1)
            iy1 = min(ny, int(math.ceil((ymax - origin[1]) / pitch)) + 1)
            if ix1 <= ix0 or iy1 <= iy0:
                continue
            sub_pts = np.column_stack([gx[ix0:ix1, iy0:iy1].ravel(), gy[ix0:ix1, iy0:iy1].ravel()])
            inside = MplPath(pts).contains_points(sub_pts)
            layer[ix0:ix1, iy0:iy1] ^= inside.reshape(ix1 - ix0, iy1 - iy0)
        occ[:, :, iz] = layer

    dist_out = ndimage.distance_transform_edt(~occ).astype(np.float32) * float(pitch)
    dist_in = ndimage.distance_transform_edt(occ).astype(np.float32) * float(pitch)
    # Shift by -0.5*pitch on boundary so zero-isosurface sits right at the exact mesh face
    sdf = np.where(occ, -(dist_in - 0.5 * pitch), np.maximum(0.0, dist_out - 0.5 * pitch)).astype(np.float32)
    return VolumeSDF(sdf=sdf, origin=origin, pitch=pitch, bounds=np.vstack([bmin, bmax]))


def sample_surface_points(mesh: trimesh.Trimesh, n_points: int = 1800, seed: int = 42) -> np.ndarray:
    """Area-weighted surface sampling of moving part A for fast SDF pose checks."""
    rng = np.random.default_rng(seed)
    areas = np.asarray(mesh.area_faces, dtype=np.float64)
    probs = areas / max(areas.sum(), 1e-12)
    f_idx = rng.choice(len(mesh.faces), size=n_points, replace=True, p=probs)
    tris = mesh.triangles[f_idx]
    r1 = np.sqrt(rng.random(n_points))[:, None]
    r2 = rng.random(n_points)[:, None]
    pts = (1.0 - r1) * tris[:, 0] + (r1 * (1.0 - r2)) * tris[:, 1] + (r1 * r2) * tris[:, 2]
    return pts.astype(np.float64)


# ---------------------------------------------------------------------------
# 2. 6-DOF Pose Transform, Wobble Measurement & RRT-Escape Search
# ---------------------------------------------------------------------------
def transform_pose(pts_centered: np.ndarray, pivot: np.ndarray, pose: np.ndarray) -> np.ndarray:
    """pose = [tx, ty, tz (mm), rx, ry, rz (deg)]."""
    t = pose[:3]
    ang = pose[3:]
    if np.any(np.abs(ang) > 1e-6):
        rot = Rotation.from_euler("xyz", ang, degrees=True).as_matrix()
        return (pts_centered @ rot.T) + pivot[None, :] + t[None, :]
    return pts_centered + pivot[None, :] + t[None, :]


def min_signed_clearance(sdf: VolumeSDF, pts_centered: np.ndarray, pivot: np.ndarray, pose: np.ndarray) -> float:
    """Minimum signed distance (mm) over all surface samples of A at `pose` against B."""
    p = transform_pose(pts_centered, pivot, pose)
    d = sdf.query(p)
    # Use 0.3rd percentile (~5 worst points out of 1800) to avoid single-vertex discretization jitter
    return float(np.percentile(d, 0.3))


def fibonacci_sphere(n: int = 48) -> np.ndarray:
    """Return (n, 3) unit vectors uniformly distributed on the 3D sphere."""
    i = np.arange(n, dtype=np.float64)
    phi = math.pi * (3.0 - math.sqrt(5.0))
    y = 1.0 - (i / max(n - 1, 1)) * 2.0
    r = np.sqrt(np.maximum(0.0, 1.0 - y * y))
    th = phi * i
    return np.column_stack([np.cos(th) * r, y, np.sin(th) * r])


def probe_straight_and_helical_barrier(
    sdf: VolumeSDF,
    pts_centered: np.ndarray,
    pivot: np.ndarray,
    escape_dist_mm: float = 16.0,
) -> dict[str, Any]:
    """
    Sweep 360-deg XY + 3D spherical translation directions (zero tilt) and measure
    the minimum penetration barrier (mm) required to pull part A straight out of B!
    """
    # Combine 36 horizontal XY directions (every 10 deg) + 42 spherical 3D directions
    xy_angs = np.linspace(0.0, 2.0 * math.pi, 36, endpoint=False)
    dirs_xy = np.column_stack([np.cos(xy_angs), np.sin(xy_angs), np.zeros_like(xy_angs)])
    dirs_3d = fibonacci_sphere(42)
    all_dirs = np.vstack([dirs_xy, dirs_3d])
    steps = np.linspace(0.5, escape_dist_mm, 24)

    worst_pen_xy = 999.0
    worst_dir_xy = None
    worst_pen_3d = 999.0
    worst_dir_3d = None

    for idx, d in enumerate(all_dirs):
        # Maximum penetration depth along this straight ray
        ray_pen = 0.0
        for dist in steps:
            pose = np.array([d[0] * dist, d[1] * dist, d[2] * dist, 0.0, 0.0, 0.0])
            clr = min_signed_clearance(sdf, pts_centered, pivot, pose)
            pen = max(0.0, -clr)
            if pen > ray_pen:
                ray_pen = pen
            if ray_pen > worst_pen_3d and idx >= len(dirs_xy):
                break
        if idx < len(dirs_xy):
            if ray_pen < worst_pen_xy:
                worst_pen_xy = ray_pen
                worst_dir_xy = d.copy()
        if ray_pen < worst_pen_3d:
            worst_pen_3d = ray_pen
            worst_dir_3d = d.copy()

    return {
        "min_xy_barrier_mm": round(float(worst_pen_xy), 3),
        "weakest_xy_dir": [round(float(v), 3) for v in worst_dir_xy] if worst_dir_xy is not None else None,
        "min_3d_barrier_mm": round(float(worst_pen_3d), 3),
        "weakest_3d_dir": [round(float(v), 3) for v in worst_dir_3d] if worst_dir_3d is not None else None,
    }


def measure_free_play_wobble(
    sdf: VolumeSDF,
    pts_centered: np.ndarray,
    pivot: np.ndarray,
    shrink_tol_mm: float = 0.15,
) -> dict[str, Any]:
    """Measure max 6-DOF free play (translation mm & rotation deg) before hitting wall."""
    max_shift = {}
    for axis_idx, label in enumerate(("X", "Y", "Z")):
        span = 0.0
        for sign in (-1.0, +1.0):
            lo, hi = 0.0, 4.0
            for _ in range(9):
                mid = 0.5 * (lo + hi)
                pose = np.zeros(6)
                pose[axis_idx] = sign * mid
                if min_signed_clearance(sdf, pts_centered, pivot, pose) >= -shrink_tol_mm:
                    lo = mid
                else:
                    hi = mid
            span += lo
        max_shift[label] = round(span, 2)

    max_tilt = {}
    for axis_idx, label in enumerate(("RX", "RY", "RZ")):
        span = 0.0
        for sign in (-1.0, +1.0):
            lo, hi = 0.0, 12.0
            for _ in range(9):
                mid = 0.5 * (lo + hi)
                pose = np.zeros(6)
                pose[3 + axis_idx] = sign * mid
                if min_signed_clearance(sdf, pts_centered, pivot, pose) >= -shrink_tol_mm:
                    lo = mid
                else:
                    hi = mid
            span += lo
        max_tilt[label] = round(span, 2)

    return {"free_shift_mm": max_shift, "free_tilt_deg": max_tilt}


def run_rrt_escape_6dof(
    sdf: VolumeSDF,
    pts_centered: np.ndarray,
    pivot: np.ndarray,
    allow_pen_mm: float = 0.15,
    escape_dist_mm: float = 14.0,
    max_iters: int = 1600,
    max_tilt_deg: float = 12.0,
    seed: int = 42,
    constrain_xy_escape: bool = False,
) -> dict[str, Any]:
    """
    Goal-biased 6-DOF RRT ("Virtual Puzzle Breaker"):
    Tries to wiggle, tilt (roll/pitch/yaw up to ±max_tilt_deg), and extract part A
    out of environment B by `escape_dist_mm` without exceeding penetration `allow_pen_mm`.
    If `constrain_xy_escape=True`, checks radial/lateral escape (XY distance >= escape_dist_mm)
    specifically catching interlocks that fail sideways even if axial travel is intentional!
    """
    rng = np.random.default_rng(seed)
    start = np.zeros(6, dtype=np.float64)
    start_clr = min_signed_clearance(sdf, pts_centered, pivot, start)
    if start_clr < -max(allow_pen_mm, 0.35):
        return {
            "escaped": False,
            "reason": "initial_collision",
            "start_clearance_mm": round(start_clr, 3),
            "max_dist_reached_mm": 0.0,
            "path": [],
        }

    nodes = [start]
    parents = [-1]
    best_dist = 0.0
    best_idx = 0

    step_t = 1.15     # mm per RRT step
    step_r = 2.8      # deg per RRT step
    # Scale for nearest-neighbor metric (1 deg ~ 0.35 mm)
    w_scale = np.array([1.0, 1.0, 1.0, 0.35, 0.35, 0.35])

    for it in range(max_iters):
        # 35% bias outward in random radial/3D direction, 65% uniform exploration
        if rng.random() < 0.35:
            if constrain_xy_escape:
                ang = rng.uniform(0.0, 2.0 * math.pi)
                r_goal = escape_dist_mm * 1.4
                q_rand = np.array([
                    r_goal * math.cos(ang),
                    r_goal * math.sin(ang),
                    rng.uniform(-escape_dist_mm * 0.5, escape_dist_mm * 0.5),
                    rng.uniform(-max_tilt_deg, max_tilt_deg),
                    rng.uniform(-max_tilt_deg, max_tilt_deg),
                    rng.uniform(-max_tilt_deg, max_tilt_deg),
                ])
            else:
                v = rng.normal(size=3)
                v /= max(np.linalg.norm(v), 1e-9)
                q_rand = np.concatenate([
                    v * (escape_dist_mm * 1.4),
                    rng.uniform(-max_tilt_deg, max_tilt_deg, size=3),
                ])
        else:
            q_rand = np.array([
                rng.uniform(-escape_dist_mm * 1.2, escape_dist_mm * 1.2),
                rng.uniform(-escape_dist_mm * 1.2, escape_dist_mm * 1.2),
                rng.uniform(-escape_dist_mm * 1.2, escape_dist_mm * 1.2),
                rng.uniform(-max_tilt_deg, max_tilt_deg),
                rng.uniform(-max_tilt_deg, max_tilt_deg),
                rng.uniform(-max_tilt_deg, max_tilt_deg),
            ])

        arr = np.asarray(nodes)
        diffs = (arr - q_rand[None, :]) * w_scale[None, :]
        near_idx = int(np.argmin(np.sum(diffs * diffs, axis=1)))
        q_near = nodes[near_idx]

        # Steer towards q_rand
        dt = q_rand[:3] - q_near[:3]
        nt = float(np.linalg.norm(dt))
        if nt > step_t:
            dt = dt * (step_t / nt)
        dr = np.clip(q_rand[3:] - q_near[3:], -step_r, step_r)
        q_new = q_near.copy()
        q_new[:3] += dt
        q_new[3:] = np.clip(q_near[3:] + dr, -max_tilt_deg, max_tilt_deg)

        # Check midpoint and endpoint to prevent tunneling through thin dovetail lips!
        q_mid = 0.5 * (q_near + q_new)
        if min_signed_clearance(sdf, pts_centered, pivot, q_mid) < -allow_pen_mm:
            continue
        clr_new = min_signed_clearance(sdf, pts_centered, pivot, q_new)
        if clr_new < -allow_pen_mm:
            continue

        new_idx = len(nodes)
        nodes.append(q_new)
        parents.append(near_idx)

        dist_now = float(np.linalg.norm(q_new[:2])) if constrain_xy_escape else float(np.linalg.norm(q_new[:3]))
        if dist_now > best_dist:
            best_dist = dist_now
            best_idx = new_idx

        if dist_now >= escape_dist_mm:
            # Reconstruct escape path!
            path = []
            cur = new_idx
            while cur != -1:
                path.append(nodes[cur].tolist())
                cur = parents[cur]
            path.reverse()
            return {
                "escaped": True,
                "iters": it + 1,
                "allow_pen_mm": allow_pen_mm,
                "max_dist_reached_mm": round(dist_now, 2),
                "final_pose": [round(float(x), 2) for x in q_new],
                "path": path,
            }

    return {
        "escaped": False,
        "iters": max_iters,
        "allow_pen_mm": allow_pen_mm,
        "max_dist_reached_mm": round(best_dist, 2),
        "final_pose": [round(float(x), 2) for x in nodes[best_idx]],
        "path": [],
    }


def render_escape_storyboard_png(
    pts_moving: np.ndarray,
    pts_env: np.ndarray,
    pivot: np.ndarray,
    path: list[list[float]],
    out_png: Path,
    title: str,
) -> None:
    """Render a 3-frame storyboard (Start -> Mid-Escape -> Escaped!) for LLM visual review."""
    pts_c = pts_moving - pivot[None, :]
    if len(path) >= 3:
        frames = [
            ("Frame 1: Assembled (0%)", np.asarray(path[0])),
            ("Frame 2: Mid-Slip (50%)", np.asarray(path[len(path) // 2])),
            ("Frame 3: Escaped! (100%)", np.asarray(path[-1])),
        ]
    else:
        frames = [
            ("Frame 1: Assembled", np.zeros(6)),
            ("Frame 2: Max Reach", np.asarray(path[-1]) if path else np.zeros(6)),
            ("Frame 3: Locked", np.asarray(path[-1]) if path else np.zeros(6)),
        ]

    # Bounds covering environment + final escaped position
    p_end = transform_pose(pts_c, pivot, frames[-1][1])
    all_pts = np.vstack([pts_env, pts_moving, p_end])
    lo, hi = all_pts.min(axis=0), all_pts.max(axis=0)
    mid = 0.5 * (lo + hi)
    half = 0.56 * float(np.max(hi - lo))

    fig = plt.figure(figsize=(14.5, 5.2), dpi=130, facecolor="#F8FAFC")
    fig.suptitle(title, fontsize=11.5, fontweight="bold", color="#0F172A", y=0.98)

    for idx, (label, pose) in enumerate(frames, start=1):
        ax = fig.add_subplot(1, 3, idx, projection="3d", facecolor="#FFFFFF")
        p_now = transform_pose(pts_c, pivot, pose)
        ax.scatter(pts_env[:, 0], pts_env[:, 1], pts_env[:, 2], c="#334155", s=3.0, alpha=0.40, edgecolors="none")
        ax.scatter(p_now[:, 0], p_now[:, 1], p_now[:, 2], c="#DC2626", s=5.5, alpha=0.88, edgecolors="none")
        ax.set_title(
            f"{label}\n"
            f"dXYZ=({pose[0]:+.1f}, {pose[1]:+.1f}, {pose[2]:+.1f}) mm | "
            f"rot=({pose[3]:+.1f}°, {pose[4]:+.1f}°, {pose[5]:+.1f}°)",
            fontsize=8.8,
            color="#B91C1C" if idx == 3 else "#0F172A",
            fontweight="bold",
        )
        ax.set_xlim(mid[0] - half, mid[0] + half)
        ax.set_ylim(mid[1] - half, mid[1] + half)
        ax.set_zlim(mid[2] - half, mid[2] + half)
        ax.set_xlabel("X", fontsize=7.5)
        ax.set_ylabel("Y", fontsize=7.5)
        ax.set_zlabel("Z", fontsize=7.5)
        ax.view_init(elev=22, azim=-48)
        ax.tick_params(labelsize=6.5)

    fig.tight_layout(rect=[0, 0.01, 1, 0.92])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(str(out_png), dpi=130)
    plt.close(fig)


# ---------------------------------------------------------------------------
# 3. Main Multi-Body Kinematics, Clearance & Escape Audit
# ---------------------------------------------------------------------------
def run_kinematics_analysis(
    stl_paths: str | Path | list[str | Path],
    min_pip_gap_mm: float = 0.28,
    shrink_tol_mm: float = 0.16,
    sdf_pitch: float = 0.35,
    render_png_path: str | Path | None = None,
) -> dict[str, Any]:
    """
    Analyze multi-body / print-in-place assemblies for:
      1. Tight clearances / fusion risk (exact manifold3d min_gap < min_pip_gap_mm)
      2. Interlock failure / falling apart via 6-DOF RRT escape (both single-part vs ring
         AND 2-hand ring-split `{left half}` vs `{right half}` AND single-joint lock)
      3. Free-play wobble under realistic FDM shrinkage.
    """
    t0 = time.perf_counter()
    if isinstance(stl_paths, (str, Path)):
        paths = [Path(stl_paths)]
    else:
        paths = [Path(p) for p in stl_paths]

    bodies: list[trimesh.Trimesh] = []
    for p in paths:
        m = trimesh.load(str(p), force="mesh")
        bodies.extend(split_trimesh_bodies(m))

    n_bodies = len(bodies)
    if n_bodies < 2:
        return {
            "module": "kinematics_qa",
            "stls": [str(p) for p in paths],
            "n_bodies": n_bodies,
            "status": "SKIP_SINGLE_BODY",
            "issues": [],
            "elapsed_sec": round(time.perf_counter() - t0, 2),
        }

    manifolds = [trimesh_to_manifold(b) for b in bodies]
    centroids = np.array([b.centroid for b in bodies], dtype=np.float64)
    # Sort radial ring segments by angle around assembly center (keeping largest/core at index 0)
    asm_center = centroids.mean(axis=0)
    core_idx = 0  # largest volume is index 0
    others = list(range(1, n_bodies))
    others.sort(key=lambda idx: math.atan2(centroids[idx, 1] - asm_center[1], centroids[idx, 0] - asm_center[0]))
    order = [core_idx] + others
    bodies = [bodies[i] for i in order]
    manifolds = [manifolds[i] for i in order]
    centroids = centroids[order]

    # 1. Exact static pairwise clearances via C++ manifold3d.min_gap (0.0001 mm exact!)
    # Check every pair whose bounding boxes are within 2.5 mm
    pair_gaps: list[dict[str, Any]] = []
    min_gap_global = 999.0
    n_tight_pairs = 0
    for i in range(n_bodies):
        bi = bodies[i].bounds
        for j in range(i + 1, n_bodies):
            bj = bodies[j].bounds
            # Fast AABB rejection
            if (
                bi[1, 0] + 2.5 < bj[0, 0] or bj[1, 0] + 2.5 < bi[0, 0]
                or bi[1, 1] + 2.5 < bj[0, 1] or bj[1, 1] + 2.5 < bi[0, 1]
                or bi[1, 2] + 2.5 < bj[0, 2] or bj[1, 2] + 2.5 < bi[0, 2]
            ):
                continue
            gap = float(manifolds[i].min_gap(manifolds[j], 2.5))
            if gap < 2.49:
                pair_gaps.append({"pair": [i, j], "min_gap_mm": round(gap, 4)})
                min_gap_global = min(min_gap_global, gap)
                if gap < min_pip_gap_mm:
                    n_tight_pairs += 1

    pair_gaps.sort(key=lambda x: x["min_gap_mm"])

    # Determine characteristic size for escape threshold
    all_bmin = np.min([b.bounds[0] for b in bodies], axis=0)
    all_bmax = np.max([b.bounds[1] for b in bodies], axis=0)
    asm_dims = all_bmax - all_bmin
    xy_span = float(max(asm_dims[0], asm_dims[1]))
    escape_dist = float(np.clip(0.28 * xy_span, 10.0, 18.0))
    # Adapt SDF pitch for huge assemblies so SDF stays < 3M voxels (~0.3s)
    max_dim = float(np.max(asm_dims))
    eff_pitch = max(sdf_pitch, max_dim / 180.0)

    # 2. Construct key disassembly tests:
    #    Test A: Single movable segment (Part 1) vs entire rest of assembly
    #    Test B (if N >= 4 ring): Single joint lock (Part 1 vs Core Part 0 only, XY radial escape!)
    #            AND 2-hand split (Half A vs Half B in XY — how humans pull a ring apart!)
    escape_tests: list[dict[str, Any]] = []
    worst_escape_record = None
    best_storyboard_data = None

    def _run_test(
        test_name: str,
        moving_indices: list[int],
        env_indices: list[int],
        constrain_xy: bool,
    ) -> dict[str, Any]:
        nonlocal worst_escape_record, best_storyboard_data
        m_mov = trimesh.util.concatenate([bodies[i] for i in moving_indices])
        mf_env = m3d.Manifold.compose([manifolds[i] for i in env_indices])
        sdf_env = build_volume_sdf(mf_env, pitch=eff_pitch, pad_mm=2.5)
        pts_mov = sample_surface_points(m_mov, n_points=1600, seed=42)
        pivot = m_mov.centroid.copy()
        pts_c = pts_mov - pivot[None, :]

        straight = probe_straight_and_helical_barrier(sdf_env, pts_c, pivot, escape_dist_mm=escape_dist)
        wobble = measure_free_play_wobble(sdf_env, pts_c, pivot, shrink_tol_mm=shrink_tol_mm)
        rrt_nom = run_rrt_escape_6dof(
            sdf_env, pts_c, pivot,
            allow_pen_mm=0.05,
            escape_dist_mm=escape_dist,
            max_iters=1400,
            max_tilt_deg=10.0,
            seed=42,
            constrain_xy_escape=constrain_xy,
        )
        rrt_shrink = rrt_nom
        if not rrt_nom["escaped"]:
            rrt_shrink = run_rrt_escape_6dof(
                sdf_env, pts_c, pivot,
                allow_pen_mm=shrink_tol_mm,
                escape_dist_mm=escape_dist,
                max_iters=1800,
                max_tilt_deg=12.0,
                seed=77,
                constrain_xy_escape=constrain_xy,
            )

        rec = {
            "test_name": test_name,
            "moving_parts": moving_indices,
            "env_parts": env_indices,
            "constrain_xy": constrain_xy,
            "straight_barrier": straight,
            "wobble": wobble,
            "escaped_nominal": bool(rrt_nom["escaped"]),
            "escaped_with_shrink": bool(rrt_shrink["escaped"]),
            "rrt_summary": {
                "escaped": bool(rrt_shrink["escaped"]),
                "allow_pen_mm": rrt_shrink.get("allow_pen_mm"),
                "max_dist_reached_mm": rrt_shrink.get("max_dist_reached_mm"),
                "final_pose": rrt_shrink.get("final_pose"),
            },
        }
        escape_tests.append(rec)

        if rrt_shrink["escaped"] and worst_escape_record is None:
            worst_escape_record = rec
            m_env = trimesh.util.concatenate([bodies[i] for i in env_indices])
            pts_env = sample_surface_points(m_env, n_points=2200, seed=13)
            best_storyboard_data = (pts_mov, pts_env, pivot, rrt_shrink["path"], test_name)
        return rec

    # Test A: Part 1 vs all other parts (XY lateral escape out of ring/assembly)
    _run_test("single_part_vs_all_XY", [1], [i for i in range(n_bodies) if i != 1], constrain_xy=True)

    # Test B: For ring/multi-segment assemblies (N >= 4), test 2-hand ring split (Left Half vs Right Half)!
    if n_bodies >= 4:
        # Split non-core segments cleanly into 2 contiguous angular halves around the core
        half_n = n_bodies // 2
        half_a = list(range(0, half_n))
        half_b = list(range(half_n, n_bodies))
        _run_test("two_hand_half_split_XY", half_b, half_a, constrain_xy=True)

        # Also test direct joint lock between Core (0) and its immediate neighbor (1)
        # Find the neighbor with smallest min_gap to Part 0
        nbr_candidates = [g for g in pair_gaps if 0 in g["pair"]]
        if nbr_candidates:
            p0, p1 = nbr_candidates[0]["pair"]
            nbr = p1 if p0 == 0 else p0
            _run_test("core_vs_adjacent_joint_XY", [nbr], [0], constrain_xy=True)

    # 3. Exact Ring / Telescopic Mobility & Ring-Deadlock Check (catches jammed print-in-place rings!)
    mobility_report = None
    if n_bodies >= 4:
        vols = np.array([abs(float(b.volume)) for b in bodies])
        main_idx = [i for i in range(n_bodies) if vols[i] > 0.15 * float(np.median(vols))]
        if len(main_idx) >= 4:
            hn = len(main_idx) // 2
            mf_a = m3d.Manifold.compose([manifolds[i] for i in main_idx[:hn]])
            mf_b = m3d.Manifold.compose([manifolds[i] for i in main_idx[hn:]])
            cx, cy = float(asm_center[0]), float(asm_center[1])

            def _move_hel(mf_in: m3d.Manifold, dz: float, pitch_deg: float) -> m3d.Manifold:
                if abs(pitch_deg) < 1e-6:
                    return mf_in.translate((0.0, 0.0, dz))
                return mf_in.translate((-cx, -cy, 0.0)).rotate((0.0, 0.0, pitch_deg * dz)).translate((cx, cy, dz))

            # Auto-discover pitch (linear 0.0 or helical deg/mm) via fast coarse probe at dz=±2.0 mm
            coarse_pitches = np.linspace(-2.5, 2.5, 21)
            candidate_pitches = []
            for p_deg in coarse_pitches:
                c_up = (mf_a ^ _move_hel(mf_b, +2.0, float(p_deg))).volume()
                c_dn = (mf_a ^ _move_hel(mf_b, -2.0, float(p_deg))).volume()
                if c_up < 0.15 or c_dn < 0.15:
                    candidate_pitches.append((c_up + c_dn, float(p_deg)))
            candidate_pitches.sort(key=lambda x: x[0])
            test_pitches = [p for _, p in candidate_pitches[:4]]
            # Always include 0.0 and common helical pitches if coarse probe found nothing (jammed!)
            for extra_p in (0.0, 1.3333, 1.50, -1.3333, -1.50):
                if all(abs(extra_p - tp) > 0.08 for tp in test_pitches):
                    test_pitches.append(extra_p)

            best_up = best_dn = best_pitch = 0.0
            for p_deg in test_pitches:
                # Fine search around p_deg (±0.15 deg/mm)
                for dp in (0.0, -0.10, +0.10):
                    pp = p_deg + dp
                    up = 0.0
                    for dz in np.arange(0.5, 22.0, 0.5):
                        if (mf_a ^ _move_hel(mf_b, float(dz), pp)).volume() < 0.08:
                            up = float(dz)
                        else:
                            break
                    dn = 0.0
                    for dz in np.arange(0.5, 22.0, 0.5):
                        if (mf_a ^ _move_hel(mf_b, float(-dz), pp)).volume() < 0.08:
                            dn = float(dz)
                        else:
                            break
                    score = min(up, dn) + 0.15 * (up + dn)
                    best_score = min(best_up, best_dn) + 0.15 * (best_up + best_dn)
                    if score > best_score:
                        best_up, best_dn, best_pitch = up, dn, pp

            mobility_report = {
                "n_main_segments": len(main_idx),
                "detected_pitch_deg_per_mm": round(best_pitch, 3),
                "half_ring_stroke_up_mm": round(best_up, 2),
                "half_ring_stroke_down_mm": round(best_dn, 2),
                "total_stroke_mm": round(best_up + best_dn, 2),
            }

    # Compile issues & verdict
    issues: list[dict[str, Any]] = []
    if min_gap_global < 0.001:
        issues.append({
            "level": "FAIL",
            "code": "STATIC_COLLISION",
            "message": f"Parts intersect statically (min_gap={min_gap_global:.4f} mm) — will fuse solid!",
        })
    elif min_gap_global < min_pip_gap_mm:
        issues.append({
            "level": "FAIL",
            "code": "CLEARANCE_FUSION",
            "message": (
                f"Tight print-in-place clearance min_gap={min_gap_global:.4f} mm < {min_pip_gap_mm:.2f} mm "
                f"across {n_tight_pairs} part pairs — high risk of fusing/binding on 0.4 mm nozzle!"
            ),
        })

    if mobility_report is not None and mobility_report["total_stroke_mm"] < 5.0:
        issues.append({
            "level": "FAIL",
            "code": "RING_DEADLOCK_JAM",
            "message": (
                f"Multi-segment ring mechanism is DEADLOCKED / JAMMED! Half-ring travel is only "
                f"+{mobility_report['half_ring_stroke_up_mm']:.1f} / -{mobility_report['half_ring_stroke_down_mm']:.1f} mm "
                f"(total {mobility_report['total_stroke_mm']:.1f} mm < 5.0 mm) — cannot telescope/unscrew!"
            ),
        })

    # Check escape failures:
    # Note: single_part_vs_all_XY or two_hand_half_split_XY escaping means the assembly falls apart in hand!
    # Also check straight XY barrier on core_vs_adjacent_joint_XY (< 0.45 mm radial interlock = weak dovetail!)
    escaped_any = any(
        t["escaped_with_shrink"]
        for t in escape_tests
        if t["test_name"] in ("single_part_vs_all_XY", "two_hand_half_split_XY")
    )
    joint_test = next((t for t in escape_tests if t["test_name"] == "core_vs_adjacent_joint_XY"), None)
    weak_joint_xy = False
    if joint_test is not None:
        if joint_test["straight_barrier"]["min_xy_barrier_mm"] < 0.45 or joint_test["escaped_with_shrink"]:
            weak_joint_xy = True

    if escaped_any or weak_joint_xy:
        failing_names = [t["test_name"] for t in escape_tests if t["escaped_with_shrink"] or (t["test_name"] == "core_vs_adjacent_joint_XY" and t["straight_barrier"]["min_xy_barrier_mm"] < 0.45)]
        min_xy_bar = min(t["straight_barrier"]["min_xy_barrier_mm"] for t in escape_tests)
        issues.append({
            "level": "FAIL",
            "code": "KINEMATIC_ESCAPE",
            "message": (
                f"Assembly/interlock FAILS 6-DOF retention ({', '.join(failing_names)})! "
                f"Worst XY barrier={min_xy_bar:.2f} mm — parts can slip out / fall apart in hands!"
            ),
        })

    if render_png_path is not None and best_storyboard_data is not None:
        pts_mov, pts_env, pivot, path, tname = best_storyboard_data
        render_escape_storyboard_png(
            pts_mov,
            pts_env,
            pivot,
            path,
            Path(render_png_path),
            title=f"6-DOF Escape Storyboard: {paths[0].name} [{tname}] — FAIL (Parts Separate!)",
        )

    status = "FAIL" if any(i["level"] == "FAIL" for i in issues) else "PASS"
    elapsed = time.perf_counter() - t0
    return {
        "module": "kinematics_qa",
        "stls": [str(p) for p in paths],
        "n_bodies": n_bodies,
        "asm_dims_mm": [round(float(v), 2) for v in asm_dims],
        "sdf_pitch_mm": round(eff_pitch, 3),
        "min_static_gap_mm": round(min_gap_global, 4),
        "n_tight_pairs": n_tight_pairs,
        "tightest_pairs": pair_gaps[:6],
        "mobility_report": mobility_report,
        "escape_tests": escape_tests,
        "status": status,
        "issues": issues,
        "render_png": None if (render_png_path is None or best_storyboard_data is None) else str(render_png_path),
        "elapsed_sec": round(elapsed, 2),
    }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="6-DOF SDF+RRT Assembly Kinematics & Clearance Audit")
    ap.add_argument("stls", nargs="+", help="One multi-body STL or multiple mating STLs")
    ap.add_argument("--min-gap", type=float, default=0.28)
    ap.add_argument("--shrink", type=float, default=0.16)
    ap.add_argument("--png", default=None)
    args = ap.parse_args()

    res = run_kinematics_analysis(
        args.stls,
        min_pip_gap_mm=args.min_gap,
        shrink_tol_mm=args.shrink,
        render_png_path=args.png,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))

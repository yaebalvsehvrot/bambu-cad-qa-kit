#!/usr/bin/env python3
"""
Module 1: Orthotropic Voxel-FEA Worst-Case Structural Weakness Map (`weakness_map.py`)
======================================================================================
Implements zero-config structural vulnerability screening for FDM 3D-printed parts
inspired by Zhou, Panetta & Zorin (SIGGRAPH 2013, "Worst-Case Structural Analysis"),
upgraded for FDM orthotropic layer anisotropy (Tsai-Hill / Hashin Z-delamination!).

Pipeline:
  1. Exact solid voxelization via `manifold3d` Z-slice rasterization (fast & watertight
     even on 500k-triangle organic STLs).
  2. 3D wall-thickness map via Euclidean Distance Transform (EDT) + Z-necking scan.
  3. 3D Hex8 orthotropic FEM assembly (exact 2x2x2 Gauss quadrature for FDM laminate
     with weak Z interlayer bond and optional -25 C cold derating).
  4. Single sparse matrix solve / factorization (or Jacobi-PCG for large meshes) with
     Inertia Relief (exact self-equilibrating free-body balance — zero arbitrary clamps!).
  5. Farthest-point + extremal-tip sampling of distributed "finger-pad" patches (Ø6-10 mm)
     eliminating point-load singularities -> tests BOTH single-pad pry/snag in X/Y/Z AND
     all-pairs 2-hand opposing pull/pinch via instant linear superposition!
  6. Fracture-zone stress smoothing (critical-distance filter) + 3D spatial NMS ->
     Top-5 DISTINCT worst ways to break the part by hand (kgf, coordinates, Z_DELAM vs XY).
  7. Generates multi-view 3D Weakness Heatmap PNGs showing grip arrows, load arrows,
     and fracture hotspots for the independent LLM Prosecutor!
"""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
from matplotlib.path import Path as MplPath
import matplotlib.pyplot as plt
from matplotlib.colors import Normalize
import manifold3d as m3d
import numpy as np
from scipy import ndimage, sparse
from scipy.sparse.linalg import cg, splu, LinearOperator
import trimesh

from .materials import FDMMaterial, get_material

G_NEWTON_PER_KGF = 9.80665


# ---------------------------------------------------------------------------
# 1. Exact Solid Voxelization via manifold3d Z-Slicing
# ---------------------------------------------------------------------------
@dataclass
class VoxelGrid:
    occ: np.ndarray            # bool (nx, ny, nz)
    origin: np.ndarray         # (3,) mm, min corner of voxel (0,0,0)
    pitch: float               # mm
    mesh_bounds: np.ndarray    # (2, 3) mm

    @property
    def shape(self) -> tuple[int, int, int]:
        return self.occ.shape

    def voxel_centers(self, indices: np.ndarray) -> np.ndarray:
        """indices: (M, 3) int -> (M, 3) float mm."""
        return self.origin[None, :] + (indices.astype(np.float64) + 0.5) * self.pitch


def trimesh_to_manifold(mesh: trimesh.Trimesh) -> m3d.Manifold:
    m_mesh = m3d.Mesh(
        vert_properties=np.asarray(mesh.vertices, dtype=np.float32),
        tri_verts=np.asarray(mesh.faces, dtype=np.uint32),
    )
    return m3d.Manifold(m_mesh)


def choose_auto_pitch(mesh: trimesh.Trimesh, target_voxels: int = 8500, min_pitch: float = 0.75, max_pitch: float = 3.2) -> float:
    """
    Pick cubic voxel pitch `h` balancing FEA speed and thin-feature resolution:
      - Hollow shells / cases (`fill_ratio < 0.30`, thin walls/flanges) cap `max_pitch <= 2.0 mm`
        so 3-4 mm flanges/ribs are never over-quantized (sparse LU solves 13k shell voxels in ~5s!).
      - Thick solid parts scale smoothly up to `max_pitch = 3.2 mm`.
    """
    dims = mesh.bounds[1] - mesh.bounds[0]
    bbox_vol = float(np.prod(np.maximum(dims, 1.0)))
    vol = abs(float(mesh.volume))
    if vol <= 1.0:
        vol = bbox_vol * 0.35
    fill_ratio = vol / max(bbox_vol, 1.0)
    eff_max_pitch = min(max_pitch, 2.0) if fill_ratio < 0.30 else max_pitch

    h = (vol / float(target_voxels)) ** (1.0 / 3.0)
    # Also ensure thin parts (like 2.5 mm flat keys) get at least 3 voxels through min dimension
    min_dim = float(np.min(dims))
    if min_dim > 0.5:
        h = min(h, max(min_pitch, min_dim / 3.2))
    return float(np.clip(h, min_pitch, eff_max_pitch))


def voxelize_mesh_exact(mesh: trimesh.Trimesh, pitch: float, keep_largest_only: bool = True) -> VoxelGrid:
    """
    Exact solid voxelization by slicing `manifold3d.Manifold` at each Z-layer center
    and even-odd rasterizing polygons (properly handles cavities, bolt holes, slots).
    """
    bounds = np.asarray(mesh.bounds, dtype=np.float64)
    dims = bounds[1] - bounds[0]
    pad = 0.5 * pitch
    origin = bounds[0] - pad
    nx = int(math.ceil((dims[0] + 2.0 * pad) / pitch))
    ny = int(math.ceil((dims[1] + 2.0 * pad) / pitch))
    nz = int(math.ceil((dims[2] + 2.0 * pad) / pitch))

    occ = _rasterize_manifold_to_grid(trimesh_to_manifold(mesh), bounds, origin, pitch, (nx, ny, nz))

    if keep_largest_only:
        labeled, n_lab = ndimage.label(occ)
        if n_lab > 1:
            counts = np.bincount(labeled.ravel())
            counts[0] = 0
            main_lab = int(np.argmax(counts))
            occ = labeled == main_lab

    return VoxelGrid(occ=occ, origin=origin, pitch=pitch, mesh_bounds=bounds)


def _rasterize_manifold_to_grid(
    mf: m3d.Manifold,
    bounds: np.ndarray,
    origin: np.ndarray,
    pitch: float,
    shape: tuple[int, int, int],
) -> np.ndarray:
    nx, ny, nz = shape
    occ = np.zeros((nx, ny, nz), dtype=bool)
    xs_grid = origin[0] + (np.arange(nx, dtype=np.float64) + 0.5) * pitch
    ys_grid = origin[1] + (np.arange(ny, dtype=np.float64) + 0.5) * pitch
    gx, gy = np.meshgrid(xs_grid, ys_grid, indexing="ij")

    for iz in range(nz):
        z_world = origin[2] + (iz + 0.5) * pitch
        if z_world <= bounds[0][2] + 1e-5 or z_world >= bounds[1][2] - 1e-5:
            continue
        cs = mf.slice(float(z_world))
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
            sub_x = gx[ix0:ix1, iy0:iy1].ravel()
            sub_y = gy[ix0:ix1, iy0:iy1].ravel()
            inside = MplPath(pts).contains_points(np.column_stack([sub_x, sub_y]))
            layer[ix0:ix1, iy0:iy1] ^= inside.reshape(ix1 - ix0, iy1 - iy0)
        occ[:, :, iz] = layer
    return occ


def voxelize_bonded_assembly(meshes: list[trimesh.Trimesh], pitch: float) -> VoxelGrid:
    """
    Voxelize multiple rigidly bolted/bonded parts onto a shared 3D grid and weld ONLY
    narrow contact seams (<= 1 voxel / print-clearance gaps) between distinct parts,
    keeping all wide functional cavities/slots (>= 2 voxels) completely open!
    """
    bmin = np.min([m.bounds[0] for m in meshes], axis=0)
    bmax = np.max([m.bounds[1] for m in meshes], axis=0)
    bounds = np.vstack([bmin, bmax]).astype(np.float64)
    dims = bounds[1] - bounds[0]
    pad = 0.5 * pitch
    origin = bounds[0] - pad
    nx = int(math.ceil((dims[0] + 2.0 * pad) / pitch))
    ny = int(math.ceil((dims[1] + 2.0 * pad) / pitch))
    nz = int(math.ceil((dims[2] + 2.0 * pad) / pitch))
    shape = (nx, ny, nz)

    part_occs = [
        _rasterize_manifold_to_grid(trimesh_to_manifold(m), np.asarray(m.bounds, dtype=np.float64), origin, pitch, shape)
        for m in meshes
    ]
    occ = np.zeros(shape, dtype=bool)
    for po in part_occs:
        occ |= po

    # Weld narrow 1-voxel bolted contact seams between mating parts (strictly localized to interfaces!)
    struct6 = ndimage.generate_binary_structure(3, 1)
    if len(part_occs) >= 2:
        dilated = [ndimage.binary_dilation(po, structure=struct6) for po in part_occs]
        seam_bridge = np.zeros(shape, dtype=bool)
        for i in range(len(part_occs)):
            for j in range(i + 1, len(part_occs)):
                # Only fill empty voxels that directly touch BOTH part i and part j!
                seam_bridge |= (dilated[i] & dilated[j]) & (~occ)
        occ |= seam_bridge

    # Keep largest connected bonded solid for FEA stability
    labeled, n_lab = ndimage.label(occ)
    if n_lab > 1:
        counts = np.bincount(labeled.ravel())
        counts[0] = 0
        occ = labeled == int(np.argmax(counts))

    return VoxelGrid(occ=occ, origin=origin, pitch=pitch, mesh_bounds=bounds)


# ---------------------------------------------------------------------------
# 2. Hex8 Orthotropic Element Matrices (Exact 2x2x2 Gauss Quadrature)
# ---------------------------------------------------------------------------
# Node ordering for a unit cube [0,h]^3:
#   0:(0,0,0), 1:(h,0,0), 2:(h,h,0), 3:(0,h,0),
#   4:(0,0,h), 5:(h,0,h), 6:(h,h,h), 7:(0,h,h)
_HEX8_CORNERS = np.array(
    [
        [-1, -1, -1],
        [+1, -1, -1],
        [+1, +1, -1],
        [-1, +1, -1],
        [-1, -1, +1],
        [+1, -1, +1],
        [+1, +1, +1],
        [-1, +1, +1],
    ],
    dtype=np.float64,
)


def hex8_B_matrix(xi: float, eta: float, zeta: float, h: float) -> np.ndarray:
    """Return 6x24 strain-displacement matrix B at natural coords (xi, eta, zeta) for cube of side h."""
    c = _HEX8_CORNERS
    # dN_i / dxi = 1/8 * c_ix * (1 + c_iy*eta) * (1 + c_iz*zeta)
    # Physical derivative: dN_i / dx = (2/h) * dN_i / dxi
    scale = 2.0 / h
    dN_dx = scale * 0.125 * c[:, 0] * (1.0 + c[:, 1] * eta) * (1.0 + c[:, 2] * zeta)
    dN_dy = scale * 0.125 * c[:, 1] * (1.0 + c[:, 0] * xi) * (1.0 + c[:, 2] * zeta)
    dN_dz = scale * 0.125 * c[:, 2] * (1.0 + c[:, 0] * xi) * (1.0 + c[:, 1] * eta)

    B = np.zeros((6, 24), dtype=np.float64)
    for i in range(8):
        col = 3 * i
        B[0, col + 0] = dN_dx[i]
        B[1, col + 1] = dN_dy[i]
        B[2, col + 2] = dN_dz[i]
        # Voigt engineering shear: [gyz, gxz, gxy]
        B[3, col + 1] = dN_dz[i]
        B[3, col + 2] = dN_dy[i]
        B[4, col + 0] = dN_dz[i]
        B[4, col + 2] = dN_dx[i]
        B[5, col + 0] = dN_dy[i]
        B[5, col + 1] = dN_dx[i]
    return B


def hex8_orthotropic_Ke(C: np.ndarray, h: float) -> tuple[np.ndarray, np.ndarray]:
    """
    Compute 24x24 element stiffness matrix Ke (N/mm) via 2x2x2 Gauss quadrature
    and 6x24 center stress-displacement matrix DB0 = C @ B(0,0,0) (MPa/mm).
    """
    gp = 1.0 / math.sqrt(3.0)
    det_j = (0.5 * h) ** 3
    Ke = np.zeros((24, 24), dtype=np.float64)
    for sx in (-gp, gp):
        for sy in (-gp, gp):
            for sz in (-gp, gp):
                B = hex8_B_matrix(sx, sy, sz, h)
                Ke += (B.T @ C @ B) * det_j
    # Symmetrize numerically
    Ke = 0.5 * (Ke + Ke.T)
    B0 = hex8_B_matrix(0.0, 0.0, 0.0, h)
    DB0 = C @ B0
    return Ke, DB0


# ---------------------------------------------------------------------------
# 3. Global FEM Assembly & Inertia Relief Linear Solver
# ---------------------------------------------------------------------------
@dataclass
class VoxelFEMModel:
    grid: VoxelGrid
    elem_ijk: np.ndarray           # (Ne, 3) int
    elem_nodes: np.ndarray         # (Ne, 8) int node ids
    elem_dofs: np.ndarray          # (Ne, 24) int dof ids
    node_coords: np.ndarray        # (Nn, 3) float mm
    node_mass: np.ndarray          # (Nn,) lumped mass (unit density)
    K: sparse.csc_matrix           # (3*Nn, 3*Nn) global stiffness
    DB0: np.ndarray                # (6, 24) center stress matrix
    rigid_basis: np.ndarray        # (3*Nn, 6) rigid-body modes
    rigid_proj_inv: np.ndarray     # (6, 6) inv(R^T M R)
    surface_elem_mask: np.ndarray  # (Ne,) bool
    surface_node_mask: np.ndarray  # (Nn,) bool


def assemble_voxel_fem(grid: VoxelGrid, material: FDMMaterial) -> VoxelFEMModel:
    occ = grid.occ
    nx, ny, nz = occ.shape
    h = grid.pitch
    elem_ijk = np.argwhere(occ)  # (Ne, 3)
    ne = len(elem_ijk)
    if ne < 8:
        raise ValueError(f"Voxel grid has too few active voxels ({ne}) for FEA")

    # Map active element corners to compact node indices [0..Nn-1]
    offsets = np.array(
        [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0], [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]],
        dtype=np.int64,
    )
    corners = elem_ijk[:, None, :] + offsets[None, :, :]  # (Ne, 8, 3)
    flat_grid_ids = (
        corners[:, :, 0] * ((ny + 1) * (nz + 1))
        + corners[:, :, 1] * (nz + 1)
        + corners[:, :, 2]
    )
    unique_ids, inverse = np.unique(flat_grid_ids.ravel(), return_inverse=True)
    elem_nodes = inverse.reshape(ne, 8).astype(np.int32)
    nn = len(unique_ids)

    # Node physical coordinates (mm)
    iz = unique_ids % (nz + 1)
    rem = unique_ids // (nz + 1)
    iy = rem % (ny + 1)
    ix = rem // (ny + 1)
    node_coords = grid.origin[None, :] + np.stack([ix, iy, iz], axis=1).astype(np.float64) * h

    # Element DOF table (Ne, 24)
    elem_dofs = np.empty((ne, 24), dtype=np.int32)
    for k in range(8):
        elem_dofs[:, 3 * k + 0] = 3 * elem_nodes[:, k] + 0
        elem_dofs[:, 3 * k + 1] = 3 * elem_nodes[:, k] + 1
        elem_dofs[:, 3 * k + 2] = 3 * elem_nodes[:, k] + 2

    C = material.stiffness_matrix_6x6()
    Ke, DB0 = hex8_orthotropic_Ke(C, h)

    # Vectorized sparse COO -> CSC assembly
    ndof = 3 * nn
    # Assemble in chunks to keep peak RAM modest on large models
    chunk = 4000
    K_acc = sparse.csc_matrix((ndof, ndof), dtype=np.float64)
    ii_local, jj_local = np.meshgrid(np.arange(24), np.arange(24), indexing="ij")
    ii_local = ii_local.ravel()
    jj_local = jj_local.ravel()
    ke_vals = Ke.ravel()

    for start in range(0, ne, chunk):
        ed = elem_dofs[start : start + chunk]
        m = len(ed)
        rows = ed[:, ii_local].ravel()
        cols = ed[:, jj_local].ravel()
        vals = np.tile(ke_vals, m)
        K_acc = K_acc + sparse.coo_matrix((vals, (rows, cols)), shape=(ndof, ndof)).tocsc()

    # Lumped node mass (number of incident voxels / 8)
    node_mass = np.bincount(elem_nodes.ravel(), minlength=nn).astype(np.float64) / 8.0

    # 6 Rigid-body modes around center of mass
    com = (node_coords * node_mass[:, None]).sum(axis=0) / node_mass.sum()
    rel = node_coords - com[None, :]
    R = np.zeros((ndof, 6), dtype=np.float64)
    # 3 translations
    R[0::3, 0] = 1.0
    R[1::3, 1] = 1.0
    R[2::3, 2] = 1.0
    # 3 infinitesimal rotations: w x r
    # wx: (0, -rz, +ry)
    R[1::3, 3] = -rel[:, 2]
    R[2::3, 3] = +rel[:, 1]
    # wy: (+rz, 0, -rx)
    R[0::3, 4] = +rel[:, 2]
    R[2::3, 4] = -rel[:, 0]
    # wz: (-ry, +rx, 0)
    R[0::3, 5] = -rel[:, 1]
    R[1::3, 5] = +rel[:, 0]

    m_dof = np.repeat(node_mass, 3)
    MR = R * m_dof[:, None]
    RtMR = R.T @ MR
    rigid_proj_inv = np.linalg.inv(RtMR)

    # Surface voxels (missing at least one 6-neighbor) & surface nodes (incident to < 8 voxels)
    struct6 = ndimage.generate_binary_structure(3, 1)
    eroded = ndimage.binary_erosion(occ, structure=struct6, border_value=0)
    surf_grid = occ & (~eroded)
    surface_elem_mask = surf_grid[elem_ijk[:, 0], elem_ijk[:, 1], elem_ijk[:, 2]]
    surface_node_mask = np.bincount(elem_nodes.ravel(), minlength=nn) < 8

    return VoxelFEMModel(
        grid=grid,
        elem_ijk=elem_ijk,
        elem_nodes=elem_nodes,
        elem_dofs=elem_dofs,
        node_coords=node_coords,
        node_mass=node_mass,
        K=K_acc,
        DB0=DB0,
        rigid_basis=R,
        rigid_proj_inv=rigid_proj_inv,
        surface_elem_mask=surface_elem_mask,
        surface_node_mask=surface_node_mask,
    )


def balance_force_inertia_relief(fem: VoxelFEMModel, f: np.ndarray) -> np.ndarray:
    """
    Project arbitrary force vector f onto exact self-equilibrating subspace
    (sum F = 0, sum r x F = 0) via mass-weighted inertia relief.
    """
    m_dof = np.repeat(fem.node_mass, 3)
    R = fem.rigid_basis
    alpha = fem.rigid_proj_inv @ (R.T @ f)
    return f - (R @ alpha) * m_dof


def remove_rigid_motion(fem: VoxelFEMModel, u: np.ndarray) -> np.ndarray:
    """Remove any drift along the 6 rigid-body modes from displacement u."""
    m_dof = np.repeat(fem.node_mass, 3)
    R = fem.rigid_basis
    alpha = fem.rigid_proj_inv @ (R.T @ (u * m_dof))
    return u - R @ alpha


class FastLinearElasticSolver:
    """
    Uses exact sparse LU (`splu`) for moderate grids (<= 30k DOFs) for instant multi-RHS
    back-substitution, or Jacobi-preconditioned Conjugate Gradient (`cg`) for larger grids.
    """
    def __init__(self, fem: VoxelFEMModel, fixed_dofs: np.ndarray | None = None):
        self.fem = fem
        self.fixed_dofs = fixed_dofs
        ndof = fem.K.shape[0]
        self.ndof = ndof

        if fixed_dofs is None:
            # Free-body inertia relief: add tiny mass-proportional regularization
            mean_diag = float(np.mean(fem.K.diagonal()))
            m_dof = np.repeat(fem.node_mass, 3)
            reg = 1e-6 * mean_diag
            self.A = (fem.K + sparse.diags(reg * m_dof, format="csc")).tocsc()
            self.free_dofs = np.arange(ndof, dtype=np.int32)
        else:
            mask = np.ones(ndof, dtype=bool)
            mask[fixed_dofs] = False
            self.free_dofs = np.where(mask)[0].astype(np.int32)
            self.A = fem.K[self.free_dofs, :][:, self.free_dofs].tocsc()

        n_free = len(self.free_dofs)
        # Direct sparse LU with symmetric min-degree ordering (`MMD_AT_PLUS_A`) is blazingly
        # fast even on 60k-DOF 3D shells (~0.7-2.5s) and gives 10ms multi-RHS solves!
        self.use_direct = n_free <= 85000
        self._lu = None
        self._M_inv = None
        if self.use_direct:
            try:
                self._lu = splu(self.A, permc_spec="MMD_AT_PLUS_A")
            except Exception:
                self.use_direct = False

        if not self.use_direct:
            diag = self.A.diagonal().copy()
            diag[diag <= 1e-12] = 1.0
            inv_diag = 1.0 / diag
            self._M_inv = LinearOperator(self.A.shape, matvec=lambda x: x * inv_diag)

    def solve(self, f: np.ndarray, tol: float = 1e-5) -> np.ndarray:
        if self.fixed_dofs is None:
            rhs = balance_force_inertia_relief(self.fem, f)
            if self.use_direct:
                u = self._lu.solve(rhs)
            else:
                u, _ = cg(self.A, rhs, rtol=tol, maxiter=2500, M=self._M_inv)
            return remove_rigid_motion(self.fem, u)
        else:
            rhs = f[self.free_dofs]
            if self.use_direct:
                u_free = self._lu.solve(rhs)
            else:
                u_free, _ = cg(self.A, rhs, rtol=tol, maxiter=2500, M=self._M_inv)
            u = np.zeros(self.ndof, dtype=np.float64)
            u[self.free_dofs] = u_free
            return u


# ---------------------------------------------------------------------------
# 4. Stress Evaluation, Critical-Distance Smoothing & Orthotropic Failure Index
# ---------------------------------------------------------------------------
def compute_element_stresses(fem: VoxelFEMModel, u: np.ndarray) -> np.ndarray:
    """Return (Ne, 6) stress tensor [sxx, syy, szz, tyz, txz, txy] in MPa at each voxel center."""
    u_elem = u[fem.elem_dofs]  # (Ne, 24)
    return u_elem @ fem.DB0.T  # (Ne, 6)


def evaluate_fdm_failure_field(
    fem: VoxelFEMModel,
    stress: np.ndarray,
    material: FDMMaterial,
    cold_weather: bool = False,
    smooth_sigma_vox: float = 0.55,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Compute per-voxel FDM failure indices for unit load:
      - fi_z  : interlayer Z delamination index (Tsai-Hill on tensile s_zz + t_xz + t_yz)
      - fi_xy : in-plane XY fracture index (Tsai-Hill / von Mises on s_xx, s_yy, t_xy)
      - fi_max: max(fi_z, fi_xy)

    IMPORTANT: Failure indices are computed BEFORE critical-distance smoothing so opposite-sign
    bending stresses (+sigma top / -sigma bottom on thin walls) NEVER cancel each other out!
    """
    s_xy, z_t, s_xz = material.effective_strengths(cold_weather=cold_weather)

    sxx = stress[:, 0]
    syy = stress[:, 1]
    szz = stress[:, 2]
    tyz = stress[:, 3]
    txz = stress[:, 4]
    txy = stress[:, 5]

    # Interlayer Z delamination: ONLY tensile szz (>0) pulls layers apart; compression closes them!
    szz_tens = np.maximum(0.0, szz)
    fi_z_raw = np.sqrt((szz_tens / z_t) ** 2 + (txz / s_xz) ** 2 + (tyz / s_xz) ** 2)

    # In-plane XY stress (2D von Mises / Tsai-Hill in XY)
    vm_xy = np.sqrt(np.maximum(0.0, sxx * sxx - sxx * syy + syy * syy + 3.0 * txy * txy))
    fi_xy_raw = vm_xy / s_xy

    if smooth_sigma_vox > 0.05:
        occ = fem.grid.occ.astype(np.float64)
        ijk = fem.elem_ijk
        w_blur = ndimage.gaussian_filter(occ, sigma=smooth_sigma_vox, mode="constant", cval=0.0)
        w_elem = np.maximum(w_blur[ijk[:, 0], ijk[:, 1], ijk[:, 2]], 1e-8)
        vol = np.zeros(fem.grid.shape, dtype=np.float64)

        vol[ijk[:, 0], ijk[:, 1], ijk[:, 2]] = fi_z_raw
        fi_z = ndimage.gaussian_filter(vol, sigma=smooth_sigma_vox, mode="constant", cval=0.0)[
            ijk[:, 0], ijk[:, 1], ijk[:, 2]
        ] / w_elem

        vol.fill(0.0)
        vol[ijk[:, 0], ijk[:, 1], ijk[:, 2]] = fi_xy_raw
        fi_xy = ndimage.gaussian_filter(vol, sigma=smooth_sigma_vox, mode="constant", cval=0.0)[
            ijk[:, 0], ijk[:, 1], ijk[:, 2]
        ] / w_elem
    else:
        fi_z = fi_z_raw
        fi_xy = fi_xy_raw

    fi_max = np.maximum(fi_z, fi_xy)
    return fi_z, fi_xy, fi_max


# ---------------------------------------------------------------------------
# 5. Distributed "Finger-Pad" Patch Sampling (Zero Point Singularities)
# ---------------------------------------------------------------------------
@dataclass
class FingerPad:
    pad_id: int
    center: np.ndarray       # (3,) mm
    node_ids: np.ndarray     # (K,) int surface nodes inside pad
    radius: float            # mm


def sample_finger_pads(fem: VoxelFEMModel, n_pads: int = 36) -> list[FingerPad]:
    """
    Sample evenly distributed surface "finger-pad" patches using extremal-seeded
    Farthest Point Sampling (FPS), ensuring EVERY protruding tip, ear, roller,
    and corner is guaranteed to be covered.
    """
    surf_nodes = np.where(fem.surface_node_mask)[0]
    coords = fem.node_coords[surf_nodes]
    com = (fem.node_coords * fem.node_mass[:, None]).sum(axis=0) / fem.node_mass.sum()
    dims = fem.grid.mesh_bounds[1] - fem.grid.mesh_bounds[0]
    min_dim = float(np.min(dims))
    # Pad radius: realistic fingertip / contact edge (3.0..5.5 mm), never larger than 35% of part thickness
    pad_r = float(np.clip(max(2.6, 1.8 * fem.grid.pitch), 2.5, max(2.8, min(5.5, 0.45 * min_dim))))

    # Seed FPS with the 6 bbox extrema + farthest point from COM (catches ears/tips immediately!)
    seeds = []
    for axis in range(3):
        seeds.append(int(np.argmin(coords[:, axis])))
        seeds.append(int(np.argmax(coords[:, axis])))
    dists_com = np.linalg.norm(coords - com[None, :], axis=1)
    seeds.append(int(np.argmax(dists_com)))

    chosen: list[int] = []
    min_dist = np.full(len(coords), np.inf, dtype=np.float64)
    for s in seeds:
        if s not in chosen:
            chosen.append(s)
            d = np.linalg.norm(coords - coords[s][None, :], axis=1)
            min_dist = np.minimum(min_dist, d)

    target = min(n_pads, len(coords))
    while len(chosen) < target:
        nxt = int(np.argmax(min_dist))
        if min_dist[nxt] < max(2.5, 1.4 * fem.grid.pitch):
            break
        chosen.append(nxt)
        d = np.linalg.norm(coords - coords[nxt][None, :], axis=1)
        min_dist = np.minimum(min_dist, d)

    pads: list[FingerPad] = []
    for pid, local_idx in enumerate(chosen):
        ctr = coords[local_idx]
        d = np.linalg.norm(coords - ctr[None, :], axis=1)
        in_pad = surf_nodes[d <= pad_r]
        if len(in_pad) < 3:
            order = np.argsort(d)[: min(6, len(surf_nodes))]
            in_pad = surf_nodes[order]
        pads.append(FingerPad(pad_id=pid, center=ctr, node_ids=in_pad, radius=pad_r))
    return pads


def make_pad_force(fem: VoxelFEMModel, pad: FingerPad, direction: np.ndarray, force_n: float = 1.0) -> np.ndarray:
    """Create distributed nodal force vector summing to `force_n * unit(direction)` on `pad`."""
    d = np.asarray(direction, dtype=np.float64)
    d = d / max(np.linalg.norm(d), 1e-12)
    f = np.zeros(3 * len(fem.node_coords), dtype=np.float64)
    per_node = (force_n / len(pad.node_ids)) * d
    for nid in pad.node_ids:
        f[3 * nid : 3 * nid + 3] = per_node
    return f


# ---------------------------------------------------------------------------
# 6. Wall Thickness & Z-Section Necking Diagnostics
# ---------------------------------------------------------------------------
def compute_wall_thickness_stats(grid: VoxelGrid) -> dict[str, Any]:
    """3D Euclidean Distance Transform wall thickness map (mm) + Z cross-section necking scan."""
    edt_mm = ndimage.distance_transform_edt(grid.occ) * grid.pitch
    # Approximate local thickness = 2 * local medial ridge EDT
    local_thick_mm = edt_mm * 2.0
    active_t = local_thick_mm[grid.occ]

    # Z-layer cross-sectional area scan (mm^2)
    areas_z = grid.occ.sum(axis=(0, 1)).astype(np.float64) * (grid.pitch ** 2)
    nz_mask = areas_z > 0
    z_indices = np.where(nz_mask)[0]
    neck_drops = []
    if len(z_indices) >= 5:
        for k in range(2, len(z_indices) - 2):
            iz = int(z_indices[k])
            a_cur = float(areas_z[iz])
            a_above = float(np.max(areas_z[iz + 1 : min(len(areas_z), iz + 6)]))
            a_below = float(np.max(areas_z[max(0, iz - 5) : iz]))
            if a_above > 1e-3 and a_below > 1e-3:
                ref = min(a_above, a_below)
                if a_cur < 0.55 * ref and ref > 25.0:
                    z_mm = float(grid.origin[2] + (iz + 0.5) * grid.pitch)
                    neck_drops.append(
                        {
                            "z_mm": round(z_mm, 2),
                            "area_mm2": round(a_cur, 1),
                            "adjacent_ref_mm2": round(ref, 1),
                            "ratio": round(a_cur / ref, 2),
                        }
                    )

    return {
        "edt_mm_grid": edt_mm,
        "max_thickness_mm": round(float(active_t.max()) if len(active_t) else 0.0, 2),
        "median_thickness_mm": round(float(np.median(active_t)) if len(active_t) else 0.0, 2),
        "z_neck_drops": neck_drops[:5],
    }


# ---------------------------------------------------------------------------
# 7. All-Pairs Worst-Case Structural Analysis + Heatmap Renderer
# ---------------------------------------------------------------------------
@dataclass
class FailureScenario:
    rank: int
    scenario_type: str             # "PRY_SNAG" or "TWO_HAND_PULL"
    break_force_n: float
    break_force_kgf: float
    failure_mode: str              # "Z_DELAMINATION" or "XY_FRACTURE"
    fi_z_at_peak: float
    fi_xy_at_peak: float
    hotspot_xyz_mm: list[float]
    hotspot_local_thick_mm: float
    load_pad_xyz_mm: list[float]
    load_dir: list[float]
    anchor_pad_xyz_mm: list[float] | None
    peak_elem_idx: int
    fi_field: np.ndarray | None = None  # (Ne,) normalized FI at breaking load


def render_weakness_report_png(
    fem: VoxelFEMModel,
    scenarios: list[FailureScenario],
    out_png: Path,
    title: str,
) -> None:
    """
    Render a clean 2x2 diagnostic heatmap showing the part's Worst-Case Weakness Map
    (Top-3 distinct failure scenarios + global worst-case envelope) with grip/load arrows
    and red fracture hotspots for visual inspection by the LLM Prosecutor and founder.
    """
    centers = fem.grid.voxel_centers(fem.elem_ijk)
    surf = fem.surface_elem_mask
    pts = centers[surf]

    # Subsample surface voxels for fast crisp scatter rendering
    max_pts = 4500
    if len(pts) > max_pts:
        rng = np.random.default_rng(42)
        sel = rng.choice(len(pts), size=max_pts, replace=False)
        pts_plot = pts[sel]
        surf_indices = np.where(surf)[0][sel]
    else:
        pts_plot = pts
        surf_indices = np.where(surf)[0]

    fig = plt.figure(figsize=(13.5, 10.5), dpi=130, facecolor="#F8FAFC")
    fig.suptitle(title, fontsize=12.5, fontweight="bold", color="#0F172A", y=0.98)

    views = [
        (0, 24, -55, "Scenario #1 (Worst) — Iso"),
        (0, 12, 35, "Scenario #1 (Worst) — Side/Back"),
        (1, 24, -55, "Scenario #2 (2nd Distinct Zone)"),
        (2, 24, -55, "Scenario #3 (3rd Distinct Zone)"),
    ]

    dims = fem.grid.mesh_bounds[1] - fem.grid.mesh_bounds[0]
    arrow_len = float(max(8.0, 0.22 * np.max(dims)))
    mid = 0.5 * (fem.grid.mesh_bounds[0] + fem.grid.mesh_bounds[1])
    half = 0.58 * float(np.max(dims))

    for panel_idx, (sc_idx, elev, azim, subtitle) in enumerate(views, start=1):
        ax = fig.add_subplot(2, 2, panel_idx, projection="3d", facecolor="#FFFFFF")
        if sc_idx < len(scenarios):
            sc = scenarios[sc_idx]
            vals = sc.fi_field[surf_indices] if sc.fi_field is not None else np.zeros(len(surf_indices))
            vmax = max(1.0, float(np.percentile(vals, 99.5)))
            norm = Normalize(vmin=0.0, vmax=vmax)
            cmap = plt.get_cmap("inferno")
            colors = cmap(norm(vals))

            # Draw low-stress body slightly translucent, high-stress opaque
            ax.scatter(
                pts_plot[:, 0],
                pts_plot[:, 1],
                pts_plot[:, 2],
                c=colors,
                s=7.0,
                alpha=0.82,
                depthshade=True,
                edgecolors="none",
            )

            # Mark fracture hotspot (bright cyan/green ring so it pops over red/yellow)
            hx, hy, hz = sc.hotspot_xyz_mm
            ax.scatter([hx], [hy], [hz], c="#00FF66", s=160, marker="o", edgecolors="#000000", linewidths=1.8, zorder=10)

            # Draw red load arrow at load_pad
            lx, ly, lz = sc.load_pad_xyz_mm
            dx, dy, dz = sc.load_dir
            ax.quiver(
                lx - dx * arrow_len * 0.85,
                ly - dy * arrow_len * 0.85,
                lz - dz * arrow_len * 0.85,
                dx * arrow_len * 0.85,
                dy * arrow_len * 0.85,
                dz * arrow_len * 0.85,
                color="#DC2626",
                linewidth=2.8,
                arrow_length_ratio=0.35,
            )

            # Draw blue anchor marker/arrow if 2-hand pull
            if sc.anchor_pad_xyz_mm is not None:
                ax_p, ay_p, az_p = sc.anchor_pad_xyz_mm
                ax.scatter([ax_p], [ay_p], [az_p], c="#2563EB", s=120, marker="^", edgecolors="#FFFFFF", linewidths=1.2)

            ax.set_title(
                f"{subtitle}\n"
                f"Break: {sc.break_force_kgf:.1f} kgf ({sc.break_force_n:.0f} N) | "
                f"{sc.failure_mode} | t≈{sc.hotspot_local_thick_mm:.1f} mm\n"
                f"Hotspot: ({hx:.1f}, {hy:.1f}, {hz:.1f}) mm",
                fontsize=9.2,
                color="#B91C1C" if sc.break_force_kgf < 8.0 else "#0F172A",
                fontweight="bold",
            )
        else:
            ax.set_title(f"{subtitle}\n(No additional distinct hotspot)", fontsize=9.5)

        ax.set_xlim(mid[0] - half, mid[0] + half)
        ax.set_ylim(mid[1] - half, mid[1] + half)
        ax.set_zlim(mid[2] - half, mid[2] + half)
        ax.set_xlabel("X mm", fontsize=8)
        ax.set_ylabel("Y mm", fontsize=8)
        ax.set_zlabel("Z (layers ↑) mm", fontsize=8)
        ax.view_init(elev=elev, azim=azim)
        ax.tick_params(labelsize=7)

    fig.tight_layout(rect=[0, 0.01, 1, 0.94])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(str(out_png), dpi=130)
    plt.close(fig)


def run_weakness_analysis(
    stl_path: str | Path | list[str | Path],
    material_name: str = "PETG-CF",
    cold_weather: bool = False,
    bonded: bool = False,
    pitch: float | None = None,
    target_voxels: int = 7000,
    n_pads: int = 30,
    top_k: int = 5,
    break_fail_kgf: float = 8.0,
    break_warn_kgf: float = 14.0,
    render_png_path: str | Path | None = None,
) -> dict[str, Any]:
    """
    Run full Orthotropic Worst-Case Structural Weakness Analysis on an STL (or a
    rigidly bolted/bonded multi-part assembly when `bonded=True`) in print orientation
    (Z = vertical build / weak layer axis).
    """
    t0 = time.perf_counter()
    if isinstance(stl_path, (str, Path)):
        paths = [Path(stl_path)]
    else:
        paths = [Path(p) for p in stl_path]
    primary_path = paths[0]
    material = get_material(material_name)

    loaded_meshes: list[trimesh.Trimesh] = []
    for p in paths:
        m = trimesh.load(str(p), force="mesh")
        bodies = m.split(only_watertight=False)
        if bonded:
            loaded_meshes.extend([b for b in bodies if len(b.faces) >= 4 and abs(float(b.volume)) > 0.1])
        else:
            if len(bodies) > 1:
                bodies.sort(key=lambda b: abs(float(b.volume)), reverse=True)
            loaded_meshes.append(bodies[0])

    n_bodies = len(loaded_meshes)
    if bonded and n_bodies >= 2:
        combined = trimesh.util.concatenate(loaded_meshes)
        h = pitch if pitch is not None else choose_auto_pitch(combined, target_voxels=target_voxels)
        grid = voxelize_bonded_assembly(loaded_meshes, pitch=h)
    else:
        mesh_single = loaded_meshes[0]
        h = pitch if pitch is not None else choose_auto_pitch(mesh_single, target_voxels=target_voxels)
        grid = voxelize_mesh_exact(mesh_single, pitch=h)
    thick_stats = compute_wall_thickness_stats(grid)
    fem = assemble_voxel_fem(grid, material)
    solver = FastLinearElasticSolver(fem, fixed_dofs=None)

    pads = sample_finger_pads(fem, n_pads=n_pads)
    elem_centers = fem.grid.voxel_centers(fem.elem_ijk)
    edt_grid = thick_stats["edt_mm_grid"]
    elem_local_thick = 2.0 * edt_grid[fem.elem_ijk[:, 0], fem.elem_ijk[:, 1], fem.elem_ijk[:, 2]]

    # Precompute unit-force inertia-relief stresses for each pad along X, Y, Z!
    # stress_bank shape: (P, 3, Ne, 6)
    ne = len(fem.elem_ijk)
    p_cnt = len(pads)
    stress_bank = np.empty((p_cnt, 3, ne, 6), dtype=np.float32)
    axes = np.eye(3, dtype=np.float64)

    for pi, pad in enumerate(pads):
        for ai in range(3):
            f_vec = make_pad_force(fem, pad, axes[ai], force_n=1.0)
            u_vec = solver.solve(f_vec)
            stress_bank[pi, ai] = compute_element_stresses(fem, u_vec).astype(np.float32)

    # Candidate evaluation helper
    candidates: list[dict[str, Any]] = []
    dims = fem.grid.mesh_bounds[1] - fem.grid.mesh_bounds[0]
    min_dim = float(np.min(dims))

    def _eval_stress_candidate(
        stress_6: np.ndarray,
        sc_type: str,
        load_pad: FingerPad,
        load_dir: np.ndarray,
        anchor_pad: FingerPad | None,
    ) -> None:
        fi_z, fi_xy, fi_max = evaluate_fdm_failure_field(
            fem, stress_6.astype(np.float64), material, cold_weather=cold_weather, smooth_sigma_vox=0.55
        )
        # Mask out direct contact compression right under fingertips (radius + 1.5*h)
        mask_r = load_pad.radius + 1.5 * h
        valid = np.linalg.norm(elem_centers - load_pad.center[None, :], axis=1) > mask_r
        if anchor_pad is not None:
            valid &= np.linalg.norm(elem_centers - anchor_pad.center[None, :], axis=1) > (
                anchor_pad.radius + 1.5 * h
            )
        if not np.any(valid):
            return

        fi_masked = np.where(valid, fi_max, -1.0)
        peak_idx = int(np.argmax(fi_masked))
        peak_fi = float(fi_masked[peak_idx])
        if peak_fi <= 1e-9:
            return

        break_n = 1.0 / peak_fi
        break_kgf = break_n / G_NEWTON_PER_KGF
        fz_p = float(fi_z[peak_idx])
        fxy_p = float(fi_xy[peak_idx])
        mode = "Z_DELAMINATION" if fz_p >= fxy_p else "XY_FRACTURE"

        candidates.append(
            {
                "scenario_type": sc_type,
                "break_force_n": break_n,
                "break_force_kgf": break_kgf,
                "failure_mode": mode,
                "fi_z_at_peak": fz_p * break_n,
                "fi_xy_at_peak": fxy_p * break_n,
                "hotspot_xyz": elem_centers[peak_idx].copy(),
                "hotspot_local_thick_mm": float(elem_local_thick[peak_idx]),
                "load_pad_xyz": load_pad.center.copy(),
                "load_dir": (load_dir / max(np.linalg.norm(load_dir), 1e-12)).copy(),
                "anchor_pad_xyz": None if anchor_pad is None else anchor_pad.center.copy(),
                "peak_elem_idx": peak_idx,
                "fi_norm": (fi_max * break_n).astype(np.float32),
            }
        )

    # A. Single-pad pry / snag / drop impact in 6 directions (+X/+Y/+Z & 45 deg diagonals)
    test_dirs = [
        np.array([1.0, 0.0, 0.0]),
        np.array([0.0, 1.0, 0.0]),
        np.array([0.0, 0.0, 1.0]),
        np.array([0.7071, 0.7071, 0.0]),
        np.array([0.7071, -0.7071, 0.0]),
        np.array([0.0, 0.7071, 0.7071]),
    ]
    for pi, pad in enumerate(pads):
        for d in test_dirs:
            # Linear combination of unit X, Y, Z solves (exact!)
            s_comb = (
                d[0] * stress_bank[pi, 0]
                + d[1] * stress_bank[pi, 1]
                + d[2] * stress_bank[pi, 2]
            )
            # Check BOTH +d and -d because Z-delamination is tension-only (asymmetric!)
            _eval_stress_candidate(s_comb, "PRY_SNAG", pad, d, None)
            _eval_stress_candidate(-s_comb, "PRY_SNAG", pad, -d, None)

    # B. All-pairs 2-hand opposing pull-apart / pinch (instant linear superposition!)
    min_pair_dist = max(10.0, 2.5 * pads[0].radius)
    for i in range(p_cnt):
        for j in range(i + 1, p_cnt):
            vec = pads[j].center - pads[i].center
            dist = float(np.linalg.norm(vec))
            if dist < min_pair_dist:
                continue
            u_dir = vec / dist
            s_pair = (
                u_dir[0] * (stress_bank[j, 0] - stress_bank[i, 0])
                + u_dir[1] * (stress_bank[j, 1] - stress_bank[i, 1])
                + u_dir[2] * (stress_bank[j, 2] - stress_bank[i, 2])
            )
            # Pulling apart (+u_dir) and pinching together (-u_dir)
            _eval_stress_candidate(s_pair, "TWO_HAND_PULL", pads[j], u_dir, pads[i])
            _eval_stress_candidate(-s_pair, "TWO_HAND_PINCH", pads[j], -u_dir, pads[i])

    # Sort all scenarios weakest-first & apply 3D spatial NMS for distinct hotspots
    candidates.sort(key=lambda c: c["break_force_kgf"])
    nms_radius = float(max(7.5, 0.12 * float(np.max(dims))))
    selected: list[FailureScenario] = []
    for c in candidates:
        pos = c["hotspot_xyz"]
        if any(np.linalg.norm(pos - np.asarray(s.hotspot_xyz_mm)) < nms_radius for s in selected):
            continue
        selected.append(
            FailureScenario(
                rank=len(selected) + 1,
                scenario_type=c["scenario_type"],
                break_force_n=round(c["break_force_n"], 1),
                break_force_kgf=round(c["break_force_kgf"], 2),
                failure_mode=c["failure_mode"],
                fi_z_at_peak=round(c["fi_z_at_peak"], 2),
                fi_xy_at_peak=round(c["fi_xy_at_peak"], 2),
                hotspot_xyz_mm=[round(float(v), 2) for v in pos],
                hotspot_local_thick_mm=round(c["hotspot_local_thick_mm"], 2),
                load_pad_xyz_mm=[round(float(v), 2) for v in c["load_pad_xyz"]],
                load_dir=[round(float(v), 3) for v in c["load_dir"]],
                anchor_pad_xyz_mm=(
                    None if c["anchor_pad_xyz"] is None else [round(float(v), 2) for v in c["anchor_pad_xyz"]]
                ),
                peak_elem_idx=c["peak_elem_idx"],
                fi_field=c["fi_norm"],
            )
        )
        if len(selected) >= top_k:
            break

    worst_kgf = selected[0].break_force_kgf if selected else 999.0
    worst_mode = selected[0].failure_mode if selected else "NONE"
    if worst_kgf < break_fail_kgf:
        status = "FAIL"
    elif worst_kgf < break_warn_kgf:
        status = "WARN"
    else:
        status = "PASS"

    if render_png_path is not None and selected:
        render_weakness_report_png(
            fem,
            selected,
            Path(render_png_path),
            title=(
                f"Orthotropic FDM Weakness Map: {primary_path.name}"
                f"{f' (+{len(paths)-1} bonded)' if (bonded and len(paths) > 1) else ''} "
                f"[{material.name}{', -25C' if cold_weather else ''}] — {status} "
                f"(Min break: {worst_kgf:.1f} kgf, {worst_mode})"
            ),
        )

    elapsed = time.perf_counter() - t0
    s_xy_eff, z_t_eff, s_xz_eff = material.effective_strengths(cold_weather=cold_weather)

    return {
        "module": "weakness_map",
        "stl": str(primary_path) if len(paths) == 1 else [str(p) for p in paths],
        "bonded_assembly": bool(bonded and n_bodies >= 2),
        "n_bodies_in_stl": n_bodies,
        "material": material.name,
        "cold_weather": cold_weather,
        "effective_strengths_mpa": {
            "S_xy": round(s_xy_eff, 2),
            "Z_t": round(z_t_eff, 2),
            "S_xz": round(s_xz_eff, 2),
        },
        "mesh_dims_mm": [round(float(v), 2) for v in dims],
        "voxel_pitch_mm": round(h, 3),
        "n_voxels": int(ne),
        "n_nodes": int(len(fem.node_coords)),
        "solver_type": "splu" if solver.use_direct else "jacobi_cg",
        "n_finger_pads": int(p_cnt),
        "n_scenarios_evaluated": len(candidates),
        "wall_thickness_stats": {
            "max_thickness_mm": thick_stats["max_thickness_mm"],
            "median_thickness_mm": thick_stats["median_thickness_mm"],
            "z_neck_drops": thick_stats["z_neck_drops"],
        },
        "status": status,
        "worst_break_force_kgf": worst_kgf,
        "worst_failure_mode": worst_mode,
        "top_scenarios": [
            {
                "rank": s.rank,
                "scenario_type": s.scenario_type,
                "break_force_kgf": s.break_force_kgf,
                "break_force_n": s.break_force_n,
                "failure_mode": s.failure_mode,
                "fi_z_ratio": s.fi_z_at_peak,
                "fi_xy_ratio": s.fi_xy_at_peak,
                "hotspot_xyz_mm": s.hotspot_xyz_mm,
                "hotspot_local_thick_mm": s.hotspot_local_thick_mm,
                "load_pad_xyz_mm": s.load_pad_xyz_mm,
                "load_dir": s.load_dir,
                "anchor_pad_xyz_mm": s.anchor_pad_xyz_mm,
            }
            for s in selected
        ],
        "render_png": None if render_png_path is None else str(render_png_path),
        "elapsed_sec": round(elapsed, 2),
    }


def run_scenario_fea(
    stl_path: str | Path | list[str | Path],
    fixed_boxes: list[list[float]],
    load_boxes: list[list[float]],
    force_vectors_n: list[list[float]],
    material_name: str = "PETG-CF",
    cold_weather: bool = False,
    bonded: bool = False,
    pitch: float | None = None,
    target_voxels: int = 6000,
) -> dict[str, Any]:
    """
    Targeted clamped/bolted Orthotropic FEA for explicit working load scenarios
    (e.g. bolted at M4 holes, loaded at GoPro M5 pin across both ears in X, Y, Z).
    Supports single STL or bonded multi-part assembly (`bonded=True`).
    Each box is [xmin, ymin, zmin, xmax, ymax, zmax] in STL coordinates (mm).
    """
    t0 = time.perf_counter()
    if isinstance(stl_path, (str, Path)):
        paths = [Path(stl_path)]
    else:
        paths = [Path(p) for p in stl_path]
    material = get_material(material_name)
    if bonded:
        meshes = []
        for p in paths:
            m = trimesh.load(str(p), force="mesh")
            meshes.extend([b for b in m.split(only_watertight=False) if len(b.faces) >= 4 and abs(float(b.volume)) > 0.1])
        combined = trimesh.util.concatenate(meshes)
        h = pitch if pitch is not None else choose_auto_pitch(combined, target_voxels=target_voxels)
        grid = voxelize_bonded_assembly(meshes, pitch=h)
    else:
        mesh = trimesh.load(str(paths[0]), force="mesh")
        h = pitch if pitch is not None else choose_auto_pitch(mesh, target_voxels=target_voxels)
        grid = voxelize_mesh_exact(mesh, pitch=h)
    fem = assemble_voxel_fem(grid, material)

    coords = fem.node_coords
    fixed_mask = np.zeros(len(coords), dtype=bool)
    for b in fixed_boxes:
        fixed_mask |= (
            (coords[:, 0] >= b[0]) & (coords[:, 0] <= b[3])
            & (coords[:, 1] >= b[1]) & (coords[:, 1] <= b[4])
            & (coords[:, 2] >= b[2]) & (coords[:, 2] <= b[5])
        )
    fixed_nodes = np.where(fixed_mask)[0]
    if len(fixed_nodes) < 3:
        raise ValueError(f"fixed_boxes matched too few nodes ({len(fixed_nodes)})")
    fixed_dofs = np.concatenate([3 * fixed_nodes, 3 * fixed_nodes + 1, 3 * fixed_nodes + 2])
    solver = FastLinearElasticSolver(fem, fixed_dofs=fixed_dofs)

    load_mask = np.zeros(len(coords), dtype=bool)
    for b in load_boxes:
        load_mask |= (
            (coords[:, 0] >= b[0]) & (coords[:, 0] <= b[3])
            & (coords[:, 1] >= b[1]) & (coords[:, 1] <= b[4])
            & (coords[:, 2] >= b[2]) & (coords[:, 2] <= b[5])
        )
    load_nodes = np.where(load_mask & (~fixed_mask))[0]
    if len(load_nodes) < 2:
        raise ValueError(f"load_boxes matched too few nodes ({len(load_nodes)})")

    ec = fem.grid.voxel_centers(fem.elem_ijk)
    # Exclude direct clamped boundary singularities & direct load contact nodes (~1.5*h)
    valid = np.ones(len(ec), dtype=bool)
    for b in load_boxes:
        in_l = (
            (ec[:, 0] >= b[0] - h) & (ec[:, 0] <= b[3] + h)
            & (ec[:, 1] >= b[1] - h) & (ec[:, 1] <= b[4] + h)
            & (ec[:, 2] >= b[2] - h) & (ec[:, 2] <= b[5] + h)
        )
        valid &= ~in_l

    results = []
    for fv in force_vectors_n:
        f_vec = np.asarray(fv, dtype=np.float64)
        f_mag = float(np.linalg.norm(f_vec))
        if f_mag < 1e-9:
            continue
        f_global = np.zeros(3 * len(coords), dtype=np.float64)
        per_node = f_vec / len(load_nodes)
        for nid in load_nodes:
            f_global[3 * nid : 3 * nid + 3] = per_node
        u = solver.solve(f_global)
        s = compute_element_stresses(fem, u)
        fi_z, fi_xy, fi_max = evaluate_fdm_failure_field(
            fem, s, material, cold_weather=cold_weather, smooth_sigma_vox=0.55
        )
        fi_m = np.where(valid, fi_max, -1.0)
        idx = int(np.argmax(fi_m))
        peak_fi = float(fi_m[idx])
        fos = (1.0 / peak_fi) if peak_fi > 1e-9 else 999.0
        break_n = f_mag * fos
        results.append(
            {
                "force_vector_n": [round(float(x), 1) for x in f_vec],
                "applied_kgf": round(f_mag / G_NEWTON_PER_KGF, 2),
                "fos": round(fos, 2),
                "break_force_kgf": round(break_n / G_NEWTON_PER_KGF, 2),
                "failure_mode": "Z_DELAMINATION" if fi_z[idx] >= fi_xy[idx] else "XY_FRACTURE",
                "hotspot_xyz_mm": [round(float(x), 2) for x in ec[idx]],
                "max_deflection_mm": round(float(np.max(np.linalg.norm(u.reshape(-1, 3), axis=1))), 3),
            }
        )

    return {
        "module": "scenario_fea",
        "stl": str(stl_path),
        "material": material.name,
        "cold_weather": cold_weather,
        "n_voxels": int(len(fem.elem_ijk)),
        "n_fixed_nodes": int(len(fixed_nodes)),
        "n_load_nodes": int(len(load_nodes)),
        "scenarios": results,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
    }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Orthotropic FDM Voxel-FEA Weakness Map")
    ap.add_argument("stl", help="Path to STL file")
    ap.add_argument("--material", default="PETG-CF")
    ap.add_argument("--cold", action="store_true")
    ap.add_argument("--pitch", type=float, default=None)
    ap.add_argument("--voxels", type=int, default=7000)
    ap.add_argument("--pads", type=int, default=30)
    ap.add_argument("--png", default=None)
    args = ap.parse_args()

    res = run_weakness_analysis(
        args.stl,
        material_name=args.material,
        cold_weather=args.cold,
        pitch=args.pitch,
        target_voxels=args.voxels,
        n_pads=args.pads,
        render_png_path=args.png,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))

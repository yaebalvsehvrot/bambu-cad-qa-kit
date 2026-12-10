#!/usr/bin/env python3
"""
Universal Headless Blender 5.x Cycles Studio & Exploded-View Renderer for 3D-Printed STL Parts.

Produces clean industrial-design studio renders (Shadow Catcher + zero-seam warm paper radial gradient,
calibrated 3D-print shaders under AgX, auto-scaled 4-point sculptural lighting, auto-framed camera,
exploded-view assembly separation, and automatic 2x2 studio contact sheet) in ONE command with ZERO
external Python packages (uses only Blender's bundled Python + NumPy + stdlib).

Usage (single STL -> 3 studio views + contact sheet):
  /Applications/Blender.app/Contents/MacOS/Blender --factory-startup --background \
    --python scripts/blender_stl_studio.py -- \
    --stl models/my_part/part.stl --material petg_cf --out models/my_part/renders

Usage (multi-part assembly + exploded view from JSON manifest):
  /Applications/Blender.app/Contents/MacOS/Blender --factory-startup --background \
    --python scripts/blender_stl_studio.py -- \
    --manifest models/my_part/render_manifest.json

Usage (quick multi-STL exploded view from CLI without manifest):
  /Applications/Blender.app/Contents/MacOS/Blender --factory-startup --background \
    --python scripts/blender_stl_studio.py -- \
    --stl part_a.stl:petg_cf --stl part_b.stl:tpu_orange --auto-explode --out renders
"""
from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys
import zlib
from pathlib import Path

import bpy
import numpy as np
from mathutils import Euler, Vector


# ===========================================================================
# 1. Pure-Python PNG Writer & Seamless Studio Backdrop Compositor (No PIL!)
# ===========================================================================
def write_png_rgb(path: Path, rgb: np.ndarray) -> None:
    """Write an (H, W, 3) uint8 RGB NumPy array to PNG using stdlib zlib+struct."""
    h, w, ch = rgb.shape
    assert ch == 3 and rgb.dtype == np.uint8
    raw = b"".join(b"\x00" + rgb[y].tobytes() for y in range(h))

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, level=6))
        + chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def load_rgba_srgb_via_blender(path: Path) -> np.ndarray:
    """Load an 8-bit sRGB RGBA PNG rendered by Blender as top-down (H, W, 4) float32 in [0, 1]."""
    img = bpy.data.images.load(str(path), check_existing=False)
    try:
        # Non-Color returns exact raw encoded sRGB channel floats (u8 / 255.0) without re-linearizing.
        img.colorspace_settings.name = "Non-Color"
        w, h = img.size[0], img.size[1]
        buf = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(buf)
        arr = buf.reshape((h, w, 4))[::-1, :, :].copy()  # flip bottom-up -> top-down
        return arr
    finally:
        bpy.data.images.remove(img)


BACKDROP_PRESETS = {
    # Bright warm architectural studio paper (#FAF9F5 center -> #E8E5DD corners, zero horizon seam)
    "paper": ((250.0, 249.0, 245.0), (232.0, 229.0, 221.0), (244, 242, 236), (218, 215, 208)),
    # Clean neutral white studio
    "white": ((255.0, 255.0, 255.0), (236.0, 236.0, 238.0), (246, 246, 248), (220, 220, 224)),
    # Dark graphite studio (great for bright/white/orange prints)
    "dark": ((32.0, 35.0, 41.0), (15.0, 17.0, 21.0), (20, 22, 26), (48, 52, 60)),
}


def make_studio_backdrop(w: int, h: int, style: str = "paper") -> np.ndarray:
    c_center, c_edge, _, _ = BACKDROP_PRESETS.get(style, BACKDROP_PRESETS["paper"])
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    nx = (xx / max(1, w - 1) - 0.50) * 1.45
    ny = (yy / max(1, h - 1) - 0.44) * 1.35
    r = np.clip(np.sqrt(nx * nx + ny * ny), 0.0, 1.0)
    t = (r * r)[:, :, None]
    cc = np.array(c_center, dtype=np.float32)[None, None, :] / 255.0
    ce = np.array(c_edge, dtype=np.float32)[None, None, :] / 255.0
    return cc * (1.0 - t) + ce * t


def composite_rgba_onto_backdrop(rgba_path: Path, out_path: Path, style: str = "paper") -> np.ndarray:
    """Alpha-composite a Shadow-Catcher RGBA PNG onto a seamless radial studio gradient."""
    fg = load_rgba_srgb_via_blender(rgba_path)
    h, w, _ = fg.shape
    bg = make_studio_backdrop(w, h, style=style)
    alpha = np.clip(fg[:, :, 3:4], 0.0, 1.0)
    # Blender PNG output is straight alpha; blend cleanly in sRGB space matching PIL.Image.alpha_composite.
    comp = fg[:, :, :3] * alpha + bg * (1.0 - alpha)
    rgb_u8 = np.clip(np.rint(comp * 255.0), 0, 255).astype(np.uint8)
    write_png_rgb(out_path, rgb_u8)
    return rgb_u8


def resize_rgb_box(img: np.ndarray, new_w: int, new_h: int) -> np.ndarray:
    """Clean bilinear downscale in pure NumPy (no Pillow needed)."""
    h, w, _ = img.shape
    if h == new_h and w == new_w:
        return img
    ys = (np.arange(new_h, dtype=np.float32) + 0.5) * (h / new_h) - 0.5
    xs = (np.arange(new_w, dtype=np.float32) + 0.5) * (w / new_w) - 0.5
    y0 = np.clip(np.floor(ys).astype(np.int32), 0, h - 1)
    x0 = np.clip(np.floor(xs).astype(np.int32), 0, w - 1)
    y1 = np.clip(y0 + 1, 0, h - 1)
    x1 = np.clip(x0 + 1, 0, w - 1)
    wy = (ys - y0)[:, None, None]
    wx = (xs - x0)[None, :, None]
    f = img.astype(np.float32)
    top = f[y0][:, x0] * (1.0 - wx) + f[y0][:, x1] * wx
    bot = f[y1][:, x0] * (1.0 - wx) + f[y1][:, x1] * wx
    out = top * (1.0 - wy) + bot * wy
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def save_contact_sheet(images: list[np.ndarray], out_path: Path, style: str = "paper") -> None:
    """Stitch 2..4 studio views into a crisp grid contact sheet with hairline borders."""
    if len(images) < 2:
        return
    _, _, sheet_bg, border_rgb = BACKDROP_PRESETS.get(style, BACKDROP_PRESETS["paper"])
    n = len(images)
    cols = 2 if n >= 2 else 1
    rows = math.ceil(n / cols)
    h0, w0, _ = images[0].shape
    cell_w = min(w0, 1000)
    cell_h = int(round(cell_w * (h0 / w0)))
    gap = 24
    pad = 36

    sheet_w = pad * 2 + cols * cell_w + (cols - 1) * gap
    sheet_h = pad * 2 + rows * cell_h + (rows - 1) * gap
    sheet = np.empty((sheet_h, sheet_w, 3), dtype=np.uint8)
    sheet[:, :] = sheet_bg

    for idx, im in enumerate(images):
        r, c = divmod(idx, cols)
        y0 = pad + r * (cell_h + gap)
        x0 = pad + c * (cell_w + gap)
        tile = resize_rgb_box(im, cell_w, cell_h)
        sheet[y0 : y0 + cell_h, x0 : x0 + cell_w] = tile
        # 2px subtle architectural hairline frame
        sheet[y0 : y0 + 2, x0 : x0 + cell_w] = border_rgb
        sheet[y0 + cell_h - 2 : y0 + cell_h, x0 : x0 + cell_w] = border_rgb
        sheet[y0 : y0 + cell_h, x0 : x0 + 2] = border_rgb
        sheet[y0 : y0 + cell_h, x0 + cell_w - 2 : x0 + cell_w] = border_rgb

    write_png_rgb(out_path, sheet)


# ===========================================================================
# 2. Cycles CPU + OpenImageDenoise + AgX Engine & Physical Shadow Catcher
# ===========================================================================
def reset_studio_scene(samples: int = 64, res_x: int = 1600, res_y: int = 1200, exposure: float = -0.22):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = samples
    scene.cycles.max_bounces = 6
    scene.cycles.diffuse_bounces = 3
    scene.cycles.glossy_bounces = 3
    scene.cycles.transmission_bounces = 4
    scene.cycles.transparent_max_bounces = 6
    scene.cycles.use_adaptive_sampling = True
    scene.cycles.adaptive_threshold = 0.015
    scene.cycles.use_denoising = True
    scene.cycles.denoiser = "OPENIMAGEDENOISE"
    scene.cycles.denoising_input_passes = "RGB_ALBEDO_NORMAL"

    scene.render.resolution_x = res_x
    scene.render.resolution_y = res_y
    scene.render.resolution_percentage = 100
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA"

    scene.view_settings.view_transform = "AgX"
    for look_name in ("AgX - Punchy", "AgX - High Contrast", "None"):
        try:
            scene.view_settings.look = look_name
            break
        except Exception:
            continue
    scene.view_settings.exposure = exposure

    # Low cool-neutral ambient keeps matte dark carbon genuinely sculptural (never milky grey!)
    world = bpy.data.worlds.new("StudioWorld")
    scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    nt.nodes.clear()
    out_w = nt.nodes.new("ShaderNodeOutputWorld")
    bg = nt.nodes.new("ShaderNodeBackground")
    bg.inputs["Color"].default_value = (0.86, 0.85, 0.83, 1.0)
    bg.inputs["Strength"].default_value = 0.16
    nt.links.new(bg.outputs["Background"], out_w.inputs["Surface"])
    return scene


def add_shadow_floor(scene, size: float = 4000.0):
    bpy.ops.mesh.primitive_plane_add(size=size, location=(0.0, 0.0, 0.0))
    fl = bpy.context.active_object
    fl.name = "StudioShadowFloor"
    fl.is_shadow_catcher = True
    return fl


# ===========================================================================
# 3. Physically Calibrated 3D-Print Filament & Hardware Shaders (AgX-tuned)
# ===========================================================================
def hex_to_linear_rgb(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.strip().lstrip("#")
    if len(h) != 6:
        raise ValueError(f"Expected #RRGGBB color, got: {hex_color!r}")
    srgb = tuple(int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))

    def _s2l(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return (_s2l(srgb[0]), _s2l(srgb[1]), _s2l(srgb[2]))


def build_material(preset: str, color_hex: str | None = None, name_suffix: str = "") -> bpy.types.Material:
    """Create a physically calibrated Cycles Principled BSDF shader for 3D-printed & metal parts."""
    key = (preset or "petg_cf").strip().lower()
    mat_name = f"Mat_{key}_{color_hex or 'def'}{name_suffix}"
    if mat_name in bpy.data.materials:
        return bpy.data.materials[mat_name]

    mat = bpy.data.materials.new(mat_name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    def add_noise_bump(scale: float, detail: float, strength: float, distance: float, rough_ramp=None, aniso_scale=None):
        tc = nt.nodes.new("ShaderNodeTexCoord")
        vec_out = tc.outputs["Object"]
        if aniso_scale is not None:
            mp = nt.nodes.new("ShaderNodeMapping")
            mp.inputs["Scale"].default_value = aniso_scale
            nt.links.new(vec_out, mp.inputs["Vector"])
            vec_out = mp.outputs["Vector"]
        ns = nt.nodes.new("ShaderNodeTexNoise")
        ns.inputs["Scale"].default_value = scale
        ns.inputs["Detail"].default_value = detail
        ns.inputs["Roughness"].default_value = 0.68
        nt.links.new(vec_out, ns.inputs["Vector"])
        if rough_ramp is not None:
            rmp = nt.nodes.new("ShaderNodeValToRGB")
            rmp.color_ramp.elements[0].position = 0.22
            rmp.color_ramp.elements[0].color = (rough_ramp[0], rough_ramp[0], rough_ramp[0], 1.0)
            rmp.color_ramp.elements[1].position = 0.80
            rmp.color_ramp.elements[1].color = (rough_ramp[1], rough_ramp[1], rough_ramp[1], 1.0)
            nt.links.new(ns.outputs["Fac"], rmp.inputs["Fac"])
            nt.links.new(rmp.outputs["Color"], bsdf.inputs["Roughness"])
        bp = nt.nodes.new("ShaderNodeBump")
        bp.inputs["Strength"].default_value = strength
        bp.inputs["Distance"].default_value = distance
        nt.links.new(ns.outputs["Fac"], bp.inputs["Height"])
        nt.links.new(bp.outputs["Normal"], bsdf.inputs["Normal"])

    lin_override = hex_to_linear_rgb(color_hex) if color_hex else None

    if key in ("petg_cf", "carbon", "cf"):
        # Deep-matte carbon graphite with micro-fiber roughness variation & subtle texture
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.011, 0.012, 0.014)), 1.0)
        bsdf.inputs["IOR"].default_value = 1.49
        bsdf.inputs["Specular IOR Level"].default_value = 0.38
        bsdf.inputs["Coat Weight"].default_value = 0.05
        bsdf.inputs["Coat Roughness"].default_value = 0.30
        add_noise_bump(scale=4.6, detail=9.0, strength=0.075, distance=0.08, rough_ramp=(0.42, 0.59))

    elif key in ("tpu_orange", "tpu"):
        # Vivid safety-orange (or custom color) TPU 95A — calibrated so AgX never washes orange into peach
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.76, 0.075, 0.001)), 1.0)
        bsdf.inputs["Roughness"].default_value = 0.35
        bsdf.inputs["IOR"].default_value = 1.48
        bsdf.inputs["Specular IOR Level"].default_value = 0.44
        bsdf.inputs["Coat Weight"].default_value = 0.12
        bsdf.inputs["Coat Roughness"].default_value = 0.24
        add_noise_bump(scale=3.2, detail=6.0, strength=0.036, distance=0.06)

    elif key in ("tpu_black", "rubber", "rubber_black"):
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.009, 0.010, 0.012)), 1.0)
        bsdf.inputs["Roughness"].default_value = 0.65
        bsdf.inputs["Specular IOR Level"].default_value = 0.30
        add_noise_bump(scale=5.0, detail=6.0, strength=0.045, distance=0.05)

    elif key in ("petg", "petg_black", "petg_satin"):
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.014, 0.015, 0.018)), 1.0)
        bsdf.inputs["Roughness"].default_value = 0.26
        bsdf.inputs["IOR"].default_value = 1.52
        bsdf.inputs["Specular IOR Level"].default_value = 0.48
        bsdf.inputs["Coat Weight"].default_value = 0.22
        bsdf.inputs["Coat Roughness"].default_value = 0.18
        add_noise_bump(scale=4.0, detail=5.0, strength=0.02, distance=0.04)

    elif key in ("petg_white", "pla_white"):
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.82, 0.81, 0.79)), 1.0)
        bsdf.inputs["Roughness"].default_value = 0.34
        bsdf.inputs["Specular IOR Level"].default_value = 0.42
        add_noise_bump(scale=3.5, detail=5.0, strength=0.02, distance=0.04)

    elif key in ("pla", "pla_matte", "pla_grey"):
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.28, 0.30, 0.33)), 1.0)
        bsdf.inputs["Roughness"].default_value = 0.46
        bsdf.inputs["Specular IOR Level"].default_value = 0.36
        add_noise_bump(scale=4.2, detail=6.0, strength=0.028, distance=0.05)

    elif key in ("pla_silk", "silk"):
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.55, 0.42, 0.14)), 1.0)
        bsdf.inputs["Metallic"].default_value = 0.55
        bsdf.inputs["Roughness"].default_value = 0.22
        bsdf.inputs["Coat Weight"].default_value = 0.25
        bsdf.inputs["Coat Roughness"].default_value = 0.14

    elif key in ("stainless", "steel", "metal"):
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.84, 0.86, 0.89)), 1.0)
        bsdf.inputs["Metallic"].default_value = 1.0
        bsdf.inputs["Roughness"].default_value = 0.18
        add_noise_bump(scale=4.0, detail=6.0, strength=0.03, distance=0.04, aniso_scale=(0.4, 8.0, 0.4))

    elif key == "brass":
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.78, 0.56, 0.18)), 1.0)
        bsdf.inputs["Metallic"].default_value = 1.0
        bsdf.inputs["Roughness"].default_value = 0.22
        add_noise_bump(scale=4.0, detail=5.0, strength=0.025, distance=0.04, aniso_scale=(0.4, 8.0, 0.4))

    elif key == "anodized_dark":
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.04, 0.042, 0.048)), 1.0)
        bsdf.inputs["Metallic"].default_value = 0.88
        bsdf.inputs["Roughness"].default_value = 0.30

    elif key == "nylon_blue":
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.02, 0.13, 0.65)), 1.0)
        bsdf.inputs["Roughness"].default_value = 0.36

    else:
        bsdf.inputs["Base Color"].default_value = (*(lin_override or (0.35, 0.36, 0.38)), 1.0)
        bsdf.inputs["Roughness"].default_value = 0.42

    return mat


# ===========================================================================
# 4. STL Import, Grounding, Auto-Explode, Auto-Scaled Lights & Auto-Framing
# ===========================================================================
def import_stl(
    stl_path: Path,
    mat: bpy.types.Material,
    parent: bpy.types.Object,
    offset=(0.0, 0.0, 0.0),
    rot_deg=(0.0, 0.0, 0.0),
    smooth_deg: float = 34.0,
    name: str | None = None,
) -> bpy.types.Object:
    if not stl_path.is_file():
        raise FileNotFoundError(f"STL not found: {stl_path}")
    bpy.ops.wm.stl_import(filepath=str(stl_path))
    obj = bpy.context.active_object
    obj.name = name or stl_path.stem
    obj.data.materials.clear()
    obj.data.materials.append(mat)
    if smooth_deg > 0:
        try:
            bpy.ops.object.shade_auto_smooth(angle=math.radians(smooth_deg))
        except Exception:
            bpy.ops.object.shade_smooth()
    obj.parent = parent
    obj.location = tuple(float(v) for v in offset)
    obj.rotation_euler = Euler(tuple(math.radians(float(a)) for a in rot_deg), "XYZ")
    return obj


def world_bounds(objs: list[bpy.types.Object]) -> tuple[Vector, Vector]:
    bpy.context.view_layer.update()
    xs, ys, zs = [], [], []
    for o in objs:
        mw = o.matrix_world
        for corner in o.bound_box:
            w = mw @ Vector(corner)
            xs.append(w.x)
            ys.append(w.y)
            zs.append(w.z)
    return Vector((min(xs), min(ys), min(zs))), Vector((max(xs), max(ys), max(zs)))


def ground_and_center_xy(objs: list[bpy.types.Object], root: bpy.types.Object) -> tuple[Vector, Vector]:
    """Shift root so lowest world vertex sits cleanly on Z=0 and assembly is centered around X=0, Y=0."""
    bpy.context.view_layer.update()
    v_min_z = 1e12
    for o in objs:
        if o.type != "MESH":
            continue
        mw = o.matrix_world
        for v in o.data.vertices:
            wz = (mw @ v.co).z
            if wz < v_min_z:
                v_min_z = wz
    if v_min_z < 1e11:
        root.location.z -= v_min_z

    bb_min, bb_max = world_bounds(objs)
    ctr = 0.5 * (bb_min + bb_max)
    root.location.x -= ctr.x
    root.location.y -= ctr.y
    return world_bounds(objs)


def add_explode_guide_line(scene, p_start: Vector, p_end: Vector, radius: float, mat: bpy.types.Material, name: str):
    """Add a subtle thin hairline guide cylinder between assembled and exploded centroids."""
    diff = p_end - p_start
    length = diff.length
    if length < 2.0:
        return None
    mid = 0.5 * (p_start + p_end)
    bpy.ops.mesh.primitive_cylinder_add(vertices=12, radius=radius, depth=length, location=mid)
    cyl = bpy.context.active_object
    cyl.name = name
    cyl.rotation_mode = "QUATERNION"
    cyl.rotation_quaternion = diff.normalized().to_track_quat("Z", "Y")
    cyl.data.materials.clear()
    cyl.data.materials.append(mat)
    cyl.visible_shadow = False
    return cyl


def add_area_light(scene, target, name, loc, energy, sx, sy, color=(1.0, 1.0, 1.0), spread_deg: float = 95.0):
    ld = bpy.data.lights.new(name, type="AREA")
    ld.shape = "RECTANGLE"
    ld.size = sx
    ld.size_y = sy
    ld.energy = energy
    ld.color = color
    if hasattr(ld, "spread"):
        ld.spread = math.radians(spread_deg)
    lo = bpy.data.objects.new(name, ld)
    scene.collection.objects.link(lo)
    lo.location = loc
    con = lo.constraints.new("TRACK_TO")
    con.target = target
    con.track_axis = "TRACK_NEGATIVE_Z"
    con.up_axis = "UP_Y"
    return lo


def setup_sculptural_lights(scene, target, diag_mm: float, cam_az_deg: float, key_side: float = -1.0):
    """
    4-point sculptural studio lighting scaled automatically by bounding-box diagonal:
      - Key softbox (upper 3/4) sculpts form & soft grounded floor shadow
      - Soft opposite fill preserves deep blacks while revealing inner pockets
      - Two tight cool rim strips outline dark matte PETG-CF edges & chamfers cleanly!
    """
    s = max(diag_mm / 185.0, 0.25)
    e = s * s
    # Rotate light rig around Z to align with camera azimuth (camera default looks from -Y -> az=0)
    az_rad = math.radians(cam_az_deg)
    ca, sa = math.cos(az_rad), math.sin(az_rad)
    t_loc = Vector(target.location)

    def place(lx: float, ly: float, lz: float):
        rx = lx * ca - ly * sa
        ry = lx * sa + ly * ca
        return (t_loc.x + rx * s, t_loc.y + ry * s, t_loc.z + lz * s)

    ks = key_side
    add_area_light(scene, target, "KeySoftbox", place(ks * 260, -310, 410), 2750000 * e, 320 * s, 220 * s, (1.0, 0.99, 0.97), 85.0)
    add_area_light(scene, target, "FillSoft", place(-ks * 330, -340, 190), 580000 * e, 320 * s, 240 * s, (0.97, 0.985, 1.0), 115.0)
    add_area_light(scene, target, "RimRight", place(375, 240, 255), 2550000 * e, 110 * s, 420 * s, (0.94, 0.975, 1.0), 82.0)
    add_area_light(scene, target, "RimLeft", place(-375, 230, 235), 2200000 * e, 110 * s, 400 * s, (0.95, 0.98, 1.0), 82.0)


def compute_auto_cam_distance(
    objs: list[bpy.types.Object],
    target: Vector,
    cam_dir: Vector,
    lens_mm: float,
    res_x: int,
    res_y: int,
    fill_ratio: float = 0.74,
) -> float:
    """Exact projective framing distance so all world bbox corners fit cleanly within `fill_ratio` of frame."""
    sensor_w = 36.0
    sensor_h = sensor_w * (res_y / res_x)
    half_tan_x = (sensor_w / (2.0 * lens_mm)) * fill_ratio
    half_tan_y = (sensor_h / (2.0 * lens_mm)) * fill_ratio

    fwd = (-cam_dir).normalized()  # direction from camera to target
    world_up = Vector((0.0, 0.0, 1.0))
    if abs(fwd.dot(world_up)) > 0.98:
        world_up = Vector((0.0, 1.0, 0.0))
    right = fwd.cross(world_up).normalized()
    up = right.cross(fwd).normalized()

    req_dist = 10.0
    bpy.context.view_layer.update()
    for o in objs:
        if o.type != "MESH":
            continue
        mw = o.matrix_world
        for corner in o.bound_box:
            p = (mw @ Vector(corner)) - target
            px = abs(p.dot(right))
            py = abs(p.dot(up))
            pz = p.dot(cam_dir.normalized())  # positive when corner is closer to camera than target
            d_x = px / half_tan_x + pz
            d_y = py / half_tan_y + pz
            req_dist = max(req_dist, d_x, d_y)
    return req_dist


def render_view(
    view_cfg: dict,
    parts_cfg: list[dict],
    base_dir: Path,
    out_dir: Path,
    samples: int,
    res_x: int,
    res_y: int,
    backdrop: str,
    exposure: float,
    auto_explode: bool,
) -> tuple[str, np.ndarray]:
    vname = view_cfg["name"]
    is_exploded = bool(view_cfg.get("exploded", False))
    lens = float(view_cfg.get("lens", 62.0 if is_exploded else 68.0))
    az_deg = float(view_cfg.get("azimuth_deg", -32.0))
    el_deg = float(view_cfg.get("elevation_deg", 20.0 if is_exploded else 14.0))
    fill_ratio = float(view_cfg.get("fill_ratio", 0.78 if is_exploded else 0.74))
    key_side = float(view_cfg.get("key_side", -1.0 if az_deg <= 0 else 1.0))
    root_rot = view_cfg.get("root_rot_deg", [0.0, 0.0, 0.0])
    show_guides = bool(view_cfg.get("explode_guides", False))

    scene = reset_studio_scene(samples=samples, res_x=res_x, res_y=res_y, exposure=exposure)
    add_shadow_floor(scene, size=6000.0)

    root = bpy.data.objects.new("AssemblyRoot", None)
    scene.collection.objects.link(root)
    root.rotation_euler = Euler(tuple(math.radians(float(a)) for a in root_rot), "XYZ")

    # Filter parts visible in this view
    active_parts = []
    for p in parts_cfg:
        in_views = p.get("in_views")
        if in_views and vname not in in_views:
            continue
        active_parts.append(p)

    # Load assembled first (to compute auto-explode vectors or guide anchors cleanly)
    objs = []
    asm_centers: list[Vector] = []
    for idx, p in enumerate(active_parts):
        stl_p = Path(p["stl"])
        if not stl_p.is_absolute():
            stl_p = (base_dir / stl_p).resolve()
        mat = build_material(p.get("material", "petg_cf"), p.get("color"), name_suffix=f"_{idx}")
        obj = import_stl(
            stl_p,
            mat=mat,
            parent=root,
            offset=p.get("offset", (0.0, 0.0, 0.0)),
            rot_deg=p.get("rot_deg", (0.0, 0.0, 0.0)),
            smooth_deg=float(p.get("smooth_deg", 34.0)),
            name=p.get("name") or f"part_{idx}_{stl_p.stem}",
        )
        objs.append(obj)

    if not objs:
        raise RuntimeError(f"View '{vname}' has no parts to render!")

    bpy.context.view_layer.update()
    all_bb_min, all_bb_max = world_bounds(objs)
    asm_diag = (all_bb_max - all_bb_min).length
    asm_center_local = Vector((0.0, 0.0, 0.0))
    for o in objs:
        b = [Vector(c) for c in o.bound_box]
        c_loc = sum(b, Vector((0.0, 0.0, 0.0))) / 8.0 + o.location
        asm_centers.append(c_loc)
        asm_center_local += c_loc
    asm_center_local /= len(objs)

    # Apply explosion offsets if exploded view
    exploded_pairs: list[tuple[Vector, Vector]] = []
    if is_exploded:
        has_explicit = any(p.get("explode_offset") is not None for p in active_parts)
        for idx, (p, obj) in enumerate(zip(active_parts, objs)):
            base_off = Vector(p.get("offset", (0.0, 0.0, 0.0)))
            if p.get("explode_offset") is not None:
                exp_off = Vector(p["explode_offset"])
            elif auto_explode and not has_explicit and len(objs) > 1:
                vec = asm_centers[idx] - asm_center_local
                if vec.length < 1e-3:
                    # Identical centers -> fan vertically along Z
                    exp_off = Vector((0.0, 0.0, (idx - (len(objs) - 1) * 0.5) * max(asm_diag * 0.35, 30.0)))
                else:
                    exp_off = vec.normalized() * max(asm_diag * 0.35, 30.0)
            else:
                exp_off = Vector((0.0, 0.0, 0.0))

            if exp_off.length > 0.01:
                obj.location = base_off + exp_off
                if p.get("explode_rot_deg") is not None:
                    r_base = Vector(p.get("rot_deg", (0.0, 0.0, 0.0)))
                    r_exp = Vector(p["explode_rot_deg"])
                    obj.rotation_euler = Euler(tuple(math.radians(a) for a in (r_base + r_exp)), "XYZ")
                exploded_pairs.append((asm_centers[idx], asm_centers[idx] + exp_off))

    bb_min, bb_max = ground_and_center_xy(objs, root)
    ctr = 0.5 * (bb_min + bb_max)
    diag = max((bb_max - bb_min).length, 10.0)

    if is_exploded and show_guides and exploded_pairs:
        guide_mat = build_material("pla_matte", "#6A707B", name_suffix="_guide")
        mw_root = root.matrix_world
        for gi, (p0, p1) in enumerate(exploded_pairs):
            add_explode_guide_line(scene, mw_root @ p0, mw_root @ p1, radius=max(diag * 0.0018, 0.25), mat=guide_mat, name=f"Guide_{gi}")

    target = bpy.data.objects.new("StudioTarget", None)
    scene.collection.objects.link(target)
    target.location = ctr

    # Compute spherical camera direction (az=0 looks from -Y toward +Y; az>0 moves right/+X; az<0 moves left/-X)
    az_r = math.radians(az_deg)
    el_r = math.radians(el_deg)
    cam_dir = Vector((math.sin(az_r) * math.cos(el_r), -math.cos(az_r) * math.cos(el_r), math.sin(el_r))).normalized()

    dist = compute_auto_cam_distance(objs, ctr, cam_dir, lens, res_x, res_y, fill_ratio=fill_ratio)
    dist *= float(view_cfg.get("dist_mult", 1.0))

    cam_d = bpy.data.cameras.new("StudioCam")
    cam_d.lens = lens
    cam_d.clip_start = max(0.5, diag * 0.005)
    cam_d.clip_end = max(8000.0, dist * 12.0)
    cam = bpy.data.objects.new("StudioCam", cam_d)
    scene.collection.objects.link(cam)
    cam.location = ctr + cam_dir * dist
    con = cam.constraints.new("TRACK_TO")
    con.target = target
    con.track_axis = "TRACK_NEGATIVE_Z"
    con.up_axis = "UP_Y"
    scene.camera = cam

    setup_sculptural_lights(scene, target, diag_mm=diag, cam_az_deg=az_deg, key_side=key_side)

    rgba_dir = out_dir / "rgba"
    rgba_dir.mkdir(parents=True, exist_ok=True)
    rgba_path = rgba_dir / f"{vname}.png"
    scene.render.filepath = str(rgba_path)
    bpy.ops.render.render(write_still=True)

    final_path = out_dir / f"{vname}.png"
    comp_rgb = composite_rgba_onto_backdrop(rgba_path, final_path, style=backdrop)
    print(f"[STUDIO RENDER DONE] {final_path} (diag={diag:.1f}mm, dist={dist:.1f}mm, lens={lens:.0f}mm)")
    return vname, comp_rgb


DEFAULT_VIEWS_SINGLE = [
    {"name": "01_hero_front_left", "azimuth_deg": -28, "elevation_deg": 14, "lens": 68, "exploded": False},
    {"name": "02_hero_front_right", "azimuth_deg": 32, "elevation_deg": 15, "lens": 68, "exploded": False},
    {"name": "03_rear_3q", "azimuth_deg": 152, "elevation_deg": 14, "lens": 68, "exploded": False},
    {"name": "04_top_iso", "azimuth_deg": -35, "elevation_deg": 42, "lens": 58, "exploded": False},
]

DEFAULT_VIEWS_ASSEMBLY = [
    {"name": "01_hero_front_left", "azimuth_deg": -28, "elevation_deg": 14, "lens": 68, "exploded": False},
    {"name": "02_hero_front_right", "azimuth_deg": 32, "elevation_deg": 15, "lens": 68, "exploded": False},
    {"name": "03_rear_3q", "azimuth_deg": 152, "elevation_deg": 14, "lens": 68, "exploded": False},
    {"name": "04_exploded", "azimuth_deg": -34, "elevation_deg": 21, "lens": 62, "exploded": True},
]


def parse_cli_args() -> argparse.Namespace:
    argv = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    ap = argparse.ArgumentParser(description="Blender 5.x Cycles Studio & Exploded-View STL Renderer")
    ap.add_argument("--manifest", help="Path to JSON manifest describing multi-part assembly, materials & exploded offsets")
    ap.add_argument("--stl", action="append", help="STL path (optionally 'path.stl:material' or 'path.stl:material:#RRGGBB'). Repeatable.")
    ap.add_argument("--material", default="petg_cf", help="Default material preset for --stl inputs")
    ap.add_argument("--color", default=None, help="Optional #RRGGBB override for --stl inputs")
    ap.add_argument("--rot", default="0,0,0", help="Root rotation in degrees 'rx,ry,rz' for --stl mode")
    ap.add_argument("--auto-explode", action="store_true", help="Include auto-exploded 4th view when multiple --stl parts given")
    ap.add_argument("--out", default=None, help="Output directory (defaults to manifest's out_dir or ./renders)")
    ap.add_argument("--samples", type=int, default=64, help="Cycles samples (32=fast QA, 64=studio, 128=hero)")
    ap.add_argument("--res", default="1600x1200", help="Resolution WxH (e.g. 1600x1200 or 1200x900)")
    ap.add_argument("--backdrop", default="paper", choices=list(BACKDROP_PRESETS.keys()))
    ap.add_argument("--exposure", type=float, default=-0.22)
    ap.add_argument("--only", default="", help="Comma-separated view names to render (e.g. '01_hero_front_left,04_exploded')")
    ap.add_argument("--no-sheet", action="store_true", help="Skip generating studio_overview.png contact sheet")
    return ap.parse_args(argv)


def main():
    args = parse_cli_args()
    res_x, res_y = (int(x) for x in args.res.lower().split("x", 1))
    only_set = {x.strip() for x in args.only.split(",") if x.strip()}

    if args.manifest:
        mpath = Path(args.manifest).resolve()
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        base_dir = mpath.parent
        parts_cfg = manifest["parts"]
        has_explode = any(p.get("explode_offset") is not None for p in parts_cfg) or args.auto_explode
        views_cfg = manifest.get("views") or (DEFAULT_VIEWS_ASSEMBLY if has_explode else DEFAULT_VIEWS_SINGLE)
        out_dir = Path(args.out or manifest.get("out_dir") or (base_dir / "renders"))
        if not out_dir.is_absolute():
            out_dir = (base_dir / out_dir).resolve()
        samples = int(manifest.get("samples", args.samples))
        backdrop = manifest.get("backdrop", args.backdrop)
        exposure = float(manifest.get("exposure", args.exposure))
        if "res" in manifest and args.res == "1600x1200":
            res_x, res_y = (int(x) for x in str(manifest["res"]).lower().split("x", 1))
        auto_explode = bool(manifest.get("auto_explode", args.auto_explode))
    elif args.stl:
        base_dir = Path.cwd()
        rot_vals = [float(x) for x in args.rot.split(",")]
        parts_cfg = []
        for spec in args.stl:
            toks = spec.split(":")
            stl_path = toks[0]
            mat_name = toks[1] if len(toks) > 1 and toks[1] else args.material
            col_hex = toks[2] if len(toks) > 2 and toks[2] else args.color
            parts_cfg.append({"stl": stl_path, "material": mat_name, "color": col_hex})
        base_views = DEFAULT_VIEWS_ASSEMBLY if (len(parts_cfg) > 1 and args.auto_explode) else DEFAULT_VIEWS_SINGLE
        views_cfg = [dict(v, root_rot_deg=rot_vals) for v in base_views]
        out_dir = Path(args.out or (Path(parts_cfg[0]["stl"]).resolve().parent / "renders"))
        samples = args.samples
        backdrop = args.backdrop
        exposure = args.exposure
        auto_explode = args.auto_explode
    else:
        raise SystemExit("Pass either --manifest <file.json> or --stl <file.stl>.")

    out_dir.mkdir(parents=True, exist_ok=True)
    rendered_imgs: list[np.ndarray] = []
    for vcfg in views_cfg:
        if only_set and vcfg["name"] not in only_set:
            continue
        _, comp = render_view(
            view_cfg=vcfg,
            parts_cfg=parts_cfg,
            base_dir=base_dir,
            out_dir=out_dir,
            samples=samples,
            res_x=res_x,
            res_y=res_y,
            backdrop=backdrop,
            exposure=exposure,
            auto_explode=auto_explode,
        )
        rendered_imgs.append(comp)

    if not args.no_sheet and len(rendered_imgs) >= 2:
        sheet_path = out_dir / "studio_overview.png"
        save_contact_sheet(rendered_imgs, sheet_path, style=backdrop)
        print(f"[STUDIO SHEET DONE] {sheet_path}")


if __name__ == "__main__":
    main()

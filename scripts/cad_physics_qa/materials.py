"""
Orthotropic FDM material cards calibrated for Bambu Lab P1S (0.4 mm nozzle).
All elastic moduli and strengths are in MPa (N/mm^2).

Key physics: FDM parts are transversely isotropic laminates (X=Y in-plane strong,
Z interlayer bonding 2.5-3.5x weaker, further derated in -20..-25 C winter cold).
"""
from __future__ import annotations

from dataclasses import dataclass
import numpy as np


@dataclass(frozen=True)
class FDMMaterial:
    name: str
    e_xy: float          # In-plane Young's modulus (MPa)
    e_z: float           # Interlayer (Z) Young's modulus (MPa)
    nu_xy: float         # In-plane Poisson ratio
    nu_xz: float         # Out-of-plane Poisson ratio (strain_z / strain_x)
    g_xy: float          # In-plane shear modulus (MPa)
    g_xz: float          # Interlayer shear modulus (MPa)
    s_xy: float          # In-plane tensile/flexural strength (MPa)
    s_z: float           # Interlayer (Z) tensile delamination strength (MPa)
    s_xz: float          # Interlayer shear strength (MPa)
    cold_xy: float       # Derating factor at -20..-25 C (in-plane)
    cold_z: float        # Derating factor at -20..-25 C (Z-delamination / notch)
    density_g_cm3: float
    min_wall_mm: float   # Recommended structural wall thickness (0.4 mm nozzle)
    notes: str = ""

    def effective_strengths(self, cold_weather: bool = False) -> tuple[float, float, float]:
        """Return (S_xy, Z_t, S_xz) in MPa accounting for operating temperature."""
        if cold_weather:
            return (
                self.s_xy * self.cold_xy,
                self.s_z * self.cold_z,
                self.s_xz * self.cold_z,
            )
        return (self.s_xy, self.s_z, self.s_xz)

    def stiffness_matrix_6x6(self) -> np.ndarray:
        """
        Return the 6x6 transversely isotropic elasticity matrix C (MPa)
        in Voigt order: [exx, eyy, ezz, gyz, gxz, gxy].
        """
        ex = self.e_xy
        ez = self.e_z
        nuxy = self.nu_xy
        nuxz = self.nu_xz
        # Symmetry of compliance matrix: nu_zx / E_z = nu_xz / E_xy
        s = np.zeros((6, 6), dtype=np.float64)
        s[0, 0] = 1.0 / ex
        s[1, 1] = 1.0 / ex
        s[2, 2] = 1.0 / ez
        s[0, 1] = s[1, 0] = -nuxy / ex
        s[0, 2] = s[2, 0] = -nuxz / ex
        s[1, 2] = s[2, 1] = -nuxz / ex
        s[3, 3] = 1.0 / self.g_xz
        s[4, 4] = 1.0 / self.g_xz
        s[5, 5] = 1.0 / self.g_xy

        c = np.linalg.inv(s)
        eigs = np.linalg.eigvalsh(c)
        if not np.all(eigs > 0):
            raise ValueError(f"Non-SPD elasticity matrix for {self.name}: min eig={eigs.min()}")
        return c


MATERIALS: dict[str, FDMMaterial] = {
    "PETG-CF": FDMMaterial(
        name="PETG-CF",
        e_xy=3400.0,
        e_z=1600.0,
        nu_xy=0.35,
        nu_xz=0.25,
        g_xy=1260.0,
        g_xz=680.0,
        s_xy=45.0,
        s_z=12.5,       # Carbon-filled PETG is notch-sensitive & brittle across Z layers
        s_xz=13.5,
        cold_xy=0.85,
        cold_z=0.72,    # -25 C ice-fishing derating: Z_t_eff ~ 9.0 MPa
        density_g_cm3=1.29,
        min_wall_mm=1.6,
        notes="Bambu PETG-CF , 0.4 mm Hardened Steel. High XY stiffness, low Z-bond.",
    ),
    "PETG": FDMMaterial(
        name="PETG",
        e_xy=2100.0,
        e_z=1350.0,
        nu_xy=0.38,
        nu_xz=0.30,
        g_xy=760.0,
        g_xz=560.0,
        s_xy=42.0,
        s_z=17.5,
        s_xz=17.0,
        cold_xy=0.88,
        cold_z=0.80,
        density_g_cm3=1.27,
        min_wall_mm=1.6,
        notes="Bestfilament / Eryone HS PETG.",
    ),
    "PLA": FDMMaterial(
        name="PLA",
        e_xy=3100.0,
        e_z=2000.0,
        nu_xy=0.36,
        nu_xz=0.28,
        g_xy=1140.0,
        g_xz=800.0,
        s_xy=52.0,
        s_z=17.0,
        s_xz=18.5,
        cold_xy=0.85,
        cold_z=0.75,
        density_g_cm3=1.24,
        min_wall_mm=1.2,
        notes="Standard / Matte PLA (toys, decorative, light mechanical).",
    ),
    "TPU": FDMMaterial(
        name="TPU",
        e_xy=45.0,
        e_z=38.0,
        nu_xy=0.44,
        nu_xz=0.42,
        g_xy=15.6,
        g_xz=13.5,
        s_xy=26.0,
        s_z=18.0,
        s_xz=16.0,
        cold_xy=0.90,
        cold_z=0.85,
        density_g_cm3=1.21,
        min_wall_mm=1.6,
        notes="KINGROON TPU 95A (external spool only, excellent layer adhesion).",
    ),
}


def get_material(name: str) -> FDMMaterial:
    key = name.strip().upper()
    if key in ("TPU95A", "TPU 95A", "TPU-95A"):
        key = "TPU"
    if key not in MATERIALS:
        raise KeyError(f"Unknown material '{name}'. Available: {list(MATERIALS.keys())}")
    return MATERIALS[key]

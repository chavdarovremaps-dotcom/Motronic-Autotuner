"""Base boost map by rpm and manifold pressure (MED9.1 KFPLGUB, function BGPLGU) from the rows at 0 % duty.

The ECU's base boost is plgru_w = KFPLGUB(nmot, ps) plus the altitude term
(FHBASAPP - fho) x KFDPLGU, weighted by KFWPLGTA(nmot, tsel) and filtered
(ZKPLGRU). The FR calibrates KFPLGUB with the boost control off: at each rpm
and manifold pressure, the pressure before the throttle goes into the map.
With the wastegate on its spring (0 % duty) the logs give that pressure, and
the gap to the logged plgru_w, averaged per cell, is what KFPLGUB is off by.
Taking the gap to the ECU's own plgru_w leaves the altitude and temperature
terms as they are; KFWPLGTA is within 4 % of 1.0 in the stock 400862 file,
so the gap is not divided by it. ps_w is the ECU's model, which is what the
map is looked up with, so the rows are placed by it.
"""

from __future__ import annotations

import numpy as np

from ..core.maps import CalibrationMap
from ..core.splatting import bilinear, locate
from .handover import ZERO_DUTY

CORNER = "RPM \\ ps (hPa)"


def grid_lookup(table, axis_y, axis_x, y, x) -> np.ndarray:
    """``table[len(axis_y), len(axis_x)]`` read at each (y, x), bilinear, held flat past the axis ends;
    NaN where y or x is NaN."""
    table = np.asarray(table, dtype=float)
    yi, fy = locate(y, axis_y)
    xi, fx = locate(x, axis_x)
    ny, nx = table.shape
    yj, xj = np.minimum(yi + 1, ny - 1), np.minimum(xi + 1, nx - 1)
    out = ((1 - fy) * (1 - fx) * table[yi, xi] + fy * (1 - fx) * table[yj, xi]
           + (1 - fy) * fx * table[yi, xj] + fy * fx * table[yj, xj])
    out[~(np.isfinite(np.asarray(y, dtype=float)) & np.isfinite(np.asarray(x, dtype=float)))] = np.nan
    return out


def generate_kfplgub(rpm, ps, boost, plgru, duty, *, axis_rpm, axis_ps, base_map, min_samples: float,
                     messages: list[str] | None = None) -> list[CalibrationMap]:
    """``base_map`` is ``[len(axis_rpm), len(axis_ps)]``, hPa abs."""
    messages = messages if messages is not None else []
    axis_rpm = np.asarray(axis_rpm, dtype=float).ravel()
    axis_ps = np.asarray(axis_ps, dtype=float).ravel()
    base = np.asarray(base_map, dtype=float)
    if base.shape != (axis_rpm.size, axis_ps.size):
        raise ValueError(f"KFPLGUB is {base.shape}, its axes give {(axis_rpm.size, axis_ps.size)}")
    rpm, ps, boost, plgru, duty = (np.asarray(a, dtype=float) for a in (rpm, ps, boost, plgru, duty))
    zero = duty <= ZERO_DUTY
    if zero.sum() == 0:
        raise ValueError("no rows at 0 % duty: KFPLGUB needs the wastegate on its spring (the 0 % pull, or "
                         "cruising with the boost control idle).")
    gap = boost - plgru
    dev, counts = bilinear(ps[zero], rpm[zero], gap[zero], axis_ps, axis_rpm, min_samples)
    corrected = base + np.nan_to_num(dev, nan=0.0)
    hit = np.isfinite(dev)
    if hit.any():
        worst = np.unravel_index(np.nanargmax(np.abs(dev)), dev.shape)
        messages.append(
            f"KFPLGUB: {int(zero.sum())} rows at 0 % duty fill {int(hit.sum())} of {dev.size} cells; pressure before "
            f"the throttle minus the logged plgru_w is {np.nanmedian(dev):+.0f} hPa in the median cell, "
            f"{dev[worst]:+.0f} hPa at most ({axis_rpm[worst[0]]:g} rpm, ps {axis_ps[worst[1]]:g} hPa). "
            "The other cells keep the file's values.")
    else:
        messages.append(f"KFPLGUB: {int(zero.sum())} rows at 0 % duty, no cell with enough of them; the file's "
                        "map stands.")
    return [
        CalibrationMap("kfplgub_dev", "KFPLGUB: boost at 0 % duty minus the logged plgru_w (hPa)", dev, axis_ps,
                       axis_rpm, counts=counts, counts_title="KFPLGUB - SAMPLE WEIGHTS", corner_label=CORNER),
        CalibrationMap("kfplgub", "KFPLGUB corrected: file + deviation (hPa abs, paste into WinOLS)", corrected,
                       axis_ps, axis_rpm, corner_label=CORNER),
    ]

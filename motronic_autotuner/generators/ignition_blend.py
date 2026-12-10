"""Knock removal on base ignition maps the ECU blends by factors (MED9.1 ZWGRU).

MED9.1 interpolates its base timing between four maps with the intake cam
factor ``fwnwe`` and the charge-motion flap factor ``flb``, both 0..1:

    zw = (1 - flb) * ((1 - fwnwe) * KFZW + fwnwe * KFZW2)
         + flb * ((1 - fwnwe) * KFZWLB1 + fwnwe * KFZWLB2)

KFZW is the map with cam adjustment and flap inactive, KFZW2 with the cam
active, KFZWLB1 / KFZWLB2 the same with the flap active (FR ZWGRU,
application notes). A row's knock retard goes onto each map with the weight
that map had in the row's timing: a row at fwnwe 0.3, flb 0 counts 0.7
towards KFZW and 0.3 towards KFZW2. Per cell, the weighted average retard is
removed in whole steps of the map's resolution, rounding up, as the MG1
knock removal does; cells under the floor are left alone.

Each map can have copies chosen by the variant coding (_0_A, _1_A, _2_A).
Every copy gets the same removal; identical copies are written as one block.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ..core.maps import CalibrationMap
from ..core.splatting import _clean, _finalize, locate
from .ignition_knock import EPS, timing_removal

BLEND = (
    ("KFZW", "cam and flap inactive", lambda cam, flap: (1.0 - cam) * (1.0 - flap)),
    ("KFZW2", "cam active", lambda cam, flap: cam * (1.0 - flap)),
    ("KFZWLB1", "flap active", lambda cam, flap: (1.0 - cam) * flap),
    ("KFZWLB2", "cam and flap active", lambda cam, flap: cam * flap),
)
"""Map name, what it is for, its weight in the row's timing from (fwnwe, flb)."""


@dataclass
class MapCopy:
    """One variant copy of a base map: rpm down the rows, load along the columns."""

    label: str
    values: np.ndarray
    axis_rpm: np.ndarray
    axis_load: np.ndarray


def weighted_bilinear(x, y, z, w, x_axis, y_axis, min_weight: float) -> tuple[np.ndarray, np.ndarray]:
    """2D splat where each sample carries a weight: cell = sum(w * f * z) / sum(w * f), f the bilinear
    fraction. Cells whose weight sum is under ``min_weight`` stay NaN. Returns (map[ny, nx], weights)."""
    x, y, z, w = _clean(x, y, z, w)
    x_axis = np.asarray(x_axis, dtype=float).ravel()
    y_axis = np.asarray(y_axis, dtype=float).ravel()
    nx, ny = x_axis.size, y_axis.size
    xi, fx = locate(x, x_axis)
    yi, fy = locate(y, y_axis)
    sums = np.zeros((ny, nx))
    weights = np.zeros((ny, nx))

    def add(rows, cols, f, mask):
        np.add.at(sums, (rows[mask], cols[mask]), (f * w * z)[mask])
        np.add.at(weights, (rows[mask], cols[mask]), (f * w)[mask])

    add(yi, xi, (1 - fy) * (1 - fx), np.ones(x.size, dtype=bool))
    add(yi + 1, xi, fy * (1 - fx), yi < ny - 1)
    add(yi, xi + 1, (1 - fy) * fx, xi < nx - 1)
    add(yi + 1, xi + 1, fy * fx, (yi < ny - 1) & (xi < nx - 1))
    return _finalize(sums, weights, min_weight)


def blend_weights(cam, flap, n: int) -> tuple[dict[str, np.ndarray], int]:
    """Each map's weight per row and how many rows lack a factor. A row without fwnwe or flb (not
    logged, or a log of another channel set) gives every map the weight 1: its knock is taken off
    all four, which can only retard."""
    cam = np.full(n, np.nan) if cam is None else np.asarray(cam, dtype=float)
    flap = np.full(n, np.nan) if flap is None else np.asarray(flap, dtype=float)
    unknown = ~(np.isfinite(cam) & np.isfinite(flap))
    cam, flap = np.clip(np.nan_to_num(cam), 0.0, 1.0), np.clip(np.nan_to_num(flap), 0.0, 1.0)
    weights = {}
    for name, _, weight in BLEND:
        w = weight(cam, flap)
        w[unknown] = 1.0
        weights[name] = w
    return weights, int(unknown.sum())


def generate_blended_knock_removal(
    rpm, load, knock, *, cam, flap, maps: dict[str, list[MapCopy]], min_samples: float, step: float,
    min_pull: float, messages: list[str] | None = None,
) -> list[CalibrationMap]:
    """``maps``: map name (KFZW, KFZW2, KFZWLB1, KFZWLB2) -> its imported copies. ``cam`` / ``flap``
    are the logged fwnwe / flb (None when not logged); a row without them puts its knock on every map."""
    messages = messages if messages is not None else []
    rpm, load = np.asarray(rpm, dtype=float), np.asarray(load, dtype=float)
    pull = np.abs(np.asarray(knock, dtype=float))
    weights, unknown = blend_weights(cam, flap, rpm.size)
    if unknown:
        messages.append(f"  [WARNING] {unknown} of {rpm.size} rows without fwnwe / flb: their knock is taken off "
                        "all four maps (safe, but it also retards maps that were not running there). "
                        "Log fwnwe and flb with every set.")
    known = rpm.size - unknown
    if known:
        share = {name: float(np.sum(w[~np.isnan(w)])) for name, w in weights.items()}
        share = {name: (s - unknown) / known for name, s in share.items()}
        messages.append(f"  Weight of the {known} rows with fwnwe / flb: "
                        + ", ".join(f"{n} {s * 100:.0f} %" for n, s in share.items()) + ".")

    out = []
    for name, purpose, _ in BLEND:
        copies = maps.get(name) or []
        if not copies:
            messages.append(f"  {name} not imported, skipped.")
            continue
        w = weights[name]
        if float(np.nansum(w)) <= EPS:
            messages.append(f"  {name} ({purpose}): no row had any weight on it, left as it is.")
            continue
        results = []
        for c in copies:
            base = np.asarray(c.values, dtype=float)
            avg, counts = weighted_bilinear(load, rpm, pull, w, c.axis_load, c.axis_rpm, min_samples)
            removal = timing_removal(avg, step, min_pull)
            results.append((c, avg, counts, removal, base - removal))
        first = results[0]
        same = all(np.allclose(r[0].values, first[0].values) and np.array_equal(r[3], first[3])
                   and np.allclose(r[0].axis_rpm, first[0].axis_rpm) and np.allclose(r[0].axis_load, first[0].axis_load,
                                                                                    atol=0.01)
                   for r in results[1:])
        groups = [results] if same else [[r] for r in results]
        pulled = any((r[3] > 0).any() for r in results)
        cells = int((first[3] > 0).sum())
        messages.append(f"  {name} ({purpose}): "
                        + (f"{cells} cells pulled, max {first[3].max():.2f} deg, step {step:g} deg" if pulled else
                           f"nothing to pull (no average retard of {min_pull:g} deg or more), the file's map stands")
                        + ("" if len(copies) == 1 or not pulled else
                           (f"; the {len(copies)} copies are identical in the file, one block for all" if same else
                            f"; the {len(copies)} copies differ in the file, one block each")) + ".")
        for group in groups if pulled else [results[:1]]:
            c, avg, counts, removal, corrected = group[0]
            label = " / ".join(g[0].label for g in group) if pulled else name
            key = name.lower() if same or not pulled else f"{name.lower()}_{c.label.lower()}"
            corner = "RPM \\ Load"
            out.append(CalibrationMap(f"{key}_knock_avg",
                                      f"{label}: knock retard average, weighted by {name}'s share (deg)",
                                      avg, c.axis_load, c.axis_rpm, counts=counts,
                                      counts_title=f"{label}: knock - SAMPLE WEIGHTS", corner_label=corner))
            if pulled:
                out += [
                    CalibrationMap(f"{key}_removal", f"{label}: timing removal (deg)", removal, c.axis_load,
                                   c.axis_rpm, corner_label=corner),
                    CalibrationMap(f"{key}_corrected", f"{label} corrected (paste into WinOLS)", corrected,
                                   c.axis_load, c.axis_rpm, corner_label=corner),
                ]
    return out

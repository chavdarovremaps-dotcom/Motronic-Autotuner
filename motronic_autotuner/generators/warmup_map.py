"""Warm-up enrichment by engine temperature and start temperature (MED9.1 KFFWL, function ESNSWL).

The warm-up factor is fwl = (KFFWL + KFFWLRL x KFWWLML) x KLFWLN (FR ESNSWL,
application notes). KFFWL (tmot by the start temperature tmst) holds the
enrichment near idle; KFFWLRL adds a part-load offset that fades with the air
mass since the start (KFWWLML, imlatm_w). The FR calibrates KFFWL near idle,
so only rows up to a load setting count here, and KFFWLRL is left alone.

A row's error is its fuel trim (frm_w x fra_w - 1, lambda control running)
minus the hot trim at the same loads, the base fueling error that FKKVS
corrects. Per cell the mean error e gives

    KFFWL_new = (1 + KFFWL) x (1 + e) - 1

the warm-up fuel scaled by what the trims had to add, kept at 0 or above.
Cells at or above the hot threshold are left as they are: the warm-up rows
end there, and the hot rows define the zero. Each variant copy (_0_A to _5_A)
gets the same relative change; identical copies are written as one block.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from ..core.maps import CalibrationMap
from ..core.splatting import bilinear
from . import column, drop_lambda_off, trim_percent

MIN_HOT_ROWS = 10
CORNER = "tmst \\ tmot (C)"


@dataclass
class WarmupCopy:
    """One variant copy of KFFWL: start temperature down the rows, engine temperature along the columns."""

    label: str
    values: np.ndarray
    axis_tmst: np.ndarray
    axis_tmot: np.ndarray


def _near_idle(data: pd.DataFrame, v: dict[str, str], load_max: float) -> pd.DataFrame:
    return data[column(data, v["load"]) <= load_max] if load_max > 0 else data


def generate_kffwl(data_warm: pd.DataFrame, data_hot: pd.DataFrame, v: dict[str, str], *, copies: list[WarmupCopy],
                   trim_format: str, load_max: float, hot_temp: float, min_samples: float,
                   messages: list[str] | None = None) -> list[CalibrationMap]:
    """``v`` names rpm, load, tmot, tmst, stft and ltft. ``data_warm`` are the rows under ``hot_temp``,
    ``data_hot`` the rows at or above it."""
    messages = messages if messages is not None else []
    if not copies:
        raise ValueError("KFFWL is not imported.")
    warm = _near_idle(drop_lambda_off(data_warm, v, trim_format, "KFFWL warm-up rows", messages), v, load_max)
    hot = _near_idle(drop_lambda_off(data_hot, v, trim_format, "KFFWL hot reference", messages), v, load_max)
    loads = f"loads up to {load_max:g} %" if load_max > 0 else "all loads"
    if len(warm) == 0:
        raise ValueError(f"no warm-up rows with the lambda control running at {loads}.")
    if len(hot) >= MIN_HOT_ROWS:
        hot_trim = float(np.nanmean(trim_percent(column(hot, v["stft"]), column(hot, v["ltft"]), trim_format)))
        messages.append(f"KFFWL: hot trim at {loads}: {hot_trim:+.2f} % from {len(hot)} rows (the base fueling, "
                        "taken off the warm-up trims).")
    else:
        hot_trim = 0.0
        messages.append(f"KFFWL: fewer than {MIN_HOT_ROWS} hot rows at {loads}; the base fueling is taken as right "
                        "(hot trim 0 %).")
    err = trim_percent(column(warm, v["stft"]), column(warm, v["ltft"]), trim_format) - hot_trim
    tmot, tmst = column(warm, v["tmot"]), column(warm, v["tmst"])
    starts = np.unique(np.round(tmst[np.isfinite(tmst)]))
    messages.append(f"KFFWL: {len(warm)} warm-up rows at {loads}, tmot {np.nanmin(tmot):.0f} to {np.nanmax(tmot):.0f} C, "
                    f"start temperatures {', '.join(f'{s:g}' for s in starts[:8])}{' ...' if starts.size > 8 else ''} C.")

    groups: list[list[WarmupCopy]] = []
    for c in copies:
        for g in groups:
            if (np.array_equal(g[0].values, c.values) and np.allclose(g[0].axis_tmot, c.axis_tmot)
                    and np.allclose(g[0].axis_tmst, c.axis_tmst)):
                g.append(c)
                break
        else:
            groups.append([c])

    out = []
    for i, group in enumerate(groups):
        c = group[0]
        axis_tmot, axis_tmst = np.asarray(c.axis_tmot, dtype=float), np.asarray(c.axis_tmst, dtype=float)
        e, counts = bilinear(tmot, tmst, err, axis_tmot, axis_tmst, min_samples)
        e[:, axis_tmot >= hot_temp] = np.nan
        base = np.asarray(c.values, dtype=float)
        new = np.where(np.isfinite(e), (1.0 + base) * (1.0 + np.nan_to_num(e, nan=0.0) / 100.0) - 1.0, base)
        clipped = int((new < 0).sum())
        new = np.maximum(new, 0.0)
        label = " / ".join(g.label for g in group)
        if i == 0:
            hit = np.isfinite(e)
            messages.append(f"KFFWL: {int(hit.sum())} cells with data, mean error {np.nanmean(e) if hit.any() else 0:+.2f} %"
                            + (f"; {clipped} cells would go below 0 and stay at 0" if clipped else "") + ".")
            out.append(CalibrationMap("kffwl_error", "KFFWL: warm-up trim minus hot trim (%)", e, axis_tmot, axis_tmst,
                                      counts=counts, counts_title="KFFWL - SAMPLE WEIGHTS", corner_label=CORNER))
        key = "kffwl" if len(groups) == 1 else f"kffwl_{c.label.lower()}"
        out.append(CalibrationMap(key, f"{label} corrected: (1 + file) x (1 + error) - 1 (paste into WinOLS)", new,
                                  axis_tmot, axis_tmst, corner_label=CORNER))
    if len(groups) > 1:
        messages.append(f"KFFWL: the {len(copies)} copies come in {len(groups)} different versions in the file; each "
                        "gets the same relative change. The coding picks one (gearbox, fuel vapour pressure).")
    return out

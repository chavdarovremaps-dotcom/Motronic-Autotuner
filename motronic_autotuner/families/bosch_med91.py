"""Bosch MED9.1 (VAG 2.0 TFSI EA113, 1K0907115S, SW 400862 Seat Leon Cupra), logged with
the OpenPort RAM logger (openport-obd-logger, its MED9 "Boost set" and "Fuel + ignition set").

The map names, the axes they are looked up on and the variant copies come
from the damos export of the stock 400862 file and the A2L 1K0907115S_0030;
the functions from the MED9.1 FR (Ea827 TSI, 2004). Against ME7:

- The pressure before the throttle (pvdks_w) is the only pressure sensor.
  ps_w is the ECU's model, so nothing here is fitted to it.
- The LDR works above the base boost, as on ME7.6.2: KFLDIMX is looked up
  with plsolr_w (the target above plgru_w), KFLDRL with ldtvr_w by rpm,
  KFLDRQ0 / Q1 / Q2 with the deviation lde. The base boost plgru_w comes from
  KFPLGUB (rpm by ps) and is logged, so the boost is measured from the logged
  plgru_w. An ingest check tells whether the logged plsolr_w is plsol - plgru
  or plsol - pu (CWLDIMX).
- KFPLGUB is corrected by the gap between the pressure before the throttle at
  0 % duty and the logged plgru_w (:mod:`generators.base_boost_map`). The
  boost maps and KFVPDKSE then use the logged plgru_w moved by that correction
  at each row's rpm and ps, the base boost the ECU has once it is pasted.
- KFVPDKSE (rpm by vdpsgru = (ps - plgru) / (plxs - plgru)) is filled by the
  MED9 transform of the 0 % duty pull, as on ME7.6.2, with plxs = KFLDHBN x pu:
  KFLDHBN (rpm by charge temperature) is read at the median tans of the pulls.
- FKKVS is on teofax_w (effective injection time before fine adjustment) by rpm.
- KFFWL (tmot by the start temperature tmst) from the warm-up trims near idle
  (:mod:`generators.warmup_map`). Of its six variant copies (gearbox by fuel
  vapour pressure, set by the coding) only the one the car runs is corrected,
  a setting: _0_A for a manual gearbox. KFFWLRL, the part-load offset fading
  with the air mass since the start, is left alone: that needs imlatm_w.
- The base timing blends KFZW, KFZW2, KFZWLB1 and KFZWLB2 by the intake cam
  factor fwnwe and the flap factor flb (ZWGRU); the knock is split the same way
  (:mod:`generators.ignition_blend`). Each has three variant copies, _0_A to
  _2_A, picked by the coding (most likely the gearbox); all get the same removal.
- The 5120 patch for this ECU rescales the calibration and the logger reads the
  patched scaling, so maps and logs stay in real hPa: no 5120 option here.
"""

from __future__ import annotations

import copy
from dataclasses import replace

import numpy as np
import pandas as pd

from ..core.logs import SplitLogs
from ..core.maps import CalibrationMap
from ..core.openport import read_openport_csv
from ..core.preset import Preset
from ..core.splatting import linear_1d
from ..core.winols import TargetMap
from ..generators import axis_block, column
from ..generators.base_boost_map import generate_kfplgub, grid_lookup
from ..generators.fuel import generate_fkkvs
from ..generators.handover import generate_kfvpdkse
from ..generators.ignition_blend import BLEND, MapCopy, generate_blended_knock_removal
from ..generators.ignition_knock import DEFAULT_MIN_PULL
from ..generators.maf_check import DEFAULT_MIN_THROTTLE, DEFAULT_VE, generate_maf_check
from ..generators.warmup_map import WarmupCopy, generate_kffwl
from . import bosch_me7 as me7
from .base import Family, GeneratorSpec, LogSource, ParamSpec, RunContext
from .bosch_me762 import kfldimx_axis
from .opel_vehicle import knock_from_cylinders, wastegate_never_driven

DISPLACEMENT_2_0_TFSI = 1984.0
TIMING_STEP = 0.75
"""KFZW resolution on MED9.1: a byte of 0.75 deg."""
VARIANTS = ("0", "1", "2")
WARMUP_VARIANTS = ("0", "1", "2", "3", "4", "5")
"""KFFWL copies: manual, automatic, DSG / CVT gearbox, each with fuel vapour pressure not critical / critical."""
WARMUP_COPY_LABELS = {
    "0": "manual gearbox, fuel vapour pressure not critical",
    "1": "manual gearbox, fuel vapour pressure critical",
    "2": "automatic, fuel vapour pressure not critical",
    "3": "automatic, fuel vapour pressure critical",
    "4": "DSG / CVT, fuel vapour pressure not critical",
    "5": "DSG / CVT, fuel vapour pressure critical",
}
PLGRU_COLUMN = "__plgru_new"
IGNITION_MAPS = tuple(name for name, _, _ in BLEND)

DEFAULT_VARS = {
    "rpm": "nmot_w",
    "load": "rl_w",
    "pedal": "wped_w",
    "throttle": "wdkba",
    "boost": "pvdks_w",
    "boost_target": "plsol_w",
    "plsolr": "plsolr_w",
    "plgru": "plgru_w",
    "pu": "pu_w",
    "ps_w": "ps_w",
    "wgdc": "ldtvm",
    "inj": "teofax_w",
    "stft": "frm_w",
    "ltft": "fra_w",
    "tmot": "tmot",
    "tmst": "tmst",
    "knock": "wkrmv",
    "knock_cyl1": "dwkrz[0]",
    "knock_cyl2": "dwkrz[1]",
    "knock_cyl3": "dwkrz[2]",
    "knock_cyl4": "dwkrz[3]",
    "cam_factor": "fwnwe",
    "flap_factor": "flb",
    "maf": "ml_w",
    "iat": "tans",
    "time": "time_s",
}

VAR_LABELS = {
    "rpm": "RPM",
    "load": "Load (rl_w)",
    "pedal": "Pedal (wped_w), used for the WOT split",
    "throttle": "Throttle angle (wdkba), for the MAF check",
    "boost": "Pressure before throttle (pvdks_w, the boost sensor)",
    "boost_target": "Boost target (plsol_w)",
    "plsolr": "Target above base boost (plsolr_w, KFLDIMX input)",
    "plgru": "Base boost (plgru_w, from KFPLGUB)",
    "pu": "Ambient pressure (pu_w)",
    "ps_w": "Manifold pressure (ps_w, modelled on this ECU)",
    "wgdc": "Wastegate duty (ldtvm)",
    "inj": "Injection time before FKKVS (teofax_w)",
    "stft": "Short term trim (frm_w)",
    "ltft": "Long term trim (fra_w)",
    "tmot": "Coolant temp",
    "tmst": "Start temperature (tmst, KFFWL rows)",
    "knock": "Knock retard, average (wkrmv)",
    "knock_cyl1": "Knock retard cylinder 1 (worst-cylinder option)",
    "knock_cyl2": "Knock retard cylinder 2 (worst-cylinder option)",
    "knock_cyl3": "Knock retard cylinder 3 (worst-cylinder option)",
    "knock_cyl4": "Knock retard cylinder 4 (worst-cylinder option)",
    "cam_factor": "Intake cam factor (fwnwe, KFZW / KFZW2 blend)",
    "flap_factor": "Charge motion flap factor (flb, KFZWLB1 / KFZWLB2 blend)",
    "maf": "Airflow (ml_w; kg/h in the logs, converted to g/s)",
    "iat": "Charge air temperature (tans)",
    "time": "Time (s)",
}

DEFAULT_PREP = {"align_timestamps": True, "hack_5120": False, "pressure_columns": []}

IGNITION = "Ignition knock"
BOOST_REFERENCE = ParamSpec(
    "boost_reference", "Boost measured from", "choice", "plgru", section=me7.BOOST, group="Pressure reference",
    choices=(("Base boost plgru_w, as the LDR does", "plgru"),
             ("Logged pu_w", "pu"),
             ("Ambient pressure setting", "ambient")),
    tip="MED9.1 looks KFLDIMX up with plsolr_w, the target above the base boost plgru_w (or above pu_w with "
        "CWLDIMX). The import says which one the logged plsolr_w matches.")
AUTO_AXIS_KFLDIMX = ParamSpec(
    "auto_axis_kfldimx", "Auto KFLDIMX axis from 0 above base boost", "bool", True, section=me7.BOOST,
    group="KFLDRL / KFLDIMX", enabled_when=("boost_reference", "plgru"),
    tip="KFLDIMX axis from 0 to the highest logged plsolr_w (99th percentile, rounded up to 50 hPa), even steps, "
        "as many points as the imported axis.")

PARAMS = [
    *me7.LOG_SPLIT,
    *me7.TRANSIENTS,
    *me7.MAPS,
    ParamSpec("knock_source", "Knock signal", "choice", "average", section=me7.GENERAL, group=IGNITION,
              choices=(("Average of all cylinders (wkrmv)", "average"),
                       ("Worst cylinder (dwkrz per cylinder)", "worst"))),
    ParamSpec("knock_step", "Timing step", "float", TIMING_STEP, section=me7.GENERAL, group=IGNITION, unit="deg",
              decimals=3, minimum=0.001, tip="Timing is removed in whole steps of this, rounding up."),
    ParamSpec("knock_min_pull", "Ignore an average pull below", "float", DEFAULT_MIN_PULL, section=me7.GENERAL,
              group=IGNITION, unit="deg", decimals=2, minimum=0,
              tip="Cells whose weighted average retard is under this keep their timing: the bilinear weighting "
                  "leaks a sliver of a knock event into the neighbouring cells."),
    ParamSpec("kffwl_copy", "KFFWL: the car's copy", "choice", "0", section=me7.GENERAL, group="Warm-up (KFFWL)",
              choices=tuple((f"KFFWL_{v}_A: {label}", v) for v, label in WARMUP_COPY_LABELS.items()),
              tip="The coding picks one of the six KFFWL copies by gearbox and fuel vapour pressure (FR VARLC); "
                  "only that one is corrected. _0_A for a manual gearbox."),
    ParamSpec("kffwl_load_max", "KFFWL: load up to", "float", 30.0, section=me7.GENERAL, group="Warm-up (KFFWL)",
              unit="%", decimals=0, minimum=0, maximum=200,
              tip="KFFWL holds the warm-up enrichment near idle; above this load the part-load offset KFFWLRL "
                  "mixes in. 0 = all loads."),
    BOOST_REFERENCE,
    replace(me7.PRESSURE_REFERENCE[1], tip="Relative boost with the ambient choice, and pu for KFVPDKSE when "
                                           "pu_w is not logged."),
    *me7.KFLDRL[:2], AUTO_AXIS_KFLDIMX, *me7.KFLDRL[2:],
    *me7.PID,
    replace(me7.MAF[0]),
    replace(me7.MAF[1], default=DISPLACEMENT_2_0_TFSI),
    replace(me7.MAF[2], label="Throttle (wdkba) at least"),
]


def _ignition_targets() -> list[TargetMap]:
    out = []
    for name in IGNITION_MAPS:
        for v in VARIANTS:
            key = f"{name.lower()}_{v}"
            out.append(TargetMap(f"{name}_{v}_A", f"rpm_{key}", f"load_{key}", f"base_{key}", "Ignition Timing"))
    return out


TARGET_MAPS = [
    TargetMap("KFPLGUB", "rpm_kfplgub", "ps_kfplgub", "base_kfplgub", "Boost Control"),
    TargetMap("KFLDIMX", "rpm_boost", "boost", "base_kfldimx", "Boost Control"),
    TargetMap("KFLDRL", "rpm_boost", "kfldrl_x", "base_kfldrl", "Boost Control"),
    TargetMap("KFLDRQ0", "rpm_kfldrq0", "x_kfldrq0", "base_kfldrq0", "Boost PID"),
    TargetMap("KFLDRQ1", "rpm_kfldrq1", "x_kfldrq1", "base_kfldrq1", "Boost PID"),
    TargetMap("KFLDRQ2", "rpm_kfldrq2", "x_kfldrq2", "base_kfldrq2", "Boost PID"),
    TargetMap("LDRQ1ST", "row_ldrq1st", "rpm_ldrq1st", "base_ldrq1st", "Boost PID"),
    TargetMap("LDRQ0S", "row_ldrq0s", "col_ldrq0s", "base_ldrq0s", "Boost PID"),
    TargetMap("KFVPDKSE", "rpm_kfvpdkse", "ratio_kfvpdkse", "base_kfvpdkse", "Throttle Handover"),
    TargetMap("KFLDHBN", "rpm_kfldhbn", "temp_kfldhbn", "base_kfldhbn", "Throttle Handover"),
    TargetMap("FKKVS", "rpm_fuel", "te", "base_fkkvs", "Fueling"),
    *[TargetMap(f"KFFWL_{v}_A", f"tmst_kffwl_{v}", f"tmot_kffwl_{v}", f"base_kffwl_{v}", "Warmup Enrichment")
      for v in WARMUP_VARIANTS],
    *_ignition_targets(),
    TargetMap("KFKHFM", "rpm_kfkhfm", "load_kfkhfm", "base_kfkhfm", "MAF Check"),
]


def complete_rows(data: pd.DataFrame, preset: Preset, channels: tuple[str, ...]) -> pd.DataFrame:
    """The rows where every named channel is logged and finite (none when one is not a column). The two
    logger sets log different channels, and a folder holding both gives NaN in the channels a file lacks."""
    names = [preset.var(ch) for ch in channels]
    if any(not n or n not in data.columns for n in names):
        return data.iloc[0:0]
    return data[np.isfinite(data[names].to_numpy(dtype=float)).all(axis=1)]


def wot_boost_rows(ctx: RunContext) -> pd.DataFrame:
    """The WOT rows with rpm, boost and duty: the boost set's rows of a mixed folder."""
    p = ctx.preset
    rows = complete_rows(ctx.logs.wot, p, ("rpm", "boost", "wgdc"))
    if not len(rows):
        raise ValueError(f"no WOT rows with {p.var('rpm')}, {p.var('boost')} and {p.var('wgdc')} (the boost set).")
    return rows


def _logged(data: pd.DataFrame, preset: Preset, channel: str) -> bool:
    name = preset.var(channel)
    return bool(name) and name in data.columns and bool(np.isfinite(data[name].to_numpy(dtype=float)).any())


# ---- generator wrappers -------------------------------------------------------


def _base_boost(ctx: RunContext):
    """KFPLGUB from the rows at 0 % duty (wastegate on its spring), wherever the throttle was."""
    p = ctx.preset
    rows = complete_rows(ctx.logs.full, p, ("rpm", "ps_w", "boost", "plgru", "wgdc"))
    if not len(rows):
        raise ValueError(f"no rows with {', '.join(p.var(c) for c in ('rpm', 'ps_w', 'boost', 'plgru', 'wgdc'))} "
                         "(the boost set).")
    return me7._on_sheet(generate_kfplgub(
        column(rows, p.var("rpm")), column(rows, p.var("ps_w")), column(rows, p.var("boost")),
        column(rows, p.var("plgru")), column(rows, p.var("wgdc")),
        axis_rpm=p.axis("rpm_kfplgub"), axis_ps=p.axis("ps_kfplgub"), base_map=p.base_map("base_kfplgub"),
        min_samples=float(ctx.p("min_samples_base_wg", 1)), messages=ctx.messages,
    ), "Boost")


def plgru_after(ctx: RunContext, data: pd.DataFrame) -> tuple[np.ndarray, bool]:
    """Each row's base boost once the corrected KFPLGUB is in: the logged plgru_w plus the KFPLGUB
    correction at the row's rpm and ps (none where ps_w is not logged). Returns ``(plgru, moved)``."""
    p = ctx.preset
    plgru = column(data, p.var("plgru"))
    dev = ctx.map("kfplgub_dev")
    if dev is None or not _logged(data, p, "ps_w") or not np.isfinite(dev.values).any():
        return plgru, False
    shift = grid_lookup(np.nan_to_num(dev.values, nan=0.0), dev.y_axis, dev.x_axis,
                        column(data, p.var("rpm")), column(data, p.var("ps_w")))
    return plgru + np.nan_to_num(shift, nan=0.0), True


def _boost(ctx: RunContext):
    """KFLDIMX / KFLDRL with the boost measured from the logged base boost plgru_w (the LDR's own
    reference), from pu_w or from the ambient setting."""
    p = ctx.preset
    msgs = ctx.messages
    data = wot_boost_rows(ctx)
    reference = str(ctx.p("boost_reference", "plgru"))
    if reference == "pu":
        if _logged(data, p, "pu"):
            return me7._boost(ctx, data=complete_rows(data, p, ("pu",)), reference_column=p.var("pu"),
                              reference_label="Target above pu (hPa)")
        msgs.append("KFLDRL: pu_w is not logged, boost measured from the ambient setting.")
        return me7._boost(ctx, data=data)
    if reference == "ambient" or not _logged(data, p, "plgru"):
        if reference != "ambient":
            msgs.append("KFLDRL: plgru_w is not logged, boost measured from the ambient setting instead of the base "
                        "boost; the LDR of this ECU works above the base boost, so log plgru_w (boost set).")
        return me7._boost(ctx, data=data)
    data = complete_rows(data, p, ("plgru",)).copy()
    plgru, moved = plgru_after(ctx, data)
    data[PLGRU_COLUMN] = plgru
    blocks, axis_boost = [], None
    imported = p.axis("boost")
    if bool(ctx.p("auto_axis_kfldimx", True)):
        if _logged(data, p, "boost_target") and (moved or not _logged(data, p, "plsolr")):
            above = column(data, p.var("boost_target")) - plgru
            source = "plsol_w - plgru_w" + (" (moved to the new KFPLGUB)" if moved else "")
        elif _logged(data, p, "plsolr"):
            above, source = column(data, p.var("plsolr")), "the logged plsolr_w"
        else:
            above, source = None, ""
        if above is not None:
            axis_boost = kfldimx_axis(above, imported.size if imported is not None else 8)
        if axis_boost is not None:
            msgs.append(f"Auto axis KFLDIMX: 0 to {axis_boost[-1]:g} hPa above base boost, from {source}: "
                        f"{', '.join(f'{a:g}' for a in axis_boost)}.")
            blocks.append(axis_block("boost_axis_kfldimx", "KFLDIMX axis, hPa above base boost (paste into WinOLS)",
                                     axis_boost, "hPa"))
    msgs.append("KFLDIMX / KFLDRL: boost measured from the base boost, "
                + (f"the logged plgru_w moved to the new KFPLGUB (median {np.median(plgru - column(data, p.var('plgru'))):+.0f}"
                   " hPa)" if moved else "the logged plgru_w")
                + " (MED9.1 looks KFLDIMX up with plsolr = plsol - plgru).")
    return me7._boost(ctx, data=data, reference_column=PLGRU_COLUMN,
                      reference_label="Target above base boost plgru (hPa)", axis_boost=axis_boost, blocks=blocks)


def _pid(ctx: RunContext):
    """The ME7 PID scaling on the WOT rows of the boost set."""
    logs = copy.copy(ctx.logs)
    logs.wot = wot_boost_rows(ctx)
    return me7._pid(replace(ctx, logs=logs))


def kfldhbn_at(ctx: RunContext, data: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, float] | None:
    """KFLDHBN (max compressor pressure ratio, rpm by charge temperature) read at the median logged
    tans of ``data``: ``(rpm axis, ratio per rpm, temperature)``; None when it is not imported."""
    p = ctx.preset
    axis_rpm, axis_temp, hbn = p.axis("rpm_kfldhbn"), p.axis("temp_kfldhbn"), p.base_map("base_kfldhbn")
    if axis_rpm is None or axis_temp is None or hbn is None:
        return None
    iat = column(data, p.var("iat")) if _logged(data, p, "iat") else np.array([])
    iat = iat[np.isfinite(iat)]
    temp = float(np.median(iat)) if iat.size else 20.0
    hbn = np.atleast_2d(np.asarray(hbn, dtype=float))
    axis_temp = np.asarray(axis_temp, dtype=float).ravel()
    ratio = np.array([np.interp(temp, axis_temp, row) for row in hbn])
    return np.asarray(axis_rpm, dtype=float).ravel(), ratio, temp


def _kfvpdkse(ctx: RunContext):
    """KFVPDKSE from the 0 % duty pull on the axis the ECU defines with the logged plgru_w and
    plxs = KFLDHBN x pu_w."""
    p = ctx.preset
    msgs = ctx.messages
    data = wot_boost_rows(ctx)
    hbn = kfldhbn_at(ctx, data)
    if hbn is None:
        raise ValueError("KFVPDKSE needs KFLDHBN (the highest target boost) from the import.")
    hbn_rpm, hbn_ratio, temp = hbn
    msgs.append(f"KFVPDKSE: KFLDHBN read at {temp:.0f} C, the median charge temperature (tans) of the WOT rows: "
                f"{hbn_ratio.min():.3f} to {hbn_ratio.max():.3f}.")
    pu = float(ctx.p("ambient_pressure", 1000))
    if _logged(data, p, "pu"):
        logged = column(data, p.var("pu"))
        pu = float(np.median(logged[np.isfinite(logged)]))
        msgs.append(f"KFVPDKSE: pu {pu:.0f} hPa, the median logged pu_w.")
    axis_rpm = np.asarray(p.axis("rpm_kfvpdkse"), dtype=float).ravel()
    plgru = None
    if _logged(data, p, "plgru"):
        rows = complete_rows(data, p, ("plgru",))
        row_plgru, moved = plgru_after(ctx, rows)
        ecu, _ = linear_1d(column(rows, p.var("rpm")), row_plgru, axis_rpm, 1.0)
        ok = np.isfinite(ecu)
        if ok.sum() >= 2:
            plgru = np.interp(axis_rpm, axis_rpm[ok], ecu[ok])
            msgs.append(f"KFVPDKSE: the ECU's base boost from the logged plgru_w at WOT"
                        + (", moved to the new KFPLGUB" if moved else "")
                        + f", {plgru.min():.0f} to {plgru.max():.0f} hPa.")
    return me7._on_sheet(generate_kfvpdkse(
        data, p.vars, min_samples=float(ctx.p("min_samples_base_wg", 1)), ambient_pressure=pu,
        axis_rpm=axis_rpm, axis_ratio=p.axis("ratio_kfvpdkse"), max_ratio_curves=[(hbn_rpm, hbn_ratio)],
        plgru=plgru, messages=msgs,
    ), "Boost")


def _fuel(ctx: RunContext):
    """FKKVS correction (%) and the corrected FKKVS: the file's factor x (1 + correction)."""
    p = ctx.preset
    data = complete_rows(ctx.logs.hot, p, ("rpm", "inj", "stft", "ltft"))
    maps = generate_fkkvs(data, p.vars, min_samples=float(ctx.p("min_samples", 1)),
                          trim_format=str(ctx.p("trim_format", "lambda")),
                          axis_rpm=p.axis("rpm_fuel"), axis_te=p.axis("te"), messages=ctx.messages)
    base = p.base_map("base_fkkvs")
    trim = maps[0]
    if base is not None and np.shape(base) == np.shape(trim.values):
        corrected = np.asarray(base, dtype=float) * (1.0 + np.asarray(trim.values, dtype=float) / 100.0)
        maps.append(CalibrationMap("fkkvs_corrected", "FKKVS corrected: file x (1 + correction) (paste into WinOLS)",
                                   corrected, trim.x_axis, trim.y_axis))
        ctx.messages.append("FKKVS: after pasting, clear the fuel trim adaptation (fra_w, rka_w) before the next logs.")
    return me7._on_sheet(maps, "Fueling")


def _warmup(ctx: RunContext):
    """KFFWL from the warm-up trims near idle, on the copy the car's coding runs (setting)."""
    p = ctx.preset
    need = ("rpm", "load", "tmot", "tmst", "stft", "ltft")
    v = str(ctx.p("kffwl_copy", "0"))
    if v not in WARMUP_COPY_LABELS:
        raise ValueError(f"KFFWL copy {v!r} is not one of _0_A to _5_A.")
    base, a_tmst, a_tmot = p.base_map(f"base_kffwl_{v}"), p.axis(f"tmst_kffwl_{v}"), p.axis(f"tmot_kffwl_{v}")
    if base is None or a_tmst is None or a_tmot is None:
        raise ValueError(f"KFFWL_{v}_A, the copy set for this car, is not imported.")
    copies = [WarmupCopy(f"KFFWL_{v}_A", np.asarray(base, dtype=float), np.asarray(a_tmst, dtype=float).ravel(),
                         np.asarray(a_tmot, dtype=float).ravel())]
    ctx.messages.append(f"KFFWL: correcting KFFWL_{v}_A ({WARMUP_COPY_LABELS[v]}); the other copies are left alone.")
    warm = complete_rows(ctx.logs.warmup, p, need)
    if not len(warm):
        raise ValueError(f"no warm-up rows with {', '.join(p.var(c) for c in need)} (the fuel + ignition set, "
                         "logged from a cold start).")
    return me7._on_sheet(generate_kffwl(
        warm, complete_rows(ctx.logs.hot, p, ("rpm", "load", "stft", "ltft")),
        p.vars, copies=copies, trim_format=str(ctx.p("trim_format", "lambda")),
        load_max=float(ctx.p("kffwl_load_max", 30)), hot_temp=float(ctx.p("temp_max", 80)),
        min_samples=float(ctx.p("min_samples", 1)), messages=ctx.messages,
    ), "Fueling")


def _ignition(ctx: RunContext):
    """Knock removal on KFZW, KFZW2, KFZWLB1 and KFZWLB2, split by fwnwe and flb as the ECU blends them."""
    p = ctx.preset
    data = complete_rows(ctx.logs.full, p, ("rpm", "load", "knock"))
    copies = {}
    for name in IGNITION_MAPS:
        for v in VARIANTS:
            key = f"{name.lower()}_{v}"
            base, a_rpm, a_load = p.base_map(f"base_{key}"), p.axis(f"rpm_{key}"), p.axis(f"load_{key}")
            if base is not None and a_rpm is not None and a_load is not None:
                copies.setdefault(name, []).append(MapCopy(f"{name}_{v}_A", np.asarray(base, dtype=float),
                                                           np.asarray(a_rpm, dtype=float).ravel(),
                                                           np.asarray(a_load, dtype=float).ravel()))
    cam = column(data, p.var("cam_factor")) if p.var("cam_factor") in data.columns else None
    flap = column(data, p.var("flap_factor")) if p.var("flap_factor") in data.columns else None
    ctx.messages.append(f"Ignition: {len(data)} rows with rpm, load and knock.")
    return me7._on_sheet(generate_blended_knock_removal(
        column(data, p.var("rpm")), column(data, p.var("load")), column(data, p.var("knock")), cam=cam, flap=flap,
        maps=copies, min_samples=float(ctx.p("min_samples", 1)), step=float(ctx.p("knock_step", TIMING_STEP)),
        min_pull=float(ctx.p("knock_min_pull", DEFAULT_MIN_PULL)), messages=ctx.messages,
    ), "Ignition")


def _maf_check(ctx: RunContext):
    """ml_w against the airflow at the reference VE on the KFKHFM grid, rows with the throttle (wdkba)
    wide open, the pressure before the throttle as the charge pressure. Information only."""
    p = ctx.preset
    v = dict(p.vars)
    v["pedal"] = p.var("throttle") or v["pedal"]
    data = complete_rows(ctx.logs.full, p, ("rpm", "load", "boost", "maf", "iat", "throttle"))
    return me7._on_sheet(generate_maf_check(
        data, v, axis_rpm=p.axis("rpm_kfkhfm"), axis_load=p.axis("load_kfkhfm"), base_map=p.base_map("base_kfkhfm"),
        displacement_cc=float(ctx.p("maf_displacement", DISPLACEMENT_2_0_TFSI)),
        ve_pct=float(ctx.p("maf_ve", DEFAULT_VE)), min_throttle=float(ctx.p("maf_min_throttle", DEFAULT_MIN_THROTTLE)),
        min_samples=float(ctx.p("min_samples", 1)), messages=ctx.messages,
    ), "Airflow")


# ---- ingest check -------------------------------------------------------------

REFERENCE_TOLERANCE_HPA = 15.0
"""plsolr_w matching plsol_w minus a reference within this (median) is taken as computed from it."""


def boost_reference_check(logs: SplitLogs, preset: Preset) -> list[str]:
    """Which pressure the ECU subtracts for plsolr_w: plgru_w or pu_w. A note when it agrees with the
    setting, a warning when it does not."""
    d = logs.full
    names = {k: preset.var(k) for k in ("plsolr", "boost_target", "plgru", "pu")}
    if not len(d) or any(not n or n not in d.columns for n in names.values()):
        return []
    rows = complete_rows(d, preset, tuple(names))
    rows = rows[rows[names["plsolr"]] > 0]
    if len(rows) < 10:
        return []
    target, plsolr = column(rows, names["boost_target"]), column(rows, names["plsolr"])
    err = {ref: float(np.median(np.abs(plsolr - (target - column(rows, names[ref]))))) for ref in ("plgru", "pu")}
    best = min(err, key=err.get)
    if err[best] > REFERENCE_TOLERANCE_HPA:
        logs.messages.append(f"  plsolr_w matches neither plsol_w - plgru_w (median {err['plgru']:.0f} hPa off) nor "
                             f"plsol_w - pu_w ({err['pu']:.0f} hPa off) in the {len(rows)} rows with a boost target.")
        return []
    setting = str(preset.params.get("boost_reference", "plgru"))
    logs.messages.append(f"  plsolr_w = plsol_w - {names[best]} in the logs (median {err[best]:.0f} hPa off, "
                         f"{len(rows)} rows); the other reference is {err['pu' if best == 'plgru' else 'plgru']:.0f} "
                         "hPa off.")
    if setting != best:
        return [f"The ECU computes plsolr_w = plsol_w - {names[best]}, but 'Boost measured from' is set to "
                f"'{setting}': set it to {best} so KFLDIMX and KFLDRL are measured the way the ECU looks them up."]
    return []


# ---- family -------------------------------------------------------------------

GENERATORS = [
    GeneratorSpec("base_boost", "Base Boost (KFPLGUB from the rows at 0 % duty)", ("full",),
                  ("rpm_kfplgub", "ps_kfplgub"), _base_boost, required_base_maps=("base_kfplgub",)),
    GeneratorSpec("boost", "Boost Control (KFLDIMX / KFLDRL)", ("wot",), ("rpm_boost", "boost", "kfldrl_x"), _boost),
    GeneratorSpec("pid", "Boost PID (KFLDRQ0 / Q1 / Q2 / LDRQ1ST on the KFLDRL axis)", ("wot",),
                  ("rpm_boost", "kfldrl_x", "rpm_kfldrq0", "x_kfldrq0"), _pid, required_base_maps=("base_kfldrq0",)),
    GeneratorSpec("kfvpdkse", "Throttle Handover (KFVPDKSE from the 0 % duty pull, KFLDHBN)", ("wot",),
                  ("rpm_kfvpdkse", "ratio_kfvpdkse", "rpm_kfldhbn"), _kfvpdkse, required_base_maps=("base_kfldhbn",)),
    GeneratorSpec("fuel", "Fuel Trim (FKKVS on teofax_w)", ("hot",), ("rpm_fuel", "te"), _fuel),
    GeneratorSpec("warmup", "Warmup Enrichment (KFFWL near idle, by tmot and tmst, the car's copy)", ("warmup",),
                  (tuple(f"tmst_kffwl_{v}" for v in WARMUP_VARIANTS),), _warmup),
    GeneratorSpec("ignition", "Ignition Knock (KFZW / KFZW2 / KFZWLB1 / KFZWLB2, split by fwnwe and flb)", ("full",),
                  (("rpm_kfzw_0", "rpm_kfzw_1", "rpm_kfzw_2"),), _ignition),
    GeneratorSpec("maf", "MAF Check (ml_w vs reference VE, KFKHFM axes, information only)", ("full",),
                  ("rpm_kfkhfm", "load_kfkhfm"), _maf_check),
]

OPENPORT_LOGS = LogSource(
    "openport", "OpenPort RAM logger CSV (name [unit] headers, time_s)",
    reader=read_openport_csv, hooks=(knock_from_cylinders, me7.airflow_to_grams),
)

BOSCH_MED91 = Family(
    key="bosch_med91",
    display_name="Bosch MED9.1 (VAG 2.0 TFSI)",
    default_vars=DEFAULT_VARS,
    var_labels=VAR_LABELS,
    params=PARAMS,
    target_maps=TARGET_MAPS,
    log_sources=[OPENPORT_LOGS],
    generators=GENERATORS,
    ingest_checks=[boost_reference_check, wastegate_never_driven],
    default_prep=DEFAULT_PREP,
    show_pressure_hack=False,
    excel_sheet="Boost",
    excel_default_name="MED91_Tuning_Maps.xlsx",
)

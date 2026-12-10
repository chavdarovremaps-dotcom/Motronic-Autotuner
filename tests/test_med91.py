"""Bosch MED9.1 family: the OpenPort logger CSV, the ignition knock split by fwnwe / flb, the boost
reference check and the generators on a synthetic drive logged with the two logger sets."""

from pathlib import Path

import numpy as np
import pytest

from motronic_autotuner.core.openport import read_openport_csv, split_name_unit
from motronic_autotuner.families.bosch_med91 import BOSCH_MED91, boost_reference_check
from motronic_autotuner.generators.ignition_blend import MapCopy, blend_weights, generate_blended_knock_removal

EXPORT = Path(r"D:\Repos\openport-obd-logger\VAG MED9.1.5"
              r"\WinOLS(DESKTOP-8KSIS5R_103509.ols (Original) 400862 csnone  ).bin.csv")

UNITS = {"nmot_w": "1/min", "wped_w": "% PED", "wdkba": "%DK", "rl_w": "%", "pvdks_w": "hPa", "ps_w": "hPa",
         "pu_w": "hPa", "plsol_w": "hPa", "plsolr_w": "hPa", "plgru_w": "hPa", "ldtvm": "%TV", "tans": "C",
         "tmot": "C", "tmst": "C", "ml_w": "kg/h", "wkrmv": "Grad KW", "teofax_w": "ms", "frm_w": "-", "fra_w": "-",
         "fwnwe": "-", "flb": "-", "dwkrz[0]": "Grad KW", "dwkrz[1]": "Grad KW", "dwkrz[2]": "Grad KW",
         "dwkrz[3]": "Grad KW"}
BOOST_SET = ["nmot_w", "wped_w", "wdkba", "rl_w", "pvdks_w", "ps_w", "pu_w", "plsol_w", "plsolr_w", "plgru_w",
             "ldtvm", "tans", "tmot", "ml_w", "wkrmv"]
FUEL_SET = ["nmot_w", "wped_w", "wdkba", "rl_w", "ps_w", "pvdks_w", "tmot", "tmst", "tans", "teofax_w", "frm_w",
            "fra_w", "wkrmv", "dwkrz[0]", "dwkrz[1]", "dwkrz[2]", "dwkrz[3]", "fwnwe", "flb"]

RPM16 = np.array([1000, 1250, 1500, 1750, 2000, 2250, 2500, 2750, 3000, 3500, 4000, 4500, 5000, 5500, 6000, 6500.0])
LOAD12 = np.array([10, 20, 35, 50, 65, 80, 95, 110, 125, 140, 155, 170.0])
PU = 980.0


def write_log(path, rows: list[dict], channels: list[str], dt=0.03):
    head = ["time_s"] + [f"{c} [{UNITS[c]}]" for c in channels]
    lines = [",".join(head)]
    for i, r in enumerate(rows):
        lines.append(",".join([f"{i * dt:.3f}"] + [f"{r[c]:.4f}" for c in channels]))
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def spring(rpm):
    """Base boost of the 0 % pull, hPa abs."""
    return np.clip(PU + 40 + (rpm - 1500) * 0.2, PU + 40, PU + 500)


ECU_PLGRU_LOW = 40.0
"""The ECU's plgru_w at full throttle sits this far under the real spring boost (KFPLGUB too low)."""


def boost_rows():
    """Three WOT pulls 2000..6000 rpm at 0, 40 and 80 % duty, 500 rpm/s, cruise rows between them
    (2000 rpm, ps 500 hPa, 0 % duty, 10 hPa more before the throttle than the ECU's plgru_w)."""
    rows = []
    for duty in (0.0, 40.0, 80.0):
        for rpm in np.arange(2000, 6000, 15.0):
            plgru = float(spring(rpm)) - ECU_PLGRU_LOW
            boost = float(spring(rpm)) + duty * 12.0
            target = plgru + 700.0
            rows.append({"nmot_w": rpm, "wped_w": 100.0, "wdkba": 99.0, "rl_w": 60 + boost / 20, "pvdks_w": boost,
                         "ps_w": boost - 30, "pu_w": PU, "plsol_w": target, "plsolr_w": target - plgru,
                         "plgru_w": plgru, "ldtvm": duty, "tans": 35.0, "tmot": 90.0, "ml_w": 3.6 * rpm / 30,
                         "wkrmv": 0.0})
        for _ in range(60):  # back to cruise, pedal released (the first row is a transient, then not WOT)
            rows.append({"nmot_w": 2000.0, "wped_w": 15.0, "wdkba": 15.0, "rl_w": 30.0, "pvdks_w": PU + 20,
                         "ps_w": 500.0, "pu_w": PU, "plsol_w": 500.0, "plsolr_w": 0.0, "plgru_w": PU + 10,
                         "ldtvm": 0.0, "tans": 35.0, "tmot": 90.0, "ml_w": 20.0, "wkrmv": 0.0})
    return rows


def fuel_rows():
    """Cruise at 90 C, 20 % pedal, rpm and injection time ramping; trims +3 %; knock of 1.5 deg
    around 3000 rpm / 95 % load with the cam fully on, the flap off."""
    rows = []
    for rpm in np.arange(1500, 4500, 10.0):
        knock = 1.5 if 2900 <= rpm <= 3100 else 0.0
        rows.append({"nmot_w": rpm, "wped_w": 20.0, "wdkba": 15.0, "rl_w": 95.0, "ps_w": 600.0, "pvdks_w": 1000.0,
                     "tmot": 90.0, "tmst": 20.0, "tans": 30.0, "teofax_w": 1.0 + rpm / 1500, "frm_w": 1.03,
                     "fra_w": 1.0, "wkrmv": knock, "dwkrz[0]": knock, "dwkrz[1]": 0.0, "dwkrz[2]": 0.0,
                     "dwkrz[3]": 0.0, "fwnwe": 1.0, "flb": 0.0})
    return rows


def coldstart_rows():
    """A start at 20 C idling (800 rpm, 20 % load) while tmot climbs to 79 C with the trims at +5 %, then
    idling hot at +1 % (the base fueling error the warm-up correction takes off)."""
    rows = []
    idle = {"nmot_w": 800.0, "wped_w": 0.0, "wdkba": 3.0, "rl_w": 20.0, "ps_w": 300.0, "pvdks_w": PU, "tmst": 20.0,
            "tans": 25.0, "teofax_w": 0.9, "fra_w": 1.0, "wkrmv": 0.0, "dwkrz[0]": 0.0, "dwkrz[1]": 0.0,
            "dwkrz[2]": 0.0, "dwkrz[3]": 0.0, "fwnwe": 0.0, "flb": 0.0}
    for tmot in np.linspace(20, 79, 600):
        rows.append({**idle, "tmot": float(tmot), "frm_w": 1.05})
    for _ in range(300):
        rows.append({**idle, "tmot": 90.0, "frm_w": 1.01})
    return rows


TEMP12 = np.array([-35.25, -30, -24.75, -20.25, -9.75, 0, 9.75, 20.25, 39.75, 60, 90, 110.25])
KFFWL_COPIES = {"0": 0.10, "1": 0.15, "2": 0.12, "3": 0.15, "4": 0.10, "5": 0.15}
PLGUB_RPM = np.array([1000, 1520, 2000, 3000, 4000, 5000, 6000, 6520.0])
PLGUB_PS = np.array([350, 500, 650, 800, 950, 1100, 1250, 1400.0])


def make_preset():
    p = BOSCH_MED91.default_preset()
    a = p.axes
    a["rpm_boost"], a["boost"] = RPM16, np.array([100, 300, 400, 500, 600, 700, 800, 1000.0])
    a["kfldrl_x"] = np.array([0, 20, 30, 40, 50, 60, 70, 80, 90, 95.0])
    p.base_maps["base_kfldrl"] = np.tile(a["kfldrl_x"], (16, 1))
    p.base_maps["base_kfldimx"] = np.full((16, 8), 50.0)
    for q in ("kfldrq0", "kfldrq1", "kfldrq2"):
        a[f"rpm_{q}"], a[f"x_{q}"] = RPM16, np.array([100, 200, 400, 700.0])
        p.base_maps[f"base_{q}"] = np.full((16, 4), 10.0)
    a["row_ldrq1st"], a["rpm_ldrq1st"], p.base_maps["base_ldrq1st"] = np.array([0.0]), RPM16, np.full((1, 16), 0.5)
    a["row_ldrq0s"], a["col_ldrq0s"], p.base_maps["base_ldrq0s"] = np.array([0.0]), np.array([0.0]), np.array([[0.8]])
    a["rpm_kfvpdkse"] = np.array([1000, 1520, 2000, 2520, 3000, 3520, 4000, 4520, 5000, 5520, 6000, 6520.0])
    a["ratio_kfvpdkse"] = np.array([0.34, 0.38, 0.42, 0.47, 0.52, 0.57, 0.62, 0.65])
    a["rpm_kfldhbn"] = np.array([1520, 2000, 3000, 4000, 5000, 5520, 6000, 6720.0])
    a["temp_kfldhbn"] = np.array([-20, 0, 20, 40, 60, 80, 100, 120.0])
    p.base_maps["base_kfldhbn"] = np.tile(np.array([2.5, 2.36, 2.2, 2.09, 2.0, 2.0, 2.0, 2.0]), (8, 1))
    a["rpm_fuel"] = np.array([700, 1000, 1500, 2000, 3000, 4000, 5000, 6000.0])
    a["te"] = np.array([0.4, 0.7, 1.0, 1.5, 2.0, 3.0, 4.5, 6.0])
    p.base_maps["base_fkkvs"] = np.full((8, 8), 1.1)
    for name in ("kfzw", "kfzw2", "kfzwlb1", "kfzwlb2"):
        for v in ("0", "1", "2"):
            a[f"rpm_{name}_{v}"], a[f"load_{name}_{v}"] = RPM16, LOAD12
            p.base_maps[f"base_{name}_{v}"] = np.full((16, 12), 20.25)
    a["rpm_kfplgub"], a["ps_kfplgub"] = PLGUB_RPM, PLGUB_PS
    p.base_maps["base_kfplgub"] = np.full((8, 8), 1000.0)
    for v, value in KFFWL_COPIES.items():
        a[f"tmst_kffwl_{v}"], a[f"tmot_kffwl_{v}"] = TEMP12, TEMP12
        p.base_maps[f"base_kffwl_{v}"] = np.full((12, 12), value)
    return p


def test_header_name_and_unit():
    assert split_name_unit("nmot_w [1/min]") == ("nmot_w", "1/min")
    assert split_name_unit("dwkrz[0] [Grad KW]") == ("dwkrz[0]", "Grad KW")
    assert split_name_unit("time_s") == ("time_s", "")
    assert split_name_unit("dwkrz[0]") == ("dwkrz[0]", "")


def test_reader_strips_units_and_keeps_them(tmp_path):
    write_log(tmp_path / "a.csv", fuel_rows()[:20], FUEL_SET)
    df = read_openport_csv(tmp_path / "a.csv")
    assert list(df.columns) == ["time_s"] + FUEL_SET
    assert df.attrs["units"]["dwkrz[0]"] == "Grad KW" and df.attrs["units"]["time_s"] == "s"
    assert df["nmot_w"].iloc[0] == 1500


def test_blend_weights_follow_zwgru():
    w, unknown = blend_weights(np.array([0.0, 1.0, 0.25, np.nan]), np.array([0.0, 0.0, 0.5, 0.0]), 4)
    assert unknown == 1
    assert w["KFZW"][:3] == pytest.approx([1.0, 0.0, 0.375])
    assert w["KFZW2"][:3] == pytest.approx([0.0, 1.0, 0.125])
    assert w["KFZWLB1"][:3] == pytest.approx([0.0, 0.0, 0.375])
    assert w["KFZWLB2"][:3] == pytest.approx([0.0, 0.0, 0.125])
    assert all(w[n][3] == 1.0 for n in w)     # no factors: knock on every map


def _copies(values=20.25):
    return [MapCopy(f"X_{v}_A", np.full((16, 12), values), RPM16, LOAD12) for v in "012"]


def test_knock_goes_to_the_map_that_ran():
    rpm = np.full(50, 3000.0)
    load = np.full(50, 95.0)
    knock = np.full(50, 1.5)
    msgs = []
    out = generate_blended_knock_removal(rpm, load, knock, cam=np.ones(50), flap=np.zeros(50),
                                         maps={"KFZW": _copies(), "KFZW2": _copies()}, min_samples=1, step=0.75,
                                         min_pull=0.1, messages=msgs)
    by = {m.key: m for m in out}
    assert "kfzw_corrected" not in by                      # cam fully on: KFZW never ran
    r, c = list(RPM16).index(3000), list(LOAD12).index(95)
    assert by["kfzw2_removal"].values[r, c] == 1.5
    assert by["kfzw2_corrected"].values[r, c] == 20.25 - 1.5
    assert (by["kfzw2_removal"].values > 0).sum() == 1
    assert "identical in the file, one block for all" in " ".join(msgs)


def test_copies_that_differ_get_a_block_each():
    copies = _copies()
    copies[2] = MapCopy("X_2_A", np.full((16, 12), 18.0), RPM16, LOAD12)
    out = generate_blended_knock_removal(np.full(5, 3000.0), np.full(5, 95.0), np.full(5, 0.75), cam=None, flap=None,
                                         maps={"KFZW": copies}, min_samples=1, step=0.75, min_pull=0.1)
    keys = [m.key for m in out]
    assert "kfzw_x_0_a_corrected" in keys and "kfzw_x_2_a_corrected" in keys
    assert next(m for m in out if m.key == "kfzw_x_2_a_corrected").values.min() == 18.0 - 0.75


def test_drive_with_both_sets_in_one_folder(tmp_path):
    write_log(tmp_path / "med91_boost.csv", boost_rows(), BOOST_SET)
    write_log(tmp_path / "med91_fuel.csv", fuel_rows(), FUEL_SET)
    write_log(tmp_path / "med91_start.csv", coldstart_rows(), FUEL_SET)
    p = make_preset()
    logs = BOSCH_MED91.ingest(tmp_path, p)
    assert len(logs.wot) > 500 and len(logs.hot) > 800
    assert any("plsolr_w = plsol_w - plgru_w" in m for m in logs.messages)
    assert logs.warnings == []
    assert logs.full["ml_w"].max() == pytest.approx(6000 / 30, rel=0.01)   # kg/h -> g/s

    res = BOSCH_MED91.run_all(p, logs)
    status = {r.name: r.status for r in res.rows}
    assert not [s for s in status.values() if s.startswith("Error")], status
    by = {m.key: m for m in res.maps}

    # FKKVS: only the fuel set's rows, +3 % from frm_w 1.03
    trim = by["fkkvs"].values
    assert np.nanmax(trim) == pytest.approx(3.0, abs=0.01)
    assert by["fkkvs_corrected"].values.max() == pytest.approx(1.1 * 1.03, abs=1e-6)

    # ignition: the knock was logged with the cam on, so KFZW2 takes it, in all three copies at once
    assert "kfzw2_corrected" in by and "kfzw_corrected" not in by
    r, c = list(RPM16).index(3000), list(LOAD12).index(95)
    removal = by["kfzw2_removal"].values
    assert 0 < removal[r, c] <= 1.5 and removal[r, c] % 0.75 == 0    # the cell also averages knock-free rows
    assert by["kfzw2_corrected"].values[r, c] == 20.25 - removal[r, c]
    assert by["kfzw2_corrected"].values[0, 0] == 20.25

    # KFPLGUB: the spring boost is 40 hPa over the ECU's plgru_w at full throttle, 10 hPa when cruising
    dev = by["kfplgub_dev"].values
    assert np.nanmax(dev) == pytest.approx(ECU_PLGRU_LOW, abs=0.5)
    assert dev[list(PLGUB_RPM).index(2000), list(PLGUB_PS).index(500)] == pytest.approx(10, abs=0.5)
    assert np.allclose(by["kfplgub"].values, 1000 + np.nan_to_num(dev))

    # boost: measured above plgru_w moved to the new KFPLGUB, KFLDIMX axis from plsol_w minus it
    assert "kfldrl" in by and "boost_axis_kfldimx" in by
    assert by["boost_axis_kfldimx"].values[-1] == pytest.approx(700, abs=50)
    assert any("the logged plgru_w moved to the new KFPLGUB" in m for m in res.messages)

    # KFFWL: +5 % while warming up against +1 % hot is +4 %, on the manual gearbox's copy _0_A only
    err = by["kffwl_error"].values
    row, col = list(TEMP12).index(20.25), list(TEMP12).index(39.75)
    assert err[row, col] == pytest.approx(4.0, abs=1e-6)
    assert np.isnan(err[:, TEMP12 >= 80]).all()
    assert by["kffwl"].title.startswith("KFFWL_0_A corrected")
    assert by["kffwl"].values[row, col] == pytest.approx(1.10 * 1.04 - 1) and by["kffwl"].values[0, 0] == 0.10
    assert not [k for k in by if k.startswith("kffwl_kffwl")]

    # another coding: the copy set in the settings
    p.params["kffwl_copy"] = "2"
    by = {m.key: m for m in BOSCH_MED91.run_all(p, logs).maps}
    assert by["kffwl"].title.startswith("KFFWL_2_A corrected")
    assert by["kffwl"].values[row, col] == pytest.approx(1.12 * 1.04 - 1)

    # KFVPDKSE on the logged plgru_w and KFLDHBN at the pulls' 35 C
    k = by["kfvpdkse"].values
    assert ((k >= 0.95) & (k <= 1.0)).all()
    assert any("KFLDHBN read at 35 C" in m for m in res.messages)


def test_reference_check_warns_when_the_setting_disagrees(tmp_path):
    write_log(tmp_path / "med91_boost.csv", boost_rows(), BOOST_SET)
    p = make_preset()
    p.params["boost_reference"] = "pu"
    logs = BOSCH_MED91.ingest(tmp_path, p)
    assert len(logs.warnings) == 1 and "plsol_w - plgru_w" in logs.warnings[0]
    assert boost_reference_check(logs, p)


@pytest.mark.skipif(not EXPORT.exists(), reason="the 400862 WinOLS export is not on this machine")
def test_stock_leon_cupra_export_imports_every_map():
    p = BOSCH_MED91.default_preset()
    p.files["winols_csv"] = str(EXPORT)
    r = BOSCH_MED91.import_maps(p)
    assert r.missing == [] and r.loaded == len(BOSCH_MED91.target_maps)
    for name in ("kfzw", "kfzw2", "kfzwlb1", "kfzwlb2"):
        assert np.array_equal(r.base_maps[f"base_{name}_0"], r.base_maps[f"base_{name}_1"])
        assert np.array_equal(r.base_maps[f"base_{name}_0"], r.base_maps[f"base_{name}_2"])
    assert r.axes["rpm_kfzw_0"][0] == 500 and r.axes["rpm_boost"].size == 16
    assert r.base_maps["base_kfzw_0"][0, 0] == 20.25
    assert np.abs(r.base_maps["base_kfzw2_0"] - r.base_maps["base_kfzw_0"]).max() == 4.5
    # KFFWL rows tmst, columns tmot: no enrichment once hot (tmot 90 up) nor after a warm start (tmst 60 up)
    kffwl = r.base_maps["base_kffwl_0"]
    assert r.axes["tmot_kffwl_0"][-2] == 90 and r.axes["tmst_kffwl_0"][9] == 60
    assert (kffwl[:, -2:] == 0).all() and (kffwl[9:, :] == 0).all() and kffwl[0, 0] == pytest.approx(0.219, abs=1e-3)
    assert (np.diff(kffwl[0]) <= 0).all()
    assert r.axes["rpm_kfplgub"].size == 8 and r.axes["ps_kfplgub"].tolist()[0] == 350

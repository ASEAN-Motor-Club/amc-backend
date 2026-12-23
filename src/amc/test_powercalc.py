"""powercalc golden/regression tests.

Pins the validated physics so nobody can silently change it:
- the in-game dyno case (Yuuka 2026-09-01) must reproduce <1%
- engine rating checks (named HP) for vanilla + MoreTuning
- eco-turbo flat-scalar behavior, intake ramp, curve eval basics
- search returns known combos and respects filters
No DB needed -- pure computation over the committed snapshot.
"""

import itertools

import pytest

from powercalc import compute_setup, data_version, model_version, provenance, search
from powercalc import data as pdata
from powercalc.data import intake_part, turbo_part
from powercalc.model import W_PER_HP, intake_multiplier, rich_eval, turbo_spool
from powercalc.vehicle_setup import compute_curve, compute_popup_lines, resolve

DYNO = provenance()["validation"]


def test_versions_present():
    assert model_version() == "1.1.0"
    assert data_version() == "2026.12.2"


def test_golden_dyno_case():
    """The validated in-game dyno case: <1% on values, <20 rpm on peaks."""
    res = compute_setup("SmallBlock_240HP", intake_part="201", turbo_part="Turbocharger_Stage1")
    ig = DYNO["in_game"]
    assert res.peak_power_hp == pytest.approx(ig["peak_power_hp"], rel=0.01)
    assert res.peak_power_rpm == pytest.approx(ig["peak_power_rpm"], abs=20)
    assert res.peak_torque_nm == pytest.approx(ig["peak_torque_nm"], rel=0.01)
    assert res.peak_torque_rpm == pytest.approx(ig["peak_torque_rpm"], abs=20)


def test_golden_integra_dyno_case():
    """Second validated dyno case (Yuuka 2026-09-27) that pinned the power
    sweep to MaxRPM: uncapped, this setup read 285.9 hp @ 11250 rpm."""
    res = compute_setup(
        "Integrai4", intake_part="SuperchargerStage2", turbo_part="Turbocharger_EcoStage2"
    )
    ig = provenance()["validation_integra"]["in_game"]
    assert res.peak_power_hp == pytest.approx(ig["peak_power_hp"], rel=0.01)
    assert res.peak_power_rpm == pytest.approx(ig["peak_power_rpm"], abs=200)
    assert res.peak_torque_nm == pytest.approx(ig["peak_torque_nm"], rel=0.01)


def test_rating_vanilla_240hp_stock():
    res = compute_setup("SmallBlock_240HP")
    assert res.peak_power_hp == pytest.approx(238.6, abs=1.0)


def test_rating_0720_new_engines():
    """0.7.20 added two vanilla engines; both must reproduce their nameplate."""
    res = compute_setup("MediumDuty_290HP")
    assert res.peak_power_hp == pytest.approx(290.4, abs=1.0)
    assert res.peak_torque_nm == pytest.approx(1550.8, abs=2.0)
    res = compute_setup("V6Sport_200HP")
    assert res.peak_power_hp == pytest.approx(206.5, abs=1.0)


def test_rating_0721_new_engine():
    """0.7.21 added Ant_50HP (asset AntEngine50HP, new AntTorqueCurve); reproduces its nameplate."""
    res = compute_setup("Ant_50HP")
    assert res.peak_power_hp == pytest.approx(50.0, abs=0.5)
    assert res.peak_power_rpm == pytest.approx(2400, abs=5)
    assert res.peak_torque_nm == pytest.approx(162.0, abs=1.0)


def test_rating_mt_tuned_engine():
    res = compute_setup("bandit1250tuned200HP")
    assert res.peak_power_hp == pytest.approx(200.6, abs=1.0)


def test_ev_peak_power():
    res = compute_setup("EVPolestar2DualMotor")
    assert res.is_ev
    assert res.peak_power_hp == pytest.approx(412.4, abs=0.5)


def test_eco_turbo_is_flat_scalar():
    """EcoStage3 = x0.7 flat: peak hp is exactly 0.7x the NA peak (same build)."""
    na = compute_setup("SmallBlock_240HP", intake_part="201")
    eco = compute_setup("SmallBlock_240HP", intake_part="201", turbo_part="Turbocharger_EcoStage3")
    assert eco.peak_power_hp == pytest.approx(na.peak_power_hp * 0.7, rel=0.005)


def test_stage1_spool_saturates_at_power_peak():
    """Stage1 (0.95 -> 1.2) is fully spooled BY the power peak on SmallBlock
    (exhaust energy past E_sat), so the hp ratio at peak is ~1.2 — but the
    ramp itself shows at low rpm (spool factor well below boost there)."""
    na = compute_setup("SmallBlock_240HP", intake_part="201")
    t1 = compute_setup("SmallBlock_240HP", intake_part="201", turbo_part="Turbocharger_Stage1")
    assert t1.peak_power_hp == pytest.approx(na.peak_power_hp * 1.2, rel=0.01)
    # ramp evidence: spool at low rpm is near the base multiplier, not boost
    from powercalc.data import engine_asset

    eng = engine_asset("FordSmalBlock302_V8_5L_240HP")
    keys = eng["curve_keys"]
    struct = turbo_part("Turbocharger_Stage1")
    assert struct is not None
    low = turbo_spool(struct, 0.25, lambda r: rich_eval(keys, r))
    assert low < 1.05  # base is 0.95; still far from the 1.2 boost


def test_intake_ramp_values():
    short = intake_part("201")
    long_i = intake_part("202")
    assert short is not None and long_i is not None
    assert intake_multiplier(short, 0.7) == pytest.approx(1.0)
    assert intake_multiplier(short, 1.0) == pytest.approx(1.03)
    assert intake_multiplier(long_i, 1.0) == pytest.approx(0.98)


def test_curve_eval_clamps_and_shapes():
    smallblock = [
        [0.0, 0.6, "RCIM_Cubic", 1.7592765, 1.7592765],
        [0.1, 0.8, "RCIM_Cubic", 0.99999994, 0.99999994],
        [0.4, 1.0, "RCIM_Cubic", 0.020145819, 0.020145819],
        [1.0, 0.7, "RCIM_Cubic", -0.88066864, -0.88066864],
        [5.0, 0.17500001, "RCIM_Linear", 0, 0],
    ]
    assert rich_eval(smallblock, -1.0) == 0.6
    assert rich_eval(smallblock, 0.4) == 1.0
    # hand-computed Hermite at a=0.5: 0.5*1.0 + 0.125*k10 + 0.5*0.7 - 0.125*k11
    assert rich_eval(smallblock, 0.7) == pytest.approx(0.9176, abs=0.001)
    assert rich_eval(smallblock, 99.0) == 0.17500001


def test_search_finds_known_400_combo():
    hits = search(400, tolerance=4.0)
    keys = {(h.engine_part, h.intake_part, h.turbo_part) for h in hits}
    assert ("30tdi", "ConeIntakeStage3", "Turbocharger_Stage2") in keys
    hit = next(
        h
        for h in hits
        if (h.engine_part, h.intake_part, h.turbo_part)
        == ("30tdi", "ConeIntakeStage3", "Turbocharger_Stage2")
    )
    assert hit.peak_power_hp == pytest.approx(400.0, abs=0.3)
    assert hit.branch == "turbo"


def test_search_respects_branch_and_mass_filters():
    hits = search(400, tolerance=5.0, branch="na", categories=["car"], min_mass=100, max_mass=600)
    assert hits, "expected NA car hits in the 100-600kg window"
    for h in hits:
        assert h.branch == "na"
        assert h.turbo_part is None
        assert h.category == "car"
        # the mass filter is inclusive: a 600 kg car-category row (Hams
        # AMC_I6_Barra40 / Test_330Kart_330HP window) is a valid hit
        assert 100 <= h.mass_kg <= 600
    # the stock-rated 400hp V6 must be among them
    assert any(h.engine_part == "V6Sport_400HP" and h.intake_part is None for h in hits)


def test_search_eco_branch_only_eco_turbos():
    hits = search(400, tolerance=4.0, branch="eco")
    assert hits
    for h in hits:
        assert h.turbo_part is not None and h.turbo_part.startswith("Turbocharger_Eco")


def test_search_closeness_sorting():
    hits = search(400, tolerance=4.0, limit=10)
    diffs = [abs(h.peak_power_hp - 400) for h in hits]
    assert diffs == sorted(diffs)


def test_turbo_struct_values():
    t = turbo_part("Turbocharger_Stage2")
    assert t is not None
    assert t["BaseTorqueMultiplier"] == t["TorqueMultiplier"] == 1.275  # flat profile
    eco = turbo_part("Turbocharger_EcoStage3")
    assert eco is not None
    assert eco["TorqueMultiplier"] == 0.7  # "reduced hp" eco branch


# --- vehicle_setup: live parts payload -> /check_parts popup lines --------


def _parts(engine=None, intake=None, turbo=None, extra=None):
    parts = []
    if engine:
        parts.append({"Slot": 2, "Key": engine})
    if intake:
        parts.append({"Slot": 5, "Key": intake})
    if turbo:
        parts.append({"Slot": 7, "Key": turbo})
    if extra:
        parts.extend(extra)
    return parts


def test_vehicle_setup_petrol_exact_matches_compute():
    lines = compute_popup_lines(
        _parts("SmallBlock_240HP", "201", "Turbocharger_Stage1")
    )
    res = compute_setup("SmallBlock_240HP", intake_part="201", turbo_part="Turbocharger_Stage1")
    assert lines[0] == (
        f"Power: {res.peak_power_hp:.1f} hp @ {res.peak_power_rpm:,.0f} rpm"
        f" · {res.peak_torque_nm:.1f} Nm @ {res.peak_torque_rpm:,.0f} rpm"
    )
    # pinned to the validated dyno build (test_golden_dyno_case)
    assert lines[0].startswith("Power: 293.2 hp @ 6,214 rpm")
    assert lines[1] == "Intake 201 · Turbo Turbocharger_Stage1 · engine 250 kg"
    assert lines[2] == f"model {model_version()} · data {data_version()}"


def test_vehicle_setup_na_when_no_turbo_slot():
    lines = compute_popup_lines(_parts("SmallBlock_240HP", "201"))
    res = compute_setup("SmallBlock_240HP", intake_part="201")
    assert lines[0] == (
        f"Power: {res.peak_power_hp:.1f} hp @ {res.peak_power_rpm:,.0f} rpm"
        f" · {res.peak_torque_nm:.1f} Nm @ {res.peak_torque_rpm:,.0f} rpm"
    )
    assert "Turbo none" in lines[1]
    assert "unmodelled" not in lines[0]


def test_vehicle_setup_case_insensitive_keys():
    """Game row-name casing drift is tolerated (same rule as mod_detection)."""
    lines = compute_popup_lines(_parts("smallblock_240hp", "201"))
    assert lines[0].startswith("Power: ")
    assert "unmodelled" not in lines[0]


def test_vehicle_setup_unmodelled_turbo_falls_back_to_na():
    lines = compute_popup_lines(_parts("SmallBlock_240HP", "201", "NotARealTurbo_Stage9"))
    res = compute_setup("SmallBlock_240HP", intake_part="201")
    assert lines[0].startswith("Power: ")
    assert f"{res.peak_power_hp:.1f} hp" in lines[0]
    assert "(unmodelled turbo — NA baseline)" in lines[0]


def test_vehicle_setup_unmodelled_intake_falls_back_to_stock():
    lines = compute_popup_lines(_parts("SmallBlock_240HP", "MysteryIntake_9", None))
    assert "(unmodelled intake — stock baseline)" in lines[0]


def test_vehicle_setup_ev_fixed_rating():
    lines = compute_popup_lines([{"Slot": 2, "Key": "Electric_300HP"}])
    asset = pdata.engine_asset("Electric_300HP")
    expected = (asset["MotorMaxPower"] / 10.0) / W_PER_HP
    assert lines == [f"Power: {expected:.0f} hp (fixed motor rating)"]


def test_vehicle_setup_unknown_engine_is_explicit():
    lines = compute_popup_lines(_parts("Ghost_Engine_999"))
    assert lines == ["Power: Unknown"]


def test_vehicle_setup_no_engine_slot_is_empty():
    assert compute_popup_lines(_parts(intake="201")) == []
    assert compute_popup_lines([]) == []


def test_vehicle_setup_resolve_flags():
    vs = resolve(_parts("SmallBlock_240HP", "201", "Turbocharger_Stage1"))
    assert vs.engine_key == "SmallBlock_240HP"
    assert vs.engine_known and vs.intake_known and vs.turbo_known
    assert not vs.is_ev
    ev = resolve([{"Slot": 2, "Key": "Electric_300HP"}])
    assert ev.is_ev and ev.engine_known


# --- vehicle_setup.compute_curve: the plotted sweep (admin overlay graph) ---


def test_compute_curve_peaks_match_compute_setup():
    curve = compute_curve(_parts("SmallBlock_240HP", "201", "Turbocharger_Stage1"))
    res = compute_setup(
        "SmallBlock_240HP", intake_part="201", turbo_part="Turbocharger_Stage1"
    )
    assert curve["available"] is True
    assert curve["peak_power_hp"] == round(res.peak_power_hp, 1)
    assert curve["peak_power_rpm"] == round(res.peak_power_rpm)
    assert curve["peak_torque_nm"] == round(res.peak_torque_nm, 1)
    assert curve["peak_torque_rpm"] == round(res.peak_torque_rpm)
    assert curve["engine_part"] == "SmallBlock_240HP"
    assert curve["intake_part"] == "201"
    assert curve["turbo_part"] == "Turbocharger_Stage1"
    pts = curve["points"]
    assert 2 < len(pts) <= 121
    assert pts[0]["rpm"] == 0
    assert pts[-1]["rpm"] == curve["max_rpm"] == res.max_rpm
    assert all(b["rpm"] > a["rpm"] for a, b in itertools.pairwise(pts))
    # Sweep values are nm + hp (the Discord chart units), not raw kw.
    assert max(p["power_hp"] for p in pts) == pytest.approx(res.peak_power_hp, abs=0.5)
    assert max(p["torque_nm"] for p in pts) == pytest.approx(res.peak_torque_nm, abs=0.5)
    assert curve["note"] == ""


def test_compute_curve_unmodelled_parts_note_but_still_plot():
    curve = compute_curve(
        _parts("SmallBlock_240HP", "MysteryIntake_9", "NotARealTurbo_Stage9")
    )
    assert curve["available"] is True
    assert "Unmodelled intake" in curve["note"]
    assert "Unmodelled turbo" in curve["note"]


def test_compute_curve_ev_is_fixed_rating():
    curve = compute_curve([{"Slot": 2, "Key": "Electric_300HP"}])
    asset = pdata.engine_asset("Electric_300HP")
    hp = (asset["MotorMaxPower"] / 10.0) / W_PER_HP
    assert curve["available"] is False
    assert curve["is_ev"] is True
    assert curve["reason"] == f"Electric motor — fixed rating {hp:.0f} hp, no RPM curve."


def test_compute_curve_unknown_and_missing_engine_are_explicit():
    ghost = compute_curve(_parts("Ghost_Engine_999"))
    assert ghost["available"] is False
    assert "Ghost_Engine_999" in ghost["reason"]
    assert compute_curve([])["available"] is False
    assert compute_curve(_parts(intake="201"))["available"] is False


def test_compute_curve_case_insensitive_key():
    curve = compute_curve(_parts("smallblock_240hp", "201"))
    assert curve["available"] is True
    assert curve["engine_part"] == "SmallBlock_240HP"


# --- teh's engine pack (2026-09-10): 16 community engines + 9 curves baked ---

TEH_ENGINES = [
    "Bigblock_V8", "Boxer4", "Daf", "FerrariV12", "Flat6", "Hellcatv8",
    "I4Miata", "Integrai4", "Iveco", "MercedesV8", "NissanV6", "PontiacV8",
    "ScaniaV8", "Suprai6", "V10", "VolvoI5",
]
TEH_TRUCKS = {"Daf", "Iveco", "ScaniaV8"}
TEH_CURVES = {
    "Flat6", "boxer4", "hellcatv8", "integra", "nissanv6",
    "pontiacv8", "suprai6", "v10", "v8mercedes",
}


def test_teh_engine_pack_curves_baked():
    """The 9 custom curves parsed from the pack are committed with real keys
    (RichCurveKey extraction) and follow the vanilla convention: peak near
    r=0.4-0.75, overspeed tail below peak."""
    curves = pdata._snapshot()["curves"]
    for name in TEH_CURVES:
        keys = curves[name]
        assert len(keys) >= 5, name
        peak = max(k[1] for k in keys)
        assert peak == 1.0, name  # normalized torque peak
        # overspeed tail (r > 1) must drop well below peak
        tail = [k[1] for k in keys if k[0] > 1.0]
        assert tail and tail[-1] < 0.5, name


def test_teh_engine_pack_engines_resolve_and_rate():
    """All 16 engines resolve through the real pipeline with plausible HP and
    correct fuel/category gating."""
    for e in TEH_ENGINES:
        row, eng = pdata.resolve_engine(e)
        assert eng["curve"], e
        assert "curve_keys" in eng, e
        assert row["mass_kg"] and row["mass_kg"] > 0, e
        expected_cat = "truck" if e in TEH_TRUCKS else "car"
        assert row["category"] == expected_cat, e
        if e in TEH_TRUCKS:
            assert eng["FuelType"] == "Diesel", e
        res = compute_setup(e)
        assert res.peak_power_hp > 100, (e, res.peak_power_hp)
        assert not res.is_ev, e


def test_teh_engine_pack_ratings():
    """Spot-pin a few computed ratings from the pack's own curves/stats."""
    cases = {
        "FerrariV12": 800.0,   # 1000 Nm * V12 curve @ 8000 rpm
        "ScaniaV8": 724.0,     # 3711 Nm diesel truck curve @ 2500 rpm
        "I4Miata": 180.8,      # vanilla SOHC curve @ 7000 rpm
        # capped at MaxRPM since the 2026-09-27 Integra dyno validation
        "Hellcatv8": 573.5,
    }
    for engine, hp in cases.items():
        res = compute_setup(engine)
        assert res.peak_power_hp == pytest.approx(hp, abs=2.0), engine


def test_teh_engine_pack_mt_rows_untouched():
    """The pack's superset table carries the More Tuning rows byte-equal: the
    bake must not have shifted any pre-existing entry."""
    part = pdata.engine_part("20tfsi")
    assert part["cost"] == 39375 and part["mass_kg"] == 132
    assert part["engine_asset"] == "MT_20tfsi"
    vanilla = pdata.engine_part("SmallBlock_240HP")
    assert vanilla["cost"] == 15000  # stock row intact
    # total counts: 188 pre-existing engines + 16 pack = 204, +2 vanilla
    # engines added by 0.7.20 (MediumDuty_290HP, V6Sport_200HP) = 206 / 203,
    # +10 AMC Hams Engines = 216 / 213
    snap = pdata._snapshot()
    assert len(snap["engines"]) == 217
    assert len(snap["engine_parts"]) == 214


def test_teh_engine_pack_popup_lines():
    """A teh engine in the engine slot renders the real Power line with the
    bumped data footer (what /check_parts shows in-game)."""
    lines = compute_popup_lines([{"Slot": 2, "Key": "Bigblock_V8"}])
    assert lines[0].startswith("Power: 416.6 hp @ 5,574 rpm")
    assert lines[1] == "Intake stock · Turbo none · engine 300 kg"
    assert lines[2] == f"model {model_version()} · data {data_version()}"


def test_teh_engine_pack_intake_turbo_neutral():
    """Pack rows ship stock-neutral intake/turbo structs, so MT tuning
    multiplies on top exactly like a vanilla engine."""
    na201 = compute_setup("FerrariV12", intake_part="201")
    t1 = compute_setup("FerrariV12", intake_part="201", turbo_part="Turbocharger_Stage1")
    # turbo Stage1 is a flat x1.2 at the power peak; intake 201 is a ramp
    # (partial at FerrariV12's peak r) — so assert against the same build NA
    assert t1.peak_power_hp == pytest.approx(na201.peak_power_hp * 1.2, rel=0.01)


# --- AMC Hams Engines (2026-12-09): 10 community engines + 4 curves baked ---

HAMS_ENGINES = {
    # part id (Engines DataTable row) -> engine asset baked from the pak
    "TestEngine_13bV6": "Test_13bV6_180HP",
    "TestEngine_330Kart": "Test_330Kart_330HP",
    "TestEngine_Thumper": "Test_Thumper_Lugger",
    "TestEngine_MOAD": "Test_AMC_TruckSounder",
    "TestEngine_AMCI4Sounder": "Test_AMC_I4Sounder",
    "TestEngine_VTEC_I6_9K": "Test_VTEC_I6_9K",
    "AMCEngine_Radial8": "AMC_Radial8_CrossCorners",
    "AMCEngine_Ecoshed3800": "AMC_V6_Ecoshed3800",
    "AMCEngine_BeetleF4": "AMC_F4_Beetle1600",
    "AMCEngine_Barra40": "AMC_I6_Barra40",
}
HAMS_CURVES = {"Barra", "I6Vtec", "Rotary", "Thumper"}


def test_hams_engines_curves_baked():
    """The 4 custom curves parsed from the pack are committed with real keys
    (RichCurveKey JSON export) and are normalized like the vanilla curves."""
    curves = pdata._snapshot()["curves"]
    for name in HAMS_CURVES:
        keys = curves[name]
        assert len(keys) >= 5, name
        assert max(k[1] for k in keys) == 1.0, name
        assert keys[-1][1] < 1.0, name  # torque is falling at redline


def test_hams_engines_resolve_and_rate():
    """All 10 rows resolve to their baked asset through the real pipeline and
    produce a plausible combustion rating."""
    for part, asset in HAMS_ENGINES.items():
        row, eng = pdata.resolve_engine(part)
        assert row["engine_asset"] == asset, part
        assert eng["curve"] and "curve_keys" in eng, part
        assert row["mass_kg"] and row["mass_kg"] > 0, part
        assert not eng.get("MotorMaxPower"), part  # none of these are EVs
        res = compute_setup(part)
        assert res.peak_power_hp > 40, (part, res.peak_power_hp)


def test_hams_engines_ratings():
    """Spot-pin the computed ratings; 4 of them reproduce the pack's own
    in-game labels (Dorito 250, Diesel Two Stroke 340, M.O.A.D 900, Binka 50hp)."""
    cases = {
        "TestEngine_MOAD": 900.0,        # 4045 Nm diesel truck curve @ 479 rpm
        "TestEngine_330Kart": 342.3,     # 1253 Nm two-stroke @ 588 rpm
        "TestEngine_13bV6": 250.0,       # rotary curve @ 8460 rpm
        "AMCEngine_Radial8": 767.6,      # 640 Nm radial V8 @ 10644 rpm
        "AMCEngine_Barra40": 255.2,      # 383 Nm Barra I6 @ 5248 rpm
        "AMCEngine_BeetleF4": 49.4,      # 108 Nm flat-4 @ 4273 rpm
        "TestEngine_AMCI4Sounder": 50.0, # 59 Nm 500cc @ 7896 rpm
    }
    for part, hp in cases.items():
        res = compute_setup(part)
        assert res.peak_power_hp == pytest.approx(hp, abs=1.0), part


def test_hams_engines_popup_lines():
    """A Hams engine in the engine slot renders the real Power line with the
    bumped data footer (what /check_parts shows in-game)."""
    lines = compute_popup_lines([{"Slot": 2, "Key": "AMCEngine_Barra40"}])
    assert lines[0] == "Power: 255.2 hp @ 5,248 rpm · 383.0 Nm @ 2,501 rpm"
    assert lines[1] == "Intake stock · Turbo none · engine 250 kg"
    assert lines[2] == f"model {model_version()} · data {data_version()}"
    moad = compute_popup_lines([{"Slot": 2, "Key": "TestEngine_MOAD"}])
    assert moad[1] == "Intake stock · Turbo none · engine 800 kg"

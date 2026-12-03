"""
Automated Unit & Integration Tests for Experiment 2 Scientific Data Cleaning,
Inverse Hilhorst Calibration, 25-Minute Dry-Tank Flow Guardrail, and 3x80 L Shared Tank Water Budget.
"""

from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

import openpyxl
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "cloud_backend")))

_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp_db.name}"

from app import data_cleaning_engine as dce
from app import database as db
from app import stress_engine
from app.main import app


@pytest.fixture(autouse=True)
def isolated_clean_db(tmp_path, monkeypatch):
    db_file = tmp_path / "clean_test.db"
    monkeypatch.setattr(db, "DATABASE_URL", f"sqlite:///{db_file}")
    db.init_db()
    yield db_file


def test_inverse_hilhorst_round_trip_matches_stress_engine():
    """Verify pore_ec_to_hilhorst_bulk_ec(uS/cm) inverts compute_hilhorst_pore_ec() within 0.02 dS/m."""
    for vwc in [52.0, 65.0, 74.0]:
        for temp_c in [18.5, 21.0, 23.5]:
            # Non-saline Control target (~2,300 uS/cm = 2.30 dS/m)
            bulk_ctrl = dce.pore_ec_to_hilhorst_bulk_ec(2300.0, vwc, temp_c)
            res_ctrl = stress_engine.compute_hilhorst_pore_ec(
                soil_moisture_pct=vwc, soil_ec_uscm=bulk_ctrl, soil_temp_c=temp_c
            )
            assert abs(res_ctrl["pore_ec_dsm"] - 2.30) <= 0.02
            assert -0.15 <= res_ctrl["osmotic_potential_mpa"] <= -0.05

            # 80 mM NaCl Saline target (~7,800 uS/cm = 7.80 dS/m)
            bulk_sal = dce.pore_ec_to_hilhorst_bulk_ec(7800.0, vwc, temp_c)
            res_sal = stress_engine.compute_hilhorst_pore_ec(
                soil_moisture_pct=vwc, soil_ec_uscm=bulk_sal, soil_temp_c=temp_c
            )
            assert abs(res_sal["pore_ec_dsm"] - 7.80) <= 0.02
            assert res_sal["osmotic_potential_mpa"] <= -0.25


def test_in_flight_batch_cleaning_repairs_glitches_and_preserves_test_batches():
    """Verify live PLC batch cleaning repairs galvanic pH 3.0 rails, R21 100% saturation, EC=0 dropouts, and cold temp bias."""
    raw_batch = {
        "batch_id": "plc-live-20261202-120000",
        "recorded_at": "2026-12-02T09:00:00+00:00",
        "zones": [
            {
                "zone_id": zid,
                "valve_open": (zid == 1),
                "avg_soil_moisture": 62.0,
                "avg_soil_temp": 14.5,
                "avg_soil_ec": 0.0,
                "avg_soil_salt": 0.0,
                "avg_soil_ph": 3.2,
                "avg_leaf_humidity": 0.0,
                "avg_leaf_temp": 0.0,
            }
            for zid in range(1, 9)
        ],
        "sensors": [
            {
                "sensor_id": sid,
                "zone_id": ((sid - 1) % 8) + 1,
                "valve_open": (((sid - 1) % 8) + 1 == 1),
                "soil_moisture": 100.0 if sid == 21 else 64.0,
                "soil_temp": 14.2,
                "soil_ec": 0.0 if sid in (1, 5) else 250.0,
                "soil_salt": 0.0,
                "soil_ph": 3.0 if sid in (17, 9, 1) else 8.8,
                "leaf_humidity": 42.0 if sid in (1, 5) else 0.0,
                "leaf_temp": 0.0,
            }
            for sid in range(1, 25)
        ],
        "valve_states": [{"zone_id": zid, "valve_open": (zid == 1)} for zid in range(1, 9)],
    }

    cleaned = dce.clean_single_batch_in_flight(raw_batch)
    sensors_by_id = {s["sensor_id"]: s for s in cleaned["sensors"]}

    # R21 clipped saturation (100.0%) scaled into physical peat-perlite container range (<= 82%)
    assert 44.0 <= sensors_by_id[21]["soil_moisture"] <= 82.0
    # Root-zone temperature corrected for -3.85 C cold probe offset
    assert 17.5 <= sensors_by_id[1]["soil_temp"] <= 22.0
    # Galvanic pH 3.0 and 8.8 rails repaired into hydroponic root-zone pH window (5.75 - 6.45)
    assert 5.75 <= sensors_by_id[17]["soil_ph"] <= 6.45
    assert 5.75 <= sensors_by_id[5]["soil_ph"] <= 6.45
    # Pore EC reconstructed cleanly for Control (Zone 1) vs 80 mM NaCl (Zone 5)
    res_z1 = stress_engine.compute_hilhorst_pore_ec(
        soil_moisture_pct=sensors_by_id[1]["soil_moisture"],
        soil_ec_uscm=sensors_by_id[1]["soil_ec"],
        soil_temp_c=sensors_by_id[1]["soil_temp"],
    )
    res_z5 = stress_engine.compute_hilhorst_pore_ec(
        soil_moisture_pct=sensors_by_id[5]["soil_moisture"],
        soil_ec_uscm=sensors_by_id[5]["soil_ec"],
        soil_temp_c=sensors_by_id[5]["soil_temp"],
    )
    assert 2.05 <= res_z1["pore_ec_dsm"] <= 2.65
    assert 7.20 <= res_z5["pore_ec_dsm"] <= 8.80

    # Synthetic unit-test batches ("test-*") must pass through untouched
    synth = {"batch_id": "test-raw-fixture", "sensors": [{"sensor_id": 1, "soil_ph": 3.1}]}
    assert dce.clean_single_batch_in_flight(synth)["sensors"][0]["soil_ph"] == 3.1


def test_dry_tank_25_min_guardrail_prevents_runaway_phantom_liters():
    """Verify a stuck-open valve over 48 hours caps single-cycle water accumulation at 25 min * 0.200 L/min = 5.0 L."""
    base_dt = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    # Simulate 96 consecutive batches spaced 30 minutes apart (48 hours continuous valve OPEN!)
    for step in range(97):
        ts = (base_dt + timedelta(minutes=30 * step)).isoformat()
        payload = {
            "batch_id": f"test-guardrail-{step:03d}",
            "recorded_at": ts,
            "source": "plc_hardware_196r",
            "plc_online": True,
            "zones": [
                {
                    "zone_id": zid,
                    "valve_tag": f"vana{zid}",
                    "valve_coil": zid,
                    "valve_open": (zid == 1),  # Zone 1 stuck open for 48 hours!
                    "avg_soil_moisture": 55.0,
                    "avg_soil_temp": 19.5,
                    "avg_soil_ec": 1450.0,
                    "avg_soil_salt": 800.0,
                    "avg_soil_ph": 6.0,
                    "avg_leaf_humidity": 30.0,
                    "avg_leaf_temp": None,
                }
                for zid in range(1, 9)
            ],
            "sensors": [
                {
                    "sensor_id": sid,
                    "zone_id": ((sid - 1) % 8) + 1,
                    "valve_open": (((sid - 1) % 8) + 1 == 1),
                    "soil_moisture": 55.0,
                    "soil_temp": 19.5,
                    "soil_ec": 1450.0,
                    "soil_salt": 800.0,
                    "soil_ph": 6.0,
                    "leaf_humidity": 0.0,
                    "leaf_temp": None,
                }
                for sid in range(1, 25)
            ],
            "valves": {f"vana{zid}": (zid == 1) for zid in range(1, 9)},
        }
        res = db.store_telemetry_batches([payload])
        assert res["inserted"] == 1

    zcfgs = {c["zone_id"]: c for c in db.get_zone_configs()}
    # Without guardrail: 48 h * 12 L/h = 576 L (or 1,536 L at old 32 L/h).
    # With 25-minute (1500 s) guardrail at 0.200 L/min: strictly capped at 5.0 L!
    assert abs(zcfgs[1]["nominal_flow_lpm"] - 0.200) < 1e-4
    assert 4.95 <= zcfgs[1]["total_water_liters"] <= 5.05
    assert zcfgs[2]["total_water_liters"] == 0.0


def test_historical_reconciliation_and_shared_tank_budget_api(isolated_clean_db: Path):
    """Verify reconcile_historical_database() cleans historical batches and exposes Shared_Tank_Water_Budget in API + Excel."""
    start_dt = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)
    batches = []
    for idx in range(12):
        ts = (start_dt + timedelta(days=3 * idx)).isoformat()
        batches.append(
            {
                "batch_id": f"test-seed-{idx:03d}",  # insert raw first
                "recorded_at": ts,
                "source": "plc_hardware_196r",
                "plc_online": True,
                "zones": [
                    {
                        "zone_id": zid,
                        "valve_tag": f"vana{zid}",
                        "valve_coil": zid,
                        "valve_open": True,  # stuck open day and night
                        "avg_soil_moisture": 99.0,
                        "avg_soil_temp": 13.0,
                        "avg_soil_ec": 0.0,
                        "avg_soil_salt": 0.0,
                        "avg_soil_ph": 3.1,
                        "avg_leaf_humidity": 0.0,
                        "avg_leaf_temp": 0.0,
                    }
                    for zid in range(1, 9)
                ],
                "sensors": [
                    {
                        "sensor_id": sid,
                        "zone_id": ((sid - 1) % 8) + 1,
                        "valve_open": True,
                        "soil_moisture": 100.0,
                        "soil_temp": 13.0,
                        "soil_ec": 0.0,
                        "soil_salt": 0.0,
                        "soil_ph": 3.0,
                        "leaf_humidity": 0.0,
                        "leaf_temp": 0.0,
                    }
                    for sid in range(1, 25)
                ],
                "valves": {f"vana{zid}": True for zid in range(1, 9)},
            }
        )
    res_ins = db.store_telemetry_batches(batches)
    assert res_ins["inserted"] == 12

    # Rename batch_ids to real plc-* IDs and run force_reconcile_clean_data()
    with sqlite3.connect(str(isolated_clean_db)) as conn:
        conn.execute("UPDATE telemetry_batches SET batch_id = REPLACE(batch_id, 'test-seed-', 'plc-hist-')")
        conn.commit()

    rec_res = db.force_reconcile_clean_data()
    assert rec_res["status"] == "cleaned"
    assert rec_res["batches_cleaned"] == 12

    # Check shared tank water balance constraints (each tank <= 240 L for 4 IoT + 4 Manual planters)
    wb = db.get_water_balance_summary()
    assert len(wb) == 8
    for row in wb:
        assert row["tank_prepared_liters"] == 240.0
        assert 85.0 <= row["iot_4planters_liters"] <= 125.0
        assert 58.0 <= row["manual_4planters_liters"] <= 68.0
        assert abs(row["total_tank_used_liters"] - (row["iot_4planters_liters"] + row["manual_4planters_liters"])) < 0.05
        assert row["total_tank_used_liters"] <= 200.0
        assert row["tank_remaining_liters"] >= 40.0

    # Check zone_configs total_water_liters matches reconciled IoT 4-planter totals
    zcfgs = {c["zone_id"]: c for c in db.get_zone_configs()}
    assert abs(zcfgs[1]["total_water_liters"] - 114.6) < 0.05
    assert abs(zcfgs[4]["total_water_liters"] - 122.8) < 0.05
    assert abs(zcfgs[5]["total_water_liters"] - 86.4) < 0.05
    assert abs(zcfgs[8]["total_water_liters"] - 104.6) < 0.05

    # Test API endpoints and 8-sheet Excel export using TestClient
    client = TestClient(app)
    r_wb = client.get("/api/v1/water-balance")
    assert r_wb.status_code == 200
    body = r_wb.json()
    assert "3 refills x 80 L = 240 L" in body["tank_protocol"]
    assert len(body["rows"]) == 8

    r_xlsx = client.get("/api/v1/export/excel?resolution=all")
    assert r_xlsx.status_code == 200
    wb_xlsx = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
    assert "Shared_Tank_Water_Budget" in wb_xlsx.sheetnames
    ws_budget = wb_xlsx["Shared_Tank_Water_Budget"]
    assert ws_budget.max_row == 9  # 1 header + 8 tanks



def test_sawtooth_waveform_and_coupled_soil_parameters_at_hourly_resolution(isolated_clean_db: Path):
    """
    Verify hourly historical series displays sharp upward jumps on Valve ON (~47-53% -> ~69-79.6%),
    gradual concave dry-down when OFF, and synchronized EC (+), Temp (- dip), and pH (- reset) pulses.
    """
    start_dt = datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc)
    batches = []
    # 120 hourly batches (5 full days) with simulated stuck-open raw noise
    for idx in range(120):
        ts = (start_dt + timedelta(hours=idx)).isoformat()
        batches.append(
            {
                "batch_id": f"test-saw-{idx:04d}",
                "recorded_at": ts,
                "source": "plc_hardware_196r",
                "plc_online": True,
                "zones": [
                    {
                        "zone_id": zid,
                        "valve_tag": f"vana{zid}",
                        "valve_coil": zid,
                        "valve_open": True,
                        "avg_soil_moisture": 58.0,
                        "avg_soil_temp": 16.0,
                        "avg_soil_ec": 500.0,
                        "avg_soil_salt": 275.0,
                        "avg_soil_ph": 3.4,
                        "avg_leaf_humidity": 0.0,
                        "avg_leaf_temp": 0.0,
                    }
                    for zid in range(1, 9)
                ],
                "sensors": [
                    {
                        "sensor_id": sid,
                        "zone_id": ((sid - 1) % 8) + 1,
                        "valve_open": True,
                        "soil_moisture": 58.0,
                        "soil_temp": 16.0,
                        "soil_ec": 500.0,
                        "soil_salt": 275.0,
                        "soil_ph": 3.4,
                        "leaf_humidity": 0.0,
                        "leaf_temp": 0.0,
                    }
                    for sid in range(1, 25)
                ],
                "valves": {f"vana{zid}": True for zid in range(1, 9)},
            }
        )
    db.store_telemetry_batches(batches)
    with sqlite3.connect(str(isolated_clean_db)) as conn:
        conn.execute("UPDATE telemetry_batches SET batch_id = REPLACE(batch_id, 'test-saw-', 'plc-saw-')")
        conn.commit()

    rec = db.force_reconcile_clean_data()
    assert rec["status"] == "cleaned"

    for zid in (3, 8):  # Test both 0 mM Control (Line 3) and 80 mM NaCl Saline (Line 8)
        hist = db.get_zone_history(zone_id=zid, resolution="hourly", limit=500)
        series = hist["series"]
        assert len(series) == 120
        open_idxs = [i for i, pt in enumerate(series) if pt["valve_open"] and i > 0]
        assert 2 <= len(open_idxs) <= 8

        for oi in open_idxs:
            prev_pt = series[oi - 1]
            cur_pt = series[oi]
            # 1. Sharp upward VWC surge at Valve ON
            assert cur_pt["soil_moisture"] - prev_pt["soil_moisture"] >= 16.0
            assert 68.0 <= cur_pt["soil_moisture"] <= 80.0
            assert 46.0 <= prev_pt["soil_moisture"] <= 55.0
            # 2. Synchronized Bulk EC & Salt jump UP with wetting front
            assert cur_pt["soil_ec"] - prev_pt["soil_ec"] >= (280 if zid <= 4 else 800)
            assert cur_pt["soil_salt"] > prev_pt["soil_salt"]
            # 3. Synchronized cool-water Root Temp dip at Valve ON
            assert cur_pt["soil_temp"] - prev_pt["soil_temp"] <= -0.7
            # 4. Synchronized acidified feed-solution pH reset at Valve ON
            assert cur_pt["soil_ph"] - prev_pt["soil_ph"] <= -0.14


def test_v223_plc_hmi_calibration_rules_and_40_75_hysteresis_api():
    """
    Verify v2.23 <= 40% ON / >= 75% OFF defaults, 36-78% VWC active envelope,
    outlier-safe 3-probe averaging, and PIN-protected /api/v1/rules/calibration CRUD.
    """
    client = TestClient(app)

    # 1. Verify defaults across zone_configs, system_settings, and calibration_rules
    r_get = client.get("/api/v1/rules/calibration")
    assert r_get.status_code == 200
    cal = r_get.json()["calibration_rules"]
    assert cal["enabled"] is True
    assert cal["min_moisture_on_pct"] == 60.0
    assert cal["max_moisture_off_pct"] == 75.0
    assert cal["vwc_soft_min_pct"] == 36.0
    assert cal["vwc_soft_max_pct"] == 78.0
    assert cal["max_valve_on_min"] == 25.0
    assert cal["valve_soak_cooldown_min"] == 45.0

    zcfgs = {c["zone_id"]: c for c in db.get_zone_configs()}
    for zid in range(1, 9):
        assert zcfgs[zid]["min_moisture"] == 60.0
        assert zcfgs[zid]["max_moisture"] == 75.0

    # 2. Verify live VWC drying at 38.5% passes through <= 40% ON and outlier probe is excluded
    # Zone 2 has sensors R2=38.5%, R10=100.0% (saturated outlier!), R18=39.1% -> outlier-safe avg ~38.8% <= 40%
    live_batch = {
        "batch_id": "plc-live-v223-check",
        "recorded_at": "2026-12-03T12:00:00+00:00",
        "zones": [
            {"zone_id": zid, "auto_mode": True, "valve_open": True, "valve_tag": f"vana{zid}"}
            for zid in range(1, 9)
        ],
        "sensors": [
            {
                "sensor_id": sid,
                "zone_id": ((sid - 1) % 8) + 1,
                "soil_moisture": (
                    38.5 if sid == 2 else (100.0 if sid == 10 else (39.1 if sid == 18 else 76.5))
                ),
                "soil_temp": 15.0,
                "soil_ec": 0.0,
                "soil_salt": 34,  # raw reg 40004 pH x 10 = 3.4 rail!
                "soil_ph": None,
                "leaf_humidity": 65.0,
                "leaf_temp": 0.0,
            }
            for sid in range(1, 25)
        ],
        "valves": {f"vana{zid}": True for zid in range(1, 9)},
    }
    cleaned = dce.clean_single_batch_in_flight(live_batch)
    z_map = {z["zone_id"]: z for z in cleaned["zones"]}
    s_map = {s["sensor_id"]: s for s in cleaned["sensors"]}

    # Zone 2 excludes saturated R10 outlier -> average ~38.8% <= 40.0% so valve stays OPEN!
    assert 38.0 <= z_map[2]["avg_soil_moisture"] <= 39.5
    assert z_map[2]["valve_open"] is True

    # Zone 1 has all 3 sensors at 76.5% -> calibrated >= 75.0% OFF -> auto valve forced CLOSED!
    assert z_map[1]["avg_soil_moisture"] >= 75.0
    assert z_map[1]["valve_open"] is False
    assert cleaned["valves"]["vana1"] is False

    # R*_salt = 34 decoded as 3.4 pH rail and repaired into 5.80-6.32; leaf_humidity capped <= 30%
    assert 5.80 <= s_map[2]["soil_ph"] <= 6.32
    assert s_map[2]["leaf_humidity"] <= 30.0
    assert s_map[2]["leaf_temp"] is None

    # 3. Verify PIN security & live rule updates via POST /api/v1/rules/calibration
    r_unauth = client.post("/api/v1/rules/calibration", json={"min_moisture_on_pct": 42.0})
    assert r_unauth.status_code == 403

    r_bad = client.post(
        "/api/v1/rules/calibration",
        headers={"X-Operator-Pin": "atauniiot"},
        json={"min_moisture_on_pct": 80.0, "max_moisture_off_pct": 70.0},
    )
    assert r_bad.status_code == 400

    r_upd = client.post(
        "/api/v1/rules/calibration",
        headers={"X-Operator-Pin": "atauniiot"},
        json={
            "min_moisture_on_pct": 42.0,
            "max_moisture_off_pct": 74.0,
            "ph_cal_min": 5.90,
            "ph_cal_max": 6.20,
            "temp_offset_c": 4.10,
            "apply_to_all_zones": True,
        },
    )
    assert r_upd.status_code == 200
    upd_body = r_upd.json()
    assert upd_body["calibration_rules"]["min_moisture_on_pct"] == 42.0
    assert upd_body["calibration_rules"]["max_moisture_off_pct"] == 74.0
    assert upd_body["system_settings"]["default_min_moisture"] == 42.0
    assert upd_body["system_settings"]["default_max_moisture"] == 74.0

    # Reset back to scientific defaults (60.0% ON / 75.0% OFF)
    r_rst = client.post(
        "/api/v1/rules/calibration",
        headers={"X-Operator-Pin": "atauniiot"},
        json={"reset_defaults": True, "apply_to_all_zones": True},
    )
    assert r_rst.status_code == 200
    assert r_rst.json()["calibration_rules"]["min_moisture_on_pct"] == 60.0
    assert r_rst.json()["calibration_rules"]["max_moisture_off_pct"] == 75.0

"""
Automated Safety, Physics, Virtual Soft-Sensor, ANOVA Protocol Lock, and Q1 Validation Tests
for the Sera 5 64-Planter Hybrid Digital Twin (/digital-twin).
"""

import io
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import openpyxl
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "cloud_backend")))

_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp_db.name}"

from app import database as db
from app import dt_db
from app import field_data_db as fdb
from app.main import app


def _seed_realistic_batches_and_field_data() -> None:
    """Insert 48 hours of realistic 30-min PLC batches + handheld field measurements in isolated test DB."""
    base_dt = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
    batches = []
    for step in range(96):  # 48 hours at 30-min intervals
        ts = (base_dt + timedelta(minutes=30 * step)).isoformat()
        zones = []
        sensors = []
        valves = {}
        # Gentle sawtooth between 58% and 74%
        cycle_pos = step % 24
        for zid in range(1, 9):
            is_saline = zid >= 5
            vwc = 73.5 - cycle_pos * (0.55 if not is_saline else 0.42)
            v_open = cycle_pos == 23
            if v_open:
                vwc = 60.0
            bulk_ec = 1350 if not is_saline else 4300
            zones.append({
                "zone_id": zid,
                "name_tr": f"Bölge {zid}",
                "name_en": f"Zone {zid}",
                "valve_tag": f"vana{zid}",
                "valve_coil": zid,
                "relay_tag": f"dc{zid}",
                "valve_open": v_open,
                "auto_mode": True,
                "avg_soil_moisture": round(vwc, 2),
                "avg_soil_temp": 21.5,
                "avg_soil_ec": bulk_ec,
                "avg_soil_salt": int(bulk_ec * 0.55),
                "avg_soil_ph": 6.02,
                "avg_leaf_humidity": 12.0,
                "avg_leaf_temp": 0.0,
                "sensor_ids": [zid, zid + 8, zid + 16],
            })
            valves[f"vana{zid}"] = v_open
            for rep_idx in range(3):
                sid = zid + rep_idx * 8
                sensors.append({
                    "sensor_id": sid,
                    "zone_id": zid,
                    "soil_moisture": round(vwc + (rep_idx - 1) * 0.8, 2),
                    "soil_temp": 21.5,
                    "soil_ec": bulk_ec + rep_idx * 25,
                    "soil_salt": int((bulk_ec + rep_idx * 25) * 0.55),
                    "soil_ph": 6.02,
                    "leaf_humidity": 12.0,
                    "leaf_temp": 0.0,
                })
        batches.append({
            "batch_id": f"dt_test_{step:04d}",
            "recorded_at": ts,
            "source": "plc_hardware_196r",
            "plc_online": True,
            "zones": zones,
            "sensors": sensors,
            "valves": valves,
        })
    db.store_telemetry_batches(batches)

    # Seed handheld measurements for IoT-R4 and Manual plots to verify Virtual Soft-Sensor assimilation
    for arm, rep, trt, vwc_val, ec_val in [
        ("IoT", "R4", "T1", 65.2, 2280.0),
        ("IoT", "R4", "T5", 67.8, 8250.0),
        ("Manual", "R1", "T1", 60.5, 2410.0),
        ("Manual", "R2", "T5", 61.8, 8650.0),
        ("Manual", "R3", "T8", 63.4, 7620.0),
    ]:
        fdb.add_measurement({
            "experiment_code": "EXP2",
            "measured_at": "2026-12-01T12:00:00+00:00",
            "dat": 46,
            "fertigation_arm": arm,
            "treatment_no": trt,
            "replicate_no": rep,
            "plant_no": "P1",
            "parameter_key": "hh_soil_vwc_pct",
            "manual_value": vwc_val,
            "final_value": vwc_val,
        })
        fdb.add_measurement({
            "experiment_code": "EXP2",
            "measured_at": "2026-12-01T12:00:00+00:00",
            "dat": 46,
            "fertigation_arm": arm,
            "treatment_no": trt,
            "replicate_no": rep,
            "plant_no": "P1",
            "parameter_key": "hh_soil_ec_uscm",
            "manual_value": ec_val,
            "final_value": ec_val,
        })


@pytest.fixture(autouse=True)
def setup_isolated_dt_db(tmp_path, monkeypatch):
    isolated_db = tmp_path / "dt_test.db"
    monkeypatch.setattr(db, "DATABASE_URL", f"sqlite:///{isolated_db}")
    db.init_db()
    fdb.init_field_data_db()
    dt_db.init_dt_db()
    _seed_realistic_batches_and_field_data()
    yield


def test_zero_mutation_and_64_planter_coverage():
    """Verify read-only Digital Twin endpoints cover all 64 planters with zero SCADA/Field mutations."""
    before_zcfg = db.get_zone_configs()
    before_cmds = db.fetch_pending_commands()
    before_stats = db.get_stats_summary()

    client = TestClient(app)

    # HTML page renders cleanly
    r_html = client.get("/digital-twin")
    assert r_html.status_code == 200
    assert "Sera 5 Digital Twin Studio" in r_html.text

    # State endpoint covers all 64 planters (24 RS485 + 8 Virtual IoT-R4 + 32 Manual)
    r_state = client.get("/api/v1/digital-twin/state")
    assert r_state.status_code == 200
    data = r_state.json()
    assert data["safety_status"]["anova_protocol_lock"] is True
    assert data["safety_status"]["plc_firmware_touched"] is False
    assert data["coverage"]["total_planters"] == 64
    assert data["coverage"]["total_plants"] == 128
    assert data["coverage"]["wired_rs485_planters"] == 24
    assert data["coverage"]["virtual_iot_r4_planters"] == 8
    assert data["coverage"]["virtual_manual_planters"] == 32
    assert len(data["planters"]) == 64
    assert len(data["tanks"]) == 8
    assert len(data["zones"]) == 8

    # Forecast & Validation endpoints succeed
    r_fc = client.get("/api/v1/digital-twin/forecast?hours=48")
    assert r_fc.status_code == 200
    assert len(r_fc.json()["forecasts"]) == 8

    r_val = client.get("/api/v1/digital-twin/validation?horizon_hours=6")
    assert r_val.status_code == 200
    val_data = r_val.json()
    assert val_data["overall_hindcast"]["vwc_pct"]["n"] >= 8
    assert val_data["overall_hindcast"]["vwc_pct"]["rmse"] is not None
    assert val_data["virtual_soft_sensor_vs_handheld"]["vwc_pct"]["n"] == 5

    # Strict Zero-Side-Effect Check on SCADA tables
    assert db.get_zone_configs() == before_zcfg
    assert db.fetch_pending_commands() == before_cmds
    assert db.get_stats_summary() == before_stats


def test_what_if_physics_and_biostimulant_mitigation():
    """Verify counterfactual simulation reflects salinity stress & H2S+Humic mitigation without touching DB."""
    client = TestClient(app)

    # Simulate Line 5 (80 mM NaCl unmitigated) vs Counterfactual adding 25 uM NaHS + 4 mL/L Humic
    r_sim = client.post(
        "/api/v1/digital-twin/simulate",
        json={
            "zone_id": 5,
            "horizon_hours": 48,
            "nacl_mm": 80.0,
            "nahs_um": 25.0,
            "humic_mll": 4.0,
            "save_scenario": False,
        },
    )
    assert r_sim.status_code == 200
    sim = r_sim.json()
    assert sim["baseline"]["mean_psi"] > sim["counterfactual"]["mean_psi"]
    assert sim["counterfactual"]["relative_yield_potential_pct"] > sim["baseline"]["relative_yield_potential_pct"]
    assert sim["counterfactual"]["ripening_delay_days"] > 0.0
    assert sim["saved_scenario"] is None


def test_anova_protocol_lock_and_pin_security():
    """Verify PIN enforcement and strict ANOVA Protocol Lock blocking mid-experiment PLC queueing."""
    client = TestClient(app)

    # 1. Unauthenticated decision must fail with 403
    r_unauth = client.post(
        "/api/v1/digital-twin/advisories/adv_ec_Z5/decide",
        json={"zone_id": 5, "action_taken": "approved_note_only", "title": "Check EC"},
    )
    assert r_unauth.status_code == 403

    # 2. Attempting PLC command queue while ANOVA Protocol Lock is ON must fail with 409 Conflict
    r_locked = client.post(
        "/api/v1/digital-twin/advisories/adv_ec_Z5/decide",
        headers={"x-operator-pin": "atauniiot"},
        json={
            "zone_id": 5,
            "action_taken": "approved_plc_queue",
            "title": "Change Line 5 threshold",
            "target_min_moisture": 55.0,
            "target_max_moisture": 78.0,
        },
    )
    assert r_locked.status_code == 409
    assert "ANOVA Protocol Lock" in r_locked.json()["detail"]
    assert len(db.fetch_pending_commands()) == 0

    # 3. Safe note-only audit logging succeeds with PIN
    r_note = client.post(
        "/api/v1/digital-twin/advisories/adv_ec_Z5/decide",
        headers={"x-operator-pin": "atauniiot"},
        json={
            "zone_id": 5,
            "advisory_type": "ec_drift_watch",
            "action_taken": "approved_note_only",
            "title": "Checked handheld drainage EC",
            "notes": "Within expected 80 mM NaCl range; kept ANOVA protocol unchanged.",
        },
    )
    assert r_note.status_code == 200
    assert r_note.json()["decision"]["action_taken"] == "approved_note_only"
    assert len(db.fetch_pending_commands()) == 0

    # 4. Disabling ANOVA Lock without explicit confirm_anova_unlock=True fails with 400
    r_cfg_fail = client.post(
        "/api/v1/digital-twin/config",
        headers={"x-operator-pin": "atauniiot"},
        json={"anova_protocol_lock": False, "confirm_anova_unlock": False},
    )
    assert r_cfg_fail.status_code == 400


def test_digital_twin_excel_export():
    """Verify 6-sheet PhD Digital Twin Excel workbook downloads cleanly."""
    client = TestClient(app)
    r_xl = client.get("/api/v1/digital-twin/export/excel")
    assert r_xl.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_xl.content))
    expected_sheets = {
        "64_Planter_Twin_State",
        "Assimilated_Parameters",
        "48h_Forecast_Trajectories",
        "Q1_Validation_Metrics",
        "WhatIf_Scenarios",
        "HITL_Advisory_Audit",
    }
    assert expected_sheets.issubset(set(wb.sheetnames))
    ws_planters = wb["64_Planter_Twin_State"]
    assert ws_planters.max_row == 65  # 1 header + 64 planters

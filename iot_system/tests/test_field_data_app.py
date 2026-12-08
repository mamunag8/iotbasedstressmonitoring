"""
Comprehensive Automated Tests for the Isolated Mobile-First PhD Field, Instrument AI,
Lab/Harvest, Batch/Single Treatment, HOBO Climate Logger & Professor A4 Print App (/data-app).
"""

import base64
import io
import os
import sys
import tempfile

import openpyxl
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "cloud_backend")))

_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp_db.name}"

from app import database as db
from app import field_data_ai as fai
from app import field_data_db as fdb
from app.main import app

PIN_HEADERS = {"X-Operator-Pin": "atauniiot"}


@pytest.fixture(autouse=True)
def isolated_field_db(tmp_path, monkeypatch):
    test_db = tmp_path / "field_app_test.db"
    photo_dir = tmp_path / "field_photos"
    photo_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(db, "DATABASE_URL", f"sqlite:///{test_db}")
    monkeypatch.setattr(fai, "get_photo_storage_root", lambda: str(photo_dir))
    db.init_db()
    fdb.init_field_data_db()
    yield


def test_data_app_page_and_pin_security():
    client = TestClient(app)
    r_page = client.get("/data-app")
    assert r_page.status_code == 200
    assert "PhD Field &amp; Lab Data" in r_page.text

    r_man = client.get("/data-app/manifest.json")
    assert r_man.status_code == 200
    assert r_man.json()["short_name"] == "PhD Data"

    # Unauthenticated write must be rejected with 403
    r_unauth = client.post(
        "/api/v1/field-data/measurements",
        json={
            "fertigation_arm": "IoT",
            "treatment_no": "T1",
            "replicate_no": "R1",
            "plant_no": "P1",
            "parameter_key": "plant_height_cm",
            "manual_value": 42.5,
        },
    )
    assert r_unauth.status_code == 403


def test_dual_column_manual_and_ai_measurements_edit_and_summary():
    client = TestClient(app)

    # 1. Save manual morphology measurements across IoT & Manual arms
    for rep, h_val in [("R1", 40.0), ("R2", 42.0), ("R3", 44.0), ("R4", 46.0)]:
        resp = client.post(
            "/api/v1/field-data/measurements",
            headers=PIN_HEADERS,
            json={
                "experiment_code": "EXP2",
                "measured_at": "2026-11-16T10:00:00Z",
                "fertigation_arm": "IoT",
                "treatment_no": "T1",
                "replicate_no": rep,
                "plant_no": "P1",
                "parameter_key": "plant_height_cm",
                "manual_value": h_val,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["record"]["final_value"] == h_val

    # 2. Save Porometer reading with BOTH AI value and Manual confirmation in separate columns
    r_poro = client.post(
        "/api/v1/field-data/measurements",
        headers=PIN_HEADERS,
        json={
            "experiment_code": "EXP2",
            "measured_at": "2026-11-16T12:30:00Z",
            "fertigation_arm": "IoT",
            "treatment_no": "T6",
            "replicate_no": "R2",
            "plant_no": "P1",
            "parameter_key": "stomatal_conductance_gs",
            "manual_value": 168.4,
            "ai_value": 168.4,
            "ai_secondary_value": 168.4,
            "verification_status": "dual_ai_consensus",
            "ai_confidence": 0.99,
            "ai_model": "google/gemini-2.5-flash + openai/gpt-4o-mini",
            "notes": "Midday abaxial leaf 3",
        },
    )
    assert r_poro.status_code == 200
    poro_rec = r_poro.json()["record"]
    assert poro_rec["manual_value"] == 168.4
    assert poro_rec["ai_value"] == 168.4
    assert poro_rec["final_value"] == 168.4
    assert poro_rec["entry_mode"] == "manual_plus_ai"
    assert poro_rec["plc_zone_id"] == 6
    assert poro_rec["plc_sensor_id"] == 14  # (2 - 1)*8 + 6 = 14

    # 3. Inline edit & verify edit_history_json preserves previous value
    rec_id = poro_rec["record_id"]
    r_edit = client.put(
        f"/api/v1/field-data/measurements/{rec_id}",
        headers=PIN_HEADERS,
        json={"manual_value": 168.5, "final_value": 168.5, "notes": "Verified LCD decimal"},
    )
    assert r_edit.status_code == 200
    edited = r_edit.json()["record"]
    assert edited["final_value"] == 168.5
    assert len(edited["edit_history"]) == 1
    assert edited["edit_history"][0]["prev_final_value"] == 168.4

    # 4. Query summary statistics
    r_list = client.get("/api/v1/field-data/measurements?experiment_code=EXP2")
    assert r_list.status_code == 200
    summary = r_list.json()["summary"]
    assert summary["total_records"] == 5
    t1_height = [s for s in summary["summary_rows"] if s["parameter_key"] == "plant_height_cm" and s["treatment_no"] == "T1"][0]
    assert t1_height["n"] == 4
    assert t1_height["mean"] == 43.0


def test_dual_ai_vision_consensus_and_mismatch_detection(monkeypatch):
    client = TestClient(app)

    # Save API key via PIN-protected endpoint
    r_cfg = client.post(
        "/api/v1/field-data/ai-settings",
        headers=PIN_HEADERS,
        json={
            "provider": "openrouter",
            "openrouter_api_key": "sk-or-v1-testkey1234567890",
            "primary_model": "google/gemini-2.5-flash",
            "secondary_model": "openai/gpt-4o-mini",
            "dual_verify_enabled": True,
        },
    )
    assert r_cfg.status_code == 200
    assert r_cfg.json()["ai_settings"]["has_openrouter_key"] is True
    assert "testkey" not in r_cfg.json()["ai_settings"]["openrouter_key_masked"]

    # Fake 1x1 PNG
    tiny_png = base64.b64encode(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    ).decode("ascii")

    # Case A: Both models agree -> dual_ai_consensus
    async def mock_agree(api_key, model, b64_str, mime_type, prompt):
        return {
            "primary_value": 25.4,
            "detected_unit": "C",
            "confidence": 0.98,
            "unreadable": False,
            "extra_fields": {"stomatal_conductance_gs": 210.5, "porometer_leaf_temp_c": 25.4},
            "_model_used": model,
        }

    monkeypatch.setattr(fai, "_call_openrouter_vision", mock_agree)
    r_ok = client.post(
        "/api/v1/field-data/ai-read",
        headers=PIN_HEADERS,
        json={"image_base64": f"data:image/png;base64,{tiny_png}", "parameter_key": "porometer_leaf_temp_c"},
    )
    assert r_ok.status_code == 200
    d_ok = r_ok.json()
    assert d_ok["verification_status"] == "dual_ai_consensus"
    assert d_ok["consensus_matched"] is True
    assert d_ok["ai_value"] == 25.4

    # Verify saved photo is served properly
    r_photo = client.get(d_ok["photo_url"])
    assert r_photo.status_code == 200

    # Case B: Models disagree (16.1 vs 18.1 LCD 6/8 glare) -> flagged_mismatch!
    async def mock_disagree(api_key, model, b64_str, mime_type, prompt):
        val = 16.1 if "gemini" in model else 18.1
        return {
            "primary_value": val,
            "detected_unit": "mmol/m2/s",
            "confidence": 0.85,
            "unreadable": False,
            "extra_fields": {},
            "_model_used": model,
        }

    monkeypatch.setattr(fai, "_call_openrouter_vision", mock_disagree)
    r_mis = client.post(
        "/api/v1/field-data/ai-read",
        headers=PIN_HEADERS,
        json={"image_base64": tiny_png, "parameter_key": "stomatal_conductance_gs"},
    )
    assert r_mis.status_code == 200
    d_mis = r_mis.json()
    assert d_mis["verification_status"] == "flagged_mismatch"
    assert d_mis["consensus_matched"] is False
    assert d_mis["ai_value"] == 16.1
    assert d_mis["ai_secondary_value"] == 18.1


def test_group_treatment_logging_hobo_upload_and_excel_export():
    client = TestClient(app)

    # 1. Group Treatment Application across all 32 H2S planters (IoT + Manual x T2,T4,T6,T8 x R1..R4)
    r_trt = client.post(
        "/api/v1/field-data/treatments",
        headers=PIN_HEADERS,
        json={
            "experiment_code": "EXP2",
            "applied_at": "2026-11-16T09:45:00Z",
            "target_arms": ["IoT", "Manual"],
            "target_treatments": ["T2", "T4", "T6", "T8"],
            "target_replicates": ["R1", "R2", "R3", "R4"],
            "application_type": "nahs_humic_pulse",
            "nahs_um": 25.0,
            "nahs_stock_mg_100ml": 80.09,
            "humic_mll": 4.0,
            "volume_per_planter_l": 1.0,
            "solution_ec_uscm": 2350,
            "solution_ph": 6.02,
            "hours_after_morning_irrig": 2.5,
            "notes": "Delivered within 20 min",
        },
    )
    assert r_trt.status_code == 200
    assert r_trt.json()["treatment"]["affected_planters_count"] == 32

    # Verify mirrored into existing Stress Studio treatment_applications for IoT zones 2,4,6,8
    stress_trts = client.get("/api/v1/stress/treatments").json()["treatments"]
    assert len(stress_trts) == 4

    # 2. HOBO CSV Upload (with HOBO plot header row + Temp C + RH % + Lux -> auto VPD)
    hobo_csv = (
        "Plot Title: Sera 5 IoT Half\n"
        "#,Date Time,Temp °C,RH %,Intensity Lux\n"
        "1,11/16/26 12:00:00 PM,26.0,55.0,18500\n"
        "2,11/16/26 12:05:00 PM,26.5,53.0,19200\n"
    ).encode("utf-8")

    r_hobo = client.post(
        "/api/v1/field-data/climate/upload?filename=hobo_sera5.csv&logger_type=generic_climate&location_tag=IoT_Half",
        headers=PIN_HEADERS,
        content=hobo_csv,
    )
    assert r_hobo.status_code == 200
    assert r_hobo.json()["rows_inserted"] == 2

    # Re-uploading same file skips duplicates
    r_hobo_dup = client.post(
        "/api/v1/field-data/climate/upload?filename=hobo_sera5.csv&logger_type=generic_climate&location_tag=IoT_Half",
        headers=PIN_HEADERS,
        content=hobo_csv,
    )
    assert r_hobo_dup.json()["rows_inserted"] == 0
    assert r_hobo_dup.json()["rows_skipped_duplicate"] == 2

    c_sum = client.get("/api/v1/field-data/climate/summary").json()
    assert c_sum["location_stats"][0]["mean_vpd_kpa"] > 1.0

    # 3. Add a measurement and verify 5-sheet Excel export
    client.post(
        "/api/v1/field-data/measurements",
        headers=PIN_HEADERS,
        json={
            "fertigation_arm": "Manual",
            "treatment_no": "T8",
            "replicate_no": "R3",
            "plant_no": "P2",
            "parameter_key": "shoot_fw_g",
            "manual_value": 184.55,
            "ai_value": 184.55,
        },
    )
    r_xlsx = client.get("/api/v1/field-data/export/excel?experiment_code=EXP2")
    assert r_xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
    assert wb.sheetnames == [
        "Tidy_Measurements",
        "ANOVA_Wide_By_Planter",
        "Summary_Mean_SE",
        "Treatments_Log",
        "HOBO_Climate_Data",
    ]


def test_exp2_64_plot_field_layout_and_walk_controls():
    client = TestClient(app)

    cat = client.get("/api/v1/field-data/catalog").json()
    layout = cat["exp2_field_layout"]
    assert len(layout) == 64

    # Every (arm, rep, treatment) combination is unique (32 IoT + 32 Manual)
    keys = {(p["arm"], p["rep"], p["treatment"]) for p in layout}
    assert len(keys) == 64
    assert len([p for p in layout if p["arm"] == "IoT"]) == 32
    assert len([p for p in layout if p["arm"] == "Manual"]) == 32

    # Every (col, rep) coordinate is unique across Cols 1..16 x R1..R4
    coords = {(p["col"], p["rep"]) for p in layout}
    assert len(coords) == 64

    # Verify exact boundary plots from Sera 5 64-plot randomization poster
    lookup = {(p["col"], p["rep"]): p["treatment"] for p in layout}
    assert (lookup[(1, "R1")], lookup[(4, "R1")], lookup[(5, "R1")], lookup[(8, "R1")]) == ("T1", "T3", "T5", "T7")
    assert (lookup[(1, "R4")], lookup[(4, "R4")], lookup[(5, "R4")], lookup[(8, "R4")]) == ("T3", "T1", "T5", "T6")
    assert (lookup[(9, "R1")], lookup[(12, "R1")], lookup[(13, "R1")], lookup[(16, "R1")]) == ("T7", "T5", "T3", "T1")
    assert (lookup[(9, "R4")], lookup[(12, "R4")], lookup[(13, "R4")], lookup[(16, "R4")]) == ("T6", "T5", "T1", "T3")

    # Verify /data-app contains the interactive 64-plot field map & walk sequence logic
    html = client.get("/data-app").text
    assert "fieldMapSection" in html
    assert "buildWalkSequence" in html
    assert "computeNextTargetObj" in html
    assert "guideModal" in html
    assert "multiAiStatusStrip" in html
    assert "chkSaveAllGroupChannels" in html
    assert "selPlantsPerPlanter" in html


def test_group_multi_value_screen_photo_records_together_with_time(monkeypatch):
    client = TestClient(app)

    client.post(
        "/api/v1/field-data/ai-settings",
        headers=PIN_HEADERS,
        json={
            "provider": "openrouter",
            "openrouter_api_key": "sk-or-v1-testkey1234567890",
            "primary_model": "google/gemini-2.5-flash",
            "secondary_model": "openai/gpt-4o-mini",
            "dual_verify_enabled": True,
        },
    )

    tiny_png = base64.b64encode(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    ).decode("ascii")

    async def mock_sc1(api_key, model, b64_str, mime_type, prompt):
        return {
            "primary_value": 31.6,
            "detected_unit": "mmol/m2/s",
            "screen_time": "00:11",
            "instrument_detected": "Decagon SC-1 Leaf Porometer",
            "confidence": 0.99,
            "unreadable": False,
            "extra_fields": {
                "stomatal_conductance_gs": 31.6,
                "porometer_leaf_temp_c": 23.1,
                "porometer_sensor_temp_c": 22.9,
                "porometer_leaf_rh_pct": 58.9,
                "porometer_sensor_rh_pct": 48.3,
            },
            "_model_used": model,
        }

    monkeypatch.setattr(fai, "_call_openrouter_vision", mock_sc1)

    r_ai = client.post(
        "/api/v1/field-data/ai-read",
        headers=PIN_HEADERS,
        json={"image_base64": tiny_png, "parameter_key": "stomatal_conductance_gs"},
    )
    assert r_ai.status_code == 200
    d = r_ai.json()
    assert d["verification_status"] == "dual_ai_consensus"
    assert d["screen_time"] == "00:11"
    assert len(d["extra_fields"]) == 5
    assert d["extra_fields_secondary"]["porometer_leaf_rh_pct"] == 58.9
    assert all(d["extra_fields_consensus"].values())

    # Record all 5 channels together with exact shared timestamp
    shared_ts = "2026-11-16T14:38:00+03:00"
    bulk_items = [
        {
            "experiment_code": "EXP2",
            "measured_at": shared_ts,
            "fertigation_arm": "IoT",
            "treatment_no": "T4",
            "replicate_no": "R2",
            "plant_no": "P1",
            "parameter_key": k,
            "ai_value": v,
            "ai_secondary_value": d["extra_fields_secondary"][k],
            "verification_status": d["verification_status"],
            "photo_rel_path": d["photo_rel_path"],
            "notes": f"[Decagon SC-1] [Meter Clock: {d['screen_time']}]",
        }
        for k, v in d["extra_fields"].items()
    ]
    r_bulk = client.post("/api/v1/field-data/measurements/bulk", headers=PIN_HEADERS, json={"items": bulk_items})
    assert r_bulk.status_code == 200
    assert r_bulk.json()["saved_count"] == 5
    recs = r_bulk.json()["records"]
    assert all(r["measured_at"] == shared_ts for r in recs)
    assert all(r["ai_value"] is not None and r["manual_value"] is None for r in recs)


def test_bugfix_regressions_protocol_colors_pseudorep_hobo_and_edits():
    client = TestClient(app)

    # 1. Protocol & Unified Color Check (T3 = 4HS Orange, T4 = 25H2S+4HS Red, T7 = Salt+4HS, T8 = Salt+25H2S+4HS)
    cat = client.get("/api/v1/field-data/catalog").json()
    exp2 = cat["exp2_treatments"]
    assert exp2["T3"]["nahs_um"] == 0.0 and exp2["T3"]["humic_mll"] == 4.0 and exp2["T3"]["header_hex"] == "#E65100"
    assert exp2["T4"]["nahs_um"] == 25.0 and exp2["T4"]["humic_mll"] == 4.0 and exp2["T4"]["header_hex"] == "#C62828"
    assert exp2["T7"]["nacl_mm"] == 80.0 and exp2["T7"]["nahs_um"] == 0.0 and exp2["T7"]["humic_mll"] == 4.0
    assert exp2["T8"]["nacl_mm"] == 80.0 and exp2["T8"]["nahs_um"] == 25.0 and exp2["T8"]["humic_mll"] == 4.0

    # 2. GLC-196R Hardware Sensor Mapping: R1..R3 -> 1..24; R4 -> plc_sensor_id is None (Zone Avg)
    r3_res = client.post(
        "/api/v1/field-data/measurements",
        headers=PIN_HEADERS,
        json={
            "experiment_code": "EXP2",
            "measured_at": "2026-11-16T23:59:59.500+03:00",
            "fertigation_arm": "IoT",
            "treatment_no": "T8",
            "replicate_no": "R3",
            "plant_no": "P1",
            "parameter_key": "spad_chlorophyll",
            "manual_value": 48.0,
        },
    ).json()["record"]
    assert r3_res["plc_zone_id"] == 8
    assert r3_res["plc_sensor_id"] == 24

    r4_res = client.post(
        "/api/v1/field-data/measurements",
        headers=PIN_HEADERS,
        json={
            "experiment_code": "EXP2",
            "measured_at": "2026-11-16T23:59:59.850+03:00",
            "fertigation_arm": "IoT",
            "treatment_no": "T8",
            "replicate_no": "R4",
            "plant_no": "P1",
            "parameter_key": "spad_chlorophyll",
            "ai_value": 50.0,
            "notes": 'Leaf "3" abaxial \'ok\'',
        },
    ).json()["record"]
    assert r4_res["plc_zone_id"] == 8
    assert r4_res["plc_sensor_id"] is None
    assert r4_res["entry_mode"] == "ai_photo"

    # 3. Date End-Boundary Check (23:59:59.850+03:00 included when filtering end_date=2026-11-16)
    day_q = client.get("/api/v1/field-data/measurements?experiment_code=EXP2&start_date=2026-11-16&end_date=2026-11-16").json()
    assert len(day_q["records"]) == 2

    # 4. Inline Edit updates entry_mode (ai_photo -> manual_plus_ai -> ai_photo when manual_value cleared)
    rec_id = r4_res["record_id"]
    upd1 = client.put(
        f"/api/v1/field-data/measurements/{rec_id}",
        headers=PIN_HEADERS,
        json={"manual_value": 50.2, "final_value": 50.2},
    ).json()["record"]
    assert upd1["entry_mode"] == "manual_plus_ai"
    assert upd1["manual_value"] == 50.2
    assert upd1["ai_value"] == 50.0

    upd2 = client.put(
        f"/api/v1/field-data/measurements/{rec_id}",
        headers=PIN_HEADERS,
        json={"manual_value": None, "final_value": 50.0},
    ).json()["record"]
    assert upd2["manual_value"] is None
    assert upd2["ai_value"] == 50.0
    assert upd2["entry_mode"] == "ai_photo"

    # 5. Anti-Pseudoreplication Summary Check: 4 Replicates x 2 Sub-samples (P1, P2) -> n == 4, n_samples == 8
    bulk_subsamples = []
    for rep, p1_v, p2_v in [("R1", 10.0, 12.0), ("R2", 14.0, 16.0), ("R3", 18.0, 20.0), ("R4", 22.0, 24.0)]:
        bulk_subsamples.append({
            "experiment_code": "EXP2", "measured_at": "2026-11-16T11:00:00+03:00",
            "fertigation_arm": "IoT", "treatment_no": "T5", "replicate_no": rep,
            "plant_no": "P1", "parameter_key": "stem_diameter_mm", "manual_value": p1_v,
        })
        bulk_subsamples.append({
            "experiment_code": "EXP2", "measured_at": "2026-11-16T11:01:00+03:00",
            "fertigation_arm": "IoT", "treatment_no": "T5", "replicate_no": rep,
            "plant_no": "P2", "parameter_key": "stem_diameter_mm", "manual_value": p2_v,
        })
    client.post("/api/v1/field-data/measurements/bulk", headers=PIN_HEADERS, json={"items": bulk_subsamples})
    sum_resp = client.get("/api/v1/field-data/measurements?experiment_code=EXP2&parameter_key=stem_diameter_mm").json()["summary"]
    sr = sum_resp["summary_rows"][0]
    # Replicate means are [11, 15, 19, 23] -> n=4, mean=17.0, SD=sqrt(80/3)=5.164, SE=5.164/2=2.582
    assert sr["n"] == 4
    assert sr["n_samples"] == 8
    assert sr["mean"] == 17.0
    assert sr["se"] == 2.582

    # 6. Separate Date + Time Columns in HOBO CSV Upload
    split_hobo_csv = (
        "#,Date,Time,Temp °C,RH %\n"
        "1,2026-11-16,13:00:00,25.0,60.0\n"
        "2,2026-11-16,13:15:00,25.5,58.0\n"
    ).encode("utf-8")
    r_split = client.post(
        "/api/v1/field-data/climate/upload?filename=hobo_split.csv&logger_type=hobo_temp_rh&location_tag=Manual_Half",
        headers=PIN_HEADERS,
        content=split_hobo_csv,
    )
    assert r_split.status_code == 200
    assert r_split.json()["rows_inserted"] == 2

    # 7. UI JS Helper Presence Check
    html = client.get("/data-app").text
    assert "openEditModalById" in html
    assert "toLocalOffsetIso" in html
    assert "fmtLocalTime" in html
    assert "populateFilterTreatments" in html
    assert "_drainageAutoPlanter" in html


def test_bulk_selection_bulk_edit_and_bulk_delete():
    client = TestClient(app)

    # 1. PIN security on bulk endpoints
    assert client.post("/api/v1/field-data/measurements/bulk-delete", json={"record_ids": ["x"]}).status_code == 403
    assert client.post(
        "/api/v1/field-data/measurements/bulk-update",
        json={"record_ids": ["x"], "updates": {"treatment_no": "T4"}},
    ).status_code == 403
    assert client.post("/api/v1/field-data/treatments/bulk-delete", json={"batch_ids": ["x"]}).status_code == 403

    # 2. Insert 4 measurement rows on IoT-T2-R1 (P1, Truss 2)
    created = client.post(
        "/api/v1/field-data/measurements/bulk",
        headers=PIN_HEADERS,
        json={
            "items": [
                {
                    "experiment_code": "EXP2",
                    "measured_at": "2026-11-16T15:00:00+03:00",
                    "fertigation_arm": "IoT",
                    "treatment_no": "T2",
                    "replicate_no": "R1",
                    "plant_no": "P1",
                    "truss_no": 2,
                    "parameter_key": pkey,
                    "manual_value": val,
                    "notes": "Initial",
                }
                for pkey, val in [
                    ("plant_height_cm", 40.0),
                    ("stem_diameter_mm", 8.0),
                    ("leaf_count", 12.0),
                    ("spad_chlorophyll", 45.0),
                ]
            ]
        },
    ).json()["records"]
    assert len(created) == 4
    all_ids = [r["record_id"] for r in created]

    # 3. Bulk Edit all 4 rows: move to Manual-T4-R2 P2, clear truss_no, append note, and +0.5 calibration offset
    r_upd = client.post(
        "/api/v1/field-data/measurements/bulk-update",
        headers=PIN_HEADERS,
        json={
            "record_ids": all_ids,
            "updates": {
                "fertigation_arm": "Manual",
                "treatment_no": "T4",
                "replicate_no": "R2",
                "plant_no": "P2",
                "truss_no": None,
                "verification_status": "human_confirmed",
                "notes": "Moved from T2",
            },
            "notes_mode": "append",
            "value_mode": "adjust",
            "scale_factor": 1.0,
            "add_offset": 0.5,
        },
    )
    assert r_upd.status_code == 200
    upd_data = r_upd.json()
    assert upd_data["updated_count"] == 4
    for orig, u in zip(created, upd_data["records"]):
        assert u["planter_code"] == "Manual-T4-R2"
        assert u["treatment_code"] == "M-C-H2S+HS"
        assert u["nahs_um"] == 25.0 and u["humic_mll"] == 4.0
        assert u["plant_no"] == "P2"
        assert u["truss_no"] is None
        assert u["final_value"] == orig["final_value"] + 0.5
        assert u["notes"] == "Initial | Moved from T2"
        assert len(u["edit_history"]) == 1
        assert u["edit_history"][0]["prev_planter_code"] == "IoT-T2-R1"

    # 4. Bulk Edit subset (2 rows) with value_mode="set" and notes_mode="replace"
    r_set = client.post(
        "/api/v1/field-data/measurements/bulk-update",
        headers=PIN_HEADERS,
        json={
            "record_ids": all_ids[:2],
            "updates": {"final_value": 99.0, "manual_value": 99.0, "notes": "Standardized"},
            "value_mode": "set",
            "notes_mode": "replace",
        },
    )
    assert r_set.status_code == 200
    assert all(r["final_value"] == 99.0 and r["notes"] == "Standardized" for r in r_set.json()["records"])

    # 5. Bulk Delete 3 selected rows -> 1 remaining
    r_del = client.post(
        "/api/v1/field-data/measurements/bulk-delete",
        headers=PIN_HEADERS,
        json={"record_ids": all_ids[:3]},
    )
    assert r_del.status_code == 200
    assert r_del.json()["deleted_count"] == 3
    rem = client.get("/api/v1/field-data/measurements?experiment_code=EXP2").json()["records"]
    assert len(rem) == 1 and rem[0]["record_id"] == all_ids[3]

    # 6. Bulk Delete treatment logs
    t_ids = []
    for t_code in ("T2", "T3"):
        tr = client.post(
            "/api/v1/field-data/treatments",
            headers=PIN_HEADERS,
            json={
                "experiment_code": "EXP2",
                "applied_at": "2026-11-16T10:00:00+03:00",
                "target_arms": ["Manual"],
                "target_treatments": [t_code],
                "target_replicates": ["R1"],
                "application_type": "nahs_humic_pulse",
                "sync_to_stress_studio": False,
            },
        ).json()["treatment"]
        t_ids.append(tr["batch_app_id"])

    r_tdel = client.post(
        "/api/v1/field-data/treatments/bulk-delete",
        headers=PIN_HEADERS,
        json={"batch_ids": t_ids},
    )
    assert r_tdel.status_code == 200
    assert r_tdel.json()["deleted_count"] == 2
    assert len(client.get("/api/v1/field-data/treatments?experiment_code=EXP2").json()["treatments"]) == 0

    # 7. UI Bulk Controls Check
    html = client.get("/data-app").text
    for marker in ("bulkActionBar", "bulkEditModal", "submitBulkEdit", "bulkDeleteSelected", "onDashRowChkClick", "toggleSelectAllRecent", "bulkDeleteSelectedTreatments"):
        assert marker in html


def test_custom_multiparam_multiphoto_dibl_7in1_and_multiparam_print(monkeypatch):
    client = TestClient(app)

    # 1. Verify DIBL FarmHub Soil 7-in-1 channels in catalog
    cat = client.get("/api/v1/field-data/catalog").json()
    pmap = {p["key"]: p for p in cat["parameters"]}
    for fh_key in (
        "hh_soil_vwc_pct",
        "hh_soil_temp_c",
        "hh_soil_ec_uscm",
        "hh_soil_ph",
        "hh_soil_n_mgkg",
        "hh_soil_p_mgkg",
        "hh_soil_k_mgkg",
        "hh_soil_tds_ppm",
        "hh_leaf_wetness_pct",
    ):
        assert fh_key in pmap
        assert pmap[fh_key]["ai_profile"] == "dibl_farmhub_7in1_lcd"

    # 2. Configure AI key & test DIBL FarmHub 7-in-1 Dual-AI extraction (including alias normalization)
    client.post(
        "/api/v1/field-data/ai-settings",
        headers=PIN_HEADERS,
        json={
            "provider": "openrouter",
            "openrouter_api_key": "sk-or-v1-testkey1234567890",
            "primary_model": "google/gemini-2.5-flash",
            "secondary_model": "openai/gpt-4o",
            "dual_verify_enabled": True,
        },
    )
    tiny_png = base64.b64encode(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    ).decode("ascii")

    async def mock_farmhub(api_key, model, b64_str, mime_type, prompt):
        return {
            "primary_value": 54.2,
            "detected_unit": "%",
            "instrument_detected": "DIBL FarmHub Soil 7-in-1",
            "instrument_type": "dibl_farmhub_7in1",
            "confidence": 0.99,
            "unreadable": False,
            "extra_fields": {
                "moisture": 54.2,
                "temp": 21.8,
                "ec": 2450,
                "ph": 6.12,
                "n": 142,
                "p": 58,
                "k": 215,
            },
            "_model_used": model,
        }

    monkeypatch.setattr(fai, "_call_openrouter_vision", mock_farmhub)
    r_fh = client.post(
        "/api/v1/field-data/ai-read",
        headers=PIN_HEADERS,
        json={"image_base64": tiny_png, "parameter_key": "auto_detect"},
    )
    assert r_fh.status_code == 200
    d_fh = r_fh.json()
    assert d_fh["verification_status"] == "dual_ai_consensus"
    assert d_fh["instrument_type"] == "dibl_farmhub_7in1"
    assert d_fh["extra_fields"] == {
        "hh_soil_vwc_pct": 54.2,
        "hh_soil_temp_c": 21.8,
        "hh_soil_ec_uscm": 2450.0,
        "hh_soil_ph": 6.12,
        "hh_soil_n_mgkg": 142.0,
        "hh_soil_p_mgkg": 58.0,
        "hh_soil_k_mgkg": 215.0,
    }

    # 3. Upload 4 more separate photos for SPAD, Porometer, IR Leaf, and IR Root-Zone on the same planter
    photos = {"farmhub": d_fh["photo_rel_path"]}
    for tag in ("spad", "poro", "ir_leaf", "ir_root"):
        r_save = client.post(
            "/api/v1/field-data/ai-read",
            headers=PIN_HEADERS,
            json={"image_base64": tiny_png, "parameter_key": "generic", "save_only": True},
        ).json()
        photos[tag] = r_save["photo_rel_path"]
    assert len(set(photos.values())) == 5  # 5 distinct saved photo files!

    # 4. Submit all 17 single-planter parameters together (P1 for leaf/plant + Planter for Soil 7-in-1 & Root Probe)
    shared_ts = "2026-11-18T12:15:00+03:00"
    base_unit = {
        "experiment_code": "EXP2",
        "measured_at": shared_ts,
        "fertigation_arm": "IoT",
        "treatment_no": "T4",
        "replicate_no": "R1",
    }
    items = [
        {**base_unit, "plant_no": "P1", "parameter_key": "plant_height_cm", "manual_value": 48.5},
        {**base_unit, "plant_no": "P1", "parameter_key": "stem_diameter_mm", "manual_value": 8.42},
        {**base_unit, "plant_no": "P1", "parameter_key": "spad_value", "ai_value": 47.6, "photo_rel_path": photos["spad"]},
        {**base_unit, "plant_no": "P1", "parameter_key": "stomatal_conductance_gs", "ai_value": 182.4, "photo_rel_path": photos["poro"]},
        {**base_unit, "plant_no": "P1", "parameter_key": "porometer_leaf_temp_c", "ai_value": 23.1, "photo_rel_path": photos["poro"]},
        {**base_unit, "plant_no": "P1", "parameter_key": "porometer_leaf_rh_pct", "ai_value": 58.9, "photo_rel_path": photos["poro"]},
        {**base_unit, "plant_no": "P1", "parameter_key": "porometer_sensor_temp_c", "ai_value": 22.9, "photo_rel_path": photos["poro"]},
        {**base_unit, "plant_no": "P1", "parameter_key": "porometer_sensor_rh_pct", "ai_value": 48.3, "photo_rel_path": photos["poro"]},
        {**base_unit, "plant_no": "P1", "parameter_key": "ir_leaf_temp_c", "ai_value": 22.4, "photo_rel_path": photos["ir_leaf"]},
        {**base_unit, "plant_no": "Planter", "parameter_key": "probe_root_temp_c", "ai_value": 20.6, "photo_rel_path": photos["ir_root"]},
        *[
            {**base_unit, "plant_no": "Planter", "parameter_key": k, "ai_value": v, "photo_rel_path": photos["farmhub"]}
            for k, v in d_fh["extra_fields"].items()
        ],
    ]
    r_bulk = client.post("/api/v1/field-data/measurements/bulk", headers=PIN_HEADERS, json={"items": items})
    assert r_bulk.status_code == 200
    saved_recs = {r["parameter_key"]: r for r in r_bulk.json()["records"]}
    assert len(saved_recs) == 17

    # Each instrument kept its exact independent photo_rel_path!
    assert saved_recs["spad_value"]["photo_rel_path"] == photos["spad"]
    assert saved_recs["stomatal_conductance_gs"]["photo_rel_path"] == photos["poro"]
    assert saved_recs["ir_leaf_temp_c"]["photo_rel_path"] == photos["ir_leaf"]
    assert saved_recs["probe_root_temp_c"]["photo_rel_path"] == photos["ir_root"]
    assert saved_recs["hh_soil_n_mgkg"]["photo_rel_path"] == photos["farmhub"]
    assert saved_recs["ir_leaf_temp_c"]["plant_no"] == "P1"
    assert saved_recs["hh_soil_n_mgkg"]["plant_no"] == "Planter"

    # 5. Multi-Parameter Selection & Exact Parameter Order in Query + Excel Export
    selected_order = ["hh_soil_n_mgkg", "ir_leaf_temp_c", "stomatal_conductance_gs", "spad_value"]
    param_qs = ",".join(selected_order)
    r_flt = client.get(f"/api/v1/field-data/measurements?experiment_code=EXP2&parameter_key={param_qs}").json()
    assert len(r_flt["records"]) == 4
    summary_keys = [sr["parameter_key"] for sr in r_flt["summary"]["summary_rows"]]
    assert summary_keys == selected_order

    r_xlsx = client.get(f"/api/v1/field-data/export/excel?experiment_code=EXP2&parameter_key={param_qs}")
    assert r_xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
    ws_wide = wb["ANOVA_Wide_By_Planter"]
    wide_headers = [cell.value for cell in ws_wide[1]][8:]
    assert wide_headers == [
        "FarmHub Soil Nitrogen (N) (mg/kg)",
        "IR Leaf Surface Temp (°C)",
        "Stomatal Conductance (gs) (mmol/m2/s)",
        "SPAD Chlorophyll (SPAD)",
    ]

    # 6. Verify new Multi-Parameter + Multi-Photo + Print Matrix UI markers
    html = client.get("/data-app").text
    for marker in (
        "multiParamCustomizer",
        "fileBatchMultiPhotos",
        "handleSlotFilesSelected",
        "handleBatchMultiPhotosSelected",
        "fltParamDrawer",
        "selPrintTableLayout",
        "selPrintOrientation",
        "chkTagSoilAsPlanter",
    ):
        assert marker in html


def test_senspanel_farmhub_iot_settings_parsing_and_fetch(monkeypatch):
    from app import senspanel_client as spc

    client = TestClient(app)

    # 1. Default SensPanel settings pre-populated for Atauni Horticulture Lab
    r_cfg = client.get("/api/v1/field-data/senspanel/settings")
    assert r_cfg.status_code == 200
    cfg = r_cfg.json()
    assert cfg["host"] == "https://master.senspanel.com"
    assert cfg["realm"] == "dibl-iot"
    assert cfg["username"] == "mamun"
    assert cfg["asset_id"] == "2mWXRIxC1RkAgedIvsdKJc"
    assert cfg["has_password"] is False
    assert "password" not in cfg

    # 2. Saving settings requires Operator PIN
    r_unauth = client.post("/api/v1/field-data/senspanel/settings", json={"password": "secret"})
    assert r_unauth.status_code == 403

    r_save = client.post(
        "/api/v1/field-data/senspanel/settings",
        headers=PIN_HEADERS,
        json={"password": "test-sp-password", "default_port": 0},
    )
    assert r_save.status_code == 200
    assert r_save.json()["senspanel_settings"]["has_password"] is True
    assert "password" not in r_save.json()["senspanel_settings"]

    # 3. Parse live FarmHub OpenRemote asset JSON (auto-detects active Port 2 when Port 1 is '--')
    sample_asset = {
        "id": "2mWXRIxC1RkAgedIvsdKJc",
        "name": "Atauni Horticulture Lab",
        "type": "farmhub",
        "attributes": {
            "SystemData": {
                "value": {
                    "Name": "Atauni Horticulture Lab",
                    "Heartbeat": "19:52    08 Dec Tue",
                    "NetworkStrength": "-65",
                    "Uptime": "1h 26m",
                },
                "timestamp": 1796737962804,
            },
            "EnvData": {
                "value": {"temperature0": "16.9", "humidity0": "49.3", "light": "25"},
                "timestamp": 1796737962804,
            },
            "NPKData": {
                "value": {
                    "moisture01": "--",
                    "temperature01": "--",
                    "ec01": "--",
                    "ph01": "--",
                    "n-nitrogen01": "--",
                    "p-phosphorus01": "--",
                    "k-potassium01": "--",
                    "moisture02": "63.4",
                    "temperature02": "21.8",
                    "ec02": "2480",
                    "ph02": "6.4",
                    "n-nitrogen02": "142",
                    "p-phosphorus02": "58",
                    "k-potassium02": "215",
                },
                "timestamp": 1796737962804,
            },
        },
    }
    parsed = spc.parse_farmhub_asset_payload(sample_asset, requested_port=0, parameter_key="hh_soil_ec_uscm")
    assert parsed["status"] == "ok"
    assert parsed["port_used"] == 2
    assert parsed["available_ports"] == [2]
    assert parsed["primary_value"] == 2480.0
    assert parsed["extra_fields"] == {
        "hh_soil_vwc_pct": 63.4,
        "hh_soil_temp_c": 21.8,
        "hh_soil_ec_uscm": 2480.0,
        "hh_soil_ph": 6.4,
        "hh_soil_n_mgkg": 142.0,
        "hh_soil_p_mgkg": 58.0,
        "hh_soil_k_mgkg": 215.0,
    }
    assert parsed["verification_status"] == "iot_direct"
    assert parsed["ai_model"] == "senspanel_farmhub_iot"

    # 4. Disconnected probe (all '--') returns no_probe_data cleanly
    empty_asset = {
        "id": "2mWXRIxC1RkAgedIvsdKJc",
        "name": "Atauni Horticulture Lab",
        "attributes": {
            "SystemData": {"value": {"Name": "Atauni Horticulture Lab", "Heartbeat": "19:52"}},
            "NPKData": {"value": {"moisture01": "--", "ec01": "--"}},
        },
    }
    parsed_empty = spc.parse_farmhub_asset_payload(empty_asset, requested_port=0)
    assert parsed_empty["status"] == "no_probe_data"
    assert parsed_empty["extra_fields"] == {}

    # 5. Live fetch API endpoint (mocked client) + UI markers
    async def _fake_fetch(parameter_key=None, port=None, asset_id_override=None):
        return spc.parse_farmhub_asset_payload(sample_asset, requested_port=port or 0, parameter_key=parameter_key)

    monkeypatch.setattr(spc, "fetch_live_farmhub_reading", _fake_fetch)
    r_fetch = client.post(
        "/api/v1/field-data/senspanel/fetch",
        headers=PIN_HEADERS,
        json={"parameter_key": "hh_soil_ph"},
    )
    assert r_fetch.status_code == 200
    body = r_fetch.json()
    assert body["status"] == "ok"
    assert body["primary_value"] == 6.4
    assert len(body["extra_fields"]) == 7

    html = client.get("/data-app").text
    for marker in (
        "btnFetchSensPanelSingle",
        "btnFetchSensPanelBatch",
        "fetchSensPanelLive",
        "cfgSpHost",
        "cfgSpAssetId",
        "saveSensPanelSettings",
    ):
        assert marker in html

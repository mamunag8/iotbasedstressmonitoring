"""
FastAPI Router for Sera 5 64-Planter Hybrid Digital Twin (/digital-twin).

Strict Safety & Isolation Guarantees:
- Read-only state, forecast, validation, and What-If endpoints NEVER write to
  SCADA (`zone_configs`, `pending_commands`, `telemetry_batches`, `sensor_readings`)
  or Field Data (`field_measurements`) tables.
- All mutating endpoints require Operator Security PIN (`x-operator-pin`).
- ANOVA Protocol Lock (ON by default) blocks any PLC threshold/valve queueing from
  the Digital Twin unless explicitly unlocked with PIN + `confirm_anova_unlock=True`.
"""

import io
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

import openpyxl
from openpyxl.styles import Font, PatternFill
from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import database as db
from . import dt_db
from . import dt_engine

router = APIRouter()


def _verify_pin(pin_header: Optional[str]) -> None:
    expected = os.getenv("OPERATOR_SECURITY_PIN", "atauniiot").strip().lower()
    supplied = (pin_header or "").strip().lower()
    if supplied != expected:
        raise HTTPException(
            status_code=403,
            detail="Read-Only Mode: Valid Operator Security PIN (x-operator-pin) is required for this action.",
        )


class WhatIfSimulateRequest(BaseModel):
    zone_id: int = Field(5, ge=1, le=8)
    horizon_hours: int = Field(48, ge=6, le=168)
    min_moisture: Optional[float] = Field(None, ge=20.0, le=85.0)
    max_moisture: Optional[float] = Field(None, ge=30.0, le=95.0)
    nacl_mm: Optional[float] = Field(None, ge=0.0, le=150.0)
    nahs_um: Optional[float] = Field(None, ge=0.0, le=200.0)
    humic_mll: Optional[float] = Field(None, ge=0.0, le=20.0)
    temp_delta_c: float = Field(0.0, ge=-8.0, le=10.0)
    leaching_boost_pct: float = Field(0.0, ge=-15.0, le=25.0)
    save_scenario: bool = False
    scenario_name: Optional[str] = "What-If Scenario"
    created_by: Optional[str] = "Mamunur Reza"


class AdvisoryDecisionRequest(BaseModel):
    zone_id: Optional[int] = Field(None, ge=1, le=8)
    advisory_type: str = "operational"
    title: str = "Digital Twin Advisory"
    action_taken: str = Field("approved_note_only", description="approved_note_only | approved_plc_queue | dismissed")
    notes: Optional[str] = ""
    decided_by: Optional[str] = "Mamunur Reza"
    target_min_moisture: Optional[float] = Field(None, ge=25.0, le=80.0)
    target_max_moisture: Optional[float] = Field(None, ge=40.0, le=92.0)


class DTConfigUpdateRequest(BaseModel):
    operating_mode: Optional[str] = None
    anova_protocol_lock: Optional[bool] = None
    confirm_anova_unlock: bool = False
    forecast_horizon_hours: Optional[int] = Field(None, ge=6, le=168)
    assimilation_window_hours: Optional[int] = Field(None, ge=24, le=720)
    tank_refill_alert_l: Optional[float] = Field(None, ge=5.0, le=80.0)
    ec_drift_alert_pct: Optional[float] = Field(None, ge=3.0, le=50.0)
    pulse_interval_days: Optional[int] = Field(None, ge=3, le=30)
    last_pulse_date: Optional[str] = None


@router.get("/digital-twin", response_class=HTMLResponse)
async def web_digital_twin_studio():
    """Serve the isolated Sera 5 64-Planter Digital Twin Web Studio."""
    html_path = os.path.join(os.path.dirname(__file__), "digital_twin.html")
    try:
        with open(html_path, "r", encoding="utf-8") as f:
            return HTMLResponse(
                f.read(),
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )
    except FileNotFoundError:
        return HTMLResponse("<h1>Sera 5 Digital Twin Studio is Loading...</h1>")


@router.get("/api/v1/digital-twin/state")
async def get_digital_twin_state_api(persist_params: bool = Query(False)):
    """Return full live + assimilated 64-planter Digital Twin state (read-only by default)."""
    return dt_engine.compute_full_digital_twin_state(persist_params=persist_params)


@router.get("/api/v1/digital-twin/forecast")
async def get_digital_twin_forecast_api(
    zone_id: Optional[int] = Query(None, ge=1, le=8),
    hours: int = Query(48, ge=6, le=168),
):
    """Return forward ODE forecast trajectories (+6h..+168h) for one or all 8 fertigation lines."""
    state = dt_engine.compute_full_digital_twin_state(persist_params=False)
    cal_rules = db.get_calibration_rules()
    start_dt = dt_engine._parse_iso(state["telemetry_recorded_at"])
    max_on_min = float(cal_rules.get("max_valve_on_min", 25.0))
    soak_min = float(cal_rules.get("valve_soak_cooldown_min", 45.0))
    line_flow_lph = float(cal_rules.get("nominal_line_flow_lph", dt_engine.DEFAULT_LINE_FLOW_LPH))

    z_ids = [zone_id] if zone_id is not None else list(range(1, 9))
    forecasts: Dict[str, Any] = {}
    for zid in z_ids:
        z_sum = next(z for z in state["zones"] if z["zone_id"] == zid)
        forecasts[str(zid)] = dt_engine.simulate_zone_forward(
            zone_id=zid,
            init_vwc=z_sum["avg_vwc_pct"],
            init_pore_ec_uscm=z_sum["avg_pore_ec_uscm"],
            init_temp_c=z_sum["avg_soil_temp_c"],
            init_ph=z_sum["avg_soil_ph"],
            start_dt_utc=start_dt,
            horizon_hours=hours,
            zone_params=z_sum["assimilated_params"],
            min_moisture=z_sum["min_moisture"],
            max_moisture=z_sum["max_moisture"],
            max_valve_on_min=max_on_min,
            soak_cooldown_min=soak_min,
            nominal_line_flow_lph=line_flow_lph,
            nacl_mm=z_sum["nacl_mm"],
            nahs_um=z_sum["nahs_um"],
            humic_mll=z_sum["humic_mll"],
            solution_ec_uscm=z_sum["target_pore_ec_uscm"],
            init_valve_open=z_sum["valve_open"],
        )

    return {
        "generated_at": state["generated_at"],
        "telemetry_recorded_at": state["telemetry_recorded_at"],
        "horizon_hours": hours,
        "forecasts": forecasts,
    }


@router.post("/api/v1/digital-twin/simulate")
async def run_digital_twin_simulation_api(
    req: WhatIfSimulateRequest,
    x_operator_pin: Optional[str] = Header(None),
):
    """
    Pure read-only counterfactual What-If simulator.
    Only persists to `dt_simulations` if `save_scenario=True` with valid Operator PIN.
    """
    result = dt_engine.run_what_if_simulation(
        zone_id=req.zone_id,
        horizon_hours=req.horizon_hours,
        min_moisture=req.min_moisture,
        max_moisture=req.max_moisture,
        nacl_mm=req.nacl_mm,
        nahs_um=req.nahs_um,
        humic_mll=req.humic_mll,
        temp_delta_c=req.temp_delta_c,
        leaching_boost_pct=req.leaching_boost_pct,
    )
    saved_record = None
    if req.save_scenario:
        _verify_pin(x_operator_pin)
        saved_record = dt_db.save_simulation(
            name=req.scenario_name or f"Line {req.zone_id} What-If",
            zone_id=req.zone_id,
            params=result["inputs"],
            summary=result["deltas"],
            created_by=req.created_by or "Mamunur Reza",
        )
    result["saved_scenario"] = saved_record
    return result


@router.get("/api/v1/digital-twin/simulations")
async def list_saved_simulations_api(limit: int = Query(50, ge=1, le=200)):
    return {"simulations": dt_db.list_simulations(limit=limit)}


@router.get("/api/v1/digital-twin/validation")
async def get_digital_twin_validation_api(
    horizon_hours: int = Query(6, ge=1, le=48),
    window_hours: int = Query(336, ge=24, le=1440),
    persist: bool = Query(False),
):
    """Run rolling-origin hindcast & virtual soft-sensor parity validation (R2, RMSE, MAE, Bias, NSE)."""
    return dt_engine.run_hindcast_validation(
        horizon_hours=horizon_hours,
        window_hours=window_hours,
        persist=persist,
    )


@router.get("/api/v1/digital-twin/advisories")
async def get_digital_twin_advisories_api():
    state = dt_engine.compute_full_digital_twin_state(persist_params=False)
    return {
        "safety_status": state["safety_status"],
        "advisories": state["advisories"],
        "decision_history": dt_db.list_advisory_decisions(limit=50),
    }


@router.post("/api/v1/digital-twin/advisories/{advisory_id}/decide")
async def decide_digital_twin_advisory_api(
    advisory_id: str,
    req: AdvisoryDecisionRequest,
    x_operator_pin: Optional[str] = Header(None),
):
    """
    Human-in-the-Loop advisory decision endpoint (Operator PIN required).
    Strictly blocks PLC command queueing when `anova_protocol_lock` is ON.
    """
    _verify_pin(x_operator_pin)
    allowed_actions = {"approved_note_only", "approved_plc_queue", "dismissed"}
    if req.action_taken not in allowed_actions:
        raise HTTPException(status_code=400, detail=f"action_taken must be one of {sorted(allowed_actions)}")

    cfg = dt_db.get_dt_config()
    anova_locked = bool(cfg.get("anova_protocol_lock", True))
    plc_cmd_id: Optional[str] = None

    if req.action_taken == "approved_plc_queue":
        if anova_locked:
            raise HTTPException(
                status_code=409,
                detail=(
                    "ANOVA Protocol Lock is ON: Mid-experiment PLC threshold/valve queueing from "
                    "the Digital Twin is blocked to protect split-split-plot statistical validity. "
                    "Use 'approved_note_only' to log this advisory safely, or explicitly unlock ANOVA Protocol Lock."
                ),
            )
        if req.zone_id is None:
            raise HTTPException(status_code=400, detail="zone_id is required for approved_plc_queue")
        if req.target_min_moisture is None or req.target_max_moisture is None:
            raise HTTPException(status_code=400, detail="target_min_moisture and target_max_moisture are required")
        if req.target_min_moisture >= req.target_max_moisture:
            raise HTTPException(status_code=400, detail="target_min_moisture must be less than target_max_moisture")

        cmd = db.queue_control_command(
            zone_id=req.zone_id,
            command_type="dt_hitl_threshold_update",
            auto_mode=True,
            min_moisture=req.target_min_moisture,
            max_moisture=req.target_max_moisture,
            requested_by=f"dt_hitl:{req.decided_by or 'Mamunur Reza'}",
        )
        plc_cmd_id = cmd.get("cmd_id")

    decision = dt_db.log_advisory_decision(
        advisory_id=advisory_id,
        zone_id=req.zone_id,
        advisory_type=req.advisory_type,
        title=req.title,
        action_taken=req.action_taken,
        anova_lock_state=anova_locked,
        plc_command_id=plc_cmd_id,
        notes=req.notes or "",
        decided_by=req.decided_by or "Mamunur Reza",
    )
    return {"status": "recorded", "decision": decision}


@router.get("/api/v1/digital-twin/config")
async def get_digital_twin_config_api():
    return {"config": dt_db.get_dt_config()}


@router.post("/api/v1/digital-twin/config")
async def update_digital_twin_config_api(
    req: DTConfigUpdateRequest,
    x_operator_pin: Optional[str] = Header(None),
):
    _verify_pin(x_operator_pin)
    if req.anova_protocol_lock is False and not req.confirm_anova_unlock:
        raise HTTPException(
            status_code=400,
            detail="Explicit confirm_anova_unlock=True is required to disable ANOVA Protocol Lock.",
        )
    updated = dt_db.update_dt_config(req.model_dump(exclude={"confirm_anova_unlock"}, exclude_none=True))
    return {"status": "updated", "config": updated}


@router.get("/api/v1/digital-twin/export/excel")
async def export_digital_twin_excel_api(
    horizon_hours: int = Query(48, ge=6, le=168),
    validation_horizon_hours: int = Query(6, ge=1, le=48),
):
    """Export 6-sheet Q1-ready PhD Digital Twin Research Workbook (.xlsx)."""
    state = dt_engine.compute_full_digital_twin_state(persist_params=False)
    val_report = dt_engine.run_hindcast_validation(horizon_hours=validation_horizon_hours, persist=False)
    sims = dt_db.list_simulations(limit=100)
    decisions = dt_db.list_advisory_decisions(limit=200)

    wb = openpyxl.Workbook()
    header_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)

    def _style_header(ws: Any) -> None:
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font

    # Sheet 1: 64-Planter Digital Twin State
    ws1 = wb.active
    ws1.title = "64_Planter_Twin_State"
    ws1.append([
        "Plot Code", "Arm", "Rep", "Col", "Treatment", "Zone ID", "Salt Zone",
        "Sensor Mode", "PLC Sensor ID", "Confidence (%)", "VWC (%)", "Pore EC (uS/cm)",
        "Pore EC (dS/m)", "Osmotic Potential (MPa)", "Soil pH", "Soil Temp (C)",
        "Active H2S(aq) (uM)", "Composite PSI", "Plant Vitality PVI", "Rel. Yield Potential (%)",
        "H2S Ripening Shift (d)", "Innovation VWC (%)", "Height (cm)", "Stem Dia (mm)",
        "Leaves", "SPAD", "gs (mmol/m2s)", "IR T_leaf (C)",
    ])
    _style_header(ws1)
    for p in state["planters"]:
        bio = p.get("assimilated_biometrics") or {}
        ws1.append([
            p["plot_code"], p["arm"], p["rep"], p["col"], p["treatment"], p["zone_id"], p["salt_zone"],
            p["sensor_mode"], p["sensor_id"], p["confidence_pct"], p["vwc_pct"], p["pore_ec_uscm"],
            p["pore_ec_dsm"], p["osmotic_potential_mpa"], p["soil_ph"], p["soil_temp_c"],
            p["active_h2s_um"], p["psi"], p["pvi"], p["relative_yield_pct"],
            p["ripening_delay_days"], p["innovation_vwc_pct"],
            bio.get("plant_height_cm"), bio.get("stem_diameter_mm"), bio.get("leaf_count"),
            bio.get("spad_value"), bio.get("stomatal_conductance_gs"), bio.get("ir_leaf_temp_c"),
        ])

    # Sheet 2: Assimilated Zone Parameters & Tank Reserves
    ws2 = wb.create_sheet(title="Assimilated_Parameters")
    ws2.append([
        "Zone ID", "Treatment", "IoT Code", "NaCl (mM)", "NaHS (uM)", "Humic (mL/L)",
        "Active Min VWC (%)", "Active Max VWC (%)", "k_ET (%/hr)", "k_Drain (%/hr)",
        "Gain (%/L)", "Leaching Eff (eta_L)", "Dry-Down Segments (N)", "Next Valve ETA (hr)",
        "48h Pred Water (L/line)", "48h Pred Cycles", "Tank Reserve (L)", "Tank Refill ETA (d)",
    ])
    _style_header(ws2)
    tank_map = {t["tank_id"]: t for t in state["tanks"]}
    for z in state["zones"]:
        ap = z["assimilated_params"]
        tk = tank_map.get(z["zone_id"]) or {}
        ws2.append([
            z["zone_id"], z["treatment"], z["code_iot"], z["nacl_mm"], z["nahs_um"], z["humic_mll"],
            z["min_moisture"], z["max_moisture"], ap["k_et_pct_per_hr"], ap["k_drain_pct_per_hr"],
            ap["gain_pct_per_liter"], ap["eta_leach"], ap.get("n_drydown_segments", 0),
            z["next_irrigation_eta_hr"], z["predicted_48h_water_l"], z["predicted_48h_cycles"],
            tk.get("estimated_remaining_l"), tk.get("refill_eta_days"),
        ])

    # Sheet 3: 48h Forward Forecast Trajectories
    ws3 = wb.create_sheet(title="48h_Forecast_Trajectories")
    ws3.append([
        "Zone ID", "Timestamp (UTC)", "Hour Offset", "Pred VWC (%)", "Pred Pore EC (uS/cm)",
        "Osmotic Potential (MPa)", "Pred Valve Open", "Pred PSI", "Cumul Water (L/line)",
    ])
    _style_header(ws3)
    for zid_str, fc in state["forecasts"].items():
        for pt in fc.get("trajectory", []):
            ws3.append([
                int(zid_str), pt["timestamp"], pt["hour_offset"], pt["vwc_pct"], pt["pore_ec_uscm"],
                pt["osmotic_potential_mpa"], 1 if pt["valve_open"] else 0, pt["predicted_psi"],
                pt["cumulative_water_line_l"],
            ])

    # Sheet 4: Q1 Validation Metrics
    ws4 = wb.create_sheet(title="Q1_Validation_Metrics")
    ws4.append(["Scope", "Channel", "Horizon (h)", "N", "R2", "RMSE", "MAE", "Bias", "NSE"])
    _style_header(ws4)
    oh = val_report["overall_hindcast"]
    ws4.append(["Overall Rolling Hindcast", "VWC (%)", val_report["horizon_hours"], oh["vwc_pct"]["n"], oh["vwc_pct"]["r2"], oh["vwc_pct"]["rmse"], oh["vwc_pct"]["mae"], oh["vwc_pct"]["bias"], oh["vwc_pct"]["nse"]])
    ws4.append(["Overall Rolling Hindcast", "Pore EC (uS/cm)", val_report["horizon_hours"], oh["pore_ec_uscm"]["n"], oh["pore_ec_uscm"]["r2"], oh["pore_ec_uscm"]["rmse"], oh["pore_ec_uscm"]["mae"], oh["pore_ec_uscm"]["bias"], oh["pore_ec_uscm"]["nse"]])
    vh = val_report["virtual_soft_sensor_vs_handheld"]
    ws4.append(["Virtual Soft-Sensor vs Handheld (R4 + Manual)", "VWC (%)", 0, vh["vwc_pct"]["n"], vh["vwc_pct"]["r2"], vh["vwc_pct"]["rmse"], vh["vwc_pct"]["mae"], vh["vwc_pct"]["bias"], vh["vwc_pct"]["nse"]])
    ws4.append(["Virtual Soft-Sensor vs Handheld (R4 + Manual)", "Pore EC (uS/cm)", 0, vh["pore_ec_uscm"]["n"], vh["pore_ec_uscm"]["r2"], vh["pore_ec_uscm"]["rmse"], vh["pore_ec_uscm"]["mae"], vh["pore_ec_uscm"]["bias"], vh["pore_ec_uscm"]["nse"]])
    for pz in val_report["per_zone"]:
        mv = pz["vwc"]
        me = pz["pore_ec"]
        ws4.append([f"Line {pz['zone_id']} ({pz['code_iot']})", "VWC (%)", val_report["horizon_hours"], mv["n"], mv["r2"], mv["rmse"], mv["mae"], mv["bias"], mv["nse"]])
        ws4.append([f"Line {pz['zone_id']} ({pz['code_iot']})", "Pore EC (uS/cm)", val_report["horizon_hours"], me["n"], me["r2"], me["rmse"], me["mae"], me["bias"], me["nse"]])

    # Sheet 5: Saved What-If Scenarios
    ws5 = wb.create_sheet(title="WhatIf_Scenarios")
    ws5.append(["Sim ID", "Created At", "Name", "Zone ID", "Inputs JSON", "Deltas JSON", "Created By"])
    _style_header(ws5)
    for s in sims:
        ws5.append([s["sim_id"], s["created_at"], s["name"], s["zone_id"], str(s["params"]), str(s["summary"]), s["created_by"]])

    # Sheet 6: HITL Advisory Audit
    ws6 = wb.create_sheet(title="HITL_Advisory_Audit")
    ws6.append(["Decision ID", "Advisory ID", "Decided At", "Zone ID", "Type", "Title", "Action Taken", "ANOVA Lock", "PLC Cmd ID", "Notes", "Decided By"])
    _style_header(ws6)
    for d in decisions:
        ws6.append([
            d["decision_id"], d["advisory_id"], d["decided_at"], d["zone_id"], d["advisory_type"],
            d["title"], d["action_taken"], "LOCKED" if d["anova_lock_state"] else "UNLOCKED",
            d.get("plc_command_id"), d.get("notes"), d["decided_by"],
        ])

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    filename = f"Sera5_Exp2_Digital_Twin_Report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

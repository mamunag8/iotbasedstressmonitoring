"""
Isolated Database Layer for Sera 5 64-Planter Hybrid Digital Twin (/digital-twin).

100% Additive & Non-Intrusive:
- Creates only its own dedicated `dt_*` tables (`dt_twin_configs`, `dt_calibrated_params`,
  `dt_simulations`, `dt_advisory_decisions`, `dt_validation_runs`).
- NEVER alters, deletes, or mutates any existing PLC/HMI SCADA (`telemetry_batches`,
  `sensor_readings`, `zone_configs`, `valve_events`) or Field App (`field_measurements`) table.
- Supports both PostgreSQL 16 (production Coolify VPS) and SQLite (Edge/Local PC).
"""

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from . import database as db


DEFAULT_DT_CONFIG: Dict[str, Any] = {
    "config_id": 1,
    "operating_mode": "SHADOW_PREDICTIVE",  # SHADOW_PREDICTIVE | ADVISORY_HITL
    "anova_protocol_lock": 1,               # 1 = ON (strictly blocks automatic/mid-trial PLC threshold changes)
    "forecast_horizon_hours": 48,
    "assimilation_window_hours": 168,
    "tank_refill_alert_l": 20.0,
    "ec_drift_alert_pct": 12.0,
    "pulse_interval_days": 10,
    "last_pulse_date": "2026-12-03",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_pg() -> bool:
    return bool(db.IS_POSTGRES)


def _ph() -> str:
    return "%s" if _is_pg() else "?"


def _row_to_dict(cur: Any, row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return {k: row[k] for k in row.keys()}
    cols = [d[0] for d in (cur.description or [])]
    return dict(zip(cols, row))


def init_dt_db() -> None:
    """Create all isolated dt_* tables and seed default safe SHADOW_PREDICTIVE + ANOVA Lock config."""
    now = _now_iso()
    with db.get_conn() as conn:
        cur = conn.cursor()
        if _is_pg():
            cur.execute("""
                CREATE TABLE IF NOT EXISTS dt_twin_configs (
                    config_id INTEGER PRIMARY KEY,
                    operating_mode TEXT NOT NULL DEFAULT 'SHADOW_PREDICTIVE',
                    anova_protocol_lock INTEGER NOT NULL DEFAULT 1,
                    forecast_horizon_hours INTEGER NOT NULL DEFAULT 48,
                    assimilation_window_hours INTEGER NOT NULL DEFAULT 168,
                    tank_refill_alert_l REAL NOT NULL DEFAULT 20.0,
                    ec_drift_alert_pct REAL NOT NULL DEFAULT 12.0,
                    pulse_interval_days INTEGER NOT NULL DEFAULT 10,
                    last_pulse_date TEXT NOT NULL DEFAULT '2026-12-03',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dt_calibrated_params (
                    param_key TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    zone_id INTEGER,
                    plot_code TEXT,
                    k_et_pct_per_hr REAL NOT NULL DEFAULT 0.42,
                    k_drain_pct_per_hr REAL NOT NULL DEFAULT 1.85,
                    gain_pct_per_liter REAL NOT NULL DEFAULT 6.8,
                    eta_leach REAL NOT NULL DEFAULT 0.20,
                    rep_bias_vwc REAL NOT NULL DEFAULT 0.0,
                    rep_bias_ec REAL NOT NULL DEFAULT 0.0,
                    n_samples INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dt_simulations (
                    sim_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    name TEXT NOT NULL,
                    zone_id INTEGER,
                    params_json TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    created_by TEXT NOT NULL DEFAULT 'Mamunur Reza'
                );
                CREATE INDEX IF NOT EXISTS idx_dt_sim_created ON dt_simulations(created_at DESC);

                CREATE TABLE IF NOT EXISTS dt_advisory_decisions (
                    decision_id TEXT PRIMARY KEY,
                    advisory_id TEXT NOT NULL,
                    decided_at TEXT NOT NULL,
                    zone_id INTEGER,
                    advisory_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    action_taken TEXT NOT NULL,
                    anova_lock_state INTEGER NOT NULL DEFAULT 1,
                    plc_command_id TEXT,
                    notes TEXT,
                    decided_by TEXT NOT NULL DEFAULT 'Mamunur Reza'
                );
                CREATE INDEX IF NOT EXISTS idx_dt_adv_decided ON dt_advisory_decisions(decided_at DESC);

                CREATE TABLE IF NOT EXISTS dt_validation_runs (
                    run_id TEXT PRIMARY KEY,
                    computed_at TEXT NOT NULL,
                    horizon_hours INTEGER NOT NULL,
                    metrics_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dt_val_computed ON dt_validation_runs(computed_at DESC);
            """)
            cur.execute(
                """
                INSERT INTO dt_twin_configs (
                    config_id, operating_mode, anova_protocol_lock,
                    forecast_horizon_hours, assimilation_window_hours,
                    tank_refill_alert_l, ec_drift_alert_pct,
                    pulse_interval_days, last_pulse_date, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (config_id) DO NOTHING
                """,
                (
                    1,
                    DEFAULT_DT_CONFIG["operating_mode"],
                    DEFAULT_DT_CONFIG["anova_protocol_lock"],
                    DEFAULT_DT_CONFIG["forecast_horizon_hours"],
                    DEFAULT_DT_CONFIG["assimilation_window_hours"],
                    DEFAULT_DT_CONFIG["tank_refill_alert_l"],
                    DEFAULT_DT_CONFIG["ec_drift_alert_pct"],
                    DEFAULT_DT_CONFIG["pulse_interval_days"],
                    DEFAULT_DT_CONFIG["last_pulse_date"],
                    now,
                ),
            )
        else:
            cur.executescript("""
                CREATE TABLE IF NOT EXISTS dt_twin_configs (
                    config_id INTEGER PRIMARY KEY,
                    operating_mode TEXT NOT NULL DEFAULT 'SHADOW_PREDICTIVE',
                    anova_protocol_lock INTEGER NOT NULL DEFAULT 1,
                    forecast_horizon_hours INTEGER NOT NULL DEFAULT 48,
                    assimilation_window_hours INTEGER NOT NULL DEFAULT 168,
                    tank_refill_alert_l REAL NOT NULL DEFAULT 20.0,
                    ec_drift_alert_pct REAL NOT NULL DEFAULT 12.0,
                    pulse_interval_days INTEGER NOT NULL DEFAULT 10,
                    last_pulse_date TEXT NOT NULL DEFAULT '2026-12-03',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dt_calibrated_params (
                    param_key TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    zone_id INTEGER,
                    plot_code TEXT,
                    k_et_pct_per_hr REAL NOT NULL DEFAULT 0.42,
                    k_drain_pct_per_hr REAL NOT NULL DEFAULT 1.85,
                    gain_pct_per_liter REAL NOT NULL DEFAULT 6.8,
                    eta_leach REAL NOT NULL DEFAULT 0.20,
                    rep_bias_vwc REAL NOT NULL DEFAULT 0.0,
                    rep_bias_ec REAL NOT NULL DEFAULT 0.0,
                    n_samples INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS dt_simulations (
                    sim_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    name TEXT NOT NULL,
                    zone_id INTEGER,
                    params_json TEXT NOT NULL,
                    summary_json TEXT NOT NULL,
                    created_by TEXT NOT NULL DEFAULT 'Mamunur Reza'
                );
                CREATE INDEX IF NOT EXISTS idx_dt_sim_created ON dt_simulations(created_at DESC);

                CREATE TABLE IF NOT EXISTS dt_advisory_decisions (
                    decision_id TEXT PRIMARY KEY,
                    advisory_id TEXT NOT NULL,
                    decided_at TEXT NOT NULL,
                    zone_id INTEGER,
                    advisory_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    action_taken TEXT NOT NULL,
                    anova_lock_state INTEGER NOT NULL DEFAULT 1,
                    plc_command_id TEXT,
                    notes TEXT,
                    decided_by TEXT NOT NULL DEFAULT 'Mamunur Reza'
                );
                CREATE INDEX IF NOT EXISTS idx_dt_adv_decided ON dt_advisory_decisions(decided_at DESC);

                CREATE TABLE IF NOT EXISTS dt_validation_runs (
                    run_id TEXT PRIMARY KEY,
                    computed_at TEXT NOT NULL,
                    horizon_hours INTEGER NOT NULL,
                    metrics_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dt_val_computed ON dt_validation_runs(computed_at DESC);
            """)
            cur.execute(
                """
                INSERT OR IGNORE INTO dt_twin_configs (
                    config_id, operating_mode, anova_protocol_lock,
                    forecast_horizon_hours, assimilation_window_hours,
                    tank_refill_alert_l, ec_drift_alert_pct,
                    pulse_interval_days, last_pulse_date, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    DEFAULT_DT_CONFIG["operating_mode"],
                    DEFAULT_DT_CONFIG["anova_protocol_lock"],
                    DEFAULT_DT_CONFIG["forecast_horizon_hours"],
                    DEFAULT_DT_CONFIG["assimilation_window_hours"],
                    DEFAULT_DT_CONFIG["tank_refill_alert_l"],
                    DEFAULT_DT_CONFIG["ec_drift_alert_pct"],
                    DEFAULT_DT_CONFIG["pulse_interval_days"],
                    DEFAULT_DT_CONFIG["last_pulse_date"],
                    now,
                ),
            )


def get_dt_config() -> Dict[str, Any]:
    init_dt_db()
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM dt_twin_configs WHERE config_id = 1")
        row = cur.fetchone()
        if not row:
            out = dict(DEFAULT_DT_CONFIG)
            out["updated_at"] = _now_iso()
            return out
        d = _row_to_dict(cur, row)
        d["anova_protocol_lock"] = bool(d.get("anova_protocol_lock", 1))
        return d


def update_dt_config(updates: Dict[str, Any]) -> Dict[str, Any]:
    current = get_dt_config()
    allowed_mode = {"SHADOW_PREDICTIVE", "ADVISORY_HITL"}
    mode = str(updates.get("operating_mode", current["operating_mode"])).upper()
    if mode not in allowed_mode:
        mode = current["operating_mode"]

    anova_lock = int(bool(updates.get("anova_protocol_lock", current["anova_protocol_lock"])))
    horizon = max(6, min(168, int(updates.get("forecast_horizon_hours", current["forecast_horizon_hours"]))))
    assim = max(24, min(720, int(updates.get("assimilation_window_hours", current["assimilation_window_hours"]))))
    tank_alert = max(5.0, min(80.0, float(updates.get("tank_refill_alert_l", current["tank_refill_alert_l"]))))
    ec_alert = max(3.0, min(50.0, float(updates.get("ec_drift_alert_pct", current["ec_drift_alert_pct"]))))
    pulse_days = max(3, min(30, int(updates.get("pulse_interval_days", current["pulse_interval_days"]))))
    last_pulse = str(updates.get("last_pulse_date", current["last_pulse_date"])).strip()[:10] or "2026-12-03"
    now = _now_iso()
    p = _ph()

    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"""
            UPDATE dt_twin_configs
            SET operating_mode = {p},
                anova_protocol_lock = {p},
                forecast_horizon_hours = {p},
                assimilation_window_hours = {p},
                tank_refill_alert_l = {p},
                ec_drift_alert_pct = {p},
                pulse_interval_days = {p},
                last_pulse_date = {p},
                updated_at = {p}
            WHERE config_id = 1
            """,
            (mode, anova_lock, horizon, assim, tank_alert, ec_alert, pulse_days, last_pulse, now),
        )
    return get_dt_config()


def upsert_calibrated_params(rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    init_dt_db()
    now = _now_iso()
    p = _ph()
    with db.get_conn() as conn:
        cur = conn.cursor()
        for r in rows:
            vals = (
                str(r["param_key"]),
                str(r.get("scope", "zone")),
                r.get("zone_id"),
                r.get("plot_code"),
                float(r.get("k_et_pct_per_hr", 0.42)),
                float(r.get("k_drain_pct_per_hr", 1.85)),
                float(r.get("gain_pct_per_liter", 6.8)),
                float(r.get("eta_leach", 0.20)),
                float(r.get("rep_bias_vwc", 0.0)),
                float(r.get("rep_bias_ec", 0.0)),
                int(r.get("n_samples", 0)),
                now,
            )
            if _is_pg():
                cur.execute(
                    f"""
                    INSERT INTO dt_calibrated_params (
                        param_key, scope, zone_id, plot_code,
                        k_et_pct_per_hr, k_drain_pct_per_hr, gain_pct_per_liter,
                        eta_leach, rep_bias_vwc, rep_bias_ec, n_samples, updated_at
                    ) VALUES ({', '.join([p]*12)})
                    ON CONFLICT (param_key) DO UPDATE SET
                        k_et_pct_per_hr = EXCLUDED.k_et_pct_per_hr,
                        k_drain_pct_per_hr = EXCLUDED.k_drain_pct_per_hr,
                        gain_pct_per_liter = EXCLUDED.gain_pct_per_liter,
                        eta_leach = EXCLUDED.eta_leach,
                        rep_bias_vwc = EXCLUDED.rep_bias_vwc,
                        rep_bias_ec = EXCLUDED.rep_bias_ec,
                        n_samples = EXCLUDED.n_samples,
                        updated_at = EXCLUDED.updated_at
                    """,
                    vals,
                )
            else:
                cur.execute(
                    f"""
                    INSERT OR REPLACE INTO dt_calibrated_params (
                        param_key, scope, zone_id, plot_code,
                        k_et_pct_per_hr, k_drain_pct_per_hr, gain_pct_per_liter,
                        eta_leach, rep_bias_vwc, rep_bias_ec, n_samples, updated_at
                    ) VALUES ({', '.join([p]*12)})
                    """,
                    vals,
                )


def list_calibrated_params(scope: Optional[str] = None) -> List[Dict[str, Any]]:
    init_dt_db()
    p = _ph()
    with db.get_conn() as conn:
        cur = conn.cursor()
        if scope:
            cur.execute(f"SELECT * FROM dt_calibrated_params WHERE scope = {p} ORDER BY param_key", (scope,))
        else:
            cur.execute("SELECT * FROM dt_calibrated_params ORDER BY scope, param_key")
        return [_row_to_dict(cur, r) for r in cur.fetchall()]


def save_simulation(
    name: str,
    zone_id: Optional[int],
    params: Dict[str, Any],
    summary: Dict[str, Any],
    created_by: str = "Mamunur Reza",
) -> Dict[str, Any]:
    init_dt_db()
    sim_id = f"sim_{uuid.uuid4().hex[:12]}"
    now = _now_iso()
    p = _ph()
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"""
            INSERT INTO dt_simulations (sim_id, created_at, name, zone_id, params_json, summary_json, created_by)
            VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})
            """,
            (sim_id, now, name.strip() or "What-If Scenario", zone_id, json.dumps(params), json.dumps(summary), created_by),
        )
    return {
        "sim_id": sim_id,
        "created_at": now,
        "name": name.strip() or "What-If Scenario",
        "zone_id": zone_id,
        "params": params,
        "summary": summary,
        "created_by": created_by,
    }


def list_simulations(limit: int = 50) -> List[Dict[str, Any]]:
    init_dt_db()
    p = _ph()
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT * FROM dt_simulations ORDER BY created_at DESC LIMIT {p}", (limit,))
        out = []
        for row in cur.fetchall():
            d = _row_to_dict(cur, row)
            d["params"] = json.loads(d.pop("params_json", "{}") or "{}")
            d["summary"] = json.loads(d.pop("summary_json", "{}") or "{}")
            out.append(d)
        return out


def log_advisory_decision(
    advisory_id: str,
    zone_id: Optional[int],
    advisory_type: str,
    title: str,
    action_taken: str,
    anova_lock_state: bool,
    plc_command_id: Optional[str] = None,
    notes: str = "",
    decided_by: str = "Mamunur Reza",
) -> Dict[str, Any]:
    init_dt_db()
    decision_id = f"dec_{uuid.uuid4().hex[:12]}"
    now = _now_iso()
    p = _ph()
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"""
            INSERT INTO dt_advisory_decisions (
                decision_id, advisory_id, decided_at, zone_id, advisory_type,
                title, action_taken, anova_lock_state, plc_command_id, notes, decided_by
            ) VALUES ({', '.join([p]*11)})
            """,
            (
                decision_id,
                advisory_id,
                now,
                zone_id,
                advisory_type,
                title,
                action_taken,
                int(bool(anova_lock_state)),
                plc_command_id,
                notes,
                decided_by,
            ),
        )
    return {
        "decision_id": decision_id,
        "advisory_id": advisory_id,
        "decided_at": now,
        "zone_id": zone_id,
        "advisory_type": advisory_type,
        "title": title,
        "action_taken": action_taken,
        "anova_lock_state": bool(anova_lock_state),
        "plc_command_id": plc_command_id,
        "notes": notes,
        "decided_by": decided_by,
    }


def list_advisory_decisions(limit: int = 100) -> List[Dict[str, Any]]:
    init_dt_db()
    p = _ph()
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT * FROM dt_advisory_decisions ORDER BY decided_at DESC LIMIT {p}", (limit,))
        out = []
        for row in cur.fetchall():
            d = _row_to_dict(cur, row)
            d["anova_lock_state"] = bool(d.get("anova_lock_state", 1))
            out.append(d)
        return out


def save_validation_run(horizon_hours: int, metrics: Dict[str, Any]) -> Dict[str, Any]:
    init_dt_db()
    run_id = f"val_{uuid.uuid4().hex[:12]}"
    now = _now_iso()
    p = _ph()
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"""
            INSERT INTO dt_validation_runs (run_id, computed_at, horizon_hours, metrics_json)
            VALUES ({p}, {p}, {p}, {p})
            """,
            (run_id, now, int(horizon_hours), json.dumps(metrics)),
        )
    return {"run_id": run_id, "computed_at": now, "horizon_hours": int(horizon_hours), "metrics": metrics}


def get_latest_validation_run() -> Optional[Dict[str, Any]]:
    init_dt_db()
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM dt_validation_runs ORDER BY computed_at DESC LIMIT 1")
        row = cur.fetchone()
        if not row:
            return None
        d = _row_to_dict(cur, row)
        d["metrics"] = json.loads(d.pop("metrics_json", "{}") or "{}")
        return d

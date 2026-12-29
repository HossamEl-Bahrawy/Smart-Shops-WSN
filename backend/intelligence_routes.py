"""intelligence_routes.py — additive read-only REST APIs for the two new
intelligence modules (2026-12-04).

Occupancy Intelligence (Module A):
  GET /api/occupancy-analytics/overview
  GET /api/occupancy-analytics/shops/<shop_id>
  GET /api/occupancy-analytics/shops/<shop_id>/history
  GET /api/occupancy-analytics/shops/<shop_id>/peaks
  GET /api/occupancy-analytics/shops/<shop_id>/profile
  GET /api/occupancy-analytics/peaks          (cross-shop, filterable)
  GET /api/occupancy-analytics/hourly         (cross-shop, filterable)

Rule-Based Fan Logic (Module B, recommendation-only by default; optional
fail-closed command dispatch through the existing control queue):
  GET /api/fan-logic/overview
  GET /api/fan-logic/shops/<shop_id>
  GET /api/fan-logic/shops/<shop_id>/history

OrMax Shadow Engine (staged adoption; shadow by default):
  GET /api/ormax/overview
  GET /api/ormax/status                    (validation + promotion gate)
  GET /api/ormax/shops/<shop_id>
  GET /api/ormax/shops/<shop_id>/history

Module 3 — Hardware-Aware Power & Energy Intelligence (no AI):
  GET /api/power-intelligence/overview
  GET /api/power-intelligence/shops/<shop_id>
  GET /api/power-intelligence/energy/daily
  GET /api/power-intelligence/events

Conventions (matching the existing API style — see app.py / dashboard_routes):
  * shop_id must be 1, 2 or 3 (422 otherwise); date filters are unix seconds
    (since <= until); limits are bounded; SQL is fully parameterized.
  * Real data only: both modules persist exclusively on the accepted REAL
    telemetry path. There are no simulated rows in these tables (DEMO MODE
    is browser-local and never calls these endpoints).
  * Missing/insufficient analytics are explicit nulls + UNAVAILABLE / NO_DATA
    statuses — never zero-filled, never fabricated.
  * Read-only: no route here mutates module state, commands, or hardware.
"""

from __future__ import annotations

import fan_logic
import occupancy_intelligence
import ormax_engine
import power_intelligence
from flask import Blueprint, jsonify, request

intelligence_bp = Blueprint("intelligence", __name__)

VALID_SHOPS = (1, 2, 3)


def _shop_id_arg(value):
    try:
        sid = int(value)
    except (TypeError, ValueError):
        return None, "shop_id must be 1, 2, or 3"
    if sid not in VALID_SHOPS:
        return None, "shop_id must be 1, 2, or 3"
    return sid, None


def _int_arg(name, default=None, lo=None, hi=None):
    raw = request.args.get(name)
    if raw is None:
        return default, None
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return None, f"{name} must be an integer"
    if lo is not None and v < lo:
        return None, f"{name} must be >= {lo}"
    if hi is not None and v > hi:
        return None, f"{name} must be <= {hi}"
    return v, None


def _time_args():
    since, err = _int_arg("since", lo=0)
    if err:
        return None, None, err
    until, err = _int_arg("until", lo=0)
    if err:
        return None, None, err
    if since is not None and until is not None and since > until:
        return None, None, "since must be <= until"
    return since, until, None


# ---------------------------------------------------------------------------
# Occupancy Intelligence (Module A)
# ---------------------------------------------------------------------------
@intelligence_bp.get("/api/occupancy-analytics/overview")
def occupancy_overview():
    return jsonify(occupancy_intelligence.overview(_db())), 200


@intelligence_bp.get("/api/occupancy-analytics/shops/<int:shop_id>")
def occupancy_shop(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    return jsonify(occupancy_intelligence.current_metrics(_db(), shop_id)), 200


@intelligence_bp.get("/api/occupancy-analytics/shops/<int:shop_id>/history")
def occupancy_shop_history(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    since, until, err = _time_args()
    if err:
        return jsonify({"error": err}), 422
    limit, err = _int_arg("limit", default=360, lo=1, hi=1000)
    if err:
        return jsonify({"error": err}), 422
    offset, err = _int_arg("offset", default=0, lo=0)
    if err:
        return jsonify({"error": err}), 422
    rows, total = occupancy_intelligence.get_history(
        _db(), shop_id, since=since, until=until, limit=limit, offset=offset)
    return jsonify({
        "shop_id": shop_id,
        "history": rows,
        "limit": limit, "offset": offset, "total": total,
        "since": since, "until": until,
        "time_field": "received_at",
        "note": "occupancy values are the validated current count; missing "
                "samples are absent rows, never zero-filled",
    }), 200


@intelligence_bp.get("/api/occupancy-analytics/shops/<int:shop_id>/peaks")
def occupancy_shop_peaks(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    return _peaks_response(shop_id)


@intelligence_bp.get("/api/occupancy-analytics/peaks")
def occupancy_peaks():
    shop_id = None
    if request.args.get("shop_id") is not None:
        shop_id, err = _shop_id_arg(request.args.get("shop_id"))
        if err:
            return jsonify({"error": err}), 422
    return _peaks_response(shop_id)


@intelligence_bp.get("/api/occupancy-analytics/hourly")
def occupancy_hourly():
    shop_id = None
    if request.args.get("shop_id") is not None:
        shop_id, err = _shop_id_arg(request.args.get("shop_id"))
        if err:
            return jsonify({"error": err}), 422
    since, until, err = _time_args()
    if err:
        return jsonify({"error": err}), 422
    limit, err = _int_arg("limit", default=168, lo=1, hi=720)
    if err:
        return jsonify({"error": err}), 422
    rows = occupancy_intelligence.get_hourly(_db(), shop_id=shop_id,
                                             since=since, until=until,
                                             limit=limit)
    return jsonify({
        "hourly": rows,
        "limit": limit, "since": since, "until": until,
        "shop_id": shop_id,
        "timezone": occupancy_intelligence.TIMEZONE_LABEL,
        "definitions": {
            "busiest_occupancy_hour": "hour with the highest average occupancy",
            "highest_traffic_hour": "hour with the most entries",
            "note": "these are two different metrics and are never merged",
        },
    }), 200


@intelligence_bp.get("/api/occupancy-analytics/shops/<int:shop_id>/profile")
def occupancy_shop_profile(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    return jsonify(occupancy_intelligence.get_profile(_db(), shop_id)), 200


def _peaks_response(shop_id):
    status = request.args.get("status")
    if status is not None and status not in ("ACTIVE", "COMPLETED"):
        return jsonify({"error": "status must be ACTIVE or COMPLETED"}), 422
    since, until, err = _time_args()
    if err:
        return jsonify({"error": err}), 422
    limit, err = _int_arg("limit", default=50, lo=1, hi=500)
    if err:
        return jsonify({"error": err}), 422
    offset, err = _int_arg("offset", default=0, lo=0)
    if err:
        return jsonify({"error": err}), 422
    rows, total = occupancy_intelligence.get_peaks(
        _db(), shop_id=shop_id, status=status, since=since, until=until,
        limit=limit, offset=offset)
    return jsonify({
        "peaks": rows,
        "total": total, "limit": limit, "offset": offset,
        "shop_id": shop_id, "status": status,
        "since": since, "until": until,
    }), 200


# ---------------------------------------------------------------------------
# Rule-Based Fan Logic (Module B — recommendation + gated command mode)
# ---------------------------------------------------------------------------
@intelligence_bp.get("/api/fan-logic/overview")
def fan_logic_overview():
    return jsonify(fan_logic.overview(_db())), 200


@intelligence_bp.get("/api/fan-logic/shops/<int:shop_id>")
def fan_logic_shop(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    return jsonify(fan_logic.shop_view(_db(), shop_id)), 200


@intelligence_bp.get("/api/fan-logic/shops/<int:shop_id>/history")
def fan_logic_shop_history(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    since, until, err = _time_args()
    if err:
        return jsonify({"error": err}), 422
    limit, err = _int_arg("limit", default=20, lo=1, hi=500)
    if err:
        return jsonify({"error": err}), 422
    offset, err = _int_arg("offset", default=0, lo=0)
    if err:
        return jsonify({"error": err}), 422
    rows, total = fan_logic.get_history(_db(), shop_id=shop_id, since=since,
                                        until=until, limit=limit, offset=offset)
    return jsonify({
        "shop_id": shop_id,
        "decisions": rows,
        "total": total, "limit": limit, "offset": offset,
        "since": since, "until": until,
        "execution_mode": fan_logic.config_view()["execution_mode"],
    }), 200


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _shop_error(shop_id) -> str | None:
    if shop_id not in VALID_SHOPS:
        return "shop_id must be 1, 2, or 3"
    return None


def _db() -> str:
    import database
    return database.DATABASE


# ---------------------------------------------------------------------------
# OrMax Shadow Engine (staged adoption — shadow by default, never a command)
# ---------------------------------------------------------------------------
@intelligence_bp.get("/api/ormax/overview")
def ormax_overview():
    return jsonify(ormax_engine.overview(_db())), 200


@intelligence_bp.get("/api/ormax/status")
def ormax_status():
    return jsonify(ormax_engine.status_view(_db())), 200


@intelligence_bp.get("/api/ormax/shops/<int:shop_id>")
def ormax_shop(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    return jsonify(ormax_engine.shop_view(_db(), shop_id)), 200


@intelligence_bp.get("/api/ormax/shops/<int:shop_id>/history")
def ormax_shop_history(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    since, until, err = _time_args()
    if err:
        return jsonify({"error": err}), 422
    limit, err = _int_arg("limit", default=20, lo=1, hi=500)
    if err:
        return jsonify({"error": err}), 422
    offset, err = _int_arg("offset", default=0, lo=0)
    if err:
        return jsonify({"error": err}), 422
    agreement = request.args.get("agreement")
    if agreement is not None and agreement not in (
            "AGREE", "MISMATCH", "NOT_EVALUATED"):
        return jsonify({"error": "agreement must be AGREE, MISMATCH or "
                                 "NOT_EVALUATED"}), 422
    rows, total = ormax_engine.get_history(_db(), shop_id=shop_id,
                                           since=since, until=until,
                                           limit=limit, offset=offset,
                                           agreement=agreement)
    return jsonify({
        "shop_id": shop_id,
        "decisions": rows,
        "total": total, "limit": limit, "offset": offset,
        "since": since, "until": until,
        "execution_mode": ormax_engine.effective_mode()["effective"],
        "note": "OrMax rows are inference records — never commands",
    }), 200


# ---------------------------------------------------------------------------
# Module 3 — Hardware-Aware Power & Energy Intelligence (read-only)
# ---------------------------------------------------------------------------
@intelligence_bp.get("/api/power-intelligence/overview")
def power_overview():
    return jsonify(power_intelligence.overview(_db())), 200


@intelligence_bp.get("/api/power-intelligence/shops/<int:shop_id>")
def power_shop(shop_id: int):
    err = _shop_error(shop_id)
    if err:
        return jsonify({"error": err}), 422
    return jsonify(power_intelligence.shop_view(_db(), shop_id)), 200


@intelligence_bp.get("/api/power-intelligence/energy/daily")
def power_daily():
    shop_id = None
    if request.args.get("shop_id") is not None:
        shop_id, err = _shop_id_arg(request.args.get("shop_id"))
        if err:
            return jsonify({"error": err}), 422
    since, until, err = _time_args()
    if err:
        return jsonify({"error": err}), 422
    limit, err = _int_arg("limit", default=30, lo=1, hi=365)
    if err:
        return jsonify({"error": err}), 422
    rows = power_intelligence.daily_energy(_db(), shop_id=shop_id,
                                           since=since, until=until,
                                           limit=limit)
    return jsonify({
        "daily": rows,
        "limit": limit, "since": since, "until": until,
        "shop_id": shop_id,
        "note": "wh_total is MEASURED current integrated with actual "
                "timestamps (V_BUS assumption documented); gaps are "
                "excluded, never extrapolated; day boundaries are UTC",
    }), 200


@intelligence_bp.get("/api/power-intelligence/events")
def power_events():
    shop_id = None
    if request.args.get("shop_id") is not None:
        shop_id, err = _shop_id_arg(request.args.get("shop_id"))
        if err:
            return jsonify({"error": err}), 422
    status = request.args.get("status")
    if status is not None and status not in ("ACTIVE", "RECOVERED"):
        return jsonify({"error": "status must be ACTIVE or RECOVERED"}), 422
    limit, err = _int_arg("limit", default=50, lo=1, hi=500)
    if err:
        return jsonify({"error": err}), 422
    offset, err = _int_arg("offset", default=0, lo=0)
    if err:
        return jsonify({"error": err}), 422
    rows, total = power_intelligence.get_events(_db(), shop_id=shop_id,
                                                status=status, limit=limit,
                                                offset=offset)
    return jsonify({
        "events": rows, "total": total, "limit": limit, "offset": offset,
        "shop_id": shop_id, "status": status,
    }), 200

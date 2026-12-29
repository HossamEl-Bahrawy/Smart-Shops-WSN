"""Additive, read-only dashboard routes for the existing Smart Shops backend.

The dashboard uses existing telemetry and control endpoints for readings,
history, fan state and command lifecycle. This endpoint summarizes reading
freshness, the 60-second node liveness timeout and the latest gateway-reported
node-status transition.
"""

import sqlite3
import time

from flask import Blueprint, current_app, jsonify, render_template, request

import database


dashboard_bp = Blueprint("dashboard", __name__)
FRESH_READING_SECONDS = 30
NODE_OFFLINE_TIMEOUT_SECONDS = 60
BACKEND_STARTED_AT = int(time.time())
VALID_SHOPS = (1, 2, 3)


@dashboard_bp.get("/dashboard")
def dashboard_page():
    """Serve the upgraded six-page dashboard UI through the existing Flask
    process and origin (Phase 1 dashboard upgrade, 2026-10-22)."""
    return render_template("dashboard.html")


@dashboard_bp.get("/dashboard/legacy")
def dashboard_legacy_page():
    """Additive route (2026-10-22): preserve the pre-upgrade single-page
    dashboard for comparison/regression. Reads only legacy static assets;
    no API behavior is changed."""
    return render_template("dashboard_legacy.html")


@dashboard_bp.get("/api/dashboard/summary")
def dashboard_summary():
    """Summarize read freshness without replacing existing API contracts.

    Node connectivity is inferred from telemetry reception time: a shop is
    ONLINE while its most recent packet was received less than 60 seconds ago,
    and OFFLINE once that packet age reaches 60 seconds. If no telemetry has
    ever been received, a recent gateway ONLINE transition is used as a
    temporary first-seen signal. If no packet or status has ever arrived, the
    60-second timer starts when this backend process starts. The
    gateway-reported transition is still returned separately for diagnostics.
    """
    raw_shop_id = request.args.get("shop_id", "1")
    try:
        shop_id = int(raw_shop_id)
    except (TypeError, ValueError):
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422
    if shop_id not in VALID_SHOPS:
        return jsonify({"error": "shop_id must be 1, 2, or 3"}), 422

    now = int(time.time())
    conn = None
    try:
        conn = sqlite3.connect(database.DATABASE, timeout=5)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        shops = []
        for sid in VALID_SHOPS:
            cursor.execute(
                "SELECT received_at FROM readings WHERE shop_id = ? ORDER BY id DESC LIMIT 1",
                (sid,),
            )
            reading_row = cursor.fetchone()
            age = None if reading_row is None else max(0, now - int(reading_row["received_at"]))
            if reading_row is None:
                data_state = "NO_DATA"
            elif age <= FRESH_READING_SECONDS:
                data_state = "RECENT"
            else:
                data_state = "STALE"

            cursor.execute(
                "SELECT status, event_at, stored_at FROM node_status "
                "WHERE shop_id = ? ORDER BY stored_at DESC, id DESC LIMIT 1",
                (sid,),
            )
            status_row = cursor.fetchone()
            # A previous ONLINE transition must not keep a silent node online
            # forever. A successful telemetry packet is the primary liveness
            # signal; the gateway transition is only a fallback before the
            # first reading has arrived.
            node_online = None
            last_seen_age = None
            node_status_source = None
            status_is_newer_offline = (
                status_row is not None
                and status_row["status"] == "OFFLINE"
                and (
                    reading_row is None
                    or int(status_row["stored_at"]) >= int(reading_row["received_at"])
                )
            )
            if status_is_newer_offline:
                last_seen_age = max(0, now - int(status_row["stored_at"]))
                node_online = False
                node_status_source = "gateway_status"
            elif reading_row is not None:
                last_seen_age = age
                node_online = age < NODE_OFFLINE_TIMEOUT_SECONDS
                node_status_source = "telemetry"
            elif status_row is not None:
                status_age = max(0, now - int(status_row["stored_at"]))
                last_seen_age = status_age
                node_online = (
                    status_row["status"] == "ONLINE"
                    and status_age < NODE_OFFLINE_TIMEOUT_SECONDS
                )
                node_status_source = "gateway_status"
            else:
                # With no historical packet/status timestamp, measure the
                # initial silence from backend startup instead of leaving the
                # node UNKNOWN forever.
                startup_age = max(0, now - BACKEND_STARTED_AT)
                last_seen_age = startup_age
                if startup_age >= NODE_OFFLINE_TIMEOUT_SECONDS:
                    node_online = False
                    node_status_source = "backend_startup"

            shops.append({
                "shop_id": sid,
                "reading_age_seconds": age,
                "data_state": data_state,
                "node_online": node_online,
                "last_seen_age_seconds": last_seen_age,
                "node_status_source": node_status_source,
                "last_node_status_report": dict(status_row) if status_row else None,
            })

        return jsonify({
            "generated_at": now,
            "fresh_reading_threshold_seconds": FRESH_READING_SECONDS,
            "node_offline_timeout_seconds": NODE_OFFLINE_TIMEOUT_SECONDS,
            "selected_shop_id": shop_id,
            "shops": shops,
        }), 200
    except sqlite3.Error:
        current_app.logger.exception("Dashboard summary query failed")
        return jsonify({"error": "Dashboard data is temporarily unavailable"}), 500
    finally:
        if conn is not None:
            conn.close()

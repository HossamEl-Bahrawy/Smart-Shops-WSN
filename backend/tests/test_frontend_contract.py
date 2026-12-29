"""test_frontend_contract.py — frontend regression checks for the merged
Industrial Graphite dashboard (redesign source + WSN compatibility fixes).

These are static checks executed server-side:
  * the firmware fan contract is honoured: no level 3 / LOW anywhere in the
    active dashboard assets (levels 0..2 ONLY);
  * the measurement convention keeps two decimal places as the default;
  * the /api/dashboard/summary contract fields are consumed (node_online,
    last_seen_age_seconds, node_status_source);
  * the redesigned template's asset paths exist in the Flask static tree;
  * preview aids (preview.html / preview_standalone.html) are NOT installed;
  * every dashboard ES module parses (node --check);
  * the legacy rollback dashboard is still present.
"""

import os
import re
import shutil
import subprocess
import sys

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__)) + "/.."
DASH = os.path.join(BACKEND_DIR, "static", "dashboard")
PAGES = os.path.join(DASH, "pages")

DASH_FILES = [
    "app.js", "core.js", "api.js", "events.js", "simulation.js",
    "components.js", "charts.js", "fanVisual.js",
]
PAGE_FILES = ["overview.js", "branch.js", "analytics.js", "alerts.js",
              "devices.js", "health.js"]


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_no_fan_level_3_or_low_in_active_assets():
    """The redesign shipped a 0..3 scale with a LOW level; the real firmware
    contract is 0..2 (0=OFF, 1=MEDIUM, 2=HIGH). Neither level 3 nor a LOW
    fan state may appear anywhere in the active dashboard."""
    forbidden = [
        (r"FAN_WORDS\s*=\s*\[[^\]]*'LOW'", "FAN_WORDS with LOW"),
        (r"words\s*=\s*\[[^\]]*'LOW'", "level selector words with LOW"),
        (r"0\.\.3", "0..3 scale comment"),
        (r"LEVEL_SPEED_S\s*=\s*\{[^}]*3\s*:", "level-3 animation speed"),
        (r"lv\s*<=\s*3", "level selector loop to 3"),
        (r"level\s*===?\s*3", "level === 3 check"),
        (r"fan_level\s*in\s*\(?\s*0\s*,\s*1\s*,\s*2\s*,\s*3", "0..3 tuple"),
        (r"recommended_fan_level\s*[:=]\s*3\b", "recommended level 3"),
    ]
    files = [os.path.join(DASH, f) for f in DASH_FILES] + \
            [os.path.join(PAGES, f) for f in PAGE_FILES]
    for path in files:
        text = read(path)
        for pattern, label in forbidden:
            assert not re.search(pattern, text), \
                f"{label} found in {os.path.basename(path)}"


def test_fan_words_contract_is_0_to_2():
    core = read(os.path.join(DASH, "core.js"))
    assert "export const FAN_WORDS = ['OFF', 'MEDIUM', 'HIGH'];" in core
    selector = read(os.path.join(DASH, "components.js"))
    assert "const words = ['OFF', 'MEDIUM', 'HIGH'];" in selector
    assert "for (let lv = 0; lv <= 2; lv++)" in selector


def test_measurement_precision_default_is_two_decimals():
    core = read(os.path.join(DASH, "core.js"))
    assert "export function fmtVal(v, digits = 2)" in core
    components = read(os.path.join(DASH, "components.js"))
    assert "digits = 2" in components
    # analytics page window statistics keep two decimals for measurements
    analytics = read(os.path.join(PAGES, "analytics.js"))
    assert "digits: 2 }" in analytics       # temperature + humidity metrics
    assert "fmtVal(h.temperatureC.v, 2)" in analytics


def test_summary_contract_fields_are_consumed():
    """api.js must retain the backend node-liveness contract: node_online,
    last_seen_age_seconds and node_status_source — liveness from packet
    freshness, the transition report as fallback only."""
    api = read(os.path.join(DASH, "api.js"))
    assert "s.node_online" in api
    assert "s.last_seen_age_seconds" in api
    assert "s.node_status_source" in api
    assert "s.last_node_status_report" in api
    # and the regression order: node_online preferred over the transition
    online_pos = api.index("typeof s.node_online === 'boolean'")
    fallback_pos = api.index("s.last_node_status_report.status === 'ONLINE'")
    assert online_pos < fallback_pos


def test_template_assets_exist_and_no_preview_installed():
    template = read(os.path.join(BACKEND_DIR, "templates", "dashboard.html"))
    for asset in ("dashboard.css", "vendor/chart.umd.min.js", "dashboard/app.js"):
        assert asset in template
        path = os.path.join(BACKEND_DIR, "static", asset)
        assert os.path.isfile(path), f"missing asset {asset}"
        assert os.path.getsize(path) > 0
    for preview in ("preview.html", "preview_standalone.html"):
        p = os.path.join(BACKEND_DIR, preview)
        assert not os.path.exists(p), f"preview aid {preview} must not ship"
        t = os.path.join(BACKEND_DIR, "templates", preview)
        assert not os.path.exists(t)


def test_new_intelligence_sections_present():
    analytics = read(os.path.join(PAGES, "analytics.js"))
    assert "Occupancy Intelligence" in analytics
    assert "occupancy-analytics" in analytics or "occupancyHistory" in analytics \
        or "realApi.occupancyHistory" in analytics
    assert "refreshPeaks" in analytics and "refreshProfile" in analytics
    devices = read(os.path.join(PAGES, "devices.js"))
    assert "AUTOMATIC FAN LOGIC" in devices
    assert "fanLogicHistory" in devices
    assert "RECOMMENDATION ONLY (SHADOW)" in devices
    branch = read(os.path.join(PAGES, "branch.js"))
    assert "Intelligence summary" in branch


def test_demo_mode_isolation_markers():
    sim = read(os.path.join(DASH, "simulation.js"))
    assert "demoFanLogicVM" in sim and "demoOccupancyVM" in sim
    # demo fan recommendation mirrors the exact baseline rules on 0..2
    assert "tempC >= 30 || customers >= 6" in sim
    assert "level: 2, pwm: 1023" in sim
    assert "level: 0, pwm: 0" in sim
    assert "level: 1, pwm: 675" in sim
    # never posts to real endpoints
    assert "fetch(" not in sim


def test_legacy_rollback_dashboard_present():
    assert os.path.isfile(os.path.join(BACKEND_DIR, "templates",
                                       "dashboard_legacy.html"))
    assert os.path.isfile(os.path.join(BACKEND_DIR, "static",
                                       "dashboard_legacy.js"))


def test_all_dashboard_modules_parse():
    """ES-module syntax check via node --check (frontend build/module-load
    sanity for a no-build-step vanilla module app)."""
    node = shutil.which("node")
    if node is None:
        import pytest
        pytest.skip("node not available in this environment")
    files = [os.path.join(DASH, f) for f in DASH_FILES] + \
            [os.path.join(PAGES, f) for f in PAGE_FILES]
    for path in files:
        result = subprocess.run([node, "--check", path],
                                capture_output=True, text=True)
        assert result.returncode == 0, \
            f"syntax error in {path}:\n{result.stderr}"


def test_dashboard_served_by_flask(client=None):
    """The six hash routes live in one SPA page; the Flask route must serve
    the redesigned template with its module entrypoint."""
    import database
    import tempfile
    db_path = tempfile.mktemp(suffix=".db")
    database.DATABASE = db_path
    import app as app_module
    app_module.DATABASE = db_path
    database.create_database()
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        r = c.get("/dashboard")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "dashboard/app.js" in html
        assert "Analytics" in html and "Branch Details" in html
        # legacy route still available for rollback
        r2 = c.get("/dashboard/legacy")
        assert r2.status_code == 200

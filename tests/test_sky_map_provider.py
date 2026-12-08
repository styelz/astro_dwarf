from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astro_dwarf.domain import (
    DEFAULT_SKY_MAP_PROVIDER,
    DEFAULT_STELLARIUM_URL,
    SKY_MAP_PROVIDER_ALADIN,
    SKY_MAP_PROVIDER_STELLARIUM_WEB,
    app_settings_from_dict,
    normalized_sky_map_provider,
    normalized_stellarium_url,
    to_dict,
)
from astro_dwarf.services import SKY_WEB_DISMISS_POLL_JS, sky_web_fov_script, sky_web_live_script
from astro_dwarf.sky_atlas import (
    SKY_MAP_FOV_DEG,
    atlas_set_fov_from_view,
    atlas_view_payload,
    parse_atlas_harvest,
    sky_atlas_boot_script,
    sky_atlas_dismiss_poll_script,
    sky_atlas_fov_script,
    sky_atlas_home_script,
    sky_atlas_live_script,
    sky_atlas_lock_target_script,
    sky_atlas_open_menu_script,
    sky_atlas_pin_target_script,
    sky_atlas_site_script,
    sky_atlas_view_poll_script,
    sky_atlas_view_pos_script,
)


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def test_provider_defaults_to_stellarium_web() -> None:
    settings = app_settings_from_dict({})
    _assert(settings.sky_map_provider == DEFAULT_SKY_MAP_PROVIDER, settings.sky_map_provider)
    _assert(settings.sky_map_provider == SKY_MAP_PROVIDER_STELLARIUM_WEB, settings.sky_map_provider)


def test_stellarium_url_stays_http() -> None:
    _assert(normalized_stellarium_url("") == DEFAULT_STELLARIUM_URL, "blank")
    _assert(normalized_stellarium_url("   ") == DEFAULT_STELLARIUM_URL, "whitespace")
    kept = "http://192.168.1.20:8090"
    _assert(normalized_stellarium_url(kept) == kept, "http host")
    _assert(normalized_stellarium_url("https://stellarium.local/api") == "https://stellarium.local/api", "https")
    _assert(normalized_stellarium_url("file:///tmp/stellarium") == DEFAULT_STELLARIUM_URL, "file scheme")
    _assert(normalized_stellarium_url("http://") == DEFAULT_STELLARIUM_URL, "missing host")
    loaded = app_settings_from_dict({"stellarium_url": "javascript:alert(1)"})
    _assert(loaded.stellarium_url == DEFAULT_STELLARIUM_URL, loaded.stellarium_url)
    kept_settings = app_settings_from_dict({"stellarium_url": kept})
    _assert(kept_settings.stellarium_url == kept, kept_settings.stellarium_url)


def test_provider_aliases_and_unknown() -> None:
    _assert(normalized_sky_map_provider("Stellarium Web") == SKY_MAP_PROVIDER_STELLARIUM_WEB, "alias")
    _assert(normalized_sky_map_provider("aladin-lite") == SKY_MAP_PROVIDER_ALADIN, "aladin alias")
    _assert(normalized_sky_map_provider("nope") == SKY_MAP_PROVIDER_STELLARIUM_WEB, "unknown")
    _assert(normalized_sky_map_provider(None) == SKY_MAP_PROVIDER_STELLARIUM_WEB, "empty")


def test_provider_round_trip() -> None:
    settings = app_settings_from_dict({"sky_map_provider": "aladin"})
    dumped = to_dict(settings)
    _assert(dumped["sky_map_provider"] == SKY_MAP_PROVIDER_ALADIN, dumped)
    again = app_settings_from_dict(dumped)
    _assert(again.sky_map_provider == SKY_MAP_PROVIDER_ALADIN, again.sky_map_provider)
    web = app_settings_from_dict({"sky_map_provider": "stellarium_web"})
    _assert(web.sky_map_provider == SKY_MAP_PROVIDER_STELLARIUM_WEB, web.sky_map_provider)


def test_atlas_harvest_json() -> None:
    hit = parse_atlas_harvest('{"name":"M31","ra_hours":0.712,"dec_degrees":41.27}')
    _assert(hit is not None and hit["name"] == "M31", hit)
    _assert(hit["ra_hours"] == 0.712, hit)
    rich = parse_atlas_harvest(
        '{"name":"M42","ra_hours":5.588,"dec_degrees":-5.391,'
        '"type":"HII","magnitude":4.0}'
    )
    _assert(rich is not None and rich.get("type") == "HII", rich)
    _assert(rich is not None and rich.get("magnitude") == 4.0, rich)
    _assert(parse_atlas_harvest("{}") is None, "empty")
    _assert(parse_atlas_harvest('{"error":"no"}') is None, "error")


def test_atlas_set_fov_from_view() -> None:
    _assert(atlas_set_fov_from_view(100, 56) == 56, "inscribed")
    _assert(atlas_set_fov_from_view(40, 70) == 40, "portrait")
    _assert(atlas_set_fov_from_view(12, None) == 12, "x only")
    _assert(atlas_set_fov_from_view("nope", 8) == 8, "y only")
    _assert(atlas_set_fov_from_view("x", "y") is None, "bad")


def test_atlas_view_and_lock_helpers() -> None:
    view = atlas_view_payload(10.684, 41.269, 2.5)
    _assert(abs(view["ra_hours"] - 10.684 / 15) < 1e-6, view)
    _assert(view["fov"] == 2.5, view)
    script = sky_atlas_lock_target_script({"name": "M31", "ra_hours": 0.712, "dec_degrees": 41.27})
    _assert("0.712" in script and "41.27" in script, script)
    fov = sky_atlas_fov_script({"mode": "panes", "panes": []})
    _assert('"mode": "panes"' in fov or '"mode":"panes"' in fov, fov)
    _assert("syntheticPanes" in fov and "drawHorizon" in fov, "fov overlay")
    _assert("altKey" not in fov, "ctrl wheel lives on the horizon canvas")
    boot = sky_atlas_boot_script()
    _assert("STG" in boot and "contextmenu" in boot, "boot")
    _assert("lookPan" in boot and "drawHorizon" in boot and "zenithRotation" in boot, "planetarium")
    _assert("gotoCenter" in boot and "box.dragging" in boot and "requestSync" in boot, "stable pan")
    _assert("zenithRotation(eq[0], eq[1]" in boot, "pan keeps zenith up while dragging")
    _assert("function nearestAngle" in boot, "parallactic branch cut must not spin the view")
    _assert(SKY_MAP_FOV_DEG == 70.0, SKY_MAP_FOV_DEG)
    _assert("applyFov(aladin, 70)" in boot, "shared home field")
    _assert("markMoved" in boot and "applyFov" in boot and "inscribedFov" in boot, "fov persist")
    _assert("objectClicked" in boot and "selectSky" in boot, "simbad harvest")
    _assert("paintFov" in boot and "drawHeadingLabels" in boot, "screen fov")
    _assert("hudInsets" in boot and "aladin-status-bar" in boot, "hud chrome")
    _assert("labelOnFov" in boot and "drawScreenMosaic" in boot and "drawPaneMedia" in boot, "fov on frame")
    _assert("paintIndex" in boot and "strokeTargetQuad" in boot, "target corners and numbered cells")
    _assert("payload.columns" in boot and "col1OnRight" in boot, "mosaic grid")
    _assert("ctrlKey" in boot and "bindLiveOpacityWheel" in boot, "ctrl wheel opacity")
    _assert("wheelNotches" in boot and "wheelUntil" in boot, "ctrl wheel step is capped")
    _assert("drawPaneMedia" in boot and "rememberImage" in boot, "live preview on fov")
    _assert("paintOverlayImages" in boot and "drawLiveFrame" in boot, "live frame fills the field box")
    _assert("livePane !== 0 && livePane !== Number(index)" not in boot, "idle mosaic must not tile the video")
    _assert("mediaPainted" in boot and "globalCompositeOperation = \"copy\"" in boot, "zoom keeps the live frame")
    live = sky_atlas_live_script("data:image/jpeg;base64,xx", True, 0.4, 0)
    _assert("drawHorizon" in live and "wheelOpacity" in live and "wheelUntil" in live, live)
    _assert("liveEnabled" in live and "0.4" in live, live)
    _assert("hor.az - 180" in boot, "heading compass")
    site = sky_atlas_site_script(-37.81, 144.96)
    _assert('"has_site": true' in site and "-37.81" in site, site)
    _assert("astro.home" in sky_atlas_home_script(), "home")
    _assert("no-site" in sky_atlas_boot_script(), "home status")
    _assert("hideAtlasMenu" in boot and "menuLast" in boot, "atlas menu intercept")
    opened = sky_atlas_open_menu_script(120.5, 80)
    _assert("120.5" in opened and "80" in opened, opened)
    _assert("astro-dwarf-atlas-menu" in opened and "contextMenu._show" in opened, opened)
    _assert("document.body.appendChild" in opened and "z-index" in opened, "menu above fov")
    _assert("data-theme" in opened and "--bg-color" in opened, "menu theme")
    poll = sky_atlas_view_poll_script()
    _assert("user_moved" in poll and "inscribedFov" in poll, "poll fov")
    _assert("setFovValue" in poll, "poll last setFov")
    pos = sky_atlas_view_pos_script(5.588, -5.391)
    _assert("applyLook" in pos and "setFov" not in pos, "centre only")
    pin = sky_atlas_pin_target_script({"name": "FOV centre", "ra_hours": 1.2, "dec_degrees": -37.8})
    _assert("FOV centre" in pin and "1.2" in pin, pin)
    fov = sky_atlas_fov_script({"mode": "panes", "panes": []})
    _assert("preventDefault" in fov and "pix2world" in fov, "dblclick centre")
    _assert("clickBound" in fov and "simbadTooltipName" in fov, "named click")


def test_atlas_target_tooltip_stays_above_location_box() -> None:
    html = (ROOT / "astro_dwarf" / "qml" / "sky_atlas" / "index.html").read_text(encoding="utf-8")
    boot = sky_atlas_boot_script()
    _assert("aladin-simbadPointer-control" in html, "simbad target")
    _assert("maximum-scale=1" in html, "ctrl wheel should not page-zoom")
    _assert("aladin-tooltip" in html and "z-index: 90" in html, "tooltip above chrome")
    _assert("transform: none" in html, "tooltip not over location box")
    _assert("skies.esac.esa.int/DSSColor" in html, "cors hips")
    _assert("aladin_3.9.0-beta-idia-1.js" in html, "working aladin.js")
    scripts = html.split("var ALADIN_SCRIPTS = [", 1)[1].split("];", 1)[0]
    _assert(scripts.strip().startswith('"aladin_3.9.0-beta-idia-1.js"'), scripts)
    bundled = ROOT / "astro_dwarf" / "qml" / "sky_atlas" / "aladin_3.9.0-beta-idia-1.js"
    _assert(bundled.is_file() and bundled.stat().st_size > 1_000_000, bundled.stat().st_size)
    _assert("vizier.idia.ac.za/viz-bin/nph-sesame" in html, "name search mirror")
    _assert('survey: "P/DSS2/color"' not in html, "irsa mirror")
    _assert("if (!window.A || !window.A.init)" in html, "wait for aladin.js")
    _assert("scriptPending" in html, "one aladin.js download at a time")
    _assert("attempt === 8" not in html, "cold start must not fetch a second build")
    page = (ROOT / "astro_dwarf" / "qml" / "pages" / "SkyPage.qml").read_text(encoding="utf-8")
    _assert("atlasMapLoader" in page and "webMapLoader" in page, "both maps stay built")
    _assert("atlasHeld" in page and "webHeld" in page, "provider switch does not destroy webengine")
    engine = (ROOT / "astro_dwarf" / "qml" / "pages" / "SkyAtlasEngineItem.qml").read_text(encoding="utf-8")
    _assert("Component.onCompleted: view.url = backend.skyAtlasUrl" in engine, "atlas url is captured once")
    backend = (ROOT / "astro_dwarf" / "qt_backend.py").read_text(encoding="utf-8")
    _assert("@Property(str, constant=True)\n    def skyAtlasUrl" in backend, "atlas url is not a settings notify")
    _assert("astro-dwarf-atlas-tooltip" in boot and "aladin-simbadPointer-control" in boot, "boot tooltip")
    _assert("transform:none" in boot.replace(" ", ""), "boot pins tooltip right")


def test_cold_aladin_download_does_not_start_a_second_build() -> None:
    html = (ROOT / "astro_dwarf" / "qml" / "sky_atlas" / "index.html").read_text(encoding="utf-8")
    start = html.index("var aladinStarted")
    end = html.rindex("startAladin(0);")
    body = html[start:end]
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtQml import QJSEngine

    QCoreApplication.instance() or QCoreApplication([])
    engine = QJSEngine()
    script = r"""
var scripts = [];
var timers = [];
var window = {};
function setTimeout(fn, ms) {
  var id = timers.length;
  timers.push({fn: fn, ms: ms, dead: false});
  return id;
}
function clearTimeout(id) {
  if (timers[id]) timers[id].dead = true;
}
var document = {
  head: { appendChild: function(node) { scripts.push(node); } },
  body: { appendChild: function() {} },
  getElementById: function() { return null; },
  createElement: function() { return {style: {}, charset: "", src: "", textContent: ""}; }
};
var DSS_COLOR = "https://example.test/dss";
var ALADIN_SCRIPTS = [
  "https://example.test/first.js",
  "https://example.test/second.js",
  "https://example.test/third.js"
];
""" + body + r"""
startAladin(0);
function flushQuick() {
  var batch = timers.slice();
  for (var i = 0; i < batch.length; i++) {
    var t = batch[i];
    if (!t || t.dead || t.ms >= 1000)
      continue;
    t.dead = true;
    t.fn();
  }
}
for (var n = 0; n < 40; n++)
  flushQuick();
var whilePending = scripts.length;
var first = scripts[0].src;
scripts[0].onerror();
var afterError = scripts.length;
var second = scripts[1].src;
window.A = {
  init: { then: function(ok) { ok(); return {catch: function() { return this; }}; } },
  aladin: function() { return {setProjection: function() {}, setCooGrid: function() {}}; }
};
scripts[1].onload();
for (var n2 = 0; n2 < 5; n2++)
  flushQuick();
JSON.stringify({
  whilePending: whilePending,
  first: first,
  afterError: afterError,
  second: second,
  afterReady: scripts.length,
  started: aladinStarted,
  hasChart: !!window.aladin
});
"""
    result = engine.evaluate(script)
    _assert(not result.isError(), result.toString())
    import json
    data = json.loads(result.toString())
    _assert(data["whilePending"] == 1, data)
    _assert(data["first"] == "https://example.test/first.js", data)
    _assert(data["afterError"] == 2, data)
    _assert(data["second"] == "https://example.test/second.js", data)
    _assert(data["afterReady"] == 2, data)
    _assert(data["started"] is True and data["hasChart"] is True, data)


def test_map_left_click_dismisses_context_menu() -> None:
    web = sky_web_fov_script({})
    _assert("ctl.dismissAt = Date.now()" in web, "stellarium left click")
    _assert("astro-dwarf-host:menu" in web, "stellarium pushes the right-click")
    _assert("ctl.timer = setTimeout" in web, "stellarium redraws without animation frames")
    _assert("ev.button !== 0" in web, "stellarium ignores the opening right-click")
    _assert("wheelNotches" in web and "wheelUntil" in web, "stellarium ctrl wheel step is capped")
    _assert("ctl.liveEnabled" in web and "mediaBuffer" in web, "zoom keeps the last live frame")
    _assert("toFixed(2)" in web and "bindZoomFollow" in web, "one wheel notch moves the live frame with the box")
    _assert('globalCompositeOperation = "copy"' in web, "zoom replaces the frame in one paint")
    _assert("wheelUntil" in sky_web_live_script("", True, 0.4, 0), "stellarium keeps wheel opacity")
    _assert("ctl.dismissAt = 0" in web, "stellarium right-click clears a stale dismiss")
    _assert('return "dismiss"' in SKY_WEB_DISMISS_POLL_JS and "ctl.dismissAt = 0" in SKY_WEB_DISMISS_POLL_JS, "stellarium poll")
    atlas = sky_atlas_boot_script()
    _assert("box.dismissAt = Date.now()" in atlas, "aladin left click")
    _assert("astro-dwarf-host:menu" in atlas, "aladin pushes the right-click")
    _assert("ev.button !== 0" in atlas, "aladin ignores the opening right-click")
    _assert("box.dismissAt = 0" in atlas, "aladin right-click clears a stale dismiss")
    poll = sky_atlas_dismiss_poll_script()
    _assert('return "dismiss"' in poll and "box.dismissAt = 0" in poll, "aladin poll")


if __name__ == "__main__":
    test_provider_defaults_to_stellarium_web()
    test_stellarium_url_stays_http()
    test_provider_aliases_and_unknown()
    test_provider_round_trip()
    test_atlas_harvest_json()
    test_atlas_set_fov_from_view()
    test_atlas_view_and_lock_helpers()
    test_atlas_target_tooltip_stays_above_location_box()
    test_cold_aladin_download_does_not_start_a_second_build()
    test_map_left_click_dismisses_context_menu()
    print("ok")

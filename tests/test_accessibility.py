"""Accessibility checks on the static web UI: landmarks, names, live regions, focus styles and colour contrast."""

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "desk" / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
CSS = (STATIC / "style.css").read_text(encoding="utf-8")
JS = (STATIC / "app.js").read_text(encoding="utf-8")


class Page(HTMLParser):
    """Records start tags in order, plus the text and nesting facts the checks need."""

    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, dict]] = []
        self.label_depth = 0
        self.unlabelled: list[str] = []
        self.fieldsets: list[bool] = []  # one entry per open fieldset: has it a legend yet?
        self.fieldsets_without_legend = 0
        self.button: dict | None = None
        self._text = ""
        self.buttons: list[tuple[dict, str]] = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        self.tags.append((tag, a))
        if tag == "label":
            self.label_depth += 1
        elif tag in ("input", "select", "textarea") and not self.label_depth:
            self.unlabelled.append(a.get("name", tag))
        elif tag == "fieldset":
            self.fieldsets.append(False)
        elif tag == "legend" and self.fieldsets:
            self.fieldsets[-1] = True
        elif tag == "button":
            self.button, self._text = a, ""
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "label":
            self.label_depth -= 1
        elif tag == "fieldset":
            self.fieldsets_without_legend += not self.fieldsets.pop()
        elif tag == "button" and self.button is not None:
            self.buttons.append((self.button, self._text.strip()))
            self.button = None
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self.button is not None:
            self._text += data
        if self._in_title:
            self.title += data


@pytest.fixture(scope="module")
def page() -> Page:
    p = Page()
    p.feed(HTML)
    return p


def _all(page: Page, tag: str) -> list[dict]:
    return [a for t, a in page.tags if t == tag]


def test_page_basics(page):
    assert _all(page, "html")[0].get("lang") == "en"
    assert page.title.strip()
    viewport = next(a["content"] for a in _all(page, "meta") if a.get("name") == "viewport")
    assert "user-scalable=no" not in viewport and "maximum-scale" not in viewport
    assert len(_all(page, "h1")) == 1
    assert _all(page, "header") and _all(page, "footer")
    assert [a.get("id") for a in _all(page, "main")] == ["main"]


def test_skip_link_first(page):
    first = _all(page, "a")[0]
    assert "skip-link" in first.get("class", "").split() and first.get("href") == "#main"


def test_controls_named(page):
    assert page.buttons
    for attrs, text in page.buttons:
        assert attrs.get("type"), attrs
        assert text or attrs.get("aria-label"), attrs
    assert page.unlabelled == []
    assert _all(page, "fieldset") and page.fieldsets_without_legend == 0


def test_live_regions(page):
    roles = {a.get("role") for _, a in page.tags}
    assert {"status", "alert"} <= roles
    events = next(a for t, a in page.tags if a.get("id") == "events")
    assert events.get("aria-live") == "polite"
    assert _all(page, "noscript")


def test_css_focus_and_motion():
    assert ":focus-visible" in CSS
    assert "prefers-reduced-motion" in CSS
    assert ".skip-link" in CSS
    assert not re.search(r"outline:\s*none", CSS)


def _luminance(hex_colour: str) -> float:
    rgb = [int(hex_colour.lstrip("#")[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _ratio(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


ROOT = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", CSS.split("}", 1)[0]))
TEXT_PAIRS = [  # WCAG 1.4.3: normal text needs 4.5:1
    ("ink", "paper"),
    ("ink", "card"),
    ("paper", "ink"),
    ("muted", "paper"),
    ("muted", "card"),
    ("muted", "ochre-bg"),
    ("proof", "proof-bg"),
    ("alarm", "alarm-bg"),
    ("warn", "ochre-bg"),
    ("alarm", "card"),
    ("proof", "card"),  # links and the verified stamp
    ("proof", "paper"),  # "What does this mean?" toggles and nav links on the page background
    ("ink", "line"),  # the neutral stamp
]
UI_PAIRS = [("edge", "card"), ("edge", "#ffffff"), ("proof", "card")]  # 1.4.11: borders and focus ring need 3:1


@pytest.mark.parametrize(("fg", "bg"), TEXT_PAIRS)
def test_text_contrast(fg, bg):
    assert _ratio(ROOT[fg], ROOT[bg]) >= 4.5


@pytest.mark.parametrize(("fg", "bg"), UI_PAIRS)
def test_control_contrast(fg, bg):
    assert _ratio(ROOT[fg], ROOT.get(bg, bg)) >= 3.0


def test_generated_markup():
    assert not re.search(r"<button(?![^>]*\btype=)", JS)
    assert "<caption" in JS and 'scope="col"' in JS
    assert 'tabindex="0" data-c' not in JS and "onkeydown" not in JS


def test_result_panels_explain_themselves():
    scenario = JS.split("function renderScenario", 1)[1].split('$("#feed-form").onsubmit', 1)[0]
    assert "<details" in scenario and "How this is computed" in scenario and "If RBI confirms this" in scenario
    assert "renderScenario(r.scenario, r.status, v)" in JS
    reflected = JS.split("function renderReflected", 1)[1].split("function renderScenario", 1)[0]
    assert "<caption" in reflected and 'scope="col"' in reflected and "renderReflected(r.reflected)" in JS


def test_rate_date_near_miss_is_explained_on_feed_panel():
    assert "v.rate_date_miss" in JS and "RBI's last recorded decision" in JS
    assert "If this is that decision, it is already reflected." in JS


def test_rate_scenario_warns_when_based_on_fewer_than_three_events():
    scenario = JS.split("function renderScenario", 1)[1].split('$("#feed-form").onsubmit', 1)[0]
    assert "s.events < 3" in scenario
    assert "too few to separate a rate effect from company news in that week." in scenario


def test_reflected_panel_reports_decisive_moves_and_two_decimal_stress():
    reflected = JS.split("function renderReflected", 1)[1].split("function renderScenario", 1)[0]
    assert "probability_move" in reflected and "decisive reasons" in reflected and "moved_count" in reflected
    assert "signed(x.stress.pnl, 2)" in reflected and "No companies rescheduled" not in JS


def test_feed_outcome_can_be_read_aloud_in_both_languages():
    submit = JS.split('$("#feed-form").onsubmit', 1)[1]
    for outcome in ("already reflected", "unverified", "injection", "scenario only", "duplicate"):
        assert f'"{outcome}":' in JS
    for code, listen in (("hi", "सुनें"), ("ta", "கேளுங்கள்"), ("kn", "ಕೇಳಿ")):
        assert f"{code}: {{ name:" in JS and f'listen: "{listen}"' in JS
        assert f"  {code}: {{\n" in JS.split("const FEED_INDIC", 1)[1].split("// Language switch", 1)[0]
    assert 'data-feed-speak="indic"' in submit and 'lang="${code}"' in JS
    assert re.search(r'\.onclick = \(\) => speak\(english, "en-IN",', submit)
    assert "listen.onclick = () => speak(line, L.tag, note)" in submit


def test_forecast_table_says_which_rows_are_model_only():
    assert ">model only</span>" in JS and 'id="forecast-note"' in (STATIC / "index.html").read_text(encoding="utf-8")
    assert '$("#forecast-note").textContent = forecastNote(rows.filter((f) => f.adj))' in JS and "no edge (Brier" in JS


def test_english_forecast_text_uses_recorded_reasons_and_trading_days():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the forecast note")
    forecasts = json.loads((STATIC.parent.parent / "outputs" / "forecasts.json").read_text(encoding="utf-8"))
    rows = [row["forecast"] for row in forecasts]
    state = {"forecasts": [{"p": f["p_final"], "adj": f["adjustment"]} for f in rows]}
    state["calibration"] = {"brier_final": 0.25, "brier_coin_0.5": 0.25}
    adjusted = [f for f in rows if f["adjustment"]]
    template = "function forecastNote" + JS.split("function forecastNote", 1)[1].split("\n}", 1)[0] + "\n}"
    script = f"const STATE = {json.dumps(state)}; const pct = (p) => Math.round(p * 100) + '%';\n{template}"
    script += f"\nconsole.log(forecastNote({json.dumps(adjusted)}));"
    note = subprocess.run([node], input=script, encoding="utf-8", capture_output=True, check=True).stdout
    assert "12 moves recorded “A material decisive claim cites a tier-1 document”" in note
    assert "6 moves recorded “Decisive news lacks independent corroboration”" in note
    assert "smaller adjustment cap" in note and "only verified" not in note
    assert 'title="The desk kept the statistical estimate"' in JS
    capped = [f for f in rows if not f["adjustment"] and f["adjustment_cap"] == 0]
    assert capped and "or its evidence did not allow one" in JS  # not always the judge's own choice
    assert 'badge.title = moved.get(badge.closest("tr").dataset.c)?.adjustment_reason' in JS
    assert "/api/company/${encodeURIComponent(row.company)}" not in JS  # no per-row fetch on load
    assert '"adjustment_reason": getattr(f, "adjustment_reason", "")' in (STATIC.parent / "app.py").read_text(
        encoding="utf-8"
    )
    assert "over the next ${esc(f.horizon_days)} trading days" in JS


def test_price_metrics_show_as_percentages_only_where_cited():
    assert 'NOT_PERCENT = new Set(["beta_60d", "volume_z", "vol_ratio"])' in JS
    assert "asPercent(part, metricValues(citedIds(" in JS
    assert "asPercent(x.text, metricValues([x.claim_id]))" in JS
    assert "${fraction(m.value)} (${m.value})" in JS


def test_voice_and_hindi_summary_are_client_side_and_never_automatic():
    company = JS.split("async function openCompany", 1)[1].split("async function showClaim", 1)[0]
    for needle in ("speechSynthesis", "en-IN", "hi-IN", "ta-IN", "kn-IN", 'lang="${code}"', "speechSynthesis.cancel()"):
        assert needle in JS, needle
    assert 'aria-label="Listen to this summary in English"' in company and 'listenLabel: "हिंदी में सुनें"' in JS
    assert "speechSynthesis.speak(" not in company and ".onclick = () => speak(" in company  # only on a click
    assert "No ${lang} voice was found" in JS and "This browser cannot read aloud" in JS
    browser_voice = JS.split("function browserSpeak", 1)[1].split("// The same text without the citation", 1)[0]
    assert "fetch(" not in browser_voice  # the browser fallback never calls the server
    assert 'fetch("/api/speak"' in JS and "browserSpeak(text, lang, note)" in JS  # Gnani first, then the fallback
    assert "const summary = L.summary(f, c);" in company
    assert "listen.onclick = () => speak(summary, L.tag, note)" in company
    assert "indicSwitchHtml()" in company and 'aria-pressed="${code === INDIC_LANG}"' in JS


def test_language_switch_is_a_labelled_group_of_pressed_buttons():
    switch = JS.split("function indicSwitchHtml", 1)[1].split("// Wire the switch", 1)[0]
    assert 'role="group" aria-label="Summary language"' in switch and 'type="button"' in switch
    assert [name for name in ("हिंदी", "தமிழ்", "ಕನ್ನಡ") if f'name: "{name}"' in JS] == ["हिंदी", "தமிழ்", "ಕನ್ನಡ"]


def _summary_renderer(name):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the summary templates")
    template = f"function {name}" + JS.split(f"function {name}", 1)[1].split("\n}", 1)[0] + "\n}"

    def render(forecast):
        script = f"{template}\nconst f = {json.dumps(forecast)};\nconsole.log({name}(f, f.company));"
        return subprocess.run([node], input=script, encoding="utf-8", capture_output=True, check=True).stdout.strip()

    return render


@pytest.fixture
def hindi_summary():
    return _summary_renderer("hindiSummary")


@pytest.fixture(params=["tamilSummary", "kannadaSummary"])
def tamil_or_kannada(request):
    return _summary_renderer(request.param), request.param


def test_hindi_summary_keeps_model_estimate_without_inventing_reason(hindi_summary):
    forecasts = json.loads((STATIC.parent.parent / "outputs" / "forecasts.json").read_text(encoding="utf-8"))
    f = next(row["forecast"] for row in forecasts if row["forecast"]["company"] == "AXISBANK")
    assert f["adjustment"] == 0 and f["adjustment_cap"] == 0.30

    summary = hindi_summary(f)

    assert "डेस्क ने सांख्यिकीय मॉडल का अनुमान बरकरार रखा।" in summary
    assert "सबूत" not in summary


def test_hindi_summary_uses_forecast_trading_days(hindi_summary):
    f = {"company": "S03", "p_base": 0.52, "p_final": 0.52, "adjustment": 0, "horizon_days": 10}

    assert "अगले 10 कारोबारी दिनों में" in hindi_summary(f)


def test_only_latest_company_request_updates_panel():
    company = JS.split("async function openCompany", 1)[1].split("async function showClaim", 1)[0]
    guard = "if (request !== companyRequest) return;"
    assert "const request = ++companyRequest;" in company
    assert re.search(r"await api\([^\n]+\);\s*" + re.escape(guard), company)
    assert re.search(r"catch \(err\) \{\s*" + re.escape(guard), company)


def test_feed_refreshes_open_company_without_scroll_or_heading_focus():
    submit = JS.split('$("#feed-form").onsubmit', 1)[1]
    assert submit.index("await load();") < submit.index("await openCompany(CURRENT.forecast.company, { focus: false })")
    assert "{ focus = true }" in JS
    assert re.search(r"if \(focus\) \{\s*sec\.scrollIntoView\([^\n]+\);\s*sec\.querySelector\([^\n]+\)\.focus", JS)


def test_citation_fetch_reports_failure_without_opening_dialog(page):
    claim = JS.split("async function showClaim", 1)[1].split("function renderPortfolio", 1)[0]
    assert re.search(r'catch \(err\) \{\s*showError\("#page-error", [^\n]+\);\s*return;', claim)
    assert claim.index("catch (err)") < claim.index(".showModal()")
    assert any(a.get("id") == "page-error" and a.get("role") == "alert" for _, a in page.tags)


def test_company_presets_start_disabled_until_forecasts_load():
    assert """document.querySelectorAll('[data-preset="fraud"], [data-preset="poison"]')""" in JS
    assert JS.index("COMPANY_PRESETS.forEach((b) => { b.disabled = true; });") < JS.index("load().catch(")
    assert re.search(r"STATE = await api\([^\n]+\);\s*COMPANY_PRESETS\.forEach\(.*!STATE\.forecasts\.length", JS)


def test_company_scroll_reads_current_motion_preference():
    assert 'const REDUCED_MOTION = window.matchMedia("(prefers-reduced-motion: reduce)");' in JS
    assert re.findall(r"scrollIntoView\(\{ behavior: (\S+) \?", JS) == ["REDUCED_MOTION.matches"] * 2


def test_source_dialog_wraps_long_tokens_and_preserves_whitespace():
    doc = re.search(r"\.doc\s*\{([^}]+)\}", CSS)[1]
    assert "overflow-wrap: anywhere" in doc
    assert "white-space: pre-wrap" in doc


def test_portfolio_brake_line_names_the_backtest_date_it_comes_from():
    line = next(row for row in JS.splitlines() if "Drawdown brake ·" in row)
    assert "p.backtest?.period_end" in line and "carried forward" in line


def test_tamil_and_kannada_templates_use_the_forecasts_own_numbers(tamil_or_kannada):
    render, name = tamil_or_kannada
    moved = {"company": "S03", "p_base": 0.52, "p_final": 0.58, "adjustment": 0.3, "horizon_days": 10}
    text = render(moved)
    assert text.startswith("S03:") and "58%" in text and "52%" in text and "10" in text, name
    assert "NIFTY 50" in text and "ESG" not in text
    lowered = render({**moved, "p_final": 0.46, "adjustment": -0.3})
    assert "46%" in lowered and lowered != text


def test_tamil_and_kannada_templates_keep_the_model_estimate_without_inventing_a_reason(tamil_or_kannada):
    render, name = tamil_or_kannada
    kept = render({"company": "AXISBANK", "p_base": 0.52, "p_final": 0.52, "adjustment": 0, "horizon_days": 20})
    moved = render({"company": "AXISBANK", "p_base": 0.52, "p_final": 0.55, "adjustment": 0.1, "horizon_days": 20})
    assert kept.count("%") == 1 and kept.count("52%") == 1, name  # unchanged: only the model's number, no reason
    assert moved.count("52%") == 1 and moved.count("55%") == 2, name  # moved: model once, desk twice
    assert "20" in kept


def test_source_dialog_waits_for_computed_values_during_startup():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the dialog helper")
    assert "metrics_pending" in JS.split("async function showClaim", 1)[1].split("function renderPortfolio", 1)[0]
    helpers = "\n".join(
        prefix + "function " + name + JS.split(f"function {name}", 1)[1].split("\n}\n", 1)[0] + "\n}"
        for prefix, name in (("", "appendMetrics"), ("async ", "awaitMetrics"))
    )
    script = """
    const NOT_PERCENT = new Set(), fraction = (v) => v;
    let sourceRequest = 1;
    const metric = { metric_id: "JIOFIN:rel_20d", value: 0.05, formula: "20d return", window: "to 2026-12-04" };
    const company = { forecast: { company: "JIOFIN" }, metrics: [], metrics_pending: true };
    let CURRENT = company;
    const metricFor = (id) => company.metrics.find((m) => m.metric_id === id);
    const els = [];
    const mk = () => ({
      setAttribute() {},
      remove() { els.splice(els.indexOf(this), 1); },
    });
    const document = { createElement: mk };
    const body = { append: (e) => els.push(e) };
    const realTimeout = setTimeout;
    globalThis.setTimeout = (fn) => realTimeout(fn, 0);
    let calls = 0;
    const pending = { metrics: [], metrics_pending: true };
    const ready = { metrics: [metric], metrics_pending: false };
    const api = async () => (++calls < 3 ? pending : ready);
    HELPERS
    const claim = { metric_ids: ["JIOFIN:rel_20d"] };
    (async () => {
      const first = awaitMetrics(company, claim, body, 1);
      await new Promise((r) => realTimeout(r, 0));
      const loading = els[0].textContent;
      await first;
      console.log(JSON.stringify({ loading, calls, left: els.map((e) => e.textContent) }));
    })();
    """.replace("HELPERS", helpers)
    out = subprocess.run([node], input=script, encoding="utf-8", capture_output=True, check=True).stdout.strip()
    result = json.loads(out)
    assert result["loading"].startswith("Loading the computed values") and result["calls"] == 3
    assert result["left"] == ["JIOFIN:rel_20d = 0.05 (0.05)\n20d return\nto 2026-12-04"]


def _js_functions(*names):
    """The source of top-level app.js functions, to run under Node."""
    return "\n".join(f"function {n}(" + JS.split(f"function {n}(", 1)[1].split("\n}\n", 1)[0] + "\n}" for n in names)


def _node(script):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute app.js helpers")
    return json.loads(subprocess.run([node], input=script, encoding="utf-8", capture_output=True, check=True).stdout)


def test_feed_verdict_names_the_real_reason_for_every_held_or_failed_item():
    script = """
    const esc = (s) => String(s);
    HELPERS
    const stamp = (html) => html.match(/class="stamp">([^<]*)/)[1];
    const run = (r, status, reasons) => verdict(r, r.verification || {}, status, reasons, "");
    const lone = run({}, "hype", ["promotional pump language"]);
    const crowd = run({}, "hype", ["coordinated: 4 near-identical posts from 3 accounts"]);
    const failed = run({ error: "The desk could not finish this item." }, undefined, []);
    const checked = { already_reflected: true, unchecked: ["unanimously"] };
    const reflected = run({ verification: checked }, "already reflected", []);
    console.log(JSON.stringify({ lone: stamp(lone), loneText: lone, crowd: stamp(crowd), failed: stamp(failed),
      failedText: failed, reflected }));
    """.replace("HELPERS", _js_functions("verdict"))
    out = _node(script)
    assert out["lone"] == "Held · promotional post" and "Near-identical" not in out["loneText"]
    assert out["crowd"] == "Held · coordinated hype"
    assert out["failed"] == "Failed" and "Not measured" in out["failedText"] and "No forecast" not in out["failedText"]
    # A decision on file that no forecast cites is still evidence the desk holds; never "forecasts include it".
    assert "already part of the desk's evidence" in out["reflected"] and "forecasts already" not in out["reflected"]
    assert "Not checked against the record: unanimously." in out["reflected"]  # shown beside the verdict


def test_the_page_says_when_a_stand_in_made_the_call():
    script = """
    const esc = (s) => String(s);
    HELPERS
    const own = { judge_model: "gemini-3.6-flash", judge_stand_in: false };
    const lite = { judge_model: "gemini-3.1-flash-lite", judge_stand_in: true };
    const old = { judge_model: "" };
    console.log(JSON.stringify({ own: ruledBy(own), lite: ruledBy(lite), old: ruledBy(old),
      some: standInNote([own, lite, old]), none: standInNote([own]), unknown: standInNote([old]) }));
    """.replace("HELPERS", _js_functions("ruledBy", "standInNote"))
    out = _node(script)
    assert "Stand-in" in out["lite"] and "gemini-3.1-flash-lite made this call" in out["lite"]
    assert "the judge's own model, gemini-3.6-flash" in out["own"] and "Stand-in" not in out["own"]
    assert out["old"] == out["none"] == out["unknown"] == ""  # a forecast that does not know claims nothing
    assert "1 of the 2 calls" in out["some"]


def test_the_page_explains_both_signatures():
    script = """
    const esc = String;
    HELPERS
    const f = { sign_1_model: "A", sign_2_model: "B", sign_1_lean: "lower", sign_2_lean: "lower" };
    const text = (verdict, votes) => ruledBy({ ...f, verdict, ...votes }).replace(/<[^>]+>/g, "");
    const lite = { judge_model: "A", judge_stand_in: true };
    console.log(JSON.stringify([
      text("agreed"), text("disagreed", { sign_2_lean: "keep" }),
      text("one answer", { sign_2_lean: "no answer" }), text("one answer", { sign_1_lean: "no answer" }),
      standInNote([lite, { ...lite, verdict: "agreed" }])
    ]));
    """.replace("HELPERS", _js_functions("ruledBy", "standInNote"))
    agreed, split, first, second, note = _node(script)
    assert agreed == "Two signatures: A and B both said lower."
    assert split == "The judges disagreed: A said lower, B said keep. So the odds stay."
    assert first == "Only A answered. One signature is not enough, so the odds stay."
    assert second == "Only B answered. One signature is not enough, so the odds stay."
    assert "1 of the 1 calls" in note


def test_feed_already_reflected_lines_do_not_name_the_rbi_for_a_company_filing():
    feed = JS.split("const FEED_INDIC", 1)[1].split("// Language switch", 1)[0]
    lines = [line for line in feed.splitlines() if '"already reflected"' in line]
    assert len(lines) == 3 and not any(word in line for line in lines for word in ("आरबीआई", "ரிசர்வ்", "ಆರ್‌ಬಿಐ"))


def test_a_metric_cited_during_startup_is_a_button_that_waits_for_its_value():
    script = """
    const esc = (s) => String(s);
    const asPercent = (t) => t, metricValues = () => [], citedIds = (r) => r.split(/[\\s,]+/);
    let CURRENT = { forecast: { company: "TMPV" }, claims: [], metrics: [], metrics_pending: true };
    HELPERS
    const pending = withCites("Beta is high [TMPV:beta_60d].");
    const claimLike = withCites("See [TMPV:C9].");
    CURRENT.metrics_pending = false;
    const ready = withCites("Beta is high [TMPV:beta_60d].");
    console.log(JSON.stringify({ pending, claimLike, ready }));
    """.replace("HELPERS", _js_functions("claimFor", "metricFor", "pendingMetric", "withCites"))
    out = _node(script)
    assert 'data-claim="TMPV:beta_60d"' in out["pending"]
    assert "<button" not in out["claimLike"] and "<button" not in out["ready"]
    show = JS.split("async function showClaim", 1)[1].split("function renderPortfolio", 1)[0]
    assert "pendingMetric(id)" in show and "awaitMetrics(company, wanted, body, request)" in show


def test_forecast_rows_show_why_the_agents_moved_a_forecast_without_hovering():
    row = JS.split("function forecastRow", 1)[1].split("function renderForecasts", 1)[0]
    assert '<span class="why-moved hide-sm">${esc(f.adjustment_reason)}</span>' in row
    assert "f.adjustment_reason ?" in row  # a row without a reason shows nothing


def _sections(page: Page) -> list[str]:
    """Each <section>'s label target, in page order."""
    return [a.get("aria-labelledby", "") for t, a in page.tags if t == "section"]


def test_forecasts_come_first_for_visitors(page):
    assert _sections(page) == ["h-intro", "h-company", "h-forecasts", "h-blocked", "h-feed", "h-portfolio", "h-calib"]


def test_section_nav_targets_exist(page):
    ids = {a.get("id") for _, a in page.tags}
    nav = HTML.split('<nav class="sections"', 1)[1].split("</nav>", 1)[0]
    targets = re.findall(r'href="#([\w-]+)"', nav)
    assert targets and all(t in ids for t in targets)
    assert "scroll-padding-top" in CSS  # 2.4.11: the sticky nav never hides a linked or focused heading
    intro = HTML.split('aria-labelledby="h-intro"', 1)[1].split("</section>", 1)[0]
    assert 'href="#h-forecasts"' in intro and 'href="#h-feed"' in intro and "frozen snapshot" in intro


def test_plain_language_explanations():
    assert HTML.count('<details class="explain">') >= 5 and "<summary>What does this mean?</summary>" in HTML
    assert "It is not the chance of making a profit" in HTML and "Brier score" in HTML
    assert '<details class="explain"><summary>What does this mean?</summary>' in JS and "tier-1" in JS
    assert '$("#forecast-plain").textContent' in JS and 'id="forecast-plain"' in HTML


def test_visitor_trust_and_privacy(page):
    notice = HTML.split('<aside class="notice"', 1)[1].split("</aside>", 1)[0]
    assert "not a SEBI-registered research analyst" in notice and "not investment advice" in notice
    privacy = "kept only in this server's memory (never saved to disk)"
    assert HTML.count(privacy) == 2  # under the feed box and in About
    textarea = next(a for t, a in page.tags if t == "textarea")
    assert "privacy-note" in textarea.get("aria-describedby", "").split()
    about = next(a for t, a in page.tags if a.get("id") == "about")
    assert about.get("aria-labelledby") == "about-title" and 'id="about-title"' in HTML
    assert HTML.count("data-open-about") == 2 and '$("#about").showModal()' in JS
    for _, a in page.tags:
        if a.get("target") == "_blank":
            assert a.get("rel") == "noopener"


def test_empty_source_is_sent_as_visitor(page):
    source = next(a for t, a in page.tags if t == "input" and a.get("name") == "source")
    assert source.get("value") == "" and source.get("placeholder")
    assert 'source: f.source.value.trim() || "visitor"' in JS


DARK = dict(
    re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", CSS.split(':root[data-theme="dark"]', 1)[1].split("}", 1)[0])
)


@pytest.mark.parametrize(("fg", "bg"), [*TEXT_PAIRS, ("khata-ink", "khata"), ("ink", "mark")])
def test_night_ledger_text_contrast(fg, bg):
    assert _ratio(DARK[fg], DARK[bg]) >= 4.5


def test_day_ledger_masthead_and_highlight_contrast():
    assert _ratio(ROOT["khata-ink"], ROOT["khata"]) >= 4.5 and _ratio(ROOT["ink"], ROOT["mark"]) >= 4.5


def test_both_dark_blocks_match():
    media = CSS.split("@media (prefers-color-scheme: dark)", 1)[1].split("}\n}", 1)[0]
    assert dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", media)) == DARK


def test_motion_is_decorative_and_optional():
    assert "@keyframes stamp" in CSS and "@keyframes highlight" in CSS
    assert "REDUCED_MOTION.matches" in JS.split("function tally", 1)[1].split("\n}", 1)[0]


def test_display_settings_and_watchlist_stay_in_the_browser(page):
    radios = [a for t, a in page.tags if t == "input" and a.get("type") == "radio"]
    assert {a["name"] for a in radios} == {"theme", "text"} and len(radios) == 6
    assert 'localStorage.getItem("finzeta.display")' in HTML  # applied before paint
    assert "fetch(" not in JS.split("function writeStore", 1)[1].split("\n}", 1)[0]
    assert "saved only in this browser" in HTML


def test_table_tools_are_labelled_and_sortable(page):
    ids = {a.get("id"): t for t, a in page.tags}
    assert ids.get("fc-search") == "input" and ids.get("fc-sector") == "select"
    sorted_cols = [a for t, a in page.tags if t == "th" and a.get("aria-sort")]
    assert [a["aria-sort"] for a in sorted_cols] == ["descending"]
    assert 'th.setAttribute("aria-sort"' in JS and 'aria-pressed="${WATCH.has(f.company)}"' in JS


def test_company_links_are_shareable():
    assert 'history.pushState(null, "", `#c=${encodeURIComponent(c)}`)' in JS
    assert 'window.addEventListener("popstate", syncFromUrl)' in JS and "is not one of them" in JS
    assert "load().catch(" in JS and "data-retry-load" in JS and "data-retry-company" in JS


def test_head_has_icon_manifest_and_previews(page):
    links = {a.get("rel"): a.get("href") for t, a in page.tags if t == "link"}
    assert links["icon"] == "/static/icon.svg" and links["manifest"] == "/static/manifest.json"
    manifest = json.loads((STATIC / "manifest.json").read_text(encoding="utf-8"))
    assert (STATIC / "icon.svg").exists() and manifest["short_name"]
    metas = {a.get("name") or a.get("property") for t, a in page.tags if t == "meta"}
    assert {"description", "theme-color", "og:title", "og:description"} <= metas


def test_the_kept_group_does_not_claim_a_verdict_for_a_failed_analysis():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to execute the forecasts note")
    template = "function keptNote" + JS.split("function keptNote", 1)[1].split("\n}", 1)[0] + "\n}"
    script = f"{template}\nconst ok = {{}}, failed = {{ error: true }};\n" + (
        "console.log(JSON.stringify([keptNote([ok], [ok]), keptNote([ok], [ok, failed]), keptNote([], [ok])]));"
    )
    run = subprocess.run([node], input=script, encoding="utf-8", capture_output=True, check=True)
    unchanged, mixed, none_changed = json.loads(run.stdout)
    assert "asked for no change" in unchanged  # every kept row has a verdict: the sentence is true
    assert mixed == none_changed == ""  # one failed row has none; nothing changed, so nothing to explain

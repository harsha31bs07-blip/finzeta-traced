"use strict";
// Every number on this page is counted here from signed.js, a copy of Sentry's records. tests/test_signed_page.py checks the counts.
const RUNS = window.SIGNED, $ = (id) => document.getElementById(id);
const JUDGE = ["gemini-3.5-flash", "gemini-3.6-flash"]; // asked for as 3.5, answers as 3.6: one model, one quota
const LEAN = { keep: "Keep the odds", lower: "Lower the odds", raise: "Raise the odds" };
const NOTES = {
  "2026-12-18": "With the fix: nobody but the judge may use the judge's model.",
  "2026-12-19": "The fix held, no other agent touched the judge's model. But Google was overloaded, then the day's calls ran out, and the judge was missing again.",
  "2026-12-20": "Same rule, a calmer day at Google.",
  "2026-12-22": "Google was overloaded again.",
  "2026-12-23": "A new mode that needs no big judge: two small models sign every verdict, and the odds move only if they agree.",
};
const WHY = { 429: "too many requests (429)", 503: "unavailable (503)", 504: "timed out (504)" };
const why = (code) => WHY[code] ?? (code ? `error ${code}` : "no reply"); // the HTTP status Sentry has for a failed call
// The card worth opening first on that day.
const TRY = {
  "2026-12-17": "Tap Infosys, or any card, to open Sentry's record.",
  "2026-12-19": "Tap IndiGo: four failed calls, then a small model, and still ok.",
  "2026-12-23": "Tap Maruti Suzuki, the only one where they disagreed.",
};
const state = { run: 0, shown: false, later: false, guess: new Set() };

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text != null) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}
const day = (run, options) => new Date(`${run.day}T00:00:00Z`).toLocaleDateString("en-GB", { timeZone: "UTC", day: "numeric", month: "long", ...options });
// The last answer of a signature signs. A refused call names a model too, the one that was asked, so only "ok" counts.
const signers = (v) => [1, 2].map((n) => v.calls.filter((c) => c.signature === n && c.status === "ok").at(-1)?.response_model).filter(Boolean);
const byJudge = (v) => signers(v).some((m) => JUDGE.includes(m));
const twoSign = (run) => run.verdicts.some((v) => v.leans.length === 2);
const own = (run) => run.verdicts.filter(byJudge).length;
// Days later the judge's own model read the same file out of the trace. "later" is what it said then.
const same = (list) => list.filter((v) => v.later.lean === v.leans[0]).length;
function cameBack(run) {
  const waited = run.verdicts.filter((v) => !byJudge(v)), list = waited.filter((v) => v.later), control = run.verdicts.filter((v) => byJudge(v) && v.later);
  if (!list.length) return "";
  const n = same(list), files = list.length === waited.length ? `all ${list.length} files` : `${list.length} of the ${waited.length} files`;
  return `On ${laterDay(list[0].later)} the judge came back. It read ${files} that stand-ins had signed, straight out of their traces. It said the same as the stand-in on ${n}${n < list.length ? `, and something else on ${list.length - n}` : ""}.`
    + (control.length ? ` I also asked it again about ${control.length === 1 ? "the one it had" : `the ${control.length} it had`} signed itself: ${control.length > 1 ? `the same on ${same(control)}` : same(control) ? "the same" : "something else"}.` : "");
}
const laterDay = (later) => new Date(later.timestamp).toLocaleDateString("en-GB", { timeZone: "Asia/Kolkata", day: "numeric", month: "long" });
const agreed = (run) => run.verdicts.filter((v) => new Set(v.leans).size === 1).length;

function drawDays() {
  $("days").replaceChildren(...RUNS.map((run, i) => {
    const b = el("button");
    b.type = "button";
    b.setAttribute("aria-pressed", i === state.run);
    b.append(day(run, { month: "short" }), el("b", twoSign(run) ? "none" : own(run), twoSign(run) ? "none" : null));
    b.onclick = () => { state.run = i; draw(); $("days").children[i].focus(); $("status").textContent = $("ask").textContent; };
    return b;
  }));
}

function card(v, i) {
  const item = el("li"), b = el("button"), foot = el("span", null, "foot"), mark = el("span", null, "marks"), two = v.leans.length === 2;
  b.type = "button";
  b.style.setProperty("--i", i);
  // In Sentry the agent of every verdict is called Judge, whoever answered.
  const sign = el("span", null, "sign");
  sign.append(el("span", "signed ", "sr"), el("span", "Judge", "ink"));
  foot.append(sign, el("span", "ok", "pass"));
  if (state.shown) {
    if (two) mark.append(el("span", v.leans[0] === v.leans[1] ? "2 signed, agreed" : "2 signed, disagreed", v.leans[0] === v.leans[1] ? "guess" : "standin"));
    else mark.append(byJudge(v) ? el("span", "the judge", "judge") : el("span", "stand-in", "standin"));
    if (!byJudge(v)) b.classList.add("not-judge");
    if (state.later && v.later && !byJudge(v)) mark.append(el("span", v.later.lean === v.leans[0] ? "judge: same" : `judge: ${v.later.lean}`, v.later.lean === v.leans[0] ? "same" : "judge other"));
    if (state.run === 0 && state.guess.has(v.company)) {
      b.classList.add("picked");
      mark.append(el("span", ", your pick", "sr"));
    }
    b.setAttribute("aria-haspopup", "dialog");
    b.onclick = () => { b.focus(); showRecord(v); }; // Safari does not focus a tapped button, and the closed record gives the focus back to it
  } else {
    b.setAttribute("aria-pressed", state.guess.has(v.company));
    b.onclick = () => pick(v.company, b);
  }
  b.append(el("span", v.name, "name"), el("span", v.leans[0] === v.leans.at(-1) ? LEAN[v.leans[0]] : `One says ${v.leans[0]}, one says ${v.leans[1]}`, `lean ${v.leans[0] === v.leans.at(-1) ? v.leans[0] : "split"}`), foot, mark);
  item.append(b);
  return item;
}

function pick(company, b) {
  if (state.guess.has(company)) state.guess.delete(company);
  else if (state.guess.size < own(RUNS[0])) state.guess.add(company);
  else return void ($("picked").textContent = $("status").textContent = "You have picked 3. Tap one again to change it.");
  b.setAttribute("aria-pressed", state.guess.has(company));
  $("picked").textContent = $("status").textContent = `${state.guess.size} of ${own(RUNS[0])} picked`;
}

function headline(run) {
  if (twoSign(run)) return `${day(run)}: both signed all ${run.verdicts.length}, and agreed on ${agreed(run)}.`;
  const n = own(run);
  return `${day(run)}: the judge signed ${n}${n === run.verdicts.length ? ". All of them" : `. Stand-ins signed ${run.verdicts.length - n}`}.`;
}

function draw() {
  const run = RUNS[state.run];
  $("days").hidden = $("days-label").hidden = !state.shown;
  const back = state.shown ? cameBack(run) : "";
  $("actions").hidden = state.shown && (state.later || !back);
  $("reveal").hidden = $("picked").hidden = state.shown;
  $("again").hidden = !state.shown;
  $("back").textContent = back;
  $("later").hidden = !state.later || !back;
  $("stake").hidden = state.run !== 0;
  $("run").hidden = !state.shown || !run.judge_model_calls.length;
  $("cards").classList.toggle("shown", state.shown);
  $("cards").classList.toggle("later", state.later);
  $("cards").replaceChildren(...run.verdicts.map(card));
  if (!state.shown) {
    $("ask").textContent = `The judge signed only ${own(run)} of these ${run.verdicts.length}. Which ${own(run)}?`;
    $("note").textContent = "Smaller models, the stand-ins, signed the rest. Pick three cards, then ask Sentry.";
    return;
  }
  drawDays();
  $("ask").textContent = headline(run);
  const hits = run.verdicts.filter((v) => state.guess.has(v.company) && byJudge(v)).length;
  $("score").hidden = state.run !== 0;
  $("score").textContent = `${state.guess.size ? `You found ${hits} of ${own(run)}. ` : ""}The slips could not tell you: ok only means that some model answered. The trace can: for every verdict my code writes the model I wanted next to the one that answered.`;
  $("note").textContent = [NOTES[run.day], TRY[run.day] ?? "Tap a card to open Sentry's record."].filter(Boolean).join(" ");
  if (state.run === 0) {
    const down = el("a", "So where was the judge?");
    down.href = "#run";
    $("note").append(" ", down);
  }
  drawStrip(run);
}

function drawStrip(run) {
  const calls = run.judge_model_calls, end = Math.max(...calls.map((c) => c.at), ...run.verdicts.map((v) => v.at));
  const rows = [["Other agents", calls.filter((c) => c.agent !== "Judge")], ["The judge", calls.filter((c) => c.agent === "Judge")]];
  const count = (list) => `${list.filter((c) => c.ok).length} answered, ${list.filter((c) => !c.ok).length} failed`;
  const tally = (list) => [...new Set(list.map((c) => c.code))].map((code) => [list.filter((c) => c.code === code).length, why(code)]).sort((a, b) => b[0] - a[0]).map(([n, text], i, all) => (all.length > 1 ? `${n} ${text}` : text)).join(", ");
  const answers = calls.filter((c) => c.ok), others = answers.filter((c) => c.agent !== "Judge").length, came = Math.max(...answers.map((c) => c.at + c.took)), after = calls.filter((c) => c.at > came);
  $("run-title").textContent = others ? "So where was the judge?" : "Who used the judge's model in this run?";
  $("run-note").textContent = others
    ? `My own other agents got there first. The judge's model gave ${answers.length} answers, and ${others} went to them. They research, argue and explain with small models, but when those were busy, my old code let them use the judge's.`
    : `Only the judge. ${answers.length} of its calls got an answer, ${calls.length - answers.length} failed: ${tally(calls.filter((c) => !c.ok))}.`;
  $("run-limit").textContent = others ? `Google's free tier gives the judge's model 20 calls a day, and some failed calls seem to count too. After its last answer, ${after.length} more calls to it all failed: ${tally(after)}.` : "";
  // One square for each answer: full is the judge's, empty was used up by another agent.
  $("answers").replaceChildren(...answers.map((_, i) => {
    const square = el("i", null, i < others ? "taken" : null);
    square.style.setProperty("--i", i);
    return square;
  }));
  const kept = answers.length - others, part = (n, text, cls) => { const s = el("span"); s.append(el("i", null, cls), ` ${n} ${text}`); return s; };
  $("answers-key").replaceChildren(...(others ? [part(others, "used by my other agents", "taken")] : []), part(kept, "for the judge"));
  $("answers").setAttribute("aria-label", `${answers.length} answers of the judge's model: ${others} used by other agents, ${kept} for the judge.`);
  $("strip").replaceChildren(...rows.map(([name, list]) => {
    const row = el("div", null, "row"), track = el("div", null, "track");
    row.append(el("p", `${name}: ${list.length ? count(list) : "no calls"}`), track);
    let lane = 0;
    track.append(...list.map((c, i) => {
      const dot = el("i", null, c.ok ? "dot" : "dot bad");
      lane = i && c.at - list[i - 1].at < end * 0.045 ? (lane + 1) % 3 : 0; // marks that would hide each other go below each other
      dot.style.left = `${(100 * c.at) / end}%`;
      dot.style.top = `${[18, 50, 82][lane]}%`;
      return dot;
    }));
    return row;
  }), el("span", "first call", "time"), el("span", `${Math.round(end / 60)} minutes`, "time end"));
  $("strip").setAttribute("aria-label", `Calls to the judge's model during the run. ${rows.map(([name, list]) => `${name}: ${list.length ? count(list) : "no calls"}`).join(". ")}.`);
}

function showRecord(v) {
  const run = RUNS[state.run], two = v.leans.length === 2, body = $("record-body");
  $("record-title").textContent = `Who signed this? ${v.name}`;
  const tried = v.calls.some((c) => JUDGE.includes(c.requested_model));
  $("record-sub").textContent = two ? "Two small models were asked, on purpose."
    : byJudge(v) && v.calls.at(-1).requested_model !== v.calls[0].judge_requested ? "The judge did, called by its other name. When I call gemini-3.5-flash, Google names that answer gemini-3.6-flash too, so both count as the judge."
    : byJudge(v) ? "The judge did. When I call gemini-3.5-flash, Google names the answer gemini-3.6-flash, so both names count as the judge."
    : JUDGE.every((m) => v.calls.some((c) => c.requested_model === m)) ? "Not the judge. Its model failed under both its names, gemini-3.5-flash and gemini-3.6-flash, and a stand-in signed."
    : tried ? "Not the judge. Its model failed, and a stand-in signed."
    : "Not the judge. Its model was not even tried: earlier calls to it had failed, so the app was skipping it for a while. A stand-in signed.";
  body.replaceChildren();
  const named = new Set(); // each attribute is named once, where it first appears
  for (const [i, c] of v.calls.entries()) {
    const list = el("dl"), line = (k, value, cls, attribute) => {
      const dd = el("dd");
      dd.append(el("span", value, cls));
      if (attribute && !named.has(attribute)) dd.append(el("code", attribute));
      named.add(attribute);
      list.append(el("dt", k), dd);
    };
    if (two) line("Signature", `${c.signature} of 2: ${LEAN[v.leans[c.signature - 1]].toLowerCase()}`);
    if (!two && i === 0) line("Wanted", c.judge_requested, null, "finzeta.model_requested"); // the same for every try: compare it with the last "Answered"
    line("Called", c.requested_model, null, "gen_ai.request.model");
    if (c.status === "ok") line("Answered", c.response_model, two ? null : JUDGE.includes(c.response_model) ? "judge" : "standin", "gen_ai.response.model");
    else line("Answered", `nobody: ${why(c.code)}`, "nobody", c.code && "http.response.status_code");
    const when = new Date(c.timestamp).toLocaleTimeString("en-GB", { timeZone: "Asia/Kolkata" });
    line("When", `${day(run)}, ${when} IST, took ${(c.duration_ms / 1000).toFixed(1)} s`);
    if (c.input_tokens != null && c.output_tokens != null) line("Tokens", `read ${c.input_tokens.toLocaleString("en-GB")}, wrote ${c.output_tokens.toLocaleString("en-GB")} (thinking included)`);
    body.append(list);
  }
  body.append(el("p", `Sentry trace ${v.trace_id}. Copied on 24 December 2026.`, "trace"));
  if (v.later) {
    const list = el("dl"), line = (k, value, cls) => {
      const dd = el("dd");
      dd.append(el("span", value, cls));
      list.append(el("dt", k), dd);
    };
    line("Answered", v.later.model, "judge");
    line("Says", `${LEAN[v.later.lean].toLowerCase()}, ${v.later.lean === v.leans[0] ? "the same as" : "not the same as"} the first verdict`);
    line("When", `${laterDay(v.later)}, ${new Date(v.later.timestamp).toLocaleTimeString("en-GB", { timeZone: "Asia/Kolkata" })} IST`);
    body.append(el("h3", byJudge(v) ? "Asked again" : "The judge came back"), el("p", "It read the same file, taken out of the trace above. The first verdict stays as it was."), list, el("p", `Sentry trace ${v.later.trace_id}`, "trace"));
  }
  $("record").showModal();
  $("record-title").focus();
}

// Only a press and a release outside the box close it: not a tap on its margin, not a drag that selects the trace id, not the second half of a double-click.
const outside = (e) => { const r = $("record").getBoundingClientRect(); return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom; };
let pressed = false;
const calm = () => (matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth");
// Firefox does not count the sticky bar when it brings a focused card into view. Keyboard only: a scroll under a finger would lose the tap.
$("cards").addEventListener("focusin", (e) => {
  const under = e.target.getBoundingClientRect().bottom - $("actions").getBoundingClientRect().top;
  if (!$("actions").hidden && under > 0 && e.target.matches(":focus-visible")) scrollBy(0, under + 8);
});
$("record").addEventListener("mousedown", (e) => { pressed = outside(e); });
$("record").addEventListener("click", (e) => { if (pressed && outside(e) && e.detail < 2) $("record").close(); });
$("reveal").onclick = () => {
  state.shown = true;
  draw();
  $("status").textContent = [$("score"), $("note")].map((e) => e.textContent).join(" ");
  $("ask").focus({ preventScroll: true });
  $("days").scrollIntoView({ block: "start", behavior: calm() });
};
// These two pictures move when somebody looks, not while they are still below the screen.
const looked = new IntersectionObserver((seen) => {
  for (const e of seen) if (e.isIntersecting) { e.target.classList.add("seen"); looked.unobserve(e.target); }
}, { threshold: 0.8 });
looked.observe(document.querySelector(".odds"));
looked.observe($("answers"));
// The second beat: the judge's own answers land on the slips first, then the story below opens.
$("again").onclick = () => {
  state.later = true;
  draw();
  $("status").textContent = $("back").textContent;
  $("later-title").focus({ preventScroll: true });
  $("cards").scrollIntoView({ block: "start", behavior: calm() });
};
draw();

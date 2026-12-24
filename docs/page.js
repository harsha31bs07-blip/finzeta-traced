"use strict";
// Every number on this page is counted here from signed.js, a copy of Sentry's records. tests/test_signed_page.py checks the copy.
const RUNS = window.SIGNED, $ = (id) => document.getElementById(id);
const JUDGE = ["gemini-3.5-flash", "gemini-3.6-flash"]; // asked for as 3.5, answers as 3.6: one model, one quota
const LEAN = { keep: "Keep the odds", lower: "Lower the odds", raise: "Raise the odds" };
const NOTES = {
  "2026-12-17": "Before the fix. When another agent's own model was busy, it could borrow the judge's.",
  "2026-12-18": "After the fix: nobody but the judge may use the judge's model.",
  "2026-12-19": "The fix held, no other agent touched the judge's model. But Google was overloaded, and the judge was missing again.",
  "2026-12-20": "Same rule, a calmer day at Google.",
  "2026-12-22": "Google was overloaded again.",
  "2026-12-23": "Another mode: two small models sign every verdict, and the odds move only if they agree.",
};
const state = { run: 0, shown: false, guess: new Set() };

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
const agreed = (run) => run.verdicts.filter((v) => new Set(v.leans).size === 1).length;

function drawDays() {
  $("days").replaceChildren(...RUNS.map((run, i) => {
    const b = el("button");
    b.type = "button";
    b.setAttribute("aria-pressed", i === state.run);
    b.append(day(run, { month: "short" }), el("b", twoSign(run) ? "2 signers" : `${own(run)} of ${run.verdicts.length}`));
    b.onclick = () => { state.run = i; draw(); $("days").children[i].focus(); };
    return b;
  }));
}

function card(v, i) {
  const item = el("li"), b = el("button"), foot = el("span", null, "foot"), two = v.leans.length === 2;
  b.type = "button";
  b.style.setProperty("--i", i);
  foot.append(el("span", "✓ ok", "pass"));
  if (state.shown) {
    if (two) foot.append(el("span", v.leans[0] === v.leans[1] ? "2 signed, agreed" : "2 signed, disagreed", v.leans[0] === v.leans[1] ? "guess" : "standin"));
    else foot.append(byJudge(v) ? el("span", "the judge", "judge") : el("span", "stand-in", "standin"));
    if (state.run === 0 && state.guess.has(v.company)) foot.append(el("span", "your pick", "guess"));
    b.setAttribute("aria-haspopup", "dialog");
    b.onclick = () => showRecord(v);
  } else {
    b.setAttribute("aria-pressed", state.guess.has(v.company));
    b.onclick = () => pick(v.company, b);
  }
  b.append(el("span", v.name, "name"), el("span", v.leans[0] === v.leans.at(-1) ? LEAN[v.leans[0]] : `One says ${v.leans[0]}, one says ${v.leans[1]}`, "lean"), foot);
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
  if (twoSign(run)) return `${day(run)}: both signed all ${run.verdicts.length}, and agreed on ${agreed(run)}`;
  const n = own(run);
  return `${day(run)}: the judge signed ${n}${n === run.verdicts.length ? ". All of them" : `. A stand-in signed ${run.verdicts.length - n}`}.`;
}

function draw() {
  const run = RUNS[state.run];
  $("days").hidden = !state.shown;
  $("actions").hidden = state.shown;
  $("run").hidden = !state.shown || !run.judge_model_calls.length;
  $("cards").classList.toggle("shown", state.shown);
  $("cards").replaceChildren(...run.verdicts.map(card));
  if (!state.shown) {
    $("ask").textContent = `The judge signed only ${own(run)} of these ${run.verdicts.length}. Which ${own(run)}?`;
    $("note").textContent = "Smaller models, the stand-ins, signed the rest. Pick three cards, then ask Sentry.";
    return;
  }
  drawDays();
  $("ask").textContent = headline(run);
  const hits = run.verdicts.filter((v) => state.guess.has(v.company) && byJudge(v)).length;
  $("score").hidden = !(state.run === 0 && state.guess.size);
  $("score").textContent = `You found ${hits} of ${own(run)}. Nothing on the cards could tell you.`;
  $("note").textContent = `${NOTES[run.day]} Tap a card to open Sentry's record.`;
  drawStrip(run);
}

function drawStrip(run) {
  const calls = run.judge_model_calls, end = Math.max(...calls.map((c) => c.at), ...run.verdicts.map((v) => v.at));
  const rows = [["Other agents", calls.filter((c) => c.agent !== "Judge")], ["The judge", calls.filter((c) => c.agent === "Judge")]];
  const count = (list) => `${list.filter((c) => c.ok).length} answered, ${list.filter((c) => !c.ok).length} failed`;
  const answers = calls.filter((c) => c.ok), others = answers.filter((c) => c.agent !== "Judge").length;
  $("run-title").textContent = others ? "So where was the judge?" : "Who used the judge's model that day?";
  $("run-note").textContent = others
    ? `Google's free tier gives the judge's model 20 calls a day. It gave ${answers.length} answers, and ${others} went to my own other agents. After that it was refused, again and again.`
    : `Only the judge. ${answers.length} of its calls answered, ${calls.length - answers.length} failed.`;
  $("strip").replaceChildren(...rows.map(([name, list]) => {
    const row = el("div", null, "row"), track = el("div", null, "track");
    row.append(el("p", `${name}: ${list.length ? count(list) : "no calls"}`), track);
    track.append(...list.map((c) => {
      const dot = el("i", null, c.ok ? "dot" : "dot bad");
      dot.style.left = `${(100 * c.at) / end}%`;
      return dot;
    }));
    return row;
  }), el("span", "start", "time"), el("span", `${Math.round(end / 60)} minutes`, "time end"));
  $("strip").setAttribute("aria-label", `Calls to the judge's model during the run. ${rows.map(([name, list]) => `${name}: ${list.length ? count(list) : "no calls"}`).join(". ")}.`);
}

function showRecord(v) {
  const run = RUNS[state.run], two = v.leans.length === 2, body = $("record-body");
  $("record-title").textContent = `Who signed this? ${v.name}`;
  $("record-sub").textContent = two ? "Two small models were asked, on purpose." : byJudge(v) ? "The judge did." : "Not the judge. A stand-in did.";
  body.replaceChildren();
  for (const c of v.calls) {
    const list = el("dl"), line = (k, value, cls) => list.append(el("dt", k), el("dd", value, cls));
    if (two) line("Signature", `${c.signature} of 2: ${LEAN[v.leans[c.signature - 1]].toLowerCase()}`);
    if (c.judge_requested && c.judge_requested !== c.requested_model) line("Wanted", c.judge_requested);
    line("Asked", c.requested_model);
    if (c.status === "ok") line("Answered", c.response_model);
    else line("Answered", "nobody (error)", "nobody");
    const when = new Date(c.timestamp).toLocaleTimeString("en-GB", { timeZone: "Asia/Kolkata" });
    line("When", `${day(run)}, ${when} IST, took ${(c.duration_ms / 1000).toFixed(1)} s`);
    if (c.input_tokens != null && c.output_tokens != null) line("Tokens", `read ${c.input_tokens.toLocaleString("en-GB")}, wrote ${c.output_tokens.toLocaleString("en-GB")}`);
    body.append(list);
  }
  body.append(el("p", `Sentry trace ${v.trace_id}. Copied on 24 December 2026.`, "trace"));
  $("record").showModal();
  $("record-title").focus();
}

$("record").addEventListener("click", (e) => { if (e.target === $("record")) $("record").close(); });
$("reveal").onclick = () => {
  state.shown = true;
  draw();
  $("status").textContent = [$("ask"), $("score"), $("note")].filter((e) => !e.hidden).map((e) => e.textContent).join(" ");
  $("ask").focus({ preventScroll: true });
  $("days").scrollIntoView({ block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
};
draw();

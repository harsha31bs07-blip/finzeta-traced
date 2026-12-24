"use strict";
// Plays one recorded run from run.js, a copy of its trace in Sentry. Uses $, el, JUDGE, RUNS, LEAN and why of page.js.
(() => {
  const RUN = window.RUN, spans = RUN.spans, list = $("watch-list"), end = (s) => s.at + s.seconds;
  const stamp = (t) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
  const long = (s) => (s < 1 ? "under a second" : s < 60 ? `${s.toFixed(1)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`);
  const failure = (s) => `${why(s.code)}, ${s.seconds < 1 ? "at once" : `after ${long(s.seconds)}`}`;
  const borrowed = (s) => s.kind === "call" && s.agent !== "Judge" && JUDGE.includes(s.requested);
  const signed = spans.filter((s) => s.kind === "call" && s.agent === "Judge" && s.ok).at(-1);
  const taken = spans.filter((s) => borrowed(s) && s.ok).length;
  const verdict = RUNS.find((r) => r.day === RUN.day).verdicts.find((v) => v.company === RUN.company);

  const result = (s) => {
    if (s.kind === "agent") return long(s.seconds);
    if (s.kind === "tool") return "done";
    if (!s.ok) return `nobody answered: ${failure(s)}`;
    return `answered in ${long(s.seconds)}${s.answered === s.requested ? "" : ` as ${s.answered}, Google's other name for it`}, ${(s.read + s.wrote).toLocaleString("en-GB")} tokens`;
  };
  const rows = spans.map((s) => {
    const row = el("li", null, `${s.kind} later`), line = el("p"), out = el("p", null, "out"), track = el("div", null, "wait"), bar = el("i");
    line.append(el("span", stamp(s.at), "at"), el("span", s.kind === "agent" ? s.agent : s.kind === "tool" ? `tool: ${s.tool}` : `calls ${s.requested}`));
    if (borrowed(s)) line.append(el("span", "the judge's model", "judge"));
    if (s === signed) line.append(el("span", JUDGE.includes(s.answered) ? "the judge signs" : "a stand-in signs", JUDGE.includes(s.answered) ? "judge" : "standin"));
    bar.style.left = `${(100 * s.at) / RUN.seconds}%`;
    track.append(bar);
    row.append(line, out, track);
    list.append(row);
    return { s, row, out, bar };
  });

  // What the line above the list says, and from when.
  const cues = [];
  let answers = 0, rounds = 0;
  for (const s of spans) {
    const say = (at, text) => cues.push({ at, text });
    if (borrowed(s)) {
      const who = s.agent.endsWith("(investigation)") ? "The skeptic" : "Arguing, the skeptic";
      say(end(s), s.ok ? `${who} got an answer from the judge's model. Number ${++answers}.` : `${who} called the judge's model again: ${failure(s)}.`);
    }
    if (s.kind !== "agent") continue;
    if (s.agent === "Research agent") say(0, "The research agent reads the evidence.");
    if (s.agent === "Forensic skeptic (investigation)") say(s.at, "Now the skeptic investigates, and calls the judge's model.");
    if (s.agent === "Fundamentals analyst") say(s.at, ++rounds === 1 ? "Now the analyst, the skeptic and the strategist argue." : "They argue a second round. Small models answer.");
    if (s.agent === "Judge") say(s.at, "Now the judge. Earlier calls to its own model had failed, so the app skips it and calls a small one.");
  }
  cues.sort((a, b) => a.at - b.at);
  const last = `Signed by ${JUDGE.includes(signed.answered) ? "the judge" : "a stand-in"}, ${signed.answered}: ${LEAN[verdict.leans.at(-1)].toLowerCase()}. The judge's model gave ${taken} answers for ${RUN.name}, and none to the judge.`;

  // Every start and end is a step. Long gaps are cut short and quick ones stretched, so that each step can be seen, most of all the judge's.
  const judge = spans.find((s) => s.agent === "Judge").at;
  const steps = [...new Set([0, RUN.seconds, ...spans.flatMap((s) => [s.at, end(s)])])].filter((t) => t <= RUN.seconds).sort((a, b) => a - b);
  const shown = [0];
  for (let i = 1; i < steps.length; i++) {
    const least = steps[i] > judge && steps[i] <= end(signed) ? 1800 : 270;
    shown.push(shown[i - 1] + Math.min(2200, Math.max(least, (steps[i] - steps[i - 1]) * 70)));
  }
  const real = (ms) => {
    const i = shown.findIndex((x) => x > ms);
    return i < 0 ? RUN.seconds : steps[i - 1] + ((ms - shown[i - 1]) / (shown[i] - shown[i - 1])) * (steps[i] - steps[i - 1]);
  };

  // The list follows the newest row until the reader scrolls back, and again once that row is back in view.
  let follow = true, aim = null, kept = 0, newest = rows[0].row;
  const bottom = () => newest.offsetTop + newest.offsetHeight;
  function toNewest() {
    const to = bottom() - list.clientHeight + 12;
    if (!follow || to === aim) return; // set only when it changes: a write on every frame would hold the list against a finger
    aim = to;
    list.scrollTop = to;
    kept = list.scrollTop;
  }
  list.addEventListener("scroll", () => {
    if (list.scrollTop < kept - 2) follow = false;
    else if (!follow && bottom() <= list.scrollTop + list.clientHeight + 4) { follow = true; aim = null; }
  });
  let width = innerWidth, inView = false;
  addEventListener("resize", () => {
    kept = 0; // a new size can move the list by itself
    aim = null;
    if (innerWidth === width) return; // only the browser's own bar came or went
    width = innerWidth;
    const back = inView;
    requestAnimationFrame(() => { toNewest(); if (back) $("player").scrollIntoView({ block: "nearest" }); });
  });
  new IntersectionObserver((seen) => { inView = seen.at(-1).isIntersecting; }).observe($("player"));

  function draw(t) {
    for (const { s, row, out, bar } of rows) {
      const begun = t >= s.at || s === spans[0], over = t >= end(s) || t >= RUN.seconds;
      row.classList.toggle("later", !begun);
      row.classList.toggle("bad", over && !s.ok);
      row.classList.toggle("running", begun && !over);
      bar.style.width = `${(100 * Math.max(0, Math.min(t, end(s)) - s.at)) / RUN.seconds}%`;
      const text = over ? result(s) : "running";
      if (out.textContent !== text) out.textContent = text;
      if (begun) newest = row;
    }
    $("watch-clock").textContent = `${stamp(t)} of ${stamp(RUN.seconds)}`;
    const text = t >= RUN.seconds ? last : cues.filter((c) => c.at <= t).at(-1).text;
    if ($("watch-say").textContent !== text) $("watch-say").textContent = text;
    toNewest();
  }

  let at = 0, before = 0, frame = 0;
  const label = (text) => { $("watch-play").textContent = text; };
  function tick(now) {
    at += Math.min(100, Math.max(0, now - before)); // the first frame can carry a time from before the click, and a hidden tab gets no frames
    before = now;
    draw(real(at));
    if (at < shown.at(-1)) frame = requestAnimationFrame(tick);
    else { frame = 0; at = 0; label("Watch it again"); $("status").textContent = last; }
  }
  function start() {
    if (frame) return;
    list.hidden = false;
    $("player").classList.add("on");
    follow = true;
    aim = null;
    if (at === 0) { kept = 0; draw(0); }
    before = performance.now();
    frame = requestAnimationFrame(tick);
    label("Pause");
    $("player").scrollIntoView({ block: "nearest" });
  }
  $("watch-play").onkeydown = (e) => { if (e.repeat) e.preventDefault(); };
  $("watch-play").onclick = (e) => {
    if (e.detail > 1) return; // the second half of a double-click
    if (!frame) return start();
    cancelAnimationFrame(frame);
    frame = 0;
    label("Go on");
  };

  $("watch-note").textContent = `A recording of my agents at work on one company, ${RUN.name}, on ${day(RUN)}: ${Math.round(RUN.seconds / 60)} minutes in about ${Math.round(shown.at(-1) / 5000) * 5} seconds, with the long waits cut short.`;
  $("watch-source").textContent = `Drawn from Sentry trace ${RUN.trace_id}: every agent, model call and tool call with its real times, ${spans.length} of the trace's ${RUN.all_spans} spans. The rest are mostly waits for the rate limit and network calls.`;
  $("watch-clock").textContent = `${stamp(0)} of ${stamp(RUN.seconds)}`;
  $("watch").hidden = $("watch-link").hidden = false; // both stay hidden where this script cannot run

  // Who comes for the replay gets it: by the link at the top, or by an address that ends in #watch.
  $("watch-link").firstElementChild.addEventListener("click", (e) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return; // opens elsewhere
    setTimeout(start, 100); // Firefox keeps the place for "Back" a moment after the jump
  });
  if (location.hash === "#watch") addEventListener("load", () => setTimeout(() => { // Safari goes to the address once more after "load"
    $("watch").scrollIntoView();
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches) start();
  }, 50));
})();

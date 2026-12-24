"use strict";
// Plays one recorded run from run.js, a copy of its trace in Sentry. Uses $, el and JUDGE of page.js.
(() => {
  const RUN = window.RUN, spans = RUN.spans, end = (s) => s.at + s.seconds;
  const stamp = (t) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
  const long = (s) => (s < 1 ? "under a second" : s < 60 ? `${s.toFixed(1)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`);
  const after = (s) => (s.seconds < 1 ? "at once" : `after ${long(s.seconds)}`);
  const borrowed = (s) => s.kind === "call" && s.agent !== "Judge" && JUDGE.includes(s.requested);
  const who = (s) => (s.agent.startsWith("Forensic skeptic") ? "The skeptic" : s.agent);
  const signed = spans.findLast((s) => s.kind === "call" && s.agent === "Judge" && s.ok);
  const taken = spans.filter((s) => borrowed(s) && s.ok);

  const result = (s) => {
    if (s.kind === "agent") return long(s.seconds);
    if (s.kind === "tool") return "done";
    return s.ok ? `${s.answered} answered in ${long(s.seconds)}, ${(s.read + s.wrote).toLocaleString("en-GB")} tokens` : `nobody answered, failed ${after(s)}`;
  };
  const rows = spans.map((s) => {
    const row = el("li", null, s.kind), line = el("p"), out = el("p", null, "out"), track = el("div", null, "wait"), bar = el("i");
    line.append(el("span", stamp(s.at), "at"), el("span", s.kind === "agent" ? s.agent : s.kind === "tool" ? `tool: ${s.tool}` : `calls ${s.requested}`));
    if (borrowed(s)) line.append(el("span", "the judge's model", "judge"));
    if (s === signed) line.append(el("span", JUDGE.includes(s.answered) ? "the judge signs" : "a stand-in signs", JUDGE.includes(s.answered) ? "judge" : "standin"));
    bar.style.left = `${(100 * s.at) / RUN.seconds}%`;
    track.append(bar);
    row.append(line, out, track);
    $("watch-list").append(row);
    return { s, row, out, bar };
  });

  // What the line above the list says, and from when.
  const cues = [{ at: 0, text: "The research agent reads the filings." }];
  let answers = 0;
  for (const s of spans) {
    if (borrowed(s)) cues.push({ at: end(s), text: s.ok ? `${who(s)} got an answer from the judge's model. Number ${++answers}.` : `${who(s)} called the judge's model again. It failed ${after(s)}.` });
    if (s.kind === "agent" && s.agent === "Judge") {
      const tried = spans.some((c) => c.kind === "call" && c.agent === "Judge" && JUDGE.includes(c.requested));
      cues.push({ at: s.at, text: tried ? "Now the judge." : "Now the judge. Earlier calls to its own model had failed, so the app skips it and calls a small one." });
    }
  }
  cues.sort((a, b) => a.at - b.at);
  const last = `Signed after ${long(RUN.seconds)} by ${signed.answered}. The judge's model gave ${taken.length} answers in this run, and none to the judge.`;

  // Every start and end is a step. Long gaps are cut short and quick ones stretched, so that each step can be seen.
  const steps = [...new Set([0, RUN.seconds, ...spans.flatMap((s) => [s.at, end(s)])])].filter((t) => t <= RUN.seconds).sort((a, b) => a - b);
  const shown = [0];
  for (let i = 1; i < steps.length; i++) shown.push(shown[i - 1] + Math.min(2200, Math.max(230, (steps[i] - steps[i - 1]) * 70)));
  const real = (ms) => {
    const i = shown.findIndex((x) => x > ms);
    return i < 0 ? RUN.seconds : steps[i - 1] + ((ms - shown[i - 1]) / (shown[i] - shown[i - 1])) * (steps[i] - steps[i - 1]);
  };

  function draw(t, following) {
    let newest;
    for (const { s, row, out, bar } of rows) {
      const begun = t >= s.at, over = t >= end(s) || t >= RUN.seconds;
      row.classList.toggle("later", !begun);
      row.classList.toggle("bad", over && !s.ok);
      row.classList.toggle("running", begun && !over);
      bar.style.width = `${(100 * Math.max(0, Math.min(t, end(s)) - s.at)) / RUN.seconds}%`;
      const text = over ? result(s) : "running";
      if (out.textContent !== text) out.textContent = text;
      if (begun) newest = row;
    }
    $("watch-clock").textContent = `${stamp(t)} of ${stamp(RUN.seconds)}`;
    const text = t >= RUN.seconds ? last : cues.findLast((c) => c.at <= t).text;
    if ($("watch-say").textContent !== text) $("watch-say").textContent = text;
    if (following && newest) $("watch-list").scrollTop = newest.offsetTop + newest.offsetHeight - $("watch-list").clientHeight + 12;
  }

  let at = 0, before = 0, frame = 0;
  const label = (text) => { $("watch-play").textContent = text; };
  function tick(now) {
    at += Math.max(0, now - before); // the first frame can carry a time from before the click
    before = now;
    draw(real(at), true);
    if (at < shown.at(-1)) frame = requestAnimationFrame(tick);
    else { frame = 0; at = 0; label("Watch it again"); $("status").textContent = last; }
  }
  $("watch-play").onclick = () => {
    if (frame) { cancelAnimationFrame(frame); frame = 0; return label("Go on"); }
    before = performance.now();
    frame = requestAnimationFrame(tick);
    return label("Pause");
  };
  $("watch-note").textContent = `${RUN.name}, ${new Date(`${RUN.day}T00:00:00Z`).toLocaleDateString("en-GB", { timeZone: "UTC", day: "numeric", month: "long" })}, replayed from Sentry trace ${RUN.trace_id}: ${Math.round(RUN.seconds / 60)} minutes in about ${Math.round(shown.at(-1) / 5000) * 5} seconds. You see every agent, model call and tool call, ${spans.length} of the trace's ${RUN.all_spans} spans. The rest are mostly waits and network calls.`;
  draw(RUN.seconds, false);
})();

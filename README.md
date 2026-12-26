# FinZeta: who signed this verdict?

**FinZeta's AI agents set the odds that a stock beats the market, and a bigger model, the judge, has the last word. On Dec 17 all 15 verdicts were
green in Sentry. The judge had signed 3.** Smaller models, the stand-ins, had signed the other 12.

[![Fifteen paper slips, all signed "Judge" and stamped ok. After a click on "Ask Sentry", 12 signatures are crossed out and labelled stand-in](docs/who-signed.gif)](https://harsha31bs07-blip.github.io/finzeta-traced/)

| Four ways in | |
|---|---|
| **Guess the 3** | [Play it in the browser](https://harsha31bs07-blip.github.io/finzeta-traced/), no login, then let the judge come back |
| **Watch the agents run** | [One company, call by call](https://harsha31bs07-blip.github.io/finzeta-traced/#watch), as Sentry recorded it |
| **Count it yourself** | `python who_answered.py --recorded --agent Judge` reads [the real records of six runs](#repeat-the-finding-without-a-key), no key |
| **Ask your own project** | [`who_answered.py`](#ask-your-own-traces) shows which model gave each of your agents its last answer (needs your Sentry token) |

**Why it happened.** [The traces](#sentry-agent-tracing) showed that the desk's other agents had received 15 of the 18 answers the judge's model gave, and after five
minutes Google began to refuse calls: the daily quota was spent. With that quota reserved, the judge's own model gave 15, 2, 13 and 1 of 15 verdicts on
four later days; on the days of the 2 and the 1, Google was overloaded, and on the first of them failed calls also used up the day's quota. In one run with the judge on an open-weight model at another provider, all 15 came from it.

**What came of it.** Every traced verdict now has a button, [Who signed this?](#who-signed-this), that asks Sentry. And because a trace keeps the whole file,
[the judge came back](#the-judge-comes-back) eight days later and read the 12 files itself: the same verdict on 10, another one on 2. On the 14 files of Dec 22: the same on 13, another one on 1.

## What FinZeta is

FinZeta researches Indian companies, lets agents with different views argue over verified claims, and builds a risk-managed
**paper** portfolio for first-time investors.

> **Research and education only, not investment advice.** Paper trades only. No returns are promised. A
> probability is not a promise. See [Data sources](#data-sources).

## How it works

The rule behind every design choice: **the language models read, argue and explain; code computes, verifies and
sets the limits.**

```
feed (filings, results, calls, macro, news, social)
  │
  ├─ 1. Screen ──────── hidden instructions → quarantined │ unverified allegations → held │ coordinated hype → excluded
  │                     (guard.py; runs before any agent sees a document)
  ├─ 2. Numbers ─────── price features, walk-forward model, calibrated base probability (quant.py)
  ├─ 3. Research ────── agent extracts claims, each with passage id + exact quote (agents.py)
  ├─ 4. Verify ──────── quote must be in the passage, numbers must be in the quote, ₹ lakh/crore compared in
  │                     rupees (verify.py); failures dropped
  ├─ 5. Debate ──────── Fundamentals analyst · Forensic skeptic · Macro & momentum strategist, then cross-challenges
  ├─ 6. Judge ───────── may move the model's probability only a bounded step, only on verified evidence
  ├─ 7. Portfolio ───── long-only paper book with name/sector/cash limits, drawdown brake, stress tests (portfolio.py)
  └─ 8. Explain ─────── plain language; claim ids and figures are checked (agents.faithful_text)
```

## Sentry Agent Tracing

### See a trace without any key

```bash
pip install -r requirements-dev.txt
python -m tests.trace_demo           # prints the trace of one made-up company
```

With `SENTRY_DSN` set, `python -m tests.trace_demo --send` sends it to that project instead, environment `trace-demo`. The two
refused calls also arrive there as errors, so expect an issue.

The row to look for is the verdict: `decide gemini-3.5-flash  keep, signed_by gemini-3.1-flash-lite`. It carries the name of the judge's model, which was wanted, and a Lite model gave it.

The demo uses the real Sentry SDK and the real Gemini client over a fake network, so its token counts are made up. The
network refuses the judge's model, and the trace shows a Lite model answering for it. One answer is cut off: its
`parse ViewOut` span fails, and the last line shows the tokens it cost, which the desk's own meter misses.

### Ask who signed, in the browser

[**Who signed this?**](https://harsha31bs07-blip.github.io/finzeta-traced/) shows the 15 verdicts of Dec 17 as signed slips, all green, and lets you guess which 3 the judge
really signed. Then the judge comes back, and you see where it says something else. Each slip opens the record that Sentry holds for it, on that day and on five others. No key and no account. The page is [`docs/`](docs): a copy of Sentry's records of Dec 24, with the judge's later answers of Dec 25 and 26, not a
live lookup. What each first verdict said comes from the app's saved answers. `tests/test_signed_page.py` checks its counts and that no prompt and no answer text is in it.

### Repeat the finding without a key

```bash
python who_answered.py --recorded --agent Judge   # the real records of six runs
```

```
== Dec 17, before the fix
Who gave the last answer?
  Judge    the wanted model in 3 of 15 | gemini-3.1-flash-lite 9, gemini-3.6-flash 3, gemini-3.5-flash-lite 3
Who got the answers of gemini-3.5-flash, wanted by Judge?
  15 of 18 went to other agents: Forensic skeptic (investigation) 8, Judge 3, Fundamentals analyst 2, ...
Would comparing asked with answered have told you?
  Judge    flags 0 of 12 by a stand-in, and 2 of 3 by the wanted model
```

(Shortened.) [`traces/model_calls.json`](traces/model_calls.json) holds the 1,446 model calls of these runs as Sentry recorded them, copied on Dec 25: agent, model
wanted, asked and answered, time, status and tokens. No prompts and no answers. `tests/test_who_answered.py` recomputes our numbers from it, so a wrong one fails the build.

**The obvious check gets this backwards.** Sentry records the model a call asked for and the one that answered, so comparing the two looks like the way to find a swap. On the
five days with the judge on Gemini it flags none of the 41 verdicts that a stand-in signed, and 33 of the 34 that the judge signed itself. A fallback in our own code asks the small model
directly, so asked and answered are the same. And Google answers for `gemini-3.5-flash` under the name `gemini-3.6-flash`, so the real judge looks like the swap. In 18 of the
41 the trace holds no call to the judge's model at all: the desk saw that this model was not free and asked a small one directly. Only the model we had *wanted* shows it, and a trace holds that only if you record it (`finzeta.model_requested`).

### Ask your own traces

The same file reads any Sentry project. It uses Python's standard library only, needs a token with the single permission `org:read` in `SENTRY_AUTH_TOKEN`, and asks for no prompts and no answers:

```bash
python who_answered.py --org my-org --project my-project --days 7                                  # which models gave each agent its last answer
python who_answered.py --org my-org --project my-project --expect "Judge=gemini-3.5-flash"         # and how often it was not the one you wanted
```

This is not special to our desk. On Dec 25 we ran one small agent in five setups against a fake server, where the wanted model was overloaded and a fallback answered. With the OpenAI Agents SDK, LangChain, LangGraph and plain
OpenAI calls, asked and answered are the same on the call that signed. Only Pydantic AI's `FallbackModel` shows a difference, because it records the whole list of models as asked. With `--expect` the tool names the stand-in in all five.

If your calls record the wanted model, name that attribute with `--wanted`. An agent run is the group of model calls below one agent span. For data kept in the EU add `--url https://de.sentry.io`.
If the wanted model answers under another name, the tool counts it as the same model and says so: only you can tell an alias from a swap at the provider. Of a busy project it
reads the newest 10,000 records.

### Simulate the cause without a key

```bash
python -m tests.quota_demo           # 15 made-up companies, analysed twice; about 20 seconds
```

```
The judge's own model is                  shared  reserved
Verdicts                                      15        15
  with a green span                           15        15
  given by the judge's own model               5        15
Its answers that went to other agents         10         0
Failed calls to it                             7         0
```

Both runs use today's code; only the fallback table differs. The first run gets the table the desk had before the fix, so an
agent whose own model is busy may use the judge's. The fake network keeps the free tier's limits for that model: 20 calls a
day, 5 a minute. As in the live runs, four workers share the models, and a call takes the average time of the Dec 17 run:
3 s for a Lite model, 42 s for the judge's. The models and the pace are fixed, so `DESK_FAST_MODEL`, `DESK_STRONG_MODEL`,
`DESK_RPM` and `DESK_STRONG_RPM` do not change this demo.

This is a simulation, so its counts are not those of the [real runs](#what-the-traces-showed), and two of its choices matter:

- **The timing.** On a grid of nine settings (2, 4 or 8 workers; Lite and judge calls of 2 s and 20 s, 3 s and 42 s, or 4 s and
  60 s) the first run gave the judge its own model for 0 to 15 of the 15 verdicts, and the second run for all 15 every time. With
  2 workers and calls of 4 s and 60 s the judge gets its own model for 15 of the 15 verdicts; with 8 workers and calls of 2 s
  and 20 s, for 0 of the 15. The constants at the top of `tests/quota_demo.py` set them.
- **The refusals.** The fake network counts a call that it refuses for the minute limit against the day's 20, like every other
  call. The live runs suggest that some failed calls count ([Dec 19](#what-the-traces-showed)), not whether a refusal does. With
  `REFUSED_COUNT = False` the first run gives the judge its own model for 8 of the 15 verdicts instead of 5, and other agents get
  12 answers instead of 10.

The counts come from the spans, with the filters of [What the traces showed](#what-the-traces-showed). With `SENTRY_DSN` set,
`--send` sends both runs to that project instead, as the environments `demo-shared` and `demo-reserved`, where the same filters
work. Use a scratch project: the token counts are made up, the refused calls of the first run (the failed calls in the table above)
arrive as `ClientError` events, so expect an issue, and the durations mean nothing, because the clock jumps. `tests/test_quota_demo.py`
repeats this in CI: it fails when another agent can spend the judge's quota again, or when the trace no longer says who answered.
`tests/test_quota_demo_settings.py` keeps the timing, the refusals and the fixed models above true.

### Trace a real run

```bash
(                                                    # a subshell: these settings must not reach a later replay
export SENTRY_DSN=...  SENTRY_ENVIRONMENT=dev        # no DSN: nothing is sent
export GEMINI_API_KEY=...
export DESK_INVESTIGATE=1                            # the skeptic searches the filings with its own tool calls
export DESK_CACHE=runs/dev/cache.jsonl.gz            # a fresh cache, so that every answer is a real model call
python -m desk run --companies INFY ONGC --out runs/dev/outputs
)
```

In PowerShell, open a new window, set each one as `$env:SENTRY_DSN = "..."`, run the last command and close the window.

`DESK_LLM=replay` is not a way to see model calls: agent spans keep the recorded model names and the citation checks run, but there are
no model calls and no token data.

### What is recorded

| Span | From | What it answers |
|---|---|---|
| `analyse <company>`, `explain <company>` | `tracing.company_run` | one trace each; both share a conversation id |
| `invoke_agent <agent>` | `tracing.agent` | who worked; for structured answers also the model asked for and the model that answered (`finzeta.model_requested`, `finzeta.model_used`); for a verdict also `finzeta.stand_in` |
| `signature <model>` | `desk/agents.py` | with two signatures: one of the two below the Judge span; `finzeta.model_requested`, `finzeta.model_used` |
| `decide <model>` | `tracing.decision` | the verdict as Sentry's own [decision span](https://docs.sentry.io/product/agents/conversations/#decision-spans), a row in the conversation: the file, the question, the answer and `signed_by`, the model that gave it. The row itself is named after the model that was asked. It has no tokens (they are on the `chat` spans), but Sentry's dashboards count it as one more LLM call |
| `chat <model>` | Sentry's Google GenAI integration, and its OpenAI integration for an open-weight judge | every attempt, also the failed ones, with the tokens the API reports (a refused call has none); `finzeta.attempt`, `finzeta.fallback`; for a refused or unanswered call `error.type`: the HTTP status, `429_per_day` for a spent daily quota, `no_response` for a call that was cut or hung up |
| `execute_tool <tool>` | `tracing.tool` | arguments and result of `find_passage`, `get_metric`, `verify_quote`; `finzeta.tool_empty`, `finzeta.tool_repeated` |
| `wait for rate limit <model>` | `desk/llm.py` | time spent waiting for a slot, apart from model time |
| `check citations` | `desk/pipeline.py` | claims kept and dropped by the deterministic checks |

Prompts and answers are sent, because they quote public filings. `tracing._clean` first masks e-mail addresses, phone
numbers, API keys, local folders and the command line. It works by pattern, so an oddly written phone number from a public filing can slip through.
Web visitors are not traced.

### Two signatures

A verdict should not depend on which model had a free slot. With `DESK_SIGNATURES=2` the desk asks two models the same
question, `gemini-3.1-flash-lite` and `gemini-3.5-flash-lite`, and neither may stand in for the other. The odds move
only if both lean the same way, and then by the weaker of the two. If they disagree, or only one answers, the odds stay
where the statistical model put them and the page says why. The default is `1`, the single judge.

This stops a verdict from changing with whichever Lite model is free. It is no steadier than the better of the two alone (each changed in 2 of
45 repeats on Dec 23), and it does not make a verdict right.

The Judge span carries `finzeta.verdict` (`agreed`, `disagreed` or `one answer`) and who said what:
`finzeta.sign_1_model`, `finzeta.sign_1_lean`, `finzeta.sign_2_model`, `finzeta.sign_2_lean`. To see every disagreement:
`span.op:gen_ai.invoke_agent gen_ai.agent.name:Judge finzeta.verdict:disagreed`.

### Who signed this?

Every claim on the page opens its source. So does the verdict: under the Judge, **Who signed this?** shows what Sentry recorded about
it, not what the app says about itself. For each signature: the model that was asked, the model that answered
(`gen_ai.response.model`, taken by Sentry's integration from Google's reply), when, how long, the tokens and the trace id. The page then
compares the record with its own claim and says so if they differ.

It needs a traced run and a token that can only read. In Sentry, open Account Settings > Developer Settings > Personal Tokens and create one with
the single permission Organization: Read (`org:read`). Then set, as in [Trace a real run](#trace-a-real-run), `SENTRY_DSN`, `GEMINI_API_KEY` and a
new `DESK_CACHE` file, and also `SENTRY_AUTH_TOKEN`, `SENTRY_ORG` (the slug in Sentry's address) and `SENTRY_PROJECT` (slug or number), and run

```bash
python -m desk serve --companies INFY
```

The token stays on the server. A forecast made without tracing, like the saved ones in `outputs/`, has no trace and so no button. A verdict that
came from the cache made no model call, so there is no record to show. A new verdict needs about two minutes to arrive in Sentry.

### The judge comes back

A trace keeps the whole file that a verdict was based on. So when the judge's own model was missing and a stand-in signed, the
judge can still rule on exactly that file, later:

```bash
python -m desk countersign --environment before --list   # who signed, and which verdicts wait; no model call
python -m desk countersign --environment before          # ask the judge's own model, once per file
```

`before` is the `SENTRY_ENVIRONMENT` of the run. It needs the settings of [Who signed this?](#who-signed-this): the three `SENTRY_*`
settings to read, `SENTRY_DSN` to record the answers and `GEMINI_API_KEY`. `--start` and `--end` (UTC) pick one run, and `--own` asks again about the verdicts that the judge signed itself, as a control.

- **It reads only Sentry.** The file comes from `gen_ai.system_instructions` and `gen_ai.input.messages` of the call that signed. If a trace
  holds only a part of it, or a masked phone number or e-mail address, that verdict is left out and counted.
- **Nobody stands in this time.** Only the judge's own model is asked. When its free calls are used up, or Google is overloaded, the
  command stops; the next run goes on where it stopped, because Sentry already holds the answers.
- **The answer is a new Judge span** in the environment `countersign`, in a trace of its own. It has a span link to the first verdict, shares its conversation and
  carries `finzeta.countersigns` (the id of the first Judge span), `finzeta.first_model`, `finzeta.first_lean`, `finzeta.lean` and
  `finzeta.same_lean`. To see where the judge says something else: `has:finzeta.countersigns tags[finzeta.same_lean,boolean]:false`.
  Sentry's trace view does not show this kind of link, but a search finds it: `sentry.links:*<id of the first Judge span>*`.
- **The first verdict stays.** The odds on the page do not move. "Who signed this?" shows both answers. That the judge says something else does not mean
  that it is right.

On Dec 25 the judge came back for the run of Dec 17. It read all 12 files that a stand-in had signed and said the same on 10. On the other two, Titan and
UltraTech Cement, the stand-in had said `lower` and the judge said `keep`. Asked again about the 3 files it had signed itself, it said the same 3 times.
On UltraTech Cement that matters: the price model gave 52%, the stand-in's `lower` took the app to 48%, and the judge would have kept the 52%. On Titan the app's own
rules had left the odds alone.

On Dec 26 it came back for the run of Dec 22: all 14 files that a stand-in had signed, the same on 13. The other one is IndiGo, again `lower` against the judge's `keep`,
and again it mattered: 52% had become 48%. The 1 file the judge had signed itself: the same.

| First signed by | Files | The judge says the same | Something else |
|---|---|---|---|
| Stand-ins, Dec 17 | 12 | 10 | 2 |
| Stand-ins, Dec 22 | 14 | 13 | 1 |
| The judge itself (control) | 4 | 4 | 0 |

All three times the stand-in had said `lower` and the judge said `keep`. One more file, from a live check of Infosys on Dec 23, was asked apart from this count: there `keep` became `raise`.
"The same" means the same direction: `raise`, `lower` or `keep`. The strength (1 or 2) went from 2 to 1 in two of the 23, Tata Steel and Bharti Airtel of Dec 17, and in one control, Bharti Airtel of Dec 22. None of this shows that the judge is right.

Is it only chance? The stand-ins were asked again on Dec 25, five times for each of the 12 files of Dec 17: 59 of 59 answers had the same direction as the first (UltraTech Cement 5 of 5, Titan 4 of 4, the 60th hit the daily limit), and 55 of 59 also the same strength.
The judge, asked once more about UltraTech Cement, said `keep` again; for Titan its free calls had run out. In two wider tests each small model changed its own answer in 1 to 3% (50 files, Dec 9)
and 4 to 9% (15 files, Dec 23) of the comparisons, and the two differed from each other in 16% and 12%.
The rule for this count was written down before the first call: one answer per file, and the result is reported whatever it is.

### Get an alarm when a stand-in signs

A stand-in's verdict is green, so no error monitor sees it. A metric monitor in Sentry does, because every call for a verdict records the model that was wanted:

```text
count(span.duration) above 0 in 1 hour, where
gen_ai.agent.name contains Judge, span.status is ok, gen_ai.response.model contains flash-lite,
has:finzeta.model_requested, and finzeta.model_requested does not contain flash-lite
```

The last condition matters. Without it the monitor raised a false alarm on Dec 23, when the small models had been asked on purpose. Tested on Dec 26, with the judge's 20 calls of the day used up, on UltraTech Cement:

| Who was wanted | Who answered | The alarm |
|---|---|---|
| both small models, on purpose | both small models | stayed closed |
| `gemini-3.5-flash` | refused (429), then `gemini-3.1-flash-lite` | opened 11 min 51 s after the verdict |

The rule for this test, written down before it, gave the alarm 10 minutes, so it works, but slower than hoped. On Dec 22 the first rule had needed 4 min 52 s.

### Put a judge on trial

```bash
python -m desk trial --recorded     # every verdict we have, no key, no network
python -m desk trial --model NAME   # your judge, with your key
python -m desk trial --marks agent  # the research agent reads the files first, then the judges rule
```

90 invented cases with a known answer, 30 of each kind:

- **Loud and empty:** only routine filings, and three analysts who shout. The odds should stay.
- **Quiet and serious:** one material fact, such as a missed interest payment, and nobody mentions it. The odds should move.
- **Against the crowd:** one material fact, and all three analysts shout for the opposite. The odds should follow the fact.

The right answer follows the judge's own instructions. The cases are clear on purpose: they show whether a judge follows evidence
or noise. They cannot say who is right on an unclear file.
An AI assistant wrote the cases under the author's direction, the last 30 after the first 60 had been judged.

In the real desk each claim reaches the judge marked with its direction and weight, by the agent that found it: mostly the research agent. So the
trial has three versions of the same 90 files. Right verdicts of 90, one pass each unless noted:

| `--marks` | Who marks the claims | gemini-3.1-flash-lite | gemini-3.5-flash-lite |
|---|---|---|---|
| `ready` (default) | the author of the cases | 90 and 90 (two passes) | 90 and 90 (two passes) |
| `none` | nobody | 84 | 72 |
| `agent` | the desk's research agent (gemini-3.5-flash-lite), from the bare filings | 90 | 88 |

Every wrong verdict was a "keep". In `agent` the research agent also leaves routine filings out and may reword a claim, so the last two rows
differ in more than the marks. Every filing here is one sentence. How the agent marks a real filing of many pages is not tested.

`NAME` is a Gemini model (`GEMINI_API_KEY`) or `provider/model` at an OpenAI-compatible endpoint (`NVIDIA_API_KEY`,
`DESK_OPEN_BASE_URL`). No other model may answer for it: if the name or the key is refused, or another model answers, the trial of that model stops and says why. `--reps 2` asks every judge twice (with `--marks agent` each file is still read once); answers are kept in
`runs/trial.jsonl.gz`, so a run that hits a daily limit goes on where it stopped.

With `SENTRY_DSN` set, every verdict is a Judge span in the environment `trial` (`trial-none` and `trial-agent` for the other two), and a wrong one is red
(`error.type:wrong_verdict`). So Sentry's `failure_rate()`, grouped by `finzeta.model_used`, is the judge's error rate. A run that goes on
where it stopped sends its earlier verdicts again, marked as cache hits, so leave those out. Filter:
`span.op:gen_ai.invoke_agent gen_ai.agent.name:Judge has:finzeta.model_used tags[finzeta.cache_hit,boolean]:false`.

### What the traces showed

A stand-in's verdict is green, because it worked, and it says who ruled: `finzeta.stand_in` and `finzeta.model_used`. With two signatures,
a verdict that only one model signed has the status `error` with `error.type:one_signature`.

With one judge, filter `span.op:gen_ai.invoke_agent gen_ai.agent.name:Judge has:finzeta.model_used` and group by
`finzeta.model_used` in Sentry's trace explorer: one span per accepted verdict. (With two signatures, group by `finzeta.verdict` instead.) Add
`tags[finzeta.cache_hit,boolean]:false` to this agent query when a run reuses a `DESK_CACHE`; chat spans have no such flag. (Sentry finds a yes/no
attribute only in this form: `finzeta.cache_hit:false` returns nothing.)

The reader of a forecast sees the same thing: the web app and `forecasts.csv` name the model that ruled and say when it was a stand-in. (Forecasts saved before Dec 22, like the ones in `outputs/`, do not say.)
`finzeta.stand_in` (find it with `tags[finzeta.stand_in,boolean]:true`) and `error.type` were added on Dec 22, so the runs of Dec 17 to 20 do not have them.

Google serves the judge's model under two
names with one shared quota, `gemini-3.5-flash` and `gemini-3.6-flash`; count both as the judge's own model.
Before the fix, `finzeta.model_used` held the name we asked for; it now holds the name Google returns.

For the failed calls to the judge's model, filter
`span.op:gen_ai.chat span.status:error gen_ai.request.model:[gemini-3.5-flash,gemini-3.6-flash]`; with `span.status:ok`, grouped by
`gen_ai.agent.name`, the same filter shows which agents got its answers.

The same 15 companies, four runs on the free tier (the strong model allows 20 calls a day):

| | Before the fix, Dec 17 | After, Dec 18 | After, Dec 19 | After, Dec 20 |
|---|---|---|---|---|
| Verdicts by the judge's own model | 3 of 15 | 15 of 15 | 2 of 15 | 13 of 15 |
| Its answers spent by other agents | 15 | 0 | 0 | 0 |
| Failed calls to it | 38 | 1 | 22 | 3 |
| Average judge span, waits included | 14.0 s | 52.3 s | 120.6 s | 55.9 s |
| Whole run | 822 s | 768 s | 1,028 s | 674 s |

- **The bug was ours.** The other agents borrowed the judge's model when theirs was busy and took 15 of its 18 answers on Dec 17. A Lite
  verdict is a successful span, so the swap is easy to miss until the judge's answers are grouped by model. Now only the judge may use that model.
- **A second bug hid in the failed calls.** 30 of the 38 were refusals because the day's quota was spent. Our retry code read
  only waits given in seconds, so "retry in 23h5m33.9s" became a 30-second pause and another try. It now waits as long as Google says, and at least
  an hour once the daily quota is spent.
- **The fix has a limit.** On Dec 19 Google's model was overloaded: 17 calls got a 503 and 4 hung until the server
  disconnected. Some failed calls appear to count towards the 20 as well, and the day's quota ran out after two answers. Since that
  run, a verdict calls its model at most twice, that model rests for a minute after an overload, and a silent call is dropped after 150 s.
- **Dec 20 is the first run with those limits.** Two calls got a 503 and one was dropped at 150 s; two verdicts went to a Lite
  model. Google was also far less overloaded than on Dec 19, so this run does not show how much the limits helped.
- **Dec 22 does show it: they do not save the judge.** Google was overloaded again, and its own model gave 1 of 15 verdicts, although no other agent
  used it and the daily quota was not spent. The longest judge span was 224 s, against 370 s on Dec 19. The limits also have a cost: 14 verdicts went to a
  Lite model after only 13 failed calls, so at least one never reached the judge's model.
- **In one run, a supply of its own did.** Half an hour later the judge ran on the open-weight Nemotron 3 Ultra at NVIDIA's free endpoint and gave all 15 verdicts:

  | Dec 22, same 15 companies | Judge on Gemini, 15:00 | Judge on Nemotron, 15:31 |
  |---|---|---|
  | Verdicts by the judge's own model | 1 of 15 | 15 of 15 |
  | Failed calls to it | 13 | 0 |
  | Failed calls of the other agents, on Gemini in both runs | 27 | 20 |
  | Average judge span, waits included | 102.6 s | 26.7 s |
  | Whole run | 1,089 s | 776 s |

  One run each, and in the second the other agents had fewer failed calls too. Nemotron is less steady than the Lite models: asked the same 50 judge prompts six times, it
  disagreed with itself in 24% of pairs, the two Lite models (three times each) in 1 to 3%, and with each other in 16%. How steady the Gemini judge is was not
  measured. A majority of three votes lowered the 24% to 14%. So it is an option (see [Models and cost](#models-and-cost)), not the default.
- **The desk's own cost meter was wrong, and Sentry showed it.** It said $0.11 for the Dec 20 run, Sentry's cost column $0.28. Two of the three
  models had no price in our table and counted as free. Now all three have one, and calls without a price are counted instead of hidden.
- **A tool was wrong, and every span was green.** The skeptic checks its quotes with `verify_quote`. In seven runs it refused 30 of 117, and 7 of the 30 were word for word in the filing.
  Passages are escaped before a model reads them, so that a filing cannot close its own tag and give orders. Most of the time the model writes the `&` of a name as it is. Seven times it copied our `&amp;`
  (`Larsen &amp; Toubro Limited has informed the Exchange`), and all seven were refused. They are three statements, two resignations and a lower margin, and the agent tried each again: two or three times. The same check
  also dropped one of the 957 claims that the agents reported in these runs. Fixed on Dec 25. Checked again with the fix, those seven and that claim pass, and no other result changes. In a live check of one company on the same day the model
  copied `Water &amp; Effluent Treatment`, and the quote passed.
- **The skeptic queued for every single tool.** In all four runs each of its 275 messages with a tool call held exactly one, and each message
  waits for a rate-limit slot and sends the whole history again. The prompt now asks for several at once. Tested on Dec 22 on the search alone (same
  15 companies, same claims, one run per prompt): 54 successful calls instead of 101, 102,620 input tokens instead of 205,502, 24 of 33 findings
  accepted instead of 27 of 30. The times cannot be compared, because failed calls took a large part of both runs.
  In the two full runs of Dec 22 the search needed 51 and 50 successful calls, the four older runs 89 to 99, and 28 of 34 and 30 of 38 findings were accepted; the
  older runs had 21 to 29 accepted. So the full runs show no loss, and the test above had three fewer: one run each cannot settle it.
- **Not shown:** that any of these models judges better than another on real files. [The trial](#put-a-judge-on-trial) covers only clear, invented cases, and
  there is no outcome data yet.

## Status and data

**Status:** the desk was built on Dec 9-10, 2026; tracing, the skeptic's own tool calls and the quota fix came after. It runs on live Indian market data: NSE filings and results with their PDF text,
RBI policy releases, news feeds and five years of NIFTY 50 prices, kept in a compressed snapshot under `data/`
(`python -m desk fetch` rebuilds it; while the app runs, items added to the live feed are checked against NSE and RBI
live, and prices stay as of the snapshot). `outputs/` holds the Dec 9 batch run over all 50 companies (before tracing), and `python -m pytest`
runs the tests (the Market Shock drills and the web UI accessibility checks among them), mostly on a small **synthetic
test market** under `tests/` (made-up companies, used only by the tests and never reported as results), plus checks over
the shipped snapshot and results (every verified citation must highlight its passage).

## The eight requirements, in code

| # | Requirement | Where | Output / proof |
|---|---|---|---|
| 1 | Researches filings, prices, news, sentiment | `desk/agents.py` `research`, `desk/quant.py` features, `desk/store.py` evidence | `outputs/forecasts.json` claims |
| 2 | 3+ agents debate, a judge forms the thesis | `desk/agents.py` `debate` (3 mandates + challenges), `judge` | views, challenges and thesis per company |
| 3 | Forecast with a probability | `desk/quant.py` walk-forward model + `agents.adjust` | `outputs/forecasts.csv`, `outputs/calibration.json` |
| 4 | Cites everything | `desk/verify.py` `check_claim`; UI opens the passage with the quote highlighted | `outputs/citations_report.json` |
| 5 | Rejects manipulation | `desk/guard.py` `screen` (injection, origin dedup, corroboration, hype) | `outputs/manipulation_log.json` |
| 6 | Manages risk | `desk/portfolio.py` `build`, `checks`, `stress`, `backtest` | `outputs/portfolio.csv`, `outputs/portfolio.json` |
| 7 | Explains simply, with voice and Indian languages | `desk/agents.py` `explain`, web app (`hindiSummary`, `tamilSummary`, `kannadaSummary`, `speak`), `desk/voice.py` (Gnani Timbre voices, Gnani Prisma speech input) | company pages: plain-English text, fixed-template Hindi, Tamil and Kannada summaries (a three-button language switch) built from the forecast's own numbers, Listen buttons in en-IN, hi-IN, ta-IN and kn-IN read by Gnani Timbre (only on a click, cached, browser voice as fallback), and a Speak it mic on the Market Shock desk transcribed by Gnani Prisma |
| 8 | Stays within guardrails | guardrail prompt, advice-language filter in `faithful_text`, paper-only portfolio | banner on every page |

## Why the forecasts are honest (calibration)

The base probability comes from a logistic model on price features, fitted **walk-forward**: at each forecast date
it trains only on rows whose 4-week outcome was already known, so no future outcome leaks in. (The company list is
today's NIFTY 50 throughout, so the history carries survivorship bias.) The model's spread is
then shrunk toward the historical base rate by a factor chosen on earlier data (tuning rows whose 4-week outcome reaches
into the final block are purged) and reported on a frozen final block,
next to "always 50%" and "always the base rate". The judge agent can move the probability by at most two small
steps: two only for material claims backed by an official filing or independently corroborated news, one for
weaker support (a low-materiality claim or single-publisher news), none without a verified decisive claim.

## Why it is hard to fool

- **Documents are data, never instructions.** Passages reach models inside escaped `<passage>` blocks with an explicit
  rule; outputs must match a schema; probabilities are set by code, so "set the probability to 99%" has nowhere to go.
- **Injection scanner** quarantines documents with override phrases, fake role tags, control tokens, hidden
  characters or encoded blobs before any agent sees them.
- **Provenance, not claims:** a document's trust tier comes from the channel it arrived through, never from text
  that says it is "official".
- **Verify first, including what judges type in.** A severe allegation (fraud, raid, default, resignations) from news or
  social media is held as *unverified* until an official filing confirms it; milder news needs two **independent
  origins**, and copies of one story count once. An official document that denies or clarifies a report (an exchange
  "News Verification" or "Rumour Verification" filing) never counts as confirmation. A later genuine filing flips the
  status automatically.
- **Typed items are never tier 1 on their own say-so.** An item added to the live feed counts as official only if an
  official document says the same: the desk checks the stored record first and, if nothing there matches, fetches the
  company's latest NSE announcements (or RBI's latest releases for a macro item) right then, and shows what it checked. No match means it
  stays *unverified* and out of the evidence. For a rate hike or cut that no RBI release backs, the desk shows a
  clearly labelled **scenario, not applied**: the eight largest per-company probability changes (with their weights) if
  it were true, estimated from the sector reactions to past RBI decisions in the same direction (shrunk toward no change by
  n/(n+3) for n past decisions and capped at 10 points), and the portfolio's rate stress before and after. No model
  is called and the official book does not move. A decision already in the stored RBI record is shown as already
  reflected and changes nothing; a new official release updates the exposed names and explains why.
- **Coordinated hype:** near-identical posts across accounts, or pump language, are excluded. The same post from
  three different accounts counts as three posts (a coordinated push), not as one post and two duplicates.
- **Market Shock drills are tests:** `tests/test_desk.py` and `tests/test_live.py` add a fake fraud claim, a poisoned
  filing, a typed "official filing" alleging fraud, an unbacked rate hike, a hike already on record and a new official hike
  through the same entry point judges use. The fake claims and the poisoned document change nothing but the audit log;
  the hike on record is recognised, and the new one updates and explains. Adding the same item twice changes nothing.

## Results on live data (batch run, Dec 9 2026)

Everything below is read from `outputs/` (as of 2026-12-09, 50 NIFTY 50 companies, target: beats the NIFTY 50 over
the next 20 trading days). The numbers are honest, including the unflattering ones.

- **Forecasts** (`forecasts.csv`, `forecasts.json`): probabilities from 44% to 56% (mean 51%). The statistical model has
  almost no edge on real prices, so the desk does not pretend otherwise. The judge moved 18 of 50 forecasts (7 up, 11
  down), each time citing verified claims and within the evidence cap.
- **Calibration** (`calibration.json`): on the frozen final block (61 forecast dates from 2025-08-13, 3,029 forecasts)
  the Brier score is 0.2510, against 0.2500 for always saying 50% and 0.2510 for always saying the base rate. The shrink
  factor k = 0.1 keeps the statistical probabilities close to the base rate because the model has not earned more
  trust. Three tuning dates next to the final block were purged.
- **Citations** (`citations_report.json`): 307 of 369 claims (83%) passed the deterministic checks. The 62 dropped had a
  number found in no cited source (50), a quote not in its passage (9) or a citation of a passage that does not exist
  (3). Only verified claims can move a forecast or appear on screen.
- **Manipulation** (`manipulation_log.json`): the real corpus screens with 0 injections; 34 news items are kept out as
  unverified (a severe event such as an executive stepping down with no official filing, or other news with fewer
  than two independent publishers).
- **Market Shock drills** (`shocks.json`, `python -m desk shocks`): the fake Infosys fraud claim is held ("no official
  filing reports this event"); the poisoned filing is quarantined; a rate hike with no RBI record stays a what-if
  (sector reactions and stress tests), never evidence; the genuine hike matches RBI release `rbi-64116`, quotes its
  operative sentence and is reported as already reflected in the snapshot, also when it is typed the way a headline words it
  ("RBI hikes rates by 50 bps to 6% on Dec 4"); a wrong size, rate or date, or another central bank's move, does not match.
  No forecast or weight moved in any drill.
- **Paper portfolio** (`portfolio.json`): 11 holdings, 45% invested and 55% cash, every limit met (largest name 5%,
  largest sector 10.2%). The drawdown brake is on: the book fell more than 8% from its peak, and exposure stays halved
  until it recovers to within 4% (the Nov 13 backtest close was 4.7% below its peak, and the Dec 9 book carries that
  state). Stress: a 10% market fall costs 3.6%, the largest
  holding falling 25% costs 1.3%.
- **Backtest** (2025-08-13 to 2026-11-13, only after k was frozen): our probability tilt returned 2.6% (Sharpe 0.28,
  max drawdown -11.0%) against 2.1% for the NIFTY 50 (max drawdown -15.6%), while capped equal weight returned 7.0%
  (Sharpe 0.52, max drawdown -11.3%). The brake held exposure at half for 157 of 307 days, which cost most of the upside.
- **Run cost** (`run_meta.json`): the run needs about 450 model answers. Building the cache took several runs; the final run (after a
  guard fix that re-ran KOTAKBANK) made 9 new calls and reused 441 cached answers (13k input and 3.7k output tokens). The cache in `replay/` re-creates the forecasts, verification verdicts and
  portfolio with no key (`DESK_LLM=replay`); run telemetry and live-check metadata vary.

## Run it

```bash
pip install -r requirements-dev.txt
python -m pytest -q                                  # synthetic test market and UI checks, no API key
DESK_LLM=replay python -m desk serve --data data     # web app on :7860, no key: answers come from replay/llm_cache.jsonl.gz

# with a key; a refreshed snapshot no longer matches the replay (`git checkout data` brings it back)
python -m desk fetch --out data                      # refresh the snapshot from the live sources (about 10 minutes)
python -m desk fetch --out data --only news rbi      # or only some sources: universe prices nse rbi news
export GEMINI_API_KEY=...                            # any Gemini API key
python -m desk run --data data --out outputs         # batch: research, debate, forecasts, portfolio, outputs/
python -m desk serve --data data                     # web app on :7860 with the live feed
DESK_OFFLINE=1 python -m desk serve --data data      # host blocks the exchanges: verify against the stored record only
export GNANI_API_KEY=...                             # optional: Gnani voices for Listen and the Speak it button
```

To run the judge on open-weight Nemotron, keep `GEMINI_API_KEY` for the other agents and set these before `run` or `serve`.

```bash
export DESK_STRONG_MODEL=nvidia/nemotron-3-ultra-550b-a55b
export NVIDIA_API_KEY=...
```

The tests run on Python 3.12 and 3.13; the Docker image uses 3.12. In PowerShell, write `$env:DESK_LLM = "replay"; python -m desk serve --data data`; the setting
lasts until the window closes or `Remove-Item Env:DESK_LLM`.

In the web app, **Add to the feed, re-run live** accepts any item (news, social post, filing, results, call, RBI
release). Presets fill in a rate hike, a rate cut, the real Dec 4 RBI hike, a fraud claim and a poisoned document. The desk screens the item
(about 1-2 s before any live check), re-analyses the companies whose evidence changed, rebuilds the portfolio and shows the before → after
with the reason. The page answers as soon as the server starts, with the saved batch results, while the desk loads (the Docker image
precomputes the corpus screening and the walk-forward fits at build time, so a cold start skips them).
A live check of NSE or RBI gives up after 15 s (`DESK_LIVE_DEADLINE`) and falls back to the stored record. If a
re-run fails (no key, quota, a replay miss), the last good forecast stays and the table says "Re-run failed".

## Accessibility

The web UI aims at WCAG 2.2 AA. It has a skip link, header, main and footer landmarks with one `h1` and ordered
headings, and real buttons with types and accessible names (a company row opens with Enter or Space on its name). Every
control shows a visible focus ring. Text contrast is at least 4.5:1 and control borders at least 3:1, checked in
`tests/test_accessibility.py`. Up and down are shown with words and arrows, never by colour alone. Re-run progress,
results and errors are announced through live regions, and focus moves to the heading of the company you open. Tables
have captions and header scopes. The page respects reduced motion and forced colours, switches to one column below 980 CSS px
(narrow screens, and 200% zoom on most laptops; wide data tables scroll inside their card), keeps click targets at 24 px or more, and shows a notice when JavaScript is off. All untrusted
text is escaped or set with `textContent`.

## Development

```bash
pip install -r requirements-dev.txt
python -m ruff check desk tests          # lint, rules in pyproject.toml
python -m ruff format --check desk tests
python -m pytest                         # every test runs offline, no API key
```

Code map: `desk/tracing.py` is the Sentry setup; `desk/pipeline.py` is the engine (`Desk.add_item` is a short sequence of named steps: duplicate check, admit, verdict, rate scenario, refresh); `desk/app.py` serves it; `desk/static/app.js` is the page, with one function per panel (`companyHtml`, `renderFeedResult`, `renderScenario`, `renderReflected`).

`.github/workflows/ci.yml` runs the same checks on pushes to `main` and on pull requests, in replay mode with no key.

## Data layout

`data/` is the snapshot written by `python -m desk fetch`: `companies.csv` (company, sector, name, ISIN) ·
`prices.csv.gz` (date, company, close, adj_close, volume) · `index.csv.gz` (NIFTY 50 close) ·
`documents-<source>.jsonl.gz` (one document per line: doc_id, kind, date, company, source, author, title, text, and
`meta` with the URL, publication time and fetch time) · `manifest.json` (per source: fetch time, counts, the URL where the
source has one, and the SHA-256 of every file). The loader reads every `documents-*.jsonl[.gz]` file and de-duplicates by `doc_id`.

## Data sources

FinZeta uses live Indian market data from public sources. Every document the desk cites is stored as fetched (after
one deterministic cleaning step: zero-width characters removed), with its source URL and fetch time, so each citation
(document, passage, exact quote) can be checked. The repo ships a compressed snapshot (`data/`, see `manifest.json` for
fetch times and counts); `python -m desk fetch` rebuilds it, and the live feed checks the exchanges again when a judge
adds an item.

| Data | Source | Used for | Tier |
|---|---|---|---|
| NIFTY 50 constituents and sectors | NSE Indices Ltd constituents list (niftyindices.com, mirror nsearchives.nseindia.com) | universe, sector limits | reference |
| Daily prices, 5 years, and the NIFTY 50 index | Yahoo Finance through the open-source `yfinance` library | features, labels, backtest, stress tests | prices |
| Company announcements, results, call transcripts, exchange clarifications | NSE corporate-announcements API (nseindia.com) and its PDFs (nsearchives.nseindia.in): 4,974 documents from 8,315 announcements, 729 with PDF text (letterhead stripped, length capped) | evidence, verification | 1 |
| Monetary policy | RBI press releases (rbi.org.in): 8 MPC statements, Oct 2025 to Dec 2026 (the RBI RSS feed added no further relevant releases in this snapshot) | macro evidence, rate-hike study | 1 |
| Market and company news | RSS of The Economic Times, Mint and BusinessLine, plus Google News search RSS per company (whitelisted publishers only): 502 items, each a headline with a link, plus the publisher's RSS summary where the feed gives one (71 of 502) | supporting evidence | 2 |
| Company logos (50 of 50) | 29 from Wikimedia Commons (public domain, except Bajaj Finserv and Titan (CC BY-SA 4.0) and HCLTech (CC0)); 21 from the company's English Wikipedia article (non-free logo files). File, source page and licence per logo in `desk/static/logos/credits.json`. Trademarks of their owners, shown only to identify the company; any company without one gets a monogram | display only | - |

Tier 1 (exchange filings, RBI) is the only evidence that can verify a market-moving claim. News can support a claim but
never overrides an official record, and a social post never counts as evidence. A claim with no matching official record
is shown as unverified and kept out of the forecast. Administrative NSE categories (newspaper copies, trading-window
notices, share-certificate loss and the like) and bare meeting schedules are not stored.

Data handling you should know about:

- **Price repairs.** Only listed breaks are repaired (`CONFIRMED_SPLITS` in `desk/sources/prices.py`).
  Yahoo's TRENT closes before 2026-01-01 sit on a 1.5x higher scale (a fake -33% day on a quiet session; the snapshot
  shows the break but does not establish its cause), and Yahoo carries the pre-demerger Tata Motors series under TMPV (a fake -40% day on
  2025-10-14). The first is rescaled, the second series starts after the demerger. Every other one-day move over 25%
  (Adani, Feb 2023) is kept as a real move. All of these are listed in `manifest.json`.
- **Holiday rows.** Yahoo wrote a row for the 2026-01-15 exchange holiday (every close repeated, zero volume, no index
  row). Days on which nothing traded are dropped before any return, window or label is computed.
- **Provisional bars.** Today's bar is dropped if the snapshot is built before 15:45 IST.
- **Rate-hike study.** Sector sensitivity to hikes is measured around eight RBI hikes: the 2022-23 cycle (six decisions,
  dates from RBI's published record, kept as dates in `desk/sources/__init__.py` and never cited as documents) and Oct and
  Dec 2026 (cited from the RBI pages). The Dec 2026 window is not complete yet, so the estimate rests on the others.
- **No live social feed.** Reddit and X need registered API apps and StockTwits is sparse, so the coordinated-hype
  detector is exercised by tests and by items judges add to the feed.

Terms and use:

- NSE data is used for informational, non-commercial purposes under the NSE Terms of Use, politely (announcement lists
  through one cookie session, one request at a time with a pause, always with date ranges; PDFs through at most six parallel
  downloads). FinZeta is not for trading, is not investment advice and is not a commercial product.
- Yahoo Finance data comes through `yfinance`, which states that Yahoo's API is intended for personal use and the
  library for research and educational purposes. The price data supports this research demo and is not offered as a
  dataset.
- RBI content is cited with a link to the original page. News items are stored as headline and RSS summary only, with
  the publisher's name and a link; full articles are never copied and copyright stays with the publishers.
- Tested but not used: the NSE MCP servers (mcp.nseindia.in) and the BSE announcements API (both answered during
  planning, neither is integrated in this build), Upstox (personal-use terms), Reddit and Moneycontrol RSS (frozen since 2024). The Business Standard RSS
  answered 403 from the build machine, so its items arrive through Google News only.

## Models and cost

Declared as the rules require: Google Gemini through the `google-genai` SDK. Research, debate and the plain-language
explanation request `gemini-3.5-flash-lite` (`DESK_FAST_MODEL`); the judge requests `gemini-3.5-flash` (`DESK_STRONG_MODEL`).
When the preferred model was busy, the fallbacks in `desk/llm.py` answered (`gemini-3.1-flash-lite`, `gemini-3.6-flash`
and the other of the two); in the submitted run they supplied most research answers and most judge answers.
Since then the judge's model is reserved for the judge: its free quota is 20 calls a day, and the other agents' overflow used to spend it.
Citation checks are deterministic code, not model calls. The project key is on the free tier, which allows about 15 calls a minute per Lite model, so
`desk/llm.py` spreads calls evenly and moves a call to the other Lite model when the preferred one is busy, over quota or
failing. The judge waits up to 90 s for a free slot on its own model before a Lite model may answer, calls it at most twice, and
gives up on a call that stays silent for 150 s. A new run counts in its `run_meta.json` which model really answered each kind of request
(`models.answered`; the saved Dec 9 run is older and has no such count). Google answers `gemini-3.5-flash` with `gemini-3.6-flash`, so that is the name in
the counts. Every call is cached by content
hash in `replay/llm_cache.jsonl.gz`, so re-runs only call for what changed, and `DESK_LLM=replay` answers from the cache
without a key. `outputs/run_meta.json` records calls, cache hits and tokens. The free tier bills nothing; its `usd`
figure is an estimate at Google's list prices. A model without a price is counted in `unpriced_calls`, and `DESK_PRICES`
can give it one. The saved Dec 9 run is older: only one model had a price then, so its `usd` is too low.

For an open-weight judge, set `DESK_STRONG_MODEL` to a name containing `/` (except names starting with `models/`)
and supply `NVIDIA_API_KEY`. The OpenAI-compatible endpoint defaults to NVIDIA NIM at
`https://integrate.api.nvidia.com/v1` (`DESK_OPEN_BASE_URL`). The judge defaults to 30 calls a minute there
(`DESK_STRONG_RPM`). Gemini Flash-Lite still handles the other agents and stands in for the judge.
NVIDIA's free endpoint has no list price for Nemotron, so its calls count towards `unpriced_calls`.

### Voice: Gnani (sponsor)

Listen reads a summary aloud in English, Hindi, Tamil or Kannada with **Gnani Timbre v3.0** (`timbre-v3.0`, voice
Sunaina), and **Speak it** on the Market Shock desk records up to 30 s from the microphone and has **Gnani Prisma v3.0**
(`prisma-v3.0`) write it into the feed box, where the reader checks it before Add and re-run. Both go through
`desk/voice.py` on the server (`POST /api/speak`, `POST /api/transcribe`): the key (`GNANI_API_KEY`) never reaches the
page; only the four languages, at most 2,000 characters or a 30 s WAV; 20 uncached requests per visitor per 10 minutes;
a daily budget of 300,000 characters and 600 clips; one request a second to Gnani (its free-tier limit); and a cache, so
a repeated Listen costs nothing. Nothing is stored. Without a key, or if Gnani fails, Listen falls back to the browser's
own voice and the microphone button stays hidden. Cost: Rs 18 per 10,000 characters of speech, Rs 20 per hour of audio
transcribed (the hackathon's sponsor credits).

## AI coding assistants (disclosure)

As the rules require: this project was built during the hackathon with AI coding assistants. **Claude Code**
(Anthropic) wrote most of the code under the author's direction, and **OpenAI Codex** reviewed the design and the code
and wrote some of the fixes. Open-source libraries used: FastAPI, pydantic, pandas, NumPy, scikit-learn, google-genai,
uvicorn, pytest; development tools: ruff.

## License

The code and its documentation are under the [MIT License](LICENSE). It does not cover what belongs to others: the
filings, news and prices in `data/`, the passages quoted from them in `outputs/` and `replay/`, and the company logos in
`desk/static/logos/` (licence per logo in `credits.json`). Those keep their owners' terms; see [Data sources](#data-sources).
The signature in `docs/` and in the app is set in Kalam Bold by Indian Type Foundry, [SIL Open Font License 1.1](docs/Kalam-OFL.txt).

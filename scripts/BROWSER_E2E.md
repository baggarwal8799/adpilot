# Browser end-to-end suite

`scripts/browser_e2e.mjs` drives the real web UI in headless Chrome against a real AdPilot server, real Gemini
Live and the Meta mock. Every scenario checks what the page shows **and** what Meta holds (the mock's
`/__mock__/state`, its access log for write counts, and the audit log).

## Run

```bash
cd adpilot
export PLAYWRIGHT_DIR=~/.npm/_npx/9833c18b2d85bc59/node_modules              # any folder with playwright installed
~/.local/bin/safe.sh -m 3G uv run --env-file .env node scripts/browser_e2e.mjs                      # all flows
~/.local/bin/safe.sh -m 3G uv run --env-file .env node scripts/browser_e2e.mjs --only=load,v2_render  # flows or ids
node scripts/browser_e2e.mjs --list                                                                  # flows and ids
```

The Gemini key reaches the servers through the environment (`uv run --env-file .env`); the suite never reads `.env`
itself (L16 checks the page for the key from its own environment and for any Google API key shape). `E2E_OUT`
moves every output file (default `var/e2e/browser`).

Exit code: 0 all pass, 1 some scenario failed, 2 the stack could not start.

Output, all under `var/e2e/browser/`:

- `results.json`: one entry per scenario: id, area, title, PASS/FAIL, deciding evidence, screenshot paths.
- `shots/<id>_<n>_<label>.png`: screenshots taken by each scenario.
- `mocks.log`, `server_main.log`, `server_pass.log`, `audit.jsonl`: the stack's own logs.

## What it starts (and stops)

The suite owns its whole stack and refuses to start if any of its ports is busy:

| Port | What | Settings |
|------|------|----------|
| 8797 | Meta mock (`scripts/run_mocks.py`) | `MOCK_FAULT_SLEEP_S=6`, state in `var/e2e/browser/mock_meta.json` |
| 8093 | main server | `PROPOSAL_TTL_S=120`, `ADPILOT_REPLAY=1`, `HTTP_TIMEOUT_S=3` |
| 8097 | second server | `DEMO_PASSCODE=e2e-pass-4821`, `PROPOSAL_TTL_S=20`, replay off |

At start it seeds fresh mock state (`scripts/seed_platforms.py`), writes its own catalog and SQLite data
(`scripts/load_data.py`, with `AS_OF` set so `.env` is never touched), and builds the fake-mic WAVs in
`var/e2e/browser/audio/` from `var/clips/*.pcm`. Between flows it clears mock faults and puts every ad set back
to its seeded state. Every process is stopped by its exact PID at the end (also on Ctrl-C).

Override with env: `E2E_META_PORT`, `E2E_APP_PORT`, `E2E_APP2_PORT`, `AS_OF`,
`PLAYWRIGHT_DIR` (default `node_modules` in this folder), `CHROME_PATH` (default
`/usr/bin/google-chrome`), `E2E_PYTHON` (default `.venv/bin/python`). The Gemini key comes from `.env`.

## Cost

About 40 Gemini Live cycles (each flow that needs a proposal asks one question) plus 3 voice runs. Cheap flows
that need no Gemini answer: `load, widths, contrast, replay, gallery, feed, passcode, ws_blocked, mic_blocked`.
If Gemini reports a quota or rate limit, the flow backs off 90 s and is retried once. A flow is also retried
once when the model did not produce the expected proposal (a model miss, not a UI bug); retried scenarios say
`(retried)` in their evidence.

## Areas

- **Load / layout / a11y** (L): chips, title, favicon, console errors, widths 320-1920, dark preference,
  200 % zoom, contrast, tab order and focus rings, accessible names.
- **States** (S): every proposal state rendered from a synthetic replay (stamp, title, colour, buttons, no
  internal ids). **Proposal** (P): the same states reached live, with platform state checked.
- **Buttons** (B): approve, reject, double-click, approve-then-reject, refresh, keyboard Enter/Space.
- **Typed** (T): yes/no in English, Hinglish, Devanagari, ambiguous replies, "yes, activate them", empty,
  whitespace, 2000+ chars, emoji, HTML/script, prompt injection.
- **Voice** (V): fake mic (English yes, Hinglish yes, Hinglish no, silence), Space toggle, mic states, mic blocked.
- **Faults** (F): token expired, rate limits, 500, timeouts (applied / not applied), permission, objects changed
  by someone else, partial failure, reads failing.
- **Undo / budget** (U), **Connection** (C): restart, offline, blocked socket, dropped socket,
  two tabs, passcode, wrong Origin. **Metrics** (M), **Action log** (A), **Replay** (R), **Conversation** (X).
- **v2 render** (Y, synthetic, no Gemini): drill-down tables (columns, change tones, Freq, sr-only caption), breakdown
  tables (Leak/Strong tags, share bars sized from the payload), morning brief, fix plan, every plan chip following its
  proposal's state, the brief kept on a status update and dropped for a new scope, the budget-move approval card
  ("Move ₹2,400 a day?", From/To rows, done title), XSS in every new renderer, 360/390 px widths, null numbers,
  chip/tag contrast and no console errors.
- **v2 live** (Z, typed path, real Gemini, mock checked): "What broke overnight?" → brief + plan; "Do fix 1" → chip
  waits → Approve → Done with 3 ad sets paused; the budget-move fix → From/To card → typed yes → ₹2,400 moved (mock
  ₹8,600 / ₹10,400, 2 writes); a move rejected; a placement breakdown with a leak; an ad-level drill-down; a healthy
  campaign ("nothing to fix"); an advice fix refused honestly; mobile brief; no console errors.
- **Global** (G): no console errors, no NaN/undefined/internal ids/raw enums on any page at the end of any flow.

# Browser end-to-end suite

`scripts/browser_e2e.mjs` drives the real web UI in headless Chrome against a real AdPilot server, real Gemini
Live and the Meta / Google Ads mocks. Every scenario checks what the page shows **and** what the ad platform
holds (the mocks' `/__mock__/state`, their access log for write counts, and the audit log).

## Run

```bash
cd adpilot
~/.local/bin/safe.sh -m 6G node scripts/browser_e2e.mjs                      # all flows, ~45-60 min
~/.local/bin/safe.sh -m 6G node scripts/browser_e2e.mjs --only=load,gallery   # flow names or scenario ids
node scripts/browser_e2e.mjs --list                                           # flows and scenario ids
```

Exit code: 0 all pass, 1 some scenario failed, 2 the stack could not start.

Output, all under `var/e2e/browser/`:

- `results.json`: one entry per scenario: id, area, title, PASS/FAIL, deciding evidence, screenshot paths.
- `shots/<id>_<n>_<label>.png`: screenshots taken by each scenario.
- `mocks.log`, `server_main.log`, `server_pass.log`, `audit.jsonl`: the stack's own logs.

## What it starts (and stops)

The suite owns its whole stack and refuses to start if any of its ports is busy:

| Port | What | Settings |
|------|------|----------|
| 8797 / 8798 | Meta / Google Ads mocks (`scripts/run_mocks.py`) | `MOCK_FAULT_SLEEP_S=6`, state in `var/e2e/browser/mock_*.json` |
| 8093 | main server | `PROPOSAL_TTL_S=120`, `ADPILOT_REPLAY=1`, `HTTP_TIMEOUT_S=3` |
| 8097 | second server | `DEMO_PASSCODE=e2e-pass-4821`, `PROPOSAL_TTL_S=20`, replay off |

At start it seeds fresh mock state (`scripts/seed_platforms.py`), writes its own catalog and SQLite data
(`scripts/load_data.py`, with `AS_OF` set so `.env` is never touched), and builds the fake-mic WAVs in
`var/e2e/browser/audio/` from `var/clips/*.pcm`. Between flows it clears mock faults and puts every ad set back
to its seeded state. Every process is stopped by its exact PID at the end (also on Ctrl-C).

Override with env: `E2E_META_PORT`, `E2E_GADS_PORT`, `E2E_APP_PORT`, `E2E_APP2_PORT`, `AS_OF`,
`PLAYWRIGHT_DIR` (default `~/Downloads/test-diff-html/node_modules`), `CHROME_PATH` (default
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
  by someone else, partial failure, Google Ads quota and auth, reads failing.
- **Undo / budget / Google Ads** (U), **Connection** (C): restart, offline, blocked socket, dropped socket,
  two tabs, passcode, wrong Origin. **Metrics** (M), **Action log** (A), **Replay** (R), **Conversation** (X).
- **Global** (G): no console errors, no NaN/undefined/internal ids/raw enums on any page at the end of any flow.

# edel-01-aperture · v0.1.2

> Adaptive progressive-disclosure reader and load regulator for high-volume AI output. (Python package: `cognitive-regulator`)

[简体中文](README_zh.md) · [Design review](docs/spec-v0.1.md) · [Verification report](docs/verification-v0.1.md) · [MIT license](LICENSE)

**A local reader for long AI answers.** Start with a conclusion, inspect the assumptions and evidence, and open a small piece of the original only when needed. The reader adjusts how much you see using content structure, a domain-specific review history and a simulated load signal.

![5-second split-screen demo: raw AI reasoning stream vs. edel-01-aperture regulated view](docs/demo-theater.gif)

The lab runs in Simplified Chinese. It accepts Chinese and English text and works offline after installation. The Python service serves every asset on loopback. It needs no model weights, API key, GPU, CDN, JavaScript build system or device driver.

## Try the split screen in five seconds

[Start the lab](#run-locally), stay in **演示档案** (demo) and click **5 秒体感剧场** in the toolbar. For the first five seconds, watch the two counters. The left pane fills with contradictory ferry ticket reports. The right pane keeps the last published decision in view.

| Playback at 1× | What to watch |
|---|---|
| 0–6 s | The raw stream includes synthetic `<think>` blocks. Drafts alone cannot replace the published report. |
| 6–13 s | Find the write lock and weekday restriction. Click **查看依据** to pause and inspect the supporting passages. |
| 13–20 s | Two agents endorse the same switch, one on weekdays and the other on weekends. The reader identifies a conflict and caps output at L2. |
| 20–28 s | A simulated load of 0.92 latches L1. Load drops to 0.25. Agent B corrects its schedule, resolving the conflict. The controller then recovers one level at a time. |

Pause, replay, change speed (1× or 2×), or press **模拟大脑过载** at any time. **快进恢复** advances the simulated load clock. The final seconds automatically advance that clock at 8× relative to the playhead. The controller still requires five calm seconds to unlock and ten stable seconds per upward step. The displayed latch latency measures server-side handling only. Hiding the tab pauses playback. Reduced motion shows complete frames.

Each run feeds 56 synthetic messages through the local import sandbox, folding, offline reader and controller. The input is scripted. The projections, evidence, risk labels and counters come from the running service. Each replay uses a fresh temporary database and blob store, separate from both profiles. Returning to the lab or switching profiles closes the run. No remote engine or access to personal documents is needed.

The noise share counts characters in draft blocks including their tags. A flip is a change of direction within one agent. The leak counter counts displayed characters covered by draft-only six-character matches. The service also checks the stored visible text against the expected digest and verifies premise spans. This test can miss shorter fragments and paraphrases.

## What changed in v0.1.1

Try pasting `Conclusion: Ship now. Correction: Delay release. Only if the rollback drill passes.` The reader shows the correction with its condition, marks the earlier decision as superseded and keeps its location for review. The landing has a 96-byte limit. When a condition will not fit, it asks you to check the details. The same verified excerpts feed previews, individual nodes and the optional remote request. A missing or incomplete required excerpt blocks that request with `missing_conditions`.

When agents agree on an action, the reader also checks **when, for whom and under what limits**. Matching conditions share one card with all sources. Different conditions stay attributed and require review. Incompatible conditions such as weekdays only and weekends only cap the reader at L2. Opening one side or acknowledging the alert keeps a live conflict visible.

Ordinary updates preserve the reading layer and keyboard focus when compatible. A spike, withdrawal, expired original or profile switch closes protected content. The three review buttons ask how well you can restate the decision. Use **仅收拢** for 60 seconds of quiet without scoring.

These are bounded extraction rules for Chinese and English. Reimport older summaries when prompted so the reader can bind the conditions. See the [semantic regressions](tests/test_semantics.py) and [release checks](docs/verification-v0.1.md#v011).

## Run locally

Use Python 3.11+ on macOS or Linux with a local filesystem that supports POSIX locks. From the project root run

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m regulator.lab
```

On macOS you can then double-click [launch-lab.command](launch-lab.command). The installed command `regulator-lab` starts the same server. It picks an available `127.0.0.1` port and opens the default browser. To open the page yourself, run `.venv/bin/python -m regulator.lab --no-browser --port 8765` and use the printed address. Stop the service with **Ctrl+C**. Only one process can own the personal database.

### A two-minute walkthrough

1. Start in **演示档案** (demo). The opening example has two days of simulated reviews. Follow **结论 → 前提 → 依赖 → 证据 → 原文**. The final step first shows a warning and the range. It does not fetch bytes until you confirm.
2. Try **两方分歧** (disagreement) or **草稿震荡** (draft churn). Switch sources or inspect the five load factors under **实时调压**. The L1–L5 buttons show read-only projections under the current safety cap. Exit the preview to review a conclusion.
3. Choose **载入熟练领域** to run seven more days of demo reviews. Press **尖峰 0.92** and watch the first policy drop to L1. **恢复** reconnects at 0.25. After five continuous seconds below 0.65 the latch releases. Each subsequent rise takes at least ten seconds of stable input.
4. Rate a confirmed conclusion, then advance the demo by 1, 7 or 30 days. The upper chart plots difficulty, stability in days and recall probability on separate scales, with dashed recall forecasts. The lower chart follows changes in baseline B and actual L. Advancing the clock also expires originals.
5. **1 TiB 指针回放** streams a real 64 MiB object once and references its handle 16,384 times. Check the byte counts for the object, index, proof and range verification separately.
6. Switch to **个人档案** (personal) to keep your own work. Choose **导入内容**, set a domain and topic, paste the answer, and confirm the visible final text only if it is ready. Demo presets and time jumps are unavailable here.

```json
{
  "reasoning_trace": "Unfinished draft for the local vault",
  "final": "Conclusion: Start with a small rollout.\nPremise: Off-peak tests passed.\nEvidence: Three runs met the target.",
  "complete": true
}
```

Use one answer field, `final`, `answer` or `content`. JSON is capped at 256 KiB. For plain UTF-8 input, marked `<think>` blocks are isolated. Ambiguous boundaries fail closed. Domain and topic IDs accept 1–64 ASCII letters, digits, dots, underscores or hyphens. Unmarked drafts cannot always be identified. The reader only processes material actually supplied to it.

## Architecture

```mermaid
flowchart LR
  Input["Text / JSON / byte stream"] --> Split["Streaming draft isolation"]
  subgraph Data["Local data plane"]
    Split --> Vault["Original CAS · up to 24 h"]
    Split --> Public["Visible CAS · Merkle proofs"]
    Public --> LOD["Extractive LOD 0–3"]
    Vault --> Raw["LOD 4 · single-use range grant"]
  end
  subgraph Control["Bounded control plane"]
    Split --> Event["Envelope ≤ 4 KiB"]
    Event --> Fold["Latest state + net change"]
    Fold --> Decision["L1–L5 policy"]
    Card["FSRS per domain"] --> Decision
    Load["Simulated load"] --> Decision
    LOD --> Entropy["Five load features"]
    Entropy --> Decision
  end
  Decision --> Reader["Loopback reader"]
  LOD --> Reader
  Raw --> Reader
  Reader -->|explicit feedback| Card
  Public -. confirmed excerpts .-> Consent["Preview + one approval"]
  Consent -. HTTPS .-> Model["Optional model"]
  Model -. citations .-> Check["Local validation"]
  Check -. ranked evidence .-> LOD
  Check -. higher score wins .-> Entropy
```

The [storage layer](src/regulator/storage/) hashes streams and indexes 1 MiB blocks with an RFC 9162 Merkle tree. A requested range is authenticated using its covering blocks and proofs before any response bytes are released. The HTTP response copies the requested range. Short inline text has a 1 KiB limit. Large payloads stay in the content-addressed store. The [folding layer](src/regulator/folding/) retains current branch snapshots, the acknowledged baseline and outstanding warnings.

| Actual level | Initial detail | Max units | Max branches |
|---|---|---:|---:|
| L1 | Conclusion or status | 1 | 1 |
| L2 | Summary and critical qualifier | 2 | 1 |
| L3 | Summary, premise and uncertainty | 3 | 1 |
| L4 | Dependency structure | 4 | 2 |
| L5 | Structure and evidence | 5 | 3 |

The [controller](src/regulator/regulation/) combines novelty, nesting, branches, choices and uncertainty with the current load. A raw spike ≥0.85 overrides smoothing. A missing stream stops upward transitions. Focus suppresses ordinary notifications while retaining urgent reductions. The [offline engine](src/regulator/engines/offline.py) uses deterministic extraction. Above 192 KiB it samples bounded windows and flags partial coverage.

Each domain has one `fsrs==6.3.4` proxy card. **负荷过高 / 刚刚好 / 可再展开** map to Again / Good / Easy. **仅收拢** holds L1 for 60 seconds without a review. A preview never issues a feedback credential. Recall can stay flat within one FSRS time step even when difficulty, stability and the due date change. These are interface heuristics. They do not measure memory capacity, diagnose health or establish cognitive improvement.

## Privacy and trust boundaries

- The service checks the exact loopback Host and session token. Browser writes require the local Origin, active profile and an additional CSRF token. The CSP restricts assets to this origin. Session tokens stay out of URLs, cookies and browser storage. Keep the port private. The local OS account and browser environment are trusted.
- Personal data lives under `~/Library/Application Support/CognitiveRegulator/`. The demo uses a separate temporary SQLite database and blob store, with a fixed UTC epoch, seed and a virtual clock that also advances in real time. Profile switches invalidate pending access and remote configuration.
- Original and full visible copies are retained for at most 24 hours of the selected clock. **清除原文** removes both from the current profile. Extracted claims, evidence excerpts and review history survive. Cleanup runs while the service is running and at next startup. The app provides neither disk encryption nor forensic erasure. Abrupt termination may leave temporary files.
- A raw grant is bound to a version, node and exact half-open byte interval. The UI requests 4 KiB at a time. The service limit is 64 KiB. A grant expires in 30 seconds or after one use. There is no command runner or automatic link opening.

### Optional remote review

Open the engine menu, supply an HTTPS base URL (including the provider's version path), model and key, then choose **配置会话**. Configuration performs no connectivity probe. **预览本次请求** shows the destination, purpose, exact excerpts, byte counts and full request body. **批准并发送一次** authorizes one POST to `{base_url}/chat/completions`. A preview expires after two minutes. Each new request requires approval.

The [adapter](src/regulator/engines/remote.py) uses HTTPX with TLS verification and environment proxy and certificate settings enabled. Loopback bypasses proxies. One request at a time, 15 seconds total, no redirects or automatic retries, ≤16 KiB for the full request body and ≤64 KiB for the response. Only a single confirmed, fully covered visible answer is eligible. Citations must match locally. Verified results can rank evidence and increase the locally computed entropy score. Unsupported claims, tool requests, malformed responses and timeouts fall back to offline results.

Credentials live in process memory. Going offline, switching profiles, exiting the service or 15 minutes of remote inactivity clears the session. The page also requests teardown on exit. A completed transmission cannot be recalled. System swap, crash dumps and provider or proxy logs are outside application control.

## Measured on an 8 GiB Intel Mac

The [verification report](docs/verification-v0.1.md) records the original runs, the [v0.1.1 checks](docs/verification-v0.1.md#v011), latency tails, storage, environment and coverage limits. The browser used a visible headless Chromium page with 20 warm-ups and 1,000 samples per measurement.

| v0.1.1 check | Result |
|---|---|
| Python regression suite | 215 passed, including 97 new semantic checks. The 30-minute soak was excluded. |
| Foreground spike to collapsed display, p95 | 94.1 ms on the first run. A concurrent run missed the 100 ms target at 249.8 ms. |
| First readable projection of 5,000 Han characters, p95 | 703.1 ms |
| Real 1 GiB upload, peak service RSS | 45.40 MiB |
| Annotated English and Chinese cases | 60/60 conclusions matched |
| 1 TiB logical replay | 16,383 updates folded, 2 MiB verified for a 64 KiB range |

## Development

```sh
.venv/bin/python -m pip install -e '.[test]' -c requirements-tested.txt
.venv/bin/python -m regulator.replay
.venv/bin/pytest -m 'not soak'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python -m pip check
REGULATOR_SOAK=1 .venv/bin/pytest -s -m soak
```

The [version constraints](requirements-tested.txt) describe the tested Python 3.12 environment. Tests require the `openssl` command for an ephemeral local TLS fixture and several GiB of available disk space. The soak takes 30 real minutes. Optional browser checks use Node.js and Playwright with Chromium. See the [browser instructions](docs/verification-v0.1.md#browser). With the same browser setup, run `PYTHON=.venv/bin/python node tests/theater.mjs` for the full demo at 2× or set `THEATER_SPEED=1` for real-time playback. [Backend tests](tests/test_theater.py) check each frame and both profile boundaries.

The service runs with bounded worker threads. Hardware adapters accept preprocessed input and require a separate device integration.

Contributions should keep the offline path reproducible, add a regression case and avoid recording personal prompts, credentials or sensor data in fixtures. Released under [MIT](LICENSE).

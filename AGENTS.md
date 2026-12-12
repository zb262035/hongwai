# AGENTS.md

## Active isolated development (2026-11-16)

- Work only in C:/hongwai-next. C:/hongwai is the protected legacy installation: no writes, restarts, dependency installs or hardware calls there.
- Development defaults: loopback 35889/35888, automatic microphone start disabled. Use `python scripts/start_dev.py` for a fresh session token; do not use the legacy launchers/environment to install packages.
- Manual and voice presentation actions must use the single PresentationRouter registered in main and routes. Select a backend explicitly; never silently fail over. Native deck identity and HTML ACK are still P2 work.
- Both app entry points require ControlAccessMiddleware, including WebSockets. Do not log control tokens or put them in URLs.
- Offline regressions: `python -m unittest discover -s tests/unit -v` and `python tests/diagnostic/test_ppt_logic.py`. These do not establish real hardware acceptance.
- Follow docs/CONSTRUCTION.md and preserve the keyword-only timeline behavior. HOTKEY_V1 sorts all roles by (page, animation step). Only a confirmed rewind reactivates later positions. Discard matches from an earlier timeline revision.
- Windows sender hotkeys are opt-in local RegisterHotKey bindings. See docs/contracts/HOTKEY_V1.md. Paired senders can request TV2 selection, TV3 steps and pause/resume automatic actions over pinned TLS. Never relay raw input or expand the LAN surface to the operator console.
- Video direction and product boundary: follow docs/p0/VIDEO_PIPELINE.md. Windows/macOS senders capture their screens; this Windows host receives/decodes, composes/switches and outputs independent windows through its HDMI/DP to TVs. Never confuse remote display IDs with local physical output targets. No sender keyboard/mouse control or unrelated remote-administration functions in the final product. Full upstream clients are diagnostic references only.


Guidance for AI coding agents working in this repository.

## Project

Voice-controlled IR emission system (语音控制红外发射系统, version 2.0.1): users register voiceprints + voice prompts bound to IR hex codes; a matched spoken command sends IR via USB-serial. Also supports slide control by voice: native PowerPoint (Windows-only `win32com`) or browser-based HTML presentations via a WebSocket bridge (`static/ppt-bridge.js`). Stack: FastAPI + Uvicorn, SQLite (WAL, thread-local connections), PyTorch + ONNX Runtime, PySerial. Runs on Windows (Linux/macOS support IR + HTML presentations only).

## Commands

```bash
conda activate hongwai                # required env (Python 3.10+)
python -m app.main                    # serve at :35789 (falls back to 8000–8099); docs at /docs
python scripts/diagnose.py            # startup diagnostics
python scripts/check_deps.py          # dependency check (see caveat below)
python tests/diagnostic/test_vp_load.py       # voiceprint model loading
python tests/diagnostic/test_voiceprint.py    # full pipeline
python tests/diagnostic/test_vad_local.py     # VAD
python scripts/voice_train.py <user> a.wav b.wav c.wav  # offline voiceprint training
python scripts/enhance_training.py <user>  # retrain voiceprint from saved samples in data/train_samples/ (--list to enumerate)
python scripts/download_models.py       # rebuild models/ on a networked machine (idempotent); SenseVoice + WeSpeaker are manual
python scripts/test_baud.py [COMx] [bauds...]  # interactive IR-emitter baud-rate test; stop the server first (it owns the COM port)
```

Root launchers `hongwainow.bat` / `now.bat` (immediate) and `hongwai.bat` (10 s delay) activate the conda env, start the server, and log to `app.log`. There are no unit tests or linters. Diagnostic scripts under `tests/diagnostic/` and `scripts/` are the verification surface (six diagnostics total; see `tests/diagnostic/README.md` for all of them, incl. `test_offline_vad.py`, `test_timing.py`, `test_vp_detailed.py`). Each diagnostic self-bootstraps project root via `tests/diagnostic/_bootstrap.py` (`ensure_project_root()`), so they work run by file path or as `python -m tests.diagnostic.<name>`. Manual verification: browser UI + real-time logs at `/log_monitor.html` or WebSocket `/ws/logs`; GPU info at `/gpu_debug.html`.

**Dependency caveat**: runtime is `onnxruntime-gpu`; bare `pip check` falsely complains about missing `onnxruntime`. Trust `scripts/check_deps.py` / `diagnose.py` instead. Never install CPU `onnxruntime` — it shadows the GPU package. For machine migration, `requirements.txt` lists the env as actually installed (reconstructed from the live conda env on 2026-09-10); install with `--extra-index-url https://download.pytorch.org/whl/cu126`.

**Workspace loss (2026-09-10)**: `.git`, `docs/`, and all root-level docs (README, CHANGELOG, VERSION, PROJECT_STRUCTURE.md, BUG_FIXES_SUMMARY.md, requirements-lock.txt, …) were deleted by an external process. Git was re-initialized afterwards from the surviving working tree, so history starts at that rebuilt baseline (2 commits, 2026-09) and nothing earlier is recoverable — do not mine git history for pre-loss context; the working tree remains the source of truth. Most root docs are still missing.

## Architecture

Flow: audio in (WS `/ws/audio` or POST `/api/process_audio`) → server-channel endpointing: FSMN-VAD streaming (`app/vad_fsmn.py`, `models/fsmn-vad`, chunk/end-silence tuned for command latency via `FSMN_VAD_CHUNK_MS`=100 / `FSMN_VAD_END_SILENCE_MS`=300, auto-fallback to energy+Silero two-stage if the model is missing) → ASR (SenseVoice ONNX / Vosk full-model-first fallback) ∥ voiceprint extraction (ERes2NetV2 default, CAM++ / WeSpeaker fallback; all 192-dim; voiceprints stored per model as `data/voiceprints/<user>__<model>.pt`) → speaker ID (cosine similarity) → fuzzy prompt match → IR serial send and/or PPT jump. Long segments are split at internal pauses (`_split_utterance`) and dispatched per sentence before ASR. Two CPU side-tracks consume the same mic stream in the listen loop: a sherpa-onnx KWS hotword spotter (`app/kws_sherpa.py`, `models/kws/`) fires bound prompts mid-speech through the shared debounce/serial chain, and a sherpa-onnx streaming Paraformer (`app/asr_stream.py`, `models/paraformer-streaming-sherpa/`) provides live captions (2pass pass-1, pushed as `live_text` WS messages) that also fire a prompt as soon as it fully appears in the running text (`_match_live_prompt`, containment-only + negation guard); SenseVoice per-segment stays the authoritative pass-2 and IR debounce absorbs duplicate triggers from the three paths.

- `app/main.py` — instantiates all manager singletons once at module top level; `lifespan()` then registers those instances into `app/api/routes._managers` via `set_managers()`. **Routes must read managers from that dict — never import or instantiate managers themselves** (duplicate-instance bug happened before).
- `app/textnorm.py` — shared prompt/anchor text normalization + negation guard (single source; listen_manager & ppt_manager both use it).
- `app/managers/asr_engine.py` — ASR engine (model load/switch/transcribe, CUDA-vs-int8 backend auto-fallback); `listen_manager` exposes it via facade properties/methods — routes still talk to `listen` manager.
- `app/managers/` — all business logic lives here (`SerialManager`, `VoiceprintManager`, `ListenManager`, thin `UserManager`/`PromptManager`/`IRCodeManager`/`PPTManager`; plus `HtmlPptManager` — WebSocket bridge to HTML presentations on `/ws/ppt_bridge`, used when the presentation page is online, COM fallback otherwise; and `PresentationManager` — fixed-script mode syncing PPT page + animation step to spoken anchors; **keyword-only single timeline** (no speaker/voiceprint gating): all users' segments merged page-sorted, strict sequential advance (each keyword fires once, page moves forward ≤ window pages per hit, `_deck_page` = actual deck page). Route handlers stay thin. In `ListenManager`, the server-capture loop never blocks on recognition: segments/KWS hits/anchor jumps are enqueued (`_enqueue_work`) and processed by a dedicated dispatcher thread (`_segment_dispatcher_loop`); KWS spotter and Paraformer recognizer are cached singletons keyed on bound prompts; a `ppt-watch` daemon auto-starts server listening when PowerPoint/WPS has an open presentation (`AUTO_LISTEN_WITH_PPT`, probe-only). Presentation-mode progress is driven by the deck's actual page (`_deck_page`; matching window defaults to ±1 page around it), and `next_up` in status exposes the next pending keyword with its role over the page-sorted merged timeline of all speakers. Listen-manager log entries carry a monotonic `seq` (`/api/logs?after=` incremental fetch).
- `app/api/routes.py` — REST + WebSocket endpoints.
- `app/storage.py` — SQLite layer; tables `users`, `prompts`, `ir_codes`, `ppt_bindings`; auto-migrates legacy JSON on first run; DB at `data/data.db`.
- `app/config.py` — thresholds and paths; sets `HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1` (offline by default).
- `deploy/` — optional nginx front entry: `nginx-hongwai.conf` (80→443 SSL, WS-upgrade headers, 20MB body limit) + `scripts/gen-cert.bat` (mkcert, SAN=domain/localhost/127.0.0.1/LAN-IP). `DOMAIN_HTTP_PORT=0` default — nginx owns 80/443; set 80 for the app to listen directly (auto-skips if busy).
- `templates/` + `static/js/modules/` — single-page frontend. The JS is five plain (non-ES-module) scripts sharing globals, loaded in fixed order from `templates/index.html`: `app-core.js` → `app-manage.js` → `app-voiceprint.js` → `app-listen.js` → `app-utils.js`. `static/js/log-panel.js` is a shared non-module script (manual.html and future pages) implementing the three-pane real-time log panel (WS pushes + `/api/logs?after=<seq>` incremental polling with HTTP fallback). `templates/console.html` is the presentation-mode director console, served by the main app at `/console.html`. `static/ppt-bridge.js` (embedded in presentation pages) + `templates/html_test.html` (bridge test page) are the HTML-presentation side. `templates/portal.html` is the navigation portal `manual_app` serves at `/` (links to selfcheck / manual / main console; self-contained inline CSS/JS). `templates/manual.html` is the manual-fallback console (pick user → fire IR / drive PPT by hand), served by `manual_app` in `app/main.py` on `MANUAL_HTTP_PORT` (35788, second lightweight FastAPI app sharing the same router/manager singletons, no lifespan) and by the main app at `/sd` + `/manual.html`. `templates/selfcheck.html` is the post-setup self-check console (IR send from the `SELFCHECK_IR_CODES` list persisted in `data/selfcheck_ir.json` — edited in the UI via `/api/selfcheck_ir`, fully independent of the main ir_codes library / mic volume meter via server-listen / end-to-end ASR+voiceprint attribution), served by the main app and `manual_app` at `/selfcheck.html`. The main app additionally re-listens on `DOMAIN_HTTP_PORT` (80, auto-skipped if busy) with `lifespan="off"` so a hosts-mapped bare domain reaches `/` and `/sd` without a port in the URL.
- `mac_hotkey/` — standalone macOS client (Swift Package, not part of the Windows runtime): menu-bar app + global hotkeys (Carbon `RegisterEventHotKey`, no accessibility permission) driving the same HTTP API (users / ir_codes / test_ir / ppt steps). Build on the Mac with `swift build -c release`; see `mac_hotkey/README.md`.
- `models/` — pre-downloaded, gitignored, ~1–3 GB; never assume present.
- `data/` — runtime: `voiceprints/*.pt`, `train_samples/`, `data.db`.

## Conventions & rules

- New feature: new Manager in `app/managers/` → instantiate once in `app/main.py` + add to `set_managers()` on both sides (`app/main.py` and `app/api/routes.py`) → route in `app/api/routes.py` → frontend in `static/js/modules/` / `templates/index.html`.
- Static assets referenced from templates carry a `?v=<date><rev>` cache-buster (e.g. `app-core.js?v=20260908a`); bump it whenever you edit the asset, or browsers serve stale JS/CSS.
- Use `asyncio.to_thread()` for blocking I/O in async handlers.
- GET endpoints use `@cached(ttl=...)`; must call `invalidate_cache()` after mutations.
- All model access under `threading.Lock`; serial port has its own lock; DB connections are thread-local.
- All audio resampled to 16kHz mono, peak-normalized (0.95).
- Speaker ID: cosine similarity vs `DEFAULT_SIMILARITY_THRESHOLD` (0.50). Voiceprint .pt stores a stacked matrix (row 0 = centroid, rows 1..K = per-sample embeddings, per-domain FIFO — short/long each capped at half; new format also stores per-row duration tags) — identify takes max(centroid, same-domain rows) where domain = short-command (<`VP_ROW_DOMAIN_SHORT_S`) vs long-form, selected by utterance duration so long-read and short-command material don't dilute each other; legacy files without tags keep rows always-compatible. Enhance/register run a confusion gate on separation margin: per-row genuine score (own pool; leave-one-out at registration) minus impostor score vs each other user — refuse if ANY user's margin < `CONFUSION_MIN_MARGIN` (0.10). Centroid similarity alone is NOT a separability predictor (measured: centroid 0.70 pair with 0.3 runtime margin). AS-Norm relative gate: near-ties (z < `ASNORM_Z_THRESHOLD`) reject the utterance only when `AS_NORM_HARD_GATE = True`; default soft mode attributes to the highest-confidence user and logs the runner-up (close-voice pairs must stay usable). Fuzzy match thresholds: IR 0.7 (runtime-tunable via API), PPT 0.8, presentation-mode anchors 0.65 per segment (overridable; anchors ≤4 chars must be exact substrings); matching = char-set overlap + `difflib.SequenceMatcher`.
- Usernames validated via `is_safe_username()` (no path traversal).
- Heavy ML libs (torch/onnxruntime) imported lazily via `_init_imports()`.
- Executor warmup happens at startup in worker threads (pre-JIT for ONNX); server-side recording runs sequentially, not via executor.
- `_log_queue` / `_log_history` are authoritative in `app.api.routes`; `app/main.py` imports them because `python -m app.main` can double-load modules.

## Reference docs

- `docs/ppt-control.md` — PPT 控制全景（三管理器分工、`_ppt_goto` 路由、演示模式锚点/进度/排练流水线、常见疑问）。改 PPT 相关代码前先读。

The original `docs/` directory (architecture, api-reference, development, deployment, migration-guide, voiceprint-training, html-presentation-guide, recording-guide) and root docs were lost in the 2026-09-10 workspace deletion — see the warning above. Surviving docs: `AGENTS.md` (this file), `docs/ppt-control.md`, code comments, `models/README.md`, `deploy/README.md` (nginx topology + cert generation), and `tests/diagnostic/README.md` (diagnostics guide; note its `cd D:\HongWai\hongwai` example path is stale — diagnostics self-bootstrap, any cwd works).

新开发启动使用 `C:/hongwai-next-tools/python-env/python.exe`；启动器默认禁用模型预加载并关闭自动录音。真实无设备启动验证：`python -m scripts.h0_startup_smoke`。`HONGWAI_PRELOAD_MODELS=1` 可恢复模型启动加载，执行前确认旧服务与 GPU 资源安排。

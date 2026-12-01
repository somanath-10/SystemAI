# Build and Run

## 1. Python runtime

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e '.[browser,dev]'
systemai doctor
pytest
```

## 2. Run diagnosis CLI

```bash
systemai diagnose /absolute/path/to/project
```

The CLI pauses and prints the canonical approval summary for consequential actions.

Noninteractive runs stop at approval rather than auto-approve:

```bash
systemai diagnose /path/to/project --non-interactive
```

## 3. Local API

```bash
systemai-api
```

Routes:

- `GET /health`
- `GET /capabilities`
- `GET /browser/status`
- `GET /desktop/status`
- `POST /tasks/browser`
- `POST /tasks/desktop`
- `POST /tasks/desktop-observation`
- `POST /tasks/developer-diagnosis`
- `GET /tasks/{task_id}`
- `POST /tasks/{task_id}/approval`
- `POST /tasks/{task_id}/pause`
- `POST /tasks/{task_id}/resume`
- `POST /tasks/{task_id}/take-control`
- `POST /tasks/{task_id}/cancel`
- `GET /approvals/{approval_id}`
- `GET /events`

### Authenticated Unix IPC

The default `tcp` transport is for development and binds to loopback. On macOS and Linux, set `SYSTEMAI_API_TRANSPORT=unix` and point `SYSTEMAI_SIGNER_BINARY` at an absolute, trusted executable built with `cargo build --locked --release --manifest-path native/security-kernel/Cargo.toml`. The core API creates `api.sock` in the owner-only runtime data directory. Socket permissions are `0600`. Requests, including readiness and health, require the local access key.

`make dev` configures the UI automatically. A separately built WebView can use `VITE_SYSTEMAI_API=http://127.0.0.1:8787/api` with the bridge running in Unix mode. The browser-facing bridge uses a loopback listener and forwards only workspace routes. Media credentials grant no API access.

The Rust signer generates a key in memory for each runtime launch. It takes typed issuance requests through an inherited socket pair and provides only public verification material and short-lived capability tokens. Python policy makes the authorization decision. Executors verify the signed capability before acting. Unix mode requires the signer at startup and fails closed if the worker is lost. The boundary assumes a trusted local OS account and orchestrator. Windows named pipes and Apple distribution signing remain release work.

## 4. Command Center

```bash
cd apps/desktop/ui
npm install
npm run dev
```

Configure `VITE_SYSTEMAI_API` if the API is not on `http://127.0.0.1:8765`.
The Vite UI uses port `5802`, not `5173`.

To enable V2 browser actions, copy `.env.example` to ignored `.env`, enable the browser, select an installed Chrome channel, and set exact allowed origins. No cloud API key is required for the deterministic workflow. Desktop actions additionally require the signed CuaDriver.app and user-granted macOS permissions; status reports unavailable until both are ready.

## 5. Rust Security Kernel

On a Rust-enabled host:

```bash
cd native/security-kernel
cargo test
cargo build --release
```

## 6. Acceptance demo

```bash
python scripts/run_acceptance.py
```

This creates a temporary project, creates a deliberate port conflict, lets the runtime diagnose it, approves the exact repair in the test harness, starts the intended app and verifies its health.

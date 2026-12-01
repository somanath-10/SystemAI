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

### Authenticated local IPC

The default `tcp` transport binds to loopback for development. Build the authority with `cargo build --locked --release --manifest-path native/security-kernel/Cargo.toml` and set `SYSTEMAI_SIGNER_BINARY` to the absolute path of the trusted executable in `native/security-kernel/target/release` (`systemai-security-kernel.exe` on Windows).

| OS | `SYSTEMAI_API_TRANSPORT` | Core API endpoint |
| --- | --- | --- |
| macOS and Linux | `unix` | `api.sock` in the private runtime directory, with mode `0600` |
| Windows | `pipe` | A randomized local named pipe with a current-user DACL, discovered through `api-pipe` in the private runtime directory |

All core API requests, including readiness and health, require the local access key. Windows pipes reject remote clients.

`npm --prefix jarvis-main start` configures the UI automatically. On Windows, create the Python environment with `python -m venv .venv` and install the project with `.venv\Scripts\python.exe -m pip install -e '.[dev,browser]'`. A separately built WebView can use `VITE_SYSTEMAI_API=http://127.0.0.1:8787/api` with the bridge running in IPC mode. The browser-facing bridge uses a loopback listener and forwards only workspace routes. Media credentials grant no API access.

The Rust authority generates an in-memory key on each launch. It receives typed action and task context over inherited anonymous pipes, evaluates policy, and checks any required approval against the SQLite record and exact action hash before signing. Executors independently verify the short-lived, single-use capability before acting. IPC mode requires the Rust authority at startup and fails closed if the worker is lost. The boundary assumes a trusted local OS account and orchestrator.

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

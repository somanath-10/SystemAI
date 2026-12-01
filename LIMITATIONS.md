# SystemAI Known Limitations

This file is intentionally explicit so the codebase is not confused with the final universal SystemAI vision.

## Rust kernel execution

Unix IPC mode uses an isolated Rust signing process. The Python kernel still evaluates canonical policy and approvals. Windows named pipes and moving policy enforcement into Rust remain open. The browser-facing bridge still uses authenticated loopback HTTP.

## Desktop

Application observation and Calculator launch have been verified with Cua Driver 0.70.2 through signed SystemAI tasks. Window inspection, clicks and value changes need a desktop session with Accessibility granted. Screen capture also needs Screen Recording.

## Browser

Navigation, observation, click, fill, download and upload have passed with installed Chrome and a dedicated profile. Secret Broker integration and repair-on-drift remain open.

## Sandbox

Sandbox commands run in Docker with networking disabled. The executor fails closed when isolation is unavailable. Local diagnosis and the default test suite can run without Docker. The hosted sandbox workflow exercises actual container execution.

## Planner

SystemAI uses the deterministic developer-diagnosis planner. A frontier structured planner adapter exists in earlier code but is not required for acceptance and was not live-API tested here.

## Local models and cloud calls

Local inference and embeddings require a running Ollama instance with the configured models. Cloud provider integration is covered with mocked responses. Live calls require provider credentials and configured rates and task budgets.

## Skills

Skill registry foundations from older code remain, but provenance-qualified/signed skill compilation is V3.

## Monitoring, voice and multi-device

Process monitoring supports alerts. Voice requires live microphone and playback validation. Multi-device execution remains on the roadmap.

## macOS distribution

The ad-hoc signed app has been built, copied from a DMG and opened against the local API and bridge. Developer ID signing and notarization still require Apple credentials. The app bundle uses separately running local services.

## Cross-platform

Core contracts are platform neutral; Windows/Linux are not considered production complete.

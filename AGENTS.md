# AGENTS.md - typewhisper-openai-bridge

> **OUTPUT LANGUAGE:** Russian
> **SCOPE:** Local OpenAI-compatible STT HTTP bridge (`127.0.0.1:8979`) forwarding `/v1/audio/transcriptions` to local TypeWhisper HTTP API (`%LOCALAPPDATA%\TypeWhisper-WinUI\api-discovery.json`).

## STRICT PROHIBITIONS
- NEVER add third-party pip dependencies; keep `bridge.py` and tests strictly Python 3.10+ stdlib only (do NOT use removed `cgi` module).
- NEVER hardcode personal usernames, drive letters, or machine-specific paths in code, scripts, or docs.
- NEVER bind the HTTP server to `0.0.0.0` or non-loopback interfaces by default; default host MUST stay `127.0.0.1`.
- NEVER log Bearer tokens or raw audio payloads.
- NEVER hardcode TypeWhisper Bearer tokens; always read TypeWhisper `api-discovery.json` dynamically per request (`%LOCALAPPDATA%\TypeWhisper-WinUI\api-discovery.json` on Windows, `~/Library/Application Support/TypeWhisper/api-discovery.json` on macOS).
- NEVER push to GitHub or create remotes without explicit user confirmation.
- NEVER use Unicode dashes (`U+2014` / `U+2013`); use ASCII `-` only.

## Architecture
- `bridge.py`: `ThreadingHTTPServer` on `127.0.0.1:8979` (`TW_BRIDGE_HOST`, `TW_BRIDGE_PORT`, `TW_DISCOVERY_PATH`, `TW_BRIDGE_LOG_PATH`).
  - `GET /health`: validates discovery file and proxies TypeWhisper `GET /v1/status` (`200` ready, `503` degraded).
  - `GET /v1/models`, `GET /models`: returns OpenAI model list with `typewhisper` active-model alias plus models from TypeWhisper `GET /v1/models` when reachable.
  - `POST /v1/audio/transcriptions`, `POST /audio/transcriptions`: parses `multipart/form-data` (Content-Length and chunked), forwards to TypeWhisper `POST /v1/transcribe` with `response_format=json`.
  - Model alias omission: `""`, `"typewhisper"`, `"active"`, `"default"`, `"whisper-1"` are omitted so TypeWhisper uses its UI-selected model.
  - Language handling: empty and `"auto"` are omitted; explicit codes (e.g. `"ru"`) are forwarded.
  - Prompt fallback: forwards non-empty `prompt`, automatically retries once without `prompt` if TypeWhisper replies HTTP 400 `"Unsupported request option."`.
  - Output formats: `json` (`{"text": "..."}`), `text` (`text/plain`), `verbose_json` (mapped from TypeWhisper JSON metadata).
- `install.ps1` / `uninstall.ps1` / `status.ps1`: Windows Scheduled Task (`TypeWhisperOpenAIBridge`) running `pythonw.exe bridge.py` at logon.
- Docs: `README.md` (EN, default for GitHub) and `README.ru.md` (RU).

## Verification Commands
- Unit tests: `python -m unittest discover -s tests -v`
- Status check: `pwsh -NoProfile -File .\status.ps1`

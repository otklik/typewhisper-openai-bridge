# typewhisper-openai-bridge

[Русская версия (Russian)](README.ru.md)

A lightweight local OpenAI-compatible Speech-to-Text (STT) HTTP bridge (`127.0.0.1:8979`) that accepts standard `POST /v1/audio/transcriptions` requests (from **Orca** or any other OpenAI-compatible STT client) and forwards them to the local **TypeWhisper** HTTP API (`POST /v1/transcribe`).

Use any local model installed in TypeWhisper (such as **Qwen3-ASR**, **GigaAM**, **Whisper Local**, or **Parakeet**) directly inside Orca's native voice dictation or third-party OpenAI STT clients.

Built with **Python 3.10+ standard library only** (zero `pip` dependencies).

## Features

- Loopback-only by default (`127.0.0.1:8979`), with `Host` header validation against DNS rebinding and CORS disabled by default (opt-in via `--cors-origin` / `TW_BRIDGE_CORS_ORIGIN`).
- Cross-platform dynamic lookup of TypeWhisper's `api-discovery.json` on every request (loopback-validated):
  - Windows: `%LOCALAPPDATA%\TypeWhisper-WinUI\api-discovery.json`
  - macOS: `~/Library/Application Support/TypeWhisper/api-discovery.json`
  - Linux / XDG: `$XDG_DATA_HOME/TypeWhisper/api-discovery.json`
  - Bearer token rotation on TypeWhisper restarts is picked up automatically with no bridge restart.
- Endpoints:
  - `GET /health` - checks discovery file availability and TypeWhisper `/v1/status` (`200` or `503`).
  - `GET /v1/models` and `GET /models` - OpenAI-style model list (`typewhisper` active-model alias plus models reported by TypeWhisper).
  - `POST /v1/audio/transcriptions` and `POST /audio/transcriptions` - OpenAI-compatible speech transcription (`multipart/form-data`, including `Transfer-Encoding: chunked`).
- Active-model aliasing: `""`, `"typewhisper"`, `"active"`, `"default"`, and `"whisper-1"` omit the `model` field so TypeWhisper always uses whichever model is currently selected in the TypeWhisper UI. Explicit model IDs (e.g. `qwen3-asr-0.6b-int8`, `gigaam-v3-e2e-rnnt`) are forwarded as-is.
- Language handling: empty values and `"auto"` are omitted; explicit language codes (e.g. `"ru"`, `"en"`) are forwarded.
- Automatic `prompt` fallback: if a TypeWhisper engine rejects `prompt` with `HTTP 400 ("Unsupported request option.")`, the bridge automatically retries once without `prompt`.
- Response formats: `json` (`{"text": "..."}`), `text` (`text/plain; charset=utf-8`), and `verbose_json`.
- Rotating file logs (1 MiB x 2 backups) with zero Bearer tokens or audio payloads logged.

## Requirements

- Python 3.10+ (on Windows, `pythonw.exe` or `pyw.exe` is used for hidden background autostart).
- TypeWhisper with its local HTTP API enabled:
  - In TypeWhisper UI: `Settings -> Advanced -> API server -> Enable HTTP API`
  - Or in Windows config (`%LOCALAPPDATA%\TypeWhisper-WinUI\http-api.json`): `"Enabled": true`.

## Quick Start

### 1. Get the code

```bash
git clone https://github.com/otklik/typewhisper-openai-bridge.git
cd typewhisper-openai-bridge
```

(Or download and extract the repository ZIP from GitHub.)

### 2. Run the bridge

#### Windows (background autostart via Task Scheduler)

Works in both built-in Windows PowerShell 5.1 and PowerShell 7 (`pwsh`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

Check task, process, TypeWhisper API, and bridge `/health`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\status.ps1
```

Stop the bridge and remove the scheduled task:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall.ps1
```

#### macOS / Linux

Foreground (with console logs):

```bash
python3 ./bridge.py --console
```

Simple background run:

```bash
nohup python3 ./bridge.py >/dev/null 2>&1 &
```

## Orca Setup

Open `Settings -> Voice -> OpenAI-compatible provider`:

- **Base URL:** `http://127.0.0.1:8979/v1`
- **Model:** `typewhisper` (always follows the active model in TypeWhisper; or pass an explicit model ID such as `qwen3-asr-0.6b-int8`)
- **API Key:** leave empty (the bridge authenticates to TypeWhisper using `api-discovery.json`)
- **Language:** leave `auto` / empty, or match your active TypeWhisper model (for example `ru` for Russian-only GigaAM)

## Configuration (CLI flags & environment variables)

| CLI flag | Env variable | Default | Description |
| --- | --- | --- | --- |
| `--host` | `TW_BRIDGE_HOST` | `127.0.0.1` | Bind address |
| `--port` | `TW_BRIDGE_PORT` | `8979` | Bind port (`1..65535`) |
| `--discovery-path` | `TW_DISCOVERY_PATH` | OS default | Path to TypeWhisper `api-discovery.json` |
| `--log-path` | `TW_BRIDGE_LOG_PATH` | OS default | Path to rotating log file |
| `--max-body-bytes` | `TW_BRIDGE_MAX_BODY_BYTES` | `67108864` | Max upload size (64 MiB) |
| `--cors-origin` | `TW_BRIDGE_CORS_ORIGIN` | *(disabled)* | Explicit `Access-Control-Allow-Origin` value if browser CORS is needed |
| `--console` | - | `false` | Mirror logs to stderr |

Default log locations:
- Windows: `%LOCALAPPDATA%\typewhisper-openai-bridge\bridge.log`
- macOS: `~/Library/Logs/typewhisper-openai-bridge/bridge.log`
- Linux: `$XDG_STATE_HOME/typewhisper-openai-bridge/bridge.log`

## Troubleshooting

- **`HTTP 503` / `typewhisper_discovery_missing`:** TypeWhisper is not running or its HTTP API is disabled. Open TypeWhisper -> `Settings -> Advanced -> API server -> Enable HTTP API`, then restart TypeWhisper.
- **`HTTP 503` / `typewhisper_unreachable`:** TypeWhisper closed or restarted on a different port. Re-check `status.ps1` or `curl http://127.0.0.1:8979/health`.
- **`HTTP 422` on transcription:** The active TypeWhisper model does not support the requested `language` (for example, sending `language=en` while Russian-only GigaAM v3 is active). Set `Language` to `auto` or a supported language.
- **Port `8979` already in use:** Run `install.ps1 -BridgePort 8980` (Windows) or `python3 ./bridge.py --port 8980` and update the Base URL in Orca.
- **PowerShell script blocked on Windows:** Use `powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1`.
- **Inspecting logs:** Check `bridge.log` at the OS log path above or run `python3 ./bridge.py --console`.

## Testing

```bash
python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)

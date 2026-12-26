# typewhisper-openai-bridge

[English version](README.md)

Локальный OpenAI-совместимый STT-мост (`127.0.0.1:8979`), который принимает стандартные запросы `POST /v1/audio/transcriptions` (от **Orca** и любых других OpenAI-совместимых клиентов) и прозрачно перенаправляет их в локальный HTTP API **TypeWhisper** (`POST /v1/transcribe`).

Позволяет использовать любые локальные модели, установленные в TypeWhisper (например, **Qwen3-ASR**, **GigaAM**, **Whisper Local**, **Parakeet**), напрямую через встроенный голосовой ввод Orca и сторонних приложений.

Работает на стандартной библиотеке **Python 3.10+** (без `pip`-зависимостей).

## Возможности

- Привязка только к `127.0.0.1:8979` по умолчанию, проверка заголовка `Host` (защита от DNS rebinding) и отключённый по умолчанию CORS (включается явно через `--cors-origin` / `TW_BRIDGE_CORS_ORIGIN`).
- Кроссплатформенный автопоиск `api-discovery.json` на каждый запрос (с проверкой, что upstream находится на loopback):
  - Windows: `%LOCALAPPDATA%\TypeWhisper-WinUI\api-discovery.json`
  - macOS: `~/Library/Application Support/TypeWhisper/api-discovery.json`
  - Linux / XDG: `$XDG_DATA_HOME/TypeWhisper/api-discovery.json`
  - Смена Bearer-токена при перезапуске TypeWhisper подхватывается автоматически без перезапуска моста.
- Маршруты:
  - `GET /health` - проверка доступности `api-discovery.json` и статуса TypeWhisper (`200` или `503`).
  - `GET /v1/models` и `GET /models` - список моделей в формате OpenAI (`typewhisper` как алиас активной модели в TypeWhisper UI + модели из TypeWhisper).
  - `POST /v1/audio/transcriptions` и `POST /audio/transcriptions` - OpenAI-совместимое распознавание речи (`multipart/form-data`, включая `Transfer-Encoding: chunked`).
- Алиасы модели: `""`, `"typewhisper"`, `"active"`, `"default"`, `"whisper-1"` опускаются при запросе в TypeWhisper, чтобы всегда использовалась текущая выбранная модель в UI TypeWhisper. Явный ID модели (например, `qwen3-asr-0.6b-int8`, `gigaam-v3-e2e-rnnt`) передаётся напрямую.
- Обработка `language`: пустое значение и `"auto"` опускаются; явные коды (например, `"ru"`, `"en"`) пробрасываются в TypeWhisper.
- Обработка `prompt`: если движок TypeWhisper отклоняет `prompt` (`HTTP 400 "Unsupported request option."`), мост автоматически повторяет запрос без `prompt`.
- Форматы ответа: `json` (`{"text": "..."}`), `text` (`text/plain; charset=utf-8`), `verbose_json`.
- Ротация логов (1 МиБ x 2 копии) без записи Bearer-токенов и аудиоданных.

## Требования

- Python 3.10+ (на Windows для скрытого фонового автозапуска нужен `pythonw.exe` или `pyw.exe`).
- TypeWhisper с включённым локальным HTTP API:
  - В интерфейсе TypeWhisper: `Settings -> Advanced -> API server -> Enable HTTP API`
  - Или в конфиге Windows (`%LOCALAPPDATA%\TypeWhisper-WinUI\http-api.json`): `"Enabled": true`.

## Быстрый старт

### 1. Скачайте проект

```bash
git clone https://github.com/otklik/typewhisper-openai-bridge.git
cd typewhisper-openai-bridge
```

(Либо скачайте и распакуйте ZIP-архив репозитория с GitHub.)

### 2. Запустите мост

#### Windows (фоновый автозапуск через Планировщик заданий)

Работает и во встроенном Windows PowerShell 5.1, и в PowerShell 7 (`pwsh`):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

Проверка состояния (задача, процесс, TypeWhisper API и `/health` моста):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\status.ps1
```

Остановка и удаление автозапуска:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\uninstall.ps1
```

#### macOS / Linux

В консоли (с выводом логов):

```bash
python3 ./bridge.py --console
```

Простой фоновый запуск:

```bash
nohup python3 ./bridge.py >/dev/null 2>&1 &
```

## Настройка в Orca

Откройте `Settings -> Voice -> OpenAI-compatible provider`:

- **Base URL:** `http://127.0.0.1:8979/v1`
- **Model:** `typewhisper` (всегда следует за активной моделью в TypeWhisper; либо укажите явный ID модели, например `qwen3-asr-0.6b-int8`)
- **API Key:** оставьте пустым (мост сам подставляет локальный токен TypeWhisper из `api-discovery.json`)
- **Language:** оставьте `auto` / пустым, либо укажите язык модели (например, `ru` для GigaAM)

## Конфигурация (флаги CLI и переменные среды)

| Флаг CLI | Переменная среды | По умолчанию | Описание |
| --- | --- | --- | --- |
| `--host` | `TW_BRIDGE_HOST` | `127.0.0.1` | Адрес прослушивания |
| `--port` | `TW_BRIDGE_PORT` | `8979` | Порт (`1..65535`) |
| `--discovery-path` | `TW_DISCOVERY_PATH` | Путь ОС | Путь к `api-discovery.json` TypeWhisper |
| `--log-path` | `TW_BRIDGE_LOG_PATH` | Путь ОС | Путь к файлу логов |
| `--max-body-bytes` | `TW_BRIDGE_MAX_BODY_BYTES` | `67108864` | Лимит тела запроса (64 МиБ) |
| `--cors-origin` | `TW_BRIDGE_CORS_ORIGIN` | *(выключен)* | Явный `Access-Control-Allow-Origin`, если нужен доступ из браузера |
| `--console` | - | `false` | Дублировать логи в stderr |

Расположение логов по умолчанию:
- Windows: `%LOCALAPPDATA%\typewhisper-openai-bridge\bridge.log`
- macOS: `~/Library/Logs/typewhisper-openai-bridge/bridge.log`
- Linux: `$XDG_STATE_HOME/typewhisper-openai-bridge/bridge.log`

## Устранение неполадок

- **`HTTP 503` / `typewhisper_discovery_missing`:** TypeWhisper не запущен или выключен HTTP API. Включите `Settings -> Advanced -> API server -> Enable HTTP API` и перезапустите TypeWhisper.
- **`HTTP 503` / `typewhisper_unreachable`:** TypeWhisper закрыт или сменил порт. Проверьте `status.ps1` или `curl http://127.0.0.1:8979/health`.
- **`HTTP 422` при распознавании:** активная модель TypeWhisper не поддерживает переданный язык (например, `language=en` при активной русскоязычной GigaAM v3). Поставьте `Language = auto` или подходящий язык.
- **Порт `8979` занят:** укажите другой порт через `install.ps1 -BridgePort 8980` (Windows) или `python3 ./bridge.py --port 8980` и обновите Base URL в Orca.
- **PowerShell блокирует запуск скрипта:** запускайте с флагом `-ExecutionPolicy Bypass`.
- **Диагностика:** смотрите `bridge.log` по пути выше или запустите `python3 ./bridge.py --console`.

## Тестирование

```bash
python -m unittest discover -s tests -v
```

## Лицензия

[MIT](LICENSE)

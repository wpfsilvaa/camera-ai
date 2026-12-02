# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

**Casa Presente**: monitoramento de presença 100% local (câmera → YOLO26 → reconhecimento facial → avisos por WhatsApp/push → tela "totem" no notebook da cozinha). Documentação e UI em pt-br; mantenha esse idioma em textos de interface, mensagens, comentários e commits.

## Comandos

```bash
# Setup (ou ./scripts/install-server.sh, instalação guiada)
python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/download_models.py    # YOLO26n, YuNet, SFace, ReID (SHA-256)
npm ci && cp .env.example .env

./start.sh                                     # sobe gateway Node (whatsapp/server.mjs) + app Python (python -m app.run), :8000

# Testes
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests -p "test_*.py"
PYTHONPATH=. .venv/bin/python -m unittest tests.test_falls                      # um módulo
PYTHONPATH=. .venv/bin/python -m unittest tests.test_falls.FallTests.test_torso_direction   # um teste
npm test                                       # gateway WhatsApp (node --test whatsapp/*.test.mjs)
npm run test:ui                                # smoke tests Playwright; cada um sobe um tests/*_ui_server.py com dados temporários
node tests/<nome>-ui-smoke.mjs                 # um smoke de UI

# Dados de demonstração (sem dados reais)
CAMERA_DATA_DIR=/tmp/casa-demo .venv/bin/python scripts/demo_seed.py
CAMERA_DATA_DIR=/tmp/casa-demo DASHBOARD_PASSWORD= PORT=8010 .venv/bin/python -m app.run
```

Não há linter/build configurado. Os testes `gateway-smoke`, `live-smoke` e `live-video-ui-smoke` usam serviços reais e ficam fora de `test:ui`. `tests/*_pipeline.py`, `*_replay.py` e `*_benchmark.py` são scripts manuais, não testes unittest.

## Arquitetura

**Processos.** Um único processo Python (FastAPI/uvicorn, `workers=1` obrigatório: câmeras, filas e estado vivem em memória) + um gateway Node (Baileys/WhatsApp, `WA_URL` = `127.0.0.1:$WA_PORT`) + o agente do notebook (`notebook/monitor.py`, stdlib pura, roda em *outra* máquina). Só pode haver uma instância (`start.sh` usa flock e detecta o serviço systemd). Dados em `./data` (ou `CAMERA_DATA_DIR`): `history.sqlite3`, `settings.json`, rostos, clipes, sessão do WhatsApp.

**Composição em `app/main.py`.** É o ponto de ligação: instancia no nível do módulo `Database`, `Recognition`, `CameraManager`, `Alerts`, `Jobs`, `NotebookMonitor`, `Push` etc. e conecta-os por *callbacks/listas de handlers* (`cameras.fall_handler = alerts.fall`, `alerts.listeners.append(push.notify)`, `cameras.presence_handler`…). Para entender um fluxo de evento, siga esses handlers em vez de procurar imports. Rotas maiores ficam em `app/routes/*` (módulos finos); `app/services.py::call_service` traduz `KeyError→404`, `ValueError→409`, `RuntimeError→503`, então a lógica de domínio levanta essas exceções em vez de `HTTPException`.

**Pipeline por câmera.** `CameraManager` mantém um `CameraWorker` (`app/camera.py`, uma thread por câmera) por câmera (`'main'` + extras). Cada worker: captura (OpenCV, RTSP ou V4L2 em `sources.py`) → detecção de movimento → YOLO26 (`detectors.py`: n/s/m/l × PyTorch/ONNX/OpenVINO/INT8, escolhido por câmera) → tracking ByteTrack (`tracking.py`) → rosto YuNet+SFace e memória corporal ReID (`recognition.py`, `faces.py`, `body.py`) → `presence.py` abre/fecha registros → `recorder.py` grava MP4 só durante a presença. Módulos de regras acoplados ao worker: `falls.py`/`fall_verify.py` (queda por keypoints de pose; confirmação opcional por VLM local via `LFM_DIR`), `restricted.py`/`zones.py`, `street.py`, `image_auto.py`/`image_controls.py` (perfis de imagem da câmera USB), `focus.py`. O worker expõe `on_*` callbacks que o `CameraManager` repassa aos handlers do `main.py`.

**Configuração.** `app/config.py`: `Config` persiste `settings.json` (pydantic `Settings`; `CameraSettings` por câmera + `ExtraCamera`). `CameraConfigView` dá a cada worker uma visão da config da sua câmera. Campos novos precisam de default/validação pydantic para não quebrar `settings.json` existente.

**Totem (notebook da cozinha).** `notebook/monitor.py` serve a tela (`notebook/kiosk/`, HTML/JS puro) só em 127.0.0.1 e expõe `/status` ao painel com token compartilhado (`app/notebook.py`, `NotebookMonitor`). O painel envia recados, fotos, lembretes, avatares e comandos ao monitor; `pacing.py` decide saudação, modo noturno/vigia. O notebook também roda MediaMTX (`notebook/mediamtx.yml`, renderizado por `scripts/render_mediamtx.py`) para publicar a câmera USB por RTSP. Guia: `docs/totem.md`.

**Frontend.** `static/` é JS/CSS vanilla sem build (um arquivo por área: `home.js`, `messages.js`, …), service worker `static/sw.js` (PWA/push). Rotas públicas sem login são listadas em `main.py` (~linha 276); adicionar um asset exigido pela tela de login exige incluí-lo ali. Autenticação/perfis (administrador × família, somente leitura) em `auth.py`/`restricted.py` e nas rotas.

**Jobs/avisos.** `jobs.py` roda tarefas periódicas (backup, limpeza, sugestões de aprendizado, inatividade, bateria do notebook); `alerts.py` centraliza alertas (WhatsApp via gateway, push via `push.py`, horário de silêncio).

## Convenções do repositório

- Código e UI não usam framework de frontend nem bundler; testes de UI dependem dos servidores de fixture `tests/*_ui_server.py` (banco temporário via `CAMERA_DATA_DIR`).
- Nunca versionar `data/`, `.env`, `*.pt`, `*.onnx` nem `data.antes-migracao-*/` (contêm rostos, telefones e chaves); `.gitignore` já cobre.
- Mudanças que afetam distribuição/licença (YOLO é AGPL, Baileys não oficial, Open-Meteo gratuito só não comercial): ver `NOTICE` e `docs/licencas-e-venda.md`.
- Docs úteis: `docs/manual.md` (completo), `docs/totem.md`, `docs/cpu-capacity.md`, `docs/fall-verify.md`, `docs/c920-linux.md`, `docs/migracao-mediamtx.md`.

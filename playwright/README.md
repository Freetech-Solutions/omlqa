# Enjambre de agentes WebRTC

Levanta sesiones de agente en un OMniLeads, registra el webphone (micrófono falso de Chromium) y las deja abiertas hasta que se corta el proceso. Al salir hace logout por HTTP para que Django, Redis y Asterisk dejen al agente offline.

Hay dos formas de usarlo:

- **Un agente en el navegador de tu Mac:** `attend_dialer.py`
- **Decenas de agentes en Docker:** `docker-compose.yml` + `swarm_agents.py`

Los comandos de abajo se ejecutan desde este directorio:

```bash
cd components-git-repo/omlqa/playwright
```

## Un solo agente (en tu máquina)

Usa el virtualenv que ya está en `../.venv` (tiene Playwright y Chromium). El `python3` de Homebrew no sirve.

```bash
OML_ORIGIN=https://omnileads.sephir.tech \
OML_USERNAME=ag1 \
OML_PASSWORD=098098ZZZ \
../.venv/bin/python attend_dialer.py
```

`OML_ORIGIN` es la URL base del tenant, con `https://` y sin barra final. El script entra a `{OML_ORIGIN}/accounts/login/`.

Si no pasás variables, los valores por defecto son `https://omnileads.sephir.tech`, usuario `ag1` y la contraseña de QA. Ctrl+C hace logout y cierra el navegador.

## Enjambre en Docker

Hace falta Docker con Compose v2. La imagen ya trae Chromium; el contenedor corre `swarm_agents.py` en headless.

Compose lee las variables del entorno de tu shell o de un archivo `.env` en **este mismo directorio** (junto a `docker-compose.yml`). Ese `.env` no se commitea.

Ejemplo de `.env`:

```bash
OML_ORIGIN=https://omnileads.sephir.tech
OML_PASSWORD=098098ZZZ
AGENT_PREFIX=ag
AGENT_COUNT_1=50
LOGIN_CONCURRENCY=8
CONTEXTS_PER_BROWSER=8
```

También se pueden pasar en la misma línea, sin archivo:

```bash
OML_ORIGIN=https://omnileads.ejemplo.com OML_PASSWORD=secreto docker compose up
```

### 50 agentes (ag1–ag50)

Solo arranca el servicio `agent-swarm-1`:

```bash
docker compose up
```

Usuarios: `{AGENT_PREFIX}{n}` desde `AGENT_START_1` (default `1`) y `AGENT_COUNT_1` agentes (default `50`). Con los defaults eso es `ag1` … `ag50`. Todos comparten `OML_PASSWORD`.

### 100 agentes (ag1–ag100)

El segundo contenedor está en el profile `100` y no arranca solo. Cubre `ag51`–`ag100` (`AGENT_START_2=51`, `AGENT_COUNT_2=50`):

```bash
docker compose --profile 100 up
```

Cada contenedor es un proceso aparte. Para 100 agentes hacen falta los dos.

### Cortar y desloguear

`Ctrl+C` (o `docker compose down`) cierra Chromium y llama a `GET /agente/logout/` de cada agente que llegó a loguearse.

Si quedaron sesiones colgadas y no querés abrir navegadores:

```bash
docker compose run --rm agent-swarm-1 \
  python swarm_agents.py --logout-only --origin "$OML_ORIGIN" --start 1 --count 50
```

## Variables

| Variable | Default | Qué controla |
|---|---|---|
| `OML_ORIGIN` | `https://omnileads.sephir.tech` | URL base donde se registran los agentes |
| `OML_PASSWORD` | `098098ZZZ` | Contraseña de todos los agentes del rango |
| `AGENT_PREFIX` | `ag` | Prefijo del usuario (`ag` + número) |
| `AGENT_START_1` / `AGENT_COUNT_1` | `1` / `50` | Rango del primer contenedor |
| `AGENT_START_2` / `AGENT_COUNT_2` | `51` / `50` | Rango del segundo contenedor (profile `100`) |
| `CONTEXTS_PER_BROWSER` | `25` en el compose | Contextos WebRTC por proceso Chromium. Conviene `8` (y no más de `12`): el proceso se queda sin streams de micrófono cerca de 16 |
| `LOGIN_CONCURRENCY` | `8` | Logins simultáneos en la rampa inicial |

`swarm_agents.py` también acepta los mismos datos por argumentos (`--origin`, `--prefix`, `--start`, `--count`, `--password`) y un archivo `--users-file` con un usuario por línea, o `usuario:contraseña`. El compose no usa ese archivo: arma el rango con prefijo y número.

Los agentes tienen que existir en ese OMniLeads, con esa contraseña, y poder entrar a la consola (`#numberToCall`). El script espera a que el estado SIP diga Registrado / Registered antes de contar el agente como activo.

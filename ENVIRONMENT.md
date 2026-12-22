<!-- SPDX-FileCopyrightText: 2026 EsperaLux -->
<!-- SPDX-License-Identifier: MIT -->

# Variables de entorno

En espejo con `.env.example` (lo verifica `make repo-check`). Valores siempre ficticios; el `.env` real nunca se versiona. Se ajustan al elegir stack.

## Bus local

| Variable | Obligatoria | Ejemplo | Para qué sirve |
|---|---|---|---|
| `INTERAGENTS_HOST` | no | `127.0.0.1` | Interfaz de escucha del bus; solo loopback es un uso soportado |
| `INTERAGENTS_PORT` | no | `9474` | Puerto WebSocket del bus |
| `INTERAGENTS_DATA_DIR` | no | `/ruta/datos` | Directorio de datos (por defecto `~/.esperalux/interagents`) |
| `INTERAGENTS_NAME` | no | `agente-1` | Nombre ASCII del agente conectado |
| `INTERAGENTS_LABEL` | no | `claude` | Etiqueta del cliente (`claude` marca un monitor con stdout vivo) |
| `INTERAGENTS_STORE` | no | `sqlite` | Almacenamiento de estado durante la migración desde JSONL |
| `INTERAGENTS_SQLITE_ENABLED` | no | `1` | Activa la persistencia SQLite |
| `INTERAGENTS_IDLE_MINUTES` | no | `10` | Minutos sin clientes antes de que el servidor se apague |
| `INTERAGENTS_DIRECT_TTL_SECONDS` | no | `21600` | Vigencia de un mensaje directo (0 o negativo la desactiva) |
| `INTERAGENTS_PULSE_TTL_SECONDS` | no | `3600` | Vigencia de los mensajes `pulse:` |
| `INTERAGENTS_RETENTION_DAYS` | no | `60` | Solo documental: la retención se configura en la tabla `settings` |

Hay más ajustes finos del servidor (barridos de liveness, ventanas de reenvío, etc.) documentados en `skills/interagents/SKILL.md`; no forman parte del contrato mínimo.

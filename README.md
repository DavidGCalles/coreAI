# coreAI

**Sustrato local-first de orquestación LLM sobre Model Context Protocol (MCP).** Todo on-premise y empaquetado en Docker: PostgreSQL como fuente de verdad relacional, Qdrant como memoria vectorial derivada, un gateway LiteLLM para el plano de modelos y un córtex asíncrono que procesa las tareas de fondo. Los clientes — IDEs, agentes, clientes de borde — *brotan* del sustrato a través de MCP.

> coreAI es un **sustrato, no un cerebro**: el gateway enruta, no piensa; la orquestación interactiva vive en el cliente de borde; coreAI garantiza persistencia, memoria unificada y procesamiento de fondo.

## Principios arquitectónicos

- **Local-first / on-premise** — sin dependencia de nube; la soberanía de datos es parte del diseño, no un añadido.
- **100 % Docker** — el stack completo se levanta con un `docker compose up -d`.
- **Toda interacción externa es vía MCP** — sin REST, sin WebSockets, sin UI propia: los clientes consumen tools.
- **Memoria unificada** — PostgreSQL (UUIDs, entidades/eventos/relaciones) es la fuente de verdad; Qdrant contiene vectores derivados: nunca texto sin respaldo relacional.
- **Ingesta unificada (ADR-005)** — una única apertura de escritura, `coreai_dispatch_task`: las escrituras son eventos que el córtex procesa en asíncrono; las lecturas síncronas acotadas (`coreai_search_context` + `coreai_search_image`, read-only) son la única otra apertura, más la excepción declarada y acotada del registro runtime de entidades (`coreai_register_entity`, ADR-012-A D7: `entities` es gobernanza de despliegue, no memory layer).
- **Contratos de tarea (ADR-006)** — cada tipo de tarea despachable lleva contrato formal registrado: *sin contrato no hay despacho*.
- **Memoria multimodal acotada (ADR-007)** — la ingesta de imagen va por la event lane como toda escritura (tarea `vectorize_image_event` con contrato ADR-006); sus vectores viven en una colección Qdrant propia (jina-clip-v2, 1024 dims) garantizada al arranque de worker y core-mcp (BUG-011, #107).
- **Córtex asíncrono sin broker** — cola de tareas sobre PostgreSQL con `SELECT ... FOR UPDATE SKIP LOCKED`.

## Arquitectura

```mermaid
flowchart LR
    CLIENT["Cliente de borde<br/>(Cline / IDE / agente)"]
    subgraph DOCKER["coreAI · docker compose"]
        MCP["Frontera MCP<br/>(STDIO por exec · Streamable HTTP :8000)"]
        PG[("PostgreSQL<br/>fuente de verdad + cola de tareas")]
        WORKER["Worker · Córtex Asíncrono"]
        QDRANT[("Qdrant<br/>vectores derivados")]
        INFINITY["Infinity · embeddings<br/>texto (e5 · NLI) · visión (jina-clip-v2)"]
        LITELLM["Gateway LiteLLM :4000"]
        LLM["LLM local (LM Studio)"]
    end
    CLIENT -- "tools/call · dispatch · consulta de estado" --> MCP
    MCP -- "task PENDING" --> PG
    WORKER -- "claim (SKIP LOCKED)" --> PG
    WORKER -- "evento + memoria" --> PG
    WORKER -- "embedding (texto · imagen)" --> INFINITY
    WORKER -- "upsert vector" --> QDRANT
    WORKER -- "LLM (consolidación)" --> LITELLM
    LITELLM --> LLM
    CLIENT -- "chat (API OpenAI-compatible)" --> LITELLM
```

| Servicio | Contenedor | Puerto | Función |
|---|---|---|---|
| postgres | `coreai_postgres` | 5432 | Fuente de verdad relacional + cola de tareas (`pgvector/pgvector:pg15`) |
| qdrant | `coreai_qdrant` | 6333 | Memoria vectorial derivada (colecciones por dominio; colección de imagen propia — ADR-007) |
| litellm | `coreai_litellm` | 4000 | Gateway OpenAI-compatible: enrutado de modelos, logs y métricas |
| infinity | `coreai_infinity` | 8080 | Embeddings locales servidos desde `/data`: texto (`e5-small`), NLI (DeBERTa-v3) e imagen (`jina-clip-v2`, ADR-007) |
| core-mcp | `coreai_mcp` | 8000 | Frontera MCP: el service sirve streamable HTTP (red interna + host); STDIO sigue siendo un proceso por `docker exec -i` (patrón IDE) |
| worker-node | `coreai_worker` | — | Córtex asíncrono: reclama tareas y ejecuta los handlers |
| adminer | `coreai_adminer` | 8081 | Administración de la base de datos |
| loki / prometheus / grafana | `coreai_loki` / `coreai_prometheus` / `coreai_grafana` | 3100 (solo loopback) / — / 3000 | Observabilidad: logs, métricas y dashboards |

## Arranque rápido

```bash
# 1. Variables de entorno
cp .envExample .env    # revisa POSTGRES_URL y credenciales

# 2. Stack completo
docker compose up -d

# 3. Tests (requieren la BD de test: el conftest aborta si la URL no apunta a coreai_test_db)
pytest
```

> El esquema relacional (los 4 enums + las tablas) se autogestiona al arranque de `core-mcp` (BUG-010): tras un `docker compose down -v`, el primer `docker compose up` ya procesa un dispatch sin pasos manuales. `scripts/db/` sigue vetado (legacy desincronizado).
>
> **Regla de esquema aditivo (ADR-011):** los modelos ORM son la única fuente de verdad del esquema; no hay migraciones (Alembic queda fuera del repo) y el bootstrap garantiza al arranque las tablas, columnas y valores de enum que falten. El esquema evoluciona solo de forma aditiva: sin DROP, renombres ni cambios de tipo salvo ADR explícito con script one-shot documentado; toda columna nueva es nullable o lleva default.
>
> **Topología vectorial y titularidad al arranque (BUG-011 #107 + ADR-012-005):** la garantía no es solo relacional: worker y core-mcp garantizan al boot la topología vectorial (`ensure_collections` — las colecciones Qdrant se crean o validan, con el 409 de carrera entre procesos tratado como señal idempotente) y la titularidad de los históricos (`ensure_owners` — los puntos sin `owner` se sellan a `system_default` en el propio arranque, regla D1 del ADR-012).

> **Entidades declarativas (ADR-012-001):** las identidades del inquilino viven en `data/entities/entities.yaml` (volumen de datos, fuera del repo; referencia en `src/config/entities.example.yaml`). El bootstrap garantiza al arranque las entidades del fichero más un `system_default` implícito, con `INSERT ... ON CONFLICT (slug) DO NOTHING`: idempotente y aditivo — la tabla jamás se recorta. Fichero ausente o vacío: arranque normal con solo `system_default`; malformado: error de arranque determinista (fichero y razón, sin backoff). Solo la ruta viaja por env (`ENTITIES_FILE`); el contenido de entidades jamás viaja por env. Desde el addendum ADR-012-A (#126) también hay alta runtime gobernada: `coreai_register_entity` (D7/D8/D9) — solo despachantes con `can_register: true` en el YAML, colisión de slug determinista con catálogo inline, `origin='runtime'` sellado y sin heredar el flag (ADR-012-A-001/002, #127/#128).

> **Volumen de datos e inbox (ADR-010-001):** `core-mcp` y `worker-node` montan el volumen de datos completo (`./data:/data`, mismo punto de montaje dentro y fuera, convención idéntica en host y contenedor) como vía general de captura de archivos del ADR-010 (#93). El inbox de documentos es `data/inbox/<id>.<ext>`, garantizado al arranque por el one-shot `permisos-volumenes` (la imagen core corre como root: mkdir basta como alineación de UID). `litellm` e `infinity` no leen el volumen (solo config y modelos propios); ni `postgres` ni `qdrant` lo necesitan.

**Prerrequisitos:**
- Docker + Docker Compose.
- Modelos: Infinity sirve embeddings de texto e imagen desde `/data` (ver `scripts/prepare_model.py` — el kit CLIP de visión lo prepara `scripts/prepare_clip_kit.py`); el chat apunta al gateway LiteLLM (`:4000`, config en `src/config/litellm_config.edge.yaml`), que enruta hacia tu modelo local.

**Conectar un cliente MCP** (ej. Cline, `cline_mcp_settings.json`):

```json
{
  "mcpServers": {
    "coreai": {
      "command": "docker",
      "args": ["exec", "-i", "coreai_mcp", "python", "-m", "src.main"]
    },
    "coreai_http": {
      "url": "http://localhost:8000/mcp",
      "type": "streamableHttp"
    }
  }
}
```

> La `-i` es imprescindible: sin ella stdin no se conecta y el servidor muere de EOF (el cliente ve 0 tools).

## Superficie MCP actual

| Tool | Estado | Descripción |
|---|---|---|
| `coreai_dispatch_task` | ✅ Operativa | Única apertura de escritura: inyecta una tarea asíncrona (contrato del tipo obligatorio — ADR-006). Identidad en la frontera (ADR-012): `entity` opcional resuelta contra el registro del despliegue (declarada y no registrada = error determinista, la tarea no se crea); la respuesta devuelve siempre la `entity_id` resuelta y el `actor` opcional de trazabilidad; sin `entity`, `system_default` explícito. La sesión sigue auto-vivificándose si no se aporta ID. |
| `coreai_get_task` | ✅ Operativa | Consulta read-only del estado de una tarea (`task_id` → status + `error_trace`): la lectura write-then-read de la doctrina ADR-005. Respuesta pelada — el payload crudo nunca viaja. |
| `coreai_search_context` | ✅ Operativa | Lectura síncrona read-only (ADR-005-002): búsqueda semántica sobre TODAS las colecciones de texto, merge global por score y top_k tras el merge. Filtros opcionales de proyecto y `owner` (titularidad, ADR-012-005). Sin resultados sobre el umbral = no-match honesto. La consistencia con las ingestas es eventual. |
| `coreai_search_image` | ✅ Operativa | Lectura síncrona read-only (identify, ADR-007): similitud visual contra la colección de imágenes con embed efímero de consulta — la imagen de consulta nunca se persiste. Misma superficie de filtros que el recall de texto: proyecto, `owner` (simétrico, ADR-012-005), top_k y umbral de visión. |
| `coreai_list_tasks` | ✅ Operativa | Listado read-only por estado (4.4, #105): la DLQ lógica del sistema es el estado FAILED — cada ítem con retry_count, error_history y su edad, en FIFO y con límite (default 50, techo 200). |
| `coreai_retry_failed_task` | ✅ Operativa | Reinyección manual de una FAILED de la DLQ (4.4, #105): vuelve a PENDING con retry_count=0 y disponible ya; solo FAILED es reinyectable, error_history intacto. |
| `coreai_register_entity` | ✅ Operativa | Alta runtime gobernada de identidades (ADR-012-A, #126): única apertura síncrona de escritura de la frontera, acotada a `entities` (D7). Solo despachantes con flag `can_register` en el YAML (D8); read-your-writes — la frontera resuelve contra la tabla, la entidad nueva despacha de inmediato; colisión de slug = fallo determinista con catálogo inline (D9); nace con `origin='runtime'` y sin el flag. La memory layer sigue intacta (ADR-005). |

## Mapa del repositorio

```
src/
  config/        # litellm_config.edge.yaml, provisioning de Prometheus/Grafana, entities.example.yaml
  contracts/     # Registro central de contratos de tarea (ADR-006-001)
  db/            # SQLAlchemy: modelos, bootstrap del esquema al arranque (BUG-010), sesiones, entities_config
  repositories/  # Patrón repositorio: relacional (PostgreSQL) + vectorial (Qdrant)
  managers/      # TaskManager, HybridMemoryManager, LLMClient, ConfigManager
  mcp/tools/     # Superficie MCP: dispatch/get/list/retry de tareas + recall de texto e imagen + registro runtime de entidades
  mcp/resources/ # Contratos de tarea expuestos como MCP resources (ADR-006)
  schemas/       # Contratos Pydantic: tasks, memory, llm, recall, entities
  workers/       # Router del córtex: TASK_REGISTRY + handlers por tipo de tarea
  logging_config.py  # Configuración de logging
  main.py        # Frontera MCP: STDIO + streamable HTTP (--serving stdio|http|dual)
  worker.py      # Bucle del worker
docs/            # PRD, vision, moscow, roadmap (es/en) + adr/ + issues/ (épicas 1-4)
tests/           # Suite pytest (BD de test protegida por cortafuegos en conftest)
scripts/         # prepare_model (+ prepare_clip_kit), schedulers/crontab
```

> ⚠️ `scripts/db/` es material legacy desincronizado con los modelos actuales — no re-ejecutar contra una base de datos viva.

## Documentación

- **Producto:** [PRD (es)](docs/PRD_CoreAI_es.md) · [PRD (en)](docs/PRD_CoreAI_en.md) · [Vision Document (es)](docs/vision_document_es.md) · [Vision (en)](docs/vision_document_en.md) · [MoSCoW (es)](docs/moscow_es.md) · [MoSCoW (en)](docs/moscow_en.md) · [Roadmap](docs/roadmap.md)

**Decisiones de arquitectura (ADR):**

| ADR | Decisión |
|---|---|
| [001](docs/adr/001-added-entities.md) | Added Entities (única prosa en inglés — legado previo a la convención) |
| [002](docs/adr/002-removed-fallbacks.md) | Removed Fallbacks |
| [003](docs/adr/003-base-observability.md) | Base Observability |
| [004](docs/adr/004-mcp-tracer-bullet.md) | Tracer Bullet vía MCP (con post-mortem técnico) |
| [005](docs/adr/005-unified-ingestion-doctrine.md) | Doctrina de Ingesta Unificada — escrituras vía event lane; apertura síncrona read-only acotada: recall de texto e imagen (✅ implementado, 26 oct) |
| [006](docs/adr/006-mcp-contracts.md) | Contratos de Tarea MCP — validación síncrona en la frontera y exposición como resources (✅ implementado, 23 oct) |
| [007](docs/adr/007-multimodal-memory.md) | Memoria Multimodal — adopción anticipada y acotada (identificación visual, demo ELIOS) (✅ implementado, 23 oct) |
| [008](docs/adr/008-mcp-streamable-http.md) | Superficie MCP sobre Streamable HTTP — el mismo server sirve STDIO y streamable HTTP; service del compose en http (✅ implementado, 28 oct) |
| [009](docs/adr/009-memory-correction-surface.md) | Superficie de Corrección de la Memoria — el ciclo de vida de lo ya almacenado es del substrato: corrección de metadata por evento, sin re-embedding (✅ implementado, 3 nov) |
| 010 · [propuesta #93](https://github.com/DavidGCalles/coreAI/issues/93) | Ingesta de Documentos Completos y Recall Tipado — propuesta abierta, sin ADR aterrizado (addendum #110); el salto de numeración no es errata |
| [011](docs/adr/011-esquema-aditivo-bootstrap-idempotente.md) | Esquema Aditivo con Bootstrap Idempotente — los modelos ORM son la única fuente de verdad del esquema; Alembic fuera del repo; evolución solo aditiva garantizada al arranque (✅ implementado, 15 nov) |
| [012](docs/adr/012-identidad-y-visibilidad-en-la-frontera.md) | Identidad y Visibilidad en la Frontera — entidades declarativas gobernadas en el despliegue, resolución en la frontera con fallo determinista, actor en contexto y titularidad por registro; sin cerrar el RBAC posterior (✅ implementado, 26 nov: familia 001–005, PRs #119–#123, issues #112–#116 cerrados, E2E 5/5 en la VM); addendum ADR-012-A (registro runtime) Accepted 2 dic — PRs #130/#132 + ADR-012-A-003 (#129) |

## Estado del proyecto

En desarrollo activo. El **Epic 4: Córtex Asíncrono** (issue #26) está en main desde el 21 de octubre — el sustrato expone `coreai_dispatch_task` + `coreai_get_task` más el recall read-only síncrono (`coreai_search_context` + `coreai_search_image`, [ADR-005-002] #37, 26 oct: sweep por dominios, filtro por proyecto y embed efímero de consulta) — y el epic está cerrado (issues #26, #29 y #30 cerrados): la DLQ del 4.4 aterrizó con la #105 (`coreai_list_tasks` + `coreai_retry_failed_task`). El **ADR-006 (contratos de tarea)** y el **ADR-007 (memoria multimodal)** están implementados y validados E2E (23 oct): cuatro contratos registrados y publicados como resources (los tres originales más el amend de la ADR-009), y la tubería de imagen completa — dispatch → contrato → worker → gateway LiteLLM → colección `images` — viva en main.

Desde noviembre la frontera siguió creciendo: **ADR-011** (esquema aditivo con bootstrap idempotente, 15 nov), **BUG-011** (#107, topología vectorial garantizada al arranque en worker y core-mcp) y la **familia ADR-012 completa** (26 nov, PRs #119–#123): entidades declarativas, resolución de identidad en la frontera, actor de trazabilidad, titularidad por registro y filtro por `owner` en el recall; el **addendum ADR-012-A** cerró el registro runtime de entidades (2 dic: PRs #130 y #132; E2E + docs en ADR-012-A-003 #129). Quedan abiertos el BUG-006 (#69, consolidación por temática) y la propuesta ADR-010 (#93, ingesta de documentos); el RBAC posterior sigue sin decidirse (ADR-012).

---

*Convención del repo: prosa en español; cabeceras estructurales (Status, Context and Problem Statement, Decision Outcome, Consequences) en inglés; slugs de archivos en inglés.*

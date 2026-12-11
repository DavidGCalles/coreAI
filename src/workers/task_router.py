"""
Registry puro para enrutamiento de tareas del worker.

Este modulo implementa el patron Registry para evitar que las llamadas a MCP
inventen tipos de tareas inexistentes. La validacion se realiza en la puerta
de entrada usando Pydantic (src/schemas/tasks.py), y aqui centralizamos
todos los manejadores de tareas.
"""

import base64
import hashlib
import io
import logging
from typing import Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from src.db.models import Task, Session
from src.db.vector_db import get_qdrant_client
from src.schemas.tasks import TaskType
from src.schemas.llm import EmbeddingRequest, IMAGE_EMBEDDING_MODEL, TEXT_EMBEDDING_MODEL
from src.contracts import task_contract_registry
from src.contracts import registry as contracts_registry
from src.managers.memory_manager import HybridMemoryManager
from src.db.models import DomainType, Visibility

import uuid
from src.repositories.relational import EntityRepository, EventRepository, LLMAuditRepository, SessionRepository, TaskRepository
from src.repositories.vector import IMAGE_COLLECTION, VectorRepository
from src.managers.memory_manager import HybridMemoryManager
from src.managers.llm_client import LLMClient

logger = logging.getLogger(__name__)

# Entrada del gateway LiteLLM para embeddings de imagen (BUG-004 #58):
# provider infinity → jina-clip-v2. El id de grupo vive en schemas/llm.py
# (única fuente de verdad, lección de la PR #63) y se reexporta desde aquí
# para no romper a los imports existentes del worker.

# =====================================================================
# MANEJADORES INDIVIDUALES (Funciones asincronas independientes)
# =====================================================================

async def handle_extract_entities(task: Task, session: AsyncSession) -> None:
    """
    Manejador para tareas de extraccion de entidades.
    Asimila datos e inyecta en Postgres/Qdrant.
    
    TODO: Implementar logica real de asimilacion
    """
    logger.info("  [Worker] Extraccion de entidades para la tarea %s", task.id)


async def handle_init_session(task: Task, session: AsyncSession) -> None:
    """
    Manejador para inicializacion de contexto de sesion.
    Prepara el entorno para una nueva interaccion.
    
    TODO: Implementar logica real de inicializacion
    """
    logger.info("  [Worker] Inicializando contexto de sesion para la tarea %s", task.id)


async def handle_follow_up(task: Task, session: AsyncSession) -> None:
    """
    Manejador para seguimiento de interaccion.
    Respuesta al usuario tras una tarea anterior.
    
    TODO: Implementar logica real de follow_up
    """
    logger.info("  [Worker] Ejecutando follow_up para la tarea %s", task.id)


async def handle_dummy_test_task(task: Task, session: AsyncSession) -> None:
    """
    Manejador para tareas dummy (solo satisfacen la suite de tests).
    
    TODO: Implementar logica real de test
    """
    logger.info("  [Worker] Dummy test ejecutado con exito para la tarea %s", task.id)


# =====================================================================
# HANDLER DE VECTORIZACION DE EVENTOS (Issue 4.3)
# =====================================================================

async def handle_vectorize_event(task: Task, session: AsyncSession) -> None:
    """
    Manejador para tareas de vectorización de eventos.
    Extrae la relación jerárquica desde Postgres, lee el contenido con
    extracción ESTRICTA por contrato (ADR-006: la frontera ya validó y
    normalizó el payload en el dispatch), y asimila la memoria en el grafo
    híbrido.
    """
    # Máscara greenlet (lección #61): el rollback del manager expira la instancia `task`
    # (expire_on_commit=False no protege: el rollback expira SIEMPRE). Se captura task_id
    # ANTES del await; tras un rollback, task.* revienta con MissingGreenlet y reemplaza
    # al error real en el error_trace del DLQ.
    task_id = task.id
    logger.info("  [Worker] Vectorizando evento para la tarea %s", task_id)

    payload = task.payload

    # =================================================================
    # FASE 1: Resolución Relacional (Buscando al dueño real)
    # =================================================================
    # El LLM no sabe de UUIDs, así que navegamos el grafo: Task -> Session -> Entity
    stmt = select(Session).where(Session.id == task.session_id)
    result = await session.execute(stmt)
    db_session = result.scalar_one_or_none()

    if not db_session:
        raise ValueError(
            f"Inconsistencia relacional fatal: La tarea {task.id} apunta a una "
            f"sesión inexistente ({task.session_id})."
        )

    # Titularidad por registro ([ADR-012-004] #115): la escritura queda a
    # nombre del DESPACHANTE (tasks.entity_id, estampada por la frontera
    # en el #113), no de la sesión. Fallback de legado: una task pre-familia
    # aún PENDING llegó sin columna estampada → titularidad por sesión,
    # documentada (idéntico al actor=None de error_history: la historia no
    # se reescribe a destiempo).
    entity_id = task.entity_id or db_session.entity_id

    # =================================================================
    # FASE 2: Extracción Estricta (purga de la extracción tolerante, 4.3)
    # =================================================================
    # La frontera ya validó y normalizó el payload contra el contrato
    # (VectorizeEventPayload) en el dispatch: 'content' es clave obligatoria
    # y única. La lista de claves candidatas era un backstop de la era
    # pre-contratos (decisión ADR-006): hoy es código inalcanzable para
    # payloads legítimos y solo puede enmascarar corrupción de cola. Una
    # clave ausente NO es flexibilidad: es corrupción.
    content = payload.get("content")
    if not content:
        raise ValueError(
            f"El payload de la tarea {task.id} no trae 'content' (contrato "
            f"vectorize_event). La frontera ya valida y normaliza la forma "
            f"en el dispatch: esto solo puede ser corrupción de cola. "
            f"Payload actual: {payload}"
        )

    domain_str = payload.get("domain", "SYSTEM")
    visibility_str = payload.get("visibility", "PRIVATE")

    # Proyecto (FR-3, #51): clave plana y OPCIONAL del contrato. Hallazgo
    # 26 oct: el contrato vectorize_event SÍ valida 'project', pero este
    # handler lo tiraba — nunca llegaba al payload de Qdrant (única fuga
    # contrato→DB). El recall la filtra; sin ella, los puntos de texto
    # nacen huérfanos de proyecto.
    project = payload.get("project")

    # =================================================================
    # FASE 3: Inyección de Dependencias
    # =================================================================
    try:
        qdrant_client = await get_qdrant_client()
        
        vector_repo = VectorRepository(client=qdrant_client)
        event_repo = EventRepository(session)
        audit_repo = LLMAuditRepository(session)
        llm_client = LLMClient()

        memory_manager = HybridMemoryManager(
            session=session,
            relational_repo=event_repo,
            vector_repo=vector_repo,
            audit_repo=audit_repo,
            llm_client=llm_client
        )

        # Owner legible a la escritura ([ADR-012-004] #115): slug de la
        # entidad titular, join contra el registro (entities) — el mismo
        # helper del backfill (#116). None honesto si la entidad es
        # histórica sin slug (pre-ADR-012-001). El tenant_id preexistente
        # del punto NO se toca: D3 en ambas direcciones.
        owner = await EntityRepository(session).get_slug(entity_id)

        # =================================================================
        # FASE 4: Ejecución Transaccional
        # =================================================================
        await memory_manager.add_memory(
            entity_id=entity_id,
            domain=DomainType(domain_str.lower()),
            content=content,
            visibility=Visibility(visibility_str.lower()),
            project=project,
            owner=owner
        )

        logger.info("  [Worker] Vectorización completada con éxito para task %s", task.id)

    except ValueError as validation_error:
        # Captura de errores de casting de Enums (como lo de las mayúsculas)
        logger.error("  [Worker] Error de validación interna (Task %s): %s", task_id, validation_error)
        raise
    except Exception as execution_error:
        # Fallos de red, Qdrant, Postgres o Infinity
        logger.error("  [Worker] Error de ejecución en vectorización (Task %s): %s", task_id, execution_error)
        raise


# =====================================================================
# HANDLER DE VECTORIZACION DE IMAGENES POR EVENT LANE (ADR-007-003, #61)
# =====================================================================
#
# ADR-010-A-002 (#145): la imagen ingresa por el INBOX (paridad con
# documentos, addendum #110) — el handler lee data/inbox/<image_id>.<ext>,
# NO un data URI del payload (la clave `image` murió en el contrato v2,
# #144). El archivo permanece en el inbox: trazabilidad punto → archivo
# original. `point_id = task.id` SE MANTIENE: re-dispatch idéntico = tarea
# nueva = punto nuevo (multiplicidad por diseño: una ráfaga de fotos casi
# iguales se guarda TODA y densifica el recall).
#
# Integridad por contenido: el SHA-256 del archivo es la identidad de la
# REFERENCIA (image_id), no del punto. Si ya existe un punto con ese
# image_id cuyo content_hash difiere → ImageHashMismatchError, fallo
# determinista: jamás se mezcla contenido de dos versiones bajo la misma
# referencia de trazabilidad.

# MIME type por extensión para construir el data URI que el gateway
# image-embedding espera (mismo formato que el contrato v1, pero ahora
# construido en el worker desde el volumen, no transportado por MCP).
_MIME_POR_EXT_IMAGEN = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
}


class ImageHashMismatchError(ValueError):
    """Fallo determinista (ADR-010-A-002, #145): re-dispatch de un image_id
    cuyo archivo cambió de contenido (hash disonante con el ya registrado en
    puntos previos). El image_id es referencia de trazabilidad inmutable por
    contenido: la versión nueva debe entrar con otro image_id."""


def _leer_archivo_imagen(image_id: str, ext: str) -> bytes:
    """
    Lee el archivo de imagen del volumen (la frontera ya lo validó con el
    oráculo PIL en el dispatch, #144; si falta ahora es corrupción de cola,
    fallo determinista). Se accede vía la constante del registro de contratos
    para que los tests puedan monkeypatchear el inbox.
    """
    path = contracts_registry.IMAGE_INBOX_DIR / f"{image_id}.{ext}"
    try:
        return path.read_bytes()
    except OSError as error:
        raise ValueError(
            f"La imagen '{path.name}' ya no está en el inbox ({path}): {error}"
        ) from error


async def _comprobar_integridad_imagen(
    vector_repo: VectorRepository, image_id: str, content_hash: str
) -> None:
    """
    Integridad de la referencia (ADR-010-A-002, #145): si ya existen puntos
    con este image_id, su content_hash registrado debe coincidir con el del
    archivo leído. Disonante = ImageHashMismatchError (veneno determinista);
    idéntico o inexistente = converge (multiplicidad por diseño: cada dispatch
    crea su propio punto con point_id = task.id, nunca colapsa en uno solo).
    """
    existentes = await vector_repo.find_images_by_image_id(image_id)
    for payload_previo in existentes:
        hash_previo = payload_previo.get("content_hash")
        if hash_previo is not None and hash_previo != content_hash:
            raise ImageHashMismatchError(
                f"Re-dispatch de '{image_id}' con contenido distinto "
                f"(hash actual {content_hash[:12]}… ≠ registrado {str(hash_previo)[:12]}…): "
                f"el image_id es referencia inmutable por contenido — deposita la "
                f"versión nueva con otro image_id."
            )
    if existentes:
        logger.info(
            "  [Worker] Re-dispatch de '%s' con hash idéntico (%s…): "
            "punto nuevo por diseño (multiplicidad, point_id = task.id)",
            image_id, content_hash[:12],
        )


async def handle_vectorize_image_event(task: Task, session: AsyncSession) -> None:
    """
    Manejador para tareas de vectorización de imágenes (ADR-007-003, #61;
    lectura desde el inbox ADR-010-A-002, #145).

    Vectorizar = generar el embedding NUMÉRICO de la imagen para búsqueda
    semántica — nada que ver con gráficos vectoriales (SVG/potrace).

    Evento auto-anclado (decisión de David, 22 oct): la tarea de imagen YA es
    el evento relacional — vive en Postgres, cuelga de una sesión y de un
    inquilino. La correlación con el registro textual de la misma pieza la da
    la SESIÓN (mismo session_id). El embedding se consume del GATEWAY LiteLLM
    (entrada image-embedding, provider infinity — BUG-004 #58), nunca de
    Infinity directo. El vector aterriza en la colección de imágenes (dim 1024
    jina-clip-v2, espacio propio — init idempotente del #50).

    ADR-010-A-002 (#145): la imagen se lee del volumen data/inbox/<image_id>.<ext>
    (contrato v2, #144 — el data URI murió). El archivo permanece en el inbox:
    trazabilidad punto → archivo original. El SHA-256 del contenido da la
    integridad de la referencia: hash disonante sobre un image_id ya registrado
    = ImageHashMismatchError (veneno determinista). `point_id = task.id` se
    mantiene: re-dispatch idéntico = punto nuevo (multiplicidad por diseño).

    Descripción textual legible (BUG-009 #84): el contrato admite un `content`
    opcional que persiste TAL CUAL en el payload del punto — el recall lo
    devuelve en el hit. No se embebe ni crea punto de texto.
    """
    # Máscara greenlet (lección #61): el rollback expira la instancia task;
    # capturar task_id ANTES de cualquier await para que el error_trace del DLQ
    # no quede enmascarado por MissingGreenlet.
    task_id = task.id
    logger.info("  [Worker] Vectorizando imagen para la tarea %s", task_id)

    payload = task.payload

    if not isinstance(payload, dict):
        raise ValueError(
            f"Payload corrupto para la tarea {task_id}: no es un objeto JSON."
        )

    # =================================================================
    # FASE 1: Resolución Relacional (el inquilino dueño del vector)
    # =================================================================
    stmt = select(Session).where(Session.id == task.session_id)
    result = await session.execute(stmt)
    db_session = result.scalar_one_or_none()

    if not db_session:
        raise ValueError(
            f"Inconsistencia relacional fatal: La tarea {task_id} apunta a una "
            f"sesión inexistente ({task.session_id})."
        )

    # Titularidad por registro ([ADR-012-004] #115): el punto queda a nombre
    # del DESPACHANTE (tasks.entity_id, #113); fallback de legado por sesión.
    entity_id = task.entity_id or db_session.entity_id

    # =================================================================
    # FASE 2: Extracción Estricta (contrato v2, ADR-010-A-001 #144)
    # =================================================================
    # La frontera ya validó y normalizó el payload contra VectorizeImageEventPayload
    # v2: image_id + ext del inbox (la clave `image` data URI ya no existe,
    # extra="forbid" la rechaza). Aquí NO se buscan claves alternativas:
    # una clave ausente solo puede ser corrupción de cola.
    try:
        image_id = payload["image_id"]
        ext = payload["ext"]
        content = payload.get("content")
        project = payload.get("project")
        domain = DomainType(str(payload.get("domain", DomainType.SYSTEM.value)).lower())
        visibility = Visibility(str(payload.get("visibility", Visibility.PRIVATE.value)).lower())
    except (KeyError, ValueError, TypeError) as contract_error:
        raise ValueError(
            f"El payload de la tarea {task_id} no cumple el contrato v2 "
            f"vectorize_image_event (image_id + ext del inbox; la clave 'image' "
            f"data URI ya no existe). La frontera ya valida y normaliza la forma "
            f"en el dispatch: esto solo puede ser corrupción de cola. "
            f"Detalle: {contract_error}"
        ) from contract_error

    # =================================================================
    # FASE 3: Lectura del archivo del inbox + SHA-256 (integridad)
    # =================================================================
    # La frontera ya validó el archivo con el oráculo PIL (#144); si falta
    # ahora es corrupción de cola. El hash es la identidad de la REFERENCIA.
    raw = _leer_archivo_imagen(image_id, ext)
    content_hash = hashlib.sha256(raw).hexdigest()

    # =================================================================
    # FASE 4: Inyección de Dependencias
    # =================================================================
    try:
        qdrant_client = await get_qdrant_client()

        vector_repo = VectorRepository(client=qdrant_client)
        audit_repo = LLMAuditRepository(session)
        llm_client = LLMClient()

        # Owner legible a la escritura ([ADR-012-004] #115): slug de la
        # entidad titular, join contra el registro (mismo helper del #116).
        owner = await EntityRepository(session).get_slug(entity_id)

        # Integridad de la referencia ANTES de gastar tokens en el embedding:
        # hash disonante sobre image_id ya registrado = veneno determinista.
        await _comprobar_integridad_imagen(vector_repo, image_id, content_hash)

        # =================================================================
        # FASE 5: Embedding vía GATEWAY LiteLLM (entrada image-embedding)
        # =================================================================
        # Los bytes del archivo se codifican como data URI base64 para el
        # gateway (mismo formato que recibía el contrato v1, pero construido
        # aquí desde el volumen, no transportado por MCP).
        mime = _MIME_POR_EXT_IMAGEN.get(ext.lower().lstrip("."))
        if mime is None:
            raise ValueError(
                f"La extensión '{ext}' de '{image_id}' no tiene MIME asociado — "
                f"no es una imagen raster soportada."
            )
        data_uri = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        response = await llm_client.generate_embedding(
            EmbeddingRequest(
                model=IMAGE_EMBEDDING_MODEL,
                input=data_uri,
                modality="image",
            )
        )
        vector = response.data[0].embedding if response.data else None

        if not vector:
            raise ValueError(
                f"El gateway devolvió un embedding vacío para la imagen '{image_id}' "
                f"de la tarea {task_id}: imagen ilegible o corrupta para el modelo "
                f"de visión, o respuesta del gateway sin datos."
            )

        # Telemetría simétrica con el flujo textual: la factura de tokens de
        # imagen (char-proxy de Infinity, ~2429/imagen COCO) queda en Postgres.
        await audit_repo.create(
            entity_id=entity_id,
            model_used=response.model,
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=0,
            total_tokens=response.usage.total_tokens,
        )

        # =================================================================
        # FASE 6: Upsert a la colección de imágenes (point_id = task.id)
        # =================================================================
        # Multiplicidad por diseño (ADR-010-A #110): re-dispatch idéntico =
        # punto NUEVO (cada tarea de imagen es su propio punto). El payload
        # añade las claves de trazabilidad del archivo: image_id, ext y
        # content_hash. El archivo permanece en el inbox (trazabilidad
        # punto → archivo original); la imagen NO viaja en el payload.
        point_payload = {
            "tenant_id": str(entity_id),
            "session_id": str(task.session_id),
            "domain": domain.value,
            "visibility": visibility.value,
            "content": content,
            "project": project,
            "owner": owner,
            "image_id": image_id,
            "ext": ext,
            "content_hash": content_hash,
        }
        await vector_repo.upsert_image(
            point_id=task.id,
            vector=vector,
            payload=point_payload,
        )

        logger.info(
            "  [Worker] Vectorización de imagen completada con éxito para la "
            "tarea %s (image_id '%s', hash %s…, sesión %s)",
            task_id, image_id, content_hash[:12], task.session_id,
        )

    except ValueError as validation_error:
        # Incluye ImageHashMismatchError (hereda ValueError): fallo de negocio
        # explícito, sube tal cual al fail_task del worker (trace honesto).
        logger.error(
            "  [Worker] Error de validación en vectorización de imagen (Task %s): %s",
            task_id, validation_error,
        )
        raise
    except Exception as execution_error:
        # Fallos de red, gateway LiteLLM, Qdrant o Postgres. Cortafuegos:
        # rollback + re-raise. OJO (lección #61): tras el rollback la instancia
        # task queda expirada — NO se toca task.* aquí, solo task_id (capturado
        # antes de los awaits).
        await session.rollback()
        logger.error(
            "  [Worker] Error de ejecución en vectorización de imagen (Task %s): %s",
            task_id, execution_error,
        )
        raise

async def handle_consolidate_memory(task: Task, session: AsyncSession) -> None:
    """
    Manejador para tareas de consolidación de memoria.
    Procesa una ventana temporal del dominio especificado y asimila 
    la memoria consolidada en el grafo híbrido.

    Limitación conocida de la v1 (BUG-006 #69): la agrupación es puramente
    temporal — una ventana heterogénea fusiona recuerdos sin relación en un
    mismo resumen (contaminación semántica permanente: el resumen queda
    embebido y se sirve en cada recall futuro). Evolución por temática
    (selección semántica) en el BUG-006 #69.
    """
    # Máscara greenlet (lección #61): el rollback del manager expira la instancia `task`
    # (expire_on_commit=False no protege: el rollback expira SIEMPRE). Se captura task_id
    # ANTES del await; tras un rollback, task.* revienta con MissingGreenlet y reemplaza
    # al error real en el error_trace del DLQ.
    task_id = task.id
    logger.info("  [Worker] Consolidando memoria para la tarea %s", task_id)

    payload = task.payload

    # =================================================================
    # FASE 1: Validación de Parámetros Esenciales
    # =================================================================
    domain_str = payload.get("domain")
    time_window_str = payload.get("time_window")

    if not domain_str or not time_window_str:
        raise ValueError(
            f"Parámetros 'domain' o 'time_window' faltantes en el payload para la tarea {task.id}. "
            f"Payload actual: {payload}"
        )

    # =================================================================
    # FASE 2: Resolución Relacional (Vía Repositorio Puro)
    # =================================================================
    session_repo = SessionRepository(session)
    db_session = await session_repo.get(task.session_id)

    if not db_session:
        raise ValueError(
            f"Inconsistencia relacional fatal: La tarea {task.id} apunta a una "
            f"sesión inexistente ({task.session_id})."
        )

    # Titularidad por registro ([ADR-012-004] #115): el resumen queda a
    # nombre del despachante (tasks.entity_id, #113); fallback de legado
    # por sesión para las tasks pre-familia aún PENDING.
    entity_id = task.entity_id or db_session.entity_id

    # =================================================================
    # FASE 3: Inyección de Dependencias
    # =================================================================
    try:
        qdrant_client = await get_qdrant_client()
        
        vector_repo = VectorRepository(client=qdrant_client)
        event_repo = EventRepository(session)
        audit_repo = LLMAuditRepository(session)
        llm_client = LLMClient()

        memory_manager = HybridMemoryManager(
            session=session,
            relational_repo=event_repo,
            vector_repo=vector_repo,
            audit_repo=audit_repo,
            llm_client=llm_client
        )

        # Owner del consolidate = la entidad de su contexto, sin
        # re-atribución v1 ([ADR-012-004] #115): slug del titular a la
        # escritura, mismo join del backfill (#116).
        owner = await EntityRepository(session).get_slug(entity_id)

        # =================================================================
        # FASE 4: Ejecución Transaccional (Orquestador Híbrido)
        # =================================================================
        await memory_manager.consolidate_memory(
            entity_id=entity_id,
            domain=DomainType(domain_str.lower()),
            time_window=time_window_str,
            owner=owner
        )

        logger.info("  [Worker] Consolidación de memoria completada con éxito para task %s", task.id)

    except ValueError as validation_error:
        logger.error("  [Worker] Error de validación en consolidación (Task %s): %s", task_id, validation_error)
        raise
    except Exception as execution_error:
        logger.error("  [Worker] Error de ejecución en consolidación (Task %s): %s", task_id, execution_error)
        raise

# =====================================================================
# HANDLER DE CORRECCIÓN DE METADATA DE MEMORIA (ADR-009, #89)
# =====================================================================

class MemoryPointNotFoundError(Exception):
    """
    El point_id referenciado por un evento de corrección no existe en
    ninguna colección registrada (ADR-009, #89).

    Fallo explícito, jamás silencio (decisión B del ADR-009): un no-op
    COMPLETED escondería bugs del cliente — point_id mal copiado, punto
    absorbido por consolidación — detrás de un éxito aparente. Clase
    propia y determinista, la que el futuro DLQ (#30) podrá clasificar
    como veneno no-reintentable: la corrección re-orienta lo almacenado,
    no fabrica puntos.
    """


async def handle_amend_memory_point(task: Task, session: AsyncSession) -> None:
    """
    Manejador del evento de corrección de metadata de un punto ya
    almacenado (ADR-009, #89): v1 corrige `project` por point_id, SIN
    re-embedding — el contenido vectorizado no cambia y el vector
    existente sigue válido.

    Estrategia dual-store (decisión A del ADR-009, cerrada con evidencia
    del esquema): Qdrant primero, Postgres después, cero compensación
    activa.

    - El `project` (FR-3) vive como clave plana del payload del punto en
      Qdrant — su única morada operativa, la que consume el recall. La
      fuente relacional de los puntos de TEXTO (events) no almacena
      project (cero migración por diseño): en texto la simetría la da el
      propio evento de corrección — esta task row con point_id y valor
      objetivo ES la traza relacional, y el Event original queda intacto
      (log append-only).
    - En IMAGEN el registro relacional del punto ES la task original
      (ADR-007-003: los tasks ya son eventos) y su JSONB sí lleva
      project: ahí aplica la actualización simétrica, atómica por UUID.
    - Ambas escrituras son sets idempotentes: un fallo a mitad (p. ej.
      Postgres tras el set_payload) deja la tarea FAILED con error_trace
      honesto y el re-dispatch converge — no se compensa nada activamente.

    Punto inexistente (decisión B): MemoryPointNotFoundError — veneno
    determinista no-reintentable, jamás un no-op silencioso.

    La identidad multi-tenant queda diferida como en el recall: el
    payload del punto conserva su tenant_id; el aislamiento por
    inquilino es su propia pieza de diseño.

    Traza del corrector ([ADR-012-004] #115): el amend NO reescribe la
    titularidad del punto (su owner queda intocado) — solo estampa QUIÉN
    corrigió, en claves planas amend_entity + amend_actor (slug del
    despachante y actor) en el punto y en su propia task row, junto a
    amended_collection/old_project. SET idempotente por ambas orillas:
    el re-dispatch converge, cero historial creciente.
    """
    # Máscara greenlet (lección #61): el rollback expira la instancia
    # task y task.* revienta con MissingGreenlet reemplazando al error
    # real. El id se captura ANTES de cualquier await. La traza del
    # corrector ([ADR-012-004] #115) necesita además la titularidad y el
    # actor del DESPACHO (columnas de primer nivel, #113 y #115): misma
    # captura temprana, mismos ojos verdes.
    task_id = task.id
    titular_del_amend = task.entity_id
    actor_del_amend = task.actor
    logger.info("  [Worker] Corrigiendo metadata de punto para la tarea %s", task_id)

    payload = task.payload

    if not isinstance(payload, dict):
        raise ValueError(
            f"Payload corrupto para la tarea {task_id}: no es un objeto JSON."
        )

    # =================================================================
    # FASE 1: Extracción Estricta (sin extracción tolerante — ADR-006)
    # =================================================================
    # La frontera ya validó y normalizó el payload contra el contrato
    # (AmendMemoryPointPayload) en el dispatch. Aquí NO se buscan claves
    # alternativas: una clave ausente solo puede ser corrupción de cola.
    try:
        point_id = payload["point_id"]
        nuevo_project = payload["project"]
    except (KeyError, TypeError) as contract_error:
        raise ValueError(
            f"El payload de la tarea {task_id} no cumple el contrato "
            f"amend_memory_point (point_id + project). La frontera ya "
            f"valida y normaliza la forma en el dispatch: esto solo puede "
            f"ser corrupción de cola. Detalle: {contract_error}"
        ) from contract_error

    # =================================================================
    # FASE 2: Inyección de Dependencias
    # =================================================================
    try:
        qdrant_client = await get_qdrant_client()
        vector_repo = VectorRepository(client=qdrant_client)
        task_repo = TaskRepository(session)

        # =================================================================
        # FASE 3: Localización del punto (auto-resolución en las
        # colecciones registradas — la topología es del substrato)
        # =================================================================
        localizado = await vector_repo.locate_point(str(point_id))

        if localizado is None:
            # Decisión B del ADR-009: fallo explícito, jamás silencio. El
            # punto pudo ser absorbido por consolidación o el point_id mal
            # copiado del hit — cualquiera de los dos se oye, no se entierra.
            raise MemoryPointNotFoundError(
                f"El point_id '{point_id}' no existe en ninguna colección "
                f"registrada del vector store. La corrección re-orienta lo "
                f"almacenado, no fabrica puntos: verifica el point_id contra "
                f"el hit del recall, o re-ingesta el registro si debe existir."
            )

        collection, point_payload = localizado
        old_project = point_payload.get("project")

        # =================================================================
        # FASE 4: set_payload en Qdrant (el read path del recall) —
        # set idempotente, sin tocar el vector
        # =================================================================
        # Traza del corrector ([ADR-012-004] #115): el amend NO reescribe
        # la titularidad del punto (owner intocado) — solo estampa QUIÉN
        # corrigió, en claves planas junto al project. El slug del
        # despachante se resuelve a la escritura (mismo join del backfill
        # #116); sin columna estampada (amend pre-familia) o sin slug
        # (entidad legada), la clave queda None — honesta como el
        # actor=None de error_history.
        amend_entity = (
            await EntityRepository(session).get_slug(titular_del_amend)
            if titular_del_amend is not None
            else None
        )
        await vector_repo.amend_payload(
            collection_name=collection,
            point_id=str(point_id),
            fields={
                "project": nuevo_project,
                "amend_entity": amend_entity,
                "amend_actor": actor_del_amend,
            },
        )

        # =================================================================
        # FASE 5: Simetría relacional + traza audible del ciclo de vida
        # =================================================================
        # En imagen, el registro relacional del punto (la task original)
        # sí almacena project: actualización simétrica atómica por UUID.
        if collection == IMAGE_COLLECTION:
            espejo = await task_repo.set_payload_fields(
                uuid.UUID(str(point_id)), {"project": nuevo_project}
            )
            if not espejo:
                raise MemoryPointNotFoundError(
                    f"El punto '{point_id}' vive en '{IMAGE_COLLECTION}' pero "
                    f"su registro relacional (la task original) no existe en "
                    f"Postgres: inconsistencia dual-store — revisar manualmente."
                )

        # El propio evento de corrección queda como traza audible: colección
        # donde vive el punto, valor previo y QUIÉN corrigió ([ADR-012-004]
        # #115), en su task row (append-only: los registros origen no se
        # reescriben). Sin commit: la transacción pertenece al ciclo del
        # worker (complete_task asienta).
        await task_repo.set_payload_fields(
            task_id,
            {
                "amended_collection": collection,
                "old_project": old_project,
                # Espejo relacional del corrector: mismas claves planas del
                # punto — idéntico SET idempotente, misma convergencia.
                "amend_entity": amend_entity,
                "amend_actor": actor_del_amend,
            },
        )

        logger.info(
            "  [Worker] Corrección completada para la tarea %s: punto %s en "
            "colección '%s', project %r → %r",
            task_id, point_id, collection, old_project, nuevo_project,
        )

    except (ValueError, MemoryPointNotFoundError):
        # Fallos de negocio explícitos: suben tal cual al fail_task del
        # worker (trace honesto {Clase}: {mensaje}). El cortafuegos de
        # rollback es para los fallos de EJECUCIÓN, no para estos.
        raise
    except Exception as execution_error:
        # Cortafuegos (patrón del handler de imagen): fallo a mitad de la
        # mutación dual-store → rollback de lo relacional pendiente y
        # re-raise. El set de Qdrant NO se compensa: es idempotente y el
        # re-dispatch converge (estrategia registrada en el ADR-009).
        await session.rollback()
        logger.error(
            "  [Worker] Error de ejecución en corrección de memoria (Task %s): %s",
            task_id,
            execution_error,
        )
        raise

# =====================================================================
# HANDLER DE INGESTA DE DOCUMENTOS (ADR-010-004, #140)
# =====================================================================
#
# La frontera (ADR-010-002/003, #138/#139) ya validó el archivo del volumen
# data/inbox/ y normalizó el payload: aquí solo se ejecuta. El archivo NO se
# mueve ni se borra (v1: permanece en el inbox; el borrado queda fuera de
# alcance).
#
# Inmutabilidad POR CONTENIDO: el SHA-256 del archivo es la identidad real
# del documento. Re-dispatch con el mismo hash converge (mismos point_id
# UUIDv5, upsert idempotente); re-dispatch con hash disonante es fallo
# DETERMINISTA (DocumentHashMismatchError): jamás se mezcla contenido de dos
# versiones bajo el mismo document_id.

# Chunking fijo del core (v1): ventana en tokens con overlap. Constantes de
# módulo, NO configurables por cliente (explícito del ADR-010). Aproximación
# de token = palabra (texto.split()): determinista y sin tokenizer externo.
DOCUMENT_CHUNK_MAX_TOKENS = 512
DOCUMENT_CHUNK_OVERLAP_TOKENS = 64

# Namespace propio para los point_id de documento: UUIDv5 determinista por
# (document_id, chunk_index) — el re-dispatch idéntico converge al mismo punto.
DOCUMENT_POINT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "coreai://documents")


class DocumentHashMismatchError(ValueError):
    """Fallo determinista: re-dispatch de un document_id cuyo archivo cambió
    de contenido (hash disonante). La inmutabilidad es por contenido: la
    versión nueva debe entrar con otro document_id."""


def _chunk_por_ventana(
    texto: str,
    max_tokens: int = DOCUMENT_CHUNK_MAX_TOKENS,
    overlap: int = DOCUMENT_CHUNK_OVERLAP_TOKENS,
) -> list[str]:
    """Ventana fija en tokens (aprox. por palabras) con overlap. Determinista:
    mismo texto produce siempre los mismos chunks."""
    palabras = texto.split()
    if not palabras:
        return []
    paso = max(1, max_tokens - overlap)
    chunks: list[str] = []
    inicio = 0
    while inicio < len(palabras):
        fin = min(inicio + max_tokens, len(palabras))
        chunks.append(" ".join(palabras[inicio:fin]))
        if fin >= len(palabras):
            break
        inicio += paso
    return chunks


def _parsear_documento(raw: bytes, ext: str) -> list[dict]:
    """Parseo v1: PDF por páginas (pypdf), MD por secciones (cabeceras) y
    párrafos, TXT por párrafos. Devuelve una lista de {"text": str, "page": int | None}."""
    ext = ext.lower().lstrip(".")
    if ext == "pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw))
        chunks: list[dict] = []
        for numero, pagina in enumerate(reader.pages, start=1):
            texto_pagina = (pagina.extract_text() or "").strip()
            if not texto_pagina:
                continue
            for fragmento in _chunk_por_ventana(texto_pagina):
                chunks.append({"text": fragmento, "page": numero})
        return chunks

    texto = raw.decode("utf-8")
    if ext in ("md", "markdown"):
        # Secciones por cabeceras (líneas que empiezan con #): cada sección
        # se chunkea entera, así la cabecera da contexto a su contenido.
        bloques: list[str] = []
        seccion_actual: list[str] = []
        for linea in texto.splitlines():
            if linea.startswith("#"):
                if seccion_actual:
                    bloques.append("\n".join(seccion_actual))
                seccion_actual = [linea]
            else:
                seccion_actual.append(linea)
        if seccion_actual:
            bloques.append("\n".join(seccion_actual))
        por_parrafos = False  # md: la sección va entera
    else:
        bloques = [texto]
        por_parrafos = True  # txt: por párrafos

    chunks = []
    for bloque in bloques:
        unidades = bloque.split("\n\n") if por_parrafos else [bloque]
        for unidad in unidades:
            unidad = unidad.strip()
            if not unidad:
                continue
            for fragmento in _chunk_por_ventana(unidad):
                chunks.append({"text": fragmento, "page": None})
    return chunks


def _payload_documento(payload: Any, task_id) -> dict:
    """
    Extracción estricta del payload de vectorize_document_event (ADR-006):
    la frontera ya validó y normalizó; aquí solo se ejecuta.
    """
    if not isinstance(payload, dict):
        raise ValueError(f"Payload corrupto para la tarea {task_id}: no es un objeto JSON.")
    try:
        return {
            "document_id": payload["document_id"],
            "ext": payload["ext"],
            "title": payload.get("title"),
            "project": payload.get("project"),
            "domain": DomainType(str(payload.get("domain", DomainType.SYSTEM.value)).lower()),
            "visibility": Visibility(str(payload.get("visibility", Visibility.PRIVATE.value)).lower()),
        }
    except (KeyError, ValueError, TypeError) as contract_error:
        raise ValueError(
            f"Payload de vectorize_document_event corrupto en la tarea {task_id}: {contract_error}"
        ) from contract_error


def _leer_archivo_documento(document_id: str, ext: str) -> bytes:
    """
    Lee el archivo del volumen (la frontera ya lo validó; si falta ahora es
    corrupción de cola, fallo determinista). Se accede vía la constante del
    registro de contratos para que los tests puedan monkeypatchear el inbox.
    """
    path = contracts_registry.DOCUMENT_INBOX_DIR / f"{document_id}.{ext}"
    try:
        return path.read_bytes()
    except OSError as error:
        raise ValueError(
            f"El documento '{path.name}' ya no está en el inbox ({path}): {error}"
        ) from error


async def _comprobar_inmutabilidad(vector_repo: VectorRepository, document_id: str, content_hash: str) -> None:
    """
    Inmutabilidad por contenido: si ya existe el chunk 0 de este documento, su
    payload guarda el content_hash. Disonante = fallo determinista
    (DocumentHashMismatchError); idéntico = re-dispatch que converge.
    """
    punto_cero = uuid.uuid5(DOCUMENT_POINT_NAMESPACE, f"{document_id}:0")
    localizado = await vector_repo.locate_point(str(punto_cero))
    if localizado is None:
        return
    _, payload_previo = localizado
    hash_previo = payload_previo.get("content_hash")
    if hash_previo != content_hash:
        raise DocumentHashMismatchError(
            f"Re-dispatch de '{document_id}' con contenido distinto "
            f"(hash actual {content_hash[:12]}… ≠ previo {str(hash_previo)[:12]}…): "
            f"la inmutabilidad es por contenido — deposita la versión nueva "
            f"con otro document_id."
        )
    logger.info(
        "  [Worker] Re-dispatch idéntico de '%s' (hash %s…): converge sin duplicar",
        document_id, content_hash[:12],
    )


async def _embed_chunk(llm_client: LLMClient, texto: str, document_id: str, index: int) -> tuple[list, int, str]:
    """Embedding de un chunk vía gateway LiteLLM (grupo text-embedding, nunca Infinity directo)."""
    embedding = await llm_client.generate_embedding(
        EmbeddingRequest(model=TEXT_EMBEDDING_MODEL, input=texto)
    )
    vector = embedding.data[0].embedding if embedding.data else None
    if not vector:
        raise ValueError(
            f"Gateway devolvió embedding vacío para el chunk {index} de '{document_id}'."
        )
    return vector, embedding.usage.total_tokens, embedding.model


async def _upsert_chunk_dual(
    event_repo: EventRepository,
    vector_repo: VectorRepository,
    *,
    point_id: uuid.UUID,
    chunk: dict,
    index: int,
    total_chunks: int,
    content_hash: str,
    document_id: str,
    ext: str,
    title: Any,
    project: Any,
    domain: DomainType,
    visibility: Visibility,
    entity_id: uuid.UUID,
    owner: str | None,
    vector: list,
) -> None:
    """
    Upsert dual de un chunk: el Event ES el punto (id = point_id UUIDv5, upsert
    idempotente por PK) y el vector en Qdrant con el payload compartido de metadatos.
    """
    await event_repo.upsert(
        id=point_id,
        entity_id=entity_id,
        content=chunk["text"],
        domain=domain,
        visibility=visibility,
    )
    await vector_repo.upsert(
        domain=domain,
        entity_id=point_id,
        vector=vector,
        payload={
            "tenant_id": str(entity_id),
            "owner": owner,
            "content": chunk["text"],
            "document_id": document_id,
            "chunk_index": index,
            "total_chunks": total_chunks,
            "page": chunk["page"],
            "ext": ext,
            "content_hash": content_hash,
            "title": title,
            "project": project,
            "domain": domain.value,
            "visibility": visibility.value,
        },
    )


async def handle_vectorize_document_event(task: Task, session: AsyncSession) -> None:
    """
    Manejador de ingesta de documentos (ADR-010-004, #140).

    Flujo: leer el archivo del inbox, SHA-256 del contenido (inmutabilidad por
    contenido: hash disonante = DocumentHashMismatchError, fallo determinista),
    parseo (PDF por páginas con pypdf; MD/TXT por secciones y párrafos), chunking
    por ventana fija, embedding por chunk vía gateway LiteLLM y upsert DUAL:
    Qdrant (point_id UUIDv5 determinista por document_id:chunk_index) + Postgres
    (un Event por chunk con id = point_id: el evento ES el punto).

    Descompuesto en piezas (review #151): _payload_documento, _leer_archivo_documento,
    _comprobar_inmutabilidad, _embed_chunk y _upsert_chunk_dual.
    """
    task_id = task.id
    logger.info("  [Worker] Ingeriendo documento para la tarea %s", task_id)

    datos = _payload_documento(task.payload, task_id)
    document_id = datos["document_id"]
    ext = datos["ext"]

    # Resolución relacional (mismo patrón que el resto de handlers)
    stmt = select(Session).where(Session.id == task.session_id)
    result = await session.execute(stmt)
    db_session = result.scalar_one_or_none()
    if not db_session:
        raise ValueError(
            f"Inconsistencia relacional fatal: La tarea {task_id} apunta a una "
            f"sesión inexistente ({task.session_id})."
        )
    entity_id = task.entity_id or db_session.entity_id
    owner = await EntityRepository(session).get_slug(entity_id)

    raw = _leer_archivo_documento(document_id, ext)
    content_hash = hashlib.sha256(raw).hexdigest()

    qdrant_client = await get_qdrant_client()
    vector_repo = VectorRepository(client=qdrant_client)
    event_repo = EventRepository(session)
    audit_repo = LLMAuditRepository(session)
    llm_client = LLMClient()

    await _comprobar_inmutabilidad(vector_repo, document_id, content_hash)

    chunks = _parsear_documento(raw, ext)
    if not chunks:
        raise ValueError(
            f"El documento '{document_id}.{ext}' no produjo ningún chunk de texto (vacío tras parseo)."
        )
    total_chunks = len(chunks)

    total_tokens = 0
    modelo_usado = TEXT_EMBEDDING_MODEL
    try:
        for index, chunk in enumerate(chunks):
            point_id = uuid.uuid5(DOCUMENT_POINT_NAMESPACE, f"{document_id}:{index}")
            vector, tokens, modelo_usado = await _embed_chunk(llm_client, chunk["text"], document_id, index)
            total_tokens += tokens
            await _upsert_chunk_dual(
                event_repo,
                vector_repo,
                point_id=point_id,
                chunk=chunk,
                index=index,
                total_chunks=total_chunks,
                content_hash=content_hash,
                document_id=document_id,
                ext=ext,
                title=datos["title"],
                project=datos["project"],
                domain=datos["domain"],
                visibility=datos["visibility"],
                entity_id=entity_id,
                owner=owner,
                vector=vector,
            )

        await audit_repo.create(
            entity_id=entity_id,
            model_used=modelo_usado,
            prompt_tokens=total_tokens,
            completion_tokens=0,
            total_tokens=total_tokens,
        )
        logger.info(
            "  [Worker] Documento '%s' ingerido: %s chunks, hash %s…",
            document_id, total_chunks, content_hash[:12],
        )
    except ValueError:
        raise
    except Exception as execution_error:
        await session.rollback()
        logger.error(
            "  [Worker] Error de ejecución en ingesta de documento (Task %s): %s",
            task_id, execution_error,
        )
        raise

# =====================================================================
# REGISTRO CENTRAL (Diccionario TASK_REGISTRY)
# =====================================================================

TASK_REGISTRY: Dict[TaskType, Any] = {
    TaskType.EXTRACT_ENTITIES: handle_extract_entities,
    TaskType.INIT_SESSION: handle_init_session,
    TaskType.FOLLOW_UP: handle_follow_up,
    TaskType.DUMMY_TEST_TASK: handle_dummy_test_task,
    TaskType.VECTORIZE_EVENT: handle_vectorize_event,
    TaskType.CONSOLIDATE_MEMORY: handle_consolidate_memory,
    TaskType.VECTORIZE_IMAGE_EVENT: handle_vectorize_image_event,
    TaskType.AMEND_MEMORY_POINT: handle_amend_memory_point,
    TaskType.VECTORIZE_DOCUMENT_EVENT: handle_vectorize_document_event,
}


# =====================================================================
# ORQUESTADORA CENTRAL
# =====================================================================

async def route_task(task: Task, session: AsyncSession) -> None:
    """
    Enrutador central del worker.

    Extrae el valor bruto del tipo de tarea desde el JSON (task.payload.get("task_type")).
    Taxonomía de fallo separada a propósito (hallazgo del smoke del 22 oct, #61 —
    el mensaje «fuera de catálogo» no puede mentir sobre un tipo contratado):
    - Tipo desconocido/corrupto/fuera de catálogo → ValueError citando los tipos
      despachables (con contrato).
    - Tipo CONTRATADO sin handler → NotImplementedError de brecha de implementación:
      el dispatch lo acepta (hay contrato) y la tarea muere aquí. Para el DLQ (#30)
      no es lo mismo esta clase que un tipo nunca visto.
    - Tipo del esquema SIN contrato → NotImplementedError distinto: no es despachable
      por la frontera (ADR-006-001); solo llega aquí por corrupción de cola.

    Ejecuta el manejador pasandole la tarea y la sesion asincrona de base de datos.

    Args:
        task: Instancia de la tarea SQLAlchemy
        session: Sesion asincrona de Postgres

    Raises:
        ValueError: Si el tipo de tarea es desconocido o corrupto
        NotImplementedError: Si el tipo carece de manejador (brecha de
            implementación si está contratado) o de contrato
        Exception: Cualquier error durante la ejecucion del manejador
    """
    # Extraer el valor bruto del tipo de tarea desde el JSON
    raw_type = task.payload.get("task_type")

    if raw_type is None:
        raise ValueError(f"Tipo de tarea no proporcionado en task.payload para la tarea {task.id}")

    # Validar que existe en el catalogo TaskType (Pydantic/StrEnum)
    try:
        task_type = TaskType(raw_type)
    except ValueError as e:
        contracted = ", ".join(task_contract_registry.list()) or "ninguno"
        raise ValueError(
            f"Tipo de tarea desconocido, corrupto o fuera de catalogo: '{raw_type}' "
            f"(tarea {task.id}). Tipos despachables (con contrato): {contracted}."
        ) from e

    # Recuperar el manejador desde el diccionario TASK_REGISTRY
    handler = TASK_REGISTRY.get(task_type)

    if handler is None:
        if task_contract_registry.has_contract(task_type):
            raise NotImplementedError(
                f"El tipo de tarea '{task_type.value}' está CONTRATADO (despachable) "
                f"pero su handler no está registrado en TASK_REGISTRY (tarea {task.id}): "
                f"brecha de implementación — no es un tipo fuera de catálogo ni un "
                f"payload corrupto."
            )
        raise NotImplementedError(
            f"El tipo de tarea '{task_type.value}' está en el esquema pero SIN "
            f"contrato registrado (tarea {task.id}): no es despachable por la "
            f"frontera (ADR-006-001) y no debería haber llegado hasta el worker."
        )

    # Ejecutar el manejador pasandole la tarea y la sesion asincrona
    await handler(task, session)


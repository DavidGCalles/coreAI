"""
Tests unitarios para handle_vectorize_image_event (ADR-007-003 #61,
lectura desde el inbox ADR-010-A-002 #145).

Aísla exclusivamente la lógica algorítmica del handler sin interactuar con
la cola (criterio de aceptación del 4.3): gateway LiteLLM, Qdrant e inbox
monkeypatcheados (el inbox se redirige a tmp_path, igual que en el test del
handler de documentos #140).

Evento AUTO-ANCLADO (decisión de David, 22 oct): la tarea de imagen YA es el
evento relacional — la correlación texto↔imagen la da la SESIÓN (mismo
session_id). Valida:
- Lectura desde el volumen: data/inbox/<image_id>.<ext> (contrato v2, #144;
  el data URI murió). El archivo permanece en el inbox: trazabilidad.
- Hash SHA-256 del contenido + integridad de la referencia: si ya existe un
  punto con ese image_id cuyo content_hash difiere → ImageHashMismatchError,
  fallo determinista sin reintento (veneno).
- Multiplicidad por diseño (ADR-010-A #110): point_id = task.id se mantiene;
  re-dispatch idéntico del mismo archivo = tarea nueva = punto NUEVO.
- Embedding vía GATEWAY (entrada image-embedding + modality=image), nunca
  Infinity directo (BUG-004 #58); el data URI se construye en el worker
  desde los bytes del archivo (base64), no viaja por MCP.
- Upsert en la colección de imágenes con payload de trazabilidad:
  image_id, ext, content_hash.
- content opcional (BUG-009 #84) tal cual en el payload del punto.
- Owner legible ([ADR-012-004] #115): slug del despachante como clave plana.
- Telemetría simétrica: factura de tokens en llm_audit.
- Fallos legítimos: archivo ausente en el inbox (ValueError), hash disonante
  (ImageHashMismatchError), gateway caído (rollback + re-raise), embedding
  vacío, corrupción de cola (sin extracción tolerante — ADR-006).
"""

import base64
import hashlib
import uuid

import httpx
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.contracts import registry as contracts_registry
from src.db.models import Task, TaskStatus, LLMAudit
from src.schemas.tasks import TaskType
from src.schemas.llm import EmbeddingResponse
from src.workers.task_router import (
    ImageHashMismatchError,
    handle_vectorize_image_event,
    IMAGE_EMBEDDING_MODEL,
)
from src.repositories.vector import VectorRepository, IMAGE_COLLECTION
from src.workers.failure_classification import es_fallo_determinista

# 1x1 JPEG real (mínimo viable que decodifica con PIL): los mismos bytes que
# el data URI del contrato v1, ahora servidos desde el archivo del inbox.
VALID_IMAGE_BYTES = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjI"
    "yMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/"
    "8QAFQABAQAAAAAAAAAAAAAAAAAAAAP/xAAUEAEAAAAAAAAAAAAAAAAAAAA/8QAFQEBAQAAAAAAAAAA"
    "AAAAAAAAAAX/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oADAMBAAIRAxEAPwCdABmX/9k="
)

IMAGE_ID = "foto-prueba"
EXT = "jpg"
CONTENT_HASH = hashlib.sha256(VALID_IMAGE_BYTES).hexdigest()

TASK_ID = uuid.UUID("a47ac10b-58cc-4372-a567-0e02b2c3d479")
SESSION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
ENTITY_ID = uuid.UUID("99999999-9999-9999-9999-999999999999")


# =====================================================================
# HELPERS (Datos Sintéticos)
# =====================================================================

def _session_result(value):
    """Resultado síncrono de SQLAlchemy (scalar_one_or_none es síncrono)."""
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _db_session():
    db_session = MagicMock()
    db_session.entity_id = ENTITY_ID
    return db_session


def _image_task(task_id=TASK_ID, entity_id=None, **payload_overrides):
    """Tarea de imagen v2 (ADR-010-A-001 #144): image_id + ext, SIN data URI."""
    payload = {
        "task_type": TaskType.VECTORIZE_IMAGE_EVENT.value,
        "image_id": IMAGE_ID,
        "ext": EXT,
        "project": "elios-workshop",
        "domain": "system",
        "visibility": "private",
    }
    payload.update(payload_overrides)
    return Task(
        id=task_id,
        entity_id=entity_id,
        session_id=SESSION_ID,
        status=TaskStatus.RUNNING,
        payload=payload,
    )


def _gateway_response(embedding=(0.115, 0.224, -0.332)):
    return EmbeddingResponse.model_validate({
        "model": "infinity/data/clip_model",
        "data": [{"embedding": list(embedding), "index": 0}],
        "usage": {"prompt_tokens": 2429, "total_tokens": 2429},
    })


def _session_mock(*execute_results):
    session_mock = AsyncMock()
    session_mock.add = MagicMock()
    session_mock.flush = AsyncMock()
    session_mock.rollback = AsyncMock()
    session_mock.execute.side_effect = list(execute_results)
    return session_mock


def _qdrant_mock(scroll_points=None):
    """Cliente Qdrant mockeado. scroll devuelve los puntos dados (o vacío)."""
    qdrant_mock = AsyncMock()
    if scroll_points is None:
        scroll_points = []
    qdrant_mock.scroll.return_value = (scroll_points, None)
    return qdrant_mock


def _inbox(tmp_path, monkeypatch, contenido=VALID_IMAGE_BYTES, nombre=None):
    """Monkeypathea IMAGE_INBOX_DIR a tmp_path y escribe el archivo de imagen."""
    monkeypatch.setattr(contracts_registry, "IMAGE_INBOX_DIR", tmp_path)
    nombre = nombre or f"{IMAGE_ID}.{EXT}"
    (tmp_path / nombre).write_bytes(contenido)
    return tmp_path


# =====================================================================
# TESTS: HAPPY PATH
# =====================================================================

@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_happy_path(mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch):
    """
    Sesión resuelta → archivo leído del inbox → hash → embedding vía gateway
    → punto en la colección de imágenes con trazabilidad (image_id, ext,
    content_hash). point_id = task.id.
    """
    _inbox(tmp_path, monkeypatch)
    session_mock = _session_mock(_session_result(_db_session()))
    task = _image_task()

    qdrant_mock = _qdrant_mock(scroll_points=[])  # sin puntos previos con ese image_id
    mock_get_qdrant.return_value = qdrant_mock

    llm_instance = AsyncMock()
    llm_instance.generate_embedding.return_value = _gateway_response()
    mock_llm_client_class.return_value = llm_instance

    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="owner-de-test")

    await handle_vectorize_image_event(task, session_mock)

    # 1. Resolución relacional: SOLO la sesión (evento auto-anclado)
    assert session_mock.execute.await_count == 1

    # 2. Integridad: scroll buscando image_id previo (vacío → converge)
    qdrant_mock.scroll.assert_awaited_once()
    scroll_kwargs = qdrant_mock.scroll.call_args.kwargs
    assert scroll_kwargs["collection_name"] == IMAGE_COLLECTION

    # 3. El embedding se pide al GATEWAY con data URI construido desde el
    #    archivo (base64 de los bytes leídos del inbox), no desde el payload
    llm_instance.generate_embedding.assert_awaited_once()
    request = llm_instance.generate_embedding.call_args[0][0]
    assert request.model == IMAGE_EMBEDDING_MODEL == "image-embedding"
    assert request.modality == "image"
    esperado = f"data:image/jpeg;base64,{base64.b64encode(VALID_IMAGE_BYTES).decode('ascii')}"
    assert request.input == esperado
    # Cero base64 en el payload de la tarea: el transporte MCP ya no lleva bytes
    assert "image" not in task.payload

    # 4. El vector aterriza en la colección de imágenes; el punto ES la tarea
    qdrant_mock.upsert.assert_awaited_once()
    kwargs = qdrant_mock.upsert.call_args.kwargs
    assert kwargs["collection_name"] == IMAGE_COLLECTION
    point = kwargs["points"][0]
    assert point.id == str(TASK_ID)
    assert point.vector == [0.115, 0.224, -0.332]
    # Trazabilidad del archivo en el payload del punto
    assert point.payload["image_id"] == IMAGE_ID
    assert point.payload["ext"] == EXT
    assert point.payload["content_hash"] == CONTENT_HASH
    # La imagen NO viaja en el payload: el vector es dato derivado
    assert "image" not in point.payload
    assert "text_event_id" not in point.payload
    assert point.payload["tenant_id"] == str(ENTITY_ID)
    assert point.payload["session_id"] == str(SESSION_ID)
    assert point.payload["project"] == "elios-workshop"
    assert point.payload["domain"] == "system"
    assert point.payload["visibility"] == "private"
    assert point.payload["owner"] == "owner-de-test"

    # 5. Telemetría simétrica: factura en llm_audit
    session_mock.add.assert_called_once()
    audit_row = session_mock.add.call_args[0][0]
    assert isinstance(audit_row, LLMAudit)
    assert audit_row.model_used == "infinity/data/clip_model"
    assert audit_row.prompt_tokens == 2429
    assert audit_row.total_tokens == 2429

    # 6. Sin rollback: transacción limpia
    session_mock.rollback.assert_not_awaited()


@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_multiplicidad_redispatch_identico_crea_punto_nuevo(
    mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch
):
    """
    ADR-010-A (#110): point_id = task.id se mantiene. Re-dispatch idéntico
    del mismo archivo (mismo image_id, mismo hash) con tarea nueva = PUNTO
    NUEVO (multiplicidad por diseño: la ráfaga densifica el recall).
    """
    _inbox(tmp_path, monkeypatch)
    session_mock = _session_mock(_session_result(_db_session()))

    # Ya existe un punto previo con el mismo image_id y el MISMO hash
    punto_previo = MagicMock()
    punto_previo.payload = {"image_id": IMAGE_ID, "content_hash": CONTENT_HASH}
    qdrant_mock = _qdrant_mock(scroll_points=[punto_previo])
    mock_get_qdrant.return_value = qdrant_mock

    llm_instance = AsyncMock()
    llm_instance.generate_embedding.return_value = _gateway_response()
    mock_llm_client_class.return_value = llm_instance
    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="owner-de-test")

    task_nueva = _image_task(task_id=uuid.uuid4())  # tarea distinta, mismo image_id
    await handle_vectorize_image_event(task_nueva, session_mock)

    # Converge (hash idéntico) y crea el punto NUEVO con point_id = task nueva
    qdrant_mock.upsert.assert_awaited_once()
    point = qdrant_mock.upsert.call_args.kwargs["points"][0]
    assert point.id == str(task_nueva.id)
    assert point.payload["image_id"] == IMAGE_ID
    assert point.payload["content_hash"] == CONTENT_HASH


@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_hash_disonante_es_veneno_determinista(
    mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch
):
    """
    Integridad de la referencia: image_id ya registrado con hash distinto al
    del archivo leído → ImageHashMismatchError, fallo determinista sin
    reintento. Jamás se mezcla contenido de dos versiones bajo el mismo
    image_id. No se gasta ni un token de embedding.
    """
    _inbox(tmp_path, monkeypatch, contenido=b"contenido distinto del registrado")
    session_mock = _session_mock(_session_result(_db_session()))

    punto_previo = MagicMock()
    punto_previo.payload = {"image_id": IMAGE_ID, "content_hash": "a" * 64}
    qdrant_mock = _qdrant_mock(scroll_points=[punto_previo])
    mock_get_qdrant.return_value = qdrant_mock

    llm_instance = AsyncMock()
    mock_llm_client_class.return_value = llm_instance
    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="owner-de-test")

    with pytest.raises(ImageHashMismatchError) as exc_info:
        await handle_vectorize_image_event(_image_task(), session_mock)

    assert es_fallo_determinista(exc_info.value) is True
    assert IMAGE_ID in str(exc_info.value)
    # Veneno: ni embedding ni upsert
    llm_instance.generate_embedding.assert_not_awaited()
    qdrant_mock.upsert.assert_not_awaited()
    session_mock.add.assert_not_called()


@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_archivo_desaparecido_del_inbox_es_determinista(
    mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch
):
    """La frontera validó el archivo, pero desapareció antes del handler:
    corrupción de cola, ValueError determinista."""
    monkeypatch.setattr(contracts_registry, "IMAGE_INBOX_DIR", tmp_path)
    # Sin archivo en el inbox
    session_mock = _session_mock(_session_result(_db_session()))
    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="owner-de-test")

    with pytest.raises(ValueError) as exc_info:
        await handle_vectorize_image_event(_image_task(), session_mock)
    assert "inbox" in str(exc_info.value)
    assert es_fallo_determinista(exc_info.value) is True
    mock_get_qdrant.assert_not_awaited()


@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_content_lands_in_point_payload(mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch):
    """BUG-009 (#84): la descripción textual viaja TAL CUAL al payload del punto."""
    _inbox(tmp_path, monkeypatch)
    session_mock = _session_mock(_session_result(_db_session()))
    task = _image_task(content="Llave allen de 14 mm marcada en el mango")

    qdrant_mock = _qdrant_mock(scroll_points=[])
    mock_get_qdrant.return_value = qdrant_mock
    llm_instance = AsyncMock()
    llm_instance.generate_embedding.return_value = _gateway_response()
    mock_llm_client_class.return_value = llm_instance
    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="owner-de-test")

    await handle_vectorize_image_event(task, session_mock)

    point = qdrant_mock.upsert.call_args.kwargs["points"][0]
    assert point.payload["content"] == "Llave allen de 14 mm marcada en el mango"


@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_project_y_content_none_por_defecto(
    mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch
):
    """Sin project ni content explícitos, el punto aterriza con ambos en None."""
    _inbox(tmp_path, monkeypatch)
    session_mock = _session_mock(_session_result(_db_session()))
    task = _image_task()
    task.payload.pop("project")

    qdrant_mock = _qdrant_mock(scroll_points=[])
    mock_get_qdrant.return_value = qdrant_mock
    llm_instance = AsyncMock()
    llm_instance.generate_embedding.return_value = _gateway_response()
    mock_llm_client_class.return_value = llm_instance
    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="owner-de-test")

    await handle_vectorize_image_event(task, session_mock)

    point = qdrant_mock.upsert.call_args.kwargs["points"][0]
    assert point.payload["project"] is None
    assert point.payload["content"] is None


@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_owner_es_el_slug_del_despachante_no_de_la_sesion(
    mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch
):
    """[ADR-012-004] #115: owner = slug del DESPACHANTE (task.entity_id)."""
    _inbox(tmp_path, monkeypatch)
    titular = uuid.uuid4()
    session_mock = _session_mock(_session_result(_db_session()))
    task = _image_task(entity_id=titular)

    qdrant_mock = _qdrant_mock(scroll_points=[])
    mock_get_qdrant.return_value = qdrant_mock
    llm_instance = AsyncMock()
    llm_instance.generate_embedding.return_value = _gateway_response()
    mock_llm_client_class.return_value = llm_instance
    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="frontier-david")

    await handle_vectorize_image_event(task, session_mock)

    mock_entity_repo_class.return_value.get_slug.assert_awaited_once_with(titular)
    point = qdrant_mock.upsert.call_args.kwargs["points"][0]
    assert point.payload["owner"] == "frontier-david"
    assert point.payload["tenant_id"] == str(titular)


# =====================================================================
# TESTS: RESOLUCIÓN RELACIONAL Y CORRUPCIÓN DE COLA
# =====================================================================

@pytest.mark.asyncio
async def test_missing_session_aborts():
    session_mock = _session_mock(_session_result(None))
    with pytest.raises(ValueError) as exc_info:
        await handle_vectorize_image_event(_image_task(), session_mock)
    assert "Inconsistencia relacional fatal" in str(exc_info.value)
    assert str(SESSION_ID) in str(exc_info.value)


@pytest.mark.asyncio
async def test_corrupt_payload_sin_image_id_aborts():
    """Contrato v2 (#144): sin image_id solo puede ser corrupción de cola
    (la frontera ya validó; el data URI viejo ni siquiera es clave válida)."""
    task = _image_task()
    task.payload.pop("image_id")
    session_mock = _session_mock(_session_result(_db_session()))

    with pytest.raises(ValueError) as exc_info:
        await handle_vectorize_image_event(task, session_mock)
    assert "no cumple el contrato" in str(exc_info.value)
    assert "corrupción de cola" in str(exc_info.value)


@pytest.mark.asyncio
async def test_payload_con_data_uri_viejo_aborta():
    """El contrato v2 tiene extra="forbid": una clave `image` (data URI) es
    veneno en frontera. Si llega al handler, es corrupción de cola."""
    task = _image_task()
    task.payload.pop("image_id")
    task.payload["image"] = "data:image/jpeg;base64,..."
    session_mock = _session_mock(_session_result(_db_session()))

    with pytest.raises(ValueError) as exc_info:
        await handle_vectorize_image_event(task, session_mock)
    assert "no cumple el contrato" in str(exc_info.value)


@pytest.mark.asyncio
async def test_non_dict_payload_aborts():
    task = _image_task()
    task.payload = "payload corrupto: string"
    session_mock = _session_mock()

    with pytest.raises(ValueError) as exc_info:
        await handle_vectorize_image_event(task, session_mock)
    assert "no es un objeto JSON" in str(exc_info.value)
    session_mock.execute.assert_not_awaited()


# =====================================================================
# TESTS: FALLOS LEGÍTIMOS
# =====================================================================

@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_gateway_down_rolls_back_and_reraises(
    mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch
):
    """Cortafuegos del flujo textual: nada a medias queda en la transacción."""
    _inbox(tmp_path, monkeypatch)
    session_mock = _session_mock(_session_result(_db_session()))
    qdrant_mock = _qdrant_mock(scroll_points=[])
    mock_get_qdrant.return_value = qdrant_mock
    llm_instance = AsyncMock()
    llm_instance.generate_embedding.side_effect = httpx.RequestError("gateway caído")
    mock_llm_client_class.return_value = llm_instance
    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="owner-de-test")

    with pytest.raises(httpx.RequestError):
        await handle_vectorize_image_event(_image_task(), session_mock)

    session_mock.rollback.assert_awaited_once()
    session_mock.add.assert_not_called()
    qdrant_mock.upsert.assert_not_awaited()


@pytest.mark.asyncio
@patch("src.workers.task_router.EntityRepository")
@patch("src.workers.task_router.get_qdrant_client", new_callable=AsyncMock)
@patch("src.workers.task_router.LLMClient")
async def test_empty_embedding_is_legible_failure(
    mock_llm_client_class, mock_get_qdrant, mock_entity_repo_class, tmp_path, monkeypatch
):
    """Imagen ilegible/corrupta para el modelo de visión: error legible, sin factura."""
    _inbox(tmp_path, monkeypatch)
    session_mock = _session_mock(_session_result(_db_session()))
    qdrant_mock = _qdrant_mock(scroll_points=[])
    mock_get_qdrant.return_value = qdrant_mock
    llm_instance = AsyncMock()
    llm_instance.generate_embedding.return_value = _gateway_response(embedding=())
    mock_llm_client_class.return_value = llm_instance
    mock_entity_repo_class.return_value.get_slug = AsyncMock(return_value="owner-de-test")

    with pytest.raises(ValueError) as exc_info:
        await handle_vectorize_image_event(_image_task(), session_mock)
    assert "embedding vacío" in str(exc_info.value)
    session_mock.add.assert_not_called()
    qdrant_mock.upsert.assert_not_awaited()


# =====================================================================
# TESTS: SEAM DE PERSISTENCIA (repositorio vectorial mudo)
# =====================================================================

@pytest.mark.asyncio
async def test_upsert_image_targets_the_image_collection():
    """La colección de imágenes es espacio propio (#50): nombre único, punto por UUID."""
    client = AsyncMock()
    repo = VectorRepository(client=client)
    point_id = uuid.uuid4()

    returned = await repo.upsert_image(
        point_id=point_id,
        vector=[0.1, 0.2],
        payload={
            "tenant_id": "t",
            "session_id": str(SESSION_ID),
            "image_id": IMAGE_ID,
            "ext": EXT,
            "content_hash": CONTENT_HASH,
            "project": None,
        },
    )

    assert returned == str(point_id)
    client.upsert.assert_awaited_once()
    kwargs = client.upsert.call_args.kwargs
    assert kwargs["collection_name"] == IMAGE_COLLECTION == "images"
    assert kwargs["points"][0].id == str(point_id)


@pytest.mark.asyncio
async def test_find_images_by_image_id_scrolls_image_collection():
    """find_images_by_image_id (#145): scroll con filtro por image_id en la
    colección de imágenes, paginación completa hasta offset None."""
    client = AsyncMock()
    punto = MagicMock()
    punto.payload = {"image_id": IMAGE_ID, "content_hash": "abc"}
    client.scroll.return_value = ([punto], None)
    repo = VectorRepository(client=client)

    payloads = await repo.find_images_by_image_id(IMAGE_ID)

    assert payloads == [{"image_id": IMAGE_ID, "content_hash": "abc"}]
    client.scroll.assert_awaited_once()
    kwargs = client.scroll.call_args.kwargs
    assert kwargs["collection_name"] == IMAGE_COLLECTION


@pytest.mark.asyncio
async def test_find_images_by_image_id_vacio():
    """Sin puntos con ese image_id: lista vacía (el llamador decide)."""
    client = AsyncMock()
    client.scroll.return_value = ([], None)
    repo = VectorRepository(client=client)

    assert await repo.find_images_by_image_id("inexistente") == []

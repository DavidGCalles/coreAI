"""
Suite ADR-010-A-004 (#147): familia imagen por inbox — veneno determinista,
multiplicidad por diseño, paridad con documentos y contrato publicado v2.

Cierra la cobertura explícita del alcance del issue: el veneno de frontera
(archivo ausente, extensión no permitida, imagen truncada/corrupta con PIL,
>25 MB, extensión mentirosa, SVG renombrado) y el rechazo del data URI en
frontera ya están cubiertos en test_contract_registry.py (#144); el handler
con lectura del inbox y el hash disonante, en test_image_vectorization_handler.py
(#145). Aquí, en nivel de suite de familia:

- Paridad estructural con documentos (ADR-010): mismo volumen inbox, mismo
  charset de id/ext, mismo techo de 25 MB, misma convención de path
  data/inbox/<id>.<ext> y mismo extra="forbid" contra claves fantasma.
- Contrato publicado coreai://contracts/tasks/vectorize_image_event sin la
  clave `image` y con `image_id` obligatorio.
- Multiplicidad por diseño (ADR-010-A #110): re-dispatch idéntico del mismo
  archivo = tarea nueva = punto NUEVO (point_id = task.id), nunca colapsa.
- Hash disonante sobre image_id ya registrado = ImageHashMismatchError,
  veneno determinista sin reintento (clasificación en
  test_failure_classification.py).

Todo hermético: inbox monkeypatheado a tmp_path, gateway y Qdrant mockeados
(mismo patrón que test_image_vectorization_handler.py y
test_adr010_suite_documento.py).
"""

import base64
import hashlib
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from src.contracts import registry as contracts_registry
from src.contracts import task_contract_registry, contract_uri
from src.db.models import Task, TaskStatus
from src.schemas.tasks import TaskType
from src.workers.task_router import (
    ImageHashMismatchError,
    handle_vectorize_image_event,
)
from src.repositories.vector import IMAGE_COLLECTION
from src.workers.failure_classification import es_fallo_determinista

# 1x1 JPEG real (decodifica con PIL): mismos bytes que el fixture del handler.
VALID_IMAGE_BYTES = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjI"
    "yMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAABAAEDASIAAhEBAxEB/"
    "8QAFQABAQAAAAAAAAAAAAAAAAAAAAP/xAAUEAEAAAAAAAAAAAAAAAAAAAA/8QAFQEBAQAAAAAAAAAA"
    "AAAAAAAAAAX/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oADAMBAAIRAxEAPwCdABmX/9k="
)

IMAGE_ID = "foto-suite-adr010a"
EXT = "jpg"
CONTENT_HASH = hashlib.sha256(VALID_IMAGE_BYTES).hexdigest()

SESSION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
ENTITY_ID = uuid.UUID("99999999-9999-9999-9999-999999999999")


# =====================================================================
# HELPERS
# =====================================================================

def _session_result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _db_session():
    db_session = MagicMock()
    db_session.entity_id = ENTITY_ID
    return db_session


def _tarea(task_id) -> Task:
    return Task(
        id=task_id,
        session_id=SESSION_ID,
        status=TaskStatus.RUNNING,
        payload={
            "task_type": TaskType.VECTORIZE_IMAGE_EVENT.value,
            "image_id": IMAGE_ID,
            "ext": EXT,
            "project": "coreai",
            "domain": "system",
            "visibility": "private",
        },
    )


def _session_mock():
    session_mock = AsyncMock()
    session_mock.add = MagicMock()
    session_mock.rollback = AsyncMock()
    session_mock.execute.return_value = _session_result(_db_session())
    return session_mock


def _gateway_response():
    from src.schemas.llm import EmbeddingResponse
    return EmbeddingResponse.model_validate({
        "model": "infinity/data/clip_model",
        "data": [{"embedding": [0.1, 0.2, 0.3], "index": 0}],
        "usage": {"prompt_tokens": 2429, "total_tokens": 2429},
    })


def _qdrant_mock(scroll_points):
    qdrant_mock = AsyncMock()
    qdrant_mock.scroll.return_value = (scroll_points, None)
    return qdrant_mock


def _inbox(tmp_path, monkeypatch, contenido=VALID_IMAGE_BYTES):
    monkeypatch.setattr(contracts_registry, "IMAGE_INBOX_DIR", tmp_path)
    (tmp_path / f"{IMAGE_ID}.{EXT}").write_bytes(contenido)


def _punto_previo(content_hash):
    punto = MagicMock()
    punto.payload = {"image_id": IMAGE_ID, "content_hash": content_hash}
    return punto


async def _dispatch(qdrant_mock, task_id):
    """Ejecuta el handler real con gateway/Qdrant/repos mockeados."""
    with patch("src.workers.task_router.get_qdrant_client", new=AsyncMock(return_value=qdrant_mock)), \
         patch("src.workers.task_router.LLMClient") as llm_cls, \
         patch("src.workers.task_router.EntityRepository") as entity_cls:
        llm = AsyncMock()
        llm.generate_embedding.return_value = _gateway_response()
        llm_cls.return_value = llm
        entity_cls.return_value.get_slug = AsyncMock(return_value="david")
        await handle_vectorize_image_event(_tarea(task_id), _session_mock())
    return llm


# =====================================================================
# PARIDAD ESTRUCTURAL CON DOCUMENTOS (ADR-010)
# =====================================================================

class TestParidadConDocumentos:
    """Misma convención de captura para archivos: el inbox es el mismo volumen
    y las reglas de id/ext/tamaño son clavadas a las de documentos."""

    def test_mismo_directorio_inbox(self):
        assert contracts_registry.IMAGE_INBOX_DIR == contracts_registry.DOCUMENT_INBOX_DIR

    def test_mismo_charset_de_id_y_ext(self):
        assert contracts_registry.IMAGE_ID_PATTERN == contracts_registry.DOCUMENT_ID_PATTERN
        assert contracts_registry.IMAGE_EXT_PATTERN == contracts_registry.DOCUMENT_EXT_PATTERN

    def test_mismo_techo_de_25mb(self):
        assert contracts_registry.IMAGE_MAX_BYTES == contracts_registry.DOCUMENT_MAX_BYTES == 25 * 1024 * 1024

    def test_misma_convencion_de_path(self):
        """data/inbox/<id>.<ext> por construcción en ambos: el cliente manda
        identificadores, jamás paths."""
        p_img = contracts_registry.IMAGE_INBOX_DIR / f"{IMAGE_ID}.{EXT}"
        p_doc = contracts_registry.DOCUMENT_INBOX_DIR / f"doc-x.txt"
        assert p_img.parent == p_doc.parent
        assert p_img.name == f"{IMAGE_ID}.{EXT}"

    def test_ambos_contratos_rechazan_claves_fantasma(self):
        """extra="forbid" en ambos (heredan TaskPayloadContract): el data URI
        muere en imagen igual que el base64 de documento en documentos."""
        # Imagen: clave `image` (data URI) es fantasma → ValidationError
        with pytest.raises(ValidationError):
            contracts_registry.VectorizeImageEventPayload.model_validate({
                "image_id": IMAGE_ID, "ext": EXT, "image": "data:image/jpeg;base64,AAAA",
            })
        # Documento: clave base64 fantasma → ValidationError
        with pytest.raises(ValidationError):
            contracts_registry.VectorizeDocumentEventPayload.model_validate({
                "document_id": "doc-x", "ext": "txt", "content_base64": "JVBERi0...",
            })


# =====================================================================
# CONTRATO PUBLICADO v2 (sin clave `image`)
# =====================================================================

class TestContratoPublicadoV2:
    def test_schema_sin_image_con_image_id_obligatorio(self):
        schema = task_contract_registry.schema(TaskType.VECTORIZE_IMAGE_EVENT)
        assert "image" not in schema["properties"]
        assert "image_id" in schema["properties"]
        assert "image_id" in schema["required"]
        assert "ext" in schema["properties"]

    def test_uri_del_contrato(self):
        assert contract_uri(TaskType.VECTORIZE_IMAGE_EVENT) == "coreai://contracts/tasks/vectorize_image_event"

    def test_catalogo_publica_la_convencion_inbox(self):
        entry = next(
            e for e in task_contract_registry.catalog()
            if e["task_type"] == "vectorize_image_event"
        )
        assert entry["uri"] == "coreai://contracts/tasks/vectorize_image_event"
        assert "inbox" in entry["description"]
        assert "image_id" in entry["description"]


# =====================================================================
# MULTIPLICIDAD POR DISEÑO (ADR-010-A #110)
# =====================================================================

class TestMultiplicidadPorDiseno:
    @pytest.mark.asyncio
    async def test_dos_dispatches_identicos_producen_dos_puntos(self, tmp_path, monkeypatch):
        """Re-dispatch idéntico del mismo archivo (mismo image_id, mismo hash)
        con tarea nueva = PUNTO NUEVO: point_id = task.id se mantiene, la
        ráfaga densifica el recall en vez de colapsar."""
        _inbox(tmp_path, monkeypatch)
        task_a = uuid.uuid4()
        task_b = uuid.uuid4()

        # Primer dispatch: no hay puntos previos con ese image_id
        qdrant_a = _qdrant_mock(scroll_points=[])
        await _dispatch(qdrant_a, task_a)
        # Segundo dispatch: ya existe un punto con el MISMO hash → converge y crea otro
        qdrant_b = _qdrant_mock(scroll_points=[_punto_previo(CONTENT_HASH)])
        await _dispatch(qdrant_b, task_b)

        upsert_a = qdrant_a.upsert.call_args.kwargs["points"][0]
        upsert_b = qdrant_b.upsert.call_args.kwargs["points"][0]
        # Dos puntos DISTINTOS (uno por tarea), misma referencia de archivo
        assert upsert_a.id == str(task_a)
        assert upsert_b.id == str(task_b)
        assert upsert_a.id != upsert_b.id
        assert upsert_a.payload["image_id"] == upsert_b.payload["image_id"] == IMAGE_ID
        assert upsert_a.payload["content_hash"] == upsert_b.payload["content_hash"] == CONTENT_HASH
        # Ambos en la colección de imágenes
        assert qdrant_a.upsert.call_args.kwargs["collection_name"] == IMAGE_COLLECTION
        assert qdrant_b.upsert.call_args.kwargs["collection_name"] == IMAGE_COLLECTION


# =====================================================================
# VENENO DETERMINISTA: HASH DISONANTE (ADR-010-A-002 #145)
# =====================================================================

class TestHashDisonanteEsVeneno:
    @pytest.mark.asyncio
    async def test_hash_disonante_falla_sin_reintento_ni_embedding(self, tmp_path, monkeypatch):
        """image_id ya registrado con otro contenido: ImageHashMismatchError,
        determinista, sin gastar tokens ni upsert. La versión nueva debe entrar
        con otro image_id."""
        _inbox(tmp_path, monkeypatch, contenido=b"contenido distinto al registrado")
        qdrant_mock = _qdrant_mock(scroll_points=[_punto_previo("f" * 64)])

        with patch("src.workers.task_router.get_qdrant_client", new=AsyncMock(return_value=qdrant_mock)), \
             patch("src.workers.task_router.LLMClient") as llm_cls, \
             patch("src.workers.task_router.EntityRepository") as entity_cls:
            llm = AsyncMock()
            llm_cls.return_value = llm
            entity_cls.return_value.get_slug = AsyncMock(return_value="david")
            with pytest.raises(ImageHashMismatchError) as exc_info:
                await handle_vectorize_image_event(_tarea(uuid.uuid4()), _session_mock())

        assert es_fallo_determinista(exc_info.value) is True
        assert IMAGE_ID in str(exc_info.value)
        llm.generate_embedding.assert_not_awaited()
        qdrant_mock.upsert.assert_not_awaited()

    def test_image_hash_mismatch_clasificado_determinista(self):
        """Contrato de clasificación: el hash disonante muere en FAILED a la
        primera (cero reintentos), igual que el resto de venenos de familia."""
        assert es_fallo_determinista(ImageHashMismatchError("hash disonante")) is True

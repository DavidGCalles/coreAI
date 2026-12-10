"""
Suite ADR-010-007 (#143): familia documento — point_id UUIDv5 determinista,
metadata dual completa (Qdrant + Postgres) y convergencia del re-dispatch.

Cierra la cobertura explícita que quedaba del alcance del issue: contrato,
veneno de frontera, clasificación determinista y publicación de resources ya
están cubiertos en test_contract_registry.py, test_failure_classification.py,
test_document_handler.py y test_mcp_contract_resources.py (#138/#139/#140/#141).
Aquí: point_id determinista por (document_id, chunk_index) en TODOS los
chunks, set exacto de metadatos del upsert dual con el texto del chunk en la
fuente relacional, y convergencia idéntica del re-dispatch.

Todo hermético: inbox monkeypatheado a tmp_path y repos mockeados (mismo
patrón que test_document_handler.py; conftest.py ya dispone el pool del
engine por test, lección ADR-011-001).
"""

import hashlib
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.contracts import registry as contracts_registry
from src.db.models import DomainType, Task, TaskStatus, Visibility
from src.schemas.tasks import TaskType
from src.workers import task_router
from src.workers.task_router import (
    DOCUMENT_POINT_NAMESPACE,
    handle_vectorize_document_event,
)

DOC_ID = "doc-suite-adr010"
ENTITY_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
SESSION_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")

PARRAFOS = [
    "parrafo uno del documento",
    "parrafo dos del documento",
    "parrafo tres del documento",
]

# Set exacto del payload Qdrant del upsert dual de documento (ADR-010-004)
EXPECTED_PAYLOAD_KEYS = {
    "tenant_id", "owner", "content", "document_id", "chunk_index",
    "total_chunks", "page", "ext", "content_hash", "title", "project",
    "domain", "visibility",
}


def _tarea() -> Task:
    return Task(
        id=uuid.uuid4(),
        session_id=SESSION_ID,
        status=TaskStatus.PENDING,
        payload={
            "task_type": TaskType.VECTORIZE_DOCUMENT_EVENT.value,
            "document_id": DOC_ID,
            "ext": "txt",
            "title": "Doc suite ADR-010",
            "project": "coreai",
            "domain": "SYSTEM",
            "visibility": "PRIVATE",
        },
    )


def _sesion_mock() -> AsyncMock:
    db_session = MagicMock()
    db_session.entity_id = ENTITY_ID
    result = MagicMock()
    result.scalar_one_or_none.return_value = db_session
    session = AsyncMock()
    session.execute.return_value = result
    return session


def _embedding_respuesta(tokens: int = 7):
    resp = MagicMock()
    resp.data = [MagicMock(embedding=[0.1, 0.2, 0.3])]
    resp.model = "text-embedding"
    resp.usage = MagicMock(total_tokens=tokens)
    return resp


def _repos_mock(locate_return=None):
    vector_repo = MagicMock()
    vector_repo.locate_point = AsyncMock(return_value=locate_return)
    vector_repo.upsert = AsyncMock(return_value="ok")
    event_repo = MagicMock()
    event_repo.upsert = AsyncMock()
    audit_repo = MagicMock()
    audit_repo.create = AsyncMock()
    llm = MagicMock()
    llm.generate_embedding = AsyncMock(return_value=_embedding_respuesta())
    return vector_repo, event_repo, audit_repo, llm


@contextmanager
def _deps_mock(vector_repo, event_repo, audit_repo, llm):
    with patch.object(task_router, "get_qdrant_client", new=AsyncMock(return_value=MagicMock())), \
         patch.object(task_router, "VectorRepository", return_value=vector_repo), \
         patch.object(task_router, "EventRepository", return_value=event_repo), \
         patch.object(task_router, "LLMAuditRepository", return_value=audit_repo), \
         patch.object(task_router, "EntityRepository") as entity_cls, \
         patch.object(task_router, "LLMClient", return_value=llm):
        entity_cls.return_value.get_slug = AsyncMock(return_value="david")
        yield


def _escribir_inbox(tmp_path, monkeypatch, contenido: bytes) -> str:
    monkeypatch.setattr(contracts_registry, "DOCUMENT_INBOX_DIR", tmp_path)
    (tmp_path / f"{DOC_ID}.txt").write_bytes(contenido)
    return hashlib.sha256(contenido).hexdigest()


def _ids_esperados(n: int) -> list:
    return [uuid.uuid5(DOCUMENT_POINT_NAMESPACE, f"{DOC_ID}:{i}") for i in range(n)]


class TestPointIdDeterminista:
    """point_id = UUIDv5(DOCUMENT_POINT_NAMESPACE, f"{document_id}:{chunk_index}")."""

    @pytest.mark.asyncio
    async def test_todos_los_chunks_llevan_uuidv5_determinista(self, tmp_path, monkeypatch):
        contenido = "\n\n".join(PARRAFOS).encode("utf-8")
        _escribir_inbox(tmp_path, monkeypatch, contenido)
        vector_repo, event_repo, audit_repo, llm = _repos_mock()
        with _deps_mock(vector_repo, event_repo, audit_repo, llm):
            await handle_vectorize_document_event(_tarea(), _sesion_mock())

        ids = _ids_esperados(len(PARRAFOS))
        # Event ES el punto: id = point_id en Postgres
        event_ids = [c.kwargs["id"] for c in event_repo.upsert.await_args_list]
        assert event_ids == ids
        # Qdrant: entity_id del upsert = mismo point_id
        qdrant_ids = [c.kwargs["entity_id"] for c in vector_repo.upsert.await_args_list]
        assert qdrant_ids == ids
        # Y son exactamente el UUIDv5 documentado del namespace de documentos
        assert ids[0] == uuid.uuid5(DOCUMENT_POINT_NAMESPACE, f"{DOC_ID}:0")

    @pytest.mark.asyncio
    async def test_mismos_point_id_en_dos_dispatches(self, tmp_path, monkeypatch):
        contenido = "\n\n".join(PARRAFOS).encode("utf-8")
        hash_real = _escribir_inbox(tmp_path, monkeypatch, contenido)
        ids = _ids_esperados(len(PARRAFOS))

        # Primer dispatch (punto 0 aún no existe) y re-dispatch (hash idéntico ya registrado)
        for locate in (None, ("documents", {"content_hash": hash_real})):
            vector_repo, event_repo, audit_repo, llm = _repos_mock(locate_return=locate)
            with _deps_mock(vector_repo, event_repo, audit_repo, llm):
                await handle_vectorize_document_event(_tarea(), _sesion_mock())
            assert [c.kwargs["id"] for c in event_repo.upsert.await_args_list] == ids
            assert [c.kwargs["entity_id"] for c in vector_repo.upsert.await_args_list] == ids


class TestMetadataDualCompleta:
    """Upsert dual con el set exacto de metadatos; el texto del chunk vive en el Event."""

    @pytest.mark.asyncio
    async def test_payload_qdrant_set_exacto_y_valores_por_chunk(self, tmp_path, monkeypatch):
        contenido = "\n\n".join(PARRAFOS).encode("utf-8")
        hash_real = _escribir_inbox(tmp_path, monkeypatch, contenido)
        vector_repo, event_repo, audit_repo, llm = _repos_mock()
        with _deps_mock(vector_repo, event_repo, audit_repo, llm):
            await handle_vectorize_document_event(_tarea(), _sesion_mock())

        assert vector_repo.upsert.await_count == len(PARRAFOS)
        for i, call in enumerate(vector_repo.upsert.await_args_list):
            payload = call.kwargs["payload"]
            assert set(payload.keys()) == EXPECTED_PAYLOAD_KEYS
            assert payload["document_id"] == DOC_ID
            assert payload["chunk_index"] == i
            assert payload["total_chunks"] == len(PARRAFOS)
            assert payload["content"] == PARRAFOS[i]
            assert payload["content_hash"] == hash_real
            assert payload["ext"] == "txt"
            assert payload["page"] is None
            assert payload["title"] == "Doc suite ADR-010"
            assert payload["project"] == "coreai"
            assert payload["domain"] == DomainType.SYSTEM.value
            assert payload["visibility"] == Visibility.PRIVATE.value
            assert payload["owner"] == "david"
            assert payload["tenant_id"] == str(ENTITY_ID)

    @pytest.mark.asyncio
    async def test_event_es_el_punto_con_texto_del_chunk(self, tmp_path, monkeypatch):
        contenido = "\n\n".join(PARRAFOS).encode("utf-8")
        _escribir_inbox(tmp_path, monkeypatch, contenido)
        vector_repo, event_repo, audit_repo, llm = _repos_mock()
        with _deps_mock(vector_repo, event_repo, audit_repo, llm):
            await handle_vectorize_document_event(_tarea(), _sesion_mock())

        ids = _ids_esperados(len(PARRAFOS))
        assert event_repo.upsert.await_count == len(PARRAFOS)
        for i, call in enumerate(event_repo.upsert.await_args_list):
            assert call.kwargs["id"] == ids[i]
            assert call.kwargs["entity_id"] == ENTITY_ID
            assert call.kwargs["content"] == PARRAFOS[i]
            assert call.kwargs["domain"] == DomainType.SYSTEM
            assert call.kwargs["visibility"] == Visibility.PRIVATE


class TestConvergenciaReDispatch:
    @pytest.mark.asyncio
    async def test_re_dispatch_identico_converge_sin_duplicar(self, tmp_path, monkeypatch):
        contenido = "\n\n".join(PARRAFOS).encode("utf-8")
        hash_real = _escribir_inbox(tmp_path, monkeypatch, contenido)
        vector_repo, event_repo, audit_repo, llm = _repos_mock(
            locate_return=("documents", {"content_hash": hash_real})
        )
        with _deps_mock(vector_repo, event_repo, audit_repo, llm):
            await handle_vectorize_document_event(_tarea(), _sesion_mock())
        # Converge: mismos point_id, un upsert por chunk en cada store, una sola auditoría
        assert [c.kwargs["id"] for c in event_repo.upsert.await_args_list] == _ids_esperados(len(PARRAFOS))
        assert vector_repo.upsert.await_count == len(PARRAFOS)
        assert audit_repo.create.await_count == 1

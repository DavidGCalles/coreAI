"""
Tests del handler de ingesta de documentos (ADR-010-004, #140).

Dos niveles, todo hermético (cero DB, cero Qdrant, cero gateway, cero disco
compartido — el inbox se monkeypathea a tmp_path):
- Helpers puros: chunking por ventana (overlap determinista) y parseo
  (txt/md reales; pdf mockeando pypdf.PdfReader).
- Handler con mocks: happy path txt, inmutabilidad por contenido (hash
  disonante = fallo determinista; re-dispatch idéntico converge) y archivo
  desaparecido = ValueError.
"""

import hashlib
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.contracts import registry as contracts_registry
from src.db.models import Task, TaskStatus
from src.schemas.tasks import TaskType
from src.workers import task_router
from src.workers.task_router import (
    DOCUMENT_POINT_NAMESPACE,
    DocumentHashMismatchError,
    _chunk_por_ventana,
    _parsear_documento,
    handle_vectorize_document_event,
)
from src.workers.failure_classification import es_fallo_determinista


DOC_ID = "doc-prueba"
ENTITY_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


# =====================================================================
# HELPERS PUROS
# =====================================================================

class TestChunkPorVentana:
    def test_texto_corto_cabe_en_un_chunk(self):
        assert _chunk_por_ventana("hola mundo") == ["hola mundo"]

    def test_ventana_con_overlap_determinista(self):
        texto = " ".join(f"p{i}" for i in range(20))
        chunks = _chunk_por_ventana(texto, max_tokens=8, overlap=2)
        # paso = 8 - 2 = 6 → inicios 0, 6, 12, 18 (el último tapa hasta el final)
        assert chunks[0] == "p0 p1 p2 p3 p4 p5 p6 p7"
        assert chunks[1] == "p6 p7 p8 p9 p10 p11 p12 p13"
        assert chunks[-1].split()[-1] == "p19"
        # determinismo: mismo texto, mismos chunks
        assert chunks == _chunk_por_ventana(texto, max_tokens=8, overlap=2)

    def test_texto_vacio(self):
        assert _chunk_por_ventana("   ") == []


class TestParsearDocumento:
    def test_txt_por_parrafos(self):
        raw = "primer parrafo\n\nsegundo parrafo".encode("utf-8")
        chunks = _parsear_documento(raw, "txt")
        assert [c["text"] for c in chunks] == ["primer parrafo", "segundo parrafo"]
        assert all(c["page"] is None for c in chunks)

    def test_md_por_secciones(self):
        raw = "# Titulo\n\nintro\n\n## Apartado\n\ncuerpo".encode("utf-8")
        chunks = _parsear_documento(raw, "md")
        textos = [c["text"] for c in chunks]
        assert any("Titulo" in t and "intro" in t for t in textos)
        assert any("Apartado" in t and "cuerpo" in t for t in textos)

    def test_pdf_por_paginas(self):
        pagina1 = MagicMock()
        pagina1.extract_text.return_value = "texto de la pagina uno"
        pagina2 = MagicMock()
        pagina2.extract_text.return_value = "texto de la pagina dos"
        reader = MagicMock()
        reader.pages = [pagina1, pagina2]
        with patch("pypdf.PdfReader", return_value=reader):
            chunks = _parsear_documento(b"%PDF-1.4 falso", "pdf")
        assert [c["page"] for c in chunks] == [1, 2]
        assert chunks[0]["text"] == "texto de la pagina uno"


# =====================================================================
# HANDLER CON MOCKS
# =====================================================================

def _tarea() -> Task:
    return Task(
        id=uuid.uuid4(),
        session_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        status=TaskStatus.PENDING,
        payload={
            "task_type": TaskType.VECTORIZE_DOCUMENT_EVENT.value,
            "document_id": DOC_ID,
            "ext": "txt",
            "title": "Doc de prueba",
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
    event_repo.create = AsyncMock()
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


@pytest.mark.asyncio
async def test_handler_happy_path_txt(tmp_path, monkeypatch):
    monkeypatch.setattr(contracts_registry, "DOCUMENT_INBOX_DIR", tmp_path)
    contenido = "parrafo uno del documento\n\nparrafo dos del documento".encode("utf-8")
    (tmp_path / f"{DOC_ID}.txt").write_bytes(contenido)
    hash_esperado = hashlib.sha256(contenido).hexdigest()

    vector_repo, event_repo, audit_repo, llm = _repos_mock(locate_return=None)
    with _deps_mock(vector_repo, event_repo, audit_repo, llm):
        await handle_vectorize_document_event(_tarea(), _sesion_mock())

    # Upsert dual: 2 chunks → 2 Event (id = UUIDv5 determinista) + 2 upsert
    assert event_repo.upsert.await_count == 2
    assert vector_repo.upsert.await_count == 2
    primera = event_repo.upsert.await_args_list[0].kwargs
    assert primera["id"] == uuid.uuid5(DOCUMENT_POINT_NAMESPACE, f"{DOC_ID}:0")
    assert primera["content"] == "parrafo uno del documento"
    payload_q = vector_repo.upsert.await_args_list[0].kwargs["payload"]
    assert payload_q["document_id"] == DOC_ID
    assert payload_q["content_hash"] == hash_esperado
    assert payload_q["chunk_index"] == 0
    assert payload_q["total_chunks"] == 2
    assert payload_q["page"] is None
    assert audit_repo.create.await_count == 1


@pytest.mark.asyncio
async def test_handler_hash_disonante_es_fallo_determinista(tmp_path, monkeypatch):
    monkeypatch.setattr(contracts_registry, "DOCUMENT_INBOX_DIR", tmp_path)
    (tmp_path / f"{DOC_ID}.txt").write_bytes(b"contenido nuevo")

    vector_repo, event_repo, audit_repo, llm = _repos_mock(
        locate_return=("documents", {"content_hash": "hash-viejo"})
    )
    with _deps_mock(vector_repo, event_repo, audit_repo, llm):
        with pytest.raises(DocumentHashMismatchError) as exc:
            await handle_vectorize_document_event(_tarea(), _sesion_mock())
    assert es_fallo_determinista(exc.value) is True
    vector_repo.upsert.assert_not_awaited()
    event_repo.upsert.assert_not_awaited()
    event_repo.create.assert_not_awaited()


@pytest.mark.asyncio
async def test_handler_redispatch_identico_converge(tmp_path, monkeypatch):
    monkeypatch.setattr(contracts_registry, "DOCUMENT_INBOX_DIR", tmp_path)
    contenido = b"mismo contenido siempre"
    (tmp_path / f"{DOC_ID}.txt").write_bytes(contenido)
    hash_real = hashlib.sha256(contenido).hexdigest()

    vector_repo, event_repo, audit_repo, llm = _repos_mock(
        locate_return=("documents", {"content_hash": hash_real})
    )
    with _deps_mock(vector_repo, event_repo, audit_repo, llm):
        await handle_vectorize_document_event(_tarea(), _sesion_mock())
    # Converge: reescribe los mismos point_id, sin error
    assert vector_repo.upsert.await_count == 1
    assert event_repo.upsert.await_count == 1


@pytest.mark.asyncio
async def test_handler_archivo_desaparecido(tmp_path, monkeypatch):
    monkeypatch.setattr(contracts_registry, "DOCUMENT_INBOX_DIR", tmp_path)
    # Sin archivo en el inbox
    vector_repo, event_repo, audit_repo, llm = _repos_mock()
    with _deps_mock(vector_repo, event_repo, audit_repo, llm):
        with pytest.raises(ValueError) as exc:
            await handle_vectorize_document_event(_tarea(), _sesion_mock())
    assert "inbox" in str(exc.value)
    assert es_fallo_determinista(exc.value) is True

"""
Tests unitarios del recall síncrono read-only (ADR-005-002, #37) con recall
tipado por search_type (ADR-010-005, #141).

Dos capas, sin BD real: la política (HybridMemoryManager.recall_text /
recall_document / recall_image, con gateway y Qdrant mockeados) y la capa
fina MCP (handle_recall_tool, con el manager mockeado).

Decisiones que estos tests defienden (26 oct):
- Sweep por el catálogo DomainType + merge global por score + top_k tras
  el merge: el ranking es de la consulta, no de la colección.
- Colección inexistente = MissingCollectionError EXPLÍCITO y ANTES de
  embeber: un fallo de inicialización no se disfraza de no-match honesto.
- Dif-cero: el recall no escribe NADA — ni factura en llm_audit, ni
  commit, ni upsert. La consulta (texto o imagen) es embed efímero.
- Simetría de superficie: project, owner, top_k y umbral viajan igual en
  texto e imagen; sin filtro de tenant (identidad multi-tenant diferida).
- La tool valida la forma en el borde, ANTES de abrir sesión.
- DoD: tools/list son EXACTAMENTE las cuatro de tasks + las dos de recall + la de registro runtime (#128).

Titularidad (ADR-012-005, #116):
- Paridad retrocompatible: sin filtro de owner = comportamiento actual
  (filters.owner es None, nadie pierde acceso al subir la familia).
- Con filtro A: solo puntos owner=A — el filtro viaja a TODAS las
  colecciones del sweep y a la colección de imágenes (simetría).
- El hit devuelve el owner del punto: titularidad visible, nunca silenciosa.

Recall tipado (ADR-010-005, #141):
- Sin search_type el comportamiento es idéntico (default semantic) — test
  de paridad explícito.
- search_type=document delega en recall_document: todos los chunks del
  documento ordenados por chunk_index, sin embed (cero factura, dif-cero).
- La frontera valida el contrato del search_type ANTES de abrir sesión:
  document sin document_id, document_id fuera de charset o claves del otro
  tipo → isError sin sesión.
"""

import base64
import io
import uuid

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from PIL import Image

from src.schemas.llm import (
    EmbeddingResponse,
    IMAGE_EMBEDDING_MODEL,
    TEXT_EMBEDDING_MODEL,
)
from src.schemas.memory import DomainType
from src.contracts.search_registry import SearchType
from src.schemas.recall import (
    MemoryHit,
    RecallImageRequest,
    RecallResponse,
    RecallTextRequest,
)
from src.repositories.vector import IMAGE_COLLECTION
from src.managers.memory_manager import HybridMemoryManager, MissingCollectionError
from src.mcp.tools.recall_tools import get_recall_tools, handle_recall_tool
from src.mcp.tools.task_tools import get_task_tools
from src.mcp.tools.entity_tools import get_entity_tools

def _data_uri_jpeg_real() -> str:
    """JPEG real generado con PIL — el mismo mínimo viable del contrato de
    imagen (patrón de test_contract_registry): la frontera exige imagen
    decodificable y un base64 artesanal ya no pasa. El fixture original de
    este archivo tenía el cuerpo base64 corrupto (403 caracteres, padding
    inválido) y rebotaba en la validación de RecallImageRequest."""
    imagen = Image.new("RGB", (2, 2), (255, 0, 0))
    buffer = io.BytesIO()
    imagen.save(buffer, format="JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()


VALID_IMAGE_DATA_URI = _data_uri_jpeg_real()
DOC_POINT_ID = "11111111-1111-1111-1111-111111111111"
CONV_POINT_ID = "22222222-2222-2222-2222-222222222222"
SYS_POINT_ID = "33333333-3333-3333-3333-333333333333"
IMG_POINT_ID = "44444444-4444-4444-4444-444444444444"


# =====================================================================
# HELPERS (Datos Sintéticos)
# =====================================================================

def _scored_point(point_id, score, payload):
    """ScoredPoint crudo de Qdrant: id, score y payload plano."""
    point = MagicMock()
    point.id = point_id
    point.score = score
    point.payload = payload
    return point


def _embedding_response(embedding=(0.115, 0.224, -0.332), model="text-embedding"):
    return EmbeddingResponse.model_validate({
        "model": model,
        "data": [{"embedding": list(embedding), "index": 0}],
        "usage": {"prompt_tokens": 8, "total_tokens": 8},
    })


def _manager(vector_repo, llm_response):
    """Manager con todos los collaborators mockeados: política pura, sin BD."""
    session = AsyncMock()
    session.add = MagicMock()
    audit_repo = AsyncMock()
    llm = AsyncMock()
    llm.generate_embedding.return_value = llm_response
    manager = HybridMemoryManager(
        session=session,
        relational_repo=MagicMock(),
        vector_repo=vector_repo,
        audit_repo=audit_repo,
        llm_client=llm,
    )
    return manager, session, audit_repo, llm


def _assert_dif_cero(session, audit_repo, vector_repo):
    """DoD del recall read-only: NI UNA escritura cruza la frontera."""
    audit_repo.create.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()
    session.rollback.assert_not_awaited()
    session.flush.assert_not_awaited()
    vector_repo.upsert.assert_not_awaited()


class _SessionCM:
    """Stand-in del async context manager de AsyncSessionLocal."""
    def __init__(self):
        self.session = AsyncMock()

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc_info):
        return False


# =====================================================================
# CAPA DE POLÍTICA: recall_text (sweep + merge + top_k)
# =====================================================================

@pytest.mark.asyncio
async def test_recall_text_sweep_merge_y_top_k():
    """
    Sweep completo por el catálogo DomainType, merge global por score y
    top_k DESPUÉS del merge: el tercer hit (0.81) cae aunque su colección
    devolviera su propio límite.
    """
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation", "system"}
    vector_repo.search.side_effect = [
        [_scored_point(DOC_POINT_ID, 0.93, {"content": "hit de documento", "project": "elios-workshop"})],
        [_scored_point(CONV_POINT_ID, 0.88, {"content": "hit de conversación", "session_id": "sesion-1"})],
        [_scored_point(SYS_POINT_ID, 0.81, {"content": "hit de sistema"})],
    ]
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_text(
        query="¿qué piezas se registraron?",
        project="elios-workshop",
        top_k=2,
        score_threshold=0.7,
    )

    # 1. Sweep: una búsqueda por cada colección del catálogo, en orden
    assert vector_repo.search.await_count == 3
    dominios = [call.kwargs["domain"] for call in vector_repo.search.call_args_list]
    assert dominios == [DomainType.DOCUMENT, DomainType.CONVERSATION, DomainType.SYSTEM]

    # 2. Filtros planos: project opcional + el top_k como limit de cada
    #    búsqueda parcial. Paridad retrocompatible (ADR-012-005): sin filtro
    #    de owner, filters.owner es None — comportamiento actual.
    filters = vector_repo.search.call_args_list[0].kwargs["filters"]
    assert filters.tenant_id is None  # diferimiento defendido: sin filtro de tenant
    assert filters.project == "elios-workshop"
    assert filters.owner is None
    assert filters.limit == 2
    assert filters.score_threshold == 0.7

    # 3. Merge global por score, top_k tras el merge; cada hit lleva su dominio
    assert len(hits) == 2
    assert [hit.score for hit in hits] == [0.93, 0.88]
    assert [hit.domain for hit in hits] == ["document", "conversation"]
    assert hits[0].point_id == DOC_POINT_ID
    assert hits[0].content == "hit de documento"
    assert hits[0].project == "elios-workshop"
    assert hits[0].owner is None  # punto sin owner en el payload: None, no inventado
    assert hits[1].session_id == "sesion-1"

    # 4. Embed EFÍMERO de consulta: grupo de texto, input = la query
    llm.generate_embedding.assert_awaited_once()
    request = llm.generate_embedding.call_args[0][0]
    assert request.model == TEXT_EMBEDDING_MODEL == "text-embedding"
    assert request.input == "¿qué piezas se registraron?"
    assert request.modality is None

    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_text_filtro_owner_viaja_a_todo_el_sweep():
    """
    [ADR-012-005] #116, DoD: con filtro A, la búsqueda de cada colección
    del sweep lleva owner=A — la titularidad se respeta como filtro en
    TODAS las colecciones, no solo en la primera.
    """
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation", "system"}
    vector_repo.search.return_value = []
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    await manager.recall_text(query="memorias del taller", owner="coreai-worker")

    assert vector_repo.search.await_count == 3
    for call in vector_repo.search.call_args_list:
        assert call.kwargs["filters"].owner == "coreai-worker"
    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_text_hit_devuelve_owner_del_punto():
    """
    [ADR-012-005] #116: la titularidad viaja en el hit — clave plana del
    payload al contrato de salida, nunca silenciosa (mismo criterio que el
    entity_id del dispatch en el #113).
    """
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation", "system"}
    vector_repo.search.side_effect = [
        [_scored_point(DOC_POINT_ID, 0.93, {"content": "hit de documento", "owner": "coreai-worker"})],
        [],
        [],
    ]
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_text(query="memorias del taller", owner="coreai-worker")

    assert len(hits) == 1
    assert hits[0].owner == "coreai-worker"
    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_text_no_match_honesto():
    """Tres colecciones vacías a este umbral = lista vacía, sin drama."""
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation", "system"}
    vector_repo.search.return_value = []
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_text(query="nada que ver")

    assert hits == []
    assert vector_repo.search.await_count == 3
    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_text_coleccion_inexistente_suena_antes_de_embeber():
    """
    Colección de texto ausente = MissingCollectionError ANTES del embed:
    un fallo de inicialización del sustrato NO es un no-match honesto
    (decisión de David, 26 oct — los errores suenan).
    """
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation"}  # sin system
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    with pytest.raises(MissingCollectionError) as exc_info:
        await manager.recall_text(query="memorias")

    assert "system" in str(exc_info.value)
    # El gateway ni se toca: la denegación es ANTES de pagar el embed
    llm.generate_embedding.assert_not_awaited()
    vector_repo.search.assert_not_awaited()


# =====================================================================
# CAPA DE POLÍTICA: recall_document (ADR-010-005, #141)
# =====================================================================

@pytest.mark.asyncio
async def test_recall_document_devuelve_chunks_ordenados_por_chunk_index():
    """
    DoD del issue #141: search_type=document devuelve TODOS los chunks del
    documento ordenados por chunk_index, con score=None (sin consulta que
    puntuar) y document_id/chunk_index visibles en el hit.
    """
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation", "system"}
    # Llegan desordenados a propósito: el orden canónico lo pone el manager
    vector_repo.scroll_documents.return_value = [
        ("system", "p-2", {"content": "chunk 2", "document_id": "informe", "chunk_index": 2, "project": "elios"}),
        ("system", "p-0", {"content": "chunk 0", "document_id": "informe", "chunk_index": 0, "project": "elios"}),
        ("document", "p-1", {"content": "chunk 1", "document_id": "informe", "chunk_index": 1, "project": "elios", "owner": "coreai-worker"}),
    ]
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_document("informe", project="elios")

    vector_repo.scroll_documents.assert_awaited_once_with("informe", project="elios", owner=None)
    assert [hit.chunk_index for hit in hits] == [0, 1, 2]
    assert [hit.point_id for hit in hits] == ["p-0", "p-1", "p-2"]
    assert all(hit.score is None for hit in hits)
    assert all(hit.document_id == "informe" for hit in hits)
    assert hits[0].content == "chunk 0"
    assert [hit.domain for hit in hits] == ["system", "document", "system"]  # cada hit lleva su colección de origen
    assert hits[1].owner == "coreai-worker"
    # Sin consulta: el gateway ni se toca, y dif-cero total
    llm.generate_embedding.assert_not_awaited()
    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_document_filtra_owner_y_project():
    """Los filtros project/owner viajan al scroll, igual que al sweep semántico."""
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation", "system"}
    vector_repo.scroll_documents.return_value = []
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_document("informe", project="elios", owner="coreai-worker")

    assert hits == []  # documento sin chunks = lista vacía honesta
    vector_repo.scroll_documents.assert_awaited_once_with(
        "informe", project="elios", owner="coreai-worker"
    )
    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_document_coleccion_inexistente_suena():
    """Mismo criterio que recall_text: colección ausente = MissingCollectionError."""
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation"}  # sin system
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    with pytest.raises(MissingCollectionError) as exc_info:
        await manager.recall_document("informe")

    assert "system" in str(exc_info.value)
    vector_repo.scroll_documents.assert_not_awaited()
    _assert_dif_cero(session, audit_repo, vector_repo)


# =====================================================================
# CAPA DE POLÍTICA: recall_image (identify, superficie simétrica)
# =====================================================================

@pytest.mark.asyncio
async def test_recall_image_happy_path():
    """
    Simetría con el texto: mismos filtros planos, mismo hit plano — sobre
    el espacio de visión. El punto de imagen no lleva content: su payload
    ancla sesión y proyecto.
    """
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"images"}
    vector_repo.search.return_value = [
        _scored_point(IMG_POINT_ID, 0.62, {"session_id": "sesion-1", "project": "elios-workshop"}),
    ]
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_image(
        image_data_uri=VALID_IMAGE_DATA_URI,
        project="elios-workshop",
        top_k=5,
        score_threshold=0.5,
    )

    assert len(hits) == 1
    hit = hits[0]
    assert hit.domain == IMAGE_COLLECTION == "images"
    assert hit.point_id == IMG_POINT_ID
    assert hit.score == 0.62
    assert hit.content is None  # el punto de imagen no lleva texto
    assert hit.session_id == "sesion-1"
    assert hit.project == "elios-workshop"

    # Embed efímero de imagen: grupo de visión + modality (BUG-004 #58)
    llm.generate_embedding.assert_awaited_once()
    request = llm.generate_embedding.call_args[0][0]
    assert request.model == IMAGE_EMBEDDING_MODEL == "image-embedding"
    assert request.input == VALID_IMAGE_DATA_URI
    assert request.modality == "image"

    # Búsqueda contra la colección de imágenes, filtros idénticos a los de texto
    call = vector_repo.search.call_args
    assert call.kwargs["domain"] == IMAGE_COLLECTION
    assert call.kwargs["filters"].tenant_id is None
    assert call.kwargs["filters"].project == "elios-workshop"
    assert call.kwargs["filters"].owner is None  # paridad: sin filtro = None
    assert call.kwargs["filters"].score_threshold == 0.5

    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_image_filtro_owner_simetrico():
    """
    [ADR-012-005] #116, simetría decidida por David: el filtro de
    titularidad también viaja al recall visual — los puntos de imagen
    llevan owner estampado desde el #115, la identify los filtra igual.
    """
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"images"}
    vector_repo.search.return_value = [
        _scored_point(IMG_POINT_ID, 0.62, {"session_id": "sesion-1", "owner": "e2e-vision-115"}),
    ]
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_image(
        image_data_uri=VALID_IMAGE_DATA_URI,
        owner="e2e-vision-115",
        top_k=5,
        score_threshold=0.5,
    )

    call = vector_repo.search.call_args
    assert call.kwargs["filters"].owner == "e2e-vision-115"
    assert len(hits) == 1
    assert hits[0].owner == "e2e-vision-115"  # titularidad visible en el hit
    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_image_hit_devuelve_content_registrado():
    """
    BUG-009 (#84): asimetría de contenido cerrada. Un punto de imagen
    registrado CON descripción la devuelve en el content del hit — el hit
    responde 'qué es esto', no es un puntero opaco. Sin descripción en el
    punto, content=None (comportamiento actual intacto, retrocompatible).
    """
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"images"}
    vector_repo.search.return_value = [
        _scored_point(IMG_POINT_ID, 0.71, {
            "session_id": "sesion-1",
            "project": "elios-workshop",
            "content": "Llave allen de 14 mm marcada en el mango",
        }),
        _scored_point(uuid.uuid4(), 0.63, {"session_id": "sesion-2"}),
    ]
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_image(
        image_data_uri=VALID_IMAGE_DATA_URI,
        top_k=5,
        score_threshold=0.5,
    )

    assert len(hits) == 2
    assert hits[0].content == "Llave allen de 14 mm marcada en el mango"
    assert hits[1].content is None  # punto sin descripción: None, no inventado
    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_image_no_match_honesto():
    """Nada sobre el umbral de visión = lista vacía. Sin inventar matches."""
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"images"}
    vector_repo.search.return_value = []
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    hits = await manager.recall_image(
        image_data_uri=VALID_IMAGE_DATA_URI, score_threshold=0.5,
    )

    assert hits == []
    _assert_dif_cero(session, audit_repo, vector_repo)


@pytest.mark.asyncio
async def test_recall_image_coleccion_inexistente_suena():
    """Sin colección 'images' no hay recall visual: error explícito, no vacío."""
    vector_repo = AsyncMock()
    vector_repo.collection_names.return_value = {"document", "conversation", "system"}
    manager, session, audit_repo, llm = _manager(vector_repo, _embedding_response())

    with pytest.raises(MissingCollectionError) as exc_info:
        await manager.recall_image(image_data_uri=VALID_IMAGE_DATA_URI)

    assert IMAGE_COLLECTION in str(exc_info.value)
    llm.generate_embedding.assert_not_awaited()
    vector_repo.search.assert_not_awaited()


# =====================================================================
# CAPA FINA MCP: handle_recall_tool
# =====================================================================

@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.LLMClient")
@patch("src.mcp.tools.recall_tools.HybridMemoryManager")
@patch("src.mcp.tools.recall_tools.get_qdrant_client", new_callable=AsyncMock)
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_context_happy_path(
    mock_session_local, mock_get_qdrant, mock_manager_class, mock_llm_class
):
    """Capa fina: valida, delega en el manager y serializa RecallResponse."""
    mock_session_local.return_value = _SessionCM()

    hit = MemoryHit(
        point_id=SYS_POINT_ID, domain="system", score=0.9,
        content="memoria del taller", session_id=None, project=None, owner=None,
    )
    manager = AsyncMock()
    manager.recall_text.return_value = [hit]
    mock_manager_class.return_value = manager

    response = await handle_recall_tool("coreai_search_context", {
        "query": "memorias del taller",
        "top_k": 3,
    })

    assert response["isError"] is False
    parsed = RecallResponse.model_validate_json(response["content"][0]["text"])
    assert len(parsed.hits) == 1
    assert parsed.hits[0].domain == "system"

    # Delegación pura: los defaults del contrato viajan explícitos al manager
    manager.recall_text.assert_awaited_once_with(
        query="memorias del taller",
        project=None,
        owner=None,
        top_k=3,
        score_threshold=0.7,
    )


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.LLMClient")
@patch("src.mcp.tools.recall_tools.HybridMemoryManager")
@patch("src.mcp.tools.recall_tools.get_qdrant_client", new_callable=AsyncMock)
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_context_paridad_sin_search_type(
    mock_session_local, mock_get_qdrant, mock_manager_class, mock_llm_class
):
    """
    DoD de paridad (#141): sin search_type el comportamiento es IDÉNTICO a
    search_type='semantic' explícito — misma delegación al manager.
    """
    mock_session_local.return_value = _SessionCM()
    manager = AsyncMock()
    manager.recall_text.return_value = []
    mock_manager_class.return_value = manager

    await handle_recall_tool("coreai_search_context", {"query": "memorias", "top_k": 2})
    await handle_recall_tool(
        "coreai_search_context", {"query": "memorias", "top_k": 2, "search_type": "semantic"}
    )

    assert manager.recall_text.await_count == 2
    for call in manager.recall_text.call_args_list:
        assert call.kwargs == {
            "query": "memorias",
            "project": None,
            "owner": None,
            "top_k": 2,
            "score_threshold": 0.7,
        }
    manager.recall_document.assert_not_awaited()


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.LLMClient")
@patch("src.mcp.tools.recall_tools.HybridMemoryManager")
@patch("src.mcp.tools.recall_tools.get_qdrant_client", new_callable=AsyncMock)
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_context_document_delega_en_recall_document(
    mock_session_local, mock_get_qdrant, mock_manager_class, mock_llm_class
):
    """search_type=document: delega en recall_document, jamas en recall_text."""
    mock_session_local.return_value = _SessionCM()

    hit = MemoryHit(
        point_id=DOC_POINT_ID, domain="document", score=None,
        content="chunk 0 del informe", document_id="informe", chunk_index=0,
        project="elios", owner=None, session_id=None,
    )
    manager = AsyncMock()
    manager.recall_document.return_value = [hit]
    mock_manager_class.return_value = manager

    response = await handle_recall_tool("coreai_search_context", {
        "search_type": "document",
        "document_id": "informe",
        "project": "elios",
    })

    assert response["isError"] is False
    parsed = RecallResponse.model_validate_json(response["content"][0]["text"])
    assert len(parsed.hits) == 1
    assert parsed.hits[0].chunk_index == 0
    assert parsed.hits[0].document_id == "informe"
    assert parsed.hits[0].score is None

    manager.recall_document.assert_awaited_once_with(
        document_id="informe", project="elios", owner=None
    )
    manager.recall_text.assert_not_awaited()


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_document_sin_document_id_no_abre_sesion(mock_session_local):
    """Contrato document exige document_id: sin él, isError ANTES de sesión."""
    response = await handle_recall_tool("coreai_search_context", {
        "search_type": "document",
    })
    assert response["isError"] is True
    mock_session_local.assert_not_called()


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_document_id_fuera_de_charset_no_abre_sesion(mock_session_local):
    """El charset restringido de la ingesta también rige en el recall."""
    response = await handle_recall_tool("coreai_search_context", {
        "search_type": "document",
        "document_id": "../etc/passwd",
    })
    assert response["isError"] is True
    mock_session_local.assert_not_called()


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_semantic_rechaza_claves_de_document(mock_session_local):
    """extra=forbid por tipo: con semantic, document_id es clave fantasma."""
    response = await handle_recall_tool("coreai_search_context", {
        "query": "x",
        "document_id": "informe",
    })
    assert response["isError"] is True
    mock_session_local.assert_not_called()


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_semantic_sin_query_no_abre_sesion(mock_session_local):
    """El contrato semantic exige query aunque el envelope la deje opcional."""
    response = await handle_recall_tool("coreai_search_context", {"top_k": 3})
    assert response["isError"] is True
    mock_session_local.assert_not_called()


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.LLMClient")
@patch("src.mcp.tools.recall_tools.HybridMemoryManager")
@patch("src.mcp.tools.recall_tools.get_qdrant_client", new_callable=AsyncMock)
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_context_con_owner_delega_el_filtro(
    mock_session_local, mock_get_qdrant, mock_manager_class, mock_llm_class
):
    """
    [ADR-012-005] #116: el owner del request viaja íntegro hasta el
    manager — la capa fina no filtra ni interpreta titularidad.
    """
    mock_session_local.return_value = _SessionCM()
    manager = AsyncMock()
    manager.recall_text.return_value = []
    mock_manager_class.return_value = manager

    response = await handle_recall_tool("coreai_search_context", {
        "query": "memorias del taller",
        "owner": "coreai-worker",
    })

    assert response["isError"] is False
    manager.recall_text.assert_awaited_once_with(
        query="memorias del taller",
        project=None,
        owner="coreai-worker",
        top_k=5,
        score_threshold=0.7,
    )


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.LLMClient")
@patch("src.mcp.tools.recall_tools.HybridMemoryManager")
@patch("src.mcp.tools.recall_tools.get_qdrant_client", new_callable=AsyncMock)
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_search_image_happy_path(
    mock_session_local, mock_get_qdrant, mock_manager_class, mock_llm_class
):
    """Simetría de superficie: search_image delega con el umbral de visión."""
    mock_session_local.return_value = _SessionCM()

    hit = MemoryHit(
        point_id=IMG_POINT_ID, domain="images", score=0.55,
        content=None, session_id="sesion-1", project="elios-workshop", owner=None,
    )
    manager = AsyncMock()
    manager.recall_image.return_value = [hit]
    mock_manager_class.return_value = manager

    response = await handle_recall_tool("coreai_search_image", {
        "image": VALID_IMAGE_DATA_URI,
    })

    assert response["isError"] is False
    manager.recall_image.assert_awaited_once_with(
        image_data_uri=VALID_IMAGE_DATA_URI,
        project=None,
        owner=None,
        top_k=5,
        score_threshold=0.5,
    )


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_args_malformados_no_abren_sesion(mock_session_local):
    """
    DoD de negativos: un argumento malformado jamás abre transacción —
    la validación de forma ocurre en el borde, ANTES de la sesión.
    """
    # top_k fuera de rango
    response = await handle_recall_tool("coreai_search_context", {
        "query": "x", "top_k": 0,
    })
    assert response["isError"] is True

    # SVG: el patrón raster lo rebota (misma regla que la ingesta)
    response = await handle_recall_tool("coreai_search_image", {
        "image": "data:image/svg+xml;base64,PHN2Zy8=",
    })
    assert response["isError"] is True

    # Clave desconocida (extra=forbid: schemas planos y cerrados)
    response = await handle_recall_tool("coreai_search_context", {
        "query": "x", "clave_inventada": 1,
    })
    assert response["isError"] is True

    # Owner vacío (min_length=1): un slug vacío no es una titularidad,
    # es un typo — la forma se valida en el borde, como el project.
    response = await handle_recall_tool("coreai_search_context", {
        "query": "x", "owner": "",
    })
    assert response["isError"] is True

    mock_session_local.assert_not_called()


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_imagen_corrupta_no_abre_sesion(mock_session_local):
    """Bytes que decodifican base64 pero no son imagen: el oráculo Pillow manda."""
    response = await handle_recall_tool("coreai_search_image", {
        "image": "data:image/png;base64,aGVsbG8=",  # "hello" no es un PNG
    })
    assert response["isError"] is True
    mock_session_local.assert_not_called()


@pytest.mark.asyncio
@patch("src.mcp.tools.recall_tools.LLMClient")
@patch("src.mcp.tools.recall_tools.HybridMemoryManager")
@patch("src.mcp.tools.recall_tools.get_qdrant_client", new_callable=AsyncMock)
@patch("src.mcp.tools.recall_tools.AsyncSessionLocal")
async def test_tool_missing_collection_error_es_iserror(
    mock_session_local, mock_get_qdrant, mock_manager_class, mock_llm_class
):
    """
    El error explícito del manager atraviesa la tool como isError=True:
    el cliente OYE que el sustrato no está inicializado.
    """
    mock_session_local.return_value = _SessionCM()
    manager = AsyncMock()
    manager.recall_text.side_effect = MissingCollectionError(
        "Recall bloqueado: colecciones inexistentes (system)."
    )
    mock_manager_class.return_value = manager

    response = await handle_recall_tool("coreai_search_context", {
        "query": "x",
    })

    assert response["isError"] is True
    assert "Recall bloqueado" in response["content"][0]["text"]


@pytest.mark.asyncio
async def test_tool_no_gestionada_revierta():
    """Router estricto: un nombre fuera de las dos tools de recall revienta."""
    with pytest.raises(ValueError):
        await handle_recall_tool("coreai_nonsense", {})


# =====================================================================
# DoD: SUPERFICIE EXACTA DEL SERVIDOR
# =====================================================================

def test_dod_tools_list_exacta():
    """
    DoD del bloque: tools/list son EXACTAMENTE las cuatro de tasks + las dos
    de recall + la de registro runtime (#128). El feature creep de superficie
    se defiende por test, no se asume por revisión (ADR-005: 'Tentación permanente').
    """
    names = (
        {tool.name for tool in get_task_tools()}
        | {tool.name for tool in get_recall_tools()}
        | {tool.name for tool in get_entity_tools()}
    )
    assert names == {
        "coreai_dispatch_task",
        "coreai_get_task",
        "coreai_list_tasks",
        "coreai_retry_failed_task",
        "coreai_search_context",
        "coreai_search_image",
        "coreai_register_entity",
    }


def test_dod_request_owner_es_opcional_y_retrocompatible():
    """
    DoD [ADR-012-005] #116: los schemas del recall aceptan el request SIN
    owner (retrocompatibilidad — un cliente de ayer no se rompe hoy) y el
    default es None, no un valor inventado.
    """
    base_text = {"query": "memorias"}
    base_image = {"image": VALID_IMAGE_DATA_URI}

    for arguments in (base_text,):
        request = RecallTextRequest.model_validate(arguments)
        assert request.owner is None

    request = RecallImageRequest.model_validate(base_image)
    assert request.owner is None


def test_dod_envelope_search_type_default_semantic_y_retrocompatible():
    """
    DoD [ADR-010-005] #141: sin search_type el envelope toma semantic (el
    comportamiento de siempre); query queda opcional en el envelope porque
    la obligatoriedad por tipo la fija el contrato de búsqueda en frontera.
    """
    request = RecallTextRequest.model_validate({"query": "memorias"})
    assert request.search_type == SearchType.SEMANTIC
    assert request.document_id is None

    request_doc = RecallTextRequest.model_validate(
        {"search_type": "document", "document_id": "informe-2026_q4"}
    )
    assert request_doc.search_type == SearchType.DOCUMENT
    assert request_doc.query is None

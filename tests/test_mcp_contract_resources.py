"""
Tests de la exposición de Contratos como MCP Resources (ADR-006-002, #42)
y de los contratos de búsqueda del recall tipado (ADR-010-005, #141).

Valida:
- resources/list publica DOS raíces navegables (coreai://contracts/tasks y
  coreai://contracts/search) + un resource por tipo contratado en cada una
  (URIs == contract_uri()/search_contract_uri(); catálogo listado == registry.list()).
- resources/read de cada raíz → índice (tipos, descripciones, URIs) == catalog(),
  con puntero cruzado a la otra raíz.
- resources/read por tipo → JSON Schema == registry.schema() (DoD: lo que lee
  el cliente es lo que validará la frontera — misma fuente de verdad).
- Negativos de protocolo: URI fuera del espacio, tipo inexistente y tipo sin
  contrato → MCPError -32002 explícito, no crash ni contenido vacío.

La comprobación manual en el MCP Inspector (DoD del issue) se documenta en
el propio issue #42.
"""

import json
import pytest

from mcp.shared.exceptions import MCPError

from src.schemas.tasks import TaskType
from src.contracts import (
    CONTRACT_URI_TEMPLATE,
    SEARCH_CONTRACT_URI_TEMPLATE,
    ConsolidateMemoryPayload,
    DocumentSearchPayload,
    SemanticSearchPayload,
    VectorizeDocumentEventPayload,
    VectorizeEventPayload,
    VectorizeImageEventPayload,
    AmendMemoryPointPayload,
    contract_uri,
    search_contract_registry,
    search_contract_uri,
    task_contract_registry,
)
from src.contracts.search_registry import SearchType
from src.mcp.resources.contract_resources import (
    CATALOG_MIME_TYPE,
    CONTRACTS_ROOT_URI,
    CONTRACT_MIME_TYPE,
    SEARCH_CONTRACTS_ROOT_URI,
    get_contract_resources,
    read_contract_resource,
)

MODEL_BY_TYPE = {
    "vectorize_event": VectorizeEventPayload,
    "consolidate_memory": ConsolidateMemoryPayload,
    "vectorize_image_event": VectorizeImageEventPayload,
    "amend_memory_point": AmendMemoryPointPayload,
    "vectorize_document_event": VectorizeDocumentEventPayload,
}

SEARCH_MODEL_BY_TYPE = {
    "semantic": SemanticSearchPayload,
    "document": DocumentSearchPayload,
}

TASKS_PREFIX = CONTRACTS_ROOT_URI + "/"
SEARCH_PREFIX = SEARCH_CONTRACTS_ROOT_URI + "/"


class TestResourcesList:
    """resources/list: las dos raíces + un resource por tipo contratado en cada una."""

    def test_list_includes_both_navigable_roots(self):
        resources = get_contract_resources()
        roots = {str(r.uri) for r in resources if r.mime_type == CATALOG_MIME_TYPE}
        assert roots == {CONTRACTS_ROOT_URI, SEARCH_CONTRACTS_ROOT_URI}
        for root in (r for r in resources if str(r.uri) in roots):
            assert root.description  # cada índice se explica a sí mismo

    def test_list_publishes_one_resource_per_contracted_task_type(self):
        resources = get_contract_resources()
        by_uri = {str(r.uri): r for r in resources}
        for task_type in task_contract_registry.list():
            uri = contract_uri(task_type)
            assert uri in by_uri, f"Falta el resource de {task_type}"
            resource = by_uri[uri]
            assert uri == CONTRACT_URI_TEMPLATE.format(task_type=task_type)
            assert resource.mime_type == CONTRACT_MIME_TYPE
            assert task_type in resource.name
            assert resource.description

    def test_list_publishes_one_resource_per_contracted_search_type(self):
        resources = get_contract_resources()
        by_uri = {str(r.uri): r for r in resources}
        for search_type in search_contract_registry.list():
            uri = search_contract_uri(search_type)
            assert uri in by_uri, f"Falta el resource de búsqueda {search_type}"
            resource = by_uri[uri]
            assert uri == SEARCH_CONTRACT_URI_TEMPLATE.format(search_type=search_type)
            assert resource.mime_type == CONTRACT_MIME_TYPE
            assert search_type in resource.name
            assert resource.description

    def test_list_matches_task_registry_catalog(self):
        """El catálogo de tareas listado == task_contract_registry.list()."""
        resources = get_contract_resources()
        listed_types = {
            str(r.uri).rsplit("/", 1)[-1]
            for r in resources
            if str(r.uri).startswith(TASKS_PREFIX)
        }
        assert listed_types == set(task_contract_registry.list())

    def test_list_matches_search_registry_catalog(self):
        """El catálogo de búsqueda listado == search_contract_registry.list()."""
        resources = get_contract_resources()
        listed_types = {
            str(r.uri).rsplit("/", 1)[-1]
            for r in resources
            if str(r.uri).startswith(SEARCH_PREFIX)
        }
        assert listed_types == set(search_contract_registry.list())


class TestReadTaskRoot:
    """resources/read sobre la raíz de tareas → índice (modelo mental REST previsto)."""

    @pytest.mark.asyncio
    async def test_read_root_returns_catalog_index(self):
        result = await read_contract_resource(CONTRACTS_ROOT_URI)
        assert len(result.contents) == 1
        content = result.contents[0]
        assert str(content.uri) == CONTRACTS_ROOT_URI
        assert content.mime_type == CATALOG_MIME_TYPE

        index = json.loads(content.text)
        assert index["catalog"] == CONTRACTS_ROOT_URI
        assert index["contract_uri_template"] == CONTRACT_URI_TEMPLATE
        assert index["contracts"] == task_contract_registry.catalog()
        # Puntero cruzado a la raíz de búsqueda (ADR-010-005)
        assert index["search_catalog"] == SEARCH_CONTRACTS_ROOT_URI

    @pytest.mark.asyncio
    async def test_every_uri_in_the_task_index_is_resolvable(self):
        """DoD de navegabilidad: cada URI que publica el índice se puede leer."""
        result = await read_contract_resource(CONTRACTS_ROOT_URI)
        index = json.loads(result.contents[0].text)
        for entry in index["contracts"]:
            schema_result = await read_contract_resource(entry["uri"])
            assert len(schema_result.contents) == 1


class TestReadSearchRoot:
    """resources/read sobre la raíz de búsqueda → índice del recall tipado."""

    @pytest.mark.asyncio
    async def test_read_search_root_returns_catalog_index(self):
        result = await read_contract_resource(SEARCH_CONTRACTS_ROOT_URI)
        assert len(result.contents) == 1
        content = result.contents[0]
        assert str(content.uri) == SEARCH_CONTRACTS_ROOT_URI
        assert content.mime_type == CATALOG_MIME_TYPE

        index = json.loads(content.text)
        assert index["catalog"] == SEARCH_CONTRACTS_ROOT_URI
        assert index["contract_uri_template"] == SEARCH_CONTRACT_URI_TEMPLATE
        assert index["contracts"] == search_contract_registry.catalog()
        # Puntero cruzado a la raíz de tareas
        assert index["tasks_catalog"] == CONTRACTS_ROOT_URI

    @pytest.mark.asyncio
    async def test_every_uri_in_the_search_index_is_resolvable(self):
        result = await read_contract_resource(SEARCH_CONTRACTS_ROOT_URI)
        index = json.loads(result.contents[0].text)
        for entry in index["contracts"]:
            schema_result = await read_contract_resource(entry["uri"])
            assert len(schema_result.contents) == 1


class TestReadTaskContractByType:
    """resources/read por tipo de tarea: la aserción de igualdad del DoD."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("task_type", sorted(task_contract_registry.list()))
    async def test_read_returns_the_schema_the_dispatch_validates(self, task_type):
        """Lo que lee el cliente == lo que validará el dispatch (fuente única)."""
        result = await read_contract_resource(contract_uri(task_type))
        assert len(result.contents) == 1
        content = result.contents[0]
        assert content.mime_type == CONTRACT_MIME_TYPE

        # Igualdad contra el registro (la superficie que usa la frontera)...
        assert json.loads(content.text) == task_contract_registry.schema(
            TaskType(task_type)
        )
        # ...y contra el modelo del contrato (cero duplicación).
        assert json.loads(content.text) == MODEL_BY_TYPE[task_type].model_json_schema()

    @pytest.mark.asyncio
    async def test_read_schema_embeds_field_descriptions(self):
        """El schema viaja con las descripciones de los campos: contrato autónomo."""
        result = await read_contract_resource(contract_uri("vectorize_event"))
        schema = json.loads(result.contents[0].text)
        assert "content" in schema["properties"]
        assert schema["properties"]["content"]["description"]

    @pytest.mark.asyncio
    async def test_image_contract_v2_is_published_by_reference(self):
        """ADR-010-A-001 (#144): el contrato re-publicado documenta la
        convención del path por image_id y ya NO tiene la clave image — el
        data URI murió por completo."""
        result = await read_contract_resource(contract_uri("vectorize_image_event"))
        schema = json.loads(result.contents[0].text)
        assert "image_id" in schema["properties"]
        assert "image_id" in schema.get("required", [])
        assert "image" not in schema["properties"]
        assert "image" not in schema.get("required", [])


class TestReadSearchContractByType:
    """resources/read por search_type: mismo DoD de igualdad que las tareas."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("search_type", sorted(search_contract_registry.list()))
    async def test_read_returns_the_schema_the_recall_validates(self, search_type):
        """Lo que lee el cliente == lo que validará la frontera del recall."""
        result = await read_contract_resource(search_contract_uri(search_type))
        assert len(result.contents) == 1
        content = result.contents[0]
        assert content.mime_type == CONTRACT_MIME_TYPE

        assert json.loads(content.text) == search_contract_registry.schema(
            SearchType(search_type)
        )
        assert json.loads(content.text) == SEARCH_MODEL_BY_TYPE[search_type].model_json_schema()

    @pytest.mark.asyncio
    async def test_document_contract_is_published(self):
        """DoD explícito del issue #141: contrato en coreai://contracts/search/document."""
        result = await read_contract_resource("coreai://contracts/search/document")
        schema = json.loads(result.contents[0].text)
        assert "document_id" in schema["properties"]
        assert "document_id" in schema.get("required", [])
        assert "query" not in schema["properties"]  # el contrato document no admite query


class TestReadErrors:
    """Negativos de protocolo: error explícito, no crash ni contenido vacío."""

    @pytest.mark.asyncio
    async def test_uri_outside_contract_namespace(self):
        with pytest.raises(MCPError) as exc_info:
            await read_contract_resource("coreai://other/thing")
        assert exc_info.value.error.code == -32002
        assert CONTRACTS_ROOT_URI in exc_info.value.error.message
        assert SEARCH_CONTRACTS_ROOT_URI in exc_info.value.error.message

    @pytest.mark.asyncio
    async def test_unknown_task_type(self):
        with pytest.raises(MCPError) as exc_info:
            await read_contract_resource(CONTRACTS_ROOT_URI + "/banana")
        assert exc_info.value.error.code == -32002
        assert "banana" in exc_info.value.error.message
        # El catálogo contratado viaja en el error (autocorrección del agente)
        assert "vectorize_event" in exc_info.value.error.message

    @pytest.mark.asyncio
    async def test_unknown_search_type(self):
        with pytest.raises(MCPError) as exc_info:
            await read_contract_resource(SEARCH_CONTRACTS_ROOT_URI + "/banana")
        assert exc_info.value.error.code == -32002
        assert "banana" in exc_info.value.error.message
        assert "document" in exc_info.value.error.message  # catálogo de búsqueda en el error

    @pytest.mark.asyncio
    async def test_stub_type_without_contract(self):
        """Un TaskType real pero SIN contrato (init_session) también es -32002."""
        with pytest.raises(MCPError) as exc_info:
            await read_contract_resource(contract_uri(TaskType.INIT_SESSION))
        assert exc_info.value.error.code == -32002
        assert "tiene contrato registrado" in exc_info.value.error.message

    @pytest.mark.asyncio
    async def test_missing_uri_is_invalid_params(self):
        with pytest.raises(MCPError) as exc_info:
            await read_contract_resource(None)
        assert exc_info.value.error.code == -32602

    @pytest.mark.asyncio
    async def test_uri_with_trailing_segment_is_not_resolvable(self):
        with pytest.raises(MCPError) as exc_info:
            await read_contract_resource(contract_uri("vectorize_event") + "/extra")
        assert exc_info.value.error.code == -32002

    @pytest.mark.asyncio
    async def test_search_uri_with_trailing_segment_is_not_resolvable(self):
        with pytest.raises(MCPError) as exc_info:
            await read_contract_resource("coreai://contracts/search/document/extra")
        assert exc_info.value.error.code == -32002

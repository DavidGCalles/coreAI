"""
Tests del Registro de Contratos de Búsqueda (Recall Tipado) — ADR-010-005 (#141).

Valida el espejo del registry de tareas (ADR-006-001) por el lado de lectura:
- validate() acepta/rechaza argumentos por search_type (semantic, document)
- schema() coincide con model_json_schema() del modelo (cero duplicación)
- list()/catalog()/search_contract_uri(): catálogo y URIs
- Paridad retrocompatible: semantic sin search_type == comportamiento actual
- Negativo: search_type sin contrato → SearchContractNotRegisteredError
"""

import pytest
from pydantic import ValidationError

from src.contracts.search_registry import (
    SEARCH_CONTRACT_URI_TEMPLATE,
    DocumentSearchPayload,
    SearchContractNotRegisteredError,
    SearchContractRegistry,
    SearchType,
    SemanticSearchPayload,
    search_contract_registry,
    search_contract_uri,
)


class TestSemanticSearchContract:
    """semantic (default): query obligatoria + filtros actuales, mismos defaults."""

    def test_accepts_query_only_and_normalizes_defaults(self):
        validated = search_contract_registry.validate(SearchType.SEMANTIC, {"query": "memorias"})
        assert validated == {
            "query": "memorias",
            "project": None,
            "owner": None,
            "top_k": 5,
            "score_threshold": 0.7,
        }

    def test_paridad_con_el_recall_actual(self):
        """DoD de paridad: el contrato semantic materializa exactamente los
        defaults que hoy tiene RecallTextRequest — sin search_type el
        comportamiento es idéntico."""
        assert SemanticSearchPayload.load({"query": "x"}) == {
            "query": "x",
            "project": None,
            "owner": None,
            "top_k": 5,
            "score_threshold": 0.7,
        }

    def test_accepts_full_filters(self):
        validated = search_contract_registry.validate(
            SearchType.SEMANTIC,
            {"query": "x", "project": "elios", "owner": "coreai-worker", "top_k": 3, "score_threshold": 0.5},
        )
        assert validated["project"] == "elios"
        assert validated["owner"] == "coreai-worker"
        assert validated["top_k"] == 3
        assert validated["score_threshold"] == 0.5

    def test_rejects_missing_query(self):
        with pytest.raises(ValidationError):
            search_contract_registry.validate(SearchType.SEMANTIC, {})

    def test_rejects_empty_query(self):
        with pytest.raises(ValidationError):
            search_contract_registry.validate(SearchType.SEMANTIC, {"query": ""})

    def test_rejects_document_id_as_extra(self):
        """extra=forbid por tipo: con semantic, document_id es clave fantasma."""
        with pytest.raises(ValidationError):
            search_contract_registry.validate(
                SearchType.SEMANTIC, {"query": "x", "document_id": "doc-1"}
            )

    def test_rejects_top_k_fuera_de_rango(self):
        with pytest.raises(ValidationError):
            search_contract_registry.validate(SearchType.SEMANTIC, {"query": "x", "top_k": 0})


class TestDocumentSearchContract:
    """document: document_id obligatoria con charset de ingesta + project/owner opcionales."""

    def test_accepts_document_id_only(self):
        validated = search_contract_registry.validate(SearchType.DOCUMENT, {"document_id": "informe-2026_q4"})
        assert validated == {"document_id": "informe-2026_q4", "project": None, "owner": None}

    def test_accepts_project_and_owner(self):
        validated = search_contract_registry.validate(
            SearchType.DOCUMENT,
            {"document_id": "doc-1", "project": "elios", "owner": "coreai-worker"},
        )
        assert validated["project"] == "elios"
        assert validated["owner"] == "coreai-worker"

    def test_rejects_missing_document_id(self):
        with pytest.raises(ValidationError):
            search_contract_registry.validate(SearchType.DOCUMENT, {})

    @pytest.mark.parametrize(
        "bad",
        ["", "con/slash", "..", "../etc/passwd", "con espacio", "punto.interno", "a" * 129],
        ids=["vacio", "slash", "dotdot", "traversal", "espacio", "punto", "129chars"],
    )
    def test_rejects_document_id_fuera_de_charset(self, bad):
        """Mismo charset restringido que la ingesta (ADR-010-002): el path
        traversal queda excluido por construcción."""
        with pytest.raises(ValidationError):
            search_contract_registry.validate(SearchType.DOCUMENT, {"document_id": bad})

    def test_rejects_query_as_extra(self):
        """Con document no hay consulta: query es clave fantasma del contrato."""
        with pytest.raises(ValidationError):
            search_contract_registry.validate(
                SearchType.DOCUMENT, {"document_id": "doc-1", "query": "x"}
            )

    def test_rejects_top_k_as_extra(self):
        """document devuelve TODOS los chunks ordenados: top_k no aplica."""
        with pytest.raises(ValidationError):
            search_contract_registry.validate(
                SearchType.DOCUMENT, {"document_id": "doc-1", "top_k": 3}
            )


class TestRegistrySchemaListCatalogUri:
    def test_schema_matches_model_json_schema(self):
        assert search_contract_registry.schema(SearchType.SEMANTIC) == SemanticSearchPayload.model_json_schema()
        assert search_contract_registry.schema(SearchType.DOCUMENT) == DocumentSearchPayload.model_json_schema()

    def test_list_returns_contracted_catalog(self):
        assert set(search_contract_registry.list()) == {"semantic", "document"}

    def test_catalog_entries(self):
        catalog = {entry["search_type"]: entry for entry in search_contract_registry.catalog()}
        assert set(catalog) == {"semantic", "document"}
        assert catalog["document"]["uri"] == "coreai://contracts/search/document"
        assert catalog["semantic"]["uri"] == "coreai://contracts/search/semantic"
        assert catalog["document"]["description"]

    def test_search_contract_uri_accepts_enum_and_string(self):
        assert search_contract_uri(SearchType.DOCUMENT) == "coreai://contracts/search/document"
        assert search_contract_uri("semantic") == "coreai://contracts/search/semantic"
        assert search_contract_uri(SearchType.SEMANTIC) == SEARCH_CONTRACT_URI_TEMPLATE.format(
            search_type="semantic"
        )

    def test_has_contract(self):
        assert search_contract_registry.has_contract(SearchType.SEMANTIC)
        assert search_contract_registry.has_contract(SearchType.DOCUMENT)

    def test_unregistered_type_raises(self):
        """Un registro sin contrato lanza SearchContractNotRegisteredError: sin contrato no hay recall tipado."""
        empty = SearchContractRegistry()
        assert not empty.has_contract(SearchType.SEMANTIC)
        with pytest.raises(SearchContractNotRegisteredError):
            empty.validate(SearchType.SEMANTIC, {"query": "x"})
        with pytest.raises(SearchContractNotRegisteredError):
            empty.schema(SearchType.DOCUMENT)


class TestLoaderDelegation:
    def test_load_returns_normalized_dict(self):
        assert DocumentSearchPayload.load({"document_id": "doc-1"}) == {
            "document_id": "doc-1",
            "project": None,
            "owner": None,
        }

    def test_registry_validate_delegates_to_loader(self):
        assert search_contract_registry.validate(
            SearchType.DOCUMENT, {"document_id": "doc-1"}
        ) == DocumentSearchPayload.load({"document_id": "doc-1"})

"""
Registro de Contratos de Búsqueda (Recall Tipado) — ADR-010-005 (#141), hijo de ADR-010 (#93).

Espejo del registro de contratos de tarea (ADR-006-001, src/contracts/registry.py):
única fuente de verdad de la forma de los argumentos de coreai_search_context
por search_type. Cada search_type tiene contrato registrado, validado en
frontera y publicado como resource coreai://contracts/search/{search_type},
análogo al registry de tareas (ADR-006).

Regla estructural: ningún search_type es ejecutable sin contrato registrado.

v1:
- semantic (default, retrocompatible): query más los filtros actuales del
  recall de texto (project, owner, top_k, score_threshold).
- document: document_id obligatorio (mismo charset restringido que la
  ingesta de documentos, ADR-010-002) + project/owner opcionales; devuelve
  TODOS los chunks del documento ordenados por chunk_index, sin embedding
  de consulta (read-only puro).
"""

import inspect
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from src.contracts.registry import DOCUMENT_ID_PATTERN

SEARCH_CONTRACT_URI_TEMPLATE = "coreai://contracts/search/{search_type}"


class SearchType(StrEnum):
    """Tipos de búsqueda del recall tipado (ADR-010)."""

    SEMANTIC = "semantic"
    DOCUMENT = "document"


def search_contract_uri(search_type: "SearchType | str") -> str:
    """URI del resource del contrato de búsqueda (espejo de contract_uri)."""
    value = search_type.value if isinstance(search_type, SearchType) else str(search_type)
    return SEARCH_CONTRACT_URI_TEMPLATE.format(search_type=value)


class SearchContractNotRegisteredError(Exception):
    """El search_type solicitado no tiene contrato en el registro."""


class SearchPayloadContract(BaseModel):
    """Base de los contratos de búsqueda (ADR-010-005): valida y normaliza."""

    model_config = ConfigDict(extra="forbid")

    @classmethod
    def load(cls, arguments: dict[str, Any]) -> dict[str, Any]:
        """Valida los argumentos crudos de la tool contra el contrato y
        devuelve el dict normalizado (defaults materializados).

        Raises:
            pydantic.ValidationError: los argumentos violan el contrato.
        """
        return cls.model_validate(arguments).model_dump(mode="json")


class SemanticSearchPayload(SearchPayloadContract):
    """semantic (default): búsqueda semántica read-only — query más los filtros
    actuales del recall de texto (project, owner, top_k, score_threshold).
    Retrocompatible: sin search_type el comportamiento es idéntico al de
    siempre (mismos campos, mismos defaults)."""

    query: str = Field(..., min_length=1, description="Consulta en lenguaje natural. Obligatoria con search_type='semantic'.")
    project: str | None = Field(None, min_length=1, description="Solo puntos registrados bajo este proyecto. Opcional.")
    owner: str | None = Field(None, min_length=1, description="Solo puntos cuya titularidad sea este slug de entidad. Opcional: sin él, toda la memoria visible hoy.")
    top_k: int = Field(5, ge=1, le=50, description="Máximo número de resultados tras el merge global.")
    score_threshold: float = Field(0.7, ge=0.0, le=1.0, description="Similitud mínima para devolver un resultado; por debajo: no-match honesto.")


class DocumentSearchPayload(SearchPayloadContract):
    """document: devuelve TODOS los chunks del documento indicado, ordenados
    por chunk_index. Sin embedding de consulta (read-only puro, cero factura):
    el document_id referencia la ingesta del volumen (ADR-010-002/004) —
    mismo charset restringido, jamás un path."""

    document_id: str = Field(
        ...,
        pattern=DOCUMENT_ID_PATTERN,
        description=(
            "Identificador del documento ingerido (data/inbox/<document_id>.<ext>). "
            "Mismo charset restringido que la ingesta ^[A-Za-z0-9_-]{1,128}$: "
            "sin '/', sin '.', sin espacios. Obligatorio."
        ),
    )
    project: str | None = Field(None, min_length=1, description="Solo chunks registrados bajo este proyecto. Opcional.")
    owner: str | None = Field(None, min_length=1, description="Solo chunks cuya titularidad sea este slug de entidad. Opcional.")


class SearchContractRegistry:
    """Fuente única de verdad de los contratos de búsqueda (espejo de
    TaskContractRegistry para el lado de lectura)."""

    def __init__(self) -> None:
        self._contracts: dict[SearchType, type[SearchPayloadContract]] = {}

    def register(self, search_type: SearchType, contract: type[SearchPayloadContract]) -> None:
        """Da de alta el contrato de un search_type (idempotente)."""
        self._contracts[search_type] = contract

    def has_contract(self, search_type: SearchType) -> bool:
        """Indica si el tipo de búsqueda tiene contrato registrado."""
        return search_type in self._contracts

    def validate(self, search_type: SearchType, arguments: dict[str, Any]) -> dict[str, Any]:
        """Valida y normaliza los argumentos contra el contrato del tipo.

        Raises:
            SearchContractNotRegisteredError: el tipo no tiene contrato.
            pydantic.ValidationError: los argumentos violan el contrato.
        """
        return self._require(search_type).load(arguments)

    def schema(self, search_type: SearchType) -> dict[str, Any]:
        """JSON Schema del contrato."""
        return self._require(search_type).model_json_schema()

    def list(self) -> list[str]:
        """Catálogo de tipos de búsqueda contratados."""
        return sorted(search_type.value for search_type in self._contracts)

    def catalog(self) -> "list[dict[str, str]]":
        """Catálogo navegable de contratos de búsqueda: tipo, URI y descripción.

        Alimenta resources/list y la lectura de la raíz
        coreai://contracts/search. Misma fuente de verdad que validate() y
        schema(): se construye iterando _contracts, sin duplicación.
        """
        entries: list[dict[str, str]] = []
        for search_type, contract in sorted(self._contracts.items()):
            entries.append(
                {
                    "search_type": search_type.value,
                    "uri": search_contract_uri(search_type),
                    "description": (inspect.getdoc(contract) or "").strip(),
                }
            )
        return entries

    def _require(self, search_type: SearchType) -> type[SearchPayloadContract]:
        contract = self._contracts.get(search_type)
        if contract is None:
            raise SearchContractNotRegisteredError(
                f"El tipo de búsqueda '{search_type}' no tiene contrato registrado. "
                f"Sin contrato no hay recall tipado (ADR-010-005). "
                f"Tipos contratados: {', '.join(self.list()) or 'ninguno'}."
            )
        return contract


search_contract_registry = SearchContractRegistry()
search_contract_registry.register(SearchType.SEMANTIC, SemanticSearchPayload)
search_contract_registry.register(SearchType.DOCUMENT, DocumentSearchPayload)

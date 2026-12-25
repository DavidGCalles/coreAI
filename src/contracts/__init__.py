"""
Paquete de contratos (ADR-006 tareas + ADR-010-005 búsqueda tipada).

Registro central de contratos de tarea: la única fuente de verdad de la
forma del payload por TaskType. Registro espejo de contratos de búsqueda:
la única fuente de verdad de los argumentos del recall por search_type.
Ver ADR-006 (docs/adr/006-mcp-contracts.md) y ADR-010 (#93).
"""

from src.contracts.registry import (
    AmendMemoryPointPayload,
    CONTRACT_URI_TEMPLATE,
    ConsolidateMemoryPayload,
    ContractNotRegisteredError,
    DocumentInboxError,
    ImageInboxError,
    TaskContractRegistry,
    TaskPayloadContract,
    VectorizeDocumentEventPayload,
    VectorizeEventPayload,
    VectorizeImageEventPayload,
    contract_uri,
    task_contract_registry,
)
from src.contracts.search_registry import (
    SEARCH_CONTRACT_URI_TEMPLATE,
    DocumentSearchPayload,
    SearchContractNotRegisteredError,
    SearchContractRegistry,
    SearchPayloadContract,
    SearchType,
    SemanticSearchPayload,
    search_contract_registry,
    search_contract_uri,
)

__all__ = [
    "AmendMemoryPointPayload",
    "CONTRACT_URI_TEMPLATE",
    "ConsolidateMemoryPayload",
    "ContractNotRegisteredError",
    "DocumentInboxError",
    "ImageInboxError",
    "SEARCH_CONTRACT_URI_TEMPLATE",
    "DocumentSearchPayload",
    "SearchContractNotRegisteredError",
    "SearchContractRegistry",
    "SearchPayloadContract",
    "SearchType",
    "SemanticSearchPayload",
    "TaskContractRegistry",
    "TaskPayloadContract",
    "VectorizeDocumentEventPayload",
    "VectorizeEventPayload",
    "VectorizeImageEventPayload",
    "contract_uri",
    "search_contract_registry",
    "search_contract_uri",
    "task_contract_registry",
]

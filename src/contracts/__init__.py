"""
Paquete de contratos de tarea (ADR-006).

Registro central de contratos: la única fuente de verdad de la forma del
payload por TaskType. Ver ADR-006 (docs/adr/006-mcp-contracts.md).
"""

from src.contracts.registry import (
    AmendMemoryPointPayload,
    CONTRACT_URI_TEMPLATE,
    ConsolidateMemoryPayload,
    ContractNotRegisteredError,
    DocumentInboxError,
    TaskContractRegistry,
    TaskPayloadContract,
    VectorizeDocumentEventPayload,
    VectorizeEventPayload,
    VectorizeImageEventPayload,
    contract_uri,
    task_contract_registry,
)

__all__ = [
    "AmendMemoryPointPayload",
    "CONTRACT_URI_TEMPLATE",
    "ConsolidateMemoryPayload",
    "ContractNotRegisteredError",
    "DocumentInboxError",
    "TaskContractRegistry",
    "TaskPayloadContract",
    "VectorizeDocumentEventPayload",
    "VectorizeEventPayload",
    "VectorizeImageEventPayload",
    "contract_uri",
    "task_contract_registry",
]

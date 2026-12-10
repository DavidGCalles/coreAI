"""
Exposición de Contratos como MCP Resources — ADR-006-002 (#42) para contratos
de tarea y ADR-010-005 (#141) para contratos de búsqueda (recall tipado).

Descubrimiento antes que aplicación: el flujo del cliente empieza por
descubrir el contrato, y la frontera de validación presupone que este
catálogo ya existe.

Superficies — servidas TODAS desde los objetos de registro centrales: lo
que lee el cliente es exactamente lo que validará la frontera (fuente
única de verdad, cero duplicación).

- resources/list: dos raíces navegables (coreai://contracts/tasks y
  coreai://contracts/search) + un resource por tipo contratado en cada una.
- resources/read sobre cada raíz: índice del catálogo correspondiente
  (tipos, descripciones, URIs) con puntero cruzado a la otra raíz.
- resources/read sobre coreai://contracts/tasks/{task_type}: JSON Schema
  del payload del tipo (los Field descriptions van embebidos en el schema).
- resources/read sobre coreai://contracts/search/{search_type}: JSON Schema
  de los argumentos del recall para ese search_type.
"""

import json
import logging
import re

import mcp.types as types
from mcp.shared.exceptions import MCPError

from src.contracts import (
    CONTRACT_URI_TEMPLATE,
    SEARCH_CONTRACT_URI_TEMPLATE,
    search_contract_registry,
    task_contract_registry,
)
from src.contracts.search_registry import SearchType
from src.schemas.tasks import TaskType

logger = logging.getLogger(__name__)

# Códigos de error del protocolo (especificación MCP sobre JSON-RPC 2.0):
# -32002 Resource Not Found, -32602 Invalid params.
RESOURCE_NOT_FOUND = -32002
INVALID_PARAMS = -32602

CONTRACTS_ROOT_URI = CONTRACT_URI_TEMPLATE.rsplit("/", 1)[0]  # coreai://contracts/tasks
SEARCH_CONTRACTS_ROOT_URI = SEARCH_CONTRACT_URI_TEMPLATE.rsplit("/", 1)[0]  # coreai://contracts/search

# Template por tipo: segmento final sin '/', colgado de cada raíz.
_CONTRACT_URI_RE = re.compile("^" + re.escape(CONTRACTS_ROOT_URI) + r"/([^/]+)$")
_SEARCH_CONTRACT_URI_RE = re.compile("^" + re.escape(SEARCH_CONTRACTS_ROOT_URI) + r"/([^/]+)$")

CATALOG_MIME_TYPE = "application/json"           # la raíz es un índice, no un schema
CONTRACT_MIME_TYPE = "application/schema+json"   # el schema por tipo ES JSON Schema

ROOT_RESOURCE_NAME = "coreai-contracts-catalog"
ROOT_RESOURCE_DESCRIPTION = (
    "Índice del catálogo de contratos de tarea del Córtex Asíncrono: tipos "
    "contratados, sus descripciones y sus URIs (tipos despachables vía "
    "coreai_dispatch_task). Leer aquí es el punto de entrada del descubrimiento: "
    "cada URI de tipo devuelve el JSON Schema que validará el dispatch. "
    "Los contratos de búsqueda del recall tipado viven en "
    "coreai://contracts/search."
)

SEARCH_ROOT_RESOURCE_NAME = "coreai-search-contracts-catalog"
SEARCH_ROOT_RESOURCE_DESCRIPTION = (
    "Índice del catálogo de contratos de búsqueda del recall tipado de "
    "coreai_search_context: search_types contratados, sus descripciones y "
    "sus URIs. Leer aquí es el punto de entrada del descubrimiento del "
    "recall: cada URI de tipo devuelve el JSON Schema que validará la "
    "frontera del recall. Los contratos de tarea (dispatch) viven en "
    "coreai://contracts/tasks."
)

_SCHEMA_DISCLAIMER = (
    "Lo que lees aquí es EXACTAMENTE lo que validará la frontera de forma "
    "síncrona (misma fuente de verdad: el registro central)."
)


def _resource_not_found(message: str) -> MCPError:
    """Error de protocolo -32002: resource no resoluble por este servidor.

    MCPError en el SDK v2 toma (code, message, data) directamente — el
    TypedDict Error de mcp.types ya no existe en esa línea del SDK.
    """
    return MCPError(code=RESOURCE_NOT_FOUND, message=message)


def get_contract_resources() -> list[types.Resource]:
    """Catálogo publicado en resources/list: dos raíces + un resource por tipo contratado."""
    resources = [
        types.Resource(
            uri=CONTRACTS_ROOT_URI,
            name=ROOT_RESOURCE_NAME,
            description=ROOT_RESOURCE_DESCRIPTION,
            mimeType=CATALOG_MIME_TYPE,
        ),
        types.Resource(
            uri=SEARCH_CONTRACTS_ROOT_URI,
            name=SEARCH_ROOT_RESOURCE_NAME,
            description=SEARCH_ROOT_RESOURCE_DESCRIPTION,
            mimeType=CATALOG_MIME_TYPE,
        ),
    ]
    for entry in task_contract_registry.catalog():
        resources.append(
            types.Resource(
                uri=entry["uri"],
                name=f"contract:{entry['task_type']}",
                description=f"{entry['description']} {_SCHEMA_DISCLAIMER}",
                mimeType=CONTRACT_MIME_TYPE,
            )
        )
    for entry in search_contract_registry.catalog():
        resources.append(
            types.Resource(
                uri=entry["uri"],
                name=f"search-contract:{entry['search_type']}",
                description=f"{entry['description']} {_SCHEMA_DISCLAIMER}",
                mimeType=CONTRACT_MIME_TYPE,
            )
        )
    return resources


async def read_contract_resource(uri: str | None) -> types.ReadResourceResult:
    """Resuelve resources/read: raíz → índice del catálogo; template → JSON Schema.

    Raises:
        MCPError: -32602 si falta la URI; -32002 si la URI está fuera de los
        espacios de contratos, el tipo no existe o no tiene contrato registrado.
    """
    uri = (uri or "").strip()
    if not uri:
        raise MCPError(
            code=INVALID_PARAMS,
            message="resources/read requiere el parámetro 'uri' (string).",
        )

    # Raíz del catálogo de tareas: índice. El agente con modelo mental REST
    # que reciba la URI del catálogo en un error del dispatch la resuelve
    # tal cual. Incluye puntero cruzado a la raíz de búsqueda.
    if uri == CONTRACTS_ROOT_URI:
        index = {
            "catalog": CONTRACTS_ROOT_URI,
            "contract_uri_template": CONTRACT_URI_TEMPLATE,
            "search_catalog": SEARCH_CONTRACTS_ROOT_URI,
            "contracts": task_contract_registry.catalog(),
        }
        logger.debug("resources/read del catálogo de contratos de tarea (raíz)")
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mimeType=CATALOG_MIME_TYPE,
                    text=json.dumps(index, ensure_ascii=False, indent=2),
                )
            ]
        )

    # Raíz del catálogo de búsqueda: índice con puntero cruzado a tareas.
    if uri == SEARCH_CONTRACTS_ROOT_URI:
        index = {
            "catalog": SEARCH_CONTRACTS_ROOT_URI,
            "contract_uri_template": SEARCH_CONTRACT_URI_TEMPLATE,
            "tasks_catalog": CONTRACTS_ROOT_URI,
            "contracts": search_contract_registry.catalog(),
        }
        logger.debug("resources/read del catálogo de contratos de búsqueda (raíz)")
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mimeType=CATALOG_MIME_TYPE,
                    text=json.dumps(index, ensure_ascii=False, indent=2),
                )
            ]
        )

    # Template de contrato de tarea: coreai://contracts/tasks/{task_type}
    match = _CONTRACT_URI_RE.match(uri)
    if match is not None:
        raw_task_type = match.group(1)
        try:
            task_type = TaskType(raw_task_type)
        except ValueError:
            contracted = ", ".join(task_contract_registry.list()) or "ninguno"
            raise _resource_not_found(
                f"'{raw_task_type}' no es un TaskType del sistema. "
                f"Tipos con contrato: {contracted}."
            )

        if not task_contract_registry.has_contract(task_type):
            contracted = ", ".join(task_contract_registry.list()) or "ninguno"
            raise _resource_not_found(
                f"El tipo '{raw_task_type}' existe pero NO tiene contrato registrado "
                f"(sin contrato no hay despacho, ADR-006-001). "
                f"Tipos con contrato: {contracted}."
            )

        schema_text = json.dumps(
            task_contract_registry.schema(task_type),
            ensure_ascii=False,
            indent=2,
        )
        logger.debug("resources/read del contrato de tarea: %s", raw_task_type)
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mimeType=CONTRACT_MIME_TYPE,
                    text=schema_text,
                )
            ]
        )

    # Template de contrato de búsqueda: coreai://contracts/search/{search_type}
    match = _SEARCH_CONTRACT_URI_RE.match(uri)
    if match is not None:
        raw_search_type = match.group(1)
        try:
            search_type = SearchType(raw_search_type)
        except ValueError:
            contracted = ", ".join(search_contract_registry.list()) or "ninguno"
            raise _resource_not_found(
                f"'{raw_search_type}' no es un SearchType del sistema. "
                f"Tipos con contrato: {contracted}."
            )

        if not search_contract_registry.has_contract(search_type):
            contracted = ", ".join(search_contract_registry.list()) or "ninguno"
            raise _resource_not_found(
                f"El search_type '{raw_search_type}' existe pero NO tiene contrato "
                f"registrado (sin contrato no hay recall tipado, ADR-010-005). "
                f"Tipos con contrato: {contracted}."
            )

        schema_text = json.dumps(
            search_contract_registry.schema(search_type),
            ensure_ascii=False,
            indent=2,
        )
        logger.debug("resources/read del contrato de búsqueda: %s", raw_search_type)
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mimeType=CONTRACT_MIME_TYPE,
                    text=schema_text,
                )
            ]
        )

    raise _resource_not_found(
        f"La URI '{uri}' no pertenece a los espacios de contratos de coreAI. "
        f"Raíces de catálogo: '{CONTRACTS_ROOT_URI}' (tareas), "
        f"'{SEARCH_CONTRACTS_ROOT_URI}' (búsqueda). "
        f"Templates: '{CONTRACT_URI_TEMPLATE}', '{SEARCH_CONTRACT_URI_TEMPLATE}'."
    )

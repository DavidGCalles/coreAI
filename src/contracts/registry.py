"""
Registro Central de Contratos de Tarea — ADR-006-001 (#43).

Única fuente de verdad de los contratos de payload por TaskType. Superficies:
validate() (delega en el load() del contrato), schema(), list(), contract_uri(),
catalog(). Regla estructural: ningún tipo es despachable sin contrato registrado.

Racional y decisiones: ADR-006 (docs/adr/006-mcp-contracts.md) y PR #52.
"""

import base64
import binascii
import inspect
import io
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Any

from PIL import Image

from src.schemas.tasks import TaskType
from src.schemas.memory import DomainType, Visibility

CONTRACT_URI_TEMPLATE = "coreai://contracts/tasks/{task_type}"


def contract_uri(task_type: "TaskType | str") -> str:
    """URI del resource del contrato (ADR-006-002)."""
    value = task_type.value if isinstance(task_type, TaskType) else str(task_type)
    return CONTRACT_URI_TEMPLATE.format(task_type=value)


class ContractNotRegisteredError(Exception):
    """El TaskType solicitado no tiene contrato en el registro."""


class TaskPayloadContract(BaseModel):
    """Base de los contratos de payload de tarea (ADR-006): valida y normaliza."""

    model_config = ConfigDict(extra="forbid")

    @classmethod
    def load(cls, payload: dict[str, Any]) -> dict[str, Any]:
        """Valida un payload crudo y devuelve el dict normalizado (defaults materializados).

        Raises:
            pydantic.ValidationError: el payload viola el contrato.
        """
        return cls.model_validate(payload).model_dump(mode="json")


class VectorizeEventPayload(TaskPayloadContract):
    """Contrato de `vectorize_event`: vectoriza texto = genera su embedding numérico para búsqueda semántica (nada que ver con gráficos vectoriales)."""

    content: str = Field(
        ...,
        min_length=1,
        description=(
            "Texto canónico cuyo embedding numérico se generará para búsqueda "
            "semántica. Clave obligatoria y única de contenido."
        ),
    )
    project: str | None = Field(
        None,
        min_length=1,
        description="Proyecto de procedencia del registro. Opcional.",
    )
    domain: DomainType = Field(
        default=DomainType.SYSTEM,
        description="Dominio del nodo de memoria. Por defecto 'system'.",
    )
    visibility: Visibility = Field(
        default=Visibility.PRIVATE,
        description=(
            "Flag de acceso del registro, lo declara quien registra. Por "
            "defecto 'private'. Distinto de la titularidad (D3, ADR-012): "
            "el owner del punto es el slug de la entidad del despacho, "
            "resuelto a la escritura (ADR-012-004, #115) — la identidad "
            "nunca viaja por el contrato."
        ),
    )


class ConsolidateMemoryPayload(TaskPayloadContract):
    """Contrato de `consolidate_memory`."""

    domain: DomainType = Field(
        ...,
        description="Dominio cuya ventana temporal se consolida. Obligatorio.",
    )
    time_window: str = Field(
        ...,
        min_length=1,
        description="Ventana temporal de consolidación (p. ej. '7d'). Obligatorio.",
    )


# --- Imagen por referencia: contrato v2 (ADR-010-A-001, #144) ---
#
# Cambio rompiente deliberado del addendum ADR-010-A (#110): sin coexistencia
# de claves — el data URI muere por completo. La imagen ingresa por el inbox
# igual que los documentos (montaje ADR-010-001, #137): el cliente deposita en
# data/inbox/ y despacha SOLO con image_id; el transporte MCP nunca vuelve a
# llevar bytes de imagen. La clave `image` desaparece del contrato y
# extra="forbid" la rechaza en frontera como veneno determinista. El oráculo
# PIL de #61 vive ahora sobre los bytes leídos del archivo del volumen.

IMAGE_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
IMAGE_EXT_PATTERN = r"^[A-Za-z0-9]{1,10}$"

IMAGE_INBOX_DIR = Path("/data/inbox")  # convención fija (ADR-010-001): ./data:/data
IMAGE_ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
IMAGE_MAX_BYTES = 25 * 1024 * 1024  # 25 MB

_FORMATO_PIL_POR_EXT = {
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "png": "PNG",
    "webp": "WEBP",
    "gif": "GIF",
    "bmp": "BMP",
}


class ImageInboxError(ValueError):
    """Fallo determinista de frontera: la imagen referenciada no pasa la
    validación del inbox (ADR-010-A-001, #144). Hereda ValueError → ya es fallo
    determinista en failure_classification (allí se lista explícito)."""


def _validar_imagen_raster(raw: bytes, formato_esperado: str) -> str | None:
    """Valida que los bytes lleven una imagen raster decodificable COMPLETA
    (oráculo #61: el mismo PIL que infinity_emb, así lo que pasa el dispatch
    es embeddeable por construcción) y que el formato PIL case con el
    formato esperado (extensión del archivo o mime de la consulta).

    Devuelve None si los bytes decodifican por completo; si no, un mensaje
    de diagnóstico para el error de contrato.
    """
    try:
        with Image.open(io.BytesIO(raw)) as imagen:
            # load() fuerza la decodificación COMPLETA: un archivo truncado
            # revienta justo aquí, no en el lane asíncrono.
            imagen.load()
            formato = imagen.format
    except Exception as error:
        # UnidentifiedImageError / OSError("image file is truncated") /
        # DecompressionBombError: nada de esto es embeddeable.
        return (
            f"los {len(raw)} bytes leídos no son una imagen raster "
            f"decodificable ({type(error).__name__}: {error}) — imagen corrupta "
            f"o truncada (stub), no un archivo completo"
        )
    if formato != formato_esperado:
        return (
            f"lo declarado ({formato_esperado}) no casa con el contenido real "
            f"({formato or 'desconocido'})"
        )
    return None


def _validar_imagen_data_uri(data_uri: str) -> str | None:
    """Oráculo PIL sobre data URI: el canal de CONSULTA, que sigue como data
    URI (addendum ADR-010-A #110; coreai_search_image no migra a inbox en
    #144, fuera de alcance). Decodifica el base64 y delega en
    _validar_imagen_raster con el formato derivado del mime."""
    cabecera, _, cuerpo = data_uri.partition(",")
    mime = cabecera.removeprefix("data:image/").removesuffix(";base64")
    try:
        raw = base64.b64decode(cuerpo, validate=True)
    except (binascii.Error, ValueError) as error:
        return f"el cuerpo base64 no decodifica ({error}) — data URI corrupto"
    formato_esperado = _FORMATO_PIL_POR_EXT.get(mime)
    if formato_esperado is None:
        return f"el mime declarado ({mime}) no tiene formato PIL asociado"
    return _validar_imagen_raster(raw, formato_esperado)


def _validar_imagen_inbox(
    image_id: str, ext: str | None, inbox_dir: Path | None = None
) -> tuple[str | None, str | None]:
    """Oráculo de imagen en frontera: resuelve el archivo en el inbox por
    convención (data/inbox/<image_id>.<ext>) y valida existencia, extensión
    permitida, tamaño máximo y decodificabilidad COMPLETA con PIL sobre los
    bytes leídos del archivo (reutiliza el oráculo #61).

    Devuelve (mensaje_de_error, ext_resuelta): error None si todo pasa, y la
    extensión resuelta (materializada cuando el payload no la traía y el glob
    fue único) para que el contrato la normalice.
    """
    inbox = inbox_dir if inbox_dir is not None else IMAGE_INBOX_DIR

    # Resolución del archivo: ext explícita o glob único sobre <image_id>.*
    if ext is not None:
        candidatos = [inbox / f"{image_id}.{ext}"]
        if not candidatos[0].is_file():
            return (
                f"la imagen '{image_id}.{ext}' no existe en el inbox "
                f"({inbox}) — deposita el archivo antes de despachar",
                None,
            )
    else:
        encontrados = sorted(inbox.glob(f"{image_id}.*")) if inbox.is_dir() else []
        if not encontrados:
            return (
                f"no hay ningún archivo '{image_id}.*' en el inbox ({inbox}) "
                f"— deposita la imagen antes de despachar",
                None,
            )
        if len(encontrados) > 1:
            nombres = ", ".join(p.name for p in encontrados)
            return (
                f"ambigüedad de extensión para '{image_id}': hay {len(encontrados)} "
                f"archivos ({nombres}) — manda 'ext' explícito en el payload",
                None,
            )
        candidatos = encontrados

    path = candidatos[0]
    ext_resuelta = path.suffix.lstrip(".").lower() or None

    # Extensión permitida
    if path.suffix.lower() not in IMAGE_ALLOWED_EXTENSIONS:
        return (
            f"la extensión '{path.suffix}' de '{path.name}' no está permitida "
            f"(permitidas: {', '.join(sorted(IMAGE_ALLOWED_EXTENSIONS))})",
            None,
        )

    # Tamaño máximo (25 MB)
    try:
        size = path.stat().st_size
    except OSError as error:
        return f"no se pudo leer el tamaño de '{path.name}' ({error})", None
    if size > IMAGE_MAX_BYTES:
        return (
            f"'{path.name}' pesa {size} bytes (> {IMAGE_MAX_BYTES} = 25 MB) "
            f"— fuera del límite del contrato",
            None,
        )

    # Decodificabilidad COMPLETA con PIL sobre los bytes del archivo (#61):
    # open + load(), formato que casa con la extensión.
    try:
        raw = path.read_bytes()
    except OSError as error:
        return f"no se pudo leer '{path.name}' ({error})", None
    formato_esperado = _FORMATO_PIL_POR_EXT.get(ext_resuelta or "")
    if formato_esperado is None:
        return (
            f"la extensión '{ext_resuelta}' de '{path.name}' no tiene formato "
            f"PIL asociado — no es una imagen raster",
            None,
        )
    problema = _validar_imagen_raster(raw, formato_esperado)
    if problema is not None:
        return problema, None

    return None, ext_resuelta


class VectorizeImageEventPayload(TaskPayloadContract):
    """Contrato v2 de `vectorize_image_event` (ADR-010-A-001, #144): vectoriza una imagen raster = genera su embedding numérico para búsqueda semántica (nada que ver con gráficos vectoriales/SVG — raster-only). Cambio rompiente del addendum ADR-010-A (#110): la imagen ingresa por el inbox en paridad con los documentos — el cliente deposita data/inbox/<image_id>.<ext> (volumen montado por ADR-010-001 #137) y despacha SOLO con image_id (path por convención); la clave `image` (data URI) desaparece del contrato y extra="forbid" la rechaza en frontera como veneno determinista. La frontera valida sobre los bytes leídos del archivo: extensión permitida, ≤25 MB y decodificabilidad COMPLETA con PIL (oráculo #61). Puede llevar `content`: una descripción textual legible que persiste en el payload del punto y el recall devuelve en el hit (BUG-009 #84 — campo genérico de la memoria multimodal, mimetiza el contrato del evento de texto; qué texto mete y quién lo dice es del edge client del inquilino)."""

    image_id: str = Field(
        ...,
        pattern=IMAGE_ID_PATTERN,
        description=(
            "Identificador de la imagen dentro del inbox "
            "(data/inbox/<image_id>.<ext>). Charset restringido "
            "^[A-Za-z0-9_-]{1,128}$: sin '/', sin '.', sin espacios — el "
            "path traversal queda excluido por construcción y el cliente "
            "jamás manda un path. Obligatorio. El data URI murió: los bytes "
            "de imagen NO viajan por MCP."
        ),
    )
    ext: str | None = Field(
        None,
        pattern=IMAGE_EXT_PATTERN,
        description=(
            "Extensión del archivo SIN el punto (p. ej. 'png'). Opcional: si "
            "no se manda, el core resuelve por glob único sobre "
            "data/inbox/<image_id>.* y falla de forma determinista si hay "
            "ambigüedad (más de un archivo con ese image_id). Las "
            "extensiones permitidas (.jpg/.jpeg/.png/.webp/.gif/.bmp), el "
            "tamaño máximo y la decodificabilidad completa con PIL se "
            "validan en la frontera del dispatch, no aquí."
        ),
    )
    content: str | None = Field(
        None,
        min_length=1,
        description=(
            "Descripción textual legible del punto de imagen. Opcional. "
            "Si se registra, persiste en el payload del punto y el recall "
            "lo devuelve en el content del hit — quien describe al "
            "registrar, identifica al buscar. No se embebe ni crea punto "
            "de texto: quien quiera texto buscable ya tiene vectorize_event."
        ),
    )
    project: str | None = Field(
        None,
        min_length=1,
        description=(
            "Proyecto de procedencia del registro. Opcional. Viaja en el "
            "propio evento de imagen."
        ),
    )
    domain: DomainType = Field(
        default=DomainType.SYSTEM,
        description="Dominio del evento de imagen. Por defecto 'system'.",
    )
    visibility: Visibility = Field(
        default=Visibility.PRIVATE,
        description=(
            "Flag de acceso del vector de imagen. Por defecto 'private'. "
            "Distinto de la titularidad (D3, ADR-012): el owner llega del "
            "despacho resuelto a la escritura (ADR-012-004, #115), jamás "
            "por el contrato."
        ),
    )

    @model_validator(mode="after")
    def _imagen_valida_en_frontera(self) -> "VectorizeImageEventPayload":
        """[ADR-010-A-001, #144] El oráculo PIL (#61) vive ahora sobre el
        archivo del volumen: existencia, extensión permitida, ≤25 MB y
        decodificabilidad COMPLETA (open + load(), formato que casa con la
        extensión). Si no se mandó 'ext', se resuelve por glob único y se
        materializa aquí. Incumplir es fallo determinista (ImageInboxError ⊂
        ValueError): lo que pasa el dispatch, decodifica por completo.
        """
        problema, ext_resuelta = _validar_imagen_inbox(self.image_id, self.ext)
        if problema is not None:
            raise ImageInboxError(problema)
        if self.ext is None and ext_resuelta is not None:
            self.ext = ext_resuelta
        return self


class AmendMemoryPointPayload(TaskPayloadContract):
    """Contrato de `amend_memory_point`: corrige metadata de un punto YA almacenado (v1: `project`) sin re-embedding — el contenido vectorizado no cambia y el vector existente sigue válido. La corrección es un evento del ciclo de vida: re-orienta lo almacenado, no lo reescribe (quien necesita otro contenido re-ingesta; quien quiere borrar, no puede — la corrección no destruye). El `point_id` es el UUID tal como lo expone el hit del recall; el punto se localiza en las colecciones registradas del sistema, transversal a texto e imagen. Idempotente por diseño: re-dispatch de la misma corrección converge al valor objetivo. Un point_id inexistente falla de forma explícita — jamás silencio."""

    point_id: UUID = Field(
        ...,
        description=(
            "UUID del punto a corregir, tal como lo devolvió el recall "
            "(clave point_id del hit). El punto debe existir en alguna "
            "colección registrada: la corrección re-orienta lo ya "
            "almacenado, no fabrica puntos."
        ),
    )
    project: str = Field(
        ...,
        min_length=1,
        description=(
            "Valor corregido del proyecto del punto. Sobrescribe — o fija "
            "por primera vez — la clave plana 'project' del payload del "
            "punto: la orientación bajo la que el recall lo devolverá. "
            "Obligatorio y no vacío: corregir a '' es re-ingesta u otro "
            "campo, no este evento."
        ),
    )


# --- Contrato de ingesta de documentos completos (ADR-010-002, #138) ---
#
# El cliente manda IDENTIFICADORES, jamás paths: el path del documento se
# construye por convención (data/inbox/<document_id>.<ext>, volumen montado
# por ADR-010-001 #137) — el path traversal queda excluido por construcción
# (el charset del document_id no admite '/' ni '.'). El transporte MCP solo
# lleva la referencia; el archivo vive en el volumen, jamás en el payload.

DOCUMENT_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
DOCUMENT_EXT_PATTERN = r"^[A-Za-z0-9]{1,10}$"


# --- Validación de documento en frontera (ADR-010-003, #139) ---
#
# Lección de #61 aplicada a documentos: el oráculo vive sobre el ARCHIVO del
# volumen (data/inbox/, montado por ADR-010-001 #137), no sobre el payload —
# el transporte MCP solo lleva la referencia. Lo que pasa el dispatch,
# parsea: incumplir es fallo determinista, sin reintento.

DOCUMENT_INBOX_DIR = Path("/data/inbox")  # convención fija (ADR-010-001): ./data:/data
DOCUMENT_ALLOWED_EXTENSIONS = {".pdf", ".md", ".markdown", ".txt"}
DOCUMENT_MAX_BYTES = 25 * 1024 * 1024  # 25 MB


class DocumentInboxError(ValueError):
    """Fallo determinista de frontera: el documento referenciado no pasa la
    validación del inbox (ADR-010-003, #139). Hereda ValueError → ya es fallo
    determinista en failure_classification (allí se lista explícito)."""


def _validar_documento_inbox(
    document_id: str, ext: str | None, inbox_dir: Path | None = None
) -> tuple[str | None, str | None]:
    """Oráculo del documento en frontera: resuelve el archivo en el inbox y
    valida existencia, extensión permitida, tamaño máximo y magic bytes.

    Devuelve (mensaje_de_error, ext_resuelta): error None si todo pasa, y la
    extensión resuelta (materializada cuando el payload no la traía y el glob
    fue único) para que el contrato la normalice.
    """
    inbox = inbox_dir if inbox_dir is not None else DOCUMENT_INBOX_DIR

    # Resolución del archivo: ext explícita o glob único sobre <document_id>.*
    if ext is not None:
        candidatos = [inbox / f"{document_id}.{ext}"]
        if not candidatos[0].is_file():
            return (
                f"el documento '{document_id}.{ext}' no existe en el inbox "
                f"({inbox}) — deposita el archivo antes de despachar",
                None,
            )
    else:
        encontrados = sorted(inbox.glob(f"{document_id}.*")) if inbox.is_dir() else []
        if not encontrados:
            return (
                f"no hay ningún archivo '{document_id}.*' en el inbox ({inbox}) "
                f"— deposita el documento antes de despachar",
                None,
            )
        if len(encontrados) > 1:
            nombres = ", ".join(p.name for p in encontrados)
            return (
                f"ambigüedad de extensión para '{document_id}': hay {len(encontrados)} "
                f"archivos ({nombres}) — manda 'ext' explícito en el payload",
                None,
            )
        candidatos = encontrados

    path = candidatos[0]
    ext_resuelta = path.suffix.lstrip(".").lower() or None

    # Extensión permitida
    if path.suffix.lower() not in DOCUMENT_ALLOWED_EXTENSIONS:
        return (
            f"la extensión '{path.suffix}' de '{path.name}' no está permitida "
            f"(permitidas: {', '.join(sorted(DOCUMENT_ALLOWED_EXTENSIONS))})",
            None,
        )

    # Tamaño máximo (25 MB)
    try:
        size = path.stat().st_size
    except OSError as error:
        return f"no se pudo leer el tamaño de '{path.name}' ({error})", None
    if size > DOCUMENT_MAX_BYTES:
        return (
            f"'{path.name}' pesa {size} bytes (> {DOCUMENT_MAX_BYTES} = 25 MB) "
            f"— fuera del límite del contrato",
            None,
        )

    # Magic bytes: %PDF en PDF; UTF-8 decodificable en texto
    try:
        raw = path.read_bytes()
    except OSError as error:
        return f"no se pudo leer '{path.name}' ({error})", None
    if path.suffix.lower() == ".pdf":
        if not raw.startswith(b"%PDF"):
            return (
                f"'{path.name}' declara extensión .pdf pero sus magic bytes no "
                f"son %PDF — archivo corrupto o mal renombrado",
                None,
            )
    else:
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as error:
            return (
                f"'{path.name}' no decodifica como UTF-8 ({error}) — no es un "
                f"texto válido",
                None,
            )

    return None, ext_resuelta


class VectorizeDocumentEventPayload(TaskPayloadContract):
    """Contrato de 'vectorize_document_event': ingesta de un documento completo del volumen data/inbox/. El cliente manda el document_id (charset restringido: jamás un path — el path se construye por convención como data/inbox/<document_id>.<ext>) y opcionalmente ext: si no se manda, el core resuelve la extensión por glob único sobre data/inbox/<document_id>.* y falla de forma determinista si hay ambigüedad (más de un archivo con ese document_id). El archivo en sí NO viaja por MCP: la validación sobre el archivo (extensión permitida, tamaño máximo, magic bytes) se hace después, en el núcleo."""

    document_id: str = Field(
        ...,
        pattern=DOCUMENT_ID_PATTERN,
        description=(
            "Identificador del documento dentro del inbox "
            "(data/inbox/<document_id>.<ext>). Charset restringido "
            "^[A-Za-z0-9_-]{1,128}$: sin '/', sin '.', sin espacios — el "
            "path traversal queda excluido por construcción. Obligatorio."
        ),
    )
    title: str | None = Field(
        None,
        min_length=1,
        description=(
            "Título legible del documento. Opcional; persiste en la "
            "metadata de los puntos résultant."
        ),
    )
    ext: str | None = Field(
        None,
        pattern=DOCUMENT_EXT_PATTERN,
        description=(
            "Extensión del archivo SIN el punto (p. ej. 'pdf'). Opcional: si "
            "no se manda, el core resuelve por glob único sobre "
            "data/inbox/<document_id>.* y falla de forma determinista si hay "
            "ambigüedad (más de un archivo con ese document_id). La lista "
            "de extensiones permitidas (.pdf/.md/.markdown/.txt) se valida "
            "en la frontera del dispatch, no aquí."
        ),
    )
    project: str | None = Field(
        None,
        min_length=1,
        description="Proyecto de procedencia del documento. Opcional.",
    )
    domain: DomainType = Field(
        default=DomainType.SYSTEM,
        description="Dominio del nodo de memoria. Por defecto 'system'.",
    )
    visibility: Visibility = Field(
        default=Visibility.PRIVATE,
        description=(
            "Flag de acceso del registro, lo declara quien registra. Por "
            "defecto 'private'. Distinto de la titularidad: el owner de los "
            "puntos es el slug de la entidad que despacha, resuelto en el "
            "dispatch — la identidad nunca viaja por el contrato."
        ),
    )

    @model_validator(mode="after")
    def _documento_valido_en_frontera(self) -> "VectorizeDocumentEventPayload":
        """[ADR-010-003, #139] El oráculo vive sobre el archivo del volumen:
        existencia, extensión permitida, ≤25 MB y magic bytes. Si no se mandó
        'ext', se resuelve por glob único y se materializa aquí. Incumplir es
        fallo determinista (DocumentInboxError ⊂ ValueError): lo que pasa el
        dispatch, parsea."""
        problema, ext_resuelta = _validar_documento_inbox(self.document_id, self.ext)
        if problema is not None:
            raise DocumentInboxError(problema)
        if self.ext is None and ext_resuelta is not None:
            self.ext = ext_resuelta
        return self


class TaskContractRegistry:
    """Fuente única de verdad de los contratos de tarea."""

    def __init__(self) -> None:
        self._contracts: dict[TaskType, type[TaskPayloadContract]] = {}

    def register(self, task_type: TaskType, contract: type[TaskPayloadContract]) -> None:
        """Da de alta el contrato de un TaskType (idempotente)."""
        self._contracts[task_type] = contract

    def has_contract(self, task_type: TaskType) -> bool:
        """Indica si el tipo tiene contrato registrado (despachable)."""
        return task_type in self._contracts

    def validate(self, task_type: TaskType, payload: dict[str, Any]) -> dict[str, Any]:
        """Valida y normaliza el payload contra el contrato del tipo.

        Raises:
            ContractNotRegisteredError: el tipo no tiene contrato.
            pydantic.ValidationError: el payload viola el contrato.
        """
        return self._require(task_type).load(payload)

    def schema(self, task_type: TaskType) -> dict[str, Any]:
        """JSON Schema del contrato."""
        return self._require(task_type).model_json_schema()

    def list(self) -> list[str]:
        """Catálogo de tipos contratados."""
        return sorted(task_type.value for task_type in self._contracts)

    def catalog(self) -> "list[dict[str, str]]":
        """Catálogo navegable de contratos (ADR-006-002, #42): tipo, URI y descripción.

        Superficie de descubrimiento: alimenta resources/list y la lectura de
        la raíz coreai://contracts/tasks. Misma fuente de verdad que validate()
        y schema(): se construye iterando _contracts, sin duplicación alguna.

        Nota: la anotación va entrecomillada a propósito — en el scope del
        cuerpo de la clase el nombre 'list' queda sombreado por el método
        homónimo, y una anotación viva 'list[...]' revienta con TypeError.
        """
        entries: list[dict[str, str]] = []
        for task_type, contract in sorted(self._contracts.items()):
            entries.append(
                {
                    "task_type": task_type.value,
                    "uri": contract_uri(task_type),
                    "description": (inspect.getdoc(contract) or "").strip(),
                }
            )
        return entries

    def _require(self, task_type: TaskType) -> type[TaskPayloadContract]:
        contract = self._contracts.get(task_type)
        if contract is None:
            raise ContractNotRegisteredError(
                f"El tipo de tarea '{task_type}' no tiene contrato registrado. "
                f"Sin contrato no hay despacho (ADR-006-001). "
                f"Tipos contratados: {', '.join(self.list()) or 'ninguno'}."
            )
        return contract


task_contract_registry = TaskContractRegistry()

# Solo los tipos con lógica real registran contrato; los stubs no son despachables.
task_contract_registry.register(TaskType.VECTORIZE_EVENT, VectorizeEventPayload)
task_contract_registry.register(TaskType.CONSOLIDATE_MEMORY, ConsolidateMemoryPayload)
task_contract_registry.register(TaskType.VECTORIZE_IMAGE_EVENT, VectorizeImageEventPayload)
task_contract_registry.register(TaskType.AMEND_MEMORY_POINT, AmendMemoryPointPayload)
task_contract_registry.register(TaskType.VECTORIZE_DOCUMENT_EVENT, VectorizeDocumentEventPayload)

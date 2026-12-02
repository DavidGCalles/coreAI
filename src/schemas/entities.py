from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.db.entities_config import ID_PATTERN, MAX_ID_LENGTH, MAX_LABEL_LENGTH


class RegisterEntityRequest(BaseModel):
    """
    Contrato estricto de la tool síncrona de registro runtime de entidades
    (ADR-012-A-002, #128).

    Sobre plano y cerrado: las claves desconocidas rebotan (extra=forbid).
    La identidad del registrante viaja como argumento de tool (`entity`,
    slug string), misma familia de decisión que el dispatch del ADR-012-002
    (#113): ausente = system_default. El `slug` es el de la entidad NUEVA
    que se minta; el único campo descriptivo opcional es `label`, definido
    contra el esquema real de `entities` (columna label, máx 255). Role y
    metadata quedan fijos (DECLARED_ROLE, {}): la taxonomía y las keys son
    del RBAC posterior, jamás self-service runtime.
    """
    model_config = ConfigDict(extra="forbid")

    entity: str | None = Field(
        None,
        pattern=ID_PATTERN.pattern,
        max_length=MAX_ID_LENGTH,
        description=(
            "Opcional. Slug de la identidad que registra (el despachante), "
            "resuelto con la misma frontera del dispatch (ADR-012-002, #113): "
            "declarada y no registrada = fallo determinista con catálogo "
            "inline; ausente = system_default. El privilegio de registrar lo "
            "otorga el flag can_register del despachante (D8), nunca el "
            "slug nuevo."
        ),
    )
    slug: str = Field(
        ...,
        pattern=ID_PATTERN.pattern,
        max_length=MAX_ID_LENGTH,
        description=(
            "Slug de la entidad nueva a registrar. Obligatorio, charset "
            "[a-z0-9_-], máx 64. Colisión con un slug ya presente (YAML o "
            "runtime) = fallo determinista con catálogo inline (D9)."
        ),
    )
    label: str | None = Field(
        None,
        max_length=MAX_LABEL_LENGTH,
        description=(
            "Opcional. Etiqueta de presentación de la entidad, contra el "
            "esquema real de `entities` (columna label, máx 255)."
        ),
    )


class RegisterEntityResponse(BaseModel):
    """
    Contrato de salida del registro runtime (ADR-012-A-002, #128): la
    entidad creada viaja SIEMPRE completa — nada silencioso, mismo patrón
    que TaskDispatchResponse.
    """
    entity_id: UUID = Field(..., description="UUID de la entidad recién creada.")
    slug: str = Field(..., description="Slug registrado.")
    label: str | None = Field(None, description="Etiqueta de presentación, si se declaró.")
    origin: str = Field(
        "runtime",
        description="Procedencia sellada en el INSERT: 'runtime' (ADR-012-A-001, #127).",
    )
    can_register: bool = Field(
        False,
        description="Las entidades runtime JAMÁS heredan el privilegio de registro (D8): siempre False.",
    )
    created_at: datetime = Field(..., description="Instante de creación, con zona (reloj de Postgres).")

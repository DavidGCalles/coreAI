"""
Schemas planos del recall síncrono (ADR-005-002) con recall tipado (ADR-010-005, #141).

Regla de superficie (decisión 26 oct): schemas planos y single-purpose —
sin uniones ni estructuras anidadas, que confunden a los modelos (misma
razón que los contratos como resources). Higiene de superficies: nada de
numeración interna (ADR/FR/issues) en lo que ven los clientes.

Recall tipado (ADR-010): coreai_search_context crece por search_type con
contrato (publicado en coreai://contracts/search/{search_type}), no por
opcionales planos sueltos. El envelope de la tool es permisivo en la forma
plana; el contrato de cada search_type (src/contracts/search_registry.py)
es el que valida en frontera qué campos aplican y cuáles son obligatorios.
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.contracts.registry import DOCUMENT_ID_PATTERN, _validar_imagen_data_uri
from src.contracts.search_registry import SearchType


class MemoryHit(BaseModel):
    """Un resultado de recall: plano — score, dominio y las claves planas del punto.

    score es None en el recall tipado 'document' (no hay similitud que medir:
    se devuelven todos los chunks del documento ordenados por chunk_index).
    """
    point_id: str = Field(..., description="UUID del punto en el vector store.")
    domain: str = Field(..., description="Colección de origen: document, conversation, system o images.")
    score: float | None = Field(None, description="Similitud por coseno con la consulta. None en el recall 'document' (sin consulta que embeber).")
    content: str | None = Field(None, description="Contenido textual del punto si lo lleva: el propio evento en los puntos de texto; la descripción registrada en los de imagen. Ausente si el registro no la trajo.")
    session_id: str | None = Field(None, description="Sesión del evento de imagen (correlación texto↔imagen).")
    project: str | None = Field(None, description="Proyecto del registro, si lo trae el punto.")
    owner: str | None = Field(None, description="Titular del registro (slug de la entidad), si el punto lo lleva estampado.")
    document_id: str | None = Field(None, description="Documento de origen del chunk (ingesta ADR-010); solo en puntos de documento.")
    chunk_index: int | None = Field(None, description="Posición del chunk dentro del documento (ingesta ADR-010); solo en puntos de documento.")


class RecallTextRequest(BaseModel):
    """Envelope plano de coreai_search_context: la forma dura por search_type
    la valida el contrato de búsqueda registrado (ADR-010-005), no este schema."""
    model_config = ConfigDict(extra="forbid")

    search_type: SearchType = Field(
        SearchType.SEMANTIC,
        description=(
            "Tipo de búsqueda tipado (ADR-010). 'semantic' (default, "
            "retrocompatible): similitud por coseno sobre la consulta. "
            "'document': todos los chunks del documento indicado, ordenados "
            "por chunk_index. Contrato de cada tipo: "
            "coreai://contracts/search/{search_type}."
        ),
    )
    query: str | None = Field(None, min_length=1, description="Consulta en lenguaje natural. Obligatoria con search_type='semantic' (la exige el contrato); no aplica con 'document'.")
    document_id: str | None = Field(None, pattern=DOCUMENT_ID_PATTERN, description="Obligatoria con search_type='document' (la exige el contrato): identificador del documento ingerido, mismo charset restringido que la ingesta (sin '/', sin '.', sin espacios). No aplica con 'semantic'.")
    project: str | None = Field(None, min_length=1, description="Solo puntos registrados bajo este proyecto. Opcional.")
    owner: str | None = Field(None, min_length=1, description="Solo puntos cuya titularidad sea este slug de entidad. Opcional: sin él, la búsqueda ve toda la memoria (comportamiento de siempre).")
    top_k: int = Field(5, ge=1, le=50, description="Máximo número de resultados tras el merge global. Solo con search_type='semantic'.")
    score_threshold: float = Field(0.7, ge=0.0, le=1.0, description="Similitud mínima para devolver un resultado; por debajo: no-match honesto. Solo con search_type='semantic'.")


class RecallImageRequest(BaseModel):
    """Búsqueda por similitud visual contra la memoria de imágenes (identify)."""
    model_config = ConfigDict(extra="forbid")

    image: str = Field(
        ...,
        pattern=r"^data:image/(?:jpeg|jpg|png|webp|gif|bmp);base64,[A-Za-z0-9+/]+={0,2}$",
        description=(
            "Imagen de consulta como data URI base64 (jpeg|jpg|png|webp|gif|bmp). "
            "Raster: los SVG no son válidos. La imagen de consulta NO se "
            "persiste: embed efímero, sin tasks, sesión limpia."
        ),
    )
    project: str | None = Field(None, min_length=1, description="Solo puntos registrados bajo este proyecto. Opcional.")
    owner: str | None = Field(None, min_length=1, description="Solo puntos cuya titularidad sea este slug de entidad. Opcional: sin él, la búsqueda ve toda la memoria (comportamiento de siempre).")
    top_k: int = Field(5, ge=1, le=50, description="Máximo número de resultados.")
    score_threshold: float = Field(
        0.5,
        ge=0.0,
        le=1.0,
        description="Similitud mínima para un match; por debajo: no-match honesto. Los cosenos de visión corren más bajos que los de texto.",
    )

    @field_validator("image")
    @classmethod
    def _imagen_decodificable(cls, value: str) -> str:
        """Canal de CONSULTA (data URI, fuera del alcance del #144): el
        mismo oráculo Pillow del contrato de ingesta, vía el wrapper."""
        problema = _validar_imagen_data_uri(value)
        if problema is not None:
            raise ValueError(
                f"{problema}. Relee el archivo completo y envía su base64 íntegra."
            )
        return value


class RecallResponse(BaseModel):
    """Respuesta del recall: hits planos ordenados por score; vacío = no-match honesto bajo umbral."""
    hits: list[MemoryHit] = Field(default_factory=list)

"""
Frontera de identidad compartida (ADR-012-002, #113).

Un solo sitio para resolver QUIÉN actúa (despacha una tarea, registra una
entidad en runtime) contra el registro del despliegue (ADR-012-001, el
oráculo). La usan task_tools (dispatch) y entity_tools (registro runtime,
ADR-012-A-002 #128): la frontera es una sola (D4) y el veneno de identidad
aplica igual en todas las superficies.
"""

import logging
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from src.db.entities_config import SYSTEM_DEFAULT_SLUG
from src.db.models import Entity
from src.repositories.relational import EntityRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EntityResolution:
    """Desenlace de la frontera: exactamente uno de los tres casos del ADR-012-002."""
    entity: Entity | None           # caso 1: resuelta (declarada+registrada, o ausente→system_default)
    unregistered_slug: str | None   # caso 2: declarada y NO registrada (veneno determinista)
    valid_slugs: list[str]          # catálogo inline para el mensaje del caso 2
    structural: bool                # caso 3: system_default ausente del registro (fallo de despliegue)


async def resolve_entity(session: AsyncSession, declared: str | None) -> EntityResolution:
    """
    Los tres casos de la frontera (ADR-012-002), read-only:

    1. declarada y registrada (o ausente → system_default) → Entity resuelta;
    2. declarada y no registrada → unregistered_slug + catálogo de slugs;
    3. system_default ausente del registro → structural (el bootstrap del
       ADR-012-001 lo garantiza; aquí solo se llega con un despliegue roto).
    """
    slug = declared if declared is not None else SYSTEM_DEFAULT_SLUG
    repo = EntityRepository(session)
    entity = await repo.get_by_slug(slug)
    if entity is not None:
        return EntityResolution(entity=entity, unregistered_slug=None, valid_slugs=[], structural=False)
    if declared is None:
        return EntityResolution(entity=None, unregistered_slug=None, valid_slugs=[], structural=True)
    valid_slugs = await repo.list_slugs()
    return EntityResolution(
        entity=None, unregistered_slug=declared, valid_slugs=valid_slugs, structural=False
    )


def format_unregistered_entity(declared: str, valid_slugs: list[str]) -> str:
    """
    Error autónomo de la frontera de identidad (ADR-012-002, #113): el slug
    declarado no vive en el registro del despliegue (ADR-012-001, el
    oráculo). Veneno determinista — misma familia de fallo que la
    validación de forma del ADR-006: reintentar el mismo argumento no sirve.
    """
    catalogo = ", ".join(valid_slugs) or "ninguna"
    return (
        f"La entidad declarada '{declared}' no está registrada en este "
        f"despliegue. La identidad se gobierna en el despliegue (YAML "
        f"montado + bootstrap, ADR-012-001): un slug declarado y no "
        f"registrado es veneno determinista, no un fallo transitorio. "
        f"La tarea NO se encoló: cero filas nuevas en tasks y ninguna sesión "
        f"o entidad auto-vivificada para este intento. "
        f"Entidades registradas: {catalogo}. "
        f"Corrige el slug, declara la entidad en el fichero del despliegue, "
        f"o despacha sin 'entity' (system_default implícito)."
    )

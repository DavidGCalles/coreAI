"""
Tool síncrona de registro runtime de entidades — ADR-012-A-002 (#128).

Primera apertura síncrona de ESCRITURA de la frontera, declarada excepción
explícita y acotada a `entities` (D7 del addendum ADR-012-A, #126): la regla
de ADR-005 (única apertura síncrona = recall read-only) queda acotada a la
memory layer — los handlers siguen siendo los únicos writers de memoria.
`entities` es gobernanza de despliegue, no memoria, y el caso de uso natural
es register-then-use (read-your-writes): la frontera del ADR-012-002 resuelve
contra la TABLA, no contra el YAML, así que la entidad nueva despacha de
inmediato sin tocar la frontera.

Gobernanza (D8): solo despachantes con flag `can_register` (solo el YAML lo
portea — raíz de confianza) pueden registrar; las entidades runtime JAMÁS
heredan el flag. Colisión (D9): slug ya presente (YAML o runtime) = fallo
determinista con catálogo inline, estilo ADR-006.
"""

import logging

from mcp.types import Tool
from sqlalchemy.exc import IntegrityError

from src.db.database import AsyncSessionLocal
from src.db.entities_config import DECLARED_ROLE, ORIGIN_RUNTIME, SYSTEM_DEFAULT_SLUG
from src.mcp.identity import resolve_entity
from src.repositories.relational import EntityRepository
from src.schemas.entities import RegisterEntityRequest, RegisterEntityResponse

logger = logging.getLogger(__name__)

REGISTER_ENTITY_DESCRIPTION = (
    "Registro runtime de una identidad nueva (ADR-012-A): alta síncrona "
    "gobernada — solo despachantes con flag can_register en el YAML del "
    "despliegue. Argumentos: 'entity' (quién registra; ausente = "
    "system_default) y 'slug' (obligatorio, charset [a-z0-9_-], máx 64), más "
    "'label' opcional de presentación. La entidad nace con origin='runtime' "
    "y SIN privilegio de registro (las entidades runtime jamás heredan "
    "can_register) y despacha de inmediato: la frontera resuelve contra la "
    "tabla, no contra el YAML (read-your-writes). Colisión de slug (ya "
    "presente, del YAML o de otro registro runtime) = fallo determinista "
    "con el catálogo inline — reintentar no sirve. Identidad del despachante "
    "no registrada = el mismo veneno determinista que el dispatch. Esta es "
    "la única apertura síncrona de escritura de la frontera, acotada a la "
    "gobernanza de entidades: la memory layer sigue intacta (ADR-005)."
)


def get_entity_tools() -> list[Tool]:
    """Devuelve las herramientas de gobernanza de entidades para el registro central."""
    return [
        Tool(
            name="coreai_register_entity",
            description=REGISTER_ENTITY_DESCRIPTION,
            inputSchema=RegisterEntityRequest.model_json_schema(),
        )
    ]


def _format_unregistered_registrant(declared: str, valid_slugs: list[str]) -> str:
    """Venoo del despachante en el registro runtime: misma frontera que el dispatch (#113)."""
    catalogo = ", ".join(valid_slugs) or "ninguna"
    return (
        f"La entidad declarada '{declared}' no está registrada en este "
        f"despliegue. Venoo determinista (ADR-012-002): el registro NO se "
        f"creó, cero filas nuevas en entities. "
        f"Entidades registradas: {catalogo}. "
        f"Declara la entidad en el fichero del despliegue, o registra sin "
        f"'entity' (system_default implícito)."
    )


def _format_missing_privilege(entity_slug: str) -> str:
    """D8: el despachante resuelto no porta el flag can_register."""
    return (
        f"La entidad '{entity_slug}' no tiene el privilegio can_register: "
        f"el registro runtime es solo para identidades del YAML del "
        f"despliegue con el flag declarado (ADR-012-A, D8 — raíz de "
        f"confianza). El registro NO se creó: cero filas nuevas en entities. "
        f"Declara 'can_register: true' en el fichero de entidades del "
        f"despliegue y reinicia."
    )


def _format_slug_collision(slug: str, valid_slugs: list[str]) -> str:
    """D9: colisión = fallo determinista con catálogo inline (estilo ADR-006)."""
    catalogo = ", ".join(valid_slugs) or "ninguna"
    return (
        f"El slug '{slug}' ya está registrado en este despliegue (procedencia "
        f"YAML o runtime). El registro NO se creó: cero filas nuevas en "
        f"entities. Venoo determinista — reintentar el mismo slug no sirve; "
        f"elige otro. Entidades registradas: {catalogo}."
    )


async def handle_entity_tool(name: str, arguments: dict) -> dict:
    """Manejador de las tools de gobernanza de entidades (hoy: solo coreai_register_entity)."""

    if name != "coreai_register_entity":
        raise ValueError(f"Herramienta {name} no es gestionada por entity_tools.")

    # =================================================================
    # 1. Validación estricta de forma en el borde (extra=forbid): un
    #    argumento malformado jamás abre sesión ni toca la BD.
    # =================================================================
    try:
        request = RegisterEntityRequest.model_validate(arguments)
    except Exception as e:
        logger.warning("Argumentos malformados en register_entity: %s", e)
        return {"content": [{"type": "text", "text": f"Error de validación: {e}"}], "isError": True}

    try:
        async with AsyncSessionLocal() as session:
            repo = EntityRepository(session)

            # 2. Frontera de identidad REUTILIZADA (ADR-012-002, #113, vía
            #    src/mcp/identity.py): los mismos tres casos que el dispatch.
            #    Read-only hasta aquí: ningún caso de rechazo escribe.
            resolution = await resolve_entity(session, request.entity)

            if resolution.structural:
                logger.error(
                    "Fallo estructural: '%s' ausente del registro y el "
                    "bootstrap del ADR-012-001 lo garantiza",
                    SYSTEM_DEFAULT_SLUG,
                )
                return {
                    "content": [{
                        "type": "text",
                        "text": (
                            "Fallo estructural: la identidad implícita "
                            f"'{SYSTEM_DEFAULT_SLUG}' no está registrada. "
                            "El bootstrap la garantiza al arranque "
                            "(ADR-012-001): la provisión de entidades de "
                            "este nodo no se completó — revisa el despliegue."
                        )
                    }],
                    "isError": True
                }

            if resolution.unregistered_slug is not None:
                logger.warning(
                    "Registro rechazado por despachante no registrado: %s (válidas: %s)",
                    resolution.unregistered_slug, resolution.valid_slugs,
                )
                return {
                    "content": [{
                        "type": "text",
                        "text": _format_unregistered_registrant(
                            resolution.unregistered_slug, resolution.valid_slugs
                        )
                    }],
                    "isError": True
                }

            registrant = resolution.entity

            # 3. Check de privilegio (D8): solo el flag can_register del YAML.
            #    Read-only: sin flag no hay escritura. can_register NULL
            #    (historia pre-#127) vale False.
            if not registrant.can_register:
                logger.warning(
                    "Registro rechazado por falta de privilegio: %s (can_register=%s)",
                    registrant.slug, registrant.can_register,
                )
                return {
                    "content": [{
                        "type": "text",
                        "text": _format_missing_privilege(registrant.slug or SYSTEM_DEFAULT_SLUG)
                    }],
                    "isError": True
                }

            # 4. Colisión de slug (D9): ya presente (YAML o runtime) → fallo
            #    determinista con catálogo inline. Read-only.
            existing = await repo.get_by_slug(request.slug)
            if existing is not None:
                valid_slugs = await repo.list_slugs()
                logger.warning(
                    "Registro rechazado por colisión de slug: %s ya existe (origin=%s)",
                    request.slug, existing.origin,
                )
                return {
                    "content": [{
                        "type": "text",
                        "text": _format_slug_collision(request.slug, valid_slugs)
                    }],
                    "isError": True
                }

            # 5. La única escritura síncrona de la frontera (D7, acotada a
            #    entities): INSERT con origin='runtime' y can_register=False
            #    (las runtime JAMÁS heredan el privilegio, hojas delegadas).
            #    El índice único de slug es la defensa en profundidad si dos
            #    registros corren en paralelo.
            try:
                nueva = await repo.create(
                    role=DECLARED_ROLE,
                    slug=request.slug,
                    label=request.label,
                    metadata_payload={},
                    origin=ORIGIN_RUNTIME,
                    can_register=False,
                )
                await session.commit()
                # created_at es server_default: tras el flush hace falta un
                # refresh explícito para leerlo del reloj de Postgres.
                await session.refresh(nueva)
            except IntegrityError:
                await session.rollback()
                valid_slugs = await repo.list_slugs()
                logger.warning(
                    "Registro rechazado por colisión en carrera (índice único de slug): %s",
                    request.slug,
                )
                return {
                    "content": [{
                        "type": "text",
                        "text": _format_slug_collision(request.slug, valid_slugs)
                    }],
                    "isError": True
                }

            logger.info(
                "Entidad registrada en runtime: %s (origin=runtime, registrada por %s)",
                nueva.slug, registrant.slug,
            )
            # Contrato de salida: la entidad creada viaja SIEMPRE completa.
            response = RegisterEntityResponse(
                entity_id=nueva.id,
                slug=nueva.slug,
                label=nueva.label,
                origin=nueva.origin,
                can_register=bool(nueva.can_register),
                created_at=nueva.created_at,
            )
            return {
                "content": [{"type": "text", "text": response.model_dump_json(indent=2)}],
                "isError": False
            }
    except Exception as e:
        logger.error("Fallo estructural en register_entity: %s", e)
        return {"content": [{"type": "text", "text": f"Fallo estructural: {e}"}], "isError": True}

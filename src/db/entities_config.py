"""
Provisión declarativa de entidades (ADR-012-001, #112; gobernanza del
registro runtime en ADR-012-A-001, #127).

Carga y validación del fichero YAML de entidades del despliegue: las
identidades del inquilino viven ahí, montadas desde el volumen de datos,
y JAMÁS viajan por variables de entorno (D2 del ADR-012: cualquier
aplicación consumidora podría leerse el env completo del stack).

Semántica de fallo (regla de la frontera, ADR-012):
- Fichero ausente o vacío -> lista vacía: el arranque queda en solo
  `system_default` (garantizado aparte por el bootstrap, siempre).
- Fichero malformado (sintaxis, estructura, charset, duplicados) ->
  EntitiesProvisionError: fallo DETERMINISTA con fichero y razón. Nada
  de arranque a medias ni silencio, y nada de backoff (reintentar el
  mismo fichero daría el mismo error).

Flag can_register (D8 del addendum ADR-012-A, #127): el privilegio de
registrar entidades runtime vive en el YAML, no en el código de la tool.
Ausente = false; system_default nace ABIERTO por defecto y solo se declara
para REVOCAR la puerta (decisión de David, 30 nov: si no, una instalación
limpia sin YAML se queda sin registrador y el registro runtime nacería
inhabilitado).

El loader es puro a propósito (no toca BD ni engine): la suite ejercita
toda la validación sin infraestructura.
"""
import logging
import re
from dataclasses import dataclass

import yaml

logger = logging.getLogger(__name__)

# Identidad implícita: el bootstrap la garantiza SIEMPRE, la declare o no
# el YAML. mismo slug y role de la fila que hoy auto-vivifica la frontera.
SYSTEM_DEFAULT_SLUG = "system_default"
SYSTEM_DEFAULT_ROLE = "system_default"
# Metadata que hoy lleva la fila auto-vivificada de system_default: paridad
# exacta para que la fila garantizada por el bootstrap sea indistinguible.
SYSTEM_DEFAULT_METADATA = {"description": "Fallback entity for orphaned tasks"}
# Role de toda entidad declarada (la taxonomía/RBAC posterior es otro ADR).
DECLARED_ROLE = "user"
# [ADR-012-A-001] #127 (D8, revisado por David el 30 nov): la puerta de
# registro runtime de system_default nace ABIERTA — en una instalación
# limpia sin YAML es la única identidad y sin flag nadie podría mintar
# entidades (la tool del ADR-012-A-002 existiría pero rebotaría siempre).
# Se revoca declarando a system_default en el YAML con can_register: false.
SYSTEM_DEFAULT_CAN_REGISTER = True
# Discriminador de procedencia ([ADR-012-A-001] #127): 'yaml' sella todo lo
# que garantiza el bootstrap; 'runtime' es exclusivo de las filas que minta
# la tool de registro (#128) — la precedencia del YAML (raíz de confianza)
# reclama el slug en el siguiente arranque (patrón D5 del #112).
ORIGIN_YAML = "yaml"
ORIGIN_RUNTIME = "runtime"

# Charset del id declarativo, simétrico al document_id del ADR-010.
ID_PATTERN = re.compile(r"^[a-z0-9_-]+$")
MAX_ID_LENGTH = 64
MAX_LABEL_LENGTH = 255


class EntitiesProvisionError(RuntimeError):
    """Fallo determinista de provisión: el fichero es inválido tal cual."""


def _fail(path: str, reason: str) -> EntitiesProvisionError:
    return EntitiesProvisionError(f"{path}: {reason}")


@dataclass(frozen=True)
class EntityDeclaration:
    """Entrada validada del YAML: id (charset restringido) + label opcional +
    flag de gobernanza can_register (D8 del ADR-012-A; ausente = False)."""
    id: str
    label: str | None
    can_register: bool = False


def load_entity_declarations(path: str) -> list[EntityDeclaration]:
    """
    Lee y valida el fichero YAML de entidades. Puro: solo fichero y razón
    en el error, jamás un arranque a medias.

    - Ausente o vacío -> [] (arranque autónomo: solo system_default).
    - Cualquier violación -> EntitiesProvisionError determinista.
    """
    try:
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except FileNotFoundError:
        return []
    except (OSError, yaml.YAMLError) as exc:
        raise _fail(path, f"fichero ilegible o YAML inválido — {type(exc).__name__}: {exc}") from exc

    if raw is None:
        return []
    if not isinstance(raw, dict):
        raise _fail(path, "la raíz debe ser un mapping con la clave 'entities'")
    unknown_root_keys = set(raw) - {"entities"}
    if unknown_root_keys:
        raise _fail(path, f"claves desconocidas en la raíz: {sorted(unknown_root_keys)}")

    entries = raw.get("entities")
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise _fail(path, "'entities' debe ser una lista de mappings con 'id' (y 'label' opcional)")

    declarations: list[EntityDeclaration] = []
    seen: set[str] = set()
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise _fail(path, f"entities[{i}] debe ser un mapping con 'id' (y 'label' opcional)")
        entity_id = entry.get("id")
        if not isinstance(entity_id, str) or not ID_PATTERN.match(entity_id):
            raise _fail(
                path,
                f"entities[{i}].id debe ser un string con charset [{ID_PATTERN.pattern}]",
            )
        if len(entity_id) > MAX_ID_LENGTH:
            raise _fail(path, f"entities[{i}].id excede {MAX_ID_LENGTH} caracteres")

        # [ADR-012-A-001] #127: system_default es identidad IMPLÍCITA (el
        # bootstrap la garantiza aparte): declararla no la crea ni le da
        # label — su entrada declarativa existe SOLO para gobernar la llave
        # can_register (revocar o confirmar la puerta del registro runtime).
        if entity_id == SYSTEM_DEFAULT_SLUG:
            unknown_keys = set(entry) - {"id", "can_register"}
            if unknown_keys:
                raise _fail(
                    path,
                    f"entities[{i}] con id system_default solo admite can_register "
                    "(identidad implícita: su declaración es solo la llave de gobernanza)",
                )
        else:
            unknown_keys = set(entry) - {"id", "label", "can_register"}
            if unknown_keys:
                raise _fail(path, f"entities[{i}] tiene claves desconocidas: {sorted(unknown_keys)}")

        label = entry.get("label")
        if label is not None:
            if not isinstance(label, str):
                raise _fail(path, f"entities[{i}].label debe ser un string")
            if len(label) > MAX_LABEL_LENGTH:
                raise _fail(path, f"entities[{i}].label excede {MAX_LABEL_LENGTH} caracteres")

        # [ADR-012-A-001] #127 (D8): el privilegio de registro viaja como
        # booleano del YAML; ausente = False (compat con YAMLs existentes).
        can_register = entry.get("can_register", False)
        if not isinstance(can_register, bool):
            raise _fail(path, f"entities[{i}].can_register debe ser un booleano")

        if entity_id in seen:
            raise _fail(path, f"id duplicado: '{entity_id}'")
        seen.add(entity_id)

        declarations.append(
            EntityDeclaration(id=entity_id, label=label, can_register=can_register)
        )

    return declarations

# ADR-012: Identidad y visibilidad en la frontera — el sustrato sabe quién despacha

## Status
Accepted (26 nov 2026) — familia completada: 001–005 implementados y validados (PRs #119–#123; issues #112–#116 cerrados; E2E 5/5 en la VM de desarrollo). Proposed 25 nov 2026; el doc aterrizó al repo con el arranque de la familia, en PR propia (regla de la casa). Refinado D1–D6 con David el 25-26 nov: sección «Refinado», abajo.

## Context and Problem Statement

Estado real del repo (main @ 9038095, 25 nov 2026): coreAI resuelve la identidad de cada despacho de forma implícita. La frontera (`coreai_dispatch_task`, ADR-006) acepta un `project` (FR-3, #51), pero `TaskDispatchResponse` nunca devuelve la `entity_id` resuelta: cuando el despachante no declara una identidad conocida, la entidad se auto-vivifica en `system_default` sin rastro en la respuesta. El actor que despacha no viaja en el contexto de la tarea, y la memoria unificada no lleva visibilidad por registro: todo punto almacenado es visible para cualquiera que pregunte por él (recall read-only `coreai_search_context`).

La multitenancy fue diferida el 26 oct (PR #70): `MemorySearchFilters.tenant_id` quedó en `None` y su restauración es un cambio local en `_build_filter`. Es decir: el sustrato ya tiene el hueco del inquilino marcado en el código, pero hoy nadie lo rellena.

Mientras tanto, cada capability que aterriza añade registros sin identidad: la corrección de memoria (ADR-009) enmienda puntos que cualquiera podría haber escrito, y la DLQ del 4.4 (#30) dejará tareas fallidas sin dueño. Y la siguiente propuesta estructural, los catálogos abiertos, tiene el inquilino como eje (taxonomía por inquilino): sin identidad resuelta en la frontera, esa taxonomía se diseñaría contra `system_default` y obligaría a re-tocar el mismo contrato después.

**Pregunta:** ¿cómo incorpora coreAI identidad y visibilidad en la frontera de despacho y en la memoria unificada, de forma aditiva con la superficie de contratos actual (ADR-006/009) y con el esquema aditivo (ADR-011), sin cerrar el modelo de permisos que venga después?

## Decision Drivers

*   El sustrato es responsable del perímetro, no del contenido — identidad y visibilidad son decisión de la frontera, no de los clientes edge (substrate, not a brain).
*   Superficie estable, evolución aditiva — los contratos viven expuestos como MCP resources; un campo nuevo es aditivo, un cambio de semántica rompe inquilinos.
*   Coste de retrofit creciente — cada capability mergeada sin identidad amplía la superficie que la visibilidad deberá cubrir después; el orden de este ADR es en sí mismo la decisión más barata.
*   Arranque autónomo — nada que exija provisión previa de usuarios al desplegar; el arranque limpio y por `include:` sigue garantizándose solo (ADR-011).
*   Eje de las extensiones futuras — los catálogos abiertos y cualquier RBAC posterior consumen la identidad resuelta; este ADR es su prerrequisito.

## Considered Options

*   Opción A — Provisión declarativa de entidades (config + bootstrap) + resolución en la frontera con error no recuperable para identidades no registradas + actor en el contexto + visibilidad por registro (elegida).
*   Opción B — Diferir identidad y abrir primero los catálogos: la taxonomía se diseña contra `system_default` y la identidad se retrofit más adelante.
*   Opción C — Restaurar ya la multitenancy completa (filtro `tenant_id` duro en el recall, PR #70) antes de resolver identidad.
*   Opción D — Herramienta síncrona de registro de entidades (`coreai_register_entity`): alta en runtime, self-service para clientes con entidades dinámicas.

## Decision Outcome

**La identidad se declara en el despacho, se resuelve en la frontera y se gobierna en el despliegue: el sustrato responde quién despachó, con qué entidad quedó registrada la tarea y qué registros puede ver cada quien.** Concretamente:

- **Entidades declarativas, gobernadas en el despliegue.** Las identidades del inquilino viven en la config del stack y el bootstrap idempotente las garantiza al arranque (patrón `ensure_*` del ADR-011; `system_default` implícito). La vida de una identidad pasa por revisión humana: config, commit y PR. Nada se auto-vivifica más allá de `system_default`.
- **Resolución en la frontera, tres casos.** Declarada y registrada → `TaskDispatchResponse` devuelve la `entity_id` resuelta, que viaja al contexto para handlers y trazabilidad. Declarada y no registrada → error no recuperable con catálogo inline (veneno determinista, estilo ADR-006/009: reintentar el mismo payload no sirve). Ausente → `system_default`, como hoy, pero visible en la respuesta y en la titularidad de todo lo escrito: el arranque autónomo sigue sin exigir provisión previa y la resolución deja de ser silenciosa.
- **Actor en el contexto de la tarea.** Free-string de trazabilidad dentro del namespace de la entidad, aditivo y opcional en el contrato (sin actor declarado, el valor es el de la entidad resuelta). El veneno aplica a la entidad, no al actor: la autenticación del humano vive en el edge, nunca en el core.
- **Visibilidad por registro en la memoria unificada.** Cada punto almacenado lleva metadatos de titularidad; el recall los respeta como filtro, restaurando el hueco ya marcado en `_build_filter` (PR #70).
- **Lo que este ADR NO decide:** la tool de registro de entidades en runtime (vía natural si un cliente real necesita entidades dinámicas; se justificará por un diff entre implementaciones, no por hipótesis); el modelo de permisos (roles, capacidades, políticas: el RBAC completo vive en un ADR posterior que consume esta identidad); el aislamiento duro multitenant (diferido: este ADR sienta visibilidad por registro, no aislamiento); y la implementación concreta (familia [ADR-012-NNN]).

### Positive Consequences
*   **Los catálogos abiertos quedan desbloqueados**: la taxonomía por inquilino se diseñará contra identidad resuelta, en una sola pasada sobre la frontera.
*   **El retrofit se detiene**: a partir de aquí, cada capability nueva aterriza con titularidad, no con deuda de visibilidad.
*   **Gobernanza de identidad auditable**: una identidad solo existe tras revisión de PR, con historia en git; el veneno mata en la frontera los typos (``david1`` nunca llega a la tabla).
*   **Trazabilidad real**: actor y entidad en cada tarea; el amend (ADR-009) y la DLQ del 4.4 ganan dueño verificable.

### Negative Consequences
*   **La superficie de contratos crece** (campos nuevos en respuesta y contexto): coste de mantenimiento asumido, aditivo por diseño (ADR-006).
*   **El modelo de permisos queda abierto**: visibilidad por registro sin política de acceso es un filtro, no una garantía de seguridad; se declara explícitamente incompleto hasta su ADR.
*   **Los registros históricos quedan sin titularidad**: los puntos ya almacenados no tienen actor; su visibilidad se resuelve por regla de cierre decidida en la familia.
*   **El alta de una entidad exige tocar el despliegue** (config + arranque): coste deliberado; la vida de una identidad no es self-service en runtime hasta que un diff real justifique lo contrario.

## Pros and Cons of the Options

### Opción A — Declarativa + veneno en la frontera (elegida)
*   Good, porque desbloquea catálogos abiertos y RBAC sin re-tocar la frontera después.
*   Good, porque es aditiva con los contratos (ADR-006) y el esquema (ADR-011), y preserva el arranque autónomo.
*   Good, porque la gobernanza de identidad queda en revisión de PR, no en una llamada runtime.
*   Bad, porque crece el contrato de despacho antes de tener su consumidor pleno (el RBAC posterior).
*   Bad, porque el alta de entidades pasa por el despliegue: fricción asumida a cambio de deliberación.

### Opción B — Catálogos primero
*   Good, porque es la capability menor y la de resultado más visible a corto plazo.
*   Bad, porque diseña la taxonomía contra `system_default` y condena a una segunda pasada sobre la misma frontera.
*   Bad, porque cada capability que entre mientras tanto aterriza sin titularidad y agranda el retrofit.

### Opción C — Multitenancy completa primero
*   Good, porque daría aislamiento duro desde el primer día.
*   Bad, porque restaura un mecanismo diferido (PR #70) antes de resolver la identidad: un inquilino sin identidad resuelta es un identificador sin sujeto.
*   Bad, porque excede el alcance que los clientes del sustrato ejercen hoy y abre superficie sin consumidor.

### Opción D — Tool síncrona de registro (`coreai_register_entity`)
*   Good, porque da alta inmediata y cubriría entidades dinámicas de clientes en runtime.
*   Bad, porque sería la primera apertura síncrona de escritura en la frontera (hoy la única síncrona es read-only, ADR-005).
*   Bad, porque el registro sin fricción de revisión degrada el veneno: `david1` se registra tan fácil como se vivificaría.
*   Neutral, porque no se descarta para siempre: la abrirá un diff entre dos clientes reales que la necesiten, en su propio ADR.
*   **Resuelto (2 dic 2026):** el disparador se sirvió y la Opción D se decidió en el «Addendum ADR-012-A» de este documento (Accepted): tool síncrona de registro gobernada `coreai_register_entity` (D7/D8/D9; issues #127–#129).

## Refinado (25-26 nov 2026, chat con David)

- **D1 — Regla de cierre de históricos:** backfill idempotente a `system_default` en el propio bootstrap (se ejecuta en [ADR-012-005] #116); nadie pierde acceso al subir la familia y la regla queda auditable en git. **Ejecutado (26 nov, #116):** `ensure_owners` en el arranque de worker y core-mcp, set_payload dirigido por filtro (is_empty/is_null sobre `owner`) sobre TODAS las colecciones registradas — sello plano a `system_default` (decisión de David: DoD literal, sin resolución de slug real por join; y cobertura también de la colección de imágenes).
- **D2 — Declaración de entidades:** fichero **YAML montado** en el despliegue ([ADR-012-001] #112); la env var queda descartada: cualquier aplicación consumidora podría leerse el env de entidades según el caso de uso.
- **D3 — owner ≠ visibility:** la titularidad (`owner`, metadata nueva) y el flag `visibility` preexistente son dos conceptos separados ([ADR-012-004] #115); base del RBAC posterior y del cruce de conocimientos entre propietarios, sin fusión ni renombrado.
- **D4 — Alcance del veneno:** la entidad declarada y no registrada es fallo determinista en TODAS las task types ([ADR-012-002] #113); la frontera es una sola.
- **D5 — Resolución del slug a la escritura:** sin columna slug duplicada en `tasks` (doble verdad de la misma entidad); el `owner` del punto Qdrant es el slug de la entidad titular resuelto a la escritura con un join contra `entities` — el mismo helper que reutiliza el backfill de #116. Fallback de legado: task pre-familia aún PENDING sin columna estampada → titularidad por sesión, documentada (idéntico al actor `None` de `error_history`). *(Nota del #116: el backfill final sella plano a `system_default` por decisión explícita de David — DoD literal del issue; la resolución por join queda como opción futura si algún histórico exige re-atribución.)*
- **D6 — Identidad en primer nivel relacional (26 nov, David):** actor y titularidad viven en COLUMNAS (`tasks.actor`, `tasks.entity_id`), JAMÁS enterrados en el JSONB del contexto ([ADR-012-003] #114 re-homeado, [ADR-012-004] #115): un `actor`/`owner` en el `task_payload` rebota por `extra=forbid` — nada de identidad viaja por contrato. `tenant_id` preexistente de los puntos queda intacto (D3 en ambas direcciones: aislamiento de cómputo ≠ titularidad legible); el owner del punto es el slug, el amend NO reescribe titularidad — estampa `amend_entity`/`amend_actor` idempotentes como traza del corrector; el residuo JSONB de la ventana pre-re-home se respeta como historia (append-only).
- **Orden de ejecución:** esta familia precede a la del ADR-010 (#93): cada capability que aterrice sin identidad amplía el retro-fit que la visibilidad deberá cubrir después.

## Related

*   Familia: [ADR-012-001] #112, [ADR-012-002] #113, [ADR-012-003] #114, [ADR-012-004] #115 y [ADR-012-005] #116 — desglose de implementación, sub-issues nativos de esta issue.
*   ADR-006 (#40) — Contratos de tarea MCP: la identidad se resuelve y valida en la misma frontera que ya valida la forma.
*   ADR-009 (#88) — Corrección de memoria: el amend gana actor y titularidad verificable.
*   ADR-011 (#99) — Esquema aditivo con bootstrap idempotente: las columnas de actor/titularidad aterrizan al arranque, sin pasos manuales.
*   PR #70 — Multitenancy diferida: `MemorySearchFilters.tenant_id` → `None`; la restauración del filtro es cambio local en `_build_filter`.
*   Propuesta de catálogos abiertos (sin issue aún) — taxonomía por inquilino: consumidora directa de la identidad resuelta aquí.

## Post-implementación (26 nov 2026)

- **La familia completa aterrizó en dos días (25–26 nov):** 001 provisión declarativa YAML + bootstrap (PR #119), 002 resolución en la frontera y fin de la auto-vivificación (PR #120), 003 actor de trazabilidad (PR #121), 004 titularidad por registro en la escritura (PR #122) y 005 visibilidad en el recall + backfill D1 (PR #123). Issues #112–#116 cerrados; cada fichero de cada escalón verificado byte a byte contra GitHub por blob SHA.
- **D1–D6 se ejecutaron como se refinaron, con dos enmiendas ratificadas por David durante la ejecución:** el backfill D1 sella plano a `system_default` (DoD literal del issue, sin resolución de slug real por join — la re-atribución queda como opción futura, anotada en D5) y la cobertura del backfill incluye también la colección de imágenes.
- **La superficie creció aditiva, sin tools nuevas:** `owner` opcional en `RecallTextRequest`/`RecallImageRequest` (`min_length=1`, rebotado del payload de tasks por `extra=forbid`), `MemorySearchFilters.owner` y `MemoryHit.owner`; `tools/list` sigue siendo exactamente las seis (cuatro de tasks + dos de recall) y el hueco de la PR #70 se restauró como filtro por `owner` en `_build_filter`.
- **Verificación del 005:** unitarios de paridad retrocompatible (sin filtro = `filters.owner` `None`), filtro al sweep completo y a `images` (simetría), hit con la titularidad del punto, selector is_empty/is_null y error estructural del `ensure_owners`; E2E write-then-read en la VM de desarrollo 5/5 VERDE (26 nov): dispatch real de dos entidades del registro, recall con y sin owner, despacho omiso hallado por `owner=system_default`, simetría visual y 0 puntos sin owner en las cuatro colecciones tras el arranque. E2E de referencia: `scratch/e2e_adr_012_005_visibilidad_recall.py` (patrón de los #113–#115, pin mcp==2.1.1).
- **La consecuencia negativa «registros históricos sin titularidad» quedó cerrada por D1:** `ensure_owners` corre en el arranque de worker y core-mcp, junto a `ensure_collections` — la regla de cierre es garantía de arranque (gemelo ensure_* del ADR-011), auditable en git.
- **Lo que sigue SIN decidir este ADR:** catálogos abiertos, RBAC/permisos y la tool de registro runtime — cada uno abrirá su propio ADR consumiendo la identidad resuelta aquí.

## Addendum ADR-012-A: Registro runtime de entidades

**Status:** Accepted (2 dic 2026) — familia completada: ADR-012-A-001 (#127, PR #130), ADR-012-A-002 (#128, PR #132) y ADR-012-A-003 (#129, E2E register-then-use + docs, esta rama). Proposed 27 nov 2026 (issue #126); aterriza al repo con el merge único de la familia.

### Context and Problem Statement

La Opción D quedó en suspenso con disparador explícito: «la abrirá un diff entre dos clientes reales que la necesiten». El disparador está servido: el YAML de entidades (D2) es sólido como raíz declarativa, pero inmutable en la vida del despliegue y, siendo la única fuente de altas, cada identidad nueva exige tocar config y arranque. Los clientes del sustrato necesitan entidades cuyo ciclo de vida pertenece al cliente, no al despliegue, sin que eso degrade el veneno de la frontera ni la gobernanza.

### Decision Outcome

Las altas runtime llegan por una **tool síncrona `coreai_register_entity`** (D7), ejercida **solo por identidades del YAML con flag `can_register`** (D8), con **colisión de slug = fallo determinista con catálogo inline** (D9). El registro es INSERT en la misma tabla `entities` que `ensure_entities` puebla: la frontera (ADR-012-002) ya resuelve contra la tabla, no contra el YAML, así que la nueva entidad despacha inmediatamente sin tocar la frontera.

- **D7 — Superficie: tool síncrona.** La regla de ADR-005 (única apertura síncrona = recall read-only) queda acotada a la memory layer: los handlers siguen siendo los únicos writers de memoria. `entities` es gobernanza de despliegue, no memoria; esta es la primera apertura síncrona de escritura y se declara excepción explícita y acotada. Read-your-writes: el caso de uso natural es register-then-use; por el lane worker habría ventana write-then-read donde la frontera rebotaría con veneno justo en el flujo más común. Coste deliberado: `tools/list` pasa de seis a siete (guardas `EXPECTED_TOOLS` y `test_dod_tools_list_exacta` actualizadas en la misma familia); contrato en el registry (ADR-006: sin contrato no hay tool).
- **D8 — Gobernanza: flag `can_register` en el YAML.** Responde a la objeción central de la Opción D («el registro sin fricción de revisión degrada el veneno»). El registro no es self-service: exige despachante resuelto en frontera y flag en su definición YAML. El YAML sigue siendo la raíz de confianza; el runtime son hojas delegadas: las entidades runtime JAMÁS reciben el flag (no pueden registrar a su vez), el flag ausente vale `false` (compatibilidad con YAMLs existentes) y `system_default` nace con la puerta ABIERTA por defecto (decisión de David, 30 nov; revocable declarándola con `can_register: false`). El veneno se conserva íntegro: un slug erróneo solo existe si una identidad gobernada lo registra.
- **D9 — Colisión: fallo determinista.** Slug ya presente (venga del YAML o del runtime) → error no recuperable con catálogo inline (estilo ADR-006). La precedencia del YAML sale gratis: el catálogo declarativo nunca puede ser pisado por una alta runtime. Borde inverso: un slug runtime que el YAML gana después es reclamado por `ensure_entities` en el siguiente arranque (patrón D5 del #112) — la raíz declarativa siempre prevalece.

Columna discriminatoria aditiva `origin` (`yaml|runtime`) vía `ensure_columns` (ADR-011) para auditoría. La identidad del registrante viaja como argumento de tool (misma familia de decisión que el #113), no como campo de payload.

### Positive Consequences

*   El disparador de la Opción D queda servido sin abrir la puerta a la auto-vivificación: altas runtime gobernadas, veneno intacto.
*   Read-your-writes: register-then-use funciona en una sola sesión de cliente.
*   El YAML no degrada a histórico: es la fuente del privilegio de registro.

### Negative Consequences

*   Segunda apertura síncrona en la frontera: la superficie mutable síncrona crece; se declara excepción acotada a `entities`, no patrón replicable a la memory layer.
*   `tools/list` 6→7: rompe a quien pinee la superficie exacta (guardas del repo actualizadas en la misma familia).
*   El flag `can_register` es privilegio sin política: una identidad con flag puede registrar cualquier slug; el RBAC posterior lo consumirá.

### Related

*   ADR-005 — la excepción síncrona queda acotada: la memory layer sigue intocada.
*   ADR-006 — contrato del registro; colisión con catálogo inline.
*   ADR-011 — `origin` vía `ensure_columns`; arranque autónomo intacto.
*   ADR-012 Opción D y «Post-implementación» — este addendum decidió el tercero de los «sin decidir».
*   Issue #126 — texto original del addendum (Proposed, 27 nov 2026).

### Familia

- **[ADR-012-A-001]** Sustento de gobernanza (flag `can_register`, columna `origin`, precedencia en `ensure_entities`) — #127, completado 1 dic (PR #130).
- **[ADR-012-A-002]** Contrato + tool `coreai_register_entity` (guardas 6→7) — #128, completado 2 dic (PR #132).
- **[ADR-012-A-003]** E2E register-then-use + docs — #129, esta rama. **E2E 5/5 VERDE** en la VM de desarrollo (2 dic, streamable HTTP `http://localhost:8000/mcp`): alta con despachante con flag (`system_default`, puerta abierta), read-your-writes D7 (dispatch inmediato como la entidad nueva, `entity_id` resuelta igual), colisión D9 con catálogo inline, alta sin flag D8 rebotada, y punto escrito con `owner` = slug nuevo verificado por recall filtrado por `owner` (`hit.owner = e2e-a003-uno`). Script de referencia: `scratch/e2e_012_a_003.py` (gitignored, patrón de los #113/#115, pin `mcp==2.1.1`).
---

# ISSUES

### [ADR-012-001] Provisión declarativa de entidades (YAML montado + bootstrap idempotente) — #112
Implementado y validado (25 nov; PR #119 mergeada a la rama padre). Oráculo de registro para la resolución de la frontera.

### [ADR-012-002] Resolución de identidad en la frontera de despacho — #113
Implementado y validado (25 nov; PR #120 mergeada a la rama padre). Los tres casos de resolución, fin de la auto-vivificación, `tasks.entity_id` aditiva (dueño para la DLQ de la 4.4).

### [ADR-012-003] Actor en el contexto de la tarea — #114
Implementado y validado (26 nov; PR #121 mergeada a la rama padre). Free-string de trazabilidad con default = entidad resuelta; enriquece logs del worker y `error_history`; re-homeado a columna `tasks.actor` en el #115 (D6).

### [ADR-012-004] Titularidad por registro en la escritura (owner ≠ visibility) — #115
Implementado y validado (26 nov; PR #122 mergeada a la rama padre). `owner` estampado desde el contexto en Qdrant y Postgres; separación explícita de `owner` y `visibility` (D3).

### [ADR-012-005] Visibilidad por registro en el recall + regla de cierre de históricos — #116
Completado (26 nov, PR #123): filtro opcional de propietario en el recall (texto e imagen, simetría decidida por David), restauración del hueco de la PR #70 en `_build_filter` como filtro por `owner`, hit con la titularidad del punto, y backfill idempotente de históricos a `system_default` (D1, `ensure_owners` en el arranque). E2E 5/5 en la VM de desarrollo.

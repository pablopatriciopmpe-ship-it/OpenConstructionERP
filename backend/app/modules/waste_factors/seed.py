# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
# Copyright (c) 2026 Artem Boiko / DataDrivenConstruction
"""Default waste-factor library seed.

Loads a small set of generic starter multipliers (concrete, rebar, tiling,
blockwork, and a few more common trades) so the factor library is useful out of
the box. Values are deliberately conservative, generic starting points an
estimator is expected to tune per project and region; they name no supplier or
product, only the material / work category.

Module import stays light on purpose: only :data:`DEFAULT_WASTE_FACTORS` and
stdlib live at module top, and the ORM / session imports are deferred inside
:func:`seed_waste_factors`, so the pure default data can be imported (and
unit-tested) without a database or SQLAlchemy on the path.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# category, label, factor (>= 1, gross = net * factor), note.
# São EXEMPLOS INICIAIS genéricos (não são índices oficiais nem tabelas brasileiras validadas); ajuste à sua obra.
_EXEMPLO = "Exemplo inicial, não é índice oficial: "
DEFAULT_WASTE_FACTORS: list[dict[str, object]] = [
    {
        "category": "concreto",
        "label": "Concreto (excesso de lançamento + perdas)",
        "factor": Decimal("1.03"),
        "note": _EXEMPLO + "folga para excesso de lançamento, perdas e irregularidade da superfície.",
    },
    {
        "category": "vergalhão",
        "label": "Aço de armadura (traspasses + sobras)",
        "factor": Decimal("1.10"),
        "note": _EXEMPLO + "cobre traspasses e sobras de barra além do aço líquido projetado.",
    },
    {
        "category": "revestimento",
        "label": "Revestimento cerâmico (cortes + quebras)",
        "factor": Decimal("1.10"),
        "note": _EXEMPLO + "cortes de borda e quebras em revestimento de parede e piso.",
    },
    {
        "category": "bloco",
        "label": "Alvenaria de blocos (quebras + cortes)",
        "factor": Decimal("1.05"),
        "note": _EXEMPLO + "quebras e perdas de corte em alvenaria de blocos.",
    },
    {
        "category": "tijolo",
        "label": "Alvenaria de tijolos (quebras + cortes)",
        "factor": Decimal("1.05"),
        "note": _EXEMPLO + "quebras e perdas de corte em tijolo aparente e comum.",
    },
    {
        "category": "reboco",
        "label": "Reboco / emboço (mistura + perdas)",
        "factor": Decimal("1.15"),
        "note": _EXEMPLO + "perda de mistura e desperdício em reboco e emboço.",
    },
    {
        "category": "contrapiso",
        "label": "Contrapiso (perdas)",
        "factor": Decimal("1.05"),
        "note": _EXEMPLO + "perdas e tolerância de nível em contrapiso de cimento e areia.",
    },
    {
        "category": "madeira",
        "label": "Madeira / carpintaria (sobras)",
        "factor": Decimal("1.10"),
        "note": _EXEMPLO + "sobras e cortes de defeito em madeira estrutural e de esquadrias.",
    },
    {
        "category": "isolamento",
        "label": "Isolamento (cortes + ajustes)",
        "factor": Decimal("1.07"),
        "note": _EXEMPLO + "perdas de corte e ajuste em placas e mantas de isolamento.",
    },
    {
        "category": "aço estrutural",
        "label": "Aço estrutural (sobras)",
        "factor": Decimal("1.02"),
        "note": _EXEMPLO + "pequena folga de sobras em aço estrutural fabricado.",
    },
]

# Textos em inglês das versões anteriores do seed (categoria -> (label, note)). Servem para reconhecer linhas que
# ainda são o padrão semeado, SEM edição do usuário, e traduzi-las; linha editada nunca casa e não é tocada.
LEGACY_ENGLISH_DEFAULTS: dict[str, tuple[str, str]] = {
    "concrete": ("Concrete (over-pour + spillage)", "Allowance for over-pour, spillage and surface irregularity."),
    "rebar": ("Reinforcement bar (laps + offcuts)", "Covers lap lengths and bar offcuts beyond the net scheduled steel."),
    "tiling": ("Tiling (cuts + breakage)", "Edge cuts and breakage on wall and floor tiling."),
    "blockwork": ("Blockwork (breakage + cuts)", "Breakage and cutting waste on masonry blockwork."),
    "brickwork": ("Brickwork (breakage + cuts)", "Breakage and cutting waste on facing and common brickwork."),
    "plaster": ("Plaster / render (mixing + spillage)", "Mixing loss and spillage on wet plaster and render."),
    "screed": ("Floor screed (spillage)", "Spillage and level tolerance on sand-cement screed."),
    "timber": ("Timber / carpentry (offcuts)", "Offcuts and defect cutting on structural and joinery timber."),
    "insulation": ("Insulation (cuts + fitting)", "Cutting and fitting waste on board and roll insulation."),
    "structural steel": ("Structural steel (offcuts)", "Small offcut allowance on fabricated structural steel."),
}


async def localize_legacy_defaults(session: AsyncSession) -> int:
    """Translate rows that are still the untouched English seed (category, label and note all equal).

    Only text changes (category key, label, note); the factor numbers are never touched, and a row the user edited in
    any of the three fields no longer matches and is left alone. Idempotent.
    """
    from sqlalchemy import select

    from app.modules.waste_factors.models import WasteFactor
    from app.modules.waste_factors.waste_math import normalize_category

    by_category = {normalize_category(str(r["category"])): r for r in DEFAULT_WASTE_FACTORS}
    changed = 0
    rows = (await session.execute(select(WasteFactor))).scalars().all()
    for row in rows:
        legacy = LEGACY_ENGLISH_DEFAULTS.get(str(row.category))
        if legacy is None or (row.label, row.note) != legacy:
            continue
        target = by_category.get(normalize_category(str(row.category)))
        if target is None:
            continue
        row.category = str(target["category"])
        row.label = str(target["label"])
        row.note = str(target["note"])
        changed += 1
    if changed:
        await session.flush()
    return changed


async def seed_waste_factors(
    session: AsyncSession,
    *,
    tenant_id: UUID | None = None,
) -> dict[str, int]:
    """Idempotently insert the default factor library for one tenant scope.

    Skips any category already present for ``tenant_id`` (global rows use
    ``tenant_id IS NULL``), so repeated calls never duplicate a factor. Safe to
    run on every startup.

    Args:
        session: Active async SQLAlchemy session.
        tenant_id: Tenant to seed for, or ``None`` for the global library.

    Returns:
        A ``{"inserted", "skipped", "total_after"}`` count summary, where
        ``total_after`` is the number of distinct categories in scope once the
        seed has run.
    """
    from sqlalchemy import select

    from app.modules.waste_factors.models import WasteFactor
    from app.modules.waste_factors.waste_math import normalize_category

    stmt = select(WasteFactor.category)
    if tenant_id is None:
        stmt = stmt.where(WasteFactor.tenant_id.is_(None))
    else:
        stmt = stmt.where(
            (WasteFactor.tenant_id == tenant_id) | (WasteFactor.tenant_id.is_(None)),
        )
    existing_rows = (await session.execute(stmt)).scalars().all()
    existing = {normalize_category(row) for row in existing_rows}

    inserted = 0
    skipped = 0
    for row in DEFAULT_WASTE_FACTORS:
        category = str(row["category"])
        if normalize_category(category) in existing:
            skipped += 1
            continue
        note = row.get("note")
        session.add(
            WasteFactor(
                category=category,
                label=str(row["label"]),
                factor=Decimal(str(row["factor"])),
                note=str(note) if note is not None else None,
                tenant_id=tenant_id,
            ),
        )
        existing.add(normalize_category(category))
        inserted += 1

    await session.flush()
    translated = await localize_legacy_defaults(session)
    logger.info("Waste-factor seed: inserted=%d skipped=%d translated=%d", inserted, skipped, translated)
    return {"inserted": inserted, "skipped": skipped, "total_after": len(existing)}

"""Padroes de mercado do produto para projetos NOVOS (edicao Brasil).

Brasil é o padrão desta edição. ``OE_PRODUCT_DEFAULTS=brasil`` também pode ser
declarado no deploy; outro valor desliga o perfil. Valores informados
explicitamente pelo chamador sempre vencem.
"""

from __future__ import annotations

import os
from typing import Any

BRASIL: dict[str, Any] = {
    "region": "Brazil",
    "currency": "BRL",
    "locale": "pt-BR",
    "country_code": "BR",
    "classification_standard": "sinapi",
}


def active_profile() -> dict[str, Any] | None:
    return BRASIL if os.environ.get("OE_PRODUCT_DEFAULTS", "brasil").strip().lower() == "brasil" else None


def with_product_defaults(data: Any) -> Any:
    """Copia de ``data`` (``ProjectCreate``) com os padroes nos campos nao informados."""
    profile = active_profile()
    if profile is None:
        return data
    given = data.model_fields_set
    update = {k: v for k, v in profile.items() if k not in given or not getattr(data, k, None)}
    return data.model_copy(update=update) if update else data


ENV_ALLOW_FOREIGN_CONTENT = "OE_ALLOW_FOREIGN_CONTENT"


def foreign_content_allowed() -> bool:
    """Operator override: show libraries priced in other currencies (exceptional use, e.g. demos)."""
    return os.environ.get(ENV_ALLOW_FOREIGN_CONTENT, "").strip().lower() in {"1", "true", "yes"}


def currency_offered(currency: str | None) -> bool:
    """Whether a library/template priced in ``currency`` may be offered in this instance.

    With the Brasil profile only BRL content is offered: there is no conversion and no BRL price for foreign rates,
    and showing them as if they were reais would be false. An empty currency (not priced) is always fine. Without a
    regional profile, or with ``OE_ALLOW_FOREIGN_CONTENT=1``, nothing is hidden.
    """
    profile = active_profile()
    if profile is None or foreign_content_allowed():
        return True
    code = (currency or "").strip().upper()
    return code == "" or code == str(profile.get("currency", "")).upper()

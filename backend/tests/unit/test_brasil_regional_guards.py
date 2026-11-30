"""Evolux Obras: moedas estrangeiras (mão de obra) e fatores de perda em pt-BR."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import product_defaults as pd
from app.modules.labor_rates import router as lr_router
from app.modules.labor_rates.seed import DEFAULT_RATE_TEMPLATES
from app.modules.labor_rates.service import LaborRateService
from app.modules.waste_factors import seed as wf_seed
from app.modules.waste_factors.waste_math import NetLine, apply, batch_net_to_gross, normalize_category


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("OE_PRODUCT_DEFAULTS", raising=False)
    monkeypatch.delenv(pd.ENV_ALLOW_FOREIGN_CONTENT, raising=False)


def test_currency_offered_only_brl_in_the_brasil_profile(monkeypatch):
    assert pd.currency_offered("BRL") and pd.currency_offered("brl") and pd.currency_offered("") and pd.currency_offered(None)
    assert not any(pd.currency_offered(c) for c in ("EUR", "GBP", "USD", "AED", "EGP"))
    monkeypatch.setenv(pd.ENV_ALLOW_FOREIGN_CONTENT, "1")
    assert pd.currency_offered("EUR")
    monkeypatch.delenv(pd.ENV_ALLOW_FOREIGN_CONTENT)
    monkeypatch.setenv("OE_PRODUCT_DEFAULTS", "off")
    assert pd.currency_offered("USD")


def test_labor_seed_data_has_no_currency_this_edition_offers():
    currencies = {r["currency"] for r in DEFAULT_RATE_TEMPLATES}
    assert currencies and not any(pd.currency_offered(c) for c in currencies)  # so seeding inserts nothing


def _tpl(currency: str):
    return SimpleNamespace(id=uuid.uuid4(), owner_id="u1", currency=currency)


def test_labor_listing_hides_foreign_templates_without_deleting_them():
    rows = [_tpl("USD"), _tpl("BRL"), _tpl("GBP"), _tpl("")]

    class _Res:
        def scalars(self):
            return SimpleNamespace(all=lambda: rows)

    async def execute(_stmt):
        return _Res()

    svc = LaborRateService(session=SimpleNamespace(execute=execute))
    listed = asyncio.run(svc.list_templates(owner_id=None))
    assert [t.currency for t in listed] == ["BRL", ""]
    assert len(rows) == 4  # nothing removed from the source


def test_labor_by_id_access_to_a_foreign_template_is_hidden_and_saving_in_a_foreign_currency_is_refused():
    foreign = _tpl("AED")

    async def get_template(_id):
        return foreign

    svc = SimpleNamespace(get_template=get_template)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(lr_router._load_owned_template(svc, foreign.id, "u1", None))
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc2:
        lr_router._refuse_foreign_currency("USD")
    assert exc2.value.status_code == 422
    lr_router._refuse_foreign_currency("BRL")
    lr_router._refuse_foreign_currency("")
    brl = _tpl("BRL")

    async def get_brl(_id):
        return brl

    assert asyncio.run(lr_router._load_owned_template(SimpleNamespace(get_template=get_brl), brl.id, "u1", None)) is brl


def test_waste_categories_in_portuguese_and_english_resolve_to_the_same_entry():
    for a, b in [("concreto", "Concrete"), ("vergalhão", "rebar"), ("Aço", " REBAR "), ("aco", "vergalhao"),
                 ("revestimento", "tiling"), ("aço estrutural", "structural steel")]:
        assert normalize_category(a) == normalize_category(b), (a, b)
    assert normalize_category("aço") != normalize_category("aço estrutural")
    assert normalize_category("Concreto") == "concrete" and normalize_category("vergalhão") == "rebar"
    assert normalize_category("Material Novo ") == "material novo"  # unknown categories: unchanged behaviour


def test_old_english_keys_and_new_portuguese_keys_give_the_same_gross_quantity():
    old = {"rebar": Decimal("1.10"), "concrete": Decimal("1.03")}
    new = {"vergalhão": Decimal("1.10"), "concreto": Decimal("1.03")}
    lines = [NetLine(c, q) for c, q in [("concreto", Decimal("12.5")), ("aço", Decimal("340")), ("concrete", Decimal("10")), ("rebar", Decimal("5"))]]
    r_old = batch_net_to_gross(lines, old)
    r_new = batch_net_to_gross(lines, new)
    assert [x.gross_qty for x in r_old] == [x.gross_qty for x in r_new]
    assert all(x.matched for x in r_old) and all(x.matched for x in r_new)
    assert apply(Decimal("340"), Decimal("1.10")) == r_new[1].gross_qty


def test_waste_seed_defaults_are_portuguese_examples_and_keep_the_factor_numbers():
    numbers = {"concreto": "1.03", "vergalhão": "1.10", "revestimento": "1.10", "bloco": "1.05", "tijolo": "1.05",
               "reboco": "1.15", "contrapiso": "1.05", "madeira": "1.10", "isolamento": "1.07", "aço estrutural": "1.02"}
    got = {r["category"]: str(r["factor"]) for r in wf_seed.DEFAULT_WASTE_FACTORS}
    assert got == numbers
    assert all("não é índice oficial" in str(r["note"]) for r in wf_seed.DEFAULT_WASTE_FACTORS)
    # the legacy English factor numbers are exactly the ones above (no value changed by the translation)
    legacy_numbers = {"concrete": "1.03", "rebar": "1.10", "tiling": "1.10", "blockwork": "1.05", "brickwork": "1.05",
                      "plaster": "1.15", "screed": "1.05", "timber": "1.10", "insulation": "1.07", "structural steel": "1.02"}
    for legacy, number in legacy_numbers.items():
        assert {normalize_category(k): v for k, v in numbers.items()}[normalize_category(legacy)] == number


def test_legacy_translation_only_touches_untouched_default_rows():
    wf = wf_seed
    untouched = SimpleNamespace(category="rebar", label=wf.LEGACY_ENGLISH_DEFAULTS["rebar"][0],
                                note=wf.LEGACY_ENGLISH_DEFAULTS["rebar"][1], factor=Decimal("1.10"))
    edited = SimpleNamespace(category="concrete", label="Concreto da minha obra", note="meu ajuste", factor=Decimal("1.08"))
    custom = SimpleNamespace(category="gesso", label="Gesso", note=None, factor=Decimal("1.2"))
    rows = [untouched, edited, custom]

    class _Res:
        def scalars(self):
            return SimpleNamespace(all=lambda: rows)

    async def execute(_stmt):
        return _Res()

    async def flush():
        return None

    session = SimpleNamespace(execute=execute, flush=flush)
    assert asyncio.run(wf.localize_legacy_defaults(session)) == 1
    assert (untouched.category, untouched.factor) == ("vergalhão", Decimal("1.10"))
    assert "Aço de armadura" in untouched.label and "não é índice oficial" in untouched.note
    assert (edited.category, edited.label, edited.note, edited.factor) == ("concrete", "Concreto da minha obra", "meu ajuste", Decimal("1.08"))
    assert custom.category == "gesso"
    assert asyncio.run(wf.localize_legacy_defaults(session)) == 0  # idempotent

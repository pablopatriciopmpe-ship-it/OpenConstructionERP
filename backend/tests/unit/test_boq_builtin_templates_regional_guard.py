"""Evolux Obras: modelos internos (EUR) não são oferecidos nem aceitos numa instância Brasil (BRL)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.modules.boq import templates as tpl
from app.modules.boq.schemas import BOQFromTemplateRequest
from app.modules.boq.service import BOQService
from app.modules.boq.template_service import TemplateService


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(tpl.ENV_ALLOW_FOREIGN, raising=False)
    monkeypatch.delenv("OE_PRODUCT_DEFAULTS", raising=False)  # default profile = brasil


def _service() -> BOQService:
    return BOQService(session=SimpleNamespace())  # list/create-guard paths never touch the session


def test_every_builtin_is_eur_and_none_is_available_in_a_brl_instance():
    assert tpl.TEMPLATES and all(tpl.builtin_currency(t) == "EUR" for t in tpl.TEMPLATES.values())
    assert tpl.available_builtin_templates() == {}
    assert not any(tpl.builtin_template_available(tid) for tid in tpl.TEMPLATES)


def test_listing_shows_no_builtin_and_therefore_no_eur():
    assert _service().list_templates() == []


def test_creating_a_boq_from_a_builtin_id_is_refused_before_any_write():
    data = BOQFromTemplateRequest(project_id="00000000-0000-0000-0000-000000000001", template_id="residential", area_m2=100)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_service().create_boq_from_template(data, owner_id="u1"))
    assert exc.value.status_code == 403 and "another currency" in exc.value.detail


def test_reading_or_duplicating_a_builtin_by_id_is_refused():
    svc = TemplateService(session=SimpleNamespace())
    for call in (svc.get_detail("residential", "u1"), svc.duplicate("residential", "u1")):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(call)
        assert exc.value.status_code == 403


def test_unknown_id_still_answers_400_and_lists_no_euro_template():
    data = BOQFromTemplateRequest(project_id="00000000-0000-0000-0000-000000000001", template_id="nope", area_m2=10)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(_service().create_boq_from_template(data))  # no owner: skips the user-template lookup
    assert exc.value.status_code == 400 and "residential" not in exc.value.detail


def test_explicit_override_and_non_brazil_profiles_keep_the_original_behaviour(monkeypatch):
    monkeypatch.setenv(tpl.ENV_ALLOW_FOREIGN, "1")
    assert set(tpl.available_builtin_templates()) == set(tpl.TEMPLATES)
    assert len(_service().list_templates()) == len(tpl.TEMPLATES)
    monkeypatch.delenv(tpl.ENV_ALLOW_FOREIGN)
    monkeypatch.setenv("OE_PRODUCT_DEFAULTS", "off")  # no regional profile
    assert set(tpl.available_builtin_templates()) == set(tpl.TEMPLATES)

"""Field-specific guidance must not consume collection budgets."""

import pytest

from tests.contract.test_dashboard_javascript import run_js
from tests.contract.test_dashboard_renderer import fixture as fixture
from tests.contract.test_dashboard_controller import payload as payload


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("choose(collectionForm.elements.collection_institution_ids,[])", "请选择至少一个授权机构"),
        ("collectionForm.elements.collection_start.value=''", "请选择采集开始日期"),
        ("collectionForm.elements.collection_end.value=''", "请选择采集结束日期"),
        ("collectionForm.elements.collection_start.value='2026-10-20'", "结束日期不能早于开始日期"),
        ("collectionForm.elements.collection_end.value='2026-10-30'", "单次最多采集7天"),
        ("collectionForm.elements.collection_consent.checked=false", "请勾选本次一次性来源预算"),
    ],
)
def test_collection_field_guidance_never_submits(fixture, change, message):
    fixture["change"] = change
    fixture["message"] = message
    run_js(
        fixture,
        "latest=status('a'.repeat(64),true);await page.mount();collectReady();"
        + change
        + ";await page.submitCollection();"
        + "assert.equal(calls.filter(x=>x.path==='/dashboard/collect').length,0);"
        + "assert.ok(root.querySelector('#collection-note').textContent.includes(f.message));"
        + "assert.equal(keyId,0);page.dispose();",
    )

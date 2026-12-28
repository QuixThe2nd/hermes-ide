"""The managed image rows: model id → gateway, and a de-duplicated union catalog."""

from unittest.mock import patch

import tools.image_generation_managed as managed
from plugins.image_gen.krea import KREA_MODEL_IDS
from tools.image_generation_catalog import DEFAULT_MODEL, FAL_MODELS


def test_every_fal_and_krea_model_resolves_to_its_own_gateway_and_the_rest_to_fal():
    assert managed.managed_backend_for_model(None) == managed.FAL
    assert {managed.managed_backend_for_model(m) for m in FAL_MODELS} == {managed.FAL}
    assert {managed.managed_backend_for_model(m) for m in KREA_MODEL_IDS} == {managed.KREA}
    # No third gateway: anything outside both catalogs falls back to the FAL default.
    assert managed.managed_backend_for_model("vendor/some-other-model") == managed.FAL


def test_union_catalog_lists_each_model_once():
    fal_collision = next(iter(FAL_MODELS))

    def rows(name):
        return {
            "krea": [{"id": m, "display": m} for m in KREA_MODEL_IDS]
                    + [{"id": fal_collision, "display": "krea copy"}],  # same id as a FAL entry
        }[name]

    with patch.object(managed, "_plugin_rows", side_effect=rows):
        catalog, default = managed.managed_image_catalog()

    assert default == DEFAULT_MODEL
    assert {meta["backend"] for meta in catalog.values()} <= {managed.FAL, managed.KREA}
    # The Krea row wins over the FAL entry with the same id — each model listed once.
    assert catalog[fal_collision]["backend"] == managed.KREA
    assert catalog[fal_collision]["display"] == "krea copy"
    assert KREA_MODEL_IDS <= set(catalog) and not any(m.startswith("fal-ai/krea/") for m in catalog)

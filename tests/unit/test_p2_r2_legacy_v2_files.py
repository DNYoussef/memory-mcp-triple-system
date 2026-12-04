"""Phase 2 round 2 (Assayer L3, laneC/assayer-p2-review.md). Run RED on 9b2a669 first.

A store with v2 files (completion receipt, lineage marker) but no manifest is a damaged v2 store, not legacy.
A fixture embedder stands in for the model; nothing is loaded.
"""
import pytest

from src.stores import idem_v2
from tests.unit.test_1c_r2 import (
    Embedder,
    env,  # noqa: F401  (fixture)
    make,  # noqa: F401  (fixture)
)
from tests.unit.test_p2_legacy_migration import legacy_store


# lifecycle-v2/pending.json never reaches legacy_manifest: the lifecycle manager refuses an unreplayable journal first
@pytest.mark.parametrize(
    "rel",
    [
        "ingestion-v2/" + "0" * 64 + ".complete.json",
        "lifecycle-v2/" + "0" * 16 + ".json",
    ],
)
def test_legacy_migration_is_refused_when_v2_files_exist(make, env, rel):
    legacy_store(env)
    path = env / rel
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="ascii")
    with pytest.raises(idem_v2.Uncertain, match="not treating the store as legacy"):
        make()._idem_migrate("g2", Embedder("unit-fixture-2", width=5, value=0.25))
    assert not (env / "active-generation.json").exists()


def test_legacy_migration_ignores_empty_v2_folders(make, env):
    legacy_store(env)
    (env / "ingestion-v2").mkdir()
    (env / "lifecycle-v2").mkdir()
    reply = make()._idem_migrate("g2", Embedder("unit-fixture-2", width=5, value=0.25))
    assert reply["success"] and reply["rows"] == 3, reply

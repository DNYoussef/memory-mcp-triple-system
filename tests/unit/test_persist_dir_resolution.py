"""F3: ChromaDB persist-directory resolution must honor MEMORY_MCP_DATA_DIR.

Regression for the silent wrong-store footgun: a direct VectorIndexer (or any
caller) that does not pass an explicit dir must resolve to the configured store,
not a hardcoded /data/chroma. Precedence:

    explicit arg > CHROMA_PERSIST_DIR > MEMORY_MCP_DATA_DIR/chroma > /data/chroma

The /data/chroma fallback (Railway volume default) is preserved when nothing is
set - that behavior is intentional and asserted by test_gate4_regression.
"""

import os
import unittest

from src.indexing.vector_indexer import resolve_persist_dir


class TestResolvePersistDir(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: os.environ.get(k) for k in ("CHROMA_PERSIST_DIR", "MEMORY_MCP_DATA_DIR")
        }
        for k in self._saved:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_explicit_arg_returned_verbatim(self):
        self.assertEqual(resolve_persist_dir("/explicit"), "/explicit")
        os.environ["MEMORY_MCP_DATA_DIR"] = "/from/data"
        self.assertEqual(resolve_persist_dir("/from/data/chroma"), "/from/data/chroma")

    def test_explicit_arg_outside_the_configured_root_is_refused(self):
        # 1C round 2 (Keel F2): this test used to assert that an explicit path won over conflicting variables.
        os.environ["MEMORY_MCP_DATA_DIR"] = "/from/data"
        with self.assertRaises(ValueError):
            resolve_persist_dir("/explicit")
        os.environ["CHROMA_PERSIST_DIR"] = "/from/env"
        with self.assertRaises(ValueError):
            resolve_persist_dir("/from/data/chroma")

    def test_disagreeing_chroma_and_data_dir_are_refused(self):
        # 1C (oracle-v2 CONTRACT data-dir rule): Chroma, receipts and the K5 record come from ONE data root.
        # This test used to assert that CHROMA_PERSIST_DIR silently won over a different MEMORY_MCP_DATA_DIR.
        os.environ["CHROMA_PERSIST_DIR"] = "/from/env"
        os.environ["MEMORY_MCP_DATA_DIR"] = "/from/data"
        with self.assertRaises(ValueError):
            resolve_persist_dir()

    def test_chroma_env_used_when_it_agrees_with_data_dir(self):
        os.environ["MEMORY_MCP_DATA_DIR"] = os.path.join("tmpdata", "store")
        os.environ["CHROMA_PERSIST_DIR"] = os.path.join("tmpdata", "store", "chroma")
        self.assertEqual(
            resolve_persist_dir(), os.path.join("tmpdata", "store", "chroma")
        )

    def test_memory_data_dir_used_when_no_chroma_env(self):
        # This is the bug: MEMORY_MCP_DATA_DIR was ignored on the direct path.
        os.environ["MEMORY_MCP_DATA_DIR"] = os.path.join("tmpdata", "store")
        self.assertEqual(
            resolve_persist_dir(),
            os.path.join("tmpdata", "store", "chroma"),
        )

    def test_default_fallback_preserved(self):
        # Nothing set -> the durable Railway volume default, unchanged.
        self.assertEqual(resolve_persist_dir(), "/data/chroma")


if __name__ == "__main__":
    unittest.main()

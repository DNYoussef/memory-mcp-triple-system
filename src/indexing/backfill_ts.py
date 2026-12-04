"""One-time maintenance: add the numeric *_ts and stage metadata that old rows lack.

Run it on purpose, with no other process using the data directory:
    python -m src.indexing.backfill_ts [collection ...]     (default: memory_chunks)
Exit 0 and BACKFILL-OK when every collection was processed, 1 otherwise.
"""
import sys

from .vector_indexer import VectorIndexer


def main(argv):
    failed = 0
    for name in argv or ["memory_chunks"]:
        indexer = VectorIndexer(collection_name=name)
        # No collection (backend missing or unopened) is a failure, not "0 rows repaired".
        repaired = (
            -1 if indexer.collection is None else indexer._backfill_legacy_metadata()
        )
        print(f"{name}: {'FAILED' if repaired < 0 else f'{repaired} rows repaired'}")
        failed += repaired < 0
    print("BACKFILL-OK" if not failed else "BACKFILL-FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

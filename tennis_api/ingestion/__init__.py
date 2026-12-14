"""Historical source ingestion for #10: dump retrieval, raw manifests and parsers.

Only ``dump_retrieval`` (and the ``fetch_enwiki`` command built on it) fetches
data, and only from the dump the historical source policy pins, when its gates
allow ``automated_ingestion`` (``tennis_api.source_policy``).
"""

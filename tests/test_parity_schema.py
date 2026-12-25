"""The Rust engine creates the tables Python creates."""
from scripts.parity import schema_vectors


def test_exported_schema_is_current():
    assert schema_vectors.SCHEMA.read_text(encoding="utf-8") == schema_vectors.schema_json(), "run: python scripts/parity/schema_vectors.py"

"""Legacy query facade re-exporting domain helpers and index bootstrap."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.domain.agent import (
    decode_cursor,
    encode_cursor,
    iso_out,
    uid_from_href,
)
from app.domain.agent import (
    event_matches_query as matches,
)

__all__ = [
    "decode_cursor",
    "encode_cursor",
    "ensure_mapping_uid_index",
    "iso_out",
    "matches",
    "uid_from_href",
]


def ensure_mapping_uid_index(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_event_mappings_source_ical_uid "
                "ON event_mappings (source_id, ical_uid)"
            )
        )

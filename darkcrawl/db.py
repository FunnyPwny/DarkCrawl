"""SQLite storage: the Database class composed from its store mixins.

See docs/DATABASE.md for the schema reference, state machine and maintenance SQL.
db_schema: schema and codes · db_core: connection and sites · db_frontier: crawl queue · db_triage: triage results · db_graph: link graph and exports.
"""
from .db_core import CoreStore
from .db_frontier import FrontierStore
from .db_graph import GraphStore
from .db_icons import IconStore
from .db_schema import (  # noqa: F401  (re-exported for callers)
    FRONTIER_UPSERT,
    SCHEMA,
    SCHEME_CODES,
    SCHEME_NAMES,
    STATE_CODES,
    locked,
    schema_complete,
)
from .db_triage import TriageStore


class Database(CoreStore, FrontierStore, TriageStore, GraphStore, IconStore):
    """The crawl database. Behaviour lives in the store mixins."""

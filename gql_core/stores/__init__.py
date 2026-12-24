"""Graph stores: run GQL-Core on an embedded graph database instead of Python objects.

    from gql_core import run
    from gql_core.stores import RelateStore

    with RelateStore("friends.db") as store:
        store.load(graph)                 # any PropertyGraph
        run("MATCH (p:Person) RETURN p.name", store)

The databases are optional dependencies: ``gql-core[relate]`` and ``gql-core[ladybug]``.
"""

from gql_core.stores.base import GraphStore, StoreError, UnsupportedByStore
from gql_core.stores.ladybug import LadybugStore
from gql_core.stores.relate import RelateStore

__all__ = ["GraphStore", "LadybugStore", "RelateStore", "StoreError", "UnsupportedByStore"]

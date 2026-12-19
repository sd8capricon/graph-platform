import json
import re
from typing import Any

from psycopg import AsyncConnection

# Node/edge property listing the knowledge bases that contributed the element.
# Owned by this repository: `merge_node`/`merge_relationship` maintain it and
# `release_knowledge_base` consumes it, so a caller-supplied value is ignored.
KNOWLEDGE_BASE_IDS_PROPERTY = "knowledge_base_ids"

_PLAIN_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class AgeGraphRepository:
    """Repository for Apache Age graph operations.

    Provides a high-level interface for creating, querying, and manipulating
    Apache Age graphs and their nodes/relationships. All operations are executed
    against a PostgreSQL database with the Apache Age extension, via an async
    psycopg connection.

    Attributes:
        pg_connection: An active psycopg async PostgreSQL database connection.
    """

    def __init__(self, pg_connection: AsyncConnection):
        """Initialize the repository with a PostgreSQL connection.

        Args:
            pg_connection: A psycopg async connection object to a PostgreSQL
                database with the Apache Age extension installed.
        """
        self.pg_connection = pg_connection

    @classmethod
    def _age_literal(cls, value: Any) -> str:
        """Convert a Python value to its Apache Age Cypher literal representation.

        Handles strings with escaping, None, booleans, numbers, lists and maps.
        Nested maps use unquoted (or backtick-quoted) keys rather than JSON's
        double-quoted keys, which AGE's Cypher map grammar rejects.
        """
        if isinstance(value, str):
            escaped = value.replace("\\", "\\\\").replace("'", "\\'")
            escaped = (
                escaped.replace("\b", "\\b")
                .replace("\f", "\\f")
                .replace("\n", "\\n")
                .replace("\r", "\\r")
                .replace("\t", "\\t")
            )
            out: list[str] = []
            for char in escaped:
                code = ord(char)
                if code < 0x20 or code == 0x7F:
                    out.append(f"\\u{code:04x}")
                else:
                    out.append(char)
            return "'" + "".join(out) + "'"
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, (list, tuple)):
            return "[" + ", ".join(cls._age_literal(item) for item in value) + "]"
        if isinstance(value, dict):
            entries = [
                f"{cls._property_key(key)}: {cls._age_literal(item)}"
                for key, item in value.items()
            ]
            return "{" + ", ".join(entries) + "}"
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _property_key(key: Any) -> str:
        """Render a property-map key without allowing it to break out of the map.

        Plain identifiers stay unquoted (keeping the emitted Cypher readable);
        anything else is backtick-quoted and any embedded backtick doubled.
        Control characters are rejected outright, since Cypher identifiers
        cannot safely carry them.
        """
        if not isinstance(key, str) or not key or any(
            ord(char) < 0x20 or ord(char) == 0x7F for char in key
        ):
            raise ValueError(f"property name must be a non-empty printable string, got {key!r}")
        if _PLAIN_IDENTIFIER.fullmatch(key):
            return key
        return "`" + key.replace("`", "``") + "`"

    @classmethod
    def _age_properties_literal(cls, properties: dict[str, Any]) -> str:
        """Convert a properties dictionary to Apache Age property literal syntax.

        Transforms a dictionary of key-value pairs into the Cypher property
        syntax (e.g., {name: 'John', age: 30}). Empty dictionaries return
        an empty string.

        Args:
            properties: A dictionary of property names to values.

        Returns:
            A string in Apache Age property literal format, or empty string if
            the properties dictionary is empty.
        """
        if not properties:
            return ""
        entries = [
            f"{cls._property_key(key)}: {cls._age_literal(value)}"
            for key, value in properties.items()
        ]
        return " {" + ", ".join(entries) + "}"

    @staticmethod
    def _sql_literal(value: str) -> str:
        """Quote a value as a PostgreSQL string literal (standard_conforming_strings)."""
        if not isinstance(value, str):
            raise ValueError("SQL literal value must be a string")
        return "'" + value.replace("'", "''") + "'"

    @staticmethod
    def _graph_literal(graph_name: str) -> str:
        """Quote a graph name as a SQL string literal."""
        if not graph_name:
            raise ValueError("graph_name must not be empty")
        return AgeGraphRepository._sql_literal(graph_name)

    @classmethod
    def _cypher_source(cls, graph_name: str, body: str) -> str:
        """Wrap a Cypher body in a collision-free PostgreSQL dollar-quoted tag."""
        tag = "$age$"
        suffix = 0
        while tag in body:
            suffix += 1
            tag = f"$age{suffix}$"
        return f"cypher({cls._graph_literal(graph_name)}, {tag}{body}{tag})"

    @staticmethod
    def _quoted_identifier(value: str) -> str:
        """Quote a PostgreSQL identifier, doubling embedded double quotes."""
        if not value:
            raise ValueError("identifier must not be empty")
        return '"' + value.replace('"', '""') + '"'

    @classmethod
    def _claim_clause(cls, variable: str, knowledge_base_id: str) -> str:
        """A `SET` adding `knowledge_base_id` to an element's contributor list, once.

        Idempotent: a replayed merge finds the id already present and leaves the
        list unchanged, so a redelivered ingestion task cannot duplicate it.
        """
        kb = cls._age_literal(knowledge_base_id)
        ids = f"{variable}.{KNOWLEDGE_BASE_IDS_PROPERTY}"
        return (
            f"SET {ids} = CASE WHEN {kb} IN coalesce({ids}, []) THEN {ids} "
            f"ELSE coalesce({ids}, []) + [{kb}] END"
        )

    @staticmethod
    def _without_claims(properties: dict[str, Any]) -> dict[str, Any]:
        """Drop the repository-owned contributor list from caller properties."""
        return {
            key: value
            for key, value in properties.items()
            if key != KNOWLEDGE_BASE_IDS_PROPERTY
        }

    @staticmethod
    def _validate_label(label: str) -> str:
        """Reject a label that cannot be safely inlined into a Cypher pattern.

        Node ids and property values go through `_age_properties_literal()`,
        which quotes and escapes them. A label has no literal form — it must be
        inlined bare as `:{label}` — so anything that is not a plain identifier
        (empty, whitespace, `Driver) DETACH DELETE (a`) is rejected here rather
        than concatenated into a query. `create_node()`/`search_relationships()`
        inline labels unguarded, but their labels come from validated
        `KnowledgeBase` data; `get_label_schema()`'s comes straight off an LLM
        tool call, so it is checked.

        Args:
            label: The label to validate.

        Returns:
            The label unchanged, if it is safe to inline.

        Raises:
            ValueError: If `label` is empty or not a valid identifier.
        """
        if not label or not label.isidentifier():
            raise ValueError(f"label must be a valid graph label, got {label!r}")
        return label

    @staticmethod
    def _parse_agtype(value: str) -> Any:
        """Parse a raw `agtype` column value into a plain Python value.

        Apache Age 1.8 appends type annotations such as `::vertex`, `::edge`,
        `::numeric` and `::path` to values (including nested numeric property
        values). Strip those annotations outside string literals before JSON
        decoding; annotations inside strings are data and are preserved.
        """
        text = value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)
        out: list[str] = []
        in_string = False
        escaped = False
        index = 0
        while index < len(text):
            char = text[index]
            if in_string:
                out.append(char)
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                index += 1
                continue
            if char == '"':
                in_string = True
                out.append(char)
                index += 1
                continue
            if char == ":" and index + 1 < len(text) and text[index + 1] == ":":
                end = index + 2
                while end < len(text) and (
                    text[end].isalnum() or text[end] in ("_", ".")
                ):
                    end += 1
                if end > index + 2:
                    index = end
                    continue
            out.append(char)
            index += 1
        return json.loads("".join(out))

    async def create_graph(self, graph_name: str) -> str:
        """Create a new Apache Age graph in the database.

        Args:
            graph_name: The name of the graph to create.

        Returns:
            The SQL query string that was executed.

        Raises:
            Exception: If the graph already exists or if the database operation fails.
        """
        query = f"SELECT * FROM ag_catalog.create_graph({self._graph_literal(graph_name)});"
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def delete_graph(self, graph_name: str) -> str:
        """Drop (delete) an Apache Age graph and all its contents.

        Cascades the deletion, removing all nodes, edges, and associated data
        within the graph.

        Args:
            graph_name: The name of the graph to delete.

        Returns:
            The SQL query string that was executed.

        Raises:
            Exception: If the graph does not exist or if the database operation fails.
        """
        query = f"SELECT * FROM ag_catalog.drop_graph({self._graph_literal(graph_name)}, true);"
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def graph_exists(self, graph_name: str) -> bool:
        """Check if a graph exists in the database.

        Args:
            graph_name: The name of the graph to check.

        Returns:
            True if the graph exists, False otherwise.
        """
        query = (
            "SELECT 1 FROM ag_catalog.ag_graph "
            f"WHERE name = {self._graph_literal(graph_name)};"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        result = await cursor.fetchone()
        return result is not None

    async def _ensure_label(self, graph_name: str, label: str, create_function: str) -> None:
        """Idempotently create a vertex/edge label's underlying table.

        Apache Age auto-creates a label's table the first time a Cypher `CREATE`
        references it, but that auto-create races when several `CREATE`
        statements for the same brand-new label run back-to-back inside one
        uncommitted transaction, raising `psycopg.errors.DuplicateTable:
        relation "<Label>" already exists`. Explicitly creating the label once,
        before any `CREATE` touches it, avoids the race — a bulk load of many
        same-label nodes/relationships in one transaction is exactly this case.

        A newly created label also gets a GIN index on its `properties` column.
        Apache Age compiles an inline property map - `MATCH (n {id: 'x'})` or
        `MATCH (n {knowledge_base_ids: ['kb']})` - to `properties @> ...`, which
        this index serves; a `WHERE` comparison does not use it. Each label is
        its own table, so each needs its own index. `fastupdate = off` keeps new
        entries out of GIN's pending list: otherwise the planner won't use the index
        for freshly written rows until a VACUUM (so neither `merge_relationship()`'s
        endpoint lookups nor a prompt unpublish would). The cost is slower inserts
        (about 20 µs per row locally). An existing label is left as is: graphs
        created before this index must be rebuilt to get it.

        Args:
            graph_name: The name of the graph the label belongs to.
            label: The vertex/edge label to ensure exists. Must be a valid identifier.
            create_function: The `ag_catalog` function to call when the label is
                missing — `"create_vlabel"` or `"create_elabel"`.

        Raises:
            ValueError: If `label` is not a valid identifier.
        """
        self._validate_label(label)
        exists_query = (
            "SELECT 1 FROM ag_catalog.ag_label l "
            "JOIN ag_catalog.ag_graph g ON l.graph = g.graphid "
            f"WHERE g.name = {self._graph_literal(graph_name)} "
            f"AND l.name = {self._sql_literal(label)};"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(exists_query)
        if (await cursor.fetchone()) is not None:
            return
        await cursor.execute(
            f"SELECT ag_catalog.{create_function}("
            f"{self._graph_literal(graph_name)}, {self._sql_literal(label)});"
        )
        graph_identifier = self._quoted_identifier(graph_name)
        label_identifier = self._quoted_identifier(label)
        await cursor.execute(
            f"CREATE INDEX ON {graph_identifier}.{label_identifier} USING gin (properties) "
            "WITH (fastupdate = off);"
        )

    async def ensure_vertex_label(self, graph_name: str, label: str) -> None:
        """Create a vertex label's underlying table if it doesn't already exist.

        Args:
            graph_name: The name of the graph the label belongs to.
            label: The vertex label to ensure exists.
        """
        await self._ensure_label(graph_name, label, "create_vlabel")

    async def ensure_edge_label(self, graph_name: str, label: str) -> None:
        """Create an edge label's underlying table if it doesn't already exist.

        Args:
            graph_name: The name of the graph the label belongs to.
            label: The edge label to ensure exists.
        """
        await self._ensure_label(graph_name, label, "create_elabel")

    async def get_nodes(self, graph_name: str, label: str | None = None) -> str:
        """Query nodes in a graph, optionally filtered by label.

        Args:
            graph_name: The name of the graph to query.
            label: Optional label to filter nodes by. If None, returns all nodes.

        Returns:
            The SQL query string that was executed.
        """
        if label:
            self._validate_label(label)
            pattern = f"(n:{label})"
        else:
            pattern = "(n)"
        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MATCH {pattern} RETURN n')} "
            "AS (n agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def create_node(
        self, graph_name: str, label: str, properties: dict[str, Any]
    ) -> str:
        """Create a new node in the graph.

        Args:
            graph_name: The name of the graph.
            label: The label (type) of the node.
            properties: A dictionary of node properties.

        Returns:
            The SQL query string that was executed.
        """
        self._validate_label(label)
        node_properties = self._without_claims(dict(properties))
        properties_literal = self._age_properties_literal(node_properties)
        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'CREATE (n:{label}{properties_literal}) RETURN n')} "
            "AS (v agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def merge_node(
        self,
        graph_name: str,
        label: str,
        properties: dict[str, Any],
        *,
        knowledge_base_id: str | None = None,
    ) -> str:
        """Idempotently create-or-update a node, keyed on its `id` property.

        `create_node()` always issues a bare `CREATE`, so re-running it (e.g. an
        at-least-once Celery redelivery) duplicates the node. `MERGE` on the
        app-level `id` property makes the write repeatable: the first call
        creates the node, later calls match it and merge the supplied properties
        into it. This is the write path the ingestion pipeline needs before any
        retry can be enabled (see ADR-0005's "Idempotency" section).

        With `knowledge_base_id`, the id is added (once) to the node's
        `knowledge_base_ids` list, recording every knowledge base that
        contributed the node so `release_knowledge_base()` can later remove
        exactly one knowledge base's claim.

        Args:
            graph_name: The name of the graph.
            label: The label (type) of the node. Must be a valid identifier.
            properties: A dictionary of node properties. Must contain a non-empty
                `id`, since that is the merge key. A `knowledge_base_ids` entry is
                ignored: that property belongs to this repository.
            knowledge_base_id: Knowledge base contributing this node, if any.

        Returns:
            The SQL query string that was executed.

        Raises:
            ValueError: If `label` is not a valid identifier, or `properties` has
                no `id` (a `MERGE` on a label alone would match every node of the
                label rather than one node).
        """
        self._validate_label(label)
        node_id = properties.get("id")
        if not node_id:
            raise ValueError("merge_node requires an 'id' property to merge on")
        identity_literal = self._age_properties_literal({"id": node_id})
        props_literal = self._age_properties_literal(self._without_claims(properties))
        claim = (
            f"{self._claim_clause('n', knowledge_base_id)} " if knowledge_base_id else ""
        )
        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MERGE (n:{label}{identity_literal}) SET n += {props_literal} {claim}RETURN n')} "
            "AS (n agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def update_node(
        self, graph_name: str, node_id: str, properties: dict[str, Any]
    ) -> str:
        """Update properties on an existing node.

        Merges the provided properties with existing node properties.

        Args:
            graph_name: The name of the graph.
            node_id: The unique identifier of the node to update.
            properties: A dictionary of properties to merge into the node.

        Returns:
            The SQL query string that was executed.
        """
        properties = self._without_claims(properties)
        props = self._age_properties_literal(properties)
        identity_literal = self._age_properties_literal({"id": node_id})
        match_clause = f"MATCH (n{identity_literal})"
        body = (
            f"{match_clause} SET n += {props} RETURN n"
            if props
            else f"{match_clause} RETURN n"
        )
        query = f"SELECT * FROM {self._cypher_source(graph_name, body)} AS (v agtype);"
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def delete_node(self, graph_name: str, node_id: str) -> str:
        """Delete a node from the graph.

        Also detaches and deletes all edges connected to this node.

        Args:
            graph_name: The name of the graph.
            node_id: The unique identifier of the node to delete.

        Returns:
            The SQL query string that was executed.
        """
        identity_literal = self._age_properties_literal({"id": node_id})
        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MATCH (n{identity_literal}) DETACH DELETE n RETURN count(n)')} "
            "AS (count agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def release_knowledge_base(
        self, graph_name: str, knowledge_base_id: str
    ) -> list[str]:
        """Remove one knowledge base's claim on the graph, deleting what it alone owned.

        Deletes every relationship and node whose `knowledge_base_ids` is just
        this knowledge base, then drops its id from the lists of elements that
        another knowledge base also contributed. Nodes are `DETACH DELETE`d, so
        any relationship still attached to a deleted node goes with it.
        Relationships are handled before nodes.

        Every statement matches claims with an inline property map,
        `{knowledge_base_ids: [kb]}`. Apache Age compiles that to a containment
        test (`properties @> ...`, true for any list including `kb`) that the
        per-label GIN index serves (see `_ensure_label()`), so only this knowledge
        base's elements are read. Don't rewrite it as `WHERE kb IN ...`: that
        scans every element of the graph.

        Deleting before releasing matters too. The reverse order would have to
        find emptied lists, which the index cannot do because every list
        contains `[]`. Each step is also a single clause, because Apache Age 1.8
        silently skips a `SET ... WITH ... WHERE ... DELETE` chain. A replay is
        safe: once the sole-owned elements are deleted, the release step
        finishes the job. Elements written without `knowledge_base_id` have no
        list and are never matched. Callers commit.

        Args:
            graph_name: The name of the graph.
            knowledge_base_id: The knowledge base whose claim to remove.

        Returns:
            The SQL query strings that were executed, in order.
        """
        if not knowledge_base_id:
            raise ValueError("knowledge_base_id is required to release a knowledge base")
        kb = self._age_literal(knowledge_base_id)
        prop = KNOWLEDGE_BASE_IDS_PROPERTY
        claimed = "{" + f"{prop}: [{kb}]" + "}"

        def sole_owner(var: str) -> str:
            return f"size({var}.{prop}) = 1"

        def release(var: str) -> str:
            return f"SET {var}.{prop} = [x IN {var}.{prop} WHERE x <> {kb}]"

        statements = [
            f"MATCH ()-[r {claimed}]->() WHERE {sole_owner('r')} DELETE r RETURN count(r)",
            f"MATCH ()-[r {claimed}]->() {release('r')} RETURN count(r)",
            f"MATCH (n {claimed}) WHERE {sole_owner('n')} DETACH DELETE n RETURN count(n)",
            f"MATCH (n {claimed}) {release('n')} RETURN count(n)",
        ]
        cursor = self.pg_connection.cursor()
        queries = []
        for statement in statements:
            query = (
                f"SELECT * FROM {self._cypher_source(graph_name, statement)} "
                "AS (count agtype);"
            )
            await cursor.execute(query)
            queries.append(query)
        return queries

    async def get_relationships(self, graph_name: str, label: str | None = None) -> str:
        """Query relationships in a graph, optionally filtered by label.

        Args:
            graph_name: The name of the graph to query.
            label: Optional relationship label to filter by. If None, returns all relationships.

        Returns:
            The SQL query string that was executed.
        """
        label_filter = f" WHERE type(r) = {self._age_literal(label)}" if label else ""
        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MATCH ()-[r]-() {label_filter} RETURN r')} "
            "AS (r agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def get_node_neighbours(
        self,
        graph_name: str,
        node_id: str,
        relationship_labels: list[str] | None = None,
    ) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
        """Fetch a node's neighbours, as (source, relationship, target) triplets.

        Matches the node by its `id` property (the app-level identifier stamped onto
        every vertex by `create_node`), not Apache Age's own internal vertex id.
        Traverses relationships in both directions and, for each one, orients
        source/target using the edge's own `start_id`/`end_id` rather than assuming
        the queried node is always the source. De-duplicates so a single physical
        relationship is never returned twice (Apache Age can surface an undirected
        match twice, once per traversal direction).

        Args:
            graph_name: The name of the graph to query.
            node_id: The `id` property value of the node whose relationships to fetch.
            relationship_labels: Optional relationship labels to filter by. If None
                or empty, all relationship labels are included.

        Returns:
            A list of `(source, relationship, target)` tuples, each a plain dict
            parsed from the vertex/edge `agtype` payload, with no relationship
            repeated.
        """
        id_filter = self._age_properties_literal({"id": node_id})
        label_filter = ""
        if relationship_labels:
            literal_labels = ", ".join(
                self._age_literal(label) for label in relationship_labels
            )
            label_filter = f" WHERE type(r) IN [{literal_labels}]"

        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MATCH (a{id_filter})-[r]-(b){label_filter} RETURN a, r, b')} "
            "AS (a agtype, r agtype, b agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        rows = await cursor.fetchall()

        seen_edge_ids: set[Any] = set()
        triplets: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        for a_raw, r_raw, b_raw in rows:
            a_vertex = self._parse_agtype(a_raw)
            edge = self._parse_agtype(r_raw)
            b_vertex = self._parse_agtype(b_raw)

            edge_id = edge["id"]
            if edge_id in seen_edge_ids:
                continue
            seen_edge_ids.add(edge_id)

            if edge["start_id"] == a_vertex["id"]:
                source, target = a_vertex, b_vertex
            else:
                source, target = b_vertex, a_vertex

            triplets.append((source, edge, target))

        return triplets

    async def _neighborhood_shape(
        self, graph_name: str, anchor: str
    ) -> list[tuple[str, str, str, int]]:
        """Aggregate the relationship shape around an anchor pattern fragment.

        `anchor` is the text appended to the pattern variable `a` in
        `MATCH (a<anchor>)`: a property literal such as ` {id: 'driver-1'}` (one
        node instance, from `get_node_schema()`) or a label fragment such as
        `:Driver` (every node carrying that label, from `get_label_schema()`).
        Everything after the anchor is identical for both, which is why they
        share this helper rather than duplicating the two-direction query pair.

        Unlike `get_node_neighbours()`, which returns every relationship
        instance along with its neighbor's full properties, this returns only the
        distinct relationship label / neighbor label combinations and how many
        relationships match each. The counting is done by the database, so a
        high-degree anchor costs a handful of rows rather than one per relationship.

        Runs one query per direction (outgoing, then incoming) rather than a single
        undirected match, so each row's direction is known from the query that
        produced it and no `start_id`/`end_id` comparison is needed. A self-loop
        legitimately appears in both directions.

        Args:
            graph_name: The name of the graph to query.
            anchor: The already-escaped/validated pattern fragment to append to
                the anchor variable `a`.

        Returns:
            A list of `(relationship_label, direction, neighbor_label, count)`
            tuples, outgoing entries first then incoming, each group sorted by
            `(relationship_label, neighbor_label)` since the database does not
            guarantee row order.
        """
        cursor = self.pg_connection.cursor()

        entries: list[tuple[str, str, str, int]] = []
        for direction, pattern in (
            ("outgoing", f"MATCH (a{anchor})-[r]->(b)"),
            ("incoming", f"MATCH (a{anchor})<-[r]-(b)"),
        ):
            query = (
                f"SELECT * FROM {self._cypher_source(graph_name, f'{pattern} RETURN type(r), label(b), count(*)')} "
                "AS (relationship agtype, neighbor_label agtype, count agtype);"
            )
            await cursor.execute(query)
            rows = await cursor.fetchall()
            parsed = [
                (
                    self._parse_agtype(relationship),
                    self._parse_agtype(neighbor_label),
                    self._parse_agtype(count),
                )
                for relationship, neighbor_label, count in rows
            ]
            entries.extend(
                (relationship, direction, neighbor_label, count)
                for relationship, neighbor_label, count in sorted(parsed)
            )

        return entries

    async def get_node_schema(
        self, graph_name: str, node_id: str
    ) -> list[tuple[str, str, str, int]]:
        """Summarize the shape of one node's neighborhood, aggregated by the database.

        The label-level counterpart is `get_label_schema()`; both are
        `_neighborhood_shape()` with a different anchor.

        Args:
            graph_name: The name of the graph to query.
            node_id: The `id` property value of the node to summarize.

        Returns:
            A list of `(relationship_label, direction, neighbor_label, count)`
            tuples, outgoing entries first then incoming, sorted within each
            direction. `count` is this one node's degree per combination.
        """
        return await self._neighborhood_shape(
            graph_name, self._age_properties_literal({"id": node_id})
        )

    async def get_label_schema(
        self, graph_name: str, label: str
    ) -> list[tuple[str, str, str, int]]:
        """Summarize the shape of a whole label's neighborhood, aggregated by the database.

        `get_node_schema()` anchored on a label instead of a node id: the same
        `(relationship_label, direction, neighbor_label, count)` tuples, but
        matched against *every* node carrying `label`. `count` is therefore a
        graph-wide total across all those nodes, not one node's degree — a
        `Driver` label with 20 drivers each in one `RACED_FOR` relationship
        reports `count: 20`, not `1`.

        This is the only way to enumerate every neighbour label a label
        participates in: `GraphSchemaRegistry` stores a single
        `source_label`/`target_label` pair per relationship label, so it cannot
        represent a relationship used against several neighbour labels, and it
        carries no counts at all.

        Args:
            graph_name: The name of the graph to query.
            label: The node label to summarize. Must be a plain identifier —
                it is inlined into the Cypher pattern as `:{label}`.

        Returns:
            A list of `(relationship_label, direction, neighbor_label, count)`
            tuples, outgoing entries first then incoming, sorted within each
            direction. Empty if no node carries `label` or none has relationships.

        Raises:
            ValueError: If `label` is empty or not a valid graph label.
        """
        return await self._neighborhood_shape(
            graph_name, f":{self._validate_label(label)}"
        )

    async def search_relationships(
        self,
        graph_name: str,
        label: str,
        source_label: str | None = None,
        target_label: str | None = None,
        source_id: str | None = None,
        target_id: str | None = None,
        properties: dict[str, Any] | None = None,
    ) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
        """Search relationships by type, optional endpoint constraints, and property filters.

        Unlike `get_node_neighbours()`, which traverses from one known node in
        both directions, this searches the whole graph by relationship type, so
        `source_id`/`target_id` are optional constraints rather than the anchor
        of the match. Matches the directed pattern relationships are created
        with (`(a)-[r:label]->(b)`, the same orientation `create_relationship()`
        writes), so `source_label`/`source_id` constrain the relationship's
        actual source and `target_label`/`target_id` its actual target — never
        either endpoint interchangeably.

        Args:
            graph_name: The name of the graph to query.
            label: The relationship type to match.
            source_label: Optional label to restrict the source node to.
            target_label: Optional label to restrict the target node to.
            source_id: Optional `id` property value to restrict the source node to.
            target_id: Optional `id` property value to restrict the target node to.
            properties: Optional relationship property filters (exact match on
                each key).

        Returns:
            A list of `(source, relationship, target)` tuples, each a plain
            dict parsed from the vertex/edge `agtype` payload.
        """
        self._validate_label(label)
        if source_label:
            self._validate_label(source_label)
        if target_label:
            self._validate_label(target_label)
        source_label_filter = f":{source_label}" if source_label else ""
        target_label_filter = f":{target_label}" if target_label else ""
        source_id_filter = (
            self._age_properties_literal({"id": source_id}) if source_id else ""
        )
        target_id_filter = (
            self._age_properties_literal({"id": target_id}) if target_id else ""
        )
        properties_filter = self._age_properties_literal(properties or {})

        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MATCH (a{source_label_filter}{source_id_filter})-[r:{label}{properties_filter}]->(b{target_label_filter}{target_id_filter}) RETURN a, r, b')} "
            "AS (a agtype, r agtype, b agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        rows = await cursor.fetchall()

        return [
            (
                self._parse_agtype(a_raw),
                self._parse_agtype(r_raw),
                self._parse_agtype(b_raw),
            )
            for a_raw, r_raw, b_raw in rows
        ]

    async def create_relationship(
        self,
        graph_name: str,
        source_node_id: str,
        target_node_id: str,
        label: str,
        properties: dict[str, Any] | None = None,
    ) -> str:
        """Create a relationship between two nodes.

        Args:
            graph_name: The name of the graph.
            source_node_id: The unique identifier of the source node.
            target_node_id: The unique identifier of the target node.
            label: The label (type) of the relationship.
            properties: Optional dictionary of relationship properties.

        Returns:
            The SQL query string that was executed.
        """
        self._validate_label(label)
        properties_literal = self._age_properties_literal(
            self._without_claims(properties or {})
        )
        source_id_literal = self._age_properties_literal({"id": source_node_id})
        target_id_literal = self._age_properties_literal({"id": target_node_id})
        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MATCH (a{source_id_literal}), (b{target_id_literal}) CREATE (a)-[:{label}{properties_literal}]->(b) RETURN a, b')} "
            "AS (a agtype, b agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def merge_relationship(
        self,
        graph_name: str,
        source_node_id: str,
        target_node_id: str,
        label: str,
        properties: dict[str, Any] | None = None,
        *,
        knowledge_base_id: str | None = None,
    ) -> str:
        """Idempotently create-or-update a relationship between two nodes.

        `create_relationship()` always issues a bare `CREATE`, so a retry
        duplicates the edge. `MERGE` makes it repeatable. Apache Age is a
        multigraph, so the merge key is the relationship's own
        `relationship_id` property when one is supplied (letting two legitimate
        parallel edges of the same type between the same pair survive); without
        one it falls back to matching on the type alone, which collapses
        parallel edges to a single edge.

        With `knowledge_base_id`, the id is added (once) to the relationship's
        `knowledge_base_ids` list, as in `merge_node()`.

        Args:
            graph_name: The name of the graph.
            source_node_id: The `id` property of the source node.
            target_node_id: The `id` property of the target node.
            label: The label (type) of the relationship. Must be a valid identifier.
            properties: Optional dictionary of relationship properties. When it
                contains `relationship_id`, that is used as the merge key. A
                `knowledge_base_ids` entry is ignored.
            knowledge_base_id: Knowledge base contributing this relationship, if any.

        Returns:
            The SQL query string that was executed.

        Raises:
            ValueError: If `label` is not a valid identifier.
        """
        self._validate_label(label)
        properties = self._without_claims(properties or {})
        identity: dict[str, Any] = {}
        if properties.get("relationship_id"):
            identity["relationship_id"] = properties["relationship_id"]
        identity_literal = self._age_properties_literal(identity)
        props_literal = self._age_properties_literal(properties)
        # `_age_properties_literal({})` is "", and a bare `SET r +=` is a syntax error.
        set_properties = f"SET r += {props_literal} " if props_literal else ""
        claim = (
            f"{self._claim_clause('r', knowledge_base_id)} " if knowledge_base_id else ""
        )
        source_id_literal = self._age_properties_literal({"id": source_node_id})
        target_id_literal = self._age_properties_literal({"id": target_node_id})
        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MATCH (a{source_id_literal}), (b{target_id_literal}) MERGE (a)-[r:{label}{identity_literal}]->(b) {set_properties}{claim}RETURN r')} "
            "AS (r agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def update_relationship(
        self,
        graph_name: str,
        source_node_id: str,
        target_node_id: str,
        label: str,
        properties: dict[str, Any],
    ) -> str:
        """Update properties on an existing relationship.

        Merges the provided properties with existing relationship properties.

        Args:
            graph_name: The name of the graph.
            source_node_id: The unique identifier of the source node.
            target_node_id: The unique identifier of the target node.
            label: The label (type) of the relationship.
            properties: A dictionary of properties to merge into the relationship.

        Returns:
            The SQL query string that was executed.
        """
        self._validate_label(label)
        self._validate_label(label)
        properties = self._without_claims(properties)
        props = self._age_properties_literal(properties)
        source_id_literal = self._age_properties_literal({"id": source_node_id})
        target_id_literal = self._age_properties_literal({"id": target_node_id})
        match_clause = (
            f"MATCH (a{source_id_literal})-[r:{label}]->(b{target_id_literal})"
        )
        body = (
            f"{match_clause} SET r += {props} RETURN r"
            if props
            else f"{match_clause} RETURN r"
        )
        query = f"SELECT * FROM {self._cypher_source(graph_name, body)} AS (v agtype);"
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def delete_relationship(
        self, graph_name: str, source_node_id: str, target_node_id: str, label: str
    ) -> str:
        """Delete a relationship between two nodes.

        Args:
            graph_name: The name of the graph.
            source_node_id: The unique identifier of the source node.
            target_node_id: The unique identifier of the target node.
            label: The label (type) of the relationship to delete.

        Returns:
            The SQL query string that was executed.
        """
        self._validate_label(label)
        source_id_literal = self._age_properties_literal({"id": source_node_id})
        target_id_literal = self._age_properties_literal({"id": target_node_id})
        query = (
            f"SELECT * FROM {self._cypher_source(graph_name, f'MATCH (a{source_id_literal})-[r:{label}]->(b{target_id_literal}) DELETE r RETURN count(r)')} "
            "AS (count agtype);"
        )
        cursor = self.pg_connection.cursor()
        await cursor.execute(query)
        return query

    async def commit(self) -> None:
        """Commit the current transaction to the database.

        Only commits if the connection supports the commit method.
        """
        if hasattr(self.pg_connection, "commit"):
            await self.pg_connection.commit()

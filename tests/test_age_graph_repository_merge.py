"""Tests for AgeGraphRepository's idempotent MERGE write path (ADR-0005)."""

import pytest

from common.repositories.age_graph_repository import AgeGraphRepository


class _RecordingCursor:
    def __init__(self):
        self.queries = []

    async def execute(self, query):
        self.queries.append(query)


class _RecordingConnection:
    def __init__(self):
        self.cursor_obj = _RecordingCursor()

    def cursor(self):
        return self.cursor_obj


async def test_merge_node_emits_merge_on_id_and_set():
    connection = _RecordingConnection()
    repository = AgeGraphRepository(connection)

    query = await repository.merge_node(
        "demo_graph", "Driver", {"id": "driver-1", "name": "Max Verstappen"}
    )

    assert "MERGE (n:Driver {id: 'driver-1'})" in query
    assert "SET n +=" in query
    assert "{id: 'driver-1', name: 'Max Verstappen'}" in query
    assert "CREATE" not in query


async def test_merge_node_requires_an_id_property():
    repository = AgeGraphRepository(_RecordingConnection())

    with pytest.raises(ValueError):
        await repository.merge_node("demo_graph", "Driver", {"name": "no id"})


async def test_merge_node_rejects_unsafe_labels():
    repository = AgeGraphRepository(_RecordingConnection())

    with pytest.raises(ValueError):
        await repository.merge_node(
            "demo_graph", "Driver) DETACH DELETE (a", {"id": "x"}
        )


async def test_merge_relationship_uses_relationship_id_as_identity():
    connection = _RecordingConnection()
    repository = AgeGraphRepository(connection)

    query = await repository.merge_relationship(
        "demo_graph",
        "driver-1",
        "team-1",
        "DRIVES_FOR",
        {"relationship_id": "rel-1", "season": 2024},
    )

    assert "MERGE (a)-[r:DRIVES_FOR {relationship_id: 'rel-1'}]->(b)" in query
    assert "SET r +=" in query
    assert "{relationship_id: 'rel-1', season: 2024}" in query
    assert "CREATE" not in query


async def test_merge_relationship_without_id_collapses_on_type():
    connection = _RecordingConnection()
    repository = AgeGraphRepository(connection)

    query = await repository.merge_relationship(
        "demo_graph", "a", "b", "KNOWS", {"since": 2020}
    )

    assert "MERGE (a)-[r:KNOWS]->(b)" in query


async def test_merge_relationship_rejects_unsafe_labels():
    repository = AgeGraphRepository(_RecordingConnection())

    with pytest.raises(ValueError):
        await repository.merge_relationship("demo_graph", "a", "b", "", {})


async def test_update_node_uses_compound_set_operator():
    connection = _RecordingConnection()
    repository = AgeGraphRepository(connection)

    query = await repository.update_node(
        "demo_graph", "driver-1", {"name": "Max Verstappen"}
    )

    assert "SET n +=" in query
    assert "SET n = n +" not in query
    assert "{name: 'Max Verstappen'}" in query


async def test_update_relationship_uses_compound_set_operator():
    connection = _RecordingConnection()
    repository = AgeGraphRepository(connection)

    query = await repository.update_relationship(
        "demo_graph", "driver-1", "team-1", "DRIVES_FOR", {"season": 2024}
    )

    assert "SET r +=" in query
    assert "SET r = r +" not in query
    assert "{season: 2024}" in query


async def test_merge_node_claims_the_node_for_its_knowledge_base_once():
    repository = AgeGraphRepository(_RecordingConnection())

    query = await repository.merge_node(
        "demo_graph",
        "Driver",
        {"id": "driver-1", "knowledge_base_ids": ["forged"]},
        knowledge_base_id="kb-1",
    )

    # The append is guarded so a replayed merge does not duplicate the id.
    assert (
        "SET n.knowledge_base_ids = CASE WHEN 'kb-1' IN coalesce(n.knowledge_base_ids, []) "
        "THEN n.knowledge_base_ids ELSE coalesce(n.knowledge_base_ids, []) + ['kb-1'] END"
    ) in query
    # The contributor list belongs to the repository; a caller's value is ignored.
    assert "forged" not in query


async def test_merge_node_without_a_knowledge_base_leaves_no_claim():
    repository = AgeGraphRepository(_RecordingConnection())

    query = await repository.merge_node("demo_graph", "Driver", {"id": "driver-1"})

    assert "knowledge_base_ids" not in query


async def test_merge_relationship_claims_the_edge_and_tolerates_no_properties():
    repository = AgeGraphRepository(_RecordingConnection())

    query = await repository.merge_relationship(
        "demo_graph", "a", "b", "KNOWS", {}, knowledge_base_id="kb-1"
    )

    # An empty `SET r +=` is a Cypher syntax error, so it is omitted.
    assert "SET r +=" not in query
    assert "MERGE (a)-[r:KNOWS]->(b) SET r.knowledge_base_ids = CASE" in query


async def test_release_knowledge_base_deletes_sole_owned_then_releases_via_the_index():
    connection = _RecordingConnection()
    repository = AgeGraphRepository(connection)

    queries = await repository.release_knowledge_base("demo_graph", "kb-1")

    assert queries == connection.cursor_obj.queries
    delete_edges, release_edges, delete_nodes, release_nodes = queries
    claimed = "{knowledge_base_ids: ['kb-1']}"
    assert (
        f"MATCH ()-[r {claimed}]->() WHERE size(r.knowledge_base_ids) = 1 DELETE r"
    ) in delete_edges
    assert (
        f"MATCH ()-[r {claimed}]->() "
        "SET r.knowledge_base_ids = [x IN r.knowledge_base_ids WHERE x <> 'kb-1']"
    ) in release_edges
    assert (
        f"MATCH (n {claimed}) WHERE size(n.knowledge_base_ids) = 1 DETACH DELETE n"
    ) in delete_nodes
    assert (
        f"MATCH (n {claimed}) "
        "SET n.knowledge_base_ids = [x IN n.knowledge_base_ids WHERE x <> 'kb-1']"
    ) in release_nodes
    # Only the inline property map uses the GIN index (`WHERE ... IN` scans the
    # graph), and Apache Age 1.8 silently skips a SET ... WITH ... DELETE chain.
    assert not any("WHERE 'kb-1' IN" in q or " WITH " in q for q in queries)


async def test_release_knowledge_base_requires_an_id():
    repository = AgeGraphRepository(_RecordingConnection())

    with pytest.raises(ValueError):
        await repository.release_knowledge_base("demo_graph", "")


async def test_graph_name_is_sql_escaped_not_cypher_escaped():
    class _Cursor:
        async def execute(self, query):
            self.query = query
        async def fetchone(self):
            return None
    class _Conn:
        cursor_obj = _Cursor()
        def cursor(self):
            return self.cursor_obj

    connection = _Conn()
    repository = AgeGraphRepository(connection)
    await repository.graph_exists("x' OR true --")

    assert "WHERE name = 'x'' OR true --';" in connection.cursor_obj.query
    assert "x\\'" not in connection.cursor_obj.query


async def test_cypher_body_with_dollar_quotes_uses_a_non_colliding_tag():
    connection = _RecordingConnection()
    repository = AgeGraphRepository(connection)
    query = await repository.merge_node(
        "demo_graph", "Driver", {"id": "d1", "note": "costs $$5"}
    )
    assert "SELECT * FROM cypher('demo_graph', $age$" in query
    assert "RETURN n$age$)" in query
    assert "costs $$5" in query


async def test_parse_agtype_strips_numeric_and_edge_annotations():
    raw = (
        '{"id": 1, "start_id": 2, "end_id": 3, "label": "X", '
        '"properties": {"price": 1.5::numeric, "s": "a::vertex"}}::edge'
    )
    parsed = AgeGraphRepository._parse_agtype(raw)
    assert parsed["properties"] == {"price": 1.5, "s": "a::vertex"}
    assert AgeGraphRepository._parse_agtype("2.5::numeric") == 2.5


async def test_nested_map_values_render_as_cypher_maps():
    literal = AgeGraphRepository._age_literal({"k": [1, {"nested": "v"}]})
    assert literal == "{k: [1, {nested: 'v'}]}"


async def test_update_methods_ignore_claims_and_empty_updates_are_valid_cypher():
    connection = _RecordingConnection()
    repository = AgeGraphRepository(connection)
    empty_node = await repository.update_node("demo_graph", "d1", {})
    empty_rel = await repository.update_relationship("demo_graph", "a", "b", "KNOWS", {})
    assert "SET n +=" not in empty_node
    assert "SET r +=" not in empty_rel

    claimed = await repository.update_node(
        "demo_graph", "d1", {"knowledge_base_ids": ["forged"], "name": "Max"}
    )
    assert "forged" not in claimed
    assert "SET n +=  {name: 'Max'}" in claimed

from langchain.tools import ToolRuntime, tool

from agent_runtime.context import AgentContext
from agent_runtime.models import NodeInstanceRef, NodeRef
from agent_runtime.serializers import AgentSerializer
from common.models.graph_schema_registry import GraphSchemaRegistry
from common.models.node_embedding import NodeEmbedding
from common.schemas.graph_schema_registry import SchemaType


def _require_non_blank(value: str | None, field: str) -> str | None:
    """Reject a present-but-blank optional string, trimming valid values."""
    if value is None:
        return None
    if not value.strip():
        raise ValueError(f"{field} must not be blank")
    return value.strip()


def _require_label(value: str, field: str) -> str:
    """Require a non-blank graph label that is safe to inline as a Cypher label."""
    if not value.strip():
        raise ValueError(f"{field} must not be blank")
    if not value.isidentifier():
        raise ValueError(f"{field} must be a valid graph label")
    return value


def _require_property_filters(properties: dict | None) -> dict | None:
    """Reject property-filter keys that cannot safely be rendered in Cypher."""
    if properties is None:
        return None
    for key in properties:
        if not isinstance(key, str) or not key or any(
            ord(char) < 0x20 or ord(char) == 0x7F for char in key
        ):
            raise ValueError("property filter names must be printable non-empty strings")
    return properties


@tool(
    description=(
        "Vector-search the graph schema to discover node and relationship types. "
        "Use this first when you need to understand which labels, properties, "
        "aliases, or relationship types are available."
    )
)
async def search_schema_registry(query: str, runtime: ToolRuntime[AgentContext]):
    """Vector-search GraphSchemaRegistry, scoped to the run's attached knowledge bases."""
    if not query.strip():
        raise ValueError("query must not be empty")

    context = runtime.context
    records = await GraphSchemaRegistry.vector_search(
        context.session,
        query,
        context.graph_name,
        context.organization_id,
        context.model,
        knowledge_base_ids=context.attached_kb_ids,
    )
    return [
        AgentSerializer.schema_registry_record_to_dict(record) for record in records
    ]


@tool(
    description=(
        "Search knowledge graph entities (nodes) by similarity to a text "
        "query. Optionally restrict results to one or more node labels. "
        "Returns each matching node's id, label, and properties."
    )
)
async def search_entities(
    query: str, runtime: ToolRuntime[AgentContext], labels: list[str] | None = None
):
    """Vector-search NodeEmbedding for context.graph_name; not scoped to attached_kb_ids."""
    if not query.strip():
        raise ValueError("query must not be empty")
    if labels is not None:
        for label in labels:
            _require_label(label, "labels")

    context = runtime.context
    records = await NodeEmbedding.vector_search(
        context.session,
        query,
        context.graph_name,
        context.organization_id,
        context.model,
        labels=labels,
    )
    return [AgentSerializer.node_embedding_record_to_dict(record) for record in records]


@tool(
    description=(
        "Inspect the graph structure around a node label or specific node. "
        "Use this to plan a traversal and see available relationship types, "
        "directions, neighbour labels, properties, and counts. This does not "
        "return property values."
    )
)
async def get_node_schema(node: NodeRef, runtime: ToolRuntime[AgentContext]):
    """Get the graph structure for a node label or specific node. Use label mode (`node.label`) to plan a traversal before finding a node. Use node mode (`node.id`) to inspect the relationships of a specific node. Returns relationship types, directions, neighbour labels, properties, and counts, but no property values."""
    if node.id is not None and not node.id.strip():
        raise ValueError(
            "node.id must not be blank - omit it entirely for the label schema"
        )
    if not node.label.strip():
        raise ValueError("node.label is required to look up a schema")
    label = _require_label(node.label, "node.label")

    context = runtime.context
    entries = (
        await context.repository.get_node_schema(context.graph_name, node.id)
        if node.id
        else await context.repository.get_label_schema(context.graph_name, label)
    )

    relationship_labels = {
        relationship_label for relationship_label, _, _, _ in entries
    }
    neighbor_labels = {neighbor_label for _, _, neighbor_label, _ in entries}

    node_properties, relationship_properties, neighbor_properties = (
        await GraphSchemaRegistry.get_properties_by_name(
            context.session,
            context.graph_name,
            context.organization_id,
            [label],
            type=SchemaType.NODE,
        ),
        await GraphSchemaRegistry.get_properties_by_name(
            context.session,
            context.graph_name,
            context.organization_id,
            relationship_labels,
            type=SchemaType.RELATIONSHIP,
        ),
        await GraphSchemaRegistry.get_properties_by_name(
            context.session,
            context.graph_name,
            context.organization_id,
            neighbor_labels,
            type=SchemaType.NODE,
        ),
    )

    return AgentSerializer.node_schema_to_dict(
        node.id,
        label,
        entries,
        node_properties=node_properties.get(label, []),
        relationship_properties=relationship_properties,
        neighbor_properties=neighbor_properties,
    )


@tool(
    description=(
        "Get relationships and neighbouring nodes for a specific node. "
        "Use this to traverse the graph after finding an entity. "
        "Optionally filter by one or more relationship labels."
    )
)
async def get_node_neighbours(
    node: NodeInstanceRef,
    runtime: ToolRuntime[AgentContext],
    relationships: list[str] | None = None,
):
    """Delegates to AgeGraphRepository.get_node_neighbours and reshapes the (source, relationship, target) triplets via AgentSerializer.node_neighbours_to_dict. Requires node.id."""
    if node.id is None or not node.id.strip():
        raise ValueError("node.id is required to look up its relationships")
    _require_label(node.label, "node.label")
    if relationships is not None:
        for relationship in relationships:
            _require_label(relationship, "relationships")

    context = runtime.context
    triplets = await context.repository.get_node_neighbours(
        context.graph_name, node.id, relationships
    )
    return AgentSerializer.node_neighbours_to_dict(
        node.id, node.label, node.properties, triplets
    )


@tool(
    description=(
        "Search graph relationships by relationship type and optional property filters. "
        "Use this to find specific connections between nodes when you know the "
        "relationship type. You can filter by source/target labels, node IDs, "
        "or relationship properties."
    )
)
async def get_relationship(
    relationship: str,
    runtime: ToolRuntime[AgentContext],
    source_label: str | None = None,
    target_label: str | None = None,
    source_id: str | None = None,
    target_id: str | None = None,
    properties: dict | None = None,
):
    """Delegates to AgeGraphRepository.search_relationships and reshapes the (source, relationship, target) triplets via AgentSerializer.relationship_matches_to_dict. Requires a non-empty relationship label."""
    if not relationship.strip():
        raise ValueError("relationship must not be empty")
    relationship = _require_label(relationship, "relationship")
    source_label = _require_non_blank(source_label, "source_label")
    target_label = _require_non_blank(target_label, "target_label")
    source_id = _require_non_blank(source_id, "source_id")
    target_id = _require_non_blank(target_id, "target_id")
    if source_label is not None:
        _require_label(source_label, "source_label")
    if target_label is not None:
        _require_label(target_label, "target_label")
    properties = _require_property_filters(properties)

    context = runtime.context
    triplets = await context.repository.search_relationships(
        context.graph_name,
        relationship,
        source_label=source_label,
        target_label=target_label,
        source_id=source_id,
        target_id=target_id,
        properties=properties,
    )
    return AgentSerializer.relationship_matches_to_dict(triplets)


GRAPH_TOOLS = [
    search_schema_registry,
    search_entities,
    get_node_schema,
    get_node_neighbours,
    get_relationship,
]
"""The knowledge-graph tools handed to the agent, ordered as the system prompt
teaches them (schema discovery -> entity lookup -> neighborhood overview ->
neighbours -> relationship search). Defined here, in the module that owns the
tools, rather than in `agent_runtime/__init__.py`: the package root is the
service entrypoint (`main()`), so importing it to reach a tool list would drag
the entrypoint and its startup dependencies into every consumer of the tools.
"""

__all__ = [
    "search_schema_registry",
    "search_entities",
    "get_node_schema",
    "get_node_neighbours",
    "get_relationship",
    "GRAPH_TOOLS",
]

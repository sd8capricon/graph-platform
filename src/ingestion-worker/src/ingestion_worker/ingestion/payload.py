"""Worker-owned parsing for pre-extracted upload JSON.

TODO(ADR-0005 Phase 2): REMOVE this module. It exists only for the temporary
pre-extracted upload format (see ``dummy_data/f1_kb.json``) whose file already
contains the complete ``nodes``/``relationships`` payload plus an inline
``schema`` block. Real file ingestion will not include ``schema`` in the
upload -- ontology/entity extraction will produce it -- so when the real
extractors land, delete this module together with
``tests/test_payload.py`` and rewire ``stages.py`` (``construct_graph`` /
``embed_nodes``) to consume the extraction output instead of this envelope.
"""

# TODO(ADR-0005 Phase 2): REMOVE - temporary pre-extracted-format scaffolding
# (see module docstring).

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from common.schemas.graph_schema_registry import GraphSchemaRegistryDTO, SchemaType
from common.schemas.knowledge_base import KnowledgeBase
from common.schemas.node_embedding import NodeEmbeddingDTO


class TempLabelDef(BaseModel):
    """One ``schema.labels[]`` entry of the temporary upload block."""

    name: str
    properties: dict[str, Any] = Field(default_factory=dict)


class TempRelationshipDef(BaseModel):
    """One ``schema.relationships[]`` entry of the temporary upload block."""

    name: str
    properties: dict[str, Any] = Field(default_factory=dict)


class TempTriplet(BaseModel):
    """One ``schema.triplets[]`` entry linking source/relationship/target labels."""

    source: str
    relationship: str
    target: str


class TempSchemaBlock(BaseModel):
    """The temporary ``schema`` block: labels, relationships and triplets."""

    labels: list[TempLabelDef] = Field(default_factory=list)
    relationships: list[TempRelationshipDef] = Field(default_factory=list)
    triplets: list[TempTriplet] = Field(default_factory=list)


class FileNode(BaseModel):
    """Strict file-level node: ids are required, never auto-generated.

    ``common``'s ``KnowledgeNode`` generates a UUID when ``id`` is omitted,
    which would duplicate entities on retry. The upload contract provides
    deterministic ids (as in ``f1_kb.json``), so a missing id is a permanent
    input error, not something to repair here.
    """

    id: str
    label: str
    properties: dict[str, Any] = Field(default_factory=dict)


class FileRelationship(BaseModel):
    """Strict file-level relationship: endpoint ids and label are required."""

    source_id: str
    target_id: str
    label: str
    properties: dict[str, Any] = Field(default_factory=dict)


class UploadedKbFile(BaseModel):
    """One uploaded JSON file: KB payload plus the temporary ``schema`` block."""

    model_config = ConfigDict(populate_by_name=True)

    id: str | None = None
    name: str = ""
    schema_block: TempSchemaBlock | None = Field(default=None, alias="schema")
    nodes: list[FileNode] = Field(default_factory=list)
    relationships: list[FileRelationship] = Field(default_factory=list)


def _check_label_is_identifier(value: str, what: str) -> None:
    if not value.isidentifier():
        raise ValueError(f"{what} {value!r} is not a valid graph label identifier")


def parse_uploaded_file(
    data: bytes | str, *, allow_cross_file_references: bool = False
) -> UploadedKbFile:
    """Parse raw upload bytes into an :class:`UploadedKbFile`.

    Args:
        data: UTF-8 JSON bytes or text.
        allow_cross_file_references: Defer relationship-endpoint existence to
            job-level validation against the union of files (used by the worker
            for multi-file jobs). Direct single-file parsing validates endpoints
            within the file.

    Raises:
        ValueError: If the bytes are not UTF-8 JSON or fail validation.
            Callers classify this as non-retryable (no retryable markers).
    """
    if isinstance(data, bytes):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"uploaded file is not valid UTF-8: {exc}") from exc
    else:
        text = data
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"uploaded file is not valid JSON: {exc}") from exc
    try:
        envelope = UploadedKbFile.model_validate(raw)
    except Exception as exc:
        raise ValueError(f"uploaded file does not match the expected format: {exc}") from exc
    node_ids: set[str] = set()
    node_labels: dict[str, str] = {}
    for node in envelope.nodes:
        if not node.id or not node.id.strip():
            raise ValueError("uploaded file contains a node with a blank id")
        if node.id in node_ids:
            raise ValueError(
                f"uploaded file contains duplicate node id {node.id!r}"
            )
        if not node.label or not node.label.strip():
            raise ValueError("uploaded file contains a node with a blank label")
        _check_label_is_identifier(node.label, "node label")
        node_ids.add(node.id)
        node_labels[node.id] = node.label

    for rel in envelope.relationships:
        if not rel.label or not rel.label.strip():
            raise ValueError("uploaded file contains a relationship with a blank label")
        _check_label_is_identifier(rel.label, "relationship label")
        if (
            not rel.source_id
            or not rel.source_id.strip()
            or not rel.target_id
            or not rel.target_id.strip()
        ):
            raise ValueError("uploaded file contains a relationship with a blank endpoint id")
        if not allow_cross_file_references and (
            rel.source_id not in node_ids or rel.target_id not in node_ids
        ):
            raise ValueError(
                "uploaded file contains a relationship endpoint that does not refer to a node"
            )

    if envelope.schema_block is not None:
        schema = envelope.schema_block
        declared_labels: set[str] = set()
        for label in schema.labels:
            if not label.name or not label.name.strip():
                raise ValueError("uploaded file schema contains a label with a blank name")
            _check_label_is_identifier(label.name, "schema label")
            if label.name in declared_labels:
                raise ValueError(
                    f"uploaded file schema declares label {label.name!r} more than once"
                )
            declared_labels.add(label.name)

        declared_relationships: set[str] = set()
        for rel in schema.relationships:
            if not rel.name or not rel.name.strip():
                raise ValueError(
                    "uploaded file schema contains a relationship with a blank name"
                )
            _check_label_is_identifier(rel.name, "schema relationship label")
            if rel.name in declared_relationships:
                raise ValueError(
                    f"uploaded file schema declares relationship {rel.name!r} more than once"
                )
            declared_relationships.add(rel.name)

        triplets: set[tuple[str, str, str]] = set()
        for triplet in schema.triplets:
            if (
                not triplet.source
                or not triplet.source.strip()
                or not triplet.relationship
                or not triplet.relationship.strip()
                or not triplet.target
                or not triplet.target.strip()
            ):
                raise ValueError(
                    "uploaded file schema contains a triplet with a blank label"
                )
            if triplet.source not in declared_labels or triplet.target not in declared_labels:
                raise ValueError(
                    f"uploaded file schema triplet references an undeclared node label: "
                    f"{triplet.source!r} -> {triplet.target!r}"
                )
            if triplet.relationship not in declared_relationships:
                raise ValueError(
                    f"uploaded file schema triplet references an undeclared relationship: "
                    f"{triplet.relationship!r}"
                )
            triplets.add((triplet.source, triplet.relationship, triplet.target))

        for node in envelope.nodes:
            if node.label not in declared_labels:
                raise ValueError(
                    f"uploaded file instance label {node.label!r} is not declared in the upload schema"
                )
        for rel in envelope.relationships:
            if rel.label not in declared_relationships:
                raise ValueError(
                    f"uploaded file relationship label {rel.label!r} is not declared in the upload schema"
                )
            matching_triplets = {
                (source, relationship, target)
                for source, relationship, target in triplets
                if relationship == rel.label
            }
            if allow_cross_file_references and (
                rel.source_id not in node_labels or rel.target_id not in node_labels
            ):
                continue
            if matching_triplets and (
                node_labels[rel.source_id],
                rel.label,
                node_labels[rel.target_id],
            ) not in matching_triplets:
                raise ValueError(
                    f"uploaded file relationship {rel.label!r} endpoints disagree with the upload schema triplet"
                )
    return envelope


def validate_envelopes(envelopes: list[UploadedKbFile]) -> None:
    """Validate references across a job's parsed envelopes.

    Per-file parsing allows a relationship to reference a node supplied by
    another file; this checks the union of all node ids and label/triplet
    agreements once every file has been loaded.
    """
    node_labels: dict[str, str] = {}
    for envelope in envelopes:
        for node in envelope.nodes:
            existing = node_labels.get(node.id)
            if existing is not None and existing != node.label:
                raise ValueError(
                    f"node id {node.id!r} is declared with conflicting labels "
                    f"{existing!r} and {node.label!r}"
                )
            node_labels[node.id] = node.label

    for envelope in envelopes:
        for rel in envelope.relationships:
            if rel.source_id not in node_labels or rel.target_id not in node_labels:
                raise ValueError(
                    "uploaded file contains a relationship endpoint that does not refer to a node"
                )
            if envelope.schema_block is not None:
                matching_triplets = {
                    (triplet.source, triplet.relationship, triplet.target)
                    for triplet in envelope.schema_block.triplets
                    if triplet.relationship == rel.label
                }
                if matching_triplets and (
                    node_labels[rel.source_id],
                    rel.label,
                    node_labels[rel.target_id],
                ) not in matching_triplets:
                    raise ValueError(
                        f"uploaded file relationship {rel.label!r} endpoints disagree with the upload schema triplet"
                    )


def to_knowledge_base(
    envelope: UploadedKbFile, knowledge_base_id: str, name: str | None = None
) -> KnowledgeBase:
    """Convert the envelope's nodes/relationships into a shared ``KnowledgeBase``.

    The job row's ``knowledge_base_id`` is authoritative; the file's own ``id``
    (if present and different) is overridden by the caller. The temporary
    ``schema`` block is ignored here.
    """
    if not knowledge_base_id:
        raise ValueError("knowledge_base_id is required to build a knowledge base")
    kb_name = name or envelope.name or knowledge_base_id
    return KnowledgeBase.model_validate(
        {
            "id": knowledge_base_id,
            "name": kb_name,
            "nodes": [
                {"id": node.id, "label": node.label, "properties": dict(node.properties)}
                for node in envelope.nodes
            ],
            "relationships": [
                {
                    "source_id": rel.source_id,
                    "target_id": rel.target_id,
                    "label": rel.label,
                    "properties": dict(rel.properties),
                }
                for rel in envelope.relationships
            ],
        }
    )


def to_schema_registry_records(
    envelope: UploadedKbFile,
    graph_name: str,
    organization_id: str,
    knowledge_base_id: str,
) -> list[GraphSchemaRegistryDTO]:
    """Build registry DTOs from the temporary ``schema`` block (not by derivation).

    Property lists come from the block's ``properties`` keys; relationship
    source/target labels come from ``triplets`` (first matching triplet wins,
    mirroring the extraction fallback). A missing ``schema`` block yields no
    rows -- callers must not fall back to deriving from instances.
    """
    if not organization_id:
        raise ValueError("organization_id is required for schema registry records")
    if not graph_name:
        raise ValueError("graph_name is required for schema registry records")
    if not knowledge_base_id:
        raise ValueError("knowledge_base_id is required for schema registry records")
    if envelope.schema_block is None:
        return []

    triplet_by_rel: dict[str, TempTriplet] = {}
    for triplet in envelope.schema_block.triplets:
        triplet_by_rel.setdefault(triplet.relationship, triplet)

    records: list[GraphSchemaRegistryDTO] = []
    for label in envelope.schema_block.labels:
        records.append(
            GraphSchemaRegistryDTO(
                organization_id=organization_id,
                graph_name=graph_name,
                knowledge_base_ids=[knowledge_base_id],
                type=SchemaType.NODE,
                name=label.name,
                description="",
                aliases=[],
                properties=sorted(label.properties.keys()),
                source_label=None,
                target_label=None,
            )
        )
    for rel in envelope.schema_block.relationships:
        triplet = triplet_by_rel.get(rel.name)
        records.append(
            GraphSchemaRegistryDTO(
                organization_id=organization_id,
                graph_name=graph_name,
                knowledge_base_ids=[knowledge_base_id],
                type=SchemaType.RELATIONSHIP,
                name=rel.name,
                description="",
                aliases=[],
                properties=sorted(rel.properties.keys()),
                source_label=triplet.source if triplet else None,
                target_label=triplet.target if triplet else None,
            )
        )
    return records


def to_node_embedding_records(
    envelope: UploadedKbFile,
    graph_name: str,
    organization_id: str,
    knowledge_base_id: str,
) -> list[NodeEmbeddingDTO]:
    """Build one ``NodeEmbeddingDTO`` per node in the envelope."""
    if not organization_id:
        raise ValueError("organization_id is required for node embedding records")
    if not graph_name:
        raise ValueError("graph_name is required for node embedding records")
    if not knowledge_base_id:
        raise ValueError("knowledge_base_id is required for node embedding records")
    return [
        NodeEmbeddingDTO(
            organization_id=organization_id,
            graph_name=graph_name,
            knowledge_base_id=knowledge_base_id,
            node_id=node.id,
            label=node.label,
            properties=dict(node.properties),
        )
        for node in envelope.nodes
    ]


__all__ = [
    "UploadedKbFile",
    "TempSchemaBlock",
    "TempLabelDef",
    "TempRelationshipDef",
    "TempTriplet",
    "FileNode",
    "FileRelationship",
    "parse_uploaded_file",
    "to_knowledge_base",
    "to_schema_registry_records",
    "to_node_embedding_records",
    "validate_envelopes",
]

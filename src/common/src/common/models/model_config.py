"""Read-only mapping for the API-owned `model_config` table.

The .NET management API owns this table's DDL and is its only writer. Python
services map it here to resolve an `index_job.embedding_model_id` to the same
provider configuration stored by the API (including the plaintext API key the
API deliberately keeps for the Python runtime), instead of requiring a
duplicate entry with the same id in the YAML config.
"""

from sqlalchemy import JSON, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from common.models.base import ApiOwnedBase


class ModelConfig(ApiOwnedBase):
    """One organization-scoped model provider configuration."""

    __tablename__ = "model_config"

    id: Mapped[str] = mapped_column("Id", String(255), primary_key=True)
    organization_id: Mapped[str] = mapped_column(
        "OrganizationId", String(255), nullable=False, index=True
    )
    display_name: Mapped[str] = mapped_column(
        "DisplayName", String(255), nullable=False
    )
    name: Mapped[str] = mapped_column("Name", String(255), nullable=False)
    provider: Mapped[str] = mapped_column("Provider", String(255), nullable=False)
    connection_string: Mapped[str | None] = mapped_column(
        "ConnectionString", Text, nullable=True
    )
    auth_mode: Mapped[str] = mapped_column("AuthMode", String(32), nullable=False)
    type: Mapped[list[str]] = mapped_column("Type", JSON, nullable=False)
    api_key: Mapped[str | None] = mapped_column("ApiKey", Text, nullable=True)
    embedding_dimension: Mapped[int | None] = mapped_column(
        "EmbeddingDimension", Integer, nullable=True
    )
    reasoning_effort: Mapped[str | None] = mapped_column(
        "ReasoningEffort", String(255), nullable=True
    )


__all__ = ["ModelConfig"]

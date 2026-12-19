import pytest

from common.schemas.model import AuthMode, Model, ModelType


def _model(**overrides) -> Model:
    fields = {
        "id": "550e8400-e29b-41d4-a716-446655440001",
        "display_name": "Chat GPT-4o",
        "name": "gpt-4o",
        "provider": "openai",
        "auth_mode": AuthMode.API_KEY,
        "api_key": "test-key",
        "type": [ModelType.THINKING],
    }
    fields.update(overrides)
    return Model.model_validate(fields)


def test_reasoning_effort_is_optional_and_allowed_on_a_chat_model():
    model = _model(reasoning_effort="low")

    assert model.reasoning_effort == "low"


def test_reasoning_effort_defaults_to_none():
    model = _model()

    assert model.reasoning_effort is None


def test_reasoning_effort_raises_when_embedding_is_in_type():
    with pytest.raises(ValueError, match="reasoning_effort"):
        _model(
            type=[ModelType.EMBEDDING],
            embedding_dimension=1536,
            reasoning_effort="low",
        )


def test_id_is_required_and_not_auto_generated():
    # A stored id must stay stable across restarts (it is stamped as embedding
    # provenance and is what vector_search()/the partial index key off), so an
    # omitted id must fail loudly rather than be silently filled with a fresh
    # UUID each run.
    fields = {
        "display_name": "Chat GPT-4o",
        "name": "gpt-4o",
        "provider": "openai",
        "auth_mode": AuthMode.API_KEY,
        "api_key": "test-key",
        "type": [],
    }

    with pytest.raises(ValueError, match="id"):
        Model.model_validate(fields)


from common.config import AppSettings
from pydantic import ValidationError

def test_duplicate_model_ids_are_rejected():
    from common.config import AppSettings
    import tempfile, pathlib

    body = """
models:
  - id: "550e8400-e29b-41d4-a716-446655440001"
    display_name: A
    name: a
    provider: p
    auth_mode: api_key
    api_key: key
    type: [thinking]
  - id: "550e8400-e29b-41d4-a716-446655440001"
    display_name: B
    name: b
    provider: p
    auth_mode: api_key
    api_key: key
    type: [thinking]
"""
    with tempfile.TemporaryDirectory() as directory:
        path = pathlib.Path(directory, "config.yaml")
        path.write_text(body)
        with pytest.raises(ValidationError, match="duplicate model id"):
            AppSettings(path)


def test_app_settings_empty_and_non_mapping_yaml(tmp_path):
    from common.config import AppSettings

    empty = tmp_path / "empty.yaml"
    empty.write_text("# comment only\n")
    assert AppSettings(empty).models == []

    listing = tmp_path / "list.yaml"
    listing.write_text("- item\n")
    with pytest.raises(ValueError, match="mapping"):
        AppSettings(listing)


def test_database_url_encodes_reserved_characters(monkeypatch):
    from common.database.connection import database_url
    from sqlalchemy.engine import make_url

    monkeypatch.setenv("PGUSER", "user name")
    monkeypatch.setenv("PGPASSWORD", "p@ss/w:rd#?")
    monkeypatch.setenv("PGHOST", "::1")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("PGDATABASE", "db/name")

    parsed = make_url(database_url())

    assert parsed.username == "user name"
    assert parsed.password == "p@ss/w:rd#?"
    assert parsed.host == "::1"
    assert parsed.port == 5432
    assert parsed.database == "db/name"


def test_id_must_be_a_valid_uuid():
    # id is the embedding-provenance value and partial-index predicate, so it
    # must be well-formed, not any caller-chosen string.
    with pytest.raises(ValueError, match="UUID"):
        _model(id="chat-gpt-4o")


def test_id_accepts_a_valid_uuid():
    model = _model(id="550e8400-e29b-41d4-a716-446655440000")

    assert model.id == "550e8400-e29b-41d4-a716-446655440000"


def test_type_must_not_be_empty():
    with pytest.raises(ValueError, match="type must not be empty"):
        _model(type=[])


@pytest.mark.parametrize("other", [ModelType.VISION, ModelType.THINKING])
def test_embedding_cannot_be_combined_with_a_chat_capability(other):
    with pytest.raises(ValueError, match="embedding"):
        _model(type=[ModelType.EMBEDDING, other], embedding_dimension=1536)


def test_vision_and_thinking_can_be_combined():
    model = _model(type=[ModelType.VISION, ModelType.THINKING])

    assert model.type == [ModelType.VISION, ModelType.THINKING]


@pytest.mark.parametrize("field", ["display_name", "name", "provider"])
def test_required_text_fields_reject_blank_values(field):
    with pytest.raises(ValueError, match="must not be blank"):
        _model(**{field: "   "})


def test_blank_api_key_is_rejected():
    with pytest.raises(ValueError, match="api_key is required"):
        _model(api_key="  ")


def test_api_key_is_rejected_for_managed_identity():
    with pytest.raises(ValueError, match="api_key is invalid"):
        _model(auth_mode=AuthMode.MANAGED_IDENTITY, api_key="unused")


@pytest.mark.parametrize("dimension", [0, -3])
def test_embedding_dimension_must_be_positive(dimension):
    with pytest.raises(ValueError, match="greater than 0"):
        _model(type=[ModelType.EMBEDDING], embedding_dimension=dimension)


def test_embedding_dimension_is_rejected_on_a_chat_model():
    with pytest.raises(ValueError, match="embedding_dimension is invalid"):
        _model(type=[ModelType.THINKING], embedding_dimension=1536)


def test_api_key_env_does_not_override_an_explicit_null(monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "from-env")
    model = Model.model_validate(
        {
            "id": "550e8400-e29b-41d4-a716-446655440001",
            "display_name": "Chat",
            "name": "gpt-4o",
            "provider": "openai",
            "auth_mode": AuthMode.API_KEY,
            "api_key": None,
            "api_key_env": "MODEL_API_KEY",
            "type": [ModelType.THINKING],
        }
    )
    assert model.api_key is not None
    assert model.api_key.get_secret_value() == "from-env"

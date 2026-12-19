import json

from graphon.model_runtime.utils.encoders import jsonable_encoder
from services.entities.generation_task import TaskStateMetadata


def test_task_state_metadata_reasoning_round_trips() -> None:
    # The persistence path serializes the whole metadata to message_metadata via
    # model_dump -> jsonable_encoder -> json.dumps, then reads back with json.loads.
    metadata = TaskStateMetadata()
    metadata.reasoning["llm"] = "first"
    metadata.reasoning["llm2"] = "second"

    serialized = json.dumps(jsonable_encoder(metadata.model_dump()))
    restored = json.loads(serialized)

    assert restored["reasoning"] == {"llm": "first", "llm2": "second"}


def test_task_state_metadata_reasoning_defaults_empty() -> None:
    # Old rows / runs without reasoning serialize to an empty dict, never null.
    metadata = TaskStateMetadata()
    restored = json.loads(json.dumps(jsonable_encoder(metadata.model_dump())))
    assert restored["reasoning"] == {}

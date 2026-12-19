"""HTTP input and published v1 schema for Human Input migration."""

from typing import override

from pydantic import GetJsonSchemaHandler, RootModel, TypeAdapter, model_validator
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from domain.human_input.node import HumanInputNodeDataFull
from domain.human_input_v2.migration import LegacyNodeDataPreflight
from domain.human_input_v2.migration_preflight import parse_legacy_node_data


class LegacyHITLv1NodeData(RootModel[LegacyNodeDataPreflight]):
    """Refine historical wire aliases into the formal V1 model at HTTP ingress.

    Only delivery/default preflight is migration-specific. All authoring fields
    and constraints come from the same model that executes V1 workflows.
    """

    @model_validator(mode="before")
    @classmethod
    def parse_v1(cls, value: object) -> LegacyNodeDataPreflight:
        """Validate a v1 payload, retaining migration issues for the per-node response."""
        return parse_legacy_node_data(value)

    @classmethod
    @override
    def __get_pydantic_json_schema__(
        cls,
        _core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        return handler(TypeAdapter(HumanInputNodeDataFull).core_schema)

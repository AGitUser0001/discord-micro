# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._required_pick_api_interaction_data_resolvedchannels import RequiredPickAPIInteractionDataResolvedchannels


class APIMessageChannelSelectInteractionData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    custom_id: Annotated[str, Field(description='The `custom_id` of the component')]
    component_type: Annotated[
        Literal[8], Field(description='The type of the component')
    ]
    values: list[str]
    resolved: RequiredPickAPIInteractionDataResolvedchannels

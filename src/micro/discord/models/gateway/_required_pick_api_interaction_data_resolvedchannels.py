# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._recordstring_api_interaction_data_resolved_channel import RecordstringAPIInteractionDataResolvedChannel


class RequiredPickAPIInteractionDataResolvedchannels(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    channels: RecordstringAPIInteractionDataResolvedChannel

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._type21 import Type21


class GatewayThreadDeleteDispatchData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: Annotated[str, Field(description='The id of the channel')]
    guild_id: Annotated[str, Field(description='The id of the guild')]
    parent_id: Annotated[
        str, Field(description='The id of the parent channel of the thread')
    ]
    type: Annotated[Type21, Field(description='The type of the channel')]

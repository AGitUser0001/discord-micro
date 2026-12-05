# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class GatewayMessageReactionRemoveData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    channel_id: Annotated[str, Field(description='The id of the channel')]
    message_id: Annotated[str, Field(description='The id of the message')]
    guild_id: Annotated[str | None, Field(description='The id of the guild')] = None

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class GatewayVoiceChannelStatusUpdateDispatchData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: Annotated[str, Field(description='The channel id')]
    guild_id: Annotated[str, Field(description='The guild id')]
    status: Annotated[str | None, Field(description='The new voice channel status')]

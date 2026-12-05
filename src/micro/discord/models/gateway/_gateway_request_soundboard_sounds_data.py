# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class GatewayRequestSoundboardSoundsData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    guild_ids: Annotated[
        list[str],
        Field(description='The ids of the guilds to get soundboard sounds for'),
    ]

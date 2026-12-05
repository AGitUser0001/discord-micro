# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class GatewayVoiceStateUpdateData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    guild_id: Annotated[str, Field(description='ID of the guild')]
    channel_id: Annotated[
        str | None,
        Field(
            description='ID of the voice channel client wants to join (`null` if disconnecting)'
        ),
    ]
    self_mute: Annotated[bool, Field(description='Is the client muted')]
    self_deaf: Annotated[bool, Field(description='Is the client deafened')]

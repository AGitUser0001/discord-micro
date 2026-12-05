# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class GatewayRequestGuildMemberRateLimitMetadata(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    guild_id: Annotated[
        str, Field(description='Id of the guild members were requested for')
    ]
    nonce: Annotated[
        str | None,
        Field(
            description='Nonce used to identify the GatewayGuildMembersChunkDispatch response'
        ),
    ] = None

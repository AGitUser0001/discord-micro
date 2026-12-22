# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._flags68 import Flags68
from ._gateway_guild_members_chunk_presence import GatewayGuildMembersChunkPresence
from ._api_guild_member import APIGuildMember


class GatewayThreadMembersUpdateAddedMember(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: Annotated[
        str | None,
        Field(
            description='The id of the thread\n\n**This field is omitted on the member sent within each thread in the `GUILD_CREATE` event**'
        ),
    ] = None
    user_id: Annotated[
        str | None,
        Field(
            description='The id of the member\n\n**This field is omitted on the member sent within each thread in the `GUILD_CREATE` event**'
        ),
    ] = None
    join_timestamp: Annotated[
        str, Field(description='An ISO8601 timestamp for when the member last joined')
    ]
    flags: Annotated[Flags68, Field(description='Member flags combined as a bitfield')]
    member: Annotated[
        APIGuildMember,
        Field(description='The guild member object for the added thread member'),
    ]
    presence: Annotated[
        GatewayGuildMembersChunkPresence | None,
        Field(description='The presence object for the added thread member'),
    ]

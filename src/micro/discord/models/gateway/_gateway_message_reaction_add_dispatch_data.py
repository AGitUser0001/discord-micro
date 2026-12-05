# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._type17 import Type17
from ._api_emoji import APIEmoji
from ._api_guild_member import APIGuildMember


class GatewayMessageReactionAddDispatchData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    member: Annotated[
        APIGuildMember | None,
        Field(description='The member who reacted if this happened in a guild'),
    ] = None
    message_author_id: Annotated[
        str | None,
        Field(
            description='The id of the user that posted the message that was reacted to'
        ),
    ] = None
    burst_colors: Annotated[
        list[str] | None,
        Field(
            description='Colors used for super-reaction animation in "#rrggbb" format'
        ),
    ] = None
    user_id: Annotated[str, Field(description='The id of the user')]
    channel_id: Annotated[str, Field(description='The id of the channel')]
    message_id: Annotated[str, Field(description='The id of the message')]
    guild_id: Annotated[str | None, Field(description='The id of the guild')] = None
    emoji: Annotated[APIEmoji, Field(description='The emoji used to react')]
    burst: Annotated[bool, Field(description='True if this is a super-reaction')]
    type: Annotated[Type17, Field(description='The type of reaction')]

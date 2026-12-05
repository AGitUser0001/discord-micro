# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._guild_join_request_response import GuildJoinRequestResponse


class GuildJoinRequestsListResponse(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    total: int | None = None
    guild_join_requests: list[GuildJoinRequestResponse] | None = None

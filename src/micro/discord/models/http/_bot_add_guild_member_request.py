# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._snowflake_type import SnowflakeType


class BotAddGuildMemberRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    nick: Annotated[str | None, Field(max_length=32)] = None
    roles: Annotated[list[SnowflakeType] | None, Field(max_length=250)] = None
    mute: bool | None = None
    deaf: bool | None = None
    access_token: Annotated[str, Field(max_length=10240)]
    flags: int | None = None

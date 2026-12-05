# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType



class UpdateApplicationUserRoleConnectionRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    platform_name: Annotated[str | None, Field(max_length=50)] = None
    platform_username: Annotated[str | None, Field(max_length=100)] = None
    metadata: dict[str, Any] | None = None

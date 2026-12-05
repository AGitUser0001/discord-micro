# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._include_roles import IncludeRoles


class PruneGuildRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    days: Annotated[int | None, Field(ge=1, le=30)] = None
    compute_prune_count: bool | None = None
    include_roles: str | IncludeRoles | None = None

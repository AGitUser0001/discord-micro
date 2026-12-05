# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType



class MentionSpamTriggerMetadata(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    mention_total_limit: Annotated[int | None, Field(ge=0, le=50)] = None
    mention_raid_protection_enabled: bool | None = None

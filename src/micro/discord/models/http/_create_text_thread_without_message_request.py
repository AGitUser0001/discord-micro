# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._channel_types import ChannelTypes
from ._thread_auto_archive_duration import ThreadAutoArchiveDuration


class CreateTextThreadWithoutMessageRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    name: Annotated[str, Field(max_length=100, min_length=1)]
    auto_archive_duration: ThreadAutoArchiveDuration | None = None
    rate_limit_per_user: Annotated[int | None, Field(ge=0, le=21600)] = None
    type: ChannelTypes | None = None
    invitable: bool | None = None

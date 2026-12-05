# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._channel_types import ChannelTypes
from ._message_component_types import MessageComponentTypes
from ._channel_select_default_value import ChannelSelectDefaultValue


class ChannelSelectComponentForMessageRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    type: MessageComponentTypes
    id: Annotated[int | None, Field(ge=0)] = None
    custom_id: Annotated[str, Field(max_length=100, min_length=1)]
    placeholder: Annotated[str | None, Field(max_length=150)] = None
    min_values: Annotated[int | None, Field(ge=0, le=25)] = None
    max_values: Annotated[int | None, Field(ge=1, le=25)] = None
    disabled: bool | None = None
    required: bool | None = None
    default_values: Annotated[
        list[ChannelSelectDefaultValue] | None, Field(max_length=25)
    ] = None
    channel_types: list[ChannelTypes] | None = None

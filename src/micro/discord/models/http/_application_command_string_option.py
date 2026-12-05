# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._application_command_option_string_choice import ApplicationCommandOptionStringChoice
from ._application_command_option_type import ApplicationCommandOptionType


class ApplicationCommandStringOption(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    type: ApplicationCommandOptionType
    name: Annotated[str, Field(max_length=32, min_length=1)]
    name_localizations: dict[str, Any] | None = None
    description: Annotated[str, Field(max_length=100, min_length=1)]
    description_localizations: dict[str, Any] | None = None
    required: bool | None = None
    autocomplete: bool | None = None
    min_length: Annotated[int | None, Field(ge=0, le=6000)] = None
    max_length: Annotated[int | None, Field(ge=1, le=6000)] = None
    choices: Annotated[
        list[ApplicationCommandOptionStringChoice] | None, Field(max_length=25)
    ] = None

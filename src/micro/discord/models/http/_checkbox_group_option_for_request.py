# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType



class CheckboxGroupOptionForRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    label: Annotated[str, Field(max_length=100, min_length=1)]
    value: Annotated[str, Field(max_length=100, min_length=1)]
    description: Annotated[str | None, Field(max_length=100)] = None
    default: bool | None = None

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType



class ThumbnailComponentSizes(IntEnum):
    LARGE_RESPONSIVE = 0
    LARGE = 1
    MEDIUM_RESPONSIVE = 2
    MEDIUM = 3
    SMALL = 4

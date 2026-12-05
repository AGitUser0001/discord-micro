# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_nameplate_data import APINameplateData


class APICollectibles(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    nameplate: Annotated[
        APINameplateData | None, Field(description='Object mapping of APINameplateData')
    ] = None

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class APIAvatarDecorationData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    asset: Annotated[str, Field(description='The avatar decoration hash')]
    sku_id: Annotated[str, Field(description="The id of the avatar decoration's SKU")]

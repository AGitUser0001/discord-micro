# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class APIModalSubmitMentionableSelectComponent(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    type: Annotated[Literal[7], Field(description='The type of the component')]
    id: float
    custom_id: str
    values: list[str]

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class APIApplicationCommandInteractionDataNumberOptionApplicationCommand(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    name: str
    type: Literal[10]
    value: float
    focused: bool | None = None

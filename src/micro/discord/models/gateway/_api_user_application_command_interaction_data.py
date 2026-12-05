# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_user_interaction_data_resolved import APIUserInteractionDataResolved


class APIUserApplicationCommandInteractionData(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: str
    type: Annotated[
        Literal[2],
        Field(
            description='A UI-based command that shows up when you right click or tap on a user'
        ),
    ]
    name: str
    guild_id: str | None = None
    target_id: str
    resolved: APIUserInteractionDataResolved

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_modal_submit_text_input_component import APIModalSubmitTextInputComponent


class ModalSubmitActionRowComponent(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    type: Annotated[Literal[1], Field(description='The type of the component')]
    id: float
    components: list[APIModalSubmitTextInputComponent]

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_menu_action_item_component import APIMenuActionItemComponent


class APIOverflowMenuGroup(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    label: Annotated[str | None, Field(description='The label for the group')] = None
    components: Annotated[
        list[APIMenuActionItemComponent],
        Field(description='The menu action items in the group'),
    ]

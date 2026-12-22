# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_component_in_collapsible_item import APIComponentInCollapsibleItem


class APICollapsibleItem(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    label: Annotated[str, Field(description='The label for the item; 1-100 characters')]
    description: Annotated[
        str | None,
        Field(
            description='An optional description displayed below the label; max 100 characters'
        ),
    ] = None
    expanded: Annotated[
        bool | None,
        Field(
            description='Whether the item is expanded when the message is first displayed'
        ),
    ] = None
    components: Annotated[
        list[APIComponentInCollapsibleItem],
        Field(
            description='Child components of the type action row, text display, section, media gallery, separator, or file; 1-40 components'
        ),
    ]

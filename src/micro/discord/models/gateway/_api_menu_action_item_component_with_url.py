# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_message_component_emoji import APIMessageComponentEmoji


class APIMenuActionItemComponentWithURL(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    type: Annotated[Literal[26], Field(description='The type of the component')]
    id: Annotated[
        float | None,
        Field(
            description="32 bit integer used as an optional identifier for component\n\nThe id field is optional and is used to identify components in the response from an interaction that aren't interactive components. The id must be unique within the message and is generated sequentially if left empty. Generation of ids won't use another id that exists in the message if you have one defined for another component."
        ),
    ] = None
    disabled: Annotated[
        bool | None, Field(description='Whether the menu action item is disabled')
    ] = None
    label: Annotated[
        str, Field(description='The label to be displayed on the menu action item')
    ]
    description: Annotated[
        str | None,
        Field(description='An optional description displayed below the label'),
    ] = None
    emoji: Annotated[
        APIMessageComponentEmoji | None,
        Field(description='The emoji to display to the left of the text'),
    ] = None
    style: Annotated[Literal[3], Field(description='The style of the menu action item')]
    url: Annotated[
        str,
        Field(
            description='The URL to direct users to when clicked for Link menu action items; max 512 characters'
        ),
    ]

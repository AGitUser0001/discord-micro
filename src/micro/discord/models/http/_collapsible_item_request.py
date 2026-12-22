# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._separator_component_for_message_request import SeparatorComponentForMessageRequest
from ._text_display_component_for_message_request import TextDisplayComponentForMessageRequest
from ._file_component_for_message_request import FileComponentForMessageRequest
from ._media_gallery_component_for_message_request import MediaGalleryComponentForMessageRequest
from ._section_component_for_message_request import SectionComponentForMessageRequest
from ._action_row_component_for_message_request import ActionRowComponentForMessageRequest


class CollapsibleItemRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    label: Annotated[str, Field(max_length=100, min_length=1)]
    description: Annotated[str | None, Field(max_length=100, min_length=1)] = None
    expanded: bool | None = None
    components: Annotated[
        list[
            ActionRowComponentForMessageRequest
            | FileComponentForMessageRequest
            | MediaGalleryComponentForMessageRequest
            | SectionComponentForMessageRequest
            | SeparatorComponentForMessageRequest
            | TextDisplayComponentForMessageRequest
        ],
        Field(max_length=40, min_length=1),
    ]

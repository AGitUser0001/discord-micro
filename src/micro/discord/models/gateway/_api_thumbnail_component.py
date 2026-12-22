# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._size import Size
from ._api_unfurled_media_item import APIUnfurledMediaItem


class APIThumbnailComponent(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    type: Annotated[Literal[11], Field(description='The type of the component')]
    id: Annotated[
        float | None,
        Field(
            description="32 bit integer used as an optional identifier for component\n\nThe id field is optional and is used to identify components in the response from an interaction that aren't interactive components. The id must be unique within the message and is generated sequentially if left empty. Generation of ids won't use another id that exists in the message if you have one defined for another component."
        ),
    ] = None
    media: Annotated[APIUnfurledMediaItem, Field(description='A url or attachment')]
    description: Annotated[
        str | None, Field(description='Alt text for the media, max 1024 characters')
    ] = None
    spoiler: Annotated[
        bool | None,
        Field(description='Whether the thumbnail should be a spoiler (or blurred out)'),
    ] = None
    size: Annotated[Size | None, Field(description='The size of the thumbnail')] = None

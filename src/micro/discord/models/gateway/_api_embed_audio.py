# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class APIEmbedAudio(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    url: Annotated[str | None, Field(description='Source url of audio')] = None
    proxy_url: Annotated[
        str | None, Field(description='A proxied url of the audio')
    ] = None
    content_type: Annotated[str | None, Field(description="The audio's media type")] = (
        None
    )
    description: Annotated[
        str | None, Field(description='Description of the audio')
    ] = None

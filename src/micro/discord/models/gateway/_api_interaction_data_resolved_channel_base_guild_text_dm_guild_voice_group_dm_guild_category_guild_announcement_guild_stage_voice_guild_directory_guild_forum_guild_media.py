# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._type15 import Type15


class APIInteractionDataResolvedChannelBaseGuildTextDMGuildVoiceGroupDMGuildCategoryGuildAnnouncementGuildStageVoiceGuildDirectoryGuildForumGuildMedia(
    BaseModel
):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: Annotated[str, Field(description='The id of the channel')]
    name: Annotated[
        str | None, Field(description='The name of the channel (1-100 characters)')
    ]
    type: Type15
    permissions: str
    app_permissions: str | None = None

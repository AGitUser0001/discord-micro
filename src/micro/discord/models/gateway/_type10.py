# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel



class Type10(StrEnum):
    article = 'article'
    audio = 'audio'
    auto_moderation_message = 'auto_moderation_message'
    components = 'components'
    gifv = 'gifv'
    image = 'image'
    link = 'link'
    poll_result = 'poll_result'
    rich = 'rich'
    video = 'video'

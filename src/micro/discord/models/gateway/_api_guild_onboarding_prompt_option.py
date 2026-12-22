# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_partial_emoji import APIPartialEmoji


class APIGuildOnboardingPromptOption(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: Annotated[str, Field(description='Id of the prompt option')]
    channel_ids: Annotated[
        list[str],
        Field(
            description='Ids for channels a member is added to when the option is selected'
        ),
    ]
    role_ids: Annotated[
        list[str],
        Field(
            description='Ids for roles assigned to a member when the option is selected'
        ),
    ]
    emoji: Annotated[APIPartialEmoji, Field(description='Emoji of the option')]
    title: Annotated[str, Field(description='Title of the option')]
    description: Annotated[str | None, Field(description='Description of the option')]

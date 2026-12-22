# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._type4 import Type4
from ._api_guild_onboarding_prompt_option import APIGuildOnboardingPromptOption


class APIGuildOnboardingPrompt(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: Annotated[str, Field(description='Id of the prompt')]
    options: Annotated[
        list[APIGuildOnboardingPromptOption],
        Field(description='Options available within the prompt'),
    ]
    title: Annotated[str, Field(description='Title of the prompt')]
    single_select: Annotated[
        bool,
        Field(
            description='Indicates whether users are limited to selecting one option for the prompt'
        ),
    ]
    required: Annotated[
        bool,
        Field(
            description='Indicates whether the prompt is required before a user completes the onboarding flow'
        ),
    ]
    in_onboarding: Annotated[
        bool,
        Field(
            description='Indicates whether the prompt is present in the onboarding flow.\nIf `false`, the prompt will only appear in the Channels & Roles tab'
        ),
    ]
    type: Annotated[Type4, Field(description='Type of prompt')]

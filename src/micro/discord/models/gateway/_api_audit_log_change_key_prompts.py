# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_guild_onboarding_prompt import APIGuildOnboardingPrompt


class APIAuditLogChangeKeyPrompts(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    key: Literal['prompts']
    new_value: Annotated[
        list[APIGuildOnboardingPrompt] | None,
        Field(
            description='The new value\n\nIf `new_value` is not present in the change object, while `old_value` is,\nthat means the property that was changed has been reset, or set to `null`'
        ),
    ] = None
    old_value: list[APIGuildOnboardingPrompt] | None = None

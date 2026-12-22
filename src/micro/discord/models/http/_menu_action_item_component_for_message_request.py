# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._menu_action_item_style_types import MenuActionItemStyleTypes
from ._message_component_types import MessageComponentTypes
from ._component_emoji_for_request import ComponentEmojiForRequest


class MenuActionItemComponentForMessageRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    type: MessageComponentTypes
    id: Annotated[int | None, Field(ge=0)] = None
    label: Annotated[str, Field(max_length=80, min_length=1)]
    custom_id: Annotated[str | None, Field(max_length=100, min_length=1)] = None
    url: AnyUrl | None = None
    style: MenuActionItemStyleTypes | None = None
    disabled: bool | None = None
    description: Annotated[str | None, Field(max_length=100, min_length=1)] = None
    emoji: ComponentEmojiForRequest | None = None

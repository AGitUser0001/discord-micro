# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._menu_action_item_component_for_message_request import MenuActionItemComponentForMessageRequest


class OverflowMenuGroupRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    label: Annotated[str | None, Field(max_length=80, min_length=1)] = None
    components: Annotated[
        list[MenuActionItemComponentForMessageRequest],
        Field(max_length=8, min_length=1),
    ]

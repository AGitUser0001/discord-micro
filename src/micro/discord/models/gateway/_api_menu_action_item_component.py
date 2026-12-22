# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_menu_action_item_component_with_custom_id import APIMenuActionItemComponentWithCustomId
from ._api_menu_action_item_component_with_url import APIMenuActionItemComponentWithURL


class APIMenuActionItemComponent(
    RootModel[
        APIMenuActionItemComponentWithCustomId | APIMenuActionItemComponentWithURL
    ]
):
    root: Annotated[
        APIMenuActionItemComponentWithCustomId | APIMenuActionItemComponentWithURL,
        Field(
            description='A Menu Action Item is an item within an Overflow Menu. Clicking an item with a `custom_id` sends an interaction to your app, while a Link item navigates to its URL.'
        ),
    ]

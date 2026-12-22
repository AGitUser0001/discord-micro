# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_button_component_with_custom_id import APIButtonComponentWithCustomId
from ._api_button_component_with_sku_id import APIButtonComponentWithSKUId
from ._api_button_component_with_url import APIButtonComponentWithURL
from ._api_channel_select_component import APIChannelSelectComponent
from ._api_string_select_component import APIStringSelectComponent
from ._api_mentionable_select_component import APIMentionableSelectComponent
from ._api_role_select_component import APIRoleSelectComponent
from ._api_user_select_component import APIUserSelectComponent
from ._api_overflow_menu_component import APIOverflowMenuComponent


class APIComponentInMessageActionRow(
    RootModel[
        APIButtonComponentWithCustomId
        | APIButtonComponentWithSKUId
        | APIButtonComponentWithURL
        | APIChannelSelectComponent
        | APIOverflowMenuComponent
        | APIStringSelectComponent
        | APIMentionableSelectComponent
        | APIRoleSelectComponent
        | APIUserSelectComponent | dict[str, Any]
    ]
):
    root: (
        Annotated[Annotated[APIButtonComponentWithCustomId
        | APIButtonComponentWithSKUId
        | APIButtonComponentWithURL
        | APIChannelSelectComponent
        | APIOverflowMenuComponent
        | APIStringSelectComponent
        | APIMentionableSelectComponent
        | APIRoleSelectComponent
        | APIUserSelectComponent, Field(union_mode='smart')] | dict[str, Any], Field(union_mode='left_to_right')]
    )

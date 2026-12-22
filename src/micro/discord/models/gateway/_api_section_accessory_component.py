# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._api_button_component_with_custom_id import APIButtonComponentWithCustomId
from ._api_button_component_with_sku_id import APIButtonComponentWithSKUId
from ._api_button_component_with_url import APIButtonComponentWithURL
from ._api_thumbnail_component import APIThumbnailComponent
from ._api_overflow_menu_component import APIOverflowMenuComponent


class APISectionAccessoryComponent(
    RootModel[
        APIButtonComponentWithCustomId
        | APIButtonComponentWithSKUId
        | APIButtonComponentWithURL
        | APIOverflowMenuComponent
        | APIThumbnailComponent | dict[str, Any]
    ]
):
    root: (
        Annotated[Annotated[APIButtonComponentWithCustomId
        | APIButtonComponentWithSKUId
        | APIButtonComponentWithURL
        | APIOverflowMenuComponent
        | APIThumbnailComponent, Field(union_mode='smart')] | dict[str, Any], Field(union_mode='left_to_right')]
    )

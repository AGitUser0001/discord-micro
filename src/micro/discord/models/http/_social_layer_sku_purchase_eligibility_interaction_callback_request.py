# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._interaction_callback_types import InteractionCallbackTypes
from ._social_layer_sku_purchase_eligibility_callback_data import SocialLayerSKUPurchaseEligibilityCallbackData


class SocialLayerSKUPurchaseEligibilityInteractionCallbackRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    type: InteractionCallbackTypes
    data: SocialLayerSKUPurchaseEligibilityCallbackData

# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._gateway_voice_channel_start_time_update_dispatch_data import GatewayVoiceChannelStartTimeUpdateDispatchData


class GatewayVoiceChannelStartTimeUpdateDispatch(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    s: Annotated[
        float,
        Field(description='Sequence number, used for resuming sessions and heartbeats'),
    ]
    op: Annotated[Literal[0], Field(description='An event was dispatched')]
    t: Literal['VOICE_CHANNEL_START_TIME_UPDATE']
    d: GatewayVoiceChannelStartTimeUpdateDispatchData

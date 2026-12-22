# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Union
from micro.discord._model import DiscordModel
from pydantic import AnyUrl, AwareDatetime, ConfigDict, Field, RootModel
from typing_extensions import TypeAliasType

from ._nonce2 import Nonce2
from ._nonce3 import Nonce3
from ._separator_component_for_message_request import SeparatorComponentForMessageRequest
from ._snowflake_type import SnowflakeType
from ._text_display_component_for_message_request import TextDisplayComponentForMessageRequest
from ._custom_client_theme_share_request import CustomClientThemeShareRequest
from ._file_component_for_message_request import FileComponentForMessageRequest
from ._message_allowed_mentions_request import MessageAllowedMentionsRequest
from ._message_attachment_request import MessageAttachmentRequest
from ._message_reference_request import MessageReferenceRequest
from ._rich_embed import RichEmbed
from ._media_gallery_component_for_message_request import MediaGalleryComponentForMessageRequest
from ._poll_create_request import PollCreateRequest
from ._section_component_for_message_request import SectionComponentForMessageRequest
from ._action_row_component_for_message_request import ActionRowComponentForMessageRequest
from ._collapsible_component_for_message_request import CollapsibleComponentForMessageRequest
from ._container_component_for_message_request import ContainerComponentForMessageRequest


class MessageCreateRequest(DiscordModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    content: Annotated[str | None, Field(max_length=4000)] = None
    embeds: Annotated[list[RichEmbed] | None, Field(max_length=10)] = None
    allowed_mentions: MessageAllowedMentionsRequest | None = None
    sticker_ids: Annotated[list[SnowflakeType] | None, Field(max_length=3)] = None
    components: Annotated[
        list[
            ActionRowComponentForMessageRequest
            | CollapsibleComponentForMessageRequest
            | ContainerComponentForMessageRequest
            | FileComponentForMessageRequest
            | MediaGalleryComponentForMessageRequest
            | SectionComponentForMessageRequest
            | SeparatorComponentForMessageRequest
            | TextDisplayComponentForMessageRequest
        ]
        | None,
        Field(max_length=40),
    ] = None
    flags: int | None = None
    attachments: Annotated[
        list[MessageAttachmentRequest] | None, Field(max_length=10)
    ] = None
    poll: PollCreateRequest | None = None
    shared_client_theme: CustomClientThemeShareRequest | None = None
    message_reference: MessageReferenceRequest | None = None
    nonce: Nonce2 | Nonce3 | None = None
    enforce_nonce: bool | None = None
    tts: bool | None = None

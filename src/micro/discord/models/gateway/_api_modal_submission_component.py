# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._modal_submit_text_display_component import ModalSubmitTextDisplayComponent
from ._modal_submit_action_row_component import ModalSubmitActionRowComponent
from ._modal_submit_label_component import ModalSubmitLabelComponent


class APIModalSubmissionComponent(
    RootModel[
        ModalSubmitActionRowComponent
        | ModalSubmitLabelComponent
        | ModalSubmitTextDisplayComponent | dict[str, Any]
    ]
):
    root: Annotated[Annotated[ModalSubmitActionRowComponent
        | ModalSubmitLabelComponent
        | ModalSubmitTextDisplayComponent, Field(discriminator='type')] | dict[str, Any], Field(union_mode='left_to_right')]

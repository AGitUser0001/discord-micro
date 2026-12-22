# Generated from Discord's API specification. Do not edit directly.

from enum import IntEnum, IntFlag, StrEnum
from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field, RootModel

from ._flags65 import Flags65


class PickAPIApplicationflagsflagsNewid(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, 
        extra='allow',
    )
    id: Annotated[str, Field(description='The id of the app')]
    flags: Annotated[
        Flags65, Field(description="The application's legacy public flags")
    ]
    flags_new: Annotated[
        str,
        Field(
            description="The application's public flags, as a string-serialized integer containing the full set of flag bits"
        ),
    ]

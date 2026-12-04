from .base import BaseOptions as BaseOptions, BaseType as BaseType
from .inputfield import InputField as InputField
from .unmountedtype import UnmountedType as UnmountedType
from .utils import yank_fields_from_attrs as yank_fields_from_attrs
from typing import Any, Dict, Optional

MYPY: bool


def set_input_object_type_default_value(default_value: Any) -> Any:
    ...


class InputObjectTypeOptions(BaseOptions):
    fields: Dict[str, InputField] = ...
    container: InputObjectTypeContainer = ...


class InputObjectTypeContainer(dict, BaseType):
    class Meta:
        abstract: bool = ...

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        ...

    def __init_subclass__(cls, *args: Any, **kwargs: Any) -> None:
        ...


class InputObjectType(UnmountedType, BaseType, Dict[str, Any]):
    # Resolvers receive a generated `InputObjectTypeContainer` subclass (a real `dict`) but annotate it with the
    # declared class, so the declared class is typed as a dict too. `dict` sets `__hash__` to `None`, while
    # `OrderedType` defines it, hence the override.
    def __hash__(self) -> int:  # type: ignore[override]
        ...

    @classmethod
    def __init_subclass_with_meta__(  # type: ignore[override]
        cls,
        container: Optional[Any] = ...,
        _meta: Optional[Any] = ...,
        **options: Any
    ) -> None:
        ...

    @classmethod
    def get_type(cls) -> Any:
        ...

from ..types.base import BaseType as BaseType
from typing import Any, Tuple, Type


class BaseGlobalIDType:
    graphene_type: Type[BaseType] = ...

    @classmethod
    def resolve_global_id(cls, info: Any, global_id: Any) -> Any:
        ...

    @classmethod
    def to_global_id(cls, _type: Any, _id: Any) -> Any:
        ...


class DefaultGlobalIDType(BaseGlobalIDType):
    @classmethod
    def resolve_global_id(cls, info: Any, global_id: Any) -> Tuple[str, str]:
        ...

    @classmethod
    def to_global_id(cls, _type: Any, _id: Any) -> str:
        ...


class SimpleGlobalIDType(BaseGlobalIDType):
    @classmethod
    def resolve_global_id(cls, info: Any, global_id: Any) -> Tuple[str, Any]:
        ...

    @classmethod
    def to_global_id(cls, _type: Any, _id: Any) -> Any:
        ...


class UUIDGlobalIDType(BaseGlobalIDType):
    @classmethod
    def resolve_global_id(cls, info: Any, global_id: Any) -> Tuple[str, Any]:
        ...

    @classmethod
    def to_global_id(cls, _type: Any, _id: Any) -> Any:
        ...

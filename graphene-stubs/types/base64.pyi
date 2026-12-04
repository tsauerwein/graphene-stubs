from .scalars import Scalar as Scalar
from typing import Any, Optional


class Base64(Scalar):
    @staticmethod
    def serialize(value: Any) -> str:
        ...

    @classmethod
    def parse_literal(cls, node: Any, _variables: Optional[Any] = ...) -> Any:
        ...

    @staticmethod
    def parse_value(value: Any) -> str:
        ...

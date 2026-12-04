from .scalars import Scalar as Scalar
from typing import Any, Optional


class UUID(Scalar):
    @staticmethod
    def serialize(uuid: Any) -> Any:
        ...

    @staticmethod
    def parse_literal(node: Any, _variables: Optional[Any] = ...) -> Any:
        ...

    @staticmethod
    def parse_value(value: Any) -> Any:
        ...

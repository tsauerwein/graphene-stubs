from .scalars import Scalar as Scalar
from typing import Any, Dict, Optional


class JSONString(Scalar):
    @staticmethod
    def serialize(dt: Any) -> Any:
        ...

    @staticmethod
    def parse_literal(node: Any, _variables: Optional[Any] = ...) -> Any:
        ...

    @staticmethod
    def parse_value(value: Any) -> dict:
        ...

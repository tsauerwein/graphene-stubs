from .scalars import Scalar as Scalar
from typing import Any, Optional


class Decimal(Scalar):
    @staticmethod
    def serialize(dec: Any) -> Any:
        ...

    @classmethod
    def parse_literal(cls, node: Any, _variables: Optional[Any] = ...) -> Any:
        ...

    @staticmethod
    def parse_value(value: Any) -> Any:
        ...

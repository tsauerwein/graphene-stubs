from graphql import FieldNode
from graphql.validation import ValidationRule
from typing import Any


class DisableIntrospection(ValidationRule):
    def enter_field(self, node: FieldNode, *_args: Any) -> None: ...

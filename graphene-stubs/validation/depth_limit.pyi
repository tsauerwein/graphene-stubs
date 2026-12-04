from graphql import FieldNode
from graphql.language import DefinitionNode, FragmentDefinitionNode, Node, OperationDefinitionNode
from graphql.validation import ValidationContext, ValidationRule
from re import Pattern
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

IgnoreType = Union[Callable[[str], bool], Pattern[str], str]

def depth_limit_validator(
    max_depth: int,
    ignore: Optional[List[IgnoreType]] = ...,
    callback: Optional[Callable[[Dict[str, int]], None]] = ...,
) -> type[ValidationRule]: ...
def get_fragments(definitions: Tuple[DefinitionNode, ...]) -> Dict[str, FragmentDefinitionNode]: ...
def get_queries_and_mutations(definitions: Tuple[DefinitionNode, ...]) -> Dict[str, OperationDefinitionNode]: ...
def determine_depth(
    node: Node,
    fragments: Dict[str, FragmentDefinitionNode],
    depth_so_far: int,
    max_depth: int,
    context: ValidationContext,
    operation_name: str,
    ignore: Optional[List[IgnoreType]] = ...,
) -> int: ...
def is_ignored(node: FieldNode, ignore: Optional[List[IgnoreType]] = ...) -> bool: ...

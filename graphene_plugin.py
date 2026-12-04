# pylint: disable=no-name-in-module
from dataclasses import dataclass, field
import re
from typing import Optional, Callable, Type as TypeOf, List, Any, Dict, cast, Union, Tuple

from mypy.checker import TypeChecker
from mypy.checkmember import analyze_member_access
from mypy.maptype import map_instance_to_supertype
from mypy.nodes import AssignmentStmt, Decorator, CallExpr, Argument, TypeInfo, FuncDef, Statement, ClassDef, \
    TupleExpr, Expression, MypyFile, ExpressionStmt, MemberExpr, Var, SymbolTableNode, MDEF, CastExpr, \
    RefExpr, NameExpr, ListExpr, TypeAlias, ARG_POS, ARG_OPT, ARG_NAMED_OPT
from mypy.options import Options
from mypy.plugins.common import add_method_to_class
from mypy.plugin import Plugin, AttributeContext, ClassDefContext, SemanticAnalyzerPluginInterface
from mypy.state import state
from mypy.subtypes import is_subtype, is_equivalent
from mypy.typevars import fill_typevars
from mypy.types import AnyType, CallableType, Instance, TypeOfAny, Type, NoneType, UnionType, UnboundType, \
    get_proper_type

RESOLVER_PREFIX = 'resolve_'

GRAPHENE_ARGUMENT_NAME = 'graphene.types.argument.Argument'
GRAPHENE_ENUM_META_NAME = 'graphene.types.enum.EnumMeta'
GRAPHENE_ENUM_NAME = 'graphene.types.enum.Enum'
GRAPHENE_LIST_NAME = 'graphene.types.structures.List'
GRAPHENE_NONNULL_NAME = 'graphene.types.structures.NonNull'
GRAPHENE_OBJECTTYPE_NAME = 'graphene.types.objecttype.ObjectType'
GRAPHENE_SCHEMA_NAME = 'graphene.types.schema.Schema'
GRAPHENE_FIELD_NAME = 'graphene.types.field.Field'
GRAPHENE_INPUTFIELD_NAME = 'graphene.types.inputfield.InputField'
GRAPHENE_INPUTOBJECTTYPE_NAME = 'graphene.types.inputobjecttype.InputObjectType'
GRAPHENE_SCALAR_NAME = 'graphene.types.scalars.Scalar'
GRAPHENE_UNMOUNTED_TYPE_NAME = 'graphene.types.unmountedtype.UnmountedType'
GRAPHENE_STRUCTURE_NAME = 'graphene.types.structures.Structure'
GRAPHENE_INTERFACE_NAME = 'graphene.types.interface.Interface'
GRAPHENE_MOUNTED_TYPE_NAME = 'graphene.types.mountedtype.MountedType'

NOOP_ATTR_NAME = '__graphene_plugin_noop__'
# Name of the method the plugin generates on every `ObjectType`/`Interface` child class whose fields it knows. Its
# parameters are the fields, so the information survives in mypy's cache (unlike the class bodies' ASTs).
FIELDS_ATTR_NAME = '__graphene_fields__'

# The graphene classes (and `object`/`Generic`) that add no fields of their own. Any other class from graphene (e.g.
# `relay.Connection`, which adds `edges` and `page_info` when it is sub-classed) may add fields that the plugin can't
# see.
FIELDLESS_BASE_NAMES = (
    'builtins.object',
    'typing.Generic',
    'graphene.types.objecttype.ObjectType',
    'graphene.types.interface.Interface',
    'graphene.types.base.BaseType',
    'graphene.utils.subclass_with_meta.SubclassWithMeta',
)


def _type_is_a(type_info: TypeInfo, other_fullname: Union[str, Tuple[str, ...]]) -> bool:
    """
    Checks if the given type (`type_info`) is some other type (`other_fullname`) or if the other type
    exists somewhere in its ancestry.
    """
    all_fullnames = {other_fullname} if isinstance(other_fullname, str) else set(other_fullname)
    if type_info.fullname in all_fullnames:
        return True

    return any(_type_is_a(base_type_info.type, other_fullname) for base_type_info in type_info.bases)


def _add_var_to_class(name: str, typ: Type, info: TypeInfo) -> None:
    """
    Add a variable with given name and type to the symbol table of a class.
    This also takes care about setting necessary attributes on the variable node.
    """

    var = Var(name)
    var.info = info
    var._fullname = f'{info.fullname}.{name}'  # pylint: disable=protected-access
    var.type = typ
    info.names[name] = SymbolTableNode(MDEF, var)


def _add_attr_access_to_module(module: MypyFile, class_info: TypeInfo, attr_name: str) -> None:
    """
    Adds a statement that accesses a given `attr_name` of a type (specified via `class_info`) as the last
    statement in a `module`.
    """

    module.defs.append(
        ExpressionStmt(
            MemberExpr(
                CastExpr(NameExpr('None'), Instance(class_info, [])),
                attr_name,
            )
        )
    )


def _get_type_mismatch_error_message(arg_name: str, *, graphene_type: Type, resolver_type: Type) -> str:
    return f'Parameter "{arg_name}" has type {resolver_type}, expected type {graphene_type}'


def _is_field_declaration(statement: Statement) -> bool:
    """
    Given some `ClassDef` statement, figure out if it is a `Field()` declaration
    """

    if not isinstance(statement, AssignmentStmt):
        return False

    call_expr = statement.rvalue
    if not isinstance(call_expr, CallExpr):
        return False

    callee = call_expr.callee
    if not isinstance(callee, RefExpr):
        return False

    callee_node = callee.node
    if not isinstance(callee_node, TypeInfo):
        return False

    return _type_is_a(callee_node, GRAPHENE_FIELD_NAME)


def _get_func_def(expression: Statement) -> Optional[FuncDef]:
    """
    Given some `Statement`, return a `FuncDef` if it is a `FuncDef`, the `FuncDef` it wraps if it is a `Decorator`,
    or `None` if it is neither.
    """

    if isinstance(expression, FuncDef):
        return expression

    if isinstance(expression, Decorator):
        return expression.func

    return None


def _mark_undecorated_resolvers_static(classdef: ClassDef) -> None:
    """
    Mark every `resolve_*` method of the given class that isn't a `@staticmethod` or `@classmethod` as static.
    Graphene calls these as plain functions (see `graphene.utils.get_unbound_function`), so their first argument is
    the parent value, not `self`. Methods wrapped in other decorators (e.g. `@rate_limit(...)`) are included.

    Methods whose first argument is an unannotated `self` are left alone: there the parent value is an instance of the
    class itself, so they are best checked as normal methods (and `self` gets its type for free). A `self` argument
    with an explicit annotation (e.g. `self: Account`) names some other parent type, so it is still treated as static.

    This runs before the class body has been analyzed, so decorators are recognised by name.
    """

    for statement in classdef.defs.body:
        funcdef = _get_func_def(statement)
        if funcdef is None or not funcdef.name.startswith('resolve_'):
            continue

        if isinstance(statement, Decorator) and any(
            isinstance(decorator, NameExpr) and decorator.name in ('staticmethod', 'classmethod')
            for decorator in statement.original_decorators
        ):
            continue

        if funcdef.arguments:
            first_argument = funcdef.arguments[0]
            if first_argument.variable.name == 'self' and first_argument.type_annotation is None:
                continue

        funcdef.is_static = True


def _get_func_def_ret_type(semanal: SemanticAnalyzerPluginInterface, funcdef: FuncDef) -> Type:
    """
    Given a `FuncDef`, return its return-type (or `Any`)
    """

    ret_type = None
    type_ = funcdef.type

    if isinstance(type_, CallableType):
        ret_type = type_.ret_type

    if isinstance(ret_type, UnboundType):
        ret_type = semanal.anal_type(ret_type)

    return ret_type or AnyType(TypeOfAny.unannotated)


def _get_python_type_from_graphene_field_first_argument(
    semanal: SemanticAnalyzerPluginInterface, argument: Expression, *, covariant: bool, nullable: bool
) -> Type:
    """
    Given the first argument to a `Field()`/`Argument()`, return the corresponding runtime (python) type. E.g.:

    * `String` => `Union[builtins.str, None]`
    * `NonNull(String)` => `builtins.str`
    * `NonNull(List(Integer))` => `builtins.list[Union[builtins.int, None]]`
    """

    type_: Optional[Type] = None

    if isinstance(argument, RefExpr) and isinstance(argument.node, TypeInfo):
        # This is just a plain graphene type that doesn't wrap anything (i.e `String`, `MyObjectType`,
        # **not** `List(String)`, `NonNull(MyObjectType), etc.)``
        is_scalar = _type_is_a(argument.node, GRAPHENE_SCALAR_NAME)
        is_object = _type_is_a(argument.node, (GRAPHENE_OBJECTTYPE_NAME, GRAPHENE_INTERFACE_NAME))
        is_enum = _type_is_a(argument.node, GRAPHENE_ENUM_NAME)

        if is_scalar:
            # This is some scalar (either a builtin one like `String` or a user-defined one)
            parse_value_type = argument.node.names.get('parse_value')
            ret_type: Optional[Type] = None
            # Figure out the runtime type of the scalar by looking at the return value of its `parse_value` method
            if parse_value_type and isinstance(parse_value_type.type, CallableType):
                ret_type = parse_value_type.type.ret_type
            elif (
                parse_value_type
                and isinstance(parse_value_type.node, Decorator)
                and isinstance(parse_value_type.node.func.type, CallableType)
            ):
                ret_type = parse_value_type.node.func.type.ret_type

            if ret_type:
                type_ = ret_type

        elif is_object:
            # This is an `ObjectType`/`Interface` child-class, so get the runtime type by looking at the type arg passed
            # to `ObjectType[]`/`Interface[]`
            type_ = _get_graphene_subclass_runtime_type(argument.node)

        elif is_enum:
            # Graphene 3 hands out members of a generated Python enum (with `.value` and `.name`), and accepts either
            # a member or its value when returning, so the precise type can't be expressed.
            type_ = AnyType(TypeOfAny.explicit)

    elif isinstance(argument, CallExpr) and isinstance(argument.callee, RefExpr) and argument.args:
        # This is something being called (e.g. `List()`/`NonNull()`)

        if argument.callee.fullname == GRAPHENE_LIST_NAME:
            # This is a `List()`

            # Use a `Sequence` if we want type-checking to be covariant
            iterable_type_name = 'typing.Sequence' if covariant else 'builtins.list'

            # Recursively call to figure out the runtime type of the first arg to `List()` and wrap the result
            # in a `builtins.list`/`typing.Sequence`.
            symbol_table_node = semanal.lookup_fully_qualified(iterable_type_name)
            assert isinstance(symbol_table_node.node, TypeInfo)
            type_ = Instance(
                symbol_table_node.node,
                [_get_python_type_from_graphene_field_first_argument(
                    semanal, argument.args[0], covariant=covariant, nullable=True
                )],
            )

        elif argument.callee.fullname == GRAPHENE_NONNULL_NAME:
            # This is a `NonNull()`

            # Recursively call to figure out the runtime type of the first arg to `NonNull()` but set the
            # `nullable` flag to `False` so that the resulting type will **not** be wrapped in a
            # `Union[X, None]`
            return _get_python_type_from_graphene_field_first_argument(
                semanal, argument.args[0], covariant=covariant, nullable=False
            )

    type_ = _analyze_unbound_types(semanal, type_)

    if not type_:
        return AnyType(TypeOfAny.unannotated)

    return _with_nullability(type_, nullable=nullable)


def _analyze_unbound_types(semanal: SemanticAnalyzerPluginInterface, type_: Optional[Type]) -> Optional[Type]:
    """
    Analyse `type_` if it is unbound, or a union with unbound members (e.g. a scalar's `parse_value` annotated
    as `datetime | None`), so that no unanalysed types (printed as `X?`) leak out.
    """

    if isinstance(type_, UnboundType):
        return semanal.anal_type(type_)

    if isinstance(type_, UnionType) and any(isinstance(item, UnboundType) for item in type_.items):
        return semanal.anal_type(type_)

    return type_


def _with_nullability(type_: Type, *, nullable: bool) -> Type:
    """
    Make `type_` exactly nullable or non-nullable, whether or not it already includes `None`.
    """

    items = list(type_.items) if isinstance(type_, UnionType) else [type_]
    has_none = any(isinstance(get_proper_type(item), NoneType) for item in items)

    if nullable:
        return type_ if has_none else UnionType((*items, NoneType()))

    if not has_none:
        return type_

    non_none_items = [item for item in items if not isinstance(get_proper_type(item), NoneType)]
    if not non_none_items:
        return AnyType(TypeOfAny.unannotated)

    return non_none_items[0] if len(non_none_items) == 1 else UnionType(tuple(non_none_items))


def _get_argument_value_expression(call: CallExpr, arg_name: str) -> Optional[Expression]:
    """
    Given some call, return the expression of one of its arguments' values, or `None` if no
    argument with that name exists in the call. E.g.:

    `foo(hello='world', iam='joe dart')`, `'iam'` => `'joe dart'`
    """
    arg_index = call.arg_names.index(arg_name) if arg_name in call.arg_names else None
    if arg_index is not None:
        return call.args[arg_index]

    return None


def _is_default_value_kwarg_not_none(expression: CallExpr) -> bool:
    """
    Given an `Argument()` expression, return a bool indicating if a `default_value` kwarg was passed, and if
    it was passed some non-`None` literal. E.g.:

    * `Argument(String)` => `False`
    * `Argument(String, default_value=None)` => `False`
    * `Argument(String, default_value='foo')` => `True`
    """

    default_value_expression = _get_argument_value_expression(expression, 'default_value')
    if not default_value_expression:
        return False

    if isinstance(default_value_expression, NameExpr) and default_value_expression.fullname == 'builtins.None':
        return False

    return True


def _is_required_kwarg_true(expression: CallExpr) -> bool:
    """
    Given a `Field()`/`Argument()` expression, return a bool indicating if a `required` kwarg was passed, and if
    it was passed the literal `True`. E.g.:

    * `Field(String)` => `False`
    * `Field(String, required=False)` => `False`
    * `Field(String, required=True)` => `True`
    * `Field(String, required=some_computation())` => `False`
    """

    required_expression = _get_argument_value_expression(expression, 'required')
    return isinstance(required_expression, NameExpr) and required_expression.fullname == 'builtins.True'

def _get_python_type_from_graphene_field_instantiation(
    semanal: SemanticAnalyzerPluginInterface, expression: Expression, *, covariant: bool
) -> Type:
    """
    Given an `Field()` definition, return the python type that the resolver should return at runtime.

    E.g. `Field(List(NonNull(String)), required=True) -> builtins.list[builtins.str]`
    """

    if not isinstance(expression, CallExpr):
        return AnyType(TypeOfAny.unannotated)

    if not isinstance(expression.callee, RefExpr) or expression.callee.fullname != GRAPHENE_FIELD_NAME:
        return AnyType(TypeOfAny.unannotated)

    if not expression.args:
        return AnyType(TypeOfAny.unannotated)

    return _get_python_type_from_graphene_field_first_argument(
        semanal, expression.args[0], covariant=covariant, nullable=not _is_required_kwarg_true(expression)
    )


def _get_field_type_argument(call_expr: CallExpr) -> Optional[Expression]:
    """
    Given a `Field()`/`InputField()` call, return the expression of the graphene type it wraps. This is either the
    first positional argument or passed as `type_=`.
    """

    if call_expr.args and not call_expr.arg_names[0]:
        return call_expr.args[0]

    return _get_argument_value_expression(call_expr, 'type_')


def _get_field_attribute_type(semanal: SemanticAnalyzerPluginInterface, statement: Statement) -> Optional[Type]:
    """
    Given some `ClassDef` statement, return the type that the attribute has on *instances* at runtime if the statement
    is a `Field()`/`InputField()` declaration (or a declaration using a subclass of one of those), or `None` otherwise.

    Graphene replaces such declarations with plain values, so `Thing(count=2).count` is `2` at runtime, not a `Field`.
    E.g.:

    * `count = Field(Int)` => `Union[builtins.int, None]`
    * `count = Field(Int, required=True)` => `builtins.int`
    * `count = SomeCustomField(Int)` => `Union[builtins.int, None]`
    """

    if not isinstance(statement, AssignmentStmt) or len(statement.lvalues) != 1:
        return None

    call_expr = statement.rvalue
    if not isinstance(call_expr, CallExpr) or not isinstance(call_expr.callee, RefExpr):
        return None

    callee_node = call_expr.callee.node
    field_names = (GRAPHENE_FIELD_NAME, GRAPHENE_INPUTFIELD_NAME)
    if not isinstance(callee_node, TypeInfo) or not _type_is_a(callee_node, field_names):
        return None

    graphene_type = _get_field_type_argument(call_expr)
    if graphene_type is None:
        return None

    attribute_type = _get_python_type_from_graphene_field_first_argument(
        semanal, graphene_type, covariant=True, nullable=not _is_required_kwarg_true(call_expr)
    )

    return None if isinstance(attribute_type, AnyType) else attribute_type


def _get_python_type_from_graphene_argument_instantiation(
    semanal: SemanticAnalyzerPluginInterface, expression: CallExpr
) -> Type:
    """
    Given an `Argument()` defintion, return the python type that will be passed to the resolver at runtime.

    E.g. `Argument(List(NonNull(String)), required=True) -> builtins.list[builtins.str]`
    """

    assert isinstance(expression.callee, RefExpr) and isinstance(expression.callee.node, TypeInfo)

    graphene_type: Optional[Expression] = None
    if _type_is_a(expression.callee.node, GRAPHENE_UNMOUNTED_TYPE_NAME):
        # What we actually have here is some graphene type being instantiated directly
        # (e.g. `foo = String(required=True)` instead of `foo = Argument(String, required=True)`)
        # In this case, the type of the arg is actually the thing being instantiated, not the first arg
        if _type_is_a(expression.callee.node, GRAPHENE_STRUCTURE_NAME):
            # This is a Graphene `Structure` (`List()`/`NonNull()`). Graphene `Structure`s wrap another
            # type, so we actually want to treat the entire `CallExpr` as the thing to look at
            # (e.g. `List(String)`) and not just the callee (e.g. `List`).
            graphene_type = expression
        else:
            # This is just a regular `UnmountedType`
            graphene_type = expression.callee
    elif expression.args:
        # We have an `Argument()` instantation. Get the type from the first argument
        graphene_type = expression.args[0]

    if not graphene_type:
        return AnyType(TypeOfAny.unannotated)

    is_required = _is_required_kwarg_true(expression)
    has_non_null_default_value = _is_default_value_kwarg_not_none(expression)

    return _get_python_type_from_graphene_field_first_argument(
        semanal, graphene_type, covariant=False, nullable=not is_required and not has_non_null_default_value
    )


def _get_graphene_subclass_runtime_type(type_info: TypeInfo) -> Type:
    """
    Get the type that an `ObjectType`/`Interface` child class should serialize at runtime (via the type argument passed
    to `ObjectType`/`Interface`) (e.g. `ObjectType[Foo] -> Foo`). The class doesn't have to inherit directly from
    `ObjectType`/`Interface`, so the type argument is looked up through the whole class hierarchy.
    """

    graphene_base = next(
        (base for base in type_info.mro if base.fullname in (GRAPHENE_OBJECTTYPE_NAME, GRAPHENE_INTERFACE_NAME)), None
    )
    if graphene_base is None:
        return AnyType(TypeOfAny.unannotated)

    # Note: even if no type argument was passed to `ObjectType`/`Interface` when it was sub-classed, there will still be
    # an item in the `args` list below. It will just be `Any`.
    mapped_base = map_instance_to_supertype(fill_typevars(type_info), graphene_base)
    return mapped_base.args[0] if mapped_base.args else AnyType(TypeOfAny.unannotated)


@dataclass
class FieldArgumentInfo:
    """
    Contains information about one of a field declarations' arguments, including:

    * name: the name of the argument
    * type: the type that will be passed to the field's resolver at runtime for this argument
    """

    name: str
    type: Type

    @classmethod
    def for_expression(
        cls, semanal: SemanticAnalyzerPluginInterface, name: str, expression: CallExpr
    ) -> 'FieldArgumentInfo':
        type_ = _get_python_type_from_graphene_argument_instantiation(semanal, expression)
        return cls(
            name=name,
            type=type_,
        )


@dataclass
class FieldInfo:
    """
    Contains information about a field declaration on a graphene `ObjectType` child class, including:

    * name: the name of the field
    * type: the type the field's resolver must return at runtime
    * arguments: a Dict of argument name to `FieldArgumentInfo` for each of the field's arguments
    * context: the field's defintion's AST
    """

    name: str
    type: Type
    arguments: Dict[str, FieldArgumentInfo]
    context: AssignmentStmt

    @staticmethod
    def _arguments_for_expression(
        semanal: SemanticAnalyzerPluginInterface, expression: Expression
    ) -> List[FieldArgumentInfo]:
        arguments: List[FieldArgumentInfo] = []

        if (
            not isinstance(expression, CallExpr)
            or not isinstance(expression.callee, RefExpr)
            or not expression.callee.fullname == GRAPHENE_FIELD_NAME
        ):
            return []

        for arg_name, arg in list(zip(expression.arg_names, expression.args))[1:]:
            if (
                arg_name
                and isinstance(arg, CallExpr)
                and isinstance(arg.callee, RefExpr)
                and isinstance(arg.callee.node, TypeInfo)
            ):
                if (
                    arg.callee.fullname == GRAPHENE_ARGUMENT_NAME
                    or _type_is_a(arg.callee.node, GRAPHENE_UNMOUNTED_TYPE_NAME)
                ):
                    arguments.append(FieldArgumentInfo.for_expression(semanal, arg_name, arg))

        return arguments

    @classmethod
    def for_statement(cls, semanal: SemanticAnalyzerPluginInterface, statement: AssignmentStmt) -> 'FieldInfo':
        name_expr = statement.lvalues[0]
        arguments = cls._arguments_for_expression(semanal, statement.rvalue)

        assert isinstance(name_expr, NameExpr)
        return cls(
            name=name_expr.name,
            type=_get_python_type_from_graphene_field_instantiation(semanal, statement.rvalue, covariant=True),
            arguments={argument.name: argument for argument in arguments},
            context=statement,
        )


@dataclass
class ResolverArgumentInfo:
    """
    Contains information about one of a resolver method's keyword arguments, including:

    * name: the name of the field the resolver resolves
    * type: the type of the argument (via a type annotation)
    * context: the argument's defintion's AST
    """

    name: str
    type: Type
    context: Argument

    @classmethod
    def for_argument(cls, semanal: SemanticAnalyzerPluginInterface, argument: Argument) -> 'ResolverArgumentInfo':
        type_annotation = semanal.anal_type(argument.type_annotation) if argument.type_annotation else None
        return cls(
            name=argument.variable.name,
            type=type_annotation or AnyType(TypeOfAny.unannotated),
            context=argument,
        )


@dataclass
class ResolverInfo:
    """
    Contains information about the defintion of a resolver method on a Graphene `ObjectType` child class, including:

    * field_name: The name of the field the resolver resolves
    * return_type: The return type of the resolver method
    * previous_argument: Information about the "previous" argument of a resolver (a.k.a the first positional argument
      of a resolver)
    * arguments: Dict of argument name to `ResolverArgumentInfo` for each of the resolver's keyword arguments
    * context: The resolver's defintion's AST
    """

    field_name: str
    return_type: Type
    previous_argument: ResolverArgumentInfo
    arguments: Dict[str, ResolverArgumentInfo]
    context: FuncDef

    @classmethod
    def for_funcdef(cls, semanal: SemanticAnalyzerPluginInterface, funcdef: FuncDef) -> 'ResolverInfo':
        field_name = re.sub(r'^resolve_', '', funcdef.name)
        arguments = (ResolverArgumentInfo.for_argument(semanal, argument) for argument in funcdef.arguments[2:])

        return cls(
            field_name=field_name,
            arguments={argument.name: argument for argument in arguments},
            return_type=_get_func_def_ret_type(semanal, funcdef),
            context=funcdef,
            previous_argument=ResolverArgumentInfo.for_argument(semanal, funcdef.arguments[0]),
        )


@dataclass
class BaseObjectInfo:
    """
    Defines common attributes that both `ObjectType`s and `Interface`s share.
    """

    name: str
    fields: Dict[str, FieldInfo]
    resolvers: Dict[str, ResolverInfo]
    runtime_type: Type

    @classmethod
    def _resolvers_for_classdef(
        cls, semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef
    ) -> List[ResolverInfo]:
        resolvers: List[ResolverInfo] = []

        for statement in classdef.defs.body:
            funcdef = _get_func_def(statement)
            if funcdef and funcdef.name.startswith(RESOLVER_PREFIX):
                resolvers.append(ResolverInfo.for_funcdef(semanal, funcdef))

        return resolvers

    @staticmethod
    def _fields_for_statements(
        semanal: SemanticAnalyzerPluginInterface, statements: List[Statement]
    ) -> List[FieldInfo]:
        fields: List[FieldInfo] = []

        for statement in statements:
            if _is_field_declaration(statement):
                assert isinstance(statement, AssignmentStmt)
                if isinstance(statement.lvalues[0], NameExpr):
                    fields.append(FieldInfo.for_statement(semanal, statement))

        return fields

    @classmethod
    def for_classdef(cls, semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef) -> 'BaseObjectInfo':
        resolvers = {resolver.field_name: resolver for resolver in cls._resolvers_for_classdef(semanal, classdef)}
        fields = {field.name: field for field in cls._fields_for_statements(semanal, classdef.defs.body)}
        runtime_type = _get_graphene_subclass_runtime_type(classdef.info)

        return cls(
            name=classdef.name,
            fields=fields,
            resolvers=resolvers,
            runtime_type=runtime_type,
        )


@dataclass
class MetaInterfaces:
    """
    The interfaces that a `Meta` class declares:

    * interfaces: the interface classes that could be told
    * complete: whether that is all of them. It isn't if some entry can't be told apart (e.g. `Foo('module:Interface')`)
      or the declaration itself can't be read.
    """

    interfaces: List[TypeInfo] = field(default_factory=list)
    complete: bool = True


def _find_interfaces_declaration(meta_def: ClassDef) -> Tuple[Optional[AssignmentStmt], bool]:
    """
    Given a `Meta` class definition, return the `interfaces = ...` statement that applies to it, and whether that could
    be told. Like in python, that is the one in the class itself or else the one in the first of its base classes that
    has one. `None` is returned if there isn't any.
    """

    info = meta_def.info
    if not info.mro or info.fallback_to_any:
        return None, False

    for class_info in info.mro:
        if class_info.fullname == 'builtins.object':
            continue

        if not class_info.defn.defs.body:
            # This class is loaded from the cache, so there is nothing to look into
            return None, False

        declaration: Optional[AssignmentStmt] = None
        for statement in class_info.defn.defs.body:
            if isinstance(statement, AssignmentStmt) and any(
                isinstance(lvalue, NameExpr) and lvalue.name == 'interfaces' for lvalue in statement.lvalues
            ):
                declaration = statement

        if declaration is not None:
            return declaration, True

    return None, True


def _meta_interfaces(meta_def: ClassDef, *, unwrap_calls: bool) -> MetaInterfaces:
    """
    Given a `Meta` class definition, return the interfaces it declares (see `_find_interfaces_declaration`). If
    `unwrap_calls` is set, an entry that is a call (e.g. `wrap(SomeInterface)`) is taken to be the `Interface` that is
    passed to it, if there is one.
    """

    declaration, known = _find_interfaces_declaration(meta_def)
    if not known or (declaration is not None and not isinstance(declaration.rvalue, (TupleExpr, ListExpr))):
        return MetaInterfaces(complete=False)

    result = MetaInterfaces()
    if declaration is None:
        return result

    assert isinstance(declaration.rvalue, (TupleExpr, ListExpr))
    for item in declaration.rvalue.items:
        expression = item
        if unwrap_calls and isinstance(item, CallExpr) and item.args:
            expression = item.args[0]

        if (
            isinstance(expression, RefExpr)
            and isinstance(expression.node, TypeInfo)
            and (expression is item or _type_is_a(expression.node, GRAPHENE_INTERFACE_NAME))
        ):
            result.interfaces.append(expression.node)
        else:
            result.complete = False

    return result


@dataclass
class ObjectTypeInfo(BaseObjectInfo):
    """
    Contains information about the defintion of a Graphene `ObjectType` child class, including:

    * name: the name of the `ObjectType`
    * fields: A `dict` of field name to `FieldInfo` for each field defintion in the `ObjectType`
      (e.g. `some_field = Field(String, required=True, description='this is a thing')`)
    * interface_fields: A `dict` of field name to `FieldInfo` for each field definition in all of the `ObjectType`'s
      interfaces.
    * all_fields: A `dict` of field name to `FieldInfo` for each field definition in the `ObjectType` and all of its
      interfaces.
    * resolvers: A `dict` of field name to `ResolverInfo` for each resolver method in the `ObjectType`
      (e.g. `def resolve_some_field(_: None, __: ResolveInfo) -> str: 'hello'`)
    * runtime_type: The type that this `ObjectType` serializes at runtime, specified via the passing an
      argument to `ObjectType` (e.g. `class MyObjectType(ObjectType[MyRuntimeType]): ...`)
    """

    interface_fields: Dict[str, FieldInfo]
    interfaces_complete: bool = True
    all_fields: Dict[str, FieldInfo] = field(init=False)

    def __post_init__(self) -> None:
        self.all_fields = {**self.interface_fields, **self.fields}

    @staticmethod
    def _meta_interfaces_for_classdef(
        semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef
    ) -> 'MetaInterfaces':
        for statement in classdef.defs.body:
            if isinstance(statement, ClassDef) and statement.name == 'Meta':
                declaration, _ = _find_interfaces_declaration(statement)
                if (
                    declaration is not None
                    and declaration in statement.defs.body
                    and not isinstance(declaration.rvalue, TupleExpr)
                ):
                    semanal.fail('"interfaces" attribute in Meta class must be a tuple type', declaration)
                    return MetaInterfaces(complete=False)

                # Graphene interfaces can be wrapped in a function call (e.g. to resolve an override lazily), so look
                # into those too. The `Interface` check in there keeps this from misreading unrelated calls.
                return _meta_interfaces(statement, unwrap_calls=True)

        return MetaInterfaces()

    @classmethod
    def _get_interface_fields(
        cls, semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef
    ) -> Tuple[Dict[str, FieldInfo], bool]:
        """
        Return the fields of all of the interfaces of a class, and whether the interfaces and their fields could all be
        told. Like graphene, this includes the fields that an interface inherits from its base classes.
        """

        meta_interfaces = cls._meta_interfaces_for_classdef(semanal, classdef)
        complete = meta_interfaces.complete
        statements: List[Statement] = []

        for interface in meta_interfaces.interfaces:
            for base in reversed(interface.mro):
                if base.fullname in FIELDLESS_BASE_NAMES:
                    continue

                if not base.defn.defs.body and not base.fullname.startswith('graphene.'):
                    # This class is loaded from the cache, so there is nothing to look into
                    complete = False

                statements.extend(base.defn.defs.body)

        fields = {field.name: field for field in cls._fields_for_statements(semanal, statements)}
        return fields, complete

    @classmethod
    def for_classdef(cls, semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef) -> 'ObjectTypeInfo':
        base_info = BaseObjectInfo.for_classdef(semanal, classdef)
        interface_fields, interfaces_complete = cls._get_interface_fields(semanal, classdef)

        return cls(
            name=base_info.name,
            fields=base_info.fields,
            interface_fields=interface_fields,
            interfaces_complete=interfaces_complete,
            resolvers=base_info.resolvers,
            runtime_type=base_info.runtime_type,
        )


@dataclass
class InterfaceInfo(BaseObjectInfo):
    """
    Contains information about the definition of a Graphene `Interface` child class, including:

    * name: the name of the `Interface`
    * fields: A `dict` of field name to `FieldInfo` for each field defintion in the `Interface`
      (e.g. `some_field = Field(String, required=True, description='this is a thing')`)
    * resolvers: A `dict` of field name to `ResolverInfo` for each resolver method in the `Interface`
      (e.g. `def resolve_some_field(_: None, __: ResolveInfo) -> str: 'hello'`)
    * runtime_type: The type that this `Interface` serializes at runtime, specified via the passing an
      argument to `Interface` (e.g. `class MyInterface(Interface[MyRuntimeType]): ...`)
    """

    @classmethod
    def for_classdef(cls, semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef) -> 'InterfaceInfo':
        base_info = BaseObjectInfo.for_classdef(semanal, classdef)

        return cls(
            name=base_info.name,
            fields=base_info.fields,
            resolvers=base_info.resolvers,
            runtime_type=base_info.runtime_type,
        )


@dataclass
class ConstructorFields:
    """
    The fields that graphene accepts as arguments when an `ObjectType` is instantiated:

    * fields: field name to the type of its argument, in the order the fields are accepted positionally
    * ordered: whether that order is known for sure. If it isn't, the fields are only accepted as keyword arguments.
    """

    fields: Dict[str, Type] = field(default_factory=dict)
    ordered: bool = True

    def update(self, other: 'ConstructorFields') -> None:
        # Like in graphene, a field that is already known keeps its position
        self.fields.update(other.fields)
        self.ordered = self.ordered and other.ordered


def _involves_graphene_object(argument: Expression) -> bool:
    """
    Given the first argument of a `Field()`, return whether it is (or wraps, via `List()`/`NonNull()`) an
    `ObjectType`/`Interface`. E.g. `Foo`, `List(NonNull(Foo))` => `True`, `List(String)` => `False`
    """

    if isinstance(argument, RefExpr):
        return isinstance(argument.node, TypeInfo) and _type_is_a(
            argument.node, (GRAPHENE_OBJECTTYPE_NAME, GRAPHENE_INTERFACE_NAME)
        )

    if (
        isinstance(argument, CallExpr)
        and isinstance(argument.callee, RefExpr)
        and argument.callee.fullname in (GRAPHENE_LIST_NAME, GRAPHENE_NONNULL_NAME)
        and argument.args
    ):
        return _involves_graphene_object(argument.args[0])

    return False


def _get_called_class(call_expr: CallExpr) -> Optional[TypeInfo]:
    """
    Given a call, return the class of the thing it creates: the class that is being instantiated, or the one a
    function is annotated to return. Returns `None` if that can't be told.
    """

    callee = call_expr.callee
    if not isinstance(callee, RefExpr):
        return None

    node = callee.node
    if isinstance(node, TypeAlias):
        target = get_proper_type(node.target)
        return target.type if isinstance(target, Instance) else None

    if isinstance(node, Decorator):
        node = node.func

    if isinstance(node, FuncDef):
        ret_type = get_proper_type(node.type.ret_type) if isinstance(node.type, CallableType) else None
        return ret_type.type if isinstance(ret_type, Instance) else None

    return node if isinstance(node, TypeInfo) else None


def _widen_floats(semanal: SemanticAnalyzerPluginInterface, type_: Type) -> Type:
    """
    Replace every `float` in a type with `Union[float, Decimal]`. Graphene's `Float` converts whatever it is given with
    `float()`, so the values that are passed to the constructor of an `ObjectType` may well be `Decimal`s.
    """

    decimal = semanal.lookup_fully_qualified_or_none('decimal.Decimal')
    if decimal is None or not isinstance(decimal.node, TypeInfo):
        return type_

    decimal_type = Instance(decimal.node, [])

    def widen(current: Type) -> Type:
        proper = get_proper_type(current)
        if isinstance(proper, UnionType):
            return UnionType([widen(item) for item in proper.items])

        if isinstance(proper, Instance):
            if proper.type.fullname == 'builtins.float':
                return UnionType([proper, decimal_type])

            return proper.copy_modified(args=[widen(arg) for arg in proper.args])

        return current

    return widen(type_)


def _own_constructor_fields(
    semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef
) -> Optional[Dict[str, Type]]:
    """
    Return the fields that are declared in the body of a class, and the type of the constructor argument for each, or
    `None` if there may be fields that can't be told apart from other statements. Graphene turns every attribute that
    is a graphene field/type (e.g. `Field(Int)`, `Int()`, `List(String)`) into a field, whatever it is called. E.g.:

    * `count = Field(Int)` => `count: Union[builtins.int, None]`
    * `count = Field(Int, required=True)` => `count: builtins.int`
    * `thing = Field(Thing)` => `thing: Any` (it could be the `Thing` or whatever `Thing`'s fields resolve from)
    * `name = String()` => `name: Any`
    * `name = some_function()` => unknown, as it could return a field
    """

    fields: Dict[str, Type] = {}

    for statement in classdef.defs.body:
        if not isinstance(statement, AssignmentStmt) or len(statement.lvalues) != 1:
            continue

        lvalue = statement.lvalues[0]
        call_expr = statement.rvalue
        if not isinstance(lvalue, NameExpr) or not isinstance(call_expr, CallExpr):
            continue

        called_class = _get_called_class(call_expr)
        if called_class is None:
            return None

        if not _type_is_a(called_class, (GRAPHENE_MOUNTED_TYPE_NAME, GRAPHENE_UNMOUNTED_TYPE_NAME)):
            continue

        type_: Optional[Type] = None
        type_argument = _get_field_type_argument(call_expr)
        if (
            _type_is_a(called_class, GRAPHENE_FIELD_NAME)
            and type_argument
            and not _involves_graphene_object(type_argument)
        ):
            attribute_type = _get_field_attribute_type(semanal, statement)
            type_ = attribute_type and _widen_floats(semanal, attribute_type)

        # Not `TypeOfAny.unannotated`, as that makes mypy complain that the generated constructor isn't annotated
        fields[lvalue.name] = type_ or AnyType(TypeOfAny.explicit)

    return fields


def _declared_interfaces(info: TypeInfo) -> Optional[List[TypeInfo]]:
    """
    Return the interfaces that are declared in the `Meta` class that applies to a class (its own or the nearest one
    that it inherits), or `None` if that can't be told. Unlike when checking resolvers, entries that are calls are not
    looked into, as the function could well return some other interface, with other fields.
    """

    for class_info in info.mro:
        if class_info.fullname.startswith('graphene.') or not class_info.defn.defs.body:
            # Either graphene's own base classes, which don't declare interfaces, or a class loaded from the cache. The
            # latter has no body to look in, but its fields (including those of its interfaces) are known another way.
            break

        for statement in class_info.defn.defs.body:
            if isinstance(statement, AssignmentStmt) and any(
                isinstance(lvalue, NameExpr) and lvalue.name == 'Meta' for lvalue in statement.lvalues
            ):
                return None

            if isinstance(statement, ClassDef) and statement.name == 'Meta':
                meta_interfaces = _meta_interfaces(statement, unwrap_calls=False)
                return meta_interfaces.interfaces if meta_interfaces.complete else None

    return []


def _constructor_fields_from_generated_method(info: TypeInfo) -> Optional[ConstructorFields]:
    """
    Return the fields of a class from the method that the plugin generated on it (see `FIELDS_ATTR_NAME`), or `None`
    if it has none.
    """

    symbol = info.names.get(FIELDS_ATTR_NAME)
    if symbol is None or not isinstance(symbol.node, FuncDef) or not isinstance(symbol.node.type, CallableType):
        return None

    signature = symbol.node.type
    result = ConstructorFields(ordered=all(kind == ARG_OPT for kind in signature.arg_kinds[1:]))
    for name, type_ in zip(signature.arg_names[1:], signature.arg_types[1:]):
        assert name
        result.fields[name] = type_

    return result


def _has_mounted_attributes(info: TypeInfo) -> bool:
    """
    Return whether a class has some attribute that is a graphene field/type, e.g. `count = Field(Int)`. This is used
    for classes that can't be looked into because they are loaded from the cache.
    """

    for symbol in info.names.values():
        if isinstance(symbol.node, Var) and symbol.node.type is not None:
            attribute_type = get_proper_type(symbol.node.type)
            if isinstance(attribute_type, Instance) and _type_is_a(
                attribute_type.type, (GRAPHENE_MOUNTED_TYPE_NAME, GRAPHENE_UNMOUNTED_TYPE_NAME)
            ):
                return True

    return False


def _declared_constructor_fields(
    semanal: SemanticAnalyzerPluginInterface, info: TypeInfo
) -> Optional[ConstructorFields]:
    """
    Return the fields that a class adds to the ones of its base classes, or `None` if that can't be told.
    """

    if info.fullname in FIELDLESS_BASE_NAMES:
        return ConstructorFields()

    if info.fullname.startswith('graphene.'):
        # Graphene adds fields to the classes that inherit from some of its classes (e.g. `relay.Connection`)
        return None

    modules = getattr(semanal, 'modules', {})
    if info.module_name in modules and modules[info.module_name].is_stub:
        # Classes from stubs (e.g. `graphene_django`'s) can have fields that aren't visible in the stub
        return None

    if info.defn.defs.body:
        own_fields = _own_constructor_fields(semanal, info.defn)
        return None if own_fields is None else ConstructorFields(own_fields)

    # This class is loaded from the cache, so it has no body to look into
    cached_fields = _constructor_fields_from_generated_method(info)
    if cached_fields is not None:
        return cached_fields

    return None if _has_mounted_attributes(info) else ConstructorFields()


def _constructor_fields(semanal: SemanticAnalyzerPluginInterface, info: TypeInfo) -> Optional[ConstructorFields]:
    """
    Return all the fields of an `ObjectType`/`Interface` child class, in the order graphene collects them (the fields
    of its interfaces, then the ones declared by each of its base classes, starting with the most distant one), or
    `None` if they can't be told (e.g. because some are added dynamically).
    """

    interfaces = _declared_interfaces(info)
    if interfaces is None:
        return None

    result = ConstructorFields()

    for interface in interfaces:
        interface_fields = _constructor_fields(semanal, interface)
        if interface_fields is None:
            return None

        result.update(interface_fields)

    for base in reversed(info.mro):
        base_fields = _declared_constructor_fields(semanal, base)
        if base_fields is None:
            return None

        result.update(base_fields)

    return result


def _has_custom_constructor(info: TypeInfo) -> bool:
    """
    Return whether a class (or one of its bases) defines its own `__init__`
    """

    for class_info in info.mro:
        if class_info.fullname.startswith(('graphene.', 'builtins.')):
            continue

        symbol = class_info.names.get('__init__')
        if symbol is not None and not symbol.plugin_generated:
            return True

    return False


def _add_constructor_methods(semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef) -> None:
    """
    Graphene lets `ObjectType`s be instantiated with their fields as arguments. If we know what the fields are, make
    mypy check that. Otherwise the constructor stays the one from the stubs, which accepts anything.
    """

    fields = _constructor_fields(semanal, classdef.info)
    if fields is None:
        return

    _add_fields_method(semanal, classdef, FIELDS_ATTR_NAME, fields)
    if _type_is_a(classdef.info, GRAPHENE_OBJECTTYPE_NAME) and not _has_custom_constructor(classdef.info):
        _add_fields_method(semanal, classdef, '__init__', fields)


def _add_fields_method(
    semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef, name: str, fields: ConstructorFields
) -> None:
    """
    Add a method named `name` to the class, which takes each of the fields as an optional argument.
    """

    kind = ARG_OPT if fields.ordered else ARG_NAMED_OPT
    arguments = [Argument(Var(field_name, type_), type_, None, kind) for field_name, type_ in fields.fields.items()]
    add_method_to_class(semanal, classdef, name, arguments, NoneType())


def _allow_overriding_base_class_attributes(info: TypeInfo, lvalue: NameExpr) -> None:
    """
    Graphene replaces a field declaration with a plain value on instances of the class, which shadows whatever the
    base classes have under that name. E.g. an `InputObjectType` is a `dict`, but graphene sets its fields as instance
    attributes, so a field called `values` is valid and `input.values` is the field's value, not `dict.values`. mypy
    would reject the declaration because the field's type isn't compatible with the base class's attribute, so tell
    it not to compare them.
    """

    if isinstance(lvalue.node, Var) and any(lvalue.name in base.names for base in info.mro[1:]):
        lvalue.node.allow_incompatible_override = True


class GraphenePlugin(Plugin):
    def __init__(self, options: Options) -> None:
        super().__init__(options)

        self._graphene_objects: Dict[str, Union[ObjectTypeInfo, InterfaceInfo]] = {}
        # Maps the fullname of a field attribute (e.g. `main.Thing.count`) to the type it has on instances at runtime
        self._field_attribute_types: Dict[str, Type] = {}

    def _collect_field_attribute_types(self, semanal: SemanticAnalyzerPluginInterface, classdef: ClassDef) -> None:
        for statement in classdef.defs.body:
            attribute_type = _get_field_attribute_type(semanal, statement)
            if attribute_type is not None:
                assert isinstance(statement, AssignmentStmt) and isinstance(statement.lvalues[0], NameExpr)
                lvalue = statement.lvalues[0]
                self._field_attribute_types[f'{classdef.info.fullname}.{lvalue.name}'] = attribute_type
                _allow_overriding_base_class_attributes(classdef.info, lvalue)

    def get_base_class_hook(self, fullname: str) -> Optional[Callable[[ClassDefContext], None]]:
        def collect_graphene_subclass(ctx: ClassDefContext) -> None:
            """
            Collect type information about graphene `ObjectType` child classes. This plugin is invoked
            during semantic analysis.
            """

            # Graphene unwraps resolvers from the class at runtime, so undecorated `resolve_*` methods
            # are written without `self`. Mark them as static so mypy doesn't report a missing `self`.
            # This is done before deferring so it happens as early as possible.
            _mark_undecorated_resolvers_static(ctx.cls)

            if not ctx.api.final_iteration:
                ctx.api.defer()
                return

            module = ctx.api.modules[ctx.cls.info.module_name]

            self._collect_field_attribute_types(ctx.api, ctx.cls)

            if _type_is_a(ctx.cls.info, GRAPHENE_OBJECTTYPE_NAME):
                self._graphene_objects[ctx.cls.info.fullname] = ObjectTypeInfo.for_classdef(ctx.api, ctx.cls)
            elif _type_is_a(ctx.cls.info, GRAPHENE_INTERFACE_NAME):
                self._graphene_objects[ctx.cls.info.fullname] = InterfaceInfo.for_classdef(ctx.api, ctx.cls)

            _add_constructor_methods(ctx.api, ctx.cls)

            # Here is the fun hack. We want to type-check our `ObjectType`s at type-checking time, but
            # the `get_base_class_hook` only runs at semantic analysis time and as of now there is no
            # classdef hook that runs at type-checking time. To work around this, we do two things:
            #
            # * First, we add a dummy attribute to the `ObjectType` child class (__graphene_plugin_noop__)
            # * Then, we add some statements to the module's AST that effectively do this:
            #   `cast(MyObjectType, None).__graphene_plugin_noop__`
            #
            # Because mypy has a `get_attribute_hook` plugin hook that is invoked during type-checking time
            # we now can rely on that hook to perform our type-checking of the `ObjectType`.
            _add_var_to_class(NOOP_ATTR_NAME, NoneType(), ctx.cls.info)
            _add_attr_access_to_module(module, ctx.cls.info, NOOP_ATTR_NAME)

        def collect_input_object_type_subclass(ctx: ClassDefContext) -> None:
            """
            Collect the runtime types of the fields of graphene `InputObjectType` child classes. Unlike `ObjectType`s
            these have no resolvers, so there is nothing to type-check.
            """

            if not ctx.api.final_iteration:
                ctx.api.defer()
                return

            self._collect_field_attribute_types(ctx.api, ctx.cls)

        def add_constructor_to_indirect_subclass(ctx: ClassDefContext) -> None:
            """
            `get_base_class_hook` is only invoked for the direct bases of a class, so this is used for the classes that
            inherit from some other `ObjectType`/`Interface` child class. They would otherwise keep the constructor
            that was generated for that class, which doesn't know about their own fields.
            """

            if not ctx.api.final_iteration:
                ctx.api.defer()
                return

            _add_constructor_methods(ctx.api, ctx.cls)

        if fullname in (GRAPHENE_OBJECTTYPE_NAME, GRAPHENE_INTERFACE_NAME):
            return collect_graphene_subclass

        if fullname == GRAPHENE_INPUTOBJECTTYPE_NAME:
            return collect_input_object_type_subclass

        symbol = self.lookup_fully_qualified(fullname)
        if (
            symbol is not None
            and isinstance(symbol.node, TypeInfo)
            and _type_is_a(symbol.node, (GRAPHENE_OBJECTTYPE_NAME, GRAPHENE_INTERFACE_NAME))
        ):
            return add_constructor_to_indirect_subclass

        if (
            symbol is not None
            and isinstance(symbol.node, TypeInfo)
            and _type_is_a(symbol.node, GRAPHENE_INPUTOBJECTTYPE_NAME)
        ):
            return collect_input_object_type_subclass

        return None

    def get_attribute_hook(self, fullname: str) -> Optional[Callable[[AttributeContext], Type]]:
        @state.strict_optional_set(True)
        def process_gql_schema(ctx: AttributeContext) -> Type:
            """
            Actually perform the type-checking logic for each graphene `ObjectType` child class.
            The plugin is invoked at type-checking time.
            """

            assert isinstance(ctx.type, Instance)
            object_info = self._graphene_objects[ctx.type.type.fullname]
            all_fields = object_info.all_fields if isinstance(object_info, ObjectTypeInfo) else object_info.fields

            # Check that resolver methods are annotated with the correct types
            for resolver in object_info.resolvers.values():
                gql_field = all_fields.get(resolver.field_name)

                if not gql_field:
                    if isinstance(object_info, InterfaceInfo) and resolver.field_name == 'type':
                        # This is not a field resolver. It is the special `Interface` resolver that determines which
                        # `ObjectType` to use at runtime.
                        continue

                    if isinstance(object_info, ObjectTypeInfo) and not object_info.interfaces_complete:
                        # Some interface couldn't be looked into, so the field may well be declared there
                        continue

                    ctx.api.fail(f'No field with name "{resolver.field_name}" defined', resolver.context)
                    continue

                # Check that the resolver's "previous" (first) argument has the correct type
                if not is_equivalent(resolver.previous_argument.type, object_info.runtime_type):
                    ctx.api.fail(
                        _get_type_mismatch_error_message(
                            resolver.previous_argument.name,
                            graphene_type=object_info.runtime_type,
                            resolver_type=resolver.previous_argument.type,
                        ),
                        resolver.previous_argument.context,
                    )
                    continue

                # Check that the resolver returns the correct type
                if not is_subtype(resolver.return_type, gql_field.type):
                    ctx.api.fail(
                        f'Resolver returns type {resolver.return_type}, expected type {gql_field.type}',
                        resolver.context,
                    )
                    continue

                for field_argument in gql_field.arguments.values():
                    resolver_argument = resolver.arguments.get(field_argument.name)

                    # Check that the resolver has an argument for each argument the `Field()` defines
                    if not resolver_argument:
                        ctx.api.fail(
                            f'Parameter "{field_argument.name}" of type {field_argument.type} is missing,'
                            ' but required in resolver definition',
                            resolver.context,
                        )
                        continue

                    # Check that the resolver's argument has the correct type annotation
                    if not is_equivalent(field_argument.type, resolver_argument.type):
                        ctx.api.fail(
                            _get_type_mismatch_error_message(
                                field_argument.name,
                                graphene_type=field_argument.type,
                                resolver_type=resolver_argument.type,
                            ),
                            resolver_argument.context,
                        )
                        continue

            # If no resolver function is defined, type-check the behavior of the graphene default resolver
            if isinstance(object_info, ObjectTypeInfo):
                # The default resolver doesn't apply to `Interface`s because the `ObjectType`s that implement them could
                # have resolvers for their fields.
                # TODO: Detect if any of an `Interface`'s `ObjectType`s do _not_ define their own resolver for this
                # field. In that case, we _do_ want to type-check the default resolver.
                fields_without_resolver_names = set(object_info.fields.keys()) - set(object_info.resolvers.keys())
                for name in fields_without_resolver_names:
                    gql_field = object_info.fields[name]
                    # Note: `analyze_member_access` will call `ctx.api.fail()` if the provided type doesn't have
                    # a member with the given name at all. So our code only needs to do the subtype check.
                    default_resolver_return_type = analyze_member_access(
                        gql_field.name,
                        object_info.runtime_type,
                        gql_field.context,
                        is_lvalue=False,
                        is_super=False,
                        is_operator=False,
                        original_type=object_info.runtime_type,
                        chk=cast(TypeChecker, ctx.api),
                    )
                    if not is_subtype(default_resolver_return_type, gql_field.type):
                        ctx.api.fail(
                            f'Field expects type {gql_field.type} but {object_info.runtime_type}.{gql_field.name} has '
                            f'type {default_resolver_return_type}',
                            gql_field.context,
                        )
                    continue

            return ctx.default_attr_type

        if fullname.endswith(NOOP_ATTR_NAME):
            return process_gql_schema

        field_attribute_type = self._field_attribute_types.get(fullname)
        if field_attribute_type is not None:

            def use_field_runtime_type(ctx: AttributeContext) -> Type:
                """
                Graphene replaces field declarations with plain values on instances. The stubs make such instance
                access `Any` (see `Field.__get__`), so replace that with the type we figured out. Class access (which
                still yields the field itself) and assignments are left alone.
                """

                if ctx.is_lvalue or not isinstance(get_proper_type(ctx.default_attr_type), AnyType):
                    return ctx.default_attr_type

                return field_attribute_type

            return use_field_runtime_type

        return None


def plugin(_: str) -> TypeOf[GraphenePlugin]:
    return GraphenePlugin

def patch_object_type() -> None:
    """
    Patches `graphene.ObjectType` and `graphene.Interface` to make them indexable at runtime. This is necessary for
    them to be generic at typechecking time.
    """
    # Lazily import graphene as it is actually an expensive thing to do and we don't want to slow down things at
    # type-checking time.
    from graphene import ObjectType, Interface  # pylint: disable=import-outside-toplevel

    def __getitem__(cls: TypeOf[Any], _: Any) -> TypeOf[Any]:
        return cls

    # `ObjectType` and `Interface` may or may not share a metaclass, depending on the graphene version.
    for graphene_type in (ObjectType, Interface):
        graphene_type_metaclass = type(graphene_type)
        graphene_type_metaclass.__getitem__ = __getitem__  # type: ignore

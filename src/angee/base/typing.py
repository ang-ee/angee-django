"""Mypy hooks for Angee contracts layered on django-compose and django-stubs."""

from __future__ import annotations

import sys
from collections.abc import Callable
from functools import partial

import django_yamlconf
from django.db import models
from django_compose.conf import setting_name
from django_compose.typing import CompositionContext, CompositionPlugin
from mypy.checker import TypeChecker
from mypy.join import join_types
from mypy.nodes import (
    ARG_NAMED_OPT,
    GDEF,
    Argument,
    Import,
    ImportFrom,
    MemberExpr,
    MypyFile,
    NameExpr,
    PlaceholderNode,
    SymbolTableNode,
    TypeInfo,
    Var,
)
from mypy.plugin import AttributeContext, ClassDefContext, DynamicClassDefContext
from mypy.plugins.common import add_method_to_class
from mypy.typeops import make_simplified_union
from mypy.types import AnyType, CallableType, Instance, NoneType, TypedDictType, TypeType, get_proper_type
from mypy.types import Type as MypyType
from mypy_django_plugin.lib import fullnames, helpers

from angee.base.fields.implementation import ImplClassField


class BaseCompositionContext(CompositionContext):
    """Recognize REBAC's injected base manager during native model projection."""

    def is_fallback_manager(self, manager: models.Manager[models.Model]) -> bool:
        from rebac.mixins import INJECTED_BASE_MANAGER

        return manager.name == INJECTED_BASE_MANAGER or super().is_fallback_manager(manager)


def _declared_types(type_: MypyType | None, setting: str) -> list[MypyType]:
    declaration = get_proper_type(type_)
    if not isinstance(declaration, TypedDictType):
        return []
    return [
        value_type
        for key, value_type in declaration.items.items()
        if "." not in key and setting_name(key) == setting
    ]


def _member_signature(
    api: TypeChecker, instance: MypyType, name: str, ctx: AttributeContext,
) -> MypyType:
    return helpers.analyze_member_access(
        name, instance, ctx.context, is_lvalue=False, is_super=False, is_operator=False,
        original_type=instance, chk=api,
    )


class BasePlugin(CompositionPlugin):
    """Teach mypy about typed autoconfig, selector methods and queryset contracts."""

    context_class = BaseCompositionContext
    default_settings_module: str | None = "angee.base.autoconfig"

    def get_additional_deps(self, file: MypyFile) -> list[tuple[int, str, int]]:
        deps = super().get_additional_deps(file)
        uses_settings = any(
            isinstance(item, ImportFrom) and item.id == "django.conf"
            or isinstance(item, Import) and any(name == "django.conf" for name, _ in item.ids)
            for item in file.imports
        )
        if not uses_settings:
            return deps
        modules = {
            name for config in self.django_context.apps_registry.get_app_configs()
            if (name := f"{config.name}.autoconfig") in sys.modules
        }
        if self.default_settings_module is not None and self.django_context.composed:
            modules.add(self.default_settings_module)
        return deps + [self._new_dependency(module) for module in sorted(modules) if module != file.fullname]

    def get_attribute_hook(self, fullname: str) -> Callable[[AttributeContext], MypyType] | None:
        native = super().get_attribute_hook(fullname)
        if native is not None and fullname.rpartition(".")[0] == fullnames.DUMMY_SETTINGS_BASE_CLASS:
            return partial(self._setting_type, native=native)
        return native

    def _setting_type(
        self, ctx: AttributeContext, *, native: Callable[[AttributeContext], MypyType],
    ) -> MypyType:
        if not isinstance(ctx.context, MemberExpr):
            return native(ctx)
        name = ctx.context.name
        modules = helpers.get_typechecker_api(ctx).modules
        project = modules.get(self.django_context.django_settings_module)
        if project is not None and name in project.names:
            return native(ctx)

        provenance = django_yamlconf.get_attr_info(name, self.django_context.settings)
        sources = tuple(dict.fromkeys(
            source for source in (
                provenance.get("source"), *(item[1] for item in provenance.get("history", ())),
            ) if isinstance(source, str)
        )) if provenance else ()
        if not sources and self.default_settings_module is not None and self.django_context.composed:
            default = modules.get(self.default_settings_module)
            if default is not None:
                symbol = default.names.get(name)
                if symbol is not None and symbol.type is not None and not isinstance(get_proper_type(symbol.type), AnyType):
                    return symbol.type
                sources = (default.fullname,)

        inferred: MypyType | None = None
        for source in sources:
            module = modules.get(source)
            if module is None:
                continue
            declared = module.names.get("SETTINGS")
            candidates = _declared_types(declared.type, name) if declared is not None else []
            if not candidates:
                derived = module.names.get("settings")
                signature = get_proper_type(derived.type) if derived is not None else None
                if isinstance(signature, CallableType):
                    result = get_proper_type(signature.ret_type)
                    candidates = _declared_types(result, name)
                    if (
                        isinstance(result, Instance)
                        and result.type.fullname == "builtins.dict"
                        and len(result.args) == 2
                        and source == sources[0]
                        and not isinstance(get_proper_type(result.args[1]), AnyType)
                    ):
                        candidates.append(result.args[1])
            for candidate in candidates:
                inferred = candidate if inferred is None else join_types(inferred, candidate)
        return native(ctx) if inferred is None else inferred

    def get_base_class_hook(self, fullname: str) -> Callable[[ClassDefContext], None] | None:
        native = super().get_base_class_hook(fullname)
        return None if native is None else partial(self._selector_methods, native=native)

    def _selector_methods(self, ctx: ClassDefContext, *, native: Callable[[ClassDefContext], None]) -> None:
        native(ctx)
        model = self.django_context.get_model_class_by_fullname(ctx.cls.fullname)
        if model is None:
            return
        for field in self.django_context.get_model_fields(model):
            if not isinstance(field, ImplClassField):
                continue
            fullname = helpers.get_class_fullname(field.base_class)
            implementation = self._complete_typeinfo(fullname)
            if implementation is None:
                if ctx.api.final_iteration:
                    ctx.api.fail(f"Unavailable implementation base {fullname}", ctx.cls)
                else:
                    ctx.api.defer()
                continue
            optional_string = make_simplified_union([ctx.api.named_type("builtins.str"), NoneType()])
            add_method_to_class(
                ctx.api, ctx.cls, name=f"get_{field.name}_impl",
                args=[Argument(Var("default", optional_string), optional_string, NameExpr("None"), ARG_NAMED_OPT)],
                return_type=TypeType.make_normalized(Instance(implementation, [])),
            )

    def _complete_typeinfo(self, fullname: str) -> TypeInfo | None:
        symbol = self.lookup_fully_qualified(fullname)
        if symbol is not None and isinstance(symbol.node, TypeInfo) and symbol.node.mro:
            return symbol.node
        return None

    def _declaring_method(self, fullname: str) -> str | None:
        owner, _, name = fullname.rpartition(".")
        info = self._get_typeinfo_or_none(owner)
        symbol = info.get(name) if info is not None else None
        return symbol.node.fullname if symbol is not None and symbol.node is not None else None

    def get_class_attribute_hook(self, fullname: str) -> Callable[[AttributeContext], MypyType] | None:
        if fullname.endswith(".system_queryset") and (
            self._declaring_method(fullname) == "angee.base.models.persistence.PersistenceMixin.system_queryset"
        ):
            return self._system_queryset
        return super().get_class_attribute_hook(fullname)

    def _system_queryset(self, ctx: AttributeContext) -> MypyType:
        signature = get_proper_type(ctx.default_attr_type)
        if isinstance(signature, CallableType):
            api = helpers.get_typechecker_api(ctx)
            bound = _member_signature(api, ctx.type, "_base_manager", ctx)
            queryset = get_proper_type(_member_signature(api, bound, "get_queryset", ctx))
            if isinstance(queryset, CallableType):
                result = get_proper_type(queryset.ret_type)
                if isinstance(result, Instance) and result.type.has_base(fullnames.QUERYSET_CLASS_FULLNAME):
                    return signature.copy_modified(ret_type=queryset.ret_type)
        return ctx.default_attr_type

    def get_dynamic_class_hook(self, fullname: str) -> Callable[[DynamicClassDefContext], None] | None:
        if fullname == "angee.base.models.roles.role_anchor":
            return self._role_anchor
        return super().get_dynamic_class_hook(fullname)

    def _role_anchor(self, ctx: DynamicClassDefContext) -> None:
        api = helpers.get_semanal_api(ctx)
        existing = api.lookup_current_scope(ctx.name)
        if existing is not None and isinstance(existing.node, TypeInfo):
            return
        base = self._complete_typeinfo("angee.base.models.base.AngeeModel")
        if base is not None:
            info = ctx.api.basic_new_typeinfo(ctx.name, Instance(base, []), ctx.call.line)
            info.metaclass_type = base.metaclass_type
            ctx.api.add_symbol_table_node(ctx.name, SymbolTableNode(GDEF, info))
        elif ctx.api.final_iteration:
            ctx.api.fail("role_anchor requires the AngeeModel typing contract", ctx.call)
        else:
            if existing is None or not isinstance(existing.node, PlaceholderNode):
                placeholder = PlaceholderNode(api.qualified_name(ctx.name), ctx.call, ctx.call.line, becomes_typeinfo=True)
                ctx.api.add_symbol_table_node(ctx.name, SymbolTableNode(GDEF, placeholder))
            ctx.api.defer()


def plugin(version: str) -> type[BasePlugin]:
    """Load the foundation extension through mypy's plugin entry point."""

    return BasePlugin

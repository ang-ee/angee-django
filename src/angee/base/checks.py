"""Django system checks for Angee's runtime contracts."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from inspect import getattr_static

from django.apps import AppConfig, apps
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.core import checks
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import connections, models
from django.db.models.functions import Cast
from rebac.resources import model_resource_type
from rebac.schema import (
    Definition,
    FieldBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    Permission,
    PermNil,
    PermRef,
    Relation,
    Schema,
)
from rebac.schema.parser import parse_zed
from rebac.schema.rendering import render_zed
from rebac.schema.walker import find_permission

from angee.base.fields.implementation import ImplClassField
from angee.base.identity import public_data_id_field
from angee.base.managers import AngeeManager
from angee.base.models.base import AngeeModel
from angee.base.models.merge import MERGE_REASON, MergeableMixin
from angee.base.models.ownership import OwnerMixin
from angee.base.models.parent_access import ParentAccessMixin
from angee.base.models.refs import RecordRefMixin
from angee.base.models.transitions import StateTransitions
from angee.base.origins import public_origin
from angee.base.permissions import (
    composed_rebac_schema,
    declared_rebac_definition,
    declared_rebac_schema,
    declared_schema_path,
    effective_rebac_definition,
)
from angee.base.refs import generic_pointer_model

CLOSED_PERMISSIONS = frozenset({"read", "comment", "write", "manage", "create", "delete", "share"})


def check_reference_permissions(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """E058: reference allow-lists name effective, non-write permissions only.

    Use the complete composed declaration, including every installed donor.
    Django also runs model checks before migration tables exist. Stored policy
    overrides are validated by runtime admission, not this declaration check.
    """
    del kwargs
    schema = composed_rebac_schema()
    findings: list[checks.CheckMessage] = []
    for config in app_configs if app_configs is not None else apps.get_app_configs():
        for model in config.get_models():
            if not issubclass(model, AngeeModel) or generic_pointer_model(model) is not model:
                continue
            try:
                model.validate_reference_permissions(schema=schema)
            except ValidationError as error:
                findings.append(checks.Error(str(error), obj=model, id="angee.E058"))
    return findings


def check_merge_moves(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """Require every column a record merge moves to admit the merge's write.

    The moved references are the fold's own (:meth:`MergeableMixin.moved_references`),
    and the merging model answers for each (:meth:`MergeableMixin.move_refusals`), so
    a column the merge would re-point against its owners' declared rules (a closed
    collection, a tree's scope or parent, an audited system update, a system
    field, a binding or an immutable identity) fails here instead of refusing
    every merge of a record it names; so does a ``UNITE`` move a model cannot
    make (no single unique set, no merge to fold pairs, or retired pair rows
    left on a merged record the merge drops). A reference its
    model's ``merge_contract`` owns by name (``merge_contract_references``) is
    that contract's to move.
    """

    del kwargs
    configs = apps.get_app_configs() if app_configs is None else app_configs
    refused: dict[tuple[str, str], tuple[type, str, str]] = {}
    for config in sorted(configs, key=lambda config: config.label):
        for model in sorted(config.get_models(), key=lambda model: model._meta.label):
            if not issubclass(model, MergeableMixin):
                continue
            for reference in model.moved_references():
                pointing = reference.model
                # A reference its model's contract owns by name is moved by that owner.
                if reference.contract_owned:
                    continue
                for name, refusal in model.move_refusals(reference).items():
                    refused.setdefault((pointing._meta.label, name), (pointing, model._meta.label, refusal))
    return [
        checks.Error(
            f"{label}.{name} moves in {merger} merges, but its write rules refuse it: {refusal}",
            hint=(
                f"When the row follows its record, admit {MERGE_REASON!r} for the column (binding_move_reasons, "
                "immutable_write_reasons, system_write_reasons or system_field_reasons) or move it through "
                "the model's merge_contract (merge_contract_references); declare it UNITE in merge_policies "
                "when rows of one key on both sides are one record, KEEP when it is history, or BLOCK when its "
                "owner must decide first."
            ),
            obj=pointing,
            id="angee.E061",
        )
        for (label, name), (pointing, merger, refusal) in sorted(refused.items())
    ]


def check_parent_record_refs(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """Require a lifecycle owner for generic parents, or the owner of a bound copy."""

    del kwargs
    findings: list[checks.CheckMessage] = []
    for config in app_configs if app_configs is not None else apps.get_app_configs():
        for model in config.get_models():
            if not issubclass(model, ParentAccessMixin):
                continue
            try:
                pointer = model._meta.get_field(model.parent_field)
            except FieldDoesNotExist:
                continue
            if not isinstance(pointer, GenericForeignKey):
                continue
            if model.parent_copy_source():
                continue
            if issubclass(model, RecordRefMixin) and model.record_ref_name == model.parent_field:
                continue
            findings.append(checks.Error(
                f"{model._meta.label}.{model.parent_field} has no declared record-reference lifecycle.",
                hint="Declare RecordRefMixin.record_ref_name on this pointer, or name its bound copy source.",
                obj=model, id="angee.E057",
            ))
    return findings


def closed_permission_name(name: str) -> bool:
    """Closed verbs allow their qualified subpermissions and field gates."""

    verb, separator, qualifier = name.partition("__")
    return verb in CLOSED_PERMISSIONS and (not separator or bool(qualifier))


def check_parent_permissions(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Require closed permission names on parent access models."""

    del kwargs
    models_by_type = {
        model_resource_type(model): model for model in apps.get_models() if model_resource_type(model)
    }
    errors: list[checks.CheckMessage] = []
    for config in app_configs or apps.get_app_configs():
        schema = declared_rebac_schema(config)
        if schema is None:
            continue
        for definition in schema.definitions:
            model = models_by_type.get(definition.resource_type)
            if model is None or not issubclass(model, ParentAccessMixin):
                continue
            for permission in definition.permissions:
                if not closed_permission_name(permission.name):
                    errors.append(checks.Error(
                        f"{definition.resource_type}#{permission.name} is not a closed permission name.",
                        hint="Use a closed verb or <closed verb>__<qualifier>.",
                        obj=model, id="angee.E055",
                    ))
    return errors


def _expanded_permission(definition: Definition, expression: PermExpr, seen: frozenset[str] = frozenset()) -> PermExpr:
    """Preserve operators that native permission_sources intentionally flattens.

    Dependency reachability alone cannot prove union-arm equivalence: a relation
    inside an intersection or on an exclusion's right side is not a granting arm.
    """

    if isinstance(expression, PermRef) and (permission := find_permission(definition, expression.name)) is not None:
        if expression.name in seen:
            raise ValueError(f"recursive permission {definition.resource_type}#{expression.name}")
        return _expanded_permission(definition, permission.expression, seen | {expression.name})
    if isinstance(expression, PermBinOp):
        return PermBinOp(
            expression.op,
            _expanded_permission(definition, expression.left, seen),
            _expanded_permission(definition, expression.right, seen),
        )
    return expression


def _union_leaves(expression: PermExpr) -> frozenset[PermExpr]:
    """Expand unions through exclusions without dropping their denying operand."""

    if isinstance(expression, PermNil):
        return frozenset()
    if isinstance(expression, PermBinOp) and expression.op == "+":
        return _union_leaves(expression.left) | _union_leaves(expression.right)
    if isinstance(expression, PermBinOp) and expression.op == "-":
        # (A + B) - C = (A - C) + (B - C); (A - C) - C = A - C.
        return frozenset(
            arm
            if isinstance(arm, PermBinOp) and arm.op == "-" and arm.right == expression.right
            else PermBinOp("-", arm, expression.right)
            for arm in _union_leaves(expression.left)
        )
    return frozenset({expression})


def _parent_covers_arrow(
    parent_relations: Mapping[str, Relation],
    schema: Schema,
    expression: PermExpr,
    permission: str | None,
    *,
    seen: frozenset[tuple[str, str, str]] = frozenset(),
) -> bool:
    """Prove the arrow implies the mapped parent permission, never the reverse."""

    if not isinstance(expression, PermArrow) or permission is None:
        return False
    relation = parent_relations.get(expression.via)
    if relation is None:
        return False
    if expression.target == permission:
        return True
    for subject in relation.allowed_subjects:
        target = schema.get_definition(subject.type)
        implication = (subject.type, expression.target, permission)
        if target is None or implication in seen:
            return False
        target_relations = {relation.name: relation for relation in target.relations}
        admitting = _union_leaves(_expanded_permission(target, PermRef(permission)))
        if not all(
            _parent_arm_covered(target_relations, schema, arm, admitting, seen=seen | {implication})
            for arm in _union_leaves(_expanded_permission(target, PermRef(expression.target)))
        ):
            return False
    return bool(relation.allowed_subjects)


def _parent_arm_covered(
    parent_relations: Mapping[str, Relation],
    schema: Schema,
    expression: PermExpr,
    arms: Collection[PermExpr],
    *,
    seen: frozenset[tuple[str, str, str]] = frozenset(),
) -> bool:
    """Prove this union arm implies one of the other admission's arms."""

    if expression in arms or isinstance(expression, PermNil):
        return True
    if isinstance(expression, PermArrow):
        return any(
            isinstance(arm, PermArrow)
            and arm.via == expression.via
            and _parent_covers_arrow(parent_relations, schema, expression, arm.target, seen=seen)
            for arm in arms
        )
    if isinstance(expression, PermBinOp) and expression.op == "&":
        return PermBinOp("&", expression.right, expression.left) in arms or any(
            _parent_arm_covered(parent_relations, schema, operand, arms, seen=seen)
            for operand in (expression.left, expression.right)
        )
    return False


def check_parent_permission_drift(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """E056: the composed policy must agree with parent + direct + conditional admission.

    Every mapped verb must be declared. Expand local aliases and unions, ignoring
    nil. Every policy arm must be covered by the runtime decomposition and every
    direct, parent and conditional arm must be covered by the policy.
    Parent arrows use target-permission inclusion;
    intersections may be bounded by an admitting operand or match a conditional.
    Compounds in the direct twin are evaluated natively. Filtered parent bindings
    and unproved shapes fail closed.
    Read the effective composed policy, including contributions from every installed app,
    even for a selected model app.
    No policy backend or database is consulted and no active schema is replaced.

    Bounded-only models cannot map direct or conditional arms. Their parent-only
    mappings are exempt from static coverage only with unchanged runtime guards:
    uses_parent_permission and bounded_parent_permission_matches retain native
    admission when the effective policy changes or parent equivalence is unproved.
    """

    del kwargs
    schemas = [schema for config in apps.get_app_configs() if (schema := declared_rebac_schema(config)) is not None]
    schema = Schema(definitions=[definition for schema in schemas for definition in schema.definitions])
    selected = (
        apps.get_models() if app_configs is None else [model for config in app_configs for model in config.get_models()]
    )
    errors: list[checks.CheckMessage] = []
    for model in sorted(selected, key=lambda candidate: candidate._meta.label):
        if model._meta.abstract or not issubclass(model, ParentAccessMixin):
            continue
        guarded_bounded = model.parent_bounded_only and all(
            getattr_static(model, name) is getattr_static(ParentAccessMixin, name)
            for name in ("uses_parent_permission", "bounded_parent_permission_matches")
        )
        definition = effective_rebac_definition(model, schema=schema)
        parent_relations = {
            relation.name: relation
            for relation in (definition.relations if definition is not None else ())
            if isinstance(relation.backing, FieldBinding) and relation.backing.path == model.parent_field
        }
        verbs = set(model.parent_permissions) | set(model.direct_permissions) | set(model.conditional_permissions)
        for verb in sorted(verbs):
            if definition is None or find_permission(definition, verb) is None:
                errors.append(
                    checks.Error(
                        f"{model_resource_type(model)}#{verb}: "
                        "mapped parent verb is not declared in the composed policy.",
                        hint="Remove the mapping or declare the permission to match the intended policy.",
                        obj=model,
                        id="angee.E056",
                    )
                )
                continue
            if model.parent_bounded_only and (
                verb in model.direct_permissions or verb in model.conditional_permissions
            ):
                errors.append(
                    checks.Error(
                        f"{definition.resource_type}#{verb}: bounded-only models cannot use direct_permissions "
                        "or conditional_permissions mappings.",
                        hint="Remove these mappings; the bounded runtime guard proves only the parent permission.",
                        obj=model,
                        id="angee.E056",
                    )
                )
                continue
            if guarded_bounded:
                continue
            direct_name = model.direct_permissions.get(verb)
            try:
                parent_permission = model.parent_permissions.get(verb)
                conditional = model.conditional_permissions.get(verb)
                if parent_permission or conditional:
                    for relation in parent_relations.values():
                        if isinstance(relation.backing, FieldBinding) and relation.backing.filters:
                            raise ValueError(f"filtered parent relation {relation.name} is checked without its filters")
                full = _union_leaves(_expanded_permission(definition, PermRef(verb)))
                direct = (
                    _union_leaves(_expanded_permission(definition, PermRef(direct_name)))
                    if direct_name
                    else frozenset()
                )
                parent = (
                    frozenset(PermArrow(via, parent_permission) for via in parent_relations)
                    if parent_permission
                    else frozenset()
                )
                conditional_arms = (
                    frozenset(
                        PermBinOp(
                            "&",
                            _expanded_permission(definition, PermRef(conditional[1])),
                            PermArrow(via, conditional[0]),
                        )
                        for via in parent_relations
                    )
                    if conditional
                    else frozenset()
                )
                decomposition = direct | parent | conditional_arms
                missing = {arm for arm in full if not _parent_arm_covered(parent_relations, schema, arm, decomposition)}
                extra = {arm for arm in decomposition if not _parent_arm_covered(parent_relations, schema, arm, full)}
            except ValueError as error:
                errors.append(
                    checks.Error(
                        f"{definition.resource_type}#{verb}: cannot prove parent decomposition: {error}.",
                        obj=model,
                        id="angee.E056",
                    )
                )
                continue
            for arms, problem, hint in (
                (
                    {arm for arm in missing if not isinstance(arm, PermBinOp)},
                    "is narrower than the policy; missing arms",
                    f"extend `{direct_name or verb + '__direct'}` with the same arm and map it in direct_permissions.",
                ),
                (
                    extra & direct,
                    "could not prove direct admission is within the policy; extra direct arms",
                    "Remove the extra direct arm or extend the full permission with the same arm.",
                ),
                (
                    extra & parent,
                    "could not prove parent admission is within the policy; extra parent arms",
                    "Align parent_permissions with a granting arm for every parent relation.",
                ),
                (
                    extra & conditional_arms,
                    "could not prove conditional admission is within the policy; extra conditional arms",
                    "Align conditional_permissions with a granting arm for every parent relation.",
                ),
                (
                    {arm for arm in missing if isinstance(arm, PermBinOp)},
                    "cannot cover these intersection/exclusion expressions",
                    "Use a parent-bounded intersection, conditional_permissions, "
                    "or the same compound in the direct permission.",
                ),
            ):
                if arms:
                    # Native Zed rendering keeps diagnostics unambiguous without a second expression printer.
                    rendered = render_zed(
                        Schema(
                            definitions=[
                                Definition(
                                    definition.resource_type,
                                    (),
                                    tuple(Permission(verb, arm) for arm in sorted(arms, key=repr)),
                                )
                            ]
                        )
                    )
                    errors.append(
                        checks.Error(
                            f"{definition.resource_type}#{verb}: parent decomposition {problem}:\n{rendered.strip()}",
                            hint=hint,
                            obj=model,
                            id="angee.E056",
                        )
                    )
    return errors


def check_database_routers(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Refuse routers and aliases beyond ``default``: Angee runs on one database.

    Owners open bare transactions and commit hooks on ``default``; a router
    would place rows outside them, or permission reads on a replica.
    """

    del app_configs, kwargs
    if not settings.DATABASE_ROUTERS and set(settings.DATABASES) == {"default"}:
        return []
    return [
        checks.Error(
            "Angee requires only DATABASES['default'] and empty DATABASE_ROUTERS; "
            f"found aliases {sorted(settings.DATABASES)!r} and routers {settings.DATABASE_ROUTERS!r}.",
            hint="Remove additional database aliases and routers; Angee uses Django's default database.",
            id="angee.E050",
        )
    ]


def check_public_origin(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Report an ``ANGEE_PUBLIC_ORIGIN`` that is set but is not a valid public origin.

    Such a value is neither trusted for CSRF nor used to build links.
    """

    del app_configs, kwargs
    value = getattr(settings, "ANGEE_PUBLIC_ORIGIN", "")
    if not value or public_origin(value, debug=settings.DEBUG) is not None:
        return []
    return [
        checks.Error(
            f"ANGEE_PUBLIC_ORIGIN {value!r} is not a valid public origin.",
            hint="Use https://host[:port] (http only with DEBUG), without user info, a wildcard or a path.",
            id="angee.E051",
        )
    ]


def check_sqid_prefixes(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """E060: every model's public-id prefix names that model alone.

    A public id is its model's ``sqid_prefix`` and its encoded primary key
    (``SqidMixin``), so two models sharing a prefix mint the same id for rows of
    either, and a prefix that begins another reads the other's ids as its own.
    Each prefix belongs to the model that owns its ``sqid`` column: an MTI child
    or a proxy declaring none reads its concrete parent's, the same row's id,
    and shares the prefix by construction. The models judged together are every
    installed one, or the selected apps' with ``app_configs``, as Django's own
    ``db_table`` check (``models.E028``) judges them.
    """

    del kwargs
    selected = (
        apps.get_models() if app_configs is None
        else [model for config in app_configs for model in config.get_models()]
    )
    owners: dict[str, dict[str, type[models.Model]]] = {}
    for model in selected:
        field = public_data_id_field(model)
        if field is not None and field.prefix:
            owners.setdefault(field.prefix, {})[field.model._meta.label] = field.model
    declared = {prefix: [named[label] for label in sorted(named)] for prefix, named in sorted(owners.items())}

    def labels(prefix: str) -> str:
        return ", ".join(model._meta.label for model in declared[prefix])

    errors: list[checks.CheckMessage] = []
    for prefix, models_ in declared.items():
        if len(models_) > 1:
            errors.append(checks.Error(
                f"Sqid prefix {prefix!r} is declared by {labels(prefix)}.",
                hint="Give each model its own sqid_prefix: a public id names one model.",
                obj=models_[-1],
                id="angee.E060",
            ))
        errors.extend(
            checks.Error(
                f"Sqid prefix {prefix!r} ({labels(prefix)}) begins {longer!r} ({labels(longer)}).",
                hint="Give each model a sqid_prefix no other prefix begins: a public id names one model.",
                obj=declared[longer][-1],
                id="angee.E060",
            )
            for longer in declared
            if longer != prefix and longer.startswith(prefix)
        )
    return errors


def check_display_fields(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """E066: a model's ``Meta.rebac_display_fields`` name its own columns, never a relation,
    every column its default manager filters, and every transition-guarded state.

    A row REBAC delivers as a display row, joined or on a to-one prefetch level, shows
    its declared display fields and never a related row through them
    (``ReferenceDisplayRead``), so a declared relation would always read null. A name
    that is no field of the model is REBAC's own declaration error.

    REBAC refuses a to-one prefetch level that filters a column its display rows hide,
    and a level built on the default manager filters what
    ``AngeeManager.filtered_fields`` names (a trashable model's ``is_trashed``), so
    without them every such level, every ``actor_scoped_to_one`` among them, raises
    ``PermissionDenied``. On such a level the column shows nothing more, since the
    level delivers only rows the filter keeps; a joined reference
    (``rebac_select_related``) does not apply the default manager, so it shows the
    column of a row the reader may not read: whether that row is trashed.

    REBAC hides a display row's other columns by assigning them ``None``, which a
    field ``StateTransitions`` guards refuses on a loaded row
    (``TransitionNotAllowed``), joined or prefetched; such a model declares the
    guarded state a display field, or declares none. Declaring the state does not
    help one a ``read__<state>`` gate also guards: REBAC hides a gated field on a
    display row whatever the declaration, so such a model declares none.
    """

    del kwargs
    selected = (
        apps.get_models() if app_configs is None
        else [model for config in app_configs for model in config.get_models()]
    )
    errors: list[checks.CheckMessage] = []
    for model in selected:
        declared = tuple(getattr(model._meta, "rebac_display_fields", ()) or ())
        for name in declared:
            try:
                field = model._meta.get_field(name)
            except FieldDoesNotExist:
                continue
            if field.is_relation:
                errors.append(checks.Error(
                    f"{model._meta.label} declares the relation {name!r} as a display field.",
                    hint="Declare the related model's own display fields: a reference never shows a related row.",
                    obj=model,
                    id="angee.E066",
                ))
        manager = model._default_manager
        filtered = manager.filtered_fields() if declared and isinstance(manager, AngeeManager) else frozenset()
        missing = ", ".join(repr(name) for name in sorted(filtered - set(declared)))
        if missing:
            errors.append(checks.Error(
                f"{model._meta.label} declares display fields without {missing}, which its default manager filters.",
                hint=(
                    f"Add {missing} to rebac_display_fields: REBAC refuses a to-one prefetch level that filters a "
                    "column its display rows hide. A joined reference to a row the reader may not read then shows "
                    "it, such as whether that row is trashed."
                ),
                obj=model,
                id="angee.E066",
            ))
        guarded = StateTransitions.get_field_names(model) if declared else frozenset()
        unshown = ", ".join(repr(name) for name in sorted(guarded - set(declared)))
        if unshown:
            errors.append(checks.Error(
                f"{model._meta.label} declares display fields without {unshown}, which StateTransitions guards.",
                hint=(
                    f"Declare {unshown} a display field, or declare no display fields: REBAC hides a display row's "
                    "other columns by assigning None, which the transition guard refuses on a loaded row "
                    "(TransitionNotAllowed)."
                ),
                obj=model,
                id="angee.E066",
            ))
    return errors


def stored_rows_current(alias: str, *read: type[models.Model]) -> bool:
    """Whether every table and column these models read is already in the database.

    Database checks also run at the start of ``migrate``, while the database is
    still the previous release's. A check that reads whole rows passes over a
    model whose pending migrations have yet to create its table or add a column:
    nothing is stored there under this release. ``check --database`` after the
    migration reads them.
    """

    connection = connections[alias]
    tables = set(connection.introspection.table_names())
    columns: dict[str, set[str]] = {}
    with connection.cursor() as cursor:
        for model in read:
            for field in model._meta.concrete_fields:
                table = field.model._meta.db_table
                if table not in tables:
                    return False
                if table not in columns:
                    described = connection.introspection.get_table_description(cursor, table)
                    columns[table] = {column.name for column in described}
                if field.column not in columns[table]:
                    return False
    return True


def check_stored_impl_keys(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Name the stored rows whose implementation key nothing registers.

    A row stores the key of the implementation it selected, and the class behind
    a key comes from a setting that addons contribute to. When the addon that
    contributed a key is no longer installed, or the key moved to an addon the
    host has not installed, the rows that name it are stranded: nothing resolves
    them, and the first use of one fails. This reads the ``ImplClassField``
    columns of the selected apps' concrete models (every installed app's when
    none is selected), so it is registered under ``Tags.database``: it runs with
    ``check --database`` and at the start of ``migrate``, never in a plain
    ``check``. At the start of ``migrate`` the database is still the previous
    release's, so a table or a column the pending migrations have yet to add is
    passed over: nothing is stored there. ``ANGEE_IMPL_KEY_REMEDIES`` maps a
    registry setting and a key to what an operator does about it.
    """

    del kwargs
    remedies: Mapping[str, Mapping[str, str]] = getattr(settings, "ANGEE_IMPL_KEY_REMEDIES", {})
    selected = (
        apps.get_models() if app_configs is None
        else [model for config in app_configs for model in config.get_models()]
    )
    errors: list[checks.CheckMessage] = []
    for alias in databases or ():
        connection = connections[alias]
        tables = set(connection.introspection.table_names())
        for model in sorted(selected, key=lambda candidate: candidate._meta.label):
            options = model._meta
            if options.proxy or not options.managed or options.db_table not in tables:
                continue
            keyed = [
                field for field in options.local_concrete_fields
                if isinstance(field, ImplClassField) and field.base_class is not None
            ]
            if not keyed:
                continue
            with connection.cursor() as cursor:
                described = connection.introspection.get_table_description(cursor, options.db_table)
            columns = {column.name for column in described}
            for field in keyed:
                if field.column not in columns:
                    continue
                # Read the column as stored text: the field reads an empty key as none.
                stranded = (
                    model._base_manager.using(alias)
                    .annotate(stored_key=Cast(field.attname, models.CharField()))
                    .exclude(stored_key__isnull=True)
                    .exclude(stored_key__in=("", *field.registered_keys()))
                    .values_list("stored_key")
                    .annotate(rows=models.Count("pk"))
                    .order_by("stored_key")
                )
                for key, rows in stranded:
                    errors.append(
                        checks.Error(
                            f"{options.label}.{field.name}: {rows} row(s) store the implementation key {key!r}, "
                            f"which {field.registry_setting} does not register.",
                            hint=remedies.get(field.registry_setting, {}).get(key)
                            or "Install the addon that registers this key, or move these rows to a registered one.",
                            obj=model,
                            id="angee.E052",
                        )
                    )
    return errors


def check_rebac_caveats(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Keep framework read scopes independent of request caveat context."""

    del kwargs
    configs = apps.get_app_configs() if app_configs is None else app_configs
    errors: list[checks.CheckMessage] = []
    for config in sorted(configs, key=lambda config: config.name):
        schema = declared_rebac_schema(config)
        if schema is None:
            continue
        for definition in sorted(schema.definitions, key=lambda definition: definition.resource_type):
            for relation in sorted(definition.relations, key=lambda relation: relation.name):
                if any(subject.with_caveat for subject in relation.allowed_subjects):
                    errors.append(
                        checks.Error(
                            f"{config.name}: {definition.resource_type}#{relation.name} declares a caveated subject.",
                            hint="Use live field-backed relations; actor-scoped querysets have no caveat context.",
                            obj=config,
                            id="angee.E024",
                        )
                    )
    return errors


def _sealed_expressions(schema: Schema, seals: Mapping[str, Collection[str]]) -> dict[str, PermExpr]:
    return {
        f"{resource_type}#{permission.name}": permission.expression
        for resource_type, names in seals.items()
        if (definition := schema.get_definition(resource_type)) is not None
        for permission in definition.permissions
        if permission.name in names
    }


def check_sealed_permissions(
    app_label: str,
    seals: Mapping[str, Collection[str]],
    check_id: str,
    hint: str,
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Keep the permissions an owner seals exactly as its own declaration states them.

    ``seals`` maps resource types of ``app_label``'s ``permissions.zed`` to the
    permissions no fragment extends. A composed schema whose sealed expression
    differs from the declaration's was changed by a fragment, which then reaches
    that permission alone. ``hint`` is the seal's own remedy, which a refused
    fragment's error carries: the extension points its owner offers instead. An
    owner without its declaration, or a seal on a permission the declaration
    does not state, is reported as well; the check reports and never raises.
    Owners register it once, bound with ``functools.partial``, under the
    security tag.
    """

    del kwargs
    try:
        owner: AppConfig | None = apps.get_app_config(app_label)
    except LookupError:
        owner = None
    declaration = declared_schema_path(owner) if owner is not None else None
    sealed = sorted(f"{resource_type}#{name}" for resource_type, names in seals.items() for name in names)
    if owner is None or declaration is None:
        return [checks.Error(
            f"{app_label} declares no permissions schema, so {', '.join(sealed)} have no declaration to compare.",
            hint=f"Restore {app_label}'s permissions.zed.",
            obj=owner,
            id=check_id,
        )]
    declared = _sealed_expressions(parse_zed(declaration.read_text(encoding="utf-8")), seals)
    if undeclared := [name for name in sealed if name not in declared]:
        return [checks.Error(
            f"{owner.name} seals {', '.join(undeclared)}, which its permissions.zed does not declare.",
            hint="Seal only permissions the owner's own declaration states.",
            obj=owner,
            id=check_id,
        )]
    configs = apps.get_app_configs() if app_configs is None else app_configs
    errors: list[checks.CheckMessage] = []
    for config in sorted(configs, key=lambda config: config.name):
        schema = declared_rebac_schema(config)
        if schema is None:
            continue
        changed = sorted(
            name for name, expression in _sealed_expressions(schema, seals).items() if expression != declared[name]
        )
        if changed:
            extended_by = schema.headers.get("rebac_extended_by", "")
            errors.append(
                checks.Error(
                    f"{config.name}: {', '.join(changed)} differ from {owner.name}'s declaration "
                    f"(extended by {extended_by or 'no fragment'}).",
                    hint=hint,
                    obj=config,
                    id=check_id,
                )
            )
    return errors


def check_ownership(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Require OwnerMixin for a policy backed by the transferable owner column.

    A policy may also call a live account fact or a domain user relation its
    owner. Native REBAC checks validate those attribute and field backings.
    """

    del kwargs
    models = (
        apps.get_models() if app_configs is None else (model for config in app_configs for model in config.get_models())
    )
    errors: list[checks.CheckMessage] = []
    for model in models:
        definition = declared_rebac_definition(model)
        owner_relation = (
            next((relation for relation in definition.relations if relation.name == "owner"), None)
            if definition is not None
            else None
        )
        if (
            owner_relation is not None
            and owner_relation.backing == FieldBinding(path="owner")
            and not issubclass(model, OwnerMixin)
        ):
            errors.append(
                checks.Error(
                    f"{model._meta.label}: definition {model_resource_type(model)!r} names a relation owner "
                    "that is not the OwnerMixin owner column.",
                    hint="Compose OwnerMixin and back owner with rebac:field=owner. Name attribution used as "
                    "access creator (rebac:field=created_by) and a domain role by its own word.",
                    obj=model,
                    id="angee.E045",
                )
            )
    return errors

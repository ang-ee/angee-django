"""Read-side authority for the IAM people index."""

from types import SimpleNamespace
from typing import Any, cast

import pytest
from rebac import SubjectRef, WildcardSubject


def test_record_readers_use_effective_people_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A derived reader remains visible; direct shares come from record_access."""

    from angee.iam import schema

    viewer = SubjectRef.of("auth/user", "viewer")
    direct = SubjectRef.of("auth/user", "direct")
    derived = SubjectRef.of("auth/user", "derived")
    service = SubjectRef.of("auth/user", "service")
    users = {
        direct: schema.User(first_name="Direct", kind="person"),
        derived: schema.User(first_name="Derived", kind="person"),
        service: schema.User(first_name="Robot", kind="service"),
    }

    class TargetModel:
        @classmethod
        def get_rebac_grantable(cls) -> dict[str, str]:
            return {"reader": "share"}

    target = SimpleNamespace()
    monkeypatch.setattr(schema, "AngeeModel", TargetModel)
    monkeypatch.setattr(schema, "model_for_resource_type", lambda resource: TargetModel)
    calls: list[tuple[object, ...]] = []
    def authorized(*args: object) -> tuple[object, list[str]]:
        calls.append(args)
        return target, ["reader"]
    monkeypatch.setattr(schema, "authorized_record_access", authorized)
    monkeypatch.setattr(
        schema,
        "rebac_backend",
        lambda: SimpleNamespace(
            lookup_subjects=lambda **_kwargs: (direct, derived, WildcardSubject(direct.subject_type), service),
        ),
    )
    monkeypatch.setattr(schema, "to_object_ref", lambda value: value)

    def resolve(refs):
        assert tuple(refs) == (direct, derived, service)
        return users

    monkeypatch.setattr(schema, "resolve_subjects", resolve)
    monkeypatch.setattr(schema, "session_user", lambda _info: viewer)
    monkeypatch.setattr(schema, "to_subject_ref", lambda value: value)
    monkeypatch.setattr(schema, "public_subject_ref", lambda ref: ref)
    resolver = next(field for field in cast(Any, schema.IAMConsoleQuery).__strawberry_definition__.fields
                    if field.python_name == "record_readers").base_resolver.wrapped_func
    rows = resolver(object(), object(), "projects/project", "project-1")
    assert [(row.subject, row.label) for row in rows] == [
        (str(direct), "Direct"), (str(derived), "Derived"),
    ]
    assert calls and calls[0][2:] == ("project-1",)


def test_record_readers_accepts_a_role_only_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A role-only record resolves through read, with no direct-share declaration."""

    from angee.iam import schema

    class RoleOnlyModel:
        @classmethod
        def get_rebac_grantable(cls) -> dict[str, str]:
            return {}

    target = SimpleNamespace()
    monkeypatch.setattr(schema, "AngeeModel", RoleOnlyModel)
    monkeypatch.setattr(schema, "model_for_resource_type", lambda _type: RoleOnlyModel)
    monkeypatch.setattr(schema, "authorized_permission_target", lambda *_args: target)
    monkeypatch.setattr(schema, "rebac_backend", lambda: SimpleNamespace(lookup_subjects=lambda **_kwargs: ()))
    monkeypatch.setattr(schema, "to_object_ref", lambda row: row)
    monkeypatch.setattr(schema, "session_user", lambda _info: SimpleNamespace(pk="viewer"))
    monkeypatch.setattr(schema, "to_subject_ref", lambda _user: SubjectRef.of("auth/user", "viewer"))
    monkeypatch.setattr(schema.apps, "is_installed", lambda _app: False)
    resolver = next(field for field in cast(Any, schema.IAMConsoleQuery).__strawberry_definition__.fields
                    if field.python_name == "record_readers").base_resolver.wrapped_func
    assert resolver(object(), object(), "role/only", "record-1") == []

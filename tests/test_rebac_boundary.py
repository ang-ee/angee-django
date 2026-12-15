"""Freeze each REBAC boundary by site until the existing dependencies are removed.

An import-linter forbidden contract would fail on the remaining engine imports.
Add it without an ignore list when this baseline is empty.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from textwrap import dedent

import pytest

from angee.base.testing.rebac_boundary import RebacBoundary

ROOT = Path(__file__).resolve().parents[1]
ROOTS = ("src", "examples/src")
PARENTS = Path("src/angee/base/models/parents.py")
WRITER = Path("src/angee/base/grants.py")
BASELINES = ROOT / "tests/rebac_boundary"


@pytest.fixture(scope="module")
def production() -> RebacBoundary:
    return RebacBoundary.from_root(ROOT, roots=ROOTS, parents=PARENTS, writer=WRITER)


@pytest.mark.parametrize(("rule", "sources", "violations"), [
    pytest.param(
        "engine_imports",
        {
            "consumer.py": """
                from .bridge import observe as keys
                import rebac as r
                r.schema.cache.schema_operation()
                import foreign as policy
                policy.eval_expr()
                from other import eval_expr as evaluate, WalkContext
            """,
            "bridge.py": """
                import rebac.watch as events
                observe = events.statement_keys
            """,
        },
        [
            "bridge.py rebac.watch",
            "consumer.py foreign.eval_expr",
            "consumer.py other.WalkContext",
            "consumer.py other.eval_expr",
            "consumer.py rebac.schema.cache",
            "consumer.py rebac.watch.statement_keys via angee.bridge.observe",
        ],
        id="engine-imports-through-aliases-and-reexports",
    ),
    pytest.param(
        "private_attributes",
        {"reader.py": """
            class Reader:
                def load(self, rows):
                    return rows._system_capture(), rows._effective_field_mode()
        """},
        ["reader.py:Reader.load _effective_field_mode", "reader.py:Reader.load _system_capture"],
        id="private-attributes",
    ),
    pytest.param(
        "submodule_imports",
        {
            "reader.py": """
                import rebac
                from rebac import current_actor as actor, unpublished
                from rebac.resources import model_resource_type
                from .bridge import api
                def read():
                    rebac.schema.cache.schema_operation()
                    api.resources.model_resource_type()
                    rebac.current_actor.__name__
                    from rebac import unpublished
            """,
            "bridge.py": "import rebac as api",
        },
        [
            "reader.py rebac.resources.model_resource_type",
            "reader.py rebac.unpublished",
            "reader.py:read rebac.resources via angee.bridge.api.resources",
            "reader.py:read rebac.schema",
            "reader.py:read rebac.unpublished",
        ],
        id="first-crossing-into-submodules-and-unpublished-root-names",
    ),
    pytest.param(
        "root_published_via_submodule",
        {"reader.py": """
            from rebac import resource_id_attr
            from rebac.resources import resource_id_attr as resource
            from rebac.resources import model_resource_type
        """},
        ["reader.py rebac.resources.resource_id_attr"],
        id="root-export-imported-through-a-submodule",
    ),
    pytest.param(
        "queryset_overrides",
        {
            "models.py": """
                from .rows import Collection as Base
                class Records(Base[int]):
                    async def aiterator(self): ...
                    def count(self): ...
                class UnrelatedQuerySet:
                    def count(self): ...
            """,
            "rows.py": """
                from django.db import models as db
                class Collection[T](db.QuerySet[T]): ...
            """,
        },
        ["models.py:Records.aiterator", "models.py:Records.count"],
        id="inherited-queryset-overrides",
    ),
    pytest.param(
        "parent_fields",
        {
            "parents.py": "class Owner: parent_object_id = field()",
            "models.py": """
                class Record:
                    parent_content_type, parent_object_id = pair()
                    anchor_content_type: Field = field()
                    anchor_object_id = field()
                    def save(self):
                        parent_object_id = 1
            """,
        },
        [
            "models.py:Record.anchor_content_type",
            "models.py:Record.anchor_object_id",
            "models.py:Record.parent_content_type",
            "models.py:Record.parent_object_id",
        ],
        id="parent-and-anchor-fields-outside-the-owner",
    ),
    pytest.param(
        "step_timeouts",
        {
            "steps.py": """
                from datetime import timedelta
                from angee.workflows.steps import Step, StepMode as Mode
                from .limits import SLOW
                class Base(Step[int, int, int]):
                    timeout = timedelta(seconds=10)
                class Slow(Base):
                    timeout = SLOW
                class Remote(Base):
                    mode = Mode.IO
                class WithinLimit(Remote):
                    timeout = timedelta(minutes=1)
                class TooSlow(Remote):
                    timeout = timedelta(minutes=3)
                class Dynamic(Remote):
                    timeout = agent_call_claim()
                class Other:
                    timeout = SLOW
            """,
            "workflows/steps.py": """
                from datetime import timedelta
                DEFAULT_DATABASE_TIMEOUT = timedelta(seconds=10)
                DEFAULT_IO_TIMEOUT = timedelta(minutes=2)
                class Step:
                    mode = StepMode.DATABASE
                    timeout = DEFAULT_DATABASE_TIMEOUT
            """,
            "limits.py": "import datetime as dt\nSLOW = dt.timedelta(seconds=20)",
        },
        [
            "steps.py:Dynamic.timeout unresolved: agent_call_claim()",
            "steps.py:Slow.timeout 0:00:20",
            "steps.py:TooSlow.timeout 0:03:00",
        ],
        id="step-timeouts-against-inherited-mode-defaults-and-unresolved-expressions",
    ),
    pytest.param(
        "reader_memos",
        {
            "reader.py": """
                from .bridge import Cache, Batch
                class Base:
                    answers = Cache("_answers")
                    batch = Batch("prepare")
                class Record(Base):
                    def read(self):
                        return self.answers.get(row), Record.batch.get(row), other.get(row)
                    @classmethod
                    def prepare(cls):
                        cls.answers.remember(row, key, actor, answer)
                    def reset(self):
                        memo.forget(row)
                def local():
                    answers = Cache("_local")
                    answers.get(row)
                memo = Cache("_other")
                unused = Cache("_unused")
            """,
            "bridge.py": "from angee.base.prefetch import ReaderMemo as Cache, ReaderBatch as Batch",
        },
        [
            "reader.py:Record.prepare cls.answers.remember(row, key, actor, answer)",
            "reader.py:Record.read Record.batch.get(row)",
            "reader.py:Record.read self.answers.get(row)",
            "reader.py:Record.reset memo.forget(row)",
            "reader.py:local answers.get(row)",
        ],
        id="reader-calls-through-renamed-constructors-and-late-bindings",
    ),
])
def test_rebac_boundary(
    production: RebacBoundary, tmp_path: Path, rule: str, sources: dict[str, str], violations: list[str],
) -> None:
    """Check real sites and plant a same-count move in memory for each rule.

    Only the _ACTOR stamp in graphql.capabilities.held_permissions needs review.
    The scanner checks that this callable still exists. Review determines
    whether the stamp still remembers a reader's decision.
    """

    baseline = BASELINES / f"{rule}.json"
    production.check(rule, baseline)

    planted = RebacBoundary(
        ((Path("src/angee") / path, ast.parse(dedent(code))) for path, code in sources.items()),
        parents=Path("src/angee/parents.py"),
    )
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps({"sites": [f"src/angee/old/{site}" for site in violations]}), encoding="utf-8")
    with pytest.raises(AssertionError) as error:
        planted.check(rule, previous)
    assert str(error.value).splitlines()[1:] == [
        *(f"+ src/angee/{site}" for site in violations),
        *(f"- src/angee/old/{site}" for site in violations),
    ]

    # Deletion alone must also force the baseline to shrink.
    with pytest.raises(AssertionError, match="- src/angee/old/"):
        RebacBoundary([]).check(rule, previous)


@pytest.mark.parametrize("source", [
    "from rebac import write_relationships as write; write(rows)",
    "import rebac; rebac.write_relationships(rows)",
    "from rebac import backend; backend().write_relationships(rows)",
    "from rebac import backend; engine = backend(); engine.delete_relationships(rows)",
    "from rebac import roles; roles.grant(subject, role)",
    "import rebac.roles as roles; roles.imply(parent, child)",
    "from rebac.memberships import revoke as remove; remove(subject, role)",
])
def test_boundary_recognizes_native_mutation_spellings(source: str) -> None:
    planted = RebacBoundary([(Path("src/angee/consumer.py"), ast.parse(source))])
    assert planted.sites["grant_mutations"]


def test_only_the_shared_writer_calls_native_grant_mutators(production: RebacBoundary) -> None:
    assert not production.sites["grant_mutations"]


def test_scan_includes_examples_and_excludes_test_support(tmp_path: Path) -> None:
    for relative in (
        "src/angee/addon/testing.py", "src/angee/addon/testing/fixtures.py", "src/angee/addon/tests/test_models.py",
        "src/angee/addon/conftest.py", "examples/src/demo/models.py",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("from rebac import unpublished", encoding="utf-8")
    boundary = RebacBoundary.from_root(tmp_path, roots=ROOTS)
    assert boundary.sites["submodule_imports"] == ["examples/src/demo/models.py rebac.unpublished"]

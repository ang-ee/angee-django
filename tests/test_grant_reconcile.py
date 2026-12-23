"""Reconcile one lifecycle's desired grants across stages and competing writers."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from threading import Event
from unittest.mock import patch

import pytest
from django.db import DatabaseError, OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from psycopg.errors import DeadlockDetected, LockNotAvailable
from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    actor_context,
    current_zookie,
    is_sudo,
    record_zookie,
    system_context,
    to_subject_ref,
    zookie_scope,
)
from rebac.models import PermissionAuditEvent
from rebac.testing import install_schema

from angee.base.grants import GrantStage, move_subject_grants, reconcile_grants, release_grants, write_grants
from angee.base.models import GrantOrigin
from angee.base.signals import pre_grant_write
from angee.base.testing.fixtures import relationship_storage
from angee.base.testing.locks import submit, wait_for_lock
from angee.base.testing.queries import statement_startswith
from angee.base.transactions import LOCK_NOT_AVAILABLE, sqlstate
from angee.iam.testing import create_user

MARK = "review:first"
OTHER = "review:second"
ORIGIN = "tests.grant_reconcile"


@pytest.fixture(params=("denormalized", "registry"))
def tuples(request, db):
    with relationship_storage(request.param):
        # Distinct endpoints let two writers acquire opposite first keys even in registry storage.
        reader = to_subject_ref(create_user("grant-reader", password=None))
        reviewer = to_subject_ref(create_user("grant-reviewer", password=None))
        yield tuple(
            RelationshipTuple(ObjectRef("projects/project", key), "viewer", subject)
            for key, subject in (("1", reader), ("2", reviewer), ("3", reader))
        )


@pytest.fixture
def grants(tuples):
    with system_context(reason=ORIGIN):
        yield tuples


@pytest.fixture
def rows(tuples):
    model = GrantOrigin._meta.get_field(GrantOrigin.relationship_field()).related_model
    return model.objects.filter(
        resource_type=tuples[0].resource.resource_type, subject_type=tuples[0].subject.subject_type,
        subject_id__in=[grant.subject.subject_id for grant in tuples],
    )


@pytest.fixture
def claims(rows):
    """Read from tuples outwards so a claimless share differs from a missing tuple."""
    field = GrantOrigin.relationship_field()

    def read():
        targets = {row.pk: str(row) for row in rows.all()}
        result = {target: set() for target in targets.values()}
        origins = GrantOrigin.objects.filter(**{f"{field}_id__in": targets})
        for pk, mark in origins.values_list(f"{field}_id", "origin"):
            result[targets[pk]].add(mark)
        return result

    return read


@pytest.fixture
def audits(grants):
    return PermissionAuditEvent.objects.filter(target_repr__in=list(map(str, grants)))


@pytest.fixture
def notifications():
    calls = []

    def observe(*, grants, revocations, **kwargs):
        calls.append((tuple(grants), tuple(revocations)))

    pre_grant_write.connect(observe)
    try:
        yield calls
    finally:
        pre_grant_write.disconnect(observe)


@pytest.mark.parametrize(("mark", "origin"), [
    pytest.param(MARK, ORIGIN, id="same-mark"),
    pytest.param(None, ORIGIN, id="already-standing"),
    pytest.param(MARK, "tests.renamed", id="audit-reason-only"),
])
def test_satisfied_grants_are_read_only(
    grants, mark, origin, audits, notifications, django_capture_on_commit_callbacks,
):
    write_grants(grants=grants, mark=mark, origin=ORIGIN)
    notifications.clear()

    with (
        zookie_scope(),
        CaptureQueriesContext(connection) as queries,
        django_capture_on_commit_callbacks(execute=True),
    ):
        reconcile_grants(lambda stage: stage(grants, standing=mark is None), mark=mark, origin=origin)
        assert current_zookie() is None
    assert notifications == []
    assert not any(statement_startswith(q["sql"], ("INSERT", "UPDATE", "DELETE")) for q in queries)
    assert not audits.exists()


@pytest.mark.parametrize("mark", [pytest.param(None, id="standing"), pytest.param(MARK, id="marked")])
def test_only_the_difference_is_written_and_audited(
    grants, rows, claims, audits, notifications, mark, django_capture_on_commit_callbacks,
):
    kept, added, omitted = grants
    write_grants(grants=[kept, omitted], mark=mark, origin="tests.seed")
    notifications.clear()
    retained = rows.filter(resource_id=kept.resource.resource_id)
    retained_claims = GrantOrigin.objects.filter(**{f"{GrantOrigin.relationship_field()}__in": retained})
    before = retained.values().get(), list(retained_claims.values())

    with zookie_scope(), django_capture_on_commit_callbacks(execute=True):
        reconcile_grants(lambda stage: stage([kept, added], standing=mark is None), mark=mark, origin=ORIGIN)
        assert current_zookie() is not None
        assert not audits.exists()

    assert (retained.values().get(), list(retained_claims.values())) == before
    assert [row for additions, _ in notifications for row in additions] == [added]
    assert [row for _, removals in notifications for row in removals] == ([] if mark is None else [omitted])
    expected = [("rel.grant", str(added), ORIGIN)]
    if mark is None:
        assert claims() == {str(grant): set() for grant in grants}
    else:
        assert claims() == {str(kept): {MARK}, str(added): {MARK}}
        expected.append(("rel.revoke", str(omitted), ORIGIN))
    assert Counter(audits.values_list("kind", "target_repr", "reason")) == Counter(expected)


@pytest.mark.parametrize(("existing", "added"), [
    pytest.param(OTHER, MARK, id="another-mark"),
    pytest.param(None, MARK, id="already-standing"),
    pytest.param(MARK, None, id="add-standing"),
])
def test_adding_and_removing_only_claims_leaves_the_tuple_untouched(
    grants, rows, claims, audits, notifications, existing, added, django_capture_on_commit_callbacks,
):
    grant = grants[0]
    write_grants(grants=[grant], mark=existing, origin="tests.seed")
    notifications.clear()
    before = rows.values().get()
    table = connection.ops.quote_name(rows.model._meta.db_table)
    writes = (f"INSERT INTO {table}", f"UPDATE {table}", f"DELETE FROM {table}")
    retained = OTHER if existing == OTHER else ""

    with (
        zookie_scope(),
        patch("angee.base.grants.record_zookie", wraps=record_zookie) as record,
        CaptureQueriesContext(connection) as queries,
        django_capture_on_commit_callbacks(execute=True),
    ):
        reconcile_grants(lambda stage: stage([grant], standing=added is None), mark=added, origin=ORIGIN)
        assert claims() == {str(grant): {MARK, retained}}
        assert rows.values().get() == before
        reconcile_grants(lambda stage: None, mark=MARK, origin=ORIGIN)
        assert claims() == {str(grant): {retained}}
        assert rows.values().get() == before
        assert current_zookie() is None
        record.assert_not_called()
    assert not any(statement_startswith(q["sql"], writes) for q in queries)
    assert notifications == []
    assert not audits.exists()


def test_expiry_alone_changes_the_grant(
    grants, rows, claims, audits, notifications, django_capture_on_commit_callbacks,
):
    install_schema("""
        use expiration
        definition auth/user {}
        definition projects/project {
            relation viewer: auth/user with expiration
        }
    """)
    grant = grants[0]
    write_grants(grants=[grant], mark=MARK, origin="tests.seed")
    notifications.clear()
    expiring = replace(grant, expires_at=timezone.now() + timedelta(days=1))
    pk = rows.get().pk

    with zookie_scope(), django_capture_on_commit_callbacks(execute=True):
        reconcile_grants(lambda stage: stage([expiring]), mark=MARK, origin=ORIGIN)
        assert current_zookie() is not None
        assert not audits.exists()
    assert rows.get(pk=pk).expires_at == expiring.expires_at
    assert claims() == {str(expiring): {MARK}}
    assert notifications == [((expiring,), ())]
    assert audits.values_list("kind", "target_repr", "reason").get() == ("rel.grant", str(expiring), ORIGIN)


@pytest.mark.parametrize("standing", [False, True], ids=["both-marked", "standing-then-marked"])
def test_conflicting_metadata_across_stages_rolls_back_the_attempt(
    grants, claims, audits, standing, django_capture_on_commit_callbacks,
):
    grant = grants[0]
    expiring = replace(grant, expires_at=timezone.now() + timedelta(days=1))

    def admit(stage: GrantStage) -> None:
        stage([grant], standing=standing)
        stage([expiring])

    with zookie_scope(), django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(ValueError, match="Conflicting metadata"):
            reconcile_grants(admit, mark=MARK, origin=ORIGIN)
        assert current_zookie() is None
    assert claims() == {}
    assert not audits.exists()


def test_only_marked_reconciliation_requires_system_context(tuples, claims):
    grant = tuples[0]
    with actor_context(grant.subject):
        assert not is_sudo()
        with pytest.raises(PermissionDenied):
            reconcile_grants(lambda stage: pytest.fail("Unadmitted operation ran"), mark=MARK, origin=ORIGIN)
        reconcile_grants(lambda stage: stage([grant], standing=True), origin=ORIGIN)
    assert claims() == {str(grant): set()}


def test_earlier_uncontended_standing_stage_does_not_replay_or_keep_the_mark(grants, claims):
    low, _, high = grants
    write_grants(grants=[low], mark=MARK, origin="tests.seed")

    attempts = 0

    def admit(stage):
        nonlocal attempts
        attempts += 1
        stage([high])
        stage([low], standing=True)
        assert claims() == {str(low): {"", MARK}, str(high): {MARK}}

    reconcile_grants(admit, mark=MARK, origin=ORIGIN)
    assert attempts == 1
    assert claims() == {str(low): {""}, str(high): {MARK}}


@pytest.mark.parametrize("early", [True, False])
def test_return_keeps_the_union_and_only_then_releases_the_rest(grants, claims, early):
    first, second, old = grants
    write_grants(grants=[old], mark=MARK, origin="tests.seed")

    def admit(stage):
        stage([first])
        assert claims() == {str(first): {MARK}, str(old): {MARK}}
        assert current_zookie() is None
        if early:
            return
        stage([second])
        assert claims() == {str(grant): {MARK} for grant in grants}

    with zookie_scope(), patch("angee.base.grants.record_zookie", wraps=record_zookie) as record:
        reconcile_grants(admit, mark=MARK, origin=ORIGIN)
        assert current_zookie() is not None
        record.assert_called_once_with(current_zookie())
    desired = [first] if early else [first, second]
    assert claims() == {str(grant): {MARK} for grant in desired}


def test_exception_rolls_back_the_whole_operation(grants, claims, audits, django_capture_on_commit_callbacks):
    first, second, old = grants
    write_grants(grants=[old], mark=MARK, origin="tests.seed")

    def abort(stage):
        stage([first])
        stage([second])
        assert claims() == {str(grant): {MARK} for grant in grants}
        raise RuntimeError("abort admission")

    with (
        zookie_scope(),
        patch("angee.base.grants.record_zookie", wraps=record_zookie) as record,
        django_capture_on_commit_callbacks(execute=True),
    ):
        with pytest.raises(RuntimeError, match="abort admission"):
            reconcile_grants(abort, mark=MARK, origin=ORIGIN)
        record.assert_not_called()
        assert current_zookie() is None
    assert claims() == {str(old): {MARK}}
    assert not audits.exists()


def test_empty_return_preserves_standing_and_other_marked_claims(grants, claims):
    standing, shared, last = grants
    write_grants(grants=grants, mark=MARK, origin="tests.seed")
    write_grants(grants=[shared], mark=OTHER, origin="tests.other")

    reconcile_grants(lambda stage: stage([standing], standing=True), origin=ORIGIN)
    assert claims() == {str(standing): {"", MARK}, str(shared): {MARK, OTHER}, str(last): {MARK}}
    reconcile_grants(lambda stage: None, mark=MARK, origin=ORIGIN)
    assert claims() == {str(standing): {""}, str(shared): {OTHER}}


def test_claimless_standing_share_survives_a_marked_release(grants, claims):
    standing, untouched, _ = grants
    write_grants(grants=[standing, untouched], origin="tests.standing")
    assert claims() == {str(standing): set(), str(untouched): set()}

    reconcile_grants(lambda stage: stage([standing]), mark=MARK, origin=ORIGIN)
    assert claims() == {str(standing): {"", MARK}, str(untouched): set()}
    assert write_grants(revocations=[untouched], release=MARK, origin=ORIGIN) == 0
    reconcile_grants(lambda stage: None, mark=MARK, origin=ORIGIN)
    assert claims() == {str(standing): {""}, str(untouched): set()}


def test_moving_a_subject_s_grants_carries_every_claim(grants, claims):
    """A merged principal's grants become the kept one's, each keeping its claims; a release still revokes it."""

    marked, held, standing = grants
    source, target = marked.subject, held.subject
    write_grants(grants=[marked], mark=MARK, origin="tests.seed")
    write_grants(grants=[held, standing], origin="tests.seed")
    write_grants(grants=[replace(held, subject=source)], mark=OTHER, origin="tests.seed")

    move_subject_grants(source, target, origin=ORIGIN)

    def moved(grant):
        return replace(grant, subject=target)

    assert claims() == {str(moved(marked)): {MARK}, str(held): {"", OTHER}, str(moved(standing)): set()}
    write_grants(revocations=[moved(marked)], release=MARK, origin=ORIGIN)
    assert str(moved(marked)) not in claims()


def test_moving_leaves_grants_on_kept_resources(grants, claims):
    """A grant on a ``keep`` resource stays with the source; the others move."""

    kept, held, moved = grants
    source, target = kept.subject, held.subject
    write_grants(grants=[kept, moved], origin="tests.seed")

    move_subject_grants(source, target, origin=ORIGIN, keep=[kept.resource])

    assert claims() == {str(kept): set(), str(replace(moved, subject=target)): set()}


def test_moving_refuses_a_grant_both_subjects_hold_on_different_terms(grants, claims):
    """The same tuple with another expiry is not the same grant; nothing moves."""

    install_schema("""
        use expiration
        definition auth/user {}
        definition projects/project {
            relation viewer: auth/user with expiration
        }
    """)
    marked, held, _ = grants
    write_grants(grants=[held, replace(held, subject=marked.subject, expires_at=timezone.now() + timedelta(days=1))],
                 origin="tests.seed")
    before = claims()

    with pytest.raises(ValueError, match="different terms"):
        move_subject_grants(marked.subject, held.subject, origin=ORIGIN)

    assert claims() == before


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(connection.vendor != "postgresql", reason="Real PostgreSQL row locks are required.")
class TestConcurrentReconciliation:
    @pytest.mark.parametrize("release", [None, MARK], ids=["revoke", "release"])
    def test_explicit_writer_locks_only_affected_tuples_before_the_guard(self, grants, rows, release):
        added, removed, unrelated = grants
        write_grants(grants=grants, origin="tests.seed", mark=release)
        visible = []

        def unlocked_tuples():
            with transaction.atomic():
                return set(map(str, rows.select_for_update(of=("self",), skip_locked=True)))

        def observe(**kwargs):
            contender, _ = submit(pool, unlocked_tuples)
            visible.append(contender.result(timeout=10))

        with ThreadPoolExecutor(max_workers=1) as pool:
            pre_grant_write.connect(observe)
            try:
                assert write_grants(grants=[added], revocations=[removed], release=release, origin=ORIGIN) == 1
            finally:
                pre_grant_write.disconnect(observe)
        assert visible == [{str(unrelated)}]

    @pytest.mark.parametrize("order", [
        "same-order", "reversed-inserts", "reversed-stages", "nested-reversed-stages", "final-release",
    ])
    def test_overlapping_marks_retry_the_whole_operation_on_contention(self, grants, claims, order):
        reverse = order != "same-order"
        nested = order == "nested-reversed-stages"
        existing = order not in ("same-order", "reversed-inserts")
        low, middle, high = grants
        if existing:
            # Force a row-lock conflict on k1 while the contender waits for k3.
            write_grants(grants=[low, high], origin="tests.standing")
            if order == "final-release":
                write_grants(grants=[low], mark=MARK, origin="tests.seed")
        else:
            high = middle  # Distinct registry endpoints for competing inserts.
        first, last = (high, low) if reverse else (low, high)
        acquired_low = Event()
        contender = None
        attempts = 0
        contender_attempts = 0

        def ascending(stage):
            nonlocal contender_attempts
            contender_attempts += 1
            stage([low])
            acquired_low.set()
            stage([high])

        def hold_first(stage):
            nonlocal contender, attempts
            attempts += 1
            stage([first])
            if contender is None:
                contender, pid = submit(pool, lambda: reconcile_grants(ascending, mark=OTHER, origin=ORIGIN))
                wait_for_lock(pid, contender)
                # In reverse order the contender owns low and is blocked on high.
                assert acquired_low.is_set() is reverse
            if order != "final-release":
                stage([last])

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic() if nested else nullcontext():
                if nested:
                    write_grants(grants=[middle], origin="tests.outer")
                reconcile_grants(hold_first, mark=MARK, origin=ORIGIN)
            contender.result(timeout=10)
        if existing:
            assert attempts >= 2
        elif reverse:
            # Either insert can be the deadlock victim.
            assert attempts >= 2 or contender_attempts >= 2
        shared = {"", MARK, OTHER} if existing else {MARK, OTHER}
        expected = {str(low): shared, str(high): shared}
        if order == "final-release":
            expected[str(low)] = {"", OTHER}
        if nested:
            expected[str(middle)] = set()
        assert claims() == expected

    @pytest.mark.parametrize("release_first", [True, False], ids=["release-first", "acquire-first"])
    def test_last_release_and_first_acquisition(self, grants, claims, release_first):
        grant = grants[0]
        write_grants(grants=[grant], mark=MARK, origin="tests.seed")

        def release():
            reconcile_grants(lambda stage: None, mark=MARK, origin=ORIGIN)

        def acquire():
            reconcile_grants(lambda stage: stage([grant]), mark=OTHER, origin=ORIGIN)

        first, second = (release, acquire) if release_first else (acquire, release)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                first()
                contender, pid = submit(pool, second)
                wait_for_lock(pid, contender)
            contender.result(timeout=10)
        assert claims() == {str(grant): {OTHER}}
        assert release_grants(OTHER, origin=ORIGIN) == 1
        assert claims() == {}

    @pytest.mark.parametrize("before_write", [False, True], ids=["after-read", "before-write"])
    def test_standing_insert_between_read_and_write(self, grants, rows, claims, before_write):
        grant = grants[0]
        # Resolve both registry endpoints before the race so only the tuple is missing.
        write_grants(grants=[grant], mark=OTHER, origin="tests.seed")
        assert release_grants(OTHER, origin=ORIGIN) == 1
        table = connection.ops.quote_name(rows.model._meta.db_table)
        writes = (f"INSERT INTO {table}", f"UPDATE {table}")
        standing = None

        def insert_standing():
            nonlocal standing
            standing, _ = submit(pool, lambda: write_grants(grants=[grant], origin="tests.standing"))
            standing.result(timeout=10)

        def insert_between_read_and_write(execute, sql, params, many, context):
            if standing is None and before_write and statement_startswith(sql, writes):
                insert_standing()
            result = execute(sql, params, many, context)
            if (
                standing is None and not before_write
                and f"FROM {table}" in sql and statement_startswith(sql, "SELECT")
            ):
                insert_standing()
            return result

        assert not rows.exists()
        with ThreadPoolExecutor(max_workers=1) as pool, connection.execute_wrapper(insert_between_read_and_write):
            reconcile_grants(lambda stage: stage([grant]), mark=MARK, origin=ORIGIN)
        assert standing is not None
        assert claims() == {str(grant): {"", MARK}}
        assert release_grants(MARK, origin=ORIGIN) == 0
        assert claims() == {str(grant): {""}}

    @pytest.mark.parametrize("new", [False, True], ids=["unchanged-marks", "new-tuples-same-subject"])
    def test_independent_marks_do_not_wait_for_each_other(self, grants, claims, new):
        if new:
            low, _, high = grants
            # Intern the common subject before either transaction starts.
            write_grants(grants=[low], mark=MARK, origin="tests.seed")
            assert release_grants(MARK, origin=ORIGIN) == 1
            assert claims() == {}
            first, second = [low], [high]
            expected = {str(low): {MARK}, str(high): {OTHER}}
        else:
            for mark in (MARK, OTHER):
                write_grants(grants=grants, mark=mark, origin=ORIGIN)
            first = second = grants
            expected = {str(grant): {MARK, OTHER} for grant in grants}

        def admit(mark, desired):
            reconcile_grants(lambda stage: stage(desired), mark=mark, origin=ORIGIN)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                admit(MARK, first)
                contender, pid = submit(pool, lambda: admit(OTHER, second))
                # Only completion while the first transaction is open proves no wait.
                with pytest.raises(AssertionError, match="^The contender finished before waiting on a lock:"):
                    wait_for_lock(pid, contender)
                contender.result(timeout=10)
        assert claims() == expected

    def test_caught_nowait_conflict_survives_a_query_in_the_aborted_transaction(self, grants, rows, claims):
        high = replace(grants[0], resource=ObjectRef("projects/project", "4"))
        write_grants(grants=[*grants, high], origin="tests.standing")
        conflicts = []
        followups = []

        def admit(stage: GrantStage) -> None:
            stage([high])
            # Each retry prelocks the previously discovered keys. Contend on a fresh lower one.
            low = grants[len(conflicts)]
            ready, release = Event(), Event()

            def hold_low():
                with transaction.atomic():
                    rows.select_for_update(of=("self",)).get(resource_id=low.resource.resource_id)
                    ready.set()
                    assert release.wait(timeout=10)

            holder, _ = submit(pool, hold_low)
            try:
                assert ready.wait(timeout=10)
                stage([low])
            except OperationalError as error:
                conflicts.append(error)
                try:
                    rows.exists()
                except DatabaseError as aborted:
                    followups.append(sqlstate(aborted))
                    raise
            finally:
                release.set()
                holder.result(timeout=10)

        with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(OperationalError) as raised:
            reconcile_grants(admit, mark=MARK, origin=ORIGIN)
        assert list(map(sqlstate, conflicts)) == [LOCK_NOT_AVAILABLE] * 3
        assert followups == ["25P02"] * 3
        assert raised.value is conflicts[-1]
        assert claims() == {str(grant): set() for grant in (*grants, high)}

    @pytest.mark.parametrize("conflict", [LockNotAvailable, DeadlockDetected])
    @pytest.mark.parametrize("exhaust", [False, True], ids=["retry-succeeds", "retry-cap"])
    def test_caught_stage_failure_retries_and_only_success_records_one_zookie(
        self, grants, rows, claims, audits, conflict, exhaust,
    ):
        standing, marked, _ = grants
        table = connection.ops.quote_name(rows.model._meta.db_table)
        attempts = 0

        def interrupt_write(execute, sql, params, many, context):
            if statement_startswith(sql, (f"INSERT INTO {table}", f"UPDATE {table}")):
                raise OperationalError(f"Conflict on attempt {attempts}") from conflict("Transient")
            return execute(sql, params, many, context)

        def admit(stage):
            nonlocal attempts
            attempts += 1
            assert attempts <= 3
            stage([standing], standing=True)
            assert current_zookie() is None
            if exhaust or attempts == 1:
                # Catch the stage error so only the attempt's failure flag can force rollback.
                with connection.execute_wrapper(interrupt_write), pytest.raises(OperationalError):
                    stage([marked])
            else:
                stage([marked])

        def publish(zookie):
            assert not connection.in_atomic_block
            record_zookie(zookie)

        with zookie_scope(), patch("angee.base.grants.record_zookie", side_effect=publish) as record:
            if exhaust:
                with pytest.raises(OperationalError, match="Conflict on attempt 3"):
                    reconcile_grants(admit, mark=MARK, origin=ORIGIN)
                assert attempts == 3
                record.assert_not_called()
                assert current_zookie() is None
                assert claims() == {}
                assert not audits.exists()
            else:
                reconcile_grants(admit, mark=MARK, origin=ORIGIN)
                assert attempts == 2
                assert current_zookie() is not None
                record.assert_called_once_with(current_zookie())
                assert claims() == {str(standing): set(), str(marked): {MARK}}
                assert Counter(audits.values_list("target_repr", flat=True)) == Counter([str(standing), str(marked)])

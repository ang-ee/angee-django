"""Agreement across every installed related-count contribution."""

import pytest
from django.apps import apps
from rebac import actor_context, system_context

from angee.decisions.testing.drivers import seed_decision
from angee.graphql.related_counts import count_related, declared_related_counts
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.provenance.testing.fixtures import captured_changeset as captured_changeset

Backend = apps.get_model("storage", "Backend")
Drive = apps.get_model("storage", "Drive")
File = apps.get_model("storage", "File")
Page = apps.get_model("knowledge", "Page")


@pytest.mark.django_db
def test_every_declared_count_agrees_with_the_rows_its_group_lists():
    """Each registered declaration counts exactly the rows its read lists, bounded like its group.

    The count statement reads under the aggregate scope, the rows under the row
    scope; they must agree on every record a declaration applies to. A
    declaration whose target this fixture does not seed is named here, so a new
    declaration fails until it is exercised.
    """

    owner = create_user("agreement-owner", audience="member")
    vault = vault_for(owner)
    with actor_context(owner):
        page = Page.objects.create_in(vault, title="Agreement")
    decision = seed_decision(actor=owner, assignees=(owner,), reference=page, requester=None)
    with system_context(reason="tests.related_counts.storage"):
        backend = Backend.objects.create(slug="counts", label="Files", backend_class="local")
        drive = Drive.objects.create(backend=backend, slug="counts", name="Files", owner=owner)
        file = File.objects.create(
            drive=drive, filename="agreement.txt", content_hash="a" * 64, storage_path="agreement.txt",
            owner=owner, upload_state="ready",
        )
    seeded = (vault, page, decision, file)
    declared = declared_related_counts()
    exercised = set()
    with actor_context(owner):
        for declaration in declared.values():
            for record in seeded:
                if not declaration.applies_to(record):
                    continue
                exercised.add(declaration.id)
                listed = declaration.rows(record).count()
                expected = listed if declaration.limit is None else min(listed, declaration.limit)
                assert count_related(record, [declaration]) == {declaration.id: expected}, (declaration.id, record)
    assert set(declared) - exercised == {"workflows.decisions"}

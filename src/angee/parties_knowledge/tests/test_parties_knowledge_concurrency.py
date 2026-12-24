"""PostgreSQL arbitrates two requests for one person's folder."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.apps import apps
from django.db import close_old_connections, connection, connections
from rebac import system_context

from angee.iam.testing import create_user
from angee.parties_knowledge.models import FOLDER_ROLE

Page = apps.get_model("knowledge", "Page")
Person = apps.get_model("parties", "Person")
RecordBinding = apps.get_model("knowledge", "RecordBinding")
Vault = apps.get_model("knowledge", "Vault")
pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL two-writer contracts"),
    pytest.mark.django_db(transaction=True),
]


def test_two_requests_for_one_persons_folder_commit_one_folder():
    """Both requests start together; the person's row lock makes the second find the first's folder."""

    with system_context(reason="test.folder.race.seed"):
        owner = create_user("folder-race-owner")
        vault = Vault.objects.create(name="People race")
        person = Person.objects.create(display_name="Ada Example", created_by=owner)
    ready = Barrier(2)

    def request():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout TO '10s'")
            ready.wait(timeout=10)
            with system_context(reason="test.folder.race.import"):
                return person.folder_page(vault=vault, title="Ada Example (folder)").pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(request) for _ in range(2)]
        folders = [future.result(timeout=30) for future in futures]
    assert folders[0] == folders[1]
    with system_context(reason="test.folder.race.result"):
        assert RecordBinding.objects.for_record(person, role=FOLDER_ROLE).count() == 1
        assert Page.objects.filter(vault=vault).count() == 1

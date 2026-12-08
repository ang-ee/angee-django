"""Decision teardown composes the mail ledger owner without deleting delivered mail."""

from django.apps import apps
from rebac import system_context

from angee.decisions.tests.test_decisions_lifecycle import Decision, request_for
from angee.decisions.tests.test_decisions_lifecycle import people as people
from angee.iam.testing import create_platform_admin


def test_discard_releases_only_selected_notices_and_keeps_their_messages(people):
    requester, reviewer, *_ = people
    selected = Decision.objects.ask(request_for(people), actor=requester)
    other = Decision.objects.ask(request_for(people), actor=requester)
    notices = apps.get_model("decisions_messaging", "DecisionNotice")
    messages = apps.get_model("messaging", "Message")
    with system_context(reason="fixtures.load"):
        thread = apps.get_model("messaging", "Thread").objects.create(owner=requester)
        message = messages.objects.create(thread=thread)
        for decision in (selected, other):
            assert notices.objects.record(user=reviewer, message=message, decision=decision, occasion="asked")
    assert Decision.objects.discard_exact([selected.pk], actor=create_platform_admin("discard-admin")) == 1
    assert not notices._base_manager.filter(decision=selected).exists()
    assert notices._base_manager.filter(decision=other).exists()
    assert messages._base_manager.filter(pk=message.pk).exists()

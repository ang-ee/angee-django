"""Counter allocation stays with the native Sequence row."""

from django.apps import apps
from django.db import transaction
from django.utils import timezone
from rebac import system_context

Sequence = apps.get_model("sequence", "Sequence")
SequenceCounter = apps.get_model("sequence", "SequenceCounter")


def test_native_sequence_counter_uses_bound_manager_and_row_database(db):
    with system_context(reason='tests.sequence.fixture'):
        sequence = Sequence(key='shared-key', name='Sequence', template='{prefix}{number}', prefix='S',
                            period_reset='none', preview_enabled=True)
        sequence.save()
        SequenceCounter.objects.create(
            sequence_id=sequence.pk, period=sequence.period_key(timezone.localdate()), value=9)
    with system_context(reason='tests.sequence.draw'):
        manager = Sequence.objects
        assert manager.preview_next('shared-key') == 'S10'
        with transaction.atomic():
            assert manager.next_value('shared-key') == 'S10'
        assert manager.preview_next('shared-key') == 'S11'
        sequence = manager.get(key='shared-key')
        with transaction.atomic():
            assert SequenceCounter.objects.draw(sequence, sequence.period_key(timezone.localdate())) == 11
        assert SequenceCounter.objects.peek(sequence, sequence.period_key(timezone.localdate())) == 11
    with system_context(reason='tests.sequence.verify'):
        assert SequenceCounter.objects.get().value == 11

"""Notifications the checklist owner sends once its own transaction has committed.

``checklist_completed`` says that every item a record declares has its latest
result stamped with the record's current content token. It carries
``model_label``, ``object_id`` and ``revision`` (that token), never the instance:
a receiver reads current committed state under an authority it names itself. It
is sent at least once for a completed token and may repeat, so receivers are
idempotent by content.
"""

from django.dispatch import Signal

checklist_completed = Signal()

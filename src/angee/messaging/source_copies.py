"""Channel copies of one message or conversation, folded into a retained redirect.

A source thread or message is one channel's occurrence. When evidence says two
occurrences are the same (an RFC Message-ID received through two accounts, or a
person's decision), the pair's ``same_as`` statement is the fact and
:class:`~angee.base.models.merge.MergeableMixin` the mechanism: applying the statement
folds the newer copy into the older through ``merged_into`` and nothing else
moves, so reply transport, delivery, cursors and purge keep addressing the
physical row. Readers collapse copies through
:meth:`~angee.base.querysets.MergeableQuerySet.canonical`, which still shows a
copy whose survivor the reader cannot see. Message feeds additionally retain an
explicitly addressed occurrence under their current read and search scope.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models
from rebac import system_context

from angee.base.models.merge import MergeableMixin
from angee.parties.models import Handle
from angee.provenance.context import changeset
from angee.provenance.evidence import EvidenceReference
from angee.provenance.statements import (
    PairAspect,
    StatementsMixin,
)

SOURCE_IDENTITY_RULE = "messaging.source_identity"
"""The provenance rule that asserts email copies, and the reason its folds record."""


class SourceCopyMixin(MergeableMixin, StatementsMixin, models.Model):
    """A channel occurrence; an applied ``same_as`` statement folds it into its oldest copy."""

    channel_id: int | None
    platform: Handle.Platform

    same_as = PairAspect()
    retains_merged = True
    merge_moves_references = False

    class Meta:
        abstract = True

    def validate_merge(self, merged: Sequence[Any]) -> None:
        super().validate_merge(merged)
        for row in merged:
            if self.same_as.kept_separate(self, row):
                raise ValidationError("These copies have been marked to stay separate.")

    def retire_merged(self, merged: Any) -> None:
        """A copy stays whole and untrashed: a reader without the survivor still reads it."""

        merged.merged_into = self
        merged.save(update_fields=("merged_into",))

    def apply_pair(self, *, aspect: str, other: Any, statement: Any | None) -> None:
        """Derive the redirect from the pair's applied stance; reverting the statement reverts it."""

        if aspect != "same_as":
            return super().apply_pair(aspect=aspect, other=other, statement=statement)
        same = statement is not None and statement.snak == statement.StatementSnak.VALUE
        with system_context(reason=SOURCE_IDENTITY_RULE):
            survivor, copy = sorted((self.canonical(), other.canonical()), key=lambda row: row.pk)
            if same and survivor.pk != copy.pk:
                survivor.fold([copy])
            elif not same and survivor.pk == copy.pk:
                # Kept separate: the newer redirect leaves the survivor's group.
                redirected = [row for row in (self, other) if row.merged_into_id is not None]
                if redirected:
                    row = max(redirected, key=lambda row: row.pk)
                    row.merged_into = None
                    row.save(update_fields=("merged_into",))
        return None

    def identify_source_copy(self, other: Any, *, same: bool) -> Any:
        """Record a person's reversible same/keep-separate decision for two occurrences."""

        if self.channel_id is None or other.channel_id is None or self.platform != other.platform:
            raise ValidationError("Source identity requires two occurrences on the same platform.")
        pair = self.same_as.for_pair(self, other)
        return pair.confirm_statement(aspect="same_as", values={}) if same else pair.dismiss_statement(aspect="same_as")


def observe_email_identity(message: Any) -> None:
    """Assert, once its envelope has committed, that an email's copies in other channels are the same message.

    An RFC Message-ID names one email wherever it is received; chat and provider
    ids are account-local and never compared. The rule asserts the message pair
    and the thread pair; applying each statement folds the copy into its oldest
    occurrence unless a person keeps them separate. A record's chatter thread is
    never one of a thread pair: its readers are the record's, so folding a
    mailbox's thread into it would take that thread out of its owner's inbox and
    put their later mail on the record. Only the message pair is asserted then.
    System mail is excluded on either side, so a copy in a mailbox stays apart.
    The named system writer owns this admission; the rule records attribution.
    """

    message_model = apps.get_model("messaging", "Message")
    messages = message_model._base_manager
    rule_model = apps.get_model("provenance", "Rule")
    with system_context(reason=SOURCE_IDENTITY_RULE):
        try:
            source = rule_model.objects.get(key=SOURCE_IDENTITY_RULE)
        except rule_model.DoesNotExist:
            # The envelope landed before the rule's install resource.
            return
        message = messages.select_related("thread", "channel").filter(pk=message.pk).first()
    if (
        message is None or message.message_type != "email" or not message.external_id or message.channel_id is None
        or message.channel.system_only
    ):
        return
    copies = (
        message_model.objects.sudo(reason=SOURCE_IDENTITY_RULE)
        .with_external_ids((message.external_id,))
        .filter(platform=message.platform, message_type="email", channel__isnull=False)
        .exclude(channel_id=message.channel_id)
        .select_related("thread", "channel")
        .order_by("pk")
    )
    with (
        system_context(reason=SOURCE_IDENTITY_RULE),
        changeset(fresh=True, activity="system", change_reason=SOURCE_IDENTITY_RULE, origin=source),
    ):
        for copy in copies:
            if copy.channel is None or copy.channel.system_only:
                continue
            evidence = [EvidenceReference.of(row) for row in sorted((message, copy), key=lambda row: row.pk)]
            pairs: list[tuple[Any, Any]] = [(message, copy)]
            own, theirs = message.thread, copy.thread
            if own is not None and theirs is not None and not (own.is_record_attached() or theirs.is_record_attached()):
                pairs.append((own, theirs))
            for left, right in pairs:
                if left is None or right is None or left.pk == right.pk:
                    continue
                pair = type(left).same_as.for_pair(left.sudo(reason=SOURCE_IDENTITY_RULE), right)
                pair.statements.set(aspect="same_as", values={}, asserted_by=source, evidence=evidence)

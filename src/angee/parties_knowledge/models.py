"""A person's pages in the people vault: their folder, and the notes a source writes about them."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django_compose.models import Composable
from rebac import PermissionDenied, generic_target, system_context

from angee.base.querysets import row_lock_queryset

if TYPE_CHECKING:
    from angee.knowledge.models import Vault

PEOPLE_VAULT = "parties_knowledge.vault_people"
"""The resource handle of the people vault, provisioned by this addon's install tier (``Vault.objects.for_resource``).

One unowned vault holds a folder page per person (:meth:`PartyPages.folder_page`). Its readers and
writers are a vault's own; nobody reads it until a deployment grants it, but its administrators.
"""

FOLDER_ROLE = "folder"
"""The role a party's folder page is bound under (:meth:`PartyPages.folder_page`); a role grants nothing."""

SOURCED_TEXT_MARKER = "Newer text from the source, not written over this page's edits:"
"""The line that introduces a source's newer text appended below a person's edit of a sourced page."""


class SourcedWrite(StrEnum):
    """What :meth:`PartyPages.write_sourced_page` did with a source's text."""

    WRITTEN = "written"
    UNCHANGED = "unchanged"
    EDITED = "edited"


class PartyPages(Composable, extends="parties.Party"):
    """A party's folder page in a vault, and the notes a source writes into it.

    Both verbs write through knowledge's own owners (``PageManager.create_in``,
    ``RecordBindingManager.upsert``, ``MarkdownPageManager.write_body``) under the
    ambient scope: the current actor, or system work in a system context, as an import
    runs. The party is only the subject: an actor or sudo pinned on this row is not
    used, so an import that loaded the party through someone's scope still writes as
    system work.
    """

    class Meta:
        abstract = True

    def folder_page(self, *, vault: Vault, title: str) -> Any:
        """Return this party's folder page in ``vault``: the oldest live page bound to it under :data:`FOLDER_ROLE`.

        When it has none, create a folder page titled ``title`` (a title is unique
        in its vault) and bind it under that role. The party's row is locked
        before its folders are read, as ``RecordBindingManager.upsert`` locks a
        target, so two requests for one party serialize and the second finds the
        first's folder. A merge moves every folder of the merged party to the
        survivor: the oldest is its folder, none is made, and a person tidies the
        others. A person makes it by the vault's own permissions (the folder page
        and its binding are writes in the vault); an import, in a system context,
        as system work. The folder's pages read and write through the vault alone.
        """

        page_model = apps.get_model("knowledge", "Page")
        with transaction.atomic():
            found = self._oldest_bound_page(vault=vault, role=FOLDER_ROLE)
            if found is None:
                created = page_model.objects.create_in(vault, title=title, kind=page_model.PageKind.FOLDER)
                apps.get_model("knowledge", "RecordBinding").objects.upsert(target=self, page=created, role=FOLDER_ROLE)
                return created
            return _readable(page_model, found)

    def write_sourced_page(
        self, *, vault: Vault, role: str, folder_title: str, title: str, body: str,
        written: str | None, created_at: datetime | None = None,
    ) -> SourcedWrite:
        """Write a source's text ``body`` into this party's note bound to it under ``role``, never over a person's edit.

        The note is the oldest live markdown page of ``vault`` bound to the party
        under ``role`` (normalized as every role is: stripped, a slug; knowledge's
        own ``RecordBindingManager.DEFAULT_ROLE`` and :data:`FOLDER_ROLE` are
        refused), so a person may rename or move it and it stays the source's;
        after a merge the survivor's oldest is it, and none is made. When there is
        none, a note titled ``title`` is made under the party's folder
        (:meth:`folder_page`, ``folder_title``) and bound under ``role``: the title
        must be free in the vault. ``written`` is the text this source last wrote
        there, ``None`` for none (a directory mapping reads it from its link:
        ``DirectoryMapping.applied``): the compare-and-set token below, never a
        time. ``created_at`` is when the source says it wrote ``body``: a note this
        call makes takes it as its creation time (``PageManager.create_in``), and
        an existing note and the party's folder keep their own. The same text again,
        or an empty first one, writes nothing, not even the folder (``UNCHANGED``). A new note, or one
        that still holds ``written`` (an empty one when there is none), takes
        ``body``, compare-and-set on the hash it holds (``WRITTEN``). A note a
        person has edited since keeps their text, and the newer text is appended
        below it under a marker, quoted, so it is neither applied over theirs nor
        lost (``EDITED``); the source's record history keeps it too. A concurrent
        edit refuses the write (``StaleBodyError``). An import calls it as system
        work. The binding shows the note in the party's Pages group, by its title.
        """

        bindings = apps.get_model("knowledge", "RecordBinding")
        role = bindings.normalize_role(role)
        if role in (bindings.objects.DEFAULT_ROLE, FOLDER_ROLE):
            raise ValidationError({"role": f"{role!r} is a role of knowledge's own: name the source's text."})
        if body == (written or ""):
            return SourcedWrite.UNCHANGED
        page_model, markdown_model = apps.get_model("knowledge", "Page"), apps.get_model("knowledge", "MarkdownPage")
        bodies = markdown_model.objects
        with transaction.atomic():
            found = self._oldest_bound_page(vault=vault, role=role, page__markdown__isnull=False)
            if found is None:
                page_model.objects.require_titles_available(vault, (title,))
                folder = self.folder_page(vault=vault, title=folder_title)
                note = page_model.objects.create_in(vault, parent=folder, title=title, body=body, created_at=created_at)
                bindings.objects.upsert(target=self, page=note, role=role)
                return SourcedWrite.WRITTEN
            markdown = _readable(markdown_model, found)
            if markdown.body_hash == markdown.hash_body(written or ""):
                bodies.write_body(markdown, body, expected_hash=markdown.body_hash)
                return SourcedWrite.WRITTEN
            quoted = "\n".join(f"> {line}" if line else ">" for line in body.splitlines())
            bodies.append(markdown, f"{SOURCED_TEXT_MARKER}\n\n{quoted}", expected_hash=markdown.body_hash)
            return SourcedWrite.EDITED

    def _oldest_bound_page(self, *, vault: Vault, role: str, **filters: Any) -> Any | None:
        """Lock this party's row, then return the id of its oldest live page of ``vault`` bound under ``role``.

        The lock is the one ``RecordBindingManager.upsert`` takes on a target, so two
        requests for one party's page serialize and the second reads the first's binding.
        """

        bindings = apps.get_model("knowledge", "RecordBinding")
        reference = generic_target(bindings.require_saved(self, "party"))
        with system_context(reason="parties_knowledge.party_page"):
            row_lock_queryset(apps.get_model("parties", "Party"), no_key=True).get(pk=reference.object_id)
            return (
                bindings._base_manager.filter(
                    **reference.lookups(bindings, "target"),
                    role=role,
                    page__vault=vault,
                    page__is_trashed=False,
                    **filters,
                )
                .order_by("page_id")
                .values_list("page_id", flat=True)
                .first()
            )


def _readable(model: type[models.Model], pk: Any) -> Any:
    """Return the row ``pk`` as the caller reads it; refuse one the caller cannot read."""

    row = model._default_manager.filter(pk=pk).first()
    if row is None:
        raise PermissionDenied("The page is not readable.")
    return row

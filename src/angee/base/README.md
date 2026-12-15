# angee.base

The `angee-base` distribution provides one Django app, labelled `base`. It
supplies abstract records, fields, validation and query operations that addons
can share. Each addon owns its tables, domain rules and permission declarations.

## Declare a record

Use `AngeeModel` for a record whose public ID is its primary key. Choose
`AngeeDataModel` for an integer key with an opaque public ID and timestamps.
Both use Django managers and the model's REBAC policy.

```python
from django.db import models

from angee.base.models import AngeeDataModel
from angee.base.models.trash import TrashMixin


class Note(TrashMixin, AngeeDataModel, concrete=True):
    sqid_prefix = "note"
    title = models.CharField(max_length=200)

    class Meta:
        abstract = True
        rebac_resource_type = "notes/note"

    def __str__(self) -> str:
        return self.title
```

The source class stays abstract. `concrete=True` asks django-compose to build
the host's concrete model. The notes addon defines `notes/note` and its
permissions in `permissions.zed`.

## Query and change records

On the composed model, `Note.objects.with_actor(reader).from_public_id(key)`
returns a visible note or `None`. The default manager excludes trashed rows.
Use `Note.all_objects.with_actor(reader).trashed()` to list recoverable notes.
Both managers apply the reader's policy. Django uses the unfiltered
`_base_manager` for structural work such as loading related objects.

Put single-record operations on the model and reusable selections on its
queryset. For a custom note selection, subclass `TrashQuerySet` and declare
`objects = TrashManager.from_queryset(NoteQuerySet)()`. When embedding a
reader's selection in SQL, bind the actor and action before calling `scoped()`.

## Choose capabilities

| Need | Model declaration |
| --- | --- |
| Ownership and attribution | `OwnerMixin` in `models.ownership` includes `AuditMixin`. |
| Direct sharing | `SharingMixin` in `models.sharing` exposes the relations named in `rebac_grantable`. |
| Editing child rows together | `OwnedLinesMixin` in `models.lines` limits edits to `owned_relations`. |
| Generic parent | `RecordRefMixin` owns the pointer lifecycle. `ParentAccessMixin` admits new rows through `insert_for_parent()`. `ParentQuerySet.for_parent()` selects children. |
| State changes | `StateTransitionsMixin` in `models.transitions` guards declared transitions. |
| Trees | `HierarchyMixin` in `models.hierarchy` moves a subtree through `reparent()`. |
| Retention | `AppendOnlyModel` in `models.append_only` restricts edits and deletions. |

## App lifecycle

The package manifest declares the addon. `BaseConfig.ready()` registers Django
checks and signals and binds composed permission files. Provisioning syncs
those policies after tables exist. REBAC stores relationships and evaluates
access. The app's only concrete model, `GrantOrigin`, records which grants
remain in force when one contributor releases its claims.

"""Migration template: retire circles, their memberships and the memberships' history, rows included.

Circles left the framework; a consumer addon may provide the replacement. This
migration drops the circle data and cannot bring it back: export it, or import it
into the replacement, first, and keep a pre-upgrade backup to return to the
previous release.

Copy this module into the host's ``runtime/parties/migrations/`` under the host's
next migration name, then replace the placeholder dependency below with the
host's own explicit migration (never ``__latest__``); a host may instead subclass
``Migration`` here and declare its own ``dependencies``. The drop guard refuses an
autodetected or pending deletion of a table that holds rows unless its migration
declares it, and these three are declared (``IntendedDeleteModel``). A host whose
circle tables hold no rows needs no template: ``makemigrations`` writes the same
deletions.
"""

from django.db import migrations
from django_compose.operations import IntendedDeleteModel


class Migration(migrations.Migration):
    # Placeholder: the host's latest ``parties`` migration, which still has the circle models.
    dependencies = [("parties", "HOST_MIGRATION_WITH_THE_CIRCLES")]
    operations = [
        IntendedDeleteModel("HistoricalCircleMember"),
        IntendedDeleteModel("CircleMember"),
        IntendedDeleteModel("Circle"),
    ]

"""Contact statement fields contributed by a native test-only addon."""

from typing import Any, cast

from django.db import models
from django_compose.models import Composable

from angee.provenance.statements import Aspect, SourceKind, StatementRecords


class PersonFavourites(Composable, extends="parties.Person"):
    """A consumer donor's own person columns and their statement groups, composed into the test person.

    Directory mappings (``angee.parties.backends.DirectoryMapping``) state them
    from a source's fields; a person's own statement outranks the directory's.
    """

    favourite_colour = models.CharField(max_length=40, blank=True, default="")
    favourite_number = models.IntegerField(null=True, blank=True)
    statements: Any = StatementRecords(
        aspects={
            "colour": Aspect(
                fields=("favourite_colour",),
                precedence=cast(tuple[SourceKind, ...], (SourceKind.PERSON, SourceKind.DIRECTORY)),
            ),
            "number": Aspect(
                fields=("favourite_number",),
                precedence=cast(tuple[SourceKind, ...], (SourceKind.PERSON, SourceKind.DIRECTORY)),
            ),
        },
    )

    class Meta:
        abstract = True


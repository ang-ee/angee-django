"""Public identity is a projection of one Django primary key."""

from typing import Any, ClassVar

from django.db import models

from angee.base.fields.identity import SqidField
from angee.base.identity import primary_key, public_id_for


class PublicIdentity(models.Model):
    class Meta:
        abstract = True

    @property
    def public_id(self) -> str:
        return self.public_id_from_pk(self.pk)

    @classmethod
    def public_id_from_pk(cls, value: Any) -> str:
        return public_id_for(cls, value)

    @classmethod
    def public_id_lookup(cls, value: str) -> dict[str, Any]:
        key = primary_key(cls, value)
        return {"pk": key} if key is not None else {"pk__in": ()}


class SqidMixin(PublicIdentity):
    """Declare only a prefix on a concrete model. The virtual field adds no column."""

    sqid_prefix: ClassVar[str] = ""
    sqid = SqidField(min_length=8)

    class Meta:
        abstract = True


def public_id_of(instance: models.Model) -> str:
    return public_id_for(type(instance), instance.pk)

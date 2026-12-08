"""Canonical concrete tags models for the bare-Django test runtime.

Permission queries resolve the tag assignment backings, so register the models
during Django model population, before permission signals connect. One concrete model per
resource type.
"""

from angee.tags.models import Tag as AbstractTag
from angee.tags.models import TagAssignment as AbstractTagAssignment
from angee.tags.models import TagCategory as AbstractTagCategory
from angee.tags.testing.consumer.models import TagConsumerFields


class TagCategory(AbstractTagCategory):
    """Concrete tag category used by tags tests."""

    class Meta(AbstractTagCategory.Meta):
        """Django model options for the canonical test tag category."""

        abstract = False
        app_label = "tags"
        db_table = "test_tags_category"
        rebac_resource_type = "tags/tag_category"


class Tag(TagConsumerFields, AbstractTag):
    """Concrete tag carrying an ordinary consumer marker unrelated to visibility.

    ``shared_marker`` stands for a field a consumer adds to the shared vocabulary;
    the tags tests pin that it never controls who reads a tag.
    """

    class Meta(AbstractTag.Meta):
        """Django model options for the canonical test tag."""

        abstract = False
        app_label = "tags"
        db_table = "test_tags_tag"
        rebac_resource_type = "tags/tag"



class TagAssignment(AbstractTagAssignment):
    """Concrete polymorphic tag edge used by tags tests."""

    class Meta(AbstractTagAssignment.Meta):
        """Django model options for the canonical test tag assignment."""

        abstract = False
        app_label = "tags"
        db_table = "test_tags_assignment"
        rebac_resource_type = "tags/tag_assignment"




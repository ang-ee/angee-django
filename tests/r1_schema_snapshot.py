"""R1 affected models composed at 2444c50570, before later policy and parent changes.

Values were captured from ProjectState, independently of the migration operations.
Keep this historical baseline frozen; current schema changes belong to later migrations.
"""

import django.db.models.deletion
import django.db.models.functions.comparison
import django.db.models.functions.text
import django.db.models.manager
import simple_history.models
from django.conf import settings
from django.db import models

import angee.base.fields.implementation
import angee.base.fields.ordering
import angee.base.fields.state
import angee.base.models.audit
import angee.graphql.mixins

APP_MODELS = {
    "extraction": ["extraction", "extractionlineage", "extractionpage", "extractionpart", "extractionsource"],
    "messaging": [
        "channel",
        "fragment",
        "historicalmessagesameaspair",
        "historicalmessagesameaspairstatement",
        "historicalreaction",
        "historicalthread",
        "historicalthreadattachment",
        "historicalthreadfollower",
        "historicalthreadsameaspair",
        "historicalthreadsameaspairstatement",
        "message",
        "messageedge",
        "messagesameaspair",
        "messagesameaspairstatement",
        "messagestar",
        "messagesubtype",
        "part",
        "reaction",
        "recipient",
        "thread",
        "threadattachment",
        "threadfollower",
        "threadnotification",
        "threadsameaspair",
        "threadsameaspairstatement",
    ],
    "projects": [
        "activity",
        "activitytype",
        "historicallink",
        "historicalmilestone",
        "historicalmilestonestatement",
        "historicalparticipant",
        "historicalproject",
        "historicalprojectbinding",
        "historicalprojectstatement",
        "historicaltask",
        "historicaltaskrelation",
        "historicaltaskstatement",
        "link",
        "milestone",
        "milestonestatement",
        "participant",
        "project",
        "projectbinding",
        "projectstatement",
        "task",
        "taskrelation",
        "taskstatement",
    ],
    "proposals": [
        "answer",
        "call",
        "historicalproposal",
        "historicalround",
        "note",
        "proposal",
        "proposalsrole",
        "review",
        "round",
        "topic",
    ],
    "storage": [
        "backend",
        "blob",
        "drive",
        "file",
        "fileattachment",
        "folder",
        "historicalfile",
        "historicalfileattachment",
        "historicalfolder",
        "mimetype",
        "storagerole",
    ],
    "tags": [
        "historicaltag",
        "historicaltagassignment",
        "historicaltagcategory",
        "tag",
        "tagassignment",
        "tagcategory",
        "tagrole",
    ],
}

MODELS = {
    ("extraction", "extraction"): (
        "Extraction",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            ("revision", models.PositiveIntegerField(default=1, editable=False)),
            (
                "lineage",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="revisions",
                    to="extraction.extractionlineage",
                ),
            ),
            ("reuse_key", models.CharField(editable=False, max_length=64, unique=True)),
            ("outcome", models.JSONField(editable=False)),
            ("schema_id", models.CharField(editable=False, max_length=255)),
            ("schema_digest", models.CharField(editable=False, max_length=64)),
            ("schema", models.JSONField(editable=False)),
            (
                "profile",
                angee.base.fields.implementation.ImplClassField(
                    editable=False, max_length=100, registry_setting="ANGEE_EXTRACTION_PROFILE_CLASSES"
                ),
            ),
            (
                "model",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="extraction_evidence",
                    to="agents.inferencemodel",
                ),
            ),
            (
                "recognition_model",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="recognition_extraction_evidence",
                    to="agents.inferencemodel",
                ),
            ),
            ("profile_config", models.JSONField(default=dict, editable=False)),
            ("result", models.JSONField(editable=False)),
            ("document_map", models.JSONField(default=list, editable=False)),
            ("retired_identities", models.JSONField(default=list, editable=False)),
            (
                "file",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="extractions",
                    to="storage.file",
                ),
            ),
            (
                "message",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="extractions",
                    to="messaging.message",
                ),
            ),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(fields=("lineage", "revision"), name="uniq_extraction_revision"),
                models.CheckConstraint(
                    condition=models.Q(
                        models.Q(("file__isnull", False), ("message__isnull", True)),
                        models.Q(("file__isnull", True), ("message__isnull", False)),
                        _connector="OR",
                    ),
                    name="extraction_one_target",
                ),
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_356751_idx")
            ],
            "ordering": ("lineage_id", "-revision"),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("extraction", "extractionlineage"): (
        "ExtractionLineage",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            ("identity", models.CharField(editable=False, max_length=64, unique=True)),
            (
                "head",
                models.ForeignKey(
                    null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="extraction.extraction"
                ),
            ),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_78bd90_idx")
            ],
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("extraction", "extractionpage"): (
        "ExtractionPage",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "extraction",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="pages", to="extraction.extraction"
                ),
            ),
            (
                "source",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="pages", to="extraction.extractionsource"
                ),
            ),
            ("position", models.PositiveIntegerField(editable=False)),
            ("source_page", models.PositiveIntegerField(editable=False)),
            ("width", models.PositiveIntegerField(editable=False)),
            ("height", models.PositiveIntegerField(editable=False)),
            ("dpi", models.PositiveIntegerField(editable=False)),
            ("duration_ms", models.PositiveIntegerField(default=0, editable=False)),
            ("provider_metadata", models.JSONField(default=dict, editable=False)),
            (
                "carrier_file",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="extraction_pages",
                    to="storage.file",
                ),
            ),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(fields=("extraction", "position"), name="uniq_extraction_page_position"),
                models.UniqueConstraint(fields=("source", "source_page"), name="uniq_extraction_source_page"),
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_80386a_idx")
            ],
            "ordering": ("position",),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("extraction", "extractionpart"): (
        "ExtractionPart",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "extraction",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="parts", to="extraction.extraction"
                ),
            ),
            (
                "source",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="parts", to="extraction.extractionsource"
                ),
            ),
            ("position", models.PositiveIntegerField(editable=False)),
            ("source_page", models.PositiveIntegerField(blank=True, editable=False, null=True)),
            ("mime_type", models.CharField(editable=False, max_length=200)),
            (
                "kind",
                angee.base.fields.state.StateField(
                    choices=[
                        ("structured", "Structured"),
                        ("native_text", "Native text"),
                        ("recognized_text", "Recognized text"),
                    ],
                    db_index=True,
                    editable=False,
                    max_length=15,
                ),
            ),
            ("method", models.CharField(editable=False, max_length=128)),
            ("content_hash", models.CharField(editable=False, max_length=64)),
            ("width", models.PositiveIntegerField(blank=True, editable=False, null=True)),
            ("height", models.PositiveIntegerField(blank=True, editable=False, null=True)),
            ("dpi", models.PositiveIntegerField(blank=True, editable=False, null=True)),
            (
                "carrier_file",
                models.ForeignKey(
                    editable=False,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="extraction_parts",
                    to="storage.file",
                ),
            ),
            ("carrier_digest", models.CharField(editable=False, max_length=64)),
            ("metadata", models.JSONField(default=dict, editable=False)),
            ("duration_ms", models.PositiveIntegerField(default=0, editable=False)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(fields=("extraction", "position"), name="uniq_extraction_part_position")
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_525661_idx")
            ],
            "ordering": ("position",),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("extraction", "extractionsource"): (
        "ExtractionSource",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "content_type",
                models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="contenttypes.contenttype"),
            ),
            ("object_id", models.PositiveBigIntegerField()),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "extraction",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="sources", to="extraction.extraction"
                ),
            ),
            (
                "file",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="extraction_sources",
                    to="storage.file",
                ),
            ),
            (
                "message_part",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="extraction_sources",
                    to="messaging.part",
                ),
            ),
            ("position", models.PositiveIntegerField(editable=False)),
            ("content_hash", models.CharField(editable=False, max_length=64)),
            ("mime_type", models.CharField(editable=False, max_length=200)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(fields=("extraction", "position"), name="uniq_extraction_source_position"),
                models.CheckConstraint(
                    condition=models.Q(
                        models.Q(("file__isnull", False), ("message_part__isnull", True)),
                        models.Q(("file__isnull", True), ("message_part__isnull", False)),
                        _connector="OR",
                    ),
                    name="extraction_source_one_input",
                ),
                models.UniqueConstraint(
                    fields=("extraction", "content_type", "object_id"), name="uniq_extraction_source_record"
                ),
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_d38455_idx")
            ],
            "ordering": ("position",),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("messaging", "historicalreaction"): (
        "HistoricalReaction",
        [
            ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
            ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            (
                "changeset",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.ANGEE_CHANGESET_MODEL,
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            ("reaction", models.CharField(max_length=64)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "message",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="messaging.message",
                ),
            ),
            (
                "handle",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="parties.handle",
                ),
            ),
            ("history_id", models.AutoField(primary_key=True, serialize=False)),
            ("history_date", models.DateTimeField(db_index=True)),
            ("history_change_reason", models.TextField(null=True)),
            (
                "history_type",
                models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
            ),
            (
                "history_user",
                models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
        ],
        {
            "constraints": [],
            "get_latest_by": ("history_date", "history_id"),
            "indexes": [],
            "ordering": ("-history_date", "-history_id"),
            "verbose_name": "historical reaction",
            "verbose_name_plural": "historical reactions",
        },
        (simple_history.models.HistoricalChanges, models.Model),
        [],
    ),
    ("messaging", "historicalthread"): (
        "HistoricalThread",
        [
            ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
            ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            (
                "changeset",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.ANGEE_CHANGESET_MODEL,
                ),
            ),
            (
                "home_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "platform",
                angee.base.fields.state.StateField(
                    choices=[
                        ("email", "Email"),
                        ("phone", "Phone"),
                        ("discord", "Discord"),
                        ("imessage", "iMessage"),
                        ("matrix", "Matrix"),
                        ("signal", "Signal"),
                        ("slack", "Slack"),
                        ("telegram", "Telegram"),
                        ("whatsapp", "WhatsApp"),
                        ("youtube", "YouTube"),
                        ("facebook", "Facebook"),
                        ("instagram", "Instagram"),
                        ("linkedin", "LinkedIn"),
                        ("twitter", "Twitter"),
                        ("other", "Other"),
                    ],
                    db_index=True,
                    default="email",
                    max_length=9,
                ),
            ),
            (
                "modality",
                angee.base.fields.state.StateField(
                    choices=[
                        ("email_thread", "Email thread"),
                        ("direct", "Direct"),
                        ("group", "Group"),
                        ("status", "Status updates"),
                        ("public_thread", "Public thread"),
                    ],
                    db_index=True,
                    default="email_thread",
                    max_length=13,
                ),
            ),
            (
                "visibility",
                angee.base.fields.state.StateField(
                    choices=[
                        ("public", "Public"),
                        ("unlisted", "Unlisted"),
                        ("private", "Private"),
                        ("restricted", "Restricted"),
                    ],
                    db_index=True,
                    default="private",
                    max_length=10,
                ),
            ),
            ("external_id", models.TextField(blank=True, default="")),
            ("metadata", models.JSONField(blank=True, default=dict)),
            ("host_broadcasts_changes", models.BooleanField(default=False)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "merged_into",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="messaging.thread",
                ),
            ),
            (
                "owner",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "home_content_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "channel",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="messaging.channel",
                ),
            ),
            (
                "title",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="messaging.fragment",
                ),
            ),
            ("history_id", models.AutoField(primary_key=True, serialize=False)),
            ("history_date", models.DateTimeField(db_index=True)),
            ("history_change_reason", models.TextField(null=True)),
            (
                "history_type",
                models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
            ),
            (
                "history_user",
                models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
        ],
        {
            "constraints": [],
            "get_latest_by": ("history_date", "history_id"),
            "indexes": [],
            "ordering": ("-history_date", "-history_id"),
            "verbose_name": "historical thread",
            "verbose_name_plural": "historical threads",
        },
        (simple_history.models.HistoricalChanges, models.Model),
        [],
    ),
    ("messaging", "historicalthreadattachment"): (
        "HistoricalThreadAttachment",
        [
            ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
            ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            (
                "changeset",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.ANGEE_CHANGESET_MODEL,
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            ("object_id", models.PositiveBigIntegerField()),
            (
                "role",
                angee.base.fields.state.StateField(
                    choices=[("chatter", "Chatter"), ("source", "Source")],
                    db_index=True,
                    default="chatter",
                    max_length=7,
                ),
            ),
            ("label", models.CharField(blank=True, default="", max_length=256)),
            ("metadata", models.JSONField(blank=True, default=dict)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "thread",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="messaging.thread",
                ),
            ),
            (
                "content_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            ("history_id", models.AutoField(primary_key=True, serialize=False)),
            ("history_date", models.DateTimeField(db_index=True)),
            ("history_change_reason", models.TextField(null=True)),
            (
                "history_type",
                models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
            ),
            (
                "history_user",
                models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
        ],
        {
            "constraints": [],
            "get_latest_by": ("history_date", "history_id"),
            "indexes": [],
            "ordering": ("-history_date", "-history_id"),
            "verbose_name": "historical thread attachment",
            "verbose_name_plural": "historical thread attachments",
        },
        (simple_history.models.HistoricalChanges, models.Model),
        [],
    ),
    ("messaging", "historicalthreadfollower"): (
        "HistoricalThreadFollower",
        [
            ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
            ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            (
                "changeset",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.ANGEE_CHANGESET_MODEL,
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "notification_policy",
                angee.base.fields.state.StateField(
                    choices=[("inbox", "Inbox"), ("email", "Email"), ("muted", "Muted")],
                    db_index=True,
                    default="inbox",
                    max_length=5,
                ),
            ),
            ("subtype_keys", models.JSONField(blank=True, default=list)),
            ("metadata", models.JSONField(blank=True, default=dict)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "thread",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="messaging.thread",
                ),
            ),
            (
                "attachment",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="messaging.threadattachment",
                ),
            ),
            (
                "party",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    related_query_name="thread_followers",
                    to="parties.party",
                ),
            ),
            ("history_id", models.AutoField(primary_key=True, serialize=False)),
            ("history_date", models.DateTimeField(db_index=True)),
            ("history_change_reason", models.TextField(null=True)),
            (
                "history_type",
                models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
            ),
            (
                "history_user",
                models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
        ],
        {
            "constraints": [],
            "get_latest_by": ("history_date", "history_id"),
            "indexes": [],
            "ordering": ("-history_date", "-history_id"),
            "verbose_name": "historical thread follower",
            "verbose_name_plural": "historical thread followers",
        },
        (simple_history.models.HistoricalChanges, models.Model),
        [],
    ),
    ("messaging", "message"): (
        "Message",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("revision", models.PositiveIntegerField(default=1, editable=False)),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            ("is_trashed", models.BooleanField(db_index=True, default=False, editable=False)),
            ("trashed_at", models.DateTimeField(blank=True, editable=False, null=True)),
            (
                "trashed_by",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            ("trash_reason", models.TextField(blank=True, default="", editable=False)),
            (
                "merged_into",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="merged_from",
                    to="messaging.message",
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "thread",
                models.ForeignKey(
                    blank=True,
                    db_index=False,
                    null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="messages",
                    to="messaging.thread",
                ),
            ),
            (
                "channel",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="messaging_messages",
                    to="messaging.channel",
                ),
            ),
            (
                "sender",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="sent_messages",
                    to="parties.handle",
                ),
            ),
            (
                "original_author",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "parent",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="replies",
                    to="messaging.message",
                ),
            ),
            (
                "platform",
                angee.base.fields.state.StateField(
                    choices=[
                        ("email", "Email"),
                        ("phone", "Phone"),
                        ("discord", "Discord"),
                        ("imessage", "iMessage"),
                        ("matrix", "Matrix"),
                        ("signal", "Signal"),
                        ("slack", "Slack"),
                        ("telegram", "Telegram"),
                        ("whatsapp", "WhatsApp"),
                        ("youtube", "YouTube"),
                        ("facebook", "Facebook"),
                        ("instagram", "Instagram"),
                        ("linkedin", "LinkedIn"),
                        ("twitter", "Twitter"),
                        ("other", "Other"),
                    ],
                    db_index=True,
                    default="email",
                    max_length=9,
                ),
            ),
            (
                "direction",
                angee.base.fields.state.StateField(
                    choices=[("inbound", "Inbound"), ("outbound", "Outbound"), ("internal", "Internal")],
                    db_index=True,
                    default="inbound",
                    max_length=8,
                ),
            ),
            (
                "status",
                angee.base.fields.state.StateField(
                    choices=[
                        ("draft", "Draft"),
                        ("queued", "Queued"),
                        ("sent", "Sent"),
                        ("synced", "Synced"),
                        ("edited", "Edited"),
                        ("failed", "Failed"),
                        ("uncertain", "Uncertain"),
                    ],
                    db_index=True,
                    default="synced",
                    max_length=9,
                ),
            ),
            (
                "message_type",
                angee.base.fields.state.StateField(
                    choices=[
                        ("comment", "Comment"),
                        ("email", "Email"),
                        ("chat", "Chat"),
                        ("notification", "Notification"),
                    ],
                    db_index=True,
                    default="comment",
                    max_length=12,
                ),
            ),
            (
                "subtype",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="messages",
                    to="messaging.messagesubtype",
                ),
            ),
            ("external_id", models.TextField(blank=True, default="")),
            ("preview", models.CharField(blank=True, default="", max_length=512)),
            ("sent_at", models.DateTimeField(blank=True, db_index=True, null=True)),
            ("received_at", models.DateTimeField(blank=True, null=True)),
            ("scheduled_at", models.DateTimeField(blank=True, null=True)),
            ("delivery_lease_until", models.DateTimeField(blank=True, null=True)),
            (
                "delivery_admission_kind",
                angee.base.fields.implementation.ImplClassField(
                    create_only=True,
                    default="unguarded",
                    editable=False,
                    max_length=100,
                    registry_setting="ANGEE_MESSAGING_DELIVERY_ADMISSION_CLASSES",
                ),
            ),
            ("delivery_admission", models.JSONField(blank=True, default=dict, editable=False)),
            ("delivery_superseded", models.BooleanField(default=False, editable=False)),
            ("delivery_claim", models.UUIDField(blank=True, editable=False, null=True)),
            ("delivery_started_at", models.DateTimeField(blank=True, editable=False, null=True)),
            ("delivery_possibly_accepted", models.BooleanField(default=False, editable=False)),
            ("delivery_operator_only", models.BooleanField(default=False, editable=False)),
            ("delivery_reconcile_attempts", models.PositiveSmallIntegerField(default=0, editable=False)),
            (
                "acknowledged_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            ("edit_history", models.JSONField(blank=True, default=list)),
            ("metadata", models.JSONField(blank=True, default=dict)),
        ],
        {
            "abstract": False,
            "base_manager_name": "unscoped_objects",
            "constraints": [
                models.UniqueConstraint(
                    models.F("channel"),
                    django.db.models.functions.text.MD5("external_id"),
                    condition=models.Q(models.Q(("external_id", ""), _negated=True), ("channel__isnull", False)),
                    name="uq_message_channel_external_id",
                )
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="messaging_m_root_co_4c763c_idx"),
                models.Index(
                    condition=models.Q(("delivery_admission_kind", "unguarded"), _negated=True),
                    fields=["delivery_admission_kind", "-id"],
                    name="ix_message_delivery_admit",
                ),
                models.Index(
                    condition=models.Q(("delivery_operator_only", False), ("status", "uncertain")),
                    fields=["id"],
                    name="ix_message_uncertain",
                ),
                models.Index(
                    condition=models.Q(("scheduled_at__isnull", False)),
                    fields=["scheduled_at"],
                    name="ix_message_due_hold",
                ),
                models.Index(
                    condition=models.Q(("delivery_lease_until__isnull", False)),
                    fields=["delivery_lease_until"],
                    name="ix_message_delivery_lease",
                ),
                models.Index(
                    models.F("thread"),
                    django.db.models.functions.comparison.Coalesce("sent_at", "created_at"),
                    models.F("id"),
                    name="ix_message_thread_order_id",
                ),
                models.Index(fields=["thread", "id"], name="ix_message_thread_id"),
                models.Index(
                    django.db.models.functions.text.MD5("external_id"),
                    condition=models.Q(("external_id", ""), _negated=True),
                    name="ix_message_external_id_md5",
                ),
            ],
            "ordering": ("-sent_at", "sqid"),
        },
        (angee.graphql.mixins.ChangeBroadcastMixin, models.Model),
        [("objects", django.db.models.manager.Manager()), ("unscoped_objects", django.db.models.manager.Manager())],
    ),
    ("messaging", "messageedge"): (
        "MessageEdge",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "src",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="edges_out", to="messaging.message"
                ),
            ),
            (
                "dst",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="edges_in", to="messaging.message"
                ),
            ),
            (
                "kind",
                angee.base.fields.state.StateField(
                    choices=[
                        ("quote", "Quote"),
                        ("mention", "Mention"),
                        ("crosspost", "Crosspost"),
                        ("forward", "Forward"),
                    ],
                    db_index=True,
                    default="quote",
                    max_length=9,
                ),
            ),
            (
                "fragment",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="edges",
                    to="messaging.fragment",
                ),
            ),
            ("confidence", models.FloatField(default=1.0)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(fields=("src", "dst", "kind"), name="uq_message_edge_src_dst_kind")
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="messaging_m_root_co_45d8e3_idx"),
                models.Index(fields=["src", "dst"], name="messaging_m_src_id_f8c09e_idx"),
                models.Index(fields=["dst", "src"], name="messaging_m_dst_id_d2194e_idx"),
            ],
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("messaging", "part"): (
        "Part",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "message",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="parts", to="messaging.message"
                ),
            ),
            (
                "parent",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="children",
                    to="messaging.part",
                ),
            ),
            ("position", models.PositiveIntegerField(default=0)),
            ("type", models.CharField(default="text/plain", max_length=128)),
            (
                "disposition",
                angee.base.fields.state.StateField(
                    choices=[("inline", "Inline"), ("attachment", "Attachment")],
                    db_index=True,
                    default="inline",
                    max_length=10,
                ),
            ),
            (
                "role",
                angee.base.fields.state.StateField(
                    choices=[
                        ("body", "Body"),
                        ("title", "Title"),
                        ("quoted", "Quoted"),
                        ("signature", "Signature"),
                        ("header", "Header"),
                    ],
                    db_index=True,
                    default="body",
                    max_length=9,
                ),
            ),
            ("cid", models.CharField(blank=True, default="", max_length=4096)),
            ("name", models.CharField(blank=True, default="", max_length=512)),
            (
                "fragment",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="parts",
                    to="messaging.fragment",
                ),
            ),
            (
                "file",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="message_parts",
                    to="storage.file",
                ),
            ),
        ],
        {
            "abstract": False,
            "base_manager_name": "unscoped_objects",
            "constraints": [
                models.UniqueConstraint(
                    condition=models.Q(("role", "title")), fields=("message",), name="uq_part_message_title"
                )
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="messaging_p_root_co_a58db0_idx")
            ],
            "ordering": ("message", "position", "sqid"),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("unscoped_objects", django.db.models.manager.Manager())],
    ),
    ("messaging", "reaction"): (
        "Reaction",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "message",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="reactions", to="messaging.message"
                ),
            ),
            (
                "handle",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="reactions",
                    to="parties.handle",
                ),
            ),
            ("reaction", models.CharField(max_length=64)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(
                    condition=models.Q(("handle__isnull", False)),
                    fields=("message", "handle", "reaction"),
                    name="uq_reaction_message_handle_reaction",
                )
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="messaging_r_root_co_bbf737_idx")
            ],
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("messaging", "recipient"): (
        "Recipient",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "thread",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="recipients",
                    to="messaging.thread",
                ),
            ),
            (
                "message",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="recipients", to="messaging.message"
                ),
            ),
            (
                "handle",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="recipient_rows", to="parties.handle"
                ),
            ),
            (
                "role",
                angee.base.fields.state.StateField(
                    choices=[("to", "To"), ("cc", "Cc"), ("bcc", "Bcc")], db_index=True, default="to", max_length=3
                ),
            ),
            ("address", models.CharField(blank=True, db_default="", default="", editable=False, max_length=512)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(
                    fields=("message", "handle", "role", "address"), name="uq_recipient_message_handle_role_address"
                )
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="messaging_r_root_co_9b01d7_idx")
            ],
            "ordering": ("role", "sqid"),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("messaging", "thread"): (
        "Thread",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "merged_into",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="merged_from",
                    to="messaging.thread",
                ),
            ),
            (
                "owner",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "home_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "home_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "channel",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="messaging_threads",
                    to="messaging.channel",
                ),
            ),
            (
                "platform",
                angee.base.fields.state.StateField(
                    choices=[
                        ("email", "Email"),
                        ("phone", "Phone"),
                        ("discord", "Discord"),
                        ("imessage", "iMessage"),
                        ("matrix", "Matrix"),
                        ("signal", "Signal"),
                        ("slack", "Slack"),
                        ("telegram", "Telegram"),
                        ("whatsapp", "WhatsApp"),
                        ("youtube", "YouTube"),
                        ("facebook", "Facebook"),
                        ("instagram", "Instagram"),
                        ("linkedin", "LinkedIn"),
                        ("twitter", "Twitter"),
                        ("other", "Other"),
                    ],
                    db_index=True,
                    default="email",
                    max_length=9,
                ),
            ),
            (
                "modality",
                angee.base.fields.state.StateField(
                    choices=[
                        ("email_thread", "Email thread"),
                        ("direct", "Direct"),
                        ("group", "Group"),
                        ("status", "Status updates"),
                        ("public_thread", "Public thread"),
                    ],
                    db_index=True,
                    default="email_thread",
                    max_length=13,
                ),
            ),
            (
                "visibility",
                angee.base.fields.state.StateField(
                    choices=[
                        ("public", "Public"),
                        ("unlisted", "Unlisted"),
                        ("private", "Private"),
                        ("restricted", "Restricted"),
                    ],
                    db_index=True,
                    default="private",
                    max_length=10,
                ),
            ),
            ("external_id", models.TextField(blank=True, default="")),
            (
                "title",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to="messaging.fragment",
                ),
            ),
            ("message_count", models.PositiveIntegerField(db_index=True, default=0)),
            ("last_message_at", models.DateTimeField(blank=True, db_index=True, null=True)),
            ("metadata", models.JSONField(blank=True, default=dict)),
            ("host_broadcasts_changes", models.BooleanField(default=False)),
            ("groups", models.ManyToManyField(blank=True, related_name="threads", to="spaces.group")),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(
                    models.F("channel"),
                    models.F("platform"),
                    django.db.models.functions.text.MD5("external_id"),
                    condition=models.Q(("channel__isnull", False), models.Q(("external_id", ""), _negated=True)),
                    name="uq_thread_channel_external_id",
                ),
                models.UniqueConstraint(
                    models.F("platform"),
                    django.db.models.functions.text.MD5("external_id"),
                    condition=models.Q(("channel__isnull", True), models.Q(("external_id", ""), _negated=True)),
                    name="uq_thread_local_external_id",
                ),
                models.CheckConstraint(
                    condition=models.Q(("channel__isnull", True), ("owner__isnull", True), _connector="OR"),
                    name="ck_thread_channel_ownerless",
                ),
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["home_content_type", "home_object_id"], name="messaging_t_home_co_84c53e_idx")
            ],
            "ordering": (models.OrderBy(models.F("last_message_at"), descending=True, nulls_last=True), "sqid"),
        },
        (angee.graphql.mixins.ChangeBroadcastMixin, models.Model),
        [("_angee_base", django.db.models.manager.Manager()), ("objects", django.db.models.manager.Manager())],
    ),
    ("messaging", "threadattachment"): (
        "ThreadAttachment",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "thread",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="attachments", to="messaging.thread"
                ),
            ),
            (
                "content_type",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="+", to="contenttypes.contenttype"
                ),
            ),
            ("object_id", models.PositiveBigIntegerField()),
            (
                "role",
                angee.base.fields.state.StateField(
                    choices=[("chatter", "Chatter"), ("source", "Source")],
                    db_index=True,
                    default="chatter",
                    max_length=7,
                ),
            ),
            ("label", models.CharField(blank=True, default="", max_length=256)),
            ("metadata", models.JSONField(blank=True, default=dict)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(
                    condition=models.Q(("role", "chatter")),
                    fields=("content_type", "object_id"),
                    name="uq_thread_attachment_target_chatter",
                ),
                models.UniqueConstraint(
                    condition=models.Q(("role", "source")),
                    fields=("thread", "content_type", "object_id", "role"),
                    name="uq_thread_attachment_source_edge",
                ),
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="messaging_t_root_co_20d093_idx"),
                models.Index(fields=["content_type", "object_id", "role"], name="messaging_t_content_348eb9_idx"),
            ],
            "ordering": ("-created_at", "sqid"),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("messaging", "threadfollower"): (
        "ThreadFollower",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "thread",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="followers", to="messaging.thread"
                ),
            ),
            (
                "attachment",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="followers",
                    to="messaging.threadattachment",
                ),
            ),
            (
                "party",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="+",
                    related_query_name="thread_followers",
                    to="parties.party",
                ),
            ),
            (
                "notification_policy",
                angee.base.fields.state.StateField(
                    choices=[("inbox", "Inbox"), ("email", "Email"), ("muted", "Muted")],
                    db_index=True,
                    default="inbox",
                    max_length=5,
                ),
            ),
            ("subtype_keys", models.JSONField(blank=True, default=list)),
            (
                "last_read_message",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to="messaging.message",
                ),
            ),
            ("metadata", models.JSONField(blank=True, default=dict)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(fields=("thread", "party"), name="uq_thread_follower_thread_party")
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="messaging_t_root_co_d6236c_idx"),
                models.Index(fields=["party", "thread"], name="ix_follower_party_thread"),
            ],
            "ordering": ("party_id", "sqid"),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("projects", "activity"): (
        "Activity",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            ("title", models.CharField(db_default="", default="", editable=False, max_length=240)),
            (
                "assignee",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "activity_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="projects.activitytype",
                    to_field="key",
                ),
            ),
            ("due_date", models.DateField(blank=True, db_default=None, default=None, editable=False, null=True)),
            (
                "state",
                angee.base.fields.state.StateField(
                    choices=[("open", "Open"), ("done", "Done"), ("dropped", "Dropped")],
                    db_default="open",
                    db_index=True,
                    default="open",
                    editable=False,
                    max_length=7,
                ),
            ),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="projects_ac_root_co_35ef67_idx")
            ],
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("proposals", "call"): (
        "Call",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            ("name", models.CharField(db_default="", default="", editable=False, max_length=240)),
            ("body", models.TextField(blank=True, db_default="", default="", editable=False)),
            (
                "team",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to="spaces.group",
                ),
            ),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [],
            "default_manager_name": "objects",
            "indexes": [],
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("proposals", "historicalround"): (
        "HistoricalRound",
        [
            ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
            ("revision", models.PositiveIntegerField(default=1, editable=False)),
            ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            (
                "changeset",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.ANGEE_CHANGESET_MODEL,
                ),
            ),
            ("name", models.CharField(max_length=240)),
            (
                "roster_visibility",
                angee.base.fields.state.StateField(
                    choices=[("hidden", "Hidden"), ("named", "Named"), ("status", "Status")],
                    db_index=True,
                    default="hidden",
                    max_length=6,
                ),
            ),
            (
                "clarification_askers",
                angee.base.fields.state.StateField(
                    choices=[("hidden", "Hidden"), ("named", "Named")], db_index=True, default="hidden", max_length=6
                ),
            ),
            (
                "opening_policy",
                angee.base.fields.state.StateField(
                    choices=[
                        ("facilitator_only", "Facilitator only"),
                        ("answers", "Answers"),
                        ("answers_and_tracks", "Answers and tracks"),
                        ("drafts_and_tracks", "Drafts and tracks"),
                    ],
                    db_index=True,
                    default="facilitator_only",
                    max_length=18,
                ),
            ),
            (
                "status",
                angee.base.fields.state.StateField(
                    choices=[
                        ("collecting", "Collecting"),
                        ("opened", "Opened"),
                        ("closed", "Closed"),
                        ("canceled", "Canceled"),
                    ],
                    db_index=True,
                    default="collecting",
                    max_length=10,
                ),
            ),
            (
                "outcome",
                angee.base.fields.state.StateField(
                    blank=True,
                    choices=[("awarded", "Awarded"), ("no_award", "No award")],
                    db_index=True,
                    max_length=8,
                    null=True,
                ),
            ),
            ("last_call_at", models.DateTimeField()),
            ("submission_deadline", models.DateTimeField()),
            ("opened_at", models.DateTimeField(blank=True, editable=False, null=True)),
            ("closed_at", models.DateTimeField(blank=True, editable=False, null=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "task",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="projects.task",
                ),
            ),
            (
                "project",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="projects.project",
                ),
            ),
            (
                "facilitator",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "requester_party",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="parties.party",
                ),
            ),
            (
                "team",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="spaces.group",
                ),
            ),
            (
                "opens_after",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="projects.milestone",
                ),
            ),
            (
                "clarifications_shared_until",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="projects.milestone",
                ),
            ),
            (
                "opened_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "closed_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            ("history_id", models.AutoField(primary_key=True, serialize=False)),
            ("history_date", models.DateTimeField(db_index=True)),
            ("history_change_reason", models.TextField(null=True)),
            (
                "history_type",
                models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
            ),
            (
                "history_user",
                models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
        ],
        {
            "constraints": [],
            "get_latest_by": ("history_date", "history_id"),
            "indexes": [],
            "ordering": ("-history_date", "-history_id"),
            "verbose_name": "historical round",
            "verbose_name_plural": "historical rounds",
        },
        (simple_history.models.HistoricalChanges, models.Model),
        [],
    ),
    ("proposals", "note"): (
        "Note",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "round",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="proposals.round",
                ),
            ),
            (
                "proposal",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="proposals.proposal",
                ),
            ),
            (
                "topic",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="proposals.topic",
                ),
            ),
            ("body", models.TextField(blank=True, db_default="", default="", editable=False)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [],
            "default_manager_name": "objects",
            "indexes": [],
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("proposals", "round"): (
        "Round",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("revision", models.PositiveIntegerField(default=1, editable=False)),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "task",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="proposal_rounds",
                    to="projects.task",
                ),
            ),
            (
                "project",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="proposal_rounds",
                    to="projects.project",
                ),
            ),
            ("name", models.CharField(max_length=240)),
            (
                "facilitator",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="facilitated_proposal_rounds",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "requester_party",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="requested_proposal_rounds",
                    to="parties.party",
                ),
            ),
            (
                "team",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="proposal_rounds",
                    to="spaces.group",
                ),
            ),
            (
                "roster_visibility",
                angee.base.fields.state.StateField(
                    choices=[("hidden", "Hidden"), ("named", "Named"), ("status", "Status")],
                    db_index=True,
                    default="hidden",
                    max_length=6,
                ),
            ),
            (
                "clarification_askers",
                angee.base.fields.state.StateField(
                    choices=[("hidden", "Hidden"), ("named", "Named")], db_index=True, default="hidden", max_length=6
                ),
            ),
            (
                "opens_after",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="opening_rounds",
                    to="projects.milestone",
                ),
            ),
            (
                "clarifications_shared_until",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="clarification_rounds",
                    to="projects.milestone",
                ),
            ),
            (
                "opening_policy",
                angee.base.fields.state.StateField(
                    choices=[
                        ("facilitator_only", "Facilitator only"),
                        ("answers", "Answers"),
                        ("answers_and_tracks", "Answers and tracks"),
                        ("drafts_and_tracks", "Drafts and tracks"),
                    ],
                    db_index=True,
                    default="facilitator_only",
                    max_length=18,
                ),
            ),
            (
                "status",
                angee.base.fields.state.StateField(
                    choices=[
                        ("collecting", "Collecting"),
                        ("opened", "Opened"),
                        ("closed", "Closed"),
                        ("canceled", "Canceled"),
                    ],
                    db_index=True,
                    default="collecting",
                    max_length=10,
                ),
            ),
            (
                "outcome",
                angee.base.fields.state.StateField(
                    blank=True,
                    choices=[("awarded", "Awarded"), ("no_award", "No award")],
                    db_index=True,
                    max_length=8,
                    null=True,
                ),
            ),
            ("last_call_at", models.DateTimeField()),
            ("submission_deadline", models.DateTimeField()),
            ("opened_at", models.DateTimeField(blank=True, editable=False, null=True)),
            (
                "opened_by",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="opened_proposal_rounds",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            ("closed_at", models.DateTimeField(blank=True, editable=False, null=True)),
            (
                "closed_by",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="closed_proposal_rounds",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.CheckConstraint(
                    condition=models.Q(
                        models.Q(("project__isnull", True), ("task__isnull", False)),
                        models.Q(("project__isnull", False), ("task__isnull", True)),
                        _connector="OR",
                    ),
                    name="ck_proposals_round_exactly_one_target",
                ),
                models.CheckConstraint(
                    condition=models.Q(("last_call_at__lte", models.F("submission_deadline"))),
                    name="ck_proposals_round_last_call_deadline",
                ),
                models.CheckConstraint(
                    condition=models.Q(
                        models.Q(("outcome__isnull", False), ("status", "closed")),
                        models.Q(models.Q(("status", "closed"), _negated=True), ("outcome__isnull", True)),
                        _connector="OR",
                    ),
                    name="ck_proposals_round_outcome_only_closed",
                ),
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["status", "submission_deadline"], name="proposals_r_status_de71a0_idx"),
                models.Index(fields=["facilitator", "status"], name="proposals_r_facilit_487660_idx"),
                models.Index(
                    condition=models.Q(("task__isnull", False)),
                    fields=["task", "status"],
                    name="ix_proposals_round_task_status",
                ),
                models.Index(
                    condition=models.Q(("project__isnull", False)),
                    fields=["project", "status"],
                    name="ix_prp_round_project_status",
                ),
            ],
            "ordering": ("status", "submission_deadline", "sqid"),
        },
        (models.Model,),
        [("_angee_base", django.db.models.manager.Manager()), ("objects", django.db.models.manager.Manager())],
    ),
    ("proposals", "topic"): (
        "Topic",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "round",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="topics", to="proposals.round"
                ),
            ),
            ("key", models.CharField(max_length=80)),
            ("name", models.CharField(max_length=200)),
            ("hint", models.TextField(blank=True, default="")),
            ("sort_order", angee.base.fields.ordering.FractionalRankField()),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(
                    models.F("round"),
                    django.db.models.functions.text.Lower("key"),
                    name="uq_proposals_topic_round_key_ci",
                ),
                models.UniqueConstraint(fields=("round", "sort_order"), name="uq_proposals_topic_round_rank"),
            ],
            "default_manager_name": "objects",
            "indexes": [models.Index(fields=["round", "sort_order", "id"], name="proposals_t_round_i_b8c286_idx")],
            "ordering": ("round", "sort_order", "sqid"),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("storage", "blob"): (
        "Blob",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            ("content_hash", models.CharField(db_default="", db_index=True, default="", editable=False, max_length=64)),
            ("size_bytes", models.PositiveBigIntegerField(db_default=0, default=0, editable=False)),
            ("storage_path", models.CharField(db_default="", default="", editable=False, max_length=2048)),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [],
            "default_manager_name": "objects",
            "indexes": [],
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
    ("storage", "drive"): (
        "Drive",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            ("is_archived", models.BooleanField(db_index=True, default=False)),
            ("owns_items", models.BooleanField(default=False)),
            (
                "owner",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "visibility",
                angee.base.fields.state.StateField(
                    choices=[("private", "Private"), ("workspace", "Workspace"), ("signed_in", "Signed in")],
                    db_default="private",
                    db_index=True,
                    default="private",
                    editable=False,
                    max_length=9,
                ),
            ),
            (
                "backend",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="drives", to="storage.backend"
                ),
            ),
            ("slug", models.SlugField(unique=True)),
            ("name", models.CharField(max_length=200)),
            ("description", models.TextField(blank=True)),
            ("prefix", models.CharField(blank=True, max_length=512)),
        ],
        {
            "abstract": False,
            "base_manager_name": "unscoped_objects",
            "constraints": [
                models.UniqueConstraint(fields=("backend", "prefix"), name="uniq_storage_drive_backend_prefix")
            ],
            "default_manager_name": "objects",
            "indexes": [],
            "ordering": ("slug",),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("unscoped_objects", django.db.models.manager.Manager())],
    ),
    ("storage", "file"): (
        "File",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            ("is_trashed", models.BooleanField(db_index=True, default=False, editable=False)),
            ("trashed_at", models.DateTimeField(blank=True, editable=False, null=True)),
            (
                "trashed_by",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            ("trash_reason", models.TextField(blank=True, default="", editable=False)),
            (
                "owner",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "home_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "home_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "blob",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="files",
                    to="storage.blob",
                ),
            ),
            (
                "drive",
                models.ForeignKey(
                    editable=False,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="files",
                    to="storage.drive",
                ),
            ),
            (
                "folder",
                models.ForeignKey(
                    blank=True,
                    limit_choices_to={"is_virtual": False},
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="files",
                    to="storage.folder",
                ),
            ),
            ("filename", models.CharField(max_length=512)),
            ("title", models.CharField(blank=True, max_length=512)),
            (
                "visibility",
                angee.base.fields.state.StateField(
                    choices=[("inherited", "Inherited"), ("record", "Record")],
                    db_index=True,
                    default="inherited",
                    editable=False,
                    max_length=9,
                ),
            ),
            ("content_hash", models.CharField(db_index=True, editable=False, max_length=64)),
            ("size_bytes", models.PositiveBigIntegerField(default=0, editable=False)),
            (
                "mime_type",
                models.ForeignKey(
                    blank=True,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to="storage.mimetype",
                ),
            ),
            ("storage_path", models.CharField(editable=False, max_length=2048)),
            ("metadata", models.JSONField(blank=True, default=dict)),
            ("upload_envelope", models.JSONField(blank=True, default=dict, editable=False)),
            (
                "upload_state",
                angee.base.fields.state.StateField(
                    choices=[("draft", "Draft"), ("ready", "Ready"), ("failed", "Failed")],
                    db_index=True,
                    default="draft",
                    editable=False,
                    max_length=6,
                ),
            ),
        ],
        {
            "abstract": False,
            "base_manager_name": "unscoped_objects",
            "constraints": [
                models.UniqueConstraint(fields=("drive", "content_hash"), name="uniq_storage_file_drive_content_hash")
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["home_content_type", "home_object_id"], name="storage_fil_home_co_5ceb99_idx"),
                models.Index(fields=["drive", "storage_path"], name="storage_fil_drive_i_80cca5_idx"),
            ],
            "ordering": ("-updated_at", "filename", "sqid"),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("unscoped_objects", django.db.models.manager.Manager())],
    ),
    ("storage", "historicalfile"): (
        "HistoricalFile",
        [
            ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
            ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            ("is_trashed", models.BooleanField(db_index=True, default=False, editable=False)),
            ("trashed_at", models.DateTimeField(blank=True, editable=False, null=True)),
            ("trash_reason", models.TextField(blank=True, default="", editable=False)),
            (
                "changeset",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.ANGEE_CHANGESET_MODEL,
                ),
            ),
            (
                "home_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            ("filename", models.CharField(max_length=512)),
            ("title", models.CharField(blank=True, max_length=512)),
            (
                "visibility",
                angee.base.fields.state.StateField(
                    choices=[("inherited", "Inherited"), ("record", "Record")],
                    db_index=True,
                    default="inherited",
                    editable=False,
                    max_length=9,
                ),
            ),
            ("content_hash", models.CharField(db_index=True, editable=False, max_length=64)),
            ("size_bytes", models.PositiveBigIntegerField(default=0, editable=False)),
            ("storage_path", models.CharField(editable=False, max_length=2048)),
            ("metadata", models.JSONField(blank=True, default=dict)),
            ("upload_envelope", models.JSONField(blank=True, default=dict, editable=False)),
            (
                "upload_state",
                angee.base.fields.state.StateField(
                    choices=[("draft", "Draft"), ("ready", "Ready"), ("failed", "Failed")],
                    db_index=True,
                    default="draft",
                    editable=False,
                    max_length=6,
                ),
            ),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "trashed_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "owner",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "home_content_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "blob",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="storage.blob",
                ),
            ),
            (
                "drive",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="storage.drive",
                ),
            ),
            (
                "folder",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    limit_choices_to={"is_virtual": False},
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="storage.folder",
                ),
            ),
            (
                "mime_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="storage.mimetype",
                ),
            ),
            ("history_id", models.AutoField(primary_key=True, serialize=False)),
            ("history_date", models.DateTimeField(db_index=True)),
            ("history_change_reason", models.TextField(null=True)),
            (
                "history_type",
                models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
            ),
            (
                "history_user",
                models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
        ],
        {
            "constraints": [],
            "get_latest_by": ("history_date", "history_id"),
            "indexes": [],
            "ordering": ("-history_date", "-history_id"),
            "verbose_name": "historical file",
            "verbose_name_plural": "historical files",
        },
        (simple_history.models.HistoricalChanges, models.Model),
        [],
    ),
    ("tags", "historicaltagassignment"): (
        "HistoricalTagAssignment",
        [
            ("id", models.BigIntegerField(auto_created=True, blank=True, db_index=True, verbose_name="ID")),
            ("created_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            ("updated_at", models.DateTimeField(blank=True, db_index=True, editable=False)),
            (
                "changeset",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to=settings.ANGEE_CHANGESET_MODEL,
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            ("object_id", models.PositiveBigIntegerField()),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "tag",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="tags.tag",
                ),
            ),
            (
                "content_type",
                models.ForeignKey(
                    blank=True,
                    db_constraint=False,
                    null=True,
                    on_delete=django.db.models.deletion.DO_NOTHING,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            ("history_id", models.AutoField(primary_key=True, serialize=False)),
            ("history_date", models.DateTimeField(db_index=True)),
            ("history_change_reason", models.TextField(null=True)),
            (
                "history_type",
                models.CharField(choices=[("+", "Created"), ("~", "Changed"), ("-", "Deleted")], max_length=1),
            ),
            (
                "history_user",
                models.ForeignKey(
                    null=True,
                    on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
        ],
        {
            "constraints": [],
            "get_latest_by": ("history_date", "history_id"),
            "indexes": [],
            "ordering": ("-history_date", "-history_id"),
            "verbose_name": "historical tag assignment",
            "verbose_name_plural": "historical tag assignments",
        },
        (simple_history.models.HistoricalChanges, models.Model),
        [],
    ),
    ("tags", "tagassignment"): (
        "TagAssignment",
        [
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ("updated_at", models.DateTimeField(auto_now=True, db_index=True)),
            (
                "created_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "updated_by",
                models.ForeignKey(
                    blank=True,
                    null=True,
                    on_delete=angee.base.models.audit.retained_set_null,
                    related_name="+",
                    to=settings.AUTH_USER_MODEL,
                ),
            ),
            (
                "root_content_type",
                models.ForeignKey(
                    blank=True,
                    db_default=None,
                    default=None,
                    editable=False,
                    null=True,
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="+",
                    to="contenttypes.contenttype",
                ),
            ),
            (
                "root_object_id",
                models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
            ),
            (
                "tag",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="assignments", to="tags.tag"
                ),
            ),
            (
                "content_type",
                models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="+", to="contenttypes.contenttype"
                ),
            ),
            ("object_id", models.PositiveBigIntegerField()),
        ],
        {
            "abstract": False,
            "base_manager_name": "_angee_base",
            "constraints": [
                models.UniqueConstraint(
                    fields=("tag", "content_type", "object_id"), name="tags_assignment_tag_content_type_object_id"
                )
            ],
            "default_manager_name": "objects",
            "indexes": [
                models.Index(fields=["root_content_type", "root_object_id"], name="tags_tagass_root_co_944118_idx"),
                models.Index(fields=["content_type", "object_id"], name="tags_tagass_content_ba3937_idx"),
            ],
            "ordering": ("-created_at", "sqid"),
        },
        (models.Model,),
        [("objects", django.db.models.manager.Manager()), ("_angee_base", django.db.models.manager.Manager())],
    ),
}

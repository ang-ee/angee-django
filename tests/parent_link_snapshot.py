"""Pre-rename fields and Meta options from e0cd1f5ad9a8fedb3298ab7f96fa6724106b3c35.

Captured with ProjectState.from_apps from that revision's composed 290-model
host, then serialized with MigrationWriter. The new names identify the live
columns to populate; neither the snapshot nor the test's before state is
derived from the upgrade templates. Keep this baseline frozen until the
pre-parent upgrade is retired.
"""

import django.db.models.deletion
import django.db.models.functions.comparison
import django.db.models.functions.text
from django.db import models

FIELDS = {
    ("checklists", "checklistevidence"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("checklists", "checklistresult"): {
        "content_type": (
            "parent_content_type",
            models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, related_name="+", to="contenttypes.contenttype"
            ),
        ),
        "object_id": ("parent_object_id", models.PositiveBigIntegerField()),
    },
    ("extraction", "extraction"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("extraction", "extractionlineage"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("extraction", "extractionpage"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("extraction", "extractionpart"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("extraction", "extractionsource"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "historicalreaction"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "historicalthread"): {
        "home_content_type": (
            "parent_content_type",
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
        "home_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "historicalthreadattachment"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "historicalthreadfollower"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "message"): {
        "parent": (
            "reply_to",
            models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="replies",
                to="messaging.message",
            ),
        ),
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "messageedge"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "part"): {
        "parent": (
            "parent_part",
            models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="children",
                to="messaging.part",
            ),
        ),
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "reaction"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "recipient"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "thread"): {
        "home_content_type": (
            "parent_content_type",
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
        "home_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "threadattachment"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("messaging", "threadfollower"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("portfolio", "historicalupdate"): {
        "content_type": (
            "parent_content_type",
            models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        "object_id": ("parent_object_id", models.PositiveBigIntegerField()),
    },
    ("portfolio", "update"): {
        "content_type": (
            "parent_content_type",
            models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name="+", to="contenttypes.contenttype"
            ),
        ),
        "object_id": ("parent_object_id", models.PositiveBigIntegerField()),
    },
    ("posts", "postmetrics"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("projects", "activity"): {
        "root_content_type": (
            "parent_content_type",
            models.ForeignKey(
                editable=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        "root_object_id": ("parent_object_id", models.PositiveBigIntegerField(editable=False)),
    },
    ("projects", "historicalactivity"): {
        "root_content_type": (
            "parent_content_type",
            models.ForeignKey(
                blank=True,
                db_constraint=False,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        "root_object_id": ("parent_object_id", models.PositiveBigIntegerField(editable=False)),
    },
    ("projects", "historicallink"): {
        "content_type": (
            "parent_content_type",
            models.ForeignKey(
                blank=True,
                db_constraint=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        "object_id": ("parent_object_id", models.PositiveBigIntegerField()),
    },
    ("projects", "link"): {
        "content_type": (
            "parent_content_type",
            models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, related_name="+", to="contenttypes.contenttype"
            ),
        ),
        "object_id": ("parent_object_id", models.PositiveBigIntegerField()),
    },
    ("storage", "file"): {
        "home_content_type": (
            "parent_content_type",
            models.ForeignKey(
                blank=True,
                editable=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        "home_object_id": ("parent_object_id", models.PositiveBigIntegerField(blank=True, editable=False)),
    },
    ("storage", "historicalfile"): {
        "home_content_type": (
            "parent_content_type",
            models.ForeignKey(
                blank=True,
                db_constraint=False,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="+",
                to="contenttypes.contenttype",
            ),
        ),
        "home_object_id": ("parent_object_id", models.PositiveBigIntegerField(blank=True, editable=False)),
    },
    ("tags", "historicaltagassignment"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
    ("tags", "tagassignment"): {
        "root_content_type": (
            "parent_content_type",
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
        "root_object_id": (
            "parent_object_id",
            models.PositiveBigIntegerField(blank=True, db_default=None, default=None, editable=False, null=True),
        ),
    },
}

OPTIONS = {
    ("checklists", "checklistevidence"): {
        "indexes": [
            models.Index(fields=["content_type", "object_id"], name="checklists__content_4d3189_idx"),
            models.Index(fields=["root_content_type", "root_object_id"], name="checklists__root_co_4e33ea_idx"),
        ],
        "constraints": [
            models.UniqueConstraint(fields=("result", "content_type", "object_id"), name="checklists_evidence_unique")
        ],
    },
    ("checklists", "checklistresult"): {
        "indexes": [
            models.Index(
                fields=["content_type", "object_id", "key", "created_at"], name="checklists__content_62d668_idx"
            )
        ],
        "constraints": [],
    },
    ("extraction", "extraction"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_356751_idx")
        ],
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
    },
    ("extraction", "extractionlineage"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_78bd90_idx")
        ],
        "constraints": [],
    },
    ("extraction", "extractionpage"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_80386a_idx")
        ],
        "constraints": [
            models.UniqueConstraint(fields=("extraction", "position"), name="uniq_extraction_page_position"),
            models.UniqueConstraint(fields=("source", "source_page"), name="uniq_extraction_source_page"),
        ],
    },
    ("extraction", "extractionpart"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_525661_idx")
        ],
        "constraints": [
            models.UniqueConstraint(fields=("extraction", "position"), name="uniq_extraction_part_position")
        ],
    },
    ("extraction", "extractionsource"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="extraction__root_co_d38455_idx")
        ],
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
    },
    ("messaging", "historicalreaction"): {
        "indexes": [],
        "constraints": [],
    },
    ("messaging", "historicalthread"): {
        "indexes": [],
        "constraints": [],
    },
    ("messaging", "historicalthreadattachment"): {
        "indexes": [],
        "constraints": [],
    },
    ("messaging", "historicalthreadfollower"): {
        "indexes": [],
        "constraints": [],
    },
    ("messaging", "message"): {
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
                condition=models.Q(("scheduled_at__isnull", False)), fields=["scheduled_at"], name="ix_message_due_hold"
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
        "constraints": [
            models.UniqueConstraint(
                models.F("channel"),
                django.db.models.functions.text.MD5("external_id"),
                condition=models.Q(models.Q(("external_id", ""), _negated=True), ("channel__isnull", False)),
                name="uq_message_channel_external_id",
            )
        ],
    },
    ("messaging", "messageedge"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="messaging_m_root_co_45d8e3_idx"),
            models.Index(fields=["src", "dst"], name="messaging_m_src_id_f8c09e_idx"),
            models.Index(fields=["dst", "src"], name="messaging_m_dst_id_d2194e_idx"),
        ],
        "constraints": [models.UniqueConstraint(fields=("src", "dst", "kind"), name="uq_message_edge_src_dst_kind")],
    },
    ("messaging", "part"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="messaging_p_root_co_a58db0_idx")
        ],
        "constraints": [
            models.UniqueConstraint(
                condition=models.Q(("role", "title")), fields=("message",), name="uq_part_message_title"
            )
        ],
    },
    ("messaging", "reaction"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="messaging_r_root_co_bbf737_idx")
        ],
        "constraints": [
            models.UniqueConstraint(
                condition=models.Q(("handle__isnull", False)),
                fields=("message", "handle", "reaction"),
                name="uq_reaction_message_handle_reaction",
            )
        ],
    },
    ("messaging", "recipient"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="messaging_r_root_co_9b01d7_idx")
        ],
        "constraints": [
            models.UniqueConstraint(
                fields=("message", "handle", "role", "address"), name="uq_recipient_message_handle_role_address"
            )
        ],
    },
    ("messaging", "thread"): {
        "indexes": [
            models.Index(fields=["home_content_type", "home_object_id"], name="messaging_t_home_co_84c53e_idx")
        ],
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
    },
    ("messaging", "threadattachment"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="messaging_t_root_co_20d093_idx"),
            models.Index(fields=["content_type", "object_id", "role"], name="messaging_t_content_348eb9_idx"),
        ],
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
    },
    ("messaging", "threadfollower"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="messaging_t_root_co_d6236c_idx"),
            models.Index(fields=["party", "thread"], name="ix_follower_party_thread"),
        ],
        "constraints": [models.UniqueConstraint(fields=("thread", "party"), name="uq_thread_follower_thread_party")],
    },
    ("portfolio", "historicalupdate"): {
        "indexes": [],
        "constraints": [],
    },
    ("portfolio", "update"): {
        "indexes": [
            models.Index(fields=["content_type", "object_id", "updated_at"], name="portfolio_u_content_9b70fe_idx")
        ],
        "constraints": [],
    },
    ("posts", "postmetrics"): {
        "indexes": [],
        "constraints": [],
    },
    ("projects", "activity"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="projects_ac_root_co_35ef67_idx")
        ],
        "constraints": [],
    },
    ("projects", "historicalactivity"): {
        "indexes": [],
        "constraints": [],
    },
    ("projects", "historicallink"): {
        "indexes": [],
        "constraints": [],
    },
    ("projects", "link"): {
        "indexes": [models.Index(fields=["content_type", "object_id"], name="projects_li_content_5eb877_idx")],
        "constraints": [
            models.UniqueConstraint(fields=("content_type", "object_id", "url"), name="uq_projects_link_target_url")
        ],
    },
    ("storage", "file"): {
        "indexes": [
            models.Index(fields=["home_content_type", "home_object_id"], name="storage_fil_home_co_5ceb99_idx"),
            models.Index(fields=["drive", "storage_path"], name="storage_fil_drive_i_80cca5_idx"),
        ],
        "constraints": [
            models.UniqueConstraint(
                fields=("home_content_type", "home_object_id", "content_hash"),
                name="uniq_storage_file_home_content_hash",
            )
        ],
    },
    ("storage", "historicalfile"): {
        "indexes": [],
        "constraints": [],
    },
    ("tags", "historicaltagassignment"): {
        "indexes": [],
        "constraints": [],
    },
    ("tags", "tagassignment"): {
        "indexes": [
            models.Index(fields=["root_content_type", "root_object_id"], name="tags_tagass_root_co_944118_idx"),
            models.Index(fields=["content_type", "object_id"], name="tags_tagass_content_ba3937_idx"),
        ],
        "constraints": [
            models.UniqueConstraint(
                fields=("tag", "content_type", "object_id"), name="tags_assignment_tag_content_type_object_id"
            )
        ],
    },
}

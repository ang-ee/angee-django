"""M3. Copy after the interruption migration in agents and pin the dependency to that copy.

Install the claim check, active-slot uniqueness and the ordered partial sweep indexes together.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("agents", "0000_turn_stopping_interrupted")]
    operations = [
        migrations.RemoveConstraint(
            model_name="agentturn",
            name="uniq_agents_turn_active_session",
        ),
        migrations.AddIndex(
            model_name="agentturn",
            index=models.Index(
                condition=models.Q(("status__in", ("running", "stopping"))), fields=["id"], name="agents_turn_claimed"
            ),
        ),
        migrations.AddIndex(
            model_name="agentturn",
            index=models.Index(condition=models.Q(("status", "pending")), fields=["id"], name="agents_turn_pending"),
        ),
        migrations.AddConstraint(
            model_name="agentturn",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ("running", "awaiting_approval", "stopping"))),
                fields=("session",),
                name="uniq_agents_turn_active_session",
            ),
        ),
        migrations.AddConstraint(
            model_name="agentturn",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("status__in", ("running", "stopping")), _negated=True),
                    models.Q(
                        ("attempt__gte", 1),
                        ("claim_token__isnull", False),
                        ("deadline_at__isnull", False),
                        ("started_at__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="agents_turn_claim_columns",
            ),
        ),
    ]

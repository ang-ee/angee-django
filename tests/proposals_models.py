"""Concrete proposal models for the bare-Django authorization harness."""

from angee.proposals.models import Answer as AbstractAnswer
from angee.proposals.models import Call as AbstractCall
from angee.proposals.models import Note as AbstractNote
from angee.proposals.models import Proposal as AbstractProposal
from angee.proposals.models import Review as AbstractReview
from angee.proposals.models import Round as AbstractRound
from angee.proposals.models import Topic as AbstractTopic
from angee.spaces.testing import models as spaces_models  # noqa: F401 -- register Round.team's concrete target
from tests import money_models  # noqa: F401 -- register Proposal.currency's concrete target


class Call(AbstractCall):
    """Concrete request root backing topics in the shared source harness."""

    class Meta(AbstractCall.Meta):
        abstract = False
        app_label = "proposals"
        db_table = "test_proposals_call"


class Round(AbstractRound):
    """Concrete solicitation Round used by access tests."""

    rebac_grantable = AbstractRound.rebac_grantable

    class Meta(AbstractRound.Meta):
        abstract = False
        app_label = "proposals"
        db_table = "test_proposals_round"
        rebac_resource_type = "proposals/round"


class Topic(AbstractTopic):
    """Concrete Round topic used by access tests."""

    class Meta(AbstractTopic.Meta):
        abstract = False
        app_label = "proposals"
        db_table = "test_proposals_topic"
        rebac_resource_type = "proposals/topic"


class Proposal(AbstractProposal):
    """Concrete sealed proposal used by access tests."""

    rebac_grantable = AbstractProposal.rebac_grantable

    class Meta(AbstractProposal.Meta):
        abstract = False
        app_label = "proposals"
        db_table = "test_proposals_proposal"
        rebac_resource_type = "proposals/proposal"


class Answer(AbstractAnswer):
    """Concrete answer used by access tests."""

    rebac_grantable = AbstractAnswer.rebac_grantable

    class Meta(AbstractAnswer.Meta):
        abstract = False
        app_label = "proposals"
        db_table = "test_proposals_answer"
        rebac_resource_type = "proposals/answer"


class Review(AbstractReview):
    """Concrete evaluator review used by access tests."""

    class Meta(AbstractReview.Meta):
        abstract = False
        app_label = "proposals"
        db_table = "test_proposals_review"
        rebac_resource_type = "proposals/review"


class Note(AbstractNote):
    """Concrete manager-only round note."""

    class Meta(AbstractNote.Meta):
        abstract = False
        app_label = "proposals"
        db_table = "test_proposals_note"

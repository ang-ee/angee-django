"""GraphQL projections for viewer-relative party relationship analytics."""

from __future__ import annotations

from functools import partial
from typing import Any, cast

import strawberry
import strawberry_django
from django.apps import apps
from django.db.models import Prefetch
from rebac import current_actor
from strawberry import auto

from angee.base.permissions import actor_user_id
from angee.base.prefetch import prefetched
from angee.graphql.data.hasura import AngeeHasuraWriteBackend, hasura_model_resource, public_pk_decoder
from angee.graphql.ids import require_instance_for_id
from angee.graphql.node import AngeeNode
from angee.graphql.subscriptions import changes
from angee.nexus.inbox_schema import NexusInboxQuery
from angee.parties.schema import PartyType

Tie = apps.get_model("nexus", "Tie")
Cadence = apps.get_model("nexus", "Cadence")
Party = apps.get_model("parties", "Party")
Circle = apps.get_model("parties", "Circle")


def _viewer_user_id() -> Any | None:
    """Return the authenticated REBAC actor's user id."""

    return actor_user_id(current_actor())


@strawberry_django.type(Tie)
class TieType(AngeeNode):
    """GraphQL projection of one fully derived canonical party edge."""

    party_a: PartyType
    party_b: PartyType
    a_to_b_count: auto
    b_to_a_count: auto
    message_count: auto
    thread_count: auto
    platforms: strawberry.scalars.JSON
    first_interaction_at: auto
    last_interaction_at: auto
    gravity: auto
    is_fading: auto
    updated_at: auto


@strawberry_django.type(Cadence)
class CadenceType(AngeeNode):
    """GraphQL projection of one viewer-owned party cadence."""

    party: PartyType
    cadence_days: auto
    touch_due_at: auto
    created_at: auto
    updated_at: auto


def _viewer_ties(side: str, info: strawberry.Info) -> Prefetch:
    user_id = _viewer_user_id()
    viewer = Party.objects.identity_for_user_id(user_id) if user_id is not None else None
    other = "b" if side == "a" else "a"
    rows = Tie.objects.measurements()
    rows = (
        rows.with_actor(current_actor()).filter(**{f"party_{other}_id": viewer.pk})
        if viewer is not None else rows.none()
    )
    return Prefetch(f"ties_as_{side}", queryset=rows, to_attr=f"_viewer_ties_{side}")


def _viewer_cadences(info: strawberry.Info) -> Prefetch:
    user_id = _viewer_user_id()
    rows = Cadence.objects.with_actor(current_actor())
    return Prefetch(
        "cadences",
        queryset=rows.filter(user_id=user_id) if user_id is not None else rows.none(),
        to_attr="_viewer_cadences",
    )


@strawberry_django.type(Party, name="PartyType", extend=True)
class PartyNexusExtension:
    """Contribute viewer-relative edge and cadence fields to the Party projection."""

    @strawberry_django.field(prefetch_related=[partial(_viewer_ties, side) for side in ("a", "b")])
    def tie(self, info: strawberry.Info) -> TieType | None:
        """Return the edge between this party and the viewer's Person party."""

        if _viewer_user_id() is None:
            return None
        for side in ("a", "b"):
            rows = prefetched(cast(Any, self), f"_viewer_ties_{side}", partial(_viewer_ties, side, info))
            if rows:
                return rows[0]
        return None

    @strawberry_django.field(prefetch_related=[_viewer_cadences])
    def cadence(self, info: strawberry.Info) -> CadenceType | None:
        """Return the viewer's cadence row for this party."""

        rows = prefetched(cast(Any, self), "_viewer_cadences", partial(_viewer_cadences, info))
        return rows[0] if rows else None


@strawberry.type
class PartyGraphPayload:
    """A bounded, actor-visible party graph rooted at one party or circle."""

    nodes: strawberry.scalars.JSON
    edges: strawberry.scalars.JSON
    truncated: bool


@strawberry.type
class NexusOverviewPayload:
    """Viewer-relative fading ties and cadences due during the local day."""

    fading_ties: list[TieType]
    fading_count: int
    due_cadences: list[CadenceType]
    due_count: int


@strawberry.type
class NexusQuery:
    """Read surface for derived relationship intelligence."""

    @strawberry.field
    def party_network(self, party_id: strawberry.ID) -> list[TieType]:
        """Return actor-visible derived edges touching one readable party."""

        party = require_instance_for_id(
            Party,
            party_id,
            queryset=Party.objects.all().scoped(),
            not_found="party not found",
        )
        edges = Tie.objects.around_party(party).scoped()
        return cast("list[TieType]", list(edges))

    @strawberry.field
    def party_graph(
        self,
        root_id: strawberry.ID | None = None,
        circle_id: strawberry.ID | None = None,
        lenses: list[str] | None = None,
        depth: int = 1,
        limit: int = 60,
    ) -> PartyGraphPayload:
        """Delegate a bounded graph traversal from the actor's canonical root catalogue."""

        if (root_id is None) == (circle_id is None):
            raise ValueError("party_graph requires exactly one root_id or circle_id")
        party = require_instance_for_id(
            Party, root_id, queryset=Party.objects.canonical().scoped(), not_found="party not found",
        ) if root_id is not None else None
        circle = require_instance_for_id(
            Circle, circle_id, queryset=Circle.objects.all().scoped(), not_found="circle not found",
        ) if circle_id is not None else None
        graph = Tie.objects.party_graph(
            root=party,
            circle=circle,
            lenses=lenses,
            depth=depth,
            limit=limit,
        )
        return PartyGraphPayload(
            nodes=cast(strawberry.scalars.JSON, list(graph.nodes)),
            edges=cast(strawberry.scalars.JSON, list(graph.edges)),
            truncated=graph.truncated,
        )

    @strawberry.field
    def nexus_overview(self, peek_limit: int = 6) -> NexusOverviewPayload:
        """Return bounded relationship health relative to the authenticated user."""

        user_id = _viewer_user_id()
        if user_id is None:
            return NexusOverviewPayload(
                fading_ties=[],
                fading_count=0,
                due_cadences=[],
                due_count=0,
            )
        viewer = Party.objects.identity_for_user_id(user_id)
        if viewer is None:
            return NexusOverviewPayload(
                fading_ties=[],
                fading_count=0,
                due_cadences=[],
                due_count=0,
            )
        overview = Tie.objects.overview_for(
            viewer,
            user_id=user_id,
            peek_limit=peek_limit,
        )
        return NexusOverviewPayload(
            fading_ties=cast("list[TieType]", list(overview.fading_ties)),
            fading_count=overview.fading_count,
            due_cadences=cast("list[CadenceType]", list(overview.due_cadences)),
            due_count=overview.due_count,
        )



_TIE_RESOURCE = hasura_model_resource(
    TieType,
    model=Tie,
    name="ties",
    filterable=["id", "party_a"],
    sortable=["updated_at"],
    aggregatable=["id"],
    groupable=["party_a"],
    insert=False,
    update=False,
    delete=False,
)

_CADENCE_RESOURCE = hasura_model_resource(
    CadenceType,
    model=Cadence,
    name="cadences",
    filterable=["id", "party", "cadence_days", "touch_due_at"],
    sortable=["touch_due_at", "cadence_days", "updated_at"],
    aggregatable=["id"],
    groupable=["party", "cadence_days"],
    insertable=["party", "cadence_days"],
    updatable=["cadence_days"],
    field_id_decode={"party": public_pk_decoder(Party)},
    write_backend=AngeeHasuraWriteBackend(Cadence, public_id_fields=("party",)),
)

_NEXUS_SCHEMA_BUCKET: dict[str, list[type]] = {
    "query": [NexusQuery, _TIE_RESOURCE.query, _CADENCE_RESOURCE.query],
    "mutation": [_TIE_RESOURCE.mutation, _CADENCE_RESOURCE.mutation],
    "types": [
        TieType,
        CadenceType,
        PartyGraphPayload,
        NexusOverviewPayload,
        *_TIE_RESOURCE.types,
        *_CADENCE_RESOURCE.types,
    ],
    "type_extensions": [PartyNexusExtension],
}

schemas = {
    "public": {**_NEXUS_SCHEMA_BUCKET},
    "console": {
        **_NEXUS_SCHEMA_BUCKET,
        "query": [*_NEXUS_SCHEMA_BUCKET["query"], NexusInboxQuery],
        "subscription": [
            changes(Tie, field="tieChanged"),
            changes(Cadence, field="cadenceChanged"),
        ],
    },
}

"""Authenticated GraphQL surface for bounded website appearance analysis."""

from __future__ import annotations

import strawberry
from django.core.exceptions import ValidationError

from angee.appearance_integrate.analyser import analyse_for_actor
from angee.integrate.errors import RequestNotSentError


@strawberry.type
class AppearanceAnalysis:
    final_url: str
    title: str
    site_name: str
    colors: list[str]
    neutral_tint: str
    fonts: list[str]
    warnings: list[str]


@strawberry.type
class AppearanceIntegrateQuery:
    @strawberry.field
    def analyse_appearance(self, url: str) -> AppearanceAnalysis:
        """Analyse public HTML after authentication and a per-actor rate gate."""

        try:
            facts = analyse_for_actor(url)
        except RequestNotSentError as error:
            raise ValidationError({"url": error.public_message}) from error
        except OSError as error:
            raise ValidationError({"url": "The website could not be reached."}) from error
        return AppearanceAnalysis(**facts)  # type: ignore[arg-type]


schemas = {"console": {"query": [AppearanceIntegrateQuery], "types": [AppearanceAnalysis]}}

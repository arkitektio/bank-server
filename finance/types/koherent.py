"""Trashings and archivings, with bank's own ``User`` (koherent's types bring their own)."""

import datetime

import kante
import strawberry
import strawberry_django
from koherent import models as kmodels
from strawberry.scalars import JSON

from finance.types.auth import User


@kante.django_type(
    kmodels.Trash, description="Rows trashed together; restored or purged as one."
)
class Trash:
    id: strawberry.ID
    user: User | None = strawberry_django.field(description="Who trashed them.")
    root_id: strawberry.ID = strawberry_django.field(
        description="The id of the row that was trashed."
    )
    contents: JSON = strawberry_django.field(
        description="How many rows of each model went with it: {'finance.Category': 3}."
    )
    created_at: datetime.datetime = strawberry_django.field(
        description="When they were trashed."
    )

    @strawberry_django.field(
        description="The model of the row that was trashed, as `app.Model`.",
        only=["root_type"],
    )
    def root_model(self) -> str:
        return self.root_type.model_class()._meta.label  # type: ignore[attr-defined]


@kante.django_type(
    kmodels.Archive,
    description="Rows archived together: kept, read-only, until unarchived.",
)
class Archive:
    id: strawberry.ID
    user: User | None = strawberry_django.field(description="Who archived them.")
    root_id: strawberry.ID = strawberry_django.field(
        description="The id of the row that was archived."
    )
    reason: str = strawberry_django.field(description="Why they were archived.")
    contents: JSON = strawberry_django.field(
        description="How many rows of each model went with it."
    )
    created_at: datetime.datetime = strawberry_django.field(
        description="When they were archived."
    )
    unarchived_at: datetime.datetime | None = strawberry_django.field(
        description="When they were unarchived; null while archived."
    )
    unarchived_by: User | None = strawberry_django.field(
        description="Who unarchived them."
    )

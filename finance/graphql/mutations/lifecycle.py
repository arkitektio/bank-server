"""The trash (restore, purge) and archiving closed accounts."""

import strawberry
from arkitekt_service.collaborations.guests import guest_of
from kante.errors import NotFound, ValidationError
from kante.types import Info
from koherent import archive as koherent_archive
from koherent import trash as koherent_trash
from koherent.models import Trash

from finance import models, trashing, types
from finance.graphql.utils import get_or_404

__all__ = [
    "trashes",
    "restore_trash",
    "purge_trash",
    "archive_bank_account",
    "unarchive_bank_account",
]


def _trashes(info: Info):  # noqa: ANN202 - a queryset
    if guest_of(info) is not None:  # members only
        return Trash.objects.none()
    return Trash.objects.filter(
        organization=info.context.request.organization, root_type__app_label="finance"
    )


def _trash_of(info: Info, id: strawberry.ID) -> Trash:
    try:
        return _trashes(info).get(pk=id)
    except (Trash.DoesNotExist, ValueError):
        raise NotFound(f"Trash {id} does not exist.") from None


def trashes(info: Info) -> list[types.Trash]:
    """What the organization trashed, newest first."""
    return list(_trashes(info).order_by("-created_at"))  # type: ignore[return-value]


def restore_trash(info: Info, id: strawberry.ID) -> strawberry.ID:
    """Bring a trashing back. Its base categories are no longer dismissed; rules and aliases act again."""
    try:
        trashing.restore(_trash_of(info, id), info.context.request.organization.id)
    except (koherent_trash.TrashConflict, koherent_trash.TrashOrphan) as error:
        raise ValidationError(str(error)) from error
    return id


def purge_trash(info: Info, id: strawberry.ID) -> strawberry.ID:
    """Delete a trashing for good: what a delete did (a category's transactions go back to uncategorized, a merchant's lose it)."""
    koherent_trash.purge(_trash_of(info, id))
    return id


def archive_bank_account(
    info: Info, id: strawberry.ID, reason: str = ""
) -> types.BankAccount:
    """Archive a closed account: kept, read-only, left out of lists and never synced or imported into."""
    account = get_or_404(models.BankAccount, info, id)
    if account.archive_id is not None:  # pyright: ignore[reportAttributeAccessIssue]
        raise ValidationError("The account is archived already.")
    koherent_archive.archive(account, reason=reason)
    return account  # type: ignore[return-value]


def unarchive_bank_account(info: Info, id: strawberry.ID) -> types.BankAccount:
    """Make an archived account active again (the archiving stays on record)."""
    account = get_or_404(models.BankAccount, info, id)
    if account.archive is None:
        raise ValidationError("The account is not archived.")
    koherent_archive.unarchive(account.archive)
    account.refresh_from_db()
    return account  # type: ignore[return-value]

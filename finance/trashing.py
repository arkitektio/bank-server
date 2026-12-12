"""What trashing, restoring and purging bank's setup does beyond koherent's marks.

A trashed category or merchant keeps its transactions until it is purged: a restore loses
nothing. The purge then does what a delete did (uncategorize / unlink, re-run the pipeline).
Rules and aliases act on trash and restore alike, as they are hidden from the pipeline.
"""

from django.db import transaction as db_transaction
from django.utils import timezone
from koherent import trash as koherent_trash
from koherent.models import Trash

from finance import models

#: Trashed rows of these change how transactions are matched or categorized.
_PIPELINE = {
    models.Category._meta.label,
    models.CategoryRule._meta.label,
    models.Merchant._meta.label,
    models.MerchantAlias._meta.label,
    models.MerchantRule._meta.label,
}


def subtree(category: models.Category) -> list[int]:
    """The category and every category below it, trashed or not."""
    children: dict[int | None, list[int]] = {}
    for cid, parent in models.Category._base_manager.filter(
        organization_id=category.organization_id  # pyright: ignore[reportAttributeAccessIssue]
    ).values_list("id", "parent_id"):
        children.setdefault(parent, []).append(cid)
    found, todo = [], [category.pk]
    while todo:
        cid = todo.pop()
        found.append(cid)
        todo.extend(children.get(cid, []))
    return sorted(found)


def categorize_all(organization_id: int) -> None:
    """Re-run the whole pipeline over the organization's transactions (archived accounts' left alone)."""
    from finance.sync import categorize_rows

    ids = list(
        models.Transaction.objects.filter(
            account__organization_id=organization_id,
            account__archive__isnull=True,  # read-only
        ).values_list("id", flat=True)
    )
    if ids:
        with db_transaction.atomic():
            categorize_rows(organization_id, ids)


def _purge_category(category: models.Category) -> None:
    """Its transactions go back to uncategorized and get rules and suggestions again."""
    from bank_server.service import restore_transactions
    from finance import rules, semantic

    organization_id = category.organization_id  # pyright: ignore[reportAttributeAccessIssue]
    affected = models.Transaction.objects.filter(category_id__in=subtree(category))
    tx_ids = list(affected.values_list("id", flat=True))
    affected.update(
        category=None,
        category_source=models.CategorySource.NONE,
        updated_at=timezone.now(),
    )
    restore_transactions(tx_ids)
    category.delete()
    if tx_ids:
        rules.apply_rules(
            organization_id, models.Transaction.objects.filter(id__in=tx_ids)
        )
        semantic.auto_assign(organization_id, tx_ids)


def _purge_merchant(merchant: models.Merchant) -> None:
    """Its transactions lose it (and its category) and get categorized again."""
    from bank_server.service import restore_transactions
    from finance.sync import categorize_rows

    affected = models.Transaction.objects.filter(merchant_id=merchant.pk)
    tx_ids = list(affected.values_list("id", flat=True))
    affected.update(
        merchant=None,
        merchant_location=None,
        merchant_source=models.MerchantSource.NONE,
    )
    restore_transactions(tx_ids)
    merchant.delete()
    if tx_ids:
        categorize_rows(merchant.organization_id, tx_ids)  # pyright: ignore[reportAttributeAccessIssue]


koherent_trash.register_purger(models.Category, _purge_category)  # pyright: ignore[reportArgumentType]
koherent_trash.register_purger(models.Merchant, _purge_merchant)  # pyright: ignore[reportArgumentType]


def restore(found: Trash, organization_id: int) -> None:
    """Bring ``found`` back; its base categories are no longer dismissed, the pipeline re-runs."""
    keys = list(
        models.Category._base_manager.filter(
            trash=found, key__isnull=False
        ).values_list("key", flat=True)
    )
    labels = set(found.contents)  # pyright: ignore[reportArgumentType]
    with db_transaction.atomic():
        koherent_trash.restore(found)
        models.DismissedBaseCategory.objects.filter(
            organization_id=organization_id, key__in=keys
        ).delete()
    if labels & _PIPELINE:
        categorize_all(organization_id)

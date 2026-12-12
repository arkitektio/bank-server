"""Deleting (trashing) a category never strands transactions: reassigned, or handed back to rules and suggestions when purged."""

import pytest
from kante.context import HttpContext

from finance import models
from tests.conftest import AExecute, FakeBank, Link, account, extensions_of, tx

pytestmark = pytest.mark.django_db(transaction=True)

DELETE = "mutation($id: ID!, $to: ID, $dry: Boolean! = false) { deleteCategory(id: $id, reassignTo: $to, dryRun: $dry) { categories transactions rules budgets dismissedBaseKeys } }"


async def _setup(
    link: Link, aexecute: AExecute, fakebank: FakeBank
) -> tuple[list[str], str, str]:
    fakebank.scenario(
        [
            account(
                transactions=[
                    tx("-10.00", "2026-09-01", "Gardener A"),
                    tx("-20.00", "2026-09-02", "Gardener B"),
                ]
            )
        ]
    )
    acc = (await link())["accounts"][0]["id"]
    await aexecute(
        "mutation($id: ID!) { syncAccount(id: $id) { created } }", {"id": acc}
    )
    ids = [
        t["id"]
        for t in (
            await aexecute(
                "query($a: ID!) { transactions(filters: {accounts: [$a]}) { id } }",
                {"a": acc},
            )
        ).data["transactions"]
    ]
    garden = (
        await aexecute('mutation { createCategory(input: {name: "Garden"}) { id } }')
    ).data["createCategory"]["id"]
    tools = (
        await aexecute(
            'mutation($p: ID!) { createCategory(input: {name: "Tools", parent: $p}) { id } }',
            {"p": garden},
        )
    ).data["createCategory"]["id"]
    await aexecute(
        "mutation($ids: [ID!]!, $c: ID) { categorizeTransactions(ids: $ids, category: $c) { id } }",
        {"ids": ids[:1], "c": garden},
    )
    await aexecute(
        "mutation($ids: [ID!]!, $c: ID) { categorizeTransactions(ids: $ids, category: $c) { id } }",
        {"ids": ids[1:], "c": tools},
    )
    await aexecute(
        'mutation($c: ID!) { createCategoryRule(input: {category: $c, field: COUNTERPARTY, pattern: "zzz-never"}) { id } }',
        {"c": tools},
    )
    await aexecute(
        'mutation($c: ID!) { createBudget(input: {category: $c, amount: "50.00", currency: "EUR", startMonth: "2026-09-01"}) { id } }',
        {"c": garden},
    )
    return ids, garden, tools


async def test_dry_run_reports_without_deleting(
    link: Link, aexecute: AExecute, fakebank: FakeBank
) -> None:
    _, garden, _ = await _setup(link, aexecute, fakebank)

    report = (await aexecute(DELETE, {"id": garden, "dry": True})).data[
        "deleteCategory"
    ]

    assert report == {
        "categories": 2,
        "transactions": 2,
        "rules": 1,
        "budgets": 1,
        "dismissedBaseKeys": [],
    }
    assert await models.Category.objects.filter(id=garden).aexists()


async def test_reassign_moves_the_subtrees_transactions_as_manual(
    link: Link, aexecute: AExecute, fakebank: FakeBank
) -> None:
    ids, garden, _ = await _setup(link, aexecute, fakebank)
    home = str((await models.Category.objects.aget(key="housing.maintenance")).id)

    await aexecute(DELETE, {"id": garden, "to": home})
    moved = [
        row
        async for row in models.Transaction.objects.filter(id__in=ids).values_list(
            "category_id", "category_source"
        )
    ]

    assert moved == [(int(home), "MANUAL")] * 2
    assert not await models.Category.objects.filter(
        name__in=["Garden", "Tools"]
    ).aexists()


async def test_without_reassign_rows_go_back_to_rules_and_suggestions_on_purge(
    link: Link, aexecute: AExecute, fakebank: FakeBank, admin_context: HttpContext
) -> None:
    ids, garden, _ = await _setup(link, aexecute, fakebank)
    home = str((await models.Category.objects.aget(key="housing.maintenance")).id)
    await aexecute(
        'mutation($c: ID!) { createCategoryRule(input: {category: $c, field: COUNTERPARTY, pattern: "gardener a", apply: false}) { id } }',
        {"c": home},
    )

    await aexecute(DELETE, {"id": garden})
    kept = {
        row
        async for row in models.Transaction.objects.filter(id__in=ids).values_list(
            "category__name", flat=True
        )
    }
    trashed = (await aexecute("query { trashes { id } }")).data["trashes"][0]["id"]
    await aexecute(
        "mutation($id: ID!) { purgeTrash(id: $id) }",
        {"id": trashed},
        context=admin_context,
    )
    rows = {
        row[0]: row[1:]
        async for row in models.Transaction.objects.filter(id__in=ids).values_list(
            "counterparty", "category_id", "category_source"
        )
    }

    assert rows["Gardener A"] == (
        int(home),
        "RULE",
    )  # no longer stranded as MANUAL with no category
    assert rows["Gardener B"] == (None, "NONE")
    assert kept == {"Garden", "Tools"}  # until the purge, a restore loses nothing


async def test_restore_brings_back_the_subtree_its_rules_and_budgets(
    link: Link, aexecute: AExecute, fakebank: FakeBank
) -> None:
    _, garden, tools = await _setup(link, aexecute, fakebank)

    await aexecute(DELETE, {"id": garden})
    trashed = (await aexecute("query { trashes { id rootModel } }")).data["trashes"][0]
    await aexecute(
        "mutation($id: ID!) { restoreTrash(id: $id) }", {"id": trashed["id"]}
    )

    assert trashed["rootModel"] == "finance.Category"
    assert await models.Category.objects.filter(id__in=[garden, tools]).acount() == 2
    assert await models.CategoryRule.objects.filter(category_id=tools).acount() == 1
    assert await models.Budget.objects.filter(category_id=garden).acount() == 1


async def test_cannot_reassign_into_the_deleted_subtree(
    link: Link, aexecute: AExecute, fakebank: FakeBank
) -> None:
    _, garden, tools = await _setup(link, aexecute, fakebank)

    result = await aexecute(DELETE, {"id": garden, "to": tools}, allow_errors=True)

    assert extensions_of(result)["code"] == "VALIDATION_ERROR"

"""The GraphQL schema for the bank service.

Every field requires an authenticated caller (``AuthExtension``) and every read is limited to
the caller's active organization (``OrgScoped`` types, ``get_for_org`` lookups). Each root field
asks for one of bank's scopes (``bank_read``, ``bank_write``, ``bank_link``, ``bank_providers``;
``bank_all`` stands for all of them), which ``@auth(required_scopes: ...)`` publishes. Every write
asks for ``bank_editor``: a member holding it may link, sync, categorize and budget; only
``bank_admin`` sets up the providers banks are linked through (``provider_mutation``).

A guest of the organization (``arkitekt_service.collaborations``) reads the accounts put in their
collaborations, with their transactions, and nothing else: every read is held to them
(``finance.scoping.scope_queryset``), and the ``CollaborationGate`` drops whatever a resolver hands
out that is in none of them. Guests only read: no mutation and no subscription is open to them.

* ``AuthentikateExtension`` — authenticates the request from its bearer token
  and exposes the user/organization/client on ``info.context.request``.
* ``KoherentExtension`` — attributes every model write in a request to that
  identity (provenance).
* ``DjangoOptimizerExtension`` — batches/prefetches ORM access to avoid N+1s.
"""

from typing import Any

import strawberry
import strawberry_django
from arkitekt_datalayer import mutations as datalayer_mutations
from arkitekt_datalayer import scalars as datalayer_scalars
from arkitekt_datalayer.datalayer import load_config
from arkitekt_service.collaborations import graphql as collaboration_types
from arkitekt_service.graphql import (
    CollaborationGate,
    TelemetryExtension,
    annotate_schema,
)
from authentikate.strawberry.directives import AuthExtension, AuthSubscribeExtension
from authentikate.strawberry.extension import AuthentikateExtension
from django.db.models import Model, QuerySet
from kante.types import Info
from koherent.strawberry.extension import KoherentExtension
from strawberry.schema.config import StrawberryConfig
from strawberry_django.fields.field import StrawberryDjangoField
from strawberry_django.optimizer import DjangoOptimizerExtension

from bank_server.contract import ADMIN, EDITOR
from bank_server.logs import QuietErrorsSchema
from bank_server.service import service as bank_service
from finance import models, types
from finance.graphql import mutations, queries, subscriptions
from finance.scoping import get_for_org
from finance.types import imports as import_types
from finance.types import insights as insight_types
from finance.types import prices as price_types

#: What a member may put in a collaboration, read through their organization. A transaction and a
#: recurring payment go in with their account (they are part of it). Providers, connections and
#: statement imports hold or carry the organization's bank credentials and data, merchants and
#: budgets are the organization's own bookkeeping: none of them is ever shown to a guest.
SHAREABLE: frozenset[type[Model]] = frozenset(
    {models.BankAccount, models.Transaction, models.RecurringPayment, models.Category}
)


def _shareable(model: type[Model], id: strawberry.ID, info: Info) -> Model:
    """The object a collaboration mutation names, in the request's organization; refused unless it is shareable."""
    if model not in SHAREABLE:
        raise PermissionError(
            f"A {model.__name__} is never put in a collaboration: only accounts (with their transactions) and categories are"
        )
    return get_for_org(model, info, id=id)


#: The collaborations bank's accounts are shared in, which a guest of the organization is granted.
collaboration_api = collaboration_types.resolvers(fetch=_shareable)


def field(scope: str = "bank_read", **kwargs: Any) -> Any:  # noqa: ANN401 - as strawberry_django's: the value of `x: T = field()`
    """A field an app needs ``scope`` for (``bank_read``, unless it says otherwise)."""
    return strawberry_django.field(extensions=[AuthExtension(scopes=[scope])], **kwargs)


def mutation(
    scope: str = "bank_write", roles: list[str] | None = None, **kwargs: Any
) -> Any:  # noqa: ANN401 - as strawberry_django's: the value of `x: T = field()`
    """A write: an app needs ``scope`` for it, a member one of ``roles`` (``bank_editor`` unless it says
    otherwise; ``bank_admin`` holds every role)."""
    return strawberry_django.mutation(
        extensions=[AuthExtension(scopes=[scope], any_role_of=roles or [EDITOR])],
        **kwargs,
    )


def access_mutation(**kwargs: Any) -> Any:  # noqa: ANN401 - as strawberry_django's: the value of `x: T = field()`
    """A mutation that hands out read credentials: a read, for whoever may see what it reads."""
    return strawberry_django.mutation(
        extensions=[AuthExtension(scopes=["bank_read"])], **kwargs
    )


def upload_mutation(**kwargs: Any) -> Any:  # noqa: ANN401 - as strawberry_django's: the value of `x: T = field()`
    """A mutation that hands out (or finishes) upload credentials: gated by ``datalayer.upload_roles``.

    Holding any one of the configured roles is enough. Read once, at schema build -- a change to
    the config takes a restart, like every other setting.
    """
    roles = load_config().upload_roles or [EDITOR]
    return strawberry_django.mutation(
        extensions=[AuthExtension(scopes=["bank_write"], any_role_of=roles)], **kwargs
    )


def provider_mutation(**kwargs: Any) -> Any:  # noqa: ANN401 - as strawberry_django's: the value of `x: T = field()`
    """A change to the providers banks are linked through: only ``bank_admin`` may, through an app granted ``bank_providers``."""
    return strawberry_django.mutation(
        extensions=[AuthExtension(scopes=["bank_providers"], any_role_of=[ADMIN])],
        **kwargs,
    )


def subscription(**kwargs: Any) -> Any:  # noqa: ANN401 - as strawberry_django's: the value of `x: T = field()`
    """A subscription: what it streams is read, so an app needs ``bank_read`` for it."""
    return strawberry.subscription(
        extensions=[AuthSubscribeExtension(scopes=["bank_read"])], **kwargs
    )


class ActiveListField(StrawberryDjangoField):
    """A list field leaving archived rows out, unless its ``archived`` filter asks for them."""

    def get_queryset(self, queryset: QuerySet, info: Info, **kwargs: Any) -> QuerySet:  # noqa: ANN401 - strawberry_django's kwargs
        asked = getattr(kwargs.get("filters"), "archived", strawberry.UNSET)
        if asked in (None, strawberry.UNSET):
            queryset = queryset.filter(archive__isnull=True)
        return super().get_queryset(queryset, info, **kwargs)


@strawberry.type
class Query:
    """The root query type."""

    # Collaborations
    collaborations: list[collaboration_types.Collaboration] = field(
        resolver=collaboration_api.collaborations,
        description="The organization's collaborations bank holds accounts in (a guest: the ones granted to them).",
    )
    collaboration: collaboration_types.Collaboration = field(
        resolver=collaboration_api.collaboration,
        description="What bank holds in a collaboration, by its key (lok's).",
    )
    collaborations_stats: collaboration_types.CollaborationStats = field(
        resolver=collaboration_api.collaborations_stats,
        description="Count the collaborations `collaborations` lists, and the objects in them.",
    )

    bank_providers: list[types.BankProvider] = field(
        description="The providers the organization set up; banks are linked through one."
    )
    bank_provider: types.BankProvider = field(
        resolver=queries.bank_provider, description="A provider by id."
    )
    provider_kinds: list[types.ProviderKind] = field(
        resolver=queries.provider_kinds,
        description="The kinds of provider this server can run, each with its capabilities.",
    )
    bank_connections: list[types.BankConnection] = field(
        description="The organization's bank connections."
    )
    bank_connection: types.BankConnection = field(
        resolver=queries.bank_connection, description="A bank connection by id."
    )
    bank_accounts: list[types.BankAccount] = field(
        description="The organization's bank accounts (archived ones only through the `archived` filter).",
        field_cls=ActiveListField,
    )
    bank_account: types.BankAccount = field(
        resolver=queries.bank_account, description="A bank account by id."
    )
    transactions: list[types.Transaction] = field(
        description="Transactions across the organization's accounts (paginated, filterable, orderable)."
    )
    transaction: types.Transaction = field(
        resolver=queries.transaction, description="A transaction by id."
    )
    # Imports
    statement_imports: list[import_types.StatementImport] = field(
        description="The organization's statement imports (uploaded exports), newest first."
    )
    statement_import: import_types.StatementImport = field(
        resolver=queries.statement_import, description="A statement import by id."
    )
    import_category_mappings: list[import_types.ImportCategoryMapping] = field(
        description="Which category each imported category pair means."
    )
    merchants: list[types.Merchant] = field(
        description="The organization's merchants (paginated, filterable — e.g. `near` a point)."
    )
    merchant: types.Merchant = field(
        resolver=queries.merchant, description="A merchant by id."
    )
    merchant_rules: list[types.MerchantRule] = field(
        description="The organization's merchant rules."
    )
    merchant_locations: list[types.MerchantLocation] = field(
        description="Merchant locations (paginated, filterable — `near`, `unlocated`)."
    )
    merchant_location: types.MerchantLocation = field(
        resolver=queries.merchant_location, description="A merchant location by id."
    )
    merchant_locations_geojson: types.MerchantLocationFeatureCollection = field(
        resolver=queries.merchant_locations_geojson,
        description="Located merchant places as a typed GeoJSON FeatureCollection (valid GeoJSON as returned — hand it to a map renderer); same filters as `merchantLocations`, e.g. `within` a viewport.",
    )
    merchant_candidates: list[types.MerchantCandidate] = field(
        resolver=queries.merchant_candidates,
        description="Recurring counterparties without a merchant.",
    )
    merchant_candidates_count: int = field(
        resolver=queries.merchant_candidates_count,
        description="How many recurring counterparties have no merchant (all of them, past `merchantCandidates`' limit).",
    )
    spending_by_merchant: list[types.MerchantTotal] = field(
        resolver=queries.spending_by_merchant,
        description="Income, expense and net per merchant and currency.",
    )
    geocode_search: list[types.GeocodeResult] = field(
        resolver=queries.geocode_search,
        description="Places matching an address or name (OpenStreetMap).",
    )
    # Security prices (finance/prices): Scalable, Twelve Data, Yahoo behind one interface.
    security_listings: list[price_types.SecurityListing] = field(
        resolver=queries.security_listings,
        description="Which symbol prices each ISIN, per source.",
    )
    security_prices: price_types.PriceSeries = field(
        resolver=queries.security_prices, description="An ISIN's stored daily closes."
    )
    security_quote: price_types.SecurityQuote = field(
        resolver=queries.security_quote,
        description="The latest price of an ISIN, fetched now.",
    )
    position_performance: list[price_types.PositionPerformance] = field(
        resolver=queries.position_performance,
        description="How each depot position's price moved over a window.",
    )
    # Insights: typed stats per view, computed on read (finance/insights).
    merchant_insights: insight_types.MerchantInsights = field(
        resolver=queries.merchant_insights,
        description="Stats for one merchant (by id or key).",
    )
    location_insights: insight_types.LocationInsights = field(
        resolver=queries.location_insights, description="Stats for one merchant place."
    )
    area_insights: insight_types.AreaInsights = field(
        resolver=queries.area_insights,
        description="Stats for located places inside a circle or viewport.",
    )
    spending_grid: insight_types.GridCellCollection = field(
        resolver=queries.spending_grid,
        description="Spending in a viewport binned into map cells (typed GeoJSON).",
    )
    category_insights: insight_types.CategoryInsights = field(
        resolver=queries.category_insights,
        description="Stats for one category, children rolled up.",
    )
    period_overview: insight_types.PeriodOverview = field(
        resolver=queries.period_overview,
        description="A dashboard for a window against a comparison window.",
    )
    portfolio_insights: insight_types.PortfolioInsights = field(
        resolver=queries.portfolio_insights,
        description="The depot: value over time, allocation, positions, investment income.",
    )
    recurring_insights: insight_types.RecurringInsights = field(
        resolver=queries.recurring_insights,
        description="Recurring payments: commitment, due, missed, price changes.",
    )
    account_insights: insight_types.AccountInsights = field(
        resolver=queries.account_insights, description="Stats for one account."
    )
    suggest_categories: list[types.CategorySuggestion] = field(
        resolver=queries.suggest_categories,
        description="The categories a transaction most likely belongs to.",
    )
    transactions_count: int = field(
        resolver=queries.transactions_count,
        description="How many transactions match the filters.",
    )
    categories: list[types.Category] = field(
        description="The organization's categories."
    )
    category: types.Category = field(
        resolver=queries.category, description="A category by id."
    )
    category_rules: list[types.CategoryRule] = field(
        description="The organization's categorization rules."
    )
    category_rule: types.CategoryRule = field(
        resolver=queries.category_rule, description="A categorization rule by id."
    )
    budgets: list[types.Budget] = field(description="The organization's budgets.")
    trashes: list[types.Trash] = field(
        resolver=mutations.trashes,
        description="What the organization trashed (categories, rules, budgets, merchants), newest first.",
    )
    budget: types.Budget = field(resolver=queries.budget, description="A budget by id.")
    recurring_payments: list[types.RecurringPayment] = field(
        description="Detected recurring payments."
    )
    recurring_payment: types.RecurringPayment = field(
        resolver=queries.recurring_payment, description="A recurring payment by id."
    )
    holdings: list[types.HoldingSnapshot] = field(
        resolver=queries.holdings,
        description="A depot's positions on a day (its latest synced day by default).",
    )
    bank_institutions: list[types.Institution] = field(
        resolver=queries.bank_institutions,
        description="The banks a provider can link in a country.",
    )
    auth_session: types.AuthSession = field(
        resolver=mutations.auth_session, description="Where a login is. No side effect."
    )

    balance_totals: list[types.BalanceTotal] = field(
        resolver=queries.balance_totals,
        description="The latest balance of every account (or the filtered ones), summed per account kind and currency.",
    )
    spending_by_category: list[types.CategoryTotal] = field(
        resolver=queries.spending_by_category,
        description="Income, expense and net per category and currency.",
    )
    cashflow: list[types.CashflowBucket] = field(
        resolver=queries.cashflow,
        description="Income, expense and net per month or week and currency.",
    )
    top_counterparties: list[types.CounterpartyTotal] = field(
        resolver=queries.top_counterparties,
        description="Where the most money went, or came from.",
    )
    balance_history: list[types.BalancePoint] = field(
        resolver=queries.balance_history,
        description="An account's end-of-day balance over a range.",
    )
    budget_status: list[types.BudgetStatus] = field(
        resolver=queries.budget_status, description="Budgeted vs. spent for a month."
    )
    forecast: list[types.ForecastPoint] = field(
        resolver=queries.forecast,
        description="An account's expected balance over the coming days.",
    )


@strawberry.type
class Mutation:
    """The root mutation type."""

    # Collaborations (view only for the guests they are granted to)
    add_to_collaboration = mutation(
        scope="bank_share",
        resolver=collaboration_api.add_to_collaboration,
        description="Put an account in a collaboration (lok's, by its key) for its guests to read, with its transactions, balances, holdings and recurring payments (live), and the categories they are in (as they are now). Never a provider, a connection, an import, a merchant or a budget. The first thing put in makes bank's row of the collaboration.",
    )
    add_many_to_collaboration = mutation(
        scope="bank_share",
        resolver=collaboration_api.add_many_to_collaboration,
        description="Put several accounts or categories in a collaboration at once, each with what it needs to be read; all or none.",
    )
    share_workflow = mutation(
        scope="bank_share",
        resolver=collaboration_api.share_workflow,
        description="Put what a workflow (its root task) created in bank in a collaboration, as it is now: the categories it made, and the recurring payments of accounts already shared. Accounts and transactions come from a bank or an import, never from a workflow: accounts are never put in this way, and transactions, which record no workflow, are reported unknown. `dryRun` only says what would be put in.",
    )
    remove_from_collaboration = mutation(
        scope="bank_share",
        resolver=collaboration_api.remove_from_collaboration,
        description="Take an account or a category out of a collaboration, with what it brought that nothing else there needs.",
    )
    delete_collaboration = mutation(
        scope="bank_share",
        resolver=collaboration_api.delete_collaboration,
        description="Take everything bank holds in a collaboration (by its key) out of it: its guests read none of it here any more. lok's collaboration and its grants stay.",
    )

    create_enable_banking_provider = provider_mutation(
        resolver=mutations.create_enable_banking_provider,
        description="Admins: set up an Enable Banking application (id and private key) as a provider.",
    )
    update_enable_banking_provider = provider_mutation(
        resolver=mutations.update_enable_banking_provider,
        description="Admins: change an Enable Banking provider; an empty key keeps the stored one.",
    )
    create_scalable_provider = provider_mutation(
        resolver=mutations.create_scalable_provider,
        description="Admins: let the organization link Scalable Capital.",
    )
    update_provider = provider_mutation(
        resolver=mutations.update_provider,
        description="Admins: rename, enable or disable any provider, or change its capabilities.",
    )
    delete_provider = provider_mutation(
        resolver=mutations.delete_provider,
        description="Admins: remove a provider that has no active or pending connections.",
    )
    start_link = mutation(
        scope="bank_link",
        resolver=mutations.start_link,
        description="Start a login through a provider; returns the auth session.",
    )
    complete_auth = mutation(
        scope="bank_link",
        resolver=mutations.complete_auth,
        description="REDIRECT: finish with the code. POLL: advance one step; call until not PENDING.",
    )
    resume_auth = mutation(
        scope="bank_link",
        resolver=mutations.resume_auth,
        description="The same login again (a fresh openUrl if the old one cannot be reused).",
    )
    cancel_auth = mutation(
        scope="bank_link",
        resolver=mutations.cancel_auth,
        description="Drop a login that will not be finished. Idempotent.",
    )
    revoke_bank_connection = mutation(
        scope="bank_link",
        resolver=mutations.revoke_bank_connection,
        description="Withdraw a bank consent; data is kept.",
    )
    sync_account = mutation(
        scope="bank_link",
        resolver=mutations.sync_account,
        description="Pull an account from the bank now.",
    )
    sync_connection = mutation(
        scope="bank_link",
        resolver=mutations.sync_connection,
        description="Pull every account of a connection now.",
    )

    create_merchant = mutation(
        resolver=mutations.create_merchant,
        description="Create a merchant (aliases from `fromTransactions` by default) and match it everywhere.",
    )
    resolve_security_listings = mutation(
        resolver=mutations.resolve_security_listings,
        description="Find listings for ISINs (OpenFIGI + preferred exchanges).",
    )
    pin_security_listing = mutation(
        resolver=mutations.pin_security_listing,
        description="Choose the symbol an ISIN is priced by, for one source.",
    )
    refresh_security_prices = mutation(
        resolver=mutations.refresh_security_prices,
        description="Fetch and store daily closes from the enabled sources.",
    )
    create_merchant_rule = mutation(
        resolver=mutations.create_merchant_rule,
        description="Create a rule mapping matching transactions to a merchant.",
    )
    update_merchant_rule = mutation(
        resolver=mutations.update_merchant_rule, description="Change a merchant rule."
    )
    delete_merchant_rule = mutation(
        resolver=mutations.delete_merchant_rule, description="Trash a merchant rule."
    )
    upsert_merchant = mutation(
        resolver=mutations.upsert_merchant,
        description="Create a merchant, or update the one with this key (aliases are added).",
    )
    update_merchant = mutation(
        resolver=mutations.update_merchant,
        description="Change a merchant; a new default category re-categorizes its transactions.",
    )
    delete_merchant = mutation(
        resolver=mutations.delete_merchant,
        description="Trash a merchant; its transactions keep it until purged, then are categorized again.",
    )
    merge_merchants = mutation(
        resolver=mutations.merge_merchants,
        description="Fold one merchant into another.",
    )
    add_merchant_alias = mutation(
        resolver=mutations.add_merchant_alias,
        description="Teach a merchant another spelling.",
    )
    remove_merchant_alias = mutation(
        resolver=mutations.remove_merchant_alias,
        description="Trash a merchant spelling.",
    )
    create_merchant_location = mutation(
        resolver=mutations.create_merchant_location,
        description="Add a place to a merchant.",
    )
    update_merchant_location = mutation(
        resolver=mutations.update_merchant_location,
        description="Correct a merchant place.",
    )
    delete_merchant_location = mutation(
        resolver=mutations.delete_merchant_location,
        description="Trash a merchant place.",
    )
    geocode_merchant_location = mutation(
        resolver=mutations.geocode_merchant_location,
        description="Look a place up (OpenStreetMap) and fill in its address and coordinates.",
    )
    assign_merchant = mutation(
        resolver=mutations.assign_merchant,
        description="Link many transactions to a merchant (by id or key) and place (by id or store number), by hand; null hands them back to matching.",
    )
    create_category = mutation(
        resolver=mutations.create_category, description="Create a category."
    )
    update_category = mutation(
        resolver=mutations.update_category, description="Change a category."
    )
    delete_category = mutation(
        resolver=mutations.delete_category,
        description="Trash a category (reassigning its transactions now, or handing them back to rules and suggestions when purged); `dryRun` reports what would happen.",
    )
    seed_default_categories = mutation(
        resolver=mutations.seed_default_categories,
        description="Add the base categories this organization lacks; returns all categories.",
    )
    sync_base_categories = mutation(
        resolver=mutations.sync_base_categories,
        description="Add base categories this organization does not have yet; returns the created ones.",
    )
    restore_base_category = mutation(
        resolver=mutations.restore_base_category,
        description="Bring back a deleted base category.",
    )
    create_category_rule = mutation(
        resolver=mutations.create_category_rule,
        description="Create a categorization rule.",
    )
    update_category_rule = mutation(
        resolver=mutations.update_category_rule,
        description="Change a categorization rule.",
    )
    delete_category_rule = mutation(
        resolver=mutations.delete_category_rule,
        description="Trash a categorization rule.",
    )
    reapply_rules = mutation(
        resolver=mutations.reapply_rules,
        description="Run the rules over existing transactions.",
    )
    restore_trash = mutation(
        resolver=mutations.restore_trash,
        description="Bring a trashing back (refused if a live row took one of its keys meanwhile).",
    )
    purge_trash = mutation(
        roles=[ADMIN],
        resolver=mutations.purge_trash,
        description="Admins: delete a trashing for good, before the trash empties itself.",
    )
    archive_bank_account = mutation(
        resolver=mutations.archive_bank_account,
        description="Archive a closed account: read-only, out of lists, never synced.",
    )
    unarchive_bank_account = mutation(
        resolver=mutations.unarchive_bank_account,
        description="Make an archived account active again.",
    )

    categorize_transaction = mutation(
        resolver=mutations.categorize_transaction,
        description="Set or clear a transaction's category.",
    )
    set_transaction_note = mutation(
        resolver=mutations.set_transaction_note,
        description="Set or clear a transaction's note.",
    )
    mark_transfer = mutation(
        resolver=mutations.mark_transfer,
        description="Pin or un-pin a transaction as a transfer between own accounts.",
    )
    categorize_transactions = mutation(
        resolver=mutations.categorize_transactions,
        description="Set or clear the category of many transactions at once.",
    )
    mark_transfers = mutation(
        resolver=mutations.mark_transfers,
        description="Pin or un-pin many transactions as transfers at once.",
    )

    create_budget = mutation(
        resolver=mutations.create_budget, description="Create a monthly budget."
    )
    update_budget = mutation(
        resolver=mutations.update_budget, description="Change a budget."
    )
    delete_budget = mutation(
        resolver=mutations.delete_budget, description="Trash a budget."
    )
    detect_recurring = mutation(
        resolver=mutations.detect_recurring, description="Detect recurring payments."
    )
    set_recurring_status = mutation(
        resolver=mutations.set_recurring_status,
        description="Confirm or ignore a recurring payment.",
    )
    set_recurring_statuses = mutation(
        resolver=mutations.set_recurring_statuses,
        description="Confirm or ignore many recurring payments at once.",
    )

    # Uploads (the datalayer): request a grant, write the file to S3, finish, then import it.
    request_bigfile_upload = upload_mutation(
        resolver=datalayer_mutations.request_bigfile_upload,
        description="Request temporary S3 credentials to upload one file (e.g. a statement export to import).",
    )
    finish_bigfile_upload = upload_mutation(
        resolver=datalayer_mutations.finish_bigfile_upload,
        description="Finalize a file upload after the client has written the object.",
    )
    refresh_bigfile_upload = upload_mutation(
        description="Reissue upload credentials for a bigfile upload still in flight, to the same key, so a write that outlives its credentials carries on. Only the uploader may, never for a finished store, and never past the upload's time limit",
        resolver=datalayer_mutations.refresh_bigfile_upload,
    )
    request_bigfile_access = access_mutation(
        resolver=datalayer_mutations.request_bigfile_access,
        description="Request temporary S3 read credentials for an uploaded file.",
    )

    # Imports: preview an uploaded export, map its categories, apply it.
    create_finanzguru_import = mutation(
        resolver=mutations.create_finanzguru_import,
        description="Preview an uploaded Finanzguru export (nothing is written into the accounts yet).",
    )
    apply_statement_import = mutation(
        resolver=mutations.apply_statement_import,
        description="Write a previewed import into the accounts (idempotent).",
    )
    set_import_category_mappings = mutation(
        resolver=mutations.set_import_category_mappings,
        description="Set which category imported category pairs mean.",
    )


@strawberry.type
class Subscription:
    """The root subscription type."""

    account_syncs = subscription(
        resolver=subscriptions.account_syncs,
        description="Events whenever one of the organization's accounts (or `account`) finished syncing.",
    )
    auth_session = subscription(
        resolver=subscriptions.auth_session,
        description="A login as it is now, then whenever it changes, until it is no longer PENDING. Only its starter may watch it.",
    )


# A federation schema is required because the authentikate types (User,
# Organization, …) are federated entities carrying ``@key`` directives.
class Schema(QuietErrorsSchema, strawberry.federation.Schema):
    """strawberry.federation.Schema, logging expected resolver errors as one line and bugs with a traceback (see logs.py)."""


schema = Schema(
    query=Query,
    mutation=Mutation,
    subscription=Subscription,
    config=StrawberryConfig(scalar_map={**datalayer_scalars.SCALAR_MAP}),
    # A guest of the organization is handed only what is in their collaborations (CollaborationGate).
    extensions=[
        TelemetryExtension,
        DjangoOptimizerExtension,
        AuthentikateExtension,
        CollaborationGate,
        KoherentExtension,
    ],
)

# Which structure each type is (`@identified`), the contract's catch-alls (`bank_all`, `bank_admin`),
# and, behind the gate, that bank lets guests in.
annotate_schema(schema, bank_service)

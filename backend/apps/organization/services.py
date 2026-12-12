"""Organization lifecycle and resource-scoped authorization."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

from django.core import signing
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q, QuerySet, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from apps.audit.models import AuditAction
from apps.audit.services import record
from apps.core.events import DomainEvent
from apps.core.exceptions import Conflict, NotFound, PermissionDenied, ValidationFailed
from apps.outbox.services import emit

from .models import (
    MembershipRole,
    Organization,
    OrganizationActivity,
    OrganizationActivityType,
    OrganizationInvitation,
    OrganizationInvitationProperty,
    OrganizationInvitationStatus,
    OrganizationMembership,
    OrganizationPropertyRelationship,
    OrganizationPropertyRole,
    OrganizationType,
    PropertyAssignment,
)

MANAGEMENT_ROLES = {MembershipRole.OWNER, MembershipRole.ADMIN, MembershipRole.PROPERTY_MANAGER}
FULL_ORGANIZATION_ROLES = {MembershipRole.OWNER, MembershipRole.ADMIN}
ASSIGNABLE_ROLES = {
    MembershipRole.PROPERTY_MANAGER,
    MembershipRole.ACCOUNTANT,
    MembershipRole.STAFF,
}
#: Roles a Team invitation or a Team role change may grant.
#:
#: OWNER is deliberately absent. An owner carries the Portfolio's standing to
#: operate, its subscription and the destination its rent settles into, so
#: ownership moves through its own explicit transfer — never as a role on an
#: invitation somebody accepts from an SMS.
INVITABLE_ROLES = {
    MembershipRole.ADMIN,
    MembershipRole.PROPERTY_MANAGER,
    MembershipRole.ACCOUNTANT,
    MembershipRole.STAFF,
}
INVITATION_LIFETIME = timedelta(days=7)
#: How far back an invitee's own list looks for invitations already answered.
INVITATION_HISTORY_WINDOW = timedelta(days=30)
INVITATION_SIGNING_SALT = "organization.portfolio-invitation.v1"

#: What each role may reach, before verification is considered.
#:
#: Clients render Team navigation from this rather than matching role names of
#: their own — a menu built from a role string in a browser is a second
#: authorization model, and it was drifting from this one.
ROLE_ABILITIES: dict[str, frozenset[str]] = {
    MembershipRole.OWNER: frozenset(
        {"operate_properties", "create_properties", "view_finances", "view_billing", "manage_team"}
    ),
    MembershipRole.ADMIN: frozenset(
        {"operate_properties", "create_properties", "view_finances", "view_billing", "manage_team"}
    ),
    MembershipRole.PROPERTY_MANAGER: frozenset({"operate_properties", "view_finances"}),
    MembershipRole.STAFF: frozenset({"operate_properties", "view_finances"}),
    MembershipRole.ACCOUNTANT: frozenset({"view_finances", "view_billing"}),
}
#: Abilities a Portfolio-wide role only exercises once the person behind it is
#: currently identified. Everything here changes who may operate or what the
#: business owes, which is exactly what a lapsed verification must not carry.
ELEVATED_ABILITIES = frozenset({"manage_team", "create_properties"})
ABILITIES = frozenset().union(*ROLE_ABILITIES.values())


def _shift_month(value: date, offset: int) -> date:
    """Return the first day of a month `offset` months from `value`."""
    month_index = value.year * 12 + value.month - 1 + offset
    return date(month_index // 12, month_index % 12 + 1, 1)


def _rent_collection_series(*, payments, charges: list, today: date) -> dict:
    """A dated, Portfolio-scoped collection projection for Provider Home.

    Confirmed payments are grouped by the day money was received. Outstanding
    is the balance that still exists now, grouped by the obligation's due date.
    This is deliberately not a historical balance reconstruction: the labels in
    both clients say "still outstanding" so a current fact is never presented as
    what the balance used to be at the end of a past month.
    """
    month_starts = [_shift_month(today.replace(day=1), offset) for offset in range(-11, 1)]
    years = list(range(today.year - 5, today.year + 1))

    monthly_collected = {value.strftime("%Y-%m"): 0 for value in month_starts}
    yearly_collected = {str(value): 0 for value in years}
    collected_by_month = (
        payments.filter(paid_on__gte=date(years[0], 1, 1), paid_on__lt=date(today.year + 1, 1, 1))
        .order_by()
        .annotate(month=TruncMonth("paid_on"))
        .values("month")
        .annotate(total=Sum("amount_minor"))
    )
    for row in collected_by_month:
        month_key = row["month"].strftime("%Y-%m")
        year_key = str(row["month"].year)
        if month_key in monthly_collected:
            monthly_collected[month_key] = row["total"] or 0
        yearly_collected[year_key] += row["total"] or 0

    monthly_outstanding = {value: 0 for value in monthly_collected}
    yearly_outstanding = {value: 0 for value in yearly_collected}
    for charge in charges:
        amount = charge.outstanding_minor
        if amount <= 0:
            continue
        month_key = charge.due_on.strftime("%Y-%m")
        year_key = str(charge.due_on.year)
        if month_key in monthly_outstanding:
            monthly_outstanding[month_key] += amount
        if year_key in yearly_outstanding:
            yearly_outstanding[year_key] += amount

    return {
        "currency": "GHS",
        "monthly": [
            {
                "period": key,
                "collected_minor": monthly_collected[key],
                "outstanding_minor": monthly_outstanding[key],
            }
            for key in monthly_collected
        ],
        "yearly": [
            {
                "period": key,
                "collected_minor": yearly_collected[key],
                "outstanding_minor": yearly_outstanding[key],
            }
            for key in yearly_collected
        ],
    }


def active_membership(*, organization: Organization, user) -> OrganizationMembership | None:
    return OrganizationMembership.objects.filter(
        organization=organization,
        organization__is_active=True,
        user=user,
        ended_at__isnull=True,
    ).first()


def get_organization_or_404(pk, user=None) -> Organization:
    organizations = Organization.objects.filter(id=pk, is_active=True)
    if user is not None:
        organizations = organizations.filter(
            memberships__user=user, memberships__ended_at__isnull=True
        )
    organization = organizations.first()
    if organization is None:
        raise NotFound("We could not find that organization.")
    return organization


def assert_can_manage_organization(organization: Organization, user) -> OrganizationMembership:
    membership = active_membership(organization=organization, user=user)
    if membership is None or membership.role not in FULL_ORGANIZATION_ROLES:
        raise PermissionDenied("You do not have permission to manage this organization.")
    return membership


def _has_current_verification(user, kind) -> bool:
    from apps.trust.models import SubjectType
    from apps.trust.services import current_for

    return current_for(SubjectType.USER, user.id, kind) is not None


def elevated_authority_missing(user) -> list[str]:
    """What stands between this person and Portfolio-wide authority.

    Being made an administrator is not the same as being able to act as one.
    Team administration and creating Properties for the business wait on a
    current identity verification, and they keep waiting if that verification
    later lapses — which is the difference between checking somebody once at the
    door and knowing who they are while they work.

    An approved provider verification contains an identity review: a reviewer
    read their government ID to decide it, and the decision writes an identity
    record of its own. That is why an owner approved to operate is never asked
    for a second document here.
    """
    from apps.trust.models import VerificationKind

    if getattr(user, "is_staff", False):
        return []
    if _has_current_verification(user, VerificationKind.IDENTITY):
        return []
    if _has_current_verification(user, VerificationKind.PROVIDER):
        return []
    return ["identity"]


def assert_elevated_authority(user) -> None:
    """Refuse a Portfolio-wide act by somebody we cannot currently identify."""
    missing = elevated_authority_missing(user)
    if missing:
        raise PermissionDenied(
            "Verify your identity before changing who may operate this Portfolio.",
            details={"reason": "verification_required", "requirements": missing},
        )


def has_portfolio_standing(organization) -> bool:
    """Whether this Portfolio itself may operate.

    A Portfolio stands on its owners: at least one active owner whose provider
    verification is current. Every other role operates on that standing instead
    of holding one of their own, which is what being invited into a Portfolio
    means — a property manager is not asked to become an independent provider
    before doing the job they were invited to do.

    Memoized only inside a declared read; see `apps.core.memo`.
    """
    from apps.core.memo import cached

    organization_id = getattr(organization, "pk", organization)
    return cached(
        ("organization.portfolio_standing", str(organization_id)),
        lambda: _has_portfolio_standing(organization_id),
    )


def _has_portfolio_standing(organization_id) -> bool:
    from apps.trust.models import SubjectType, VerificationKind
    from apps.trust.services import current_for

    owner_ids = OrganizationMembership.objects.filter(
        organization_id=organization_id,
        organization__is_active=True,
        role=MembershipRole.OWNER,
        ended_at__isnull=True,
    ).values_list("user_id", flat=True)
    return any(
        current_for(SubjectType.USER, owner_id, VerificationKind.PROVIDER) is not None
        for owner_id in owner_ids
    )


def operates_through_membership(user) -> bool:
    """Whether a Portfolio somebody else stands behind is open to this person.

    The Team half of "may this account enter the provider workspace". An owner's
    own provider verification answers that for them; every other role answers it
    with the membership.

    Without this, accepting an invitation created a membership no screen would
    open: the Portfolio appeared in ``/me/.contexts`` while the workspace itself
    still refused, because access was read from the member's own provider
    verification — which nobody had asked them for and which the invitation was
    never about.
    """
    return (
        OrganizationMembership.objects.filter(
            user=user,
            ended_at__isnull=True,
            organization__is_active=True,
        )
        .exclude(role=MembershipRole.OWNER)
        .exists()
    )


def membership_access(membership, *, standing: bool | None = None) -> dict:
    """What one membership actually reaches right now.

    Membership, role and Property assignment decide its shape; current
    verification decides how much of that shape is live. Four states, and the
    difference between them is what the person is told:

    * ``active`` — the role is whole.
    * ``limited`` — they are in, and some capabilities name what they wait on.
      This is the ordinary first state of a new member, and it is a workspace
      with explanations in it rather than an empty one.
    * ``pending_verification`` — a Portfolio-wide role whose holder we cannot
      currently identify. They keep their scope; the elevated acts wait.
    * ``revoked`` — the membership has ended, so it reaches nothing.

    `standing` is passed by callers rendering a roster, so the Portfolio's
    standing is resolved once rather than once per member.
    """
    role = membership.role
    scope = (
        "portfolio_wide"
        if role in FULL_ORGANIZATION_ROLES
        else "assigned_financial"
        if role == MembershipRole.ACCOUNTANT
        else "assigned_properties"
    )
    if membership.ended_at is not None:
        return {
            "state": "revoked",
            "requirements": [],
            "scope": scope,
            "can": {ability: False for ability in sorted(ABILITIES)},
        }

    missing = elevated_authority_missing(membership.user)
    portfolio_stands = (
        has_portfolio_standing(membership.organization_id) if standing is None else standing
    )
    abilities = ROLE_ABILITIES.get(role, frozenset())
    can = {
        ability: ability in abilities and not (ability in ELEVATED_ABILITIES and missing)
        for ability in sorted(ABILITIES)
    }
    # Adding a Property commits the Portfolio to something strangers are later
    # shown, so it waits for the Portfolio's own standing as well.
    can["create_properties"] = can["create_properties"] and portfolio_stands

    requirements = [*missing]
    if not portfolio_stands:
        requirements.append("portfolio_standing")
    state = (
        "pending_verification"
        if role in FULL_ORGANIZATION_ROLES and missing
        else "limited"
        if requirements
        else "active"
    )
    return {"state": state, "requirements": requirements, "scope": scope, "can": can}


def _organization_property_memberships(*, prop, user) -> QuerySet:
    return OrganizationMembership.objects.filter(
        user=user,
        ended_at__isnull=True,
        organization__is_active=True,
        organization__property_relationships__property=prop,
        organization__property_relationships__ended_at__isnull=True,
    ).distinct()


def may_approve_spending(*, prop, user) -> bool:
    """Whether this person may commit the owner's money on this property.

    Deliberately narrower than ``can_manage_property``. Running a repair is
    operational, and staff, agents and listing managers may do it; agreeing to
    pay an artisan is the payer's decision (owner, 2026-10-20): the owner, a
    Portfolio owner or administrator, or the Property Manager assigned to this
    property. Platform staff never — operating Danpa HQ is not owning a house.
    """
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if str(prop.owner_id) == str(user.id):
        return True
    owners = prop.relationships.filter(user=user, ended_at__isnull=True, relationship_type="owner")
    if owners.exists():
        return True
    memberships = _organization_property_memberships(prop=prop, user=user)
    if memberships.filter(role__in=FULL_ORGANIZATION_ROLES).exists():
        return True
    return PropertyAssignment.objects.filter(
        membership__in=memberships.filter(role=MembershipRole.PROPERTY_MANAGER),
        property=prop,
        ended_at__isnull=True,
    ).exists()


def can_access_property(*, prop, user) -> bool:
    if user.is_staff:
        return True
    if (
        str(prop.owner_id) == str(user.id)
        or (prop.managed_by_id and str(prop.managed_by_id) == str(user.id))
        or prop.relationships.filter(user=user, ended_at__isnull=True).exists()
    ):
        return True
    memberships = _organization_property_memberships(prop=prop, user=user)
    if memberships.filter(role__in=FULL_ORGANIZATION_ROLES).exists():
        return True
    return PropertyAssignment.objects.filter(
        membership__in=memberships,
        property=prop,
        ended_at__isnull=True,
    ).exists()


def can_manage_property(*, prop, user) -> bool:
    """Whether this person may work on this property.

    Read by `property_capabilities` for every row of a listing, and again by
    callers that go on to act. Memoized only inside a declared read, keyed on
    the pairing because the answer is about both. See `apps.core.memo`.
    """
    from apps.core.memo import cached

    return cached(
        ("organization.can_manage_property", prop.pk, getattr(user, "pk", None)),
        lambda: _can_manage_property(prop=prop, user=user),
    )


def _can_manage_property(*, prop, user) -> bool:
    if user.is_staff:
        return True
    prepared = getattr(prop, "_property_list_can_manage", None)
    if prepared is not None:
        return bool(prepared)
    if (
        str(prop.owner_id) == str(user.id)
        or (prop.managed_by_id and str(prop.managed_by_id) == str(user.id))
        or prop.relationships.filter(
            user=user,
            ended_at__isnull=True,
            relationship_type__in=[
                "owner",
                "manager",
                "agent",
                "company_representative",
                "listing_manager",
            ],
        ).exists()
    ):
        return True
    memberships = _organization_property_memberships(prop=prop, user=user)
    if memberships.filter(role__in=FULL_ORGANIZATION_ROLES).exists():
        return True
    scoped = memberships.filter(role__in={MembershipRole.PROPERTY_MANAGER, MembershipRole.STAFF})
    return PropertyAssignment.objects.filter(
        membership__in=scoped,
        property=prop,
        ended_at__isnull=True,
    ).exists()


def properties_for_user(user, *, include_archived: bool = False):
    from apps.property.models import Property

    organization_ids = OrganizationMembership.objects.filter(
        user=user,
        ended_at__isnull=True,
        organization__is_active=True,
    ).values_list("organization_id", flat=True)
    full_org_ids = OrganizationMembership.objects.filter(
        user=user,
        ended_at__isnull=True,
        role__in=FULL_ORGANIZATION_ROLES,
    ).values_list("organization_id", flat=True)
    assigned_property_ids = PropertyAssignment.objects.filter(
        membership__user=user,
        membership__organization_id__in=organization_ids,
        membership__ended_at__isnull=True,
        ended_at__isnull=True,
    ).values_list("property_id", flat=True)
    full_org_property_ids = OrganizationPropertyRelationship.objects.filter(
        organization_id__in=full_org_ids,
        ended_at__isnull=True,
    ).values_list("property_id", flat=True)
    manager = Property.all_objects if include_archived else Property.objects
    return _properties_by_id(
        manager,
        manager.filter(
            Q(owner=user)
            | Q(managed_by=user)
            | Q(relationships__user=user, relationships__ended_at__isnull=True)
            | Q(id__in=assigned_property_ids)
            | Q(id__in=full_org_property_ids)
        ),
    )


def _properties_by_id(manager, matching):
    """`matching`'s Properties, once each, as a queryset with no join of its own.

    The scope filters cross to-many relations, so `matching` can repeat a row.
    The old answer was `.distinct()` on the outer queryset, and every caller
    then added `select_related`: PostgreSQL had to plan a DISTINCT over every
    column of every joined table, 15-35 ms of planning per statement for rows
    that execute in about 1 ms. An `id IN (subquery)` removes the duplicates
    the same way and leaves the outer query free to widen.
    """
    return manager.filter(id__in=matching.values("id"))


def properties_for_organization_member(*, organization: Organization, user, include_archived=False):
    from apps.property.models import Property

    membership = active_membership(organization=organization, user=user)
    if membership is None:
        return Property.objects.none()
    manager = Property.all_objects if include_archived else Property.objects
    rows = manager.filter(
        organization_relationships__organization=organization,
        organization_relationships__ended_at__isnull=True,
    )
    if membership.role not in FULL_ORGANIZATION_ROLES:
        rows = rows.filter(
            member_assignments__membership=membership,
            member_assignments__ended_at__isnull=True,
        )
    return _properties_by_id(manager, rows)


def properties_in_scope(*, user, organization=None):
    """The Properties a provider-side list is about.

    One Portfolio when the caller names one — membership is required, and a role
    without Portfolio-wide access sees only what is assigned to it — and
    otherwise every Property the account can reach.

    Every provider list hangs off Properties: the Properties themselves, the
    agreements granted on their Units, the viewing requests against their
    listings, the tenancy requests to move into them. Each asked this question
    for itself and each answered "everything, everywhere", which is how one
    Portfolio's agreements stayed on screen while another Portfolio was
    selected. There is one answer now, and this is it.
    """
    if not organization:
        return properties_for_user(user)
    try:
        scope = uuid.UUID(str(organization))
    except ValueError as exc:
        # An unparseable id is not a different answer from an id that belongs to
        # somebody else: both are "no such Portfolio here".
        raise NotFound("We could not find that Portfolio.") from exc
    return properties_for_organization_member(
        organization=get_organization_or_404(scope, user), user=user
    )


#: How many past tenants the portfolio read carries for the Archive.
PAST_TENANTS_SHOWN = 200


def _open_tenancy_request_rows(property_ids) -> list:
    from apps.occupancy.models import JoinRequestStatus, PropertyJoinRequest

    return list(
        PropertyJoinRequest.objects.filter(
            property_id__in=property_ids,
            status__in={JoinRequestStatus.PENDING, JoinRequestStatus.APPROVED},
        ).select_related("requester", "property", "unit", "bed", "lease")
    )


def _tenancy_request_payload(row, user) -> dict:
    return {
        "id": str(row.id),
        "requester_id": str(row.requester_id),
        "requester_display": row.requester.display_name,
        "property_id": str(row.property_id),
        "property_title": row.property.title,
        "unit_id": str(row.unit_id),
        "unit_label": row.unit.label or "Unit",
        "bed_id": str(row.bed_id) if row.bed_id else None,
        "bed_label": row.bed.label if row.bed else None,
        "status": row.status,
        "message": row.message,
        "decision_note": row.decision_note,
        "lease_id": str(row.lease_id) if row.lease_id else None,
        "lease_status": row.lease.status if row.lease else None,
        "created_at": row.created_at.isoformat(),
        "can_manage": row.property.is_managed_by(user),
    }


def portfolio_tenancy_requests(*, organization: Organization, user) -> dict:
    """Only the Portfolio's private tenancy requests, as `portfolio_summary` lists them.

    The Applications screen needs these and the Portfolio's name, nothing else,
    and used to read the whole Portfolio summary for them.
    """
    properties = properties_for_organization_member(organization=organization, user=user)
    property_ids = list(properties.values_list("id", flat=True))
    return {
        "organization": {"id": str(organization.id), "name": organization.name},
        "tenancy_requests": [
            _tenancy_request_payload(row, user) for row in _open_tenancy_request_rows(property_ids)
        ],
    }


def portfolio_summary(
    *, organization: Organization, user, home_only: bool = False, finance_only: bool = False,
) -> dict:
    """Read the scoped Portfolio and omit unrelated detail for Home or Finance."""
    from apps.lease.models import Lease, LeaseStatus
    from apps.occupancy.models import (
        JoinRequestStatus,
        Occupancy,
        OccupancyStatus,
        PropertyJoinRequest,
    )
    from apps.payments.models import Settlement, SettlementStatus, TransactionStatus
    from apps.property.capabilities import property_capabilities
    from apps.property.models import Unit
    from apps.rent.models import (
        ChargeStatus,
        PaymentStatus,
        PropertyExpense,
        RentCharge,
        RentPayment,
    )

    properties = properties_for_organization_member(organization=organization, user=user)
    if home_only:
        properties = properties.only("id", "title", "created_at")
    else:
        properties = properties.select_related("address__locality")
    property_rows = list(properties)
    property_ids = [row.id for row in property_rows]
    units = Unit.objects.filter(property_id__in=property_ids, is_active=True)
    units = units.only("id") if home_only else units.select_related("property")
    if home_only or finance_only:
        unit_rows = list(units)
    else:
        # The tenant-access rows below read each Unit's condition review,
        # amenities, listing and occupancy. Load those as collections, exactly
        # as the Units screen does, instead of about six queries per Unit.
        from apps.property.read_models import prepare_unit_card_rows

        unit_rows = prepare_unit_card_rows(units)
    unit_ids = [row.id for row in unit_rows]
    occupancies = list(
        Occupancy.objects.filter(
            property_id__in=property_ids,
            ended_at__isnull=True,
            status="active",
        ).select_related(
            "user", "user__profile__avatar", "property", "unit", "bed", "tenancy", "lease"
        )
    )
    # Physical availability starts as soon as possession is recorded, even if
    # the agreement still needs a lease. Keep that boundary aligned with
    # `unit_is_occupied`; active tenant/lease counts below remain deliberately
    # narrower.
    occupied_unit_ids = set(
        Occupancy.objects.filter(
            property_id__in=property_ids,
            ended_at__isnull=True,
            status__in=[OccupancyStatus.PENDING_LEASE, OccupancyStatus.ACTIVE],
        ).values_list("unit_id", flat=True)
    )
    leases = list(
        Lease.objects.filter(unit_id__in=unit_ids).values_list("id", "status")
    )
    lease_ids = [lease_id for lease_id, _ in leases]
    charges = list(
        RentCharge.objects.filter(lease_id__in=lease_ids).prefetch_related("adjustments")
    )
    payments = RentPayment.objects.filter(lease_id__in=lease_ids)
    today = timezone.localdate()
    outstanding = sum(row.outstanding_minor for row in charges)
    overdue = sum(
        row.outstanding_minor
        for row in charges
        if row.status in {ChargeStatus.DUE, ChargeStatus.PART_PAID} and row.due_on < today
    )
    confirmed_payments = payments.filter(status=PaymentStatus.CONFIRMED)
    payment_totals = payments.filter(
        status__in=[PaymentStatus.CONFIRMED, PaymentStatus.CLAIMED]
    ).aggregate(
        confirmed=Sum("amount_minor", filter=Q(status=PaymentStatus.CONFIRMED)),
        claimed=Count("pk", filter=Q(status=PaymentStatus.CLAIMED)),
    )
    rent_collection = _rent_collection_series(
        payments=confirmed_payments,
        charges=charges,
        today=today,
    )
    settlements = Settlement.objects.filter(
        beneficiary_organization=organization,
        transaction__status=TransactionStatus.SUCCEEDED,
        transaction__intent__lease__unit__property_id__in=property_ids,
        gross_amount_currency="GHS",
    ).select_related(
        "transaction__intent__tenant",
        "transaction__intent__lease__unit__property",
    )
    settled = Q(status=SettlementStatus.SETTLED)
    settlement_totals = settlements.aggregate(
        online=Sum("transaction__amount_minor"),
        gross=Sum("gross_amount_minor", filter=settled),
        fees=Sum("fee_amount_minor", filter=settled),
        net=Sum("net_amount_minor", filter=settled),
        awaiting=Sum(
            "gross_amount_minor",
            filter=Q(status__in=[SettlementStatus.PENDING, SettlementStatus.PROCESSING]),
        ),
        attention=Sum(
            "gross_amount_minor",
            filter=Q(status__in=[SettlementStatus.FAILED, SettlementStatus.REVERSED]),
        ),
    )
    expense_total = (
        PropertyExpense.objects.filter(
            organization=organization, property_id__in=property_ids
        ).aggregate(total=Sum("amount_minor"))["total"]
        or 0
    )
    payment_rows = payments.select_related("lease__tenant", "lease__unit__property")
    #: A claim the other side recorded is work this user still owes an answer to.
    #: It must never fall off the list because ten newer records exist, so the
    #: awaiting set is taken whole and merged with the recent window.
    awaiting_payments = list(
        payment_rows.filter(status=PaymentStatus.CLAIMED).exclude(recorded_by_id=user.id)
    )
    awaiting_ids = {row.id for row in awaiting_payments}
    recent_payments = awaiting_payments + [
        row for row in payment_rows[:10] if row.id not in awaiting_ids
    ]
    join_requests = PropertyJoinRequest.objects.filter(property_id__in=property_ids)
    tenancy_request_rows = (
        [] if home_only or finance_only else _open_tenancy_request_rows(property_ids)
    )
    pending_requests = (
        join_requests.filter(status=JoinRequestStatus.PENDING).count()
        if home_only or finance_only
        else sum(row.status == JoinRequestStatus.PENDING for row in tenancy_request_rows)
    )

    charges_by_lease: dict[object, list] = {}
    for charge in charges:
        charges_by_lease.setdefault(charge.lease_id, []).append(charge)

    def tenant_avatar(person) -> str | None:
        from apps.identity.avatar import avatar_url  # function-scope cross-domain import

        profile = getattr(person, "profile", None)
        return avatar_url(profile) if profile is not None else None

    def tenant_row(occupancy) -> dict:
        """Project one active allocation without guessing its agreement.

        A Unit can contain several independently let hostel beds. The previous
        projection indexed live leases by Unit, so every person in such a room
        could be shown against whichever bed lease happened to be read last.
        Active Occupancy already carries the exact Tenancy and Lease; those are
        the only authoritative joins for a provider tenant row.
        """
        lease = occupancy.lease
        tenancy = occupancy.tenancy
        lease_charges = charges_by_lease.get(occupancy.lease_id, [])
        open_charges = [charge for charge in lease_charges if charge.outstanding_minor > 0]
        overdue_charges = [charge for charge in open_charges if charge.due_on < today]
        next_due = min(open_charges, key=lambda charge: charge.due_on, default=None)
        rent_status = "overdue" if overdue_charges else "outstanding" if open_charges else "current"
        return {
            "occupancy_id": str(occupancy.id),
            "tenancy_id": str(tenancy.id) if tenancy else None,
            "tenancy_status": tenancy.status if tenancy else None,
            "user_id": str(occupancy.user_id),
            "name": occupancy.user.display_name,
            # Their photo, as the same on-demand endpoint their own profile uses.
            # Readable by this provider through `files.can_read`'s tenancy branch.
            "avatar_url": tenant_avatar(occupancy.user),
            "property_id": str(occupancy.property_id),
            "property_title": occupancy.property.title,
            "unit_id": str(occupancy.unit_id),
            "unit_label": occupancy.unit.label or "Unit",
            "bed_id": str(occupancy.bed_id) if occupancy.bed_id else None,
            "bed_label": occupancy.bed.label if occupancy.bed else None,
            "lease_id": str(lease.id) if lease else None,
            "lease_status": lease.status if lease else None,
            "lease_rent_minor": lease.rent_minor if lease else None,
            "lease_rent_currency": lease.rent_currency if lease else None,
            "lease_rent_period": lease.rent_period if lease else None,
            "lease_starts_on": lease.starts_on.isoformat() if lease else None,
            "lease_ends_on": lease.ends_on.isoformat() if lease and lease.ends_on else None,
            "ended_at": occupancy.ended_at.isoformat() if occupancy.ended_at else None,
            "rent": {
                "status": rent_status,
                "outstanding_minor": sum(charge.outstanding_minor for charge in open_charges),
                "overdue_minor": sum(charge.outstanding_minor for charge in overdue_charges),
                "next_due_on": next_due.due_on.isoformat() if next_due else None,
            },
        }

    tenant_rows = [tenant_row(row) for row in occupancies]

    tenant_rows.sort(
        key=lambda row: (
            row["property_title"].casefold(),
            row["unit_label"].casefold(),
            (row["bed_label"] or "").casefold(),
            row["name"].casefold(),
        )
    )
    activities = [
        {
            "id": str(row.id),
            "kind": "tenant_joined",
            "title": f"{row.user.display_name} joined {row.property.title}",
            "at": row.created_at.isoformat(),
        }
        for row in occupancies[:5]
    ] + [
        {
            "id": str(row.id),
            "kind": "property_added",
            "title": f"{row.title} was added privately",
            "at": row.created_at.isoformat(),
        }
        for row in property_rows[:5]
    ]
    activities.sort(key=lambda row: row["at"], reverse=True)

    payload: dict = {
        "organization": {"id": str(organization.id), "name": organization.name},
        "counts": {
            "properties": len(property_rows),
            "units": len(unit_rows),
            "occupied_units": len(occupied_unit_ids),
            "vacant_units": max(len(unit_rows) - len(occupied_unit_ids), 0),
            "active_tenants": len(occupancies),
            "active_leases": sum(status == LeaseStatus.ACTIVE for _, status in leases),
            # Compatibility for installed clients. New invitations cannot be
            # created and the retirement migration revokes any that were open.
            "pending_invitations": 0,
            "pending_join_requests": pending_requests,
            "maintenance_alerts": None,
        },
        "rent_collection": rent_collection,
        "money": {
            "outstanding_minor": outstanding,
            "overdue_minor": overdue,
            "confirmed_received_minor": payment_totals["confirmed"] or 0,
            # PSP-confirmed tenant payment and provider payout are deliberately
            # separate. A tenant can have paid while Paystack still owes the
            # Portfolio its batch settlement.
            "online_paid_minor": settlement_totals["online"] or 0,
            "settled_gross_minor": settlement_totals["gross"] or 0,
            "settled_fee_minor": settlement_totals["fees"] or 0,
            "settled_net_minor": settlement_totals["net"] or 0,
            "awaiting_settlement_minor": settlement_totals["awaiting"] or 0,
            "settlement_attention_minor": settlement_totals["attention"] or 0,
            "expenses_minor": expense_total,
            #: Every claim still waiting for the other party to agree it.
            "pending_payment_records": payment_totals["claimed"],
            #: Only the claims this user owes an answer to. A record the user
            #: made themselves is waiting on the counterparty, not on them, and
            #: counting it as their work overstates what they have to do.
            "payment_records_awaiting_you": len(awaiting_payments),
        },
        "tenants": tenant_rows,
        "recent_payments": [
            {
                "id": str(payment.id),
                "lease_id": str(payment.lease_id),
                "tenant_name": payment.lease.tenant.display_name,
                "property_title": payment.lease.unit.property.title,
                "unit_label": payment.lease.unit.label or "Unit",
                "amount_minor": payment.amount_minor,
                "currency": payment.amount_currency,
                "status": payment.status,
                "paid_on": payment.paid_on.isoformat(),
                "method_display": payment.get_method_display(),
                "recorded_by_tenant": payment.recorded_by_tenant,
                "awaiting_you": payment.status == PaymentStatus.CLAIMED
                and str(payment.recorded_by_id) != str(user.id),
                "verification_source": payment.verification_source,
                "source": payment.payment_source,
                "evidence": payment.payment_evidence,
            }
            for payment in recent_payments
        ],
        "recent_activity": activities[:8],
    }
    if home_only:
        from apps.application.models import ApplicationStatus, RentalApplication
        from apps.property.read_models import property_management_expression

        manageable_properties = properties.alias(
            can_prepare_agreements=property_management_expression(user=user)
        ).filter(can_prepare_agreements=True).values("pk")
        accepted_applications = RentalApplication.objects.filter(
            unit__property_id__in=manageable_properties,
            status=ApplicationStatus.ACCEPTED,
            concluded_at__isnull=True,
            superseded_by__isnull=True,
        ).filter(~Exists(
            Lease.objects.filter(application_id=OuterRef("pk")).exclude(status=LeaseStatus.CANCELLED)
        ))
        approved_requests = join_requests.filter(
            property_id__in=manageable_properties,
            status=JoinRequestStatus.APPROVED,
            lease__isnull=True,
        )
        payload["agreements_to_prepare"] = (
            accepted_applications.order_by().values("pk")
            .union(approved_requests.order_by().values("pk"), all=True)
            .count()
        )
        return payload

    # Past tenants, for the Tenants page's Archive (owner, 2026-10-05). Ended
    # allocations in these properties, most recent first, each with whatever
    # rent is still owed on its lease — a tenant who left owing is still worth
    # finding. Capped: an archive is looked through, not reported on.
    past_occupancies = [] if finance_only else list(
        Occupancy.objects.filter(property_id__in=property_ids, status=OccupancyStatus.ENDED)
        .select_related(
            "user", "user__profile__avatar", "property", "unit", "bed", "tenancy", "lease"
        )
        .order_by("-ended_at", "-created_at")[:PAST_TENANTS_SHOWN]
    )
    past_lease_ids = {row.lease_id for row in past_occupancies if row.lease_id}
    past_lease_ids -= set(charges_by_lease)
    for charge in RentCharge.objects.filter(lease_id__in=past_lease_ids).prefetch_related(
        "adjustments"
    ):
        charges_by_lease.setdefault(charge.lease_id, []).append(charge)
    past_tenant_rows = [tenant_row(row) for row in past_occupancies]
    # One cache across the whole portfolio: the answers that do not vary by
    # property (is there a payment rail, which of this member's Portfolios hold
    # a verified destination) are resolved once rather than per row.
    capability_cache: dict = {}
    capabilities_by_property = {
        str(prop.id): property_capabilities(prop=prop, user=user, cache=capability_cache)
        for prop in property_rows
    }
    capability_rows = list(capabilities_by_property.values())
    for row in tenant_rows:
        # Recording an off-platform payment is `leases`, not `payment_collection`
        # — the same authority the lease-ledger endpoint enforces. It used to
        # read collection readiness, which meant a provider who had not set up
        # a payout destination lost the ability to acknowledge cash they had
        # actually been handed.
        row["can_record_payment"] = bool(
            capabilities_by_property.get(row["property_id"], {})
            .get("leases", {})
            .get("allowed", False)
        )

    tenancy_requests = [_tenancy_request_payload(row, user) for row in tenancy_request_rows]

    from apps.property import access_codes
    from apps.property.serializers import unit_availability
    from apps.trust.condition import snapshot as condition_snapshot

    tenant_access = []
    for unit in (() if finance_only else unit_rows):
        code = access_codes.snapshot(unit)
        for field in ("expires_at", "issued_at"):
            if code[field] is not None:
                code[field] = code[field].isoformat()
        allowed = bool(
            capabilities_by_property.get(str(unit.property_id), {})
            .get("tenant_access", {})
            .get("allowed", False)
        )
        code["can_rotate"] = bool(code["can_rotate"] and allowed)
        code["can_revoke"] = bool(code["can_revoke"] and allowed)
        # Same key as the Unit read, so one client component serves both.
        code["can_manage"] = allowed
        tenant_access.append(
            {
                "property_id": str(unit.property_id),
                "property_title": unit.property.title,
                "unit_id": str(unit.id),
                "unit_label": unit.label or "Unit",
                "condition_state": condition_snapshot(unit)["condition_state"],
                "availability": unit_availability(unit),
                "access_code": code,
                "can_manage": allowed,
            }
        )
    tenant_access.sort(
        key=lambda row: (row["property_title"].casefold(), row["unit_label"].casefold())
    )

    from .finance import portfolio_profit_loss

    profit_loss = portfolio_profit_loss(
        payments=confirmed_payments,
        expenses=PropertyExpense.objects.filter(
            organization=organization, property_id__in=property_ids,
        ),
        settlements=settlements,
    )
    recent_settlements = settlements.order_by("-transaction__paid_at", "-created_at")[:20]
    payload.update({
        "profit_loss": profit_loss,
        "verification": {
            "tenant_access_ready": sum(row["tenant_access"]["allowed"] for row in capability_rows),
            "payments_ready": sum(row["payment_collection"]["allowed"] for row in capability_rows),
            "properties_total": len(property_rows),
        },
        "tenancy_requests": tenancy_requests,
        "tenant_access": tenant_access,
        "past_tenants": past_tenant_rows,
        "recent_settlements": [
            {
                "id": str(settlement.id),
                "transaction_id": str(settlement.transaction_id),
                "tenant_name": settlement.transaction.intent.tenant.display_name,
                "property_title": settlement.transaction.intent.lease.unit.property.title,
                "unit_label": settlement.transaction.intent.lease.unit.label or "Unit",
                "status": settlement.status,
                "status_display": settlement.get_status_display(),
                "gross_minor": settlement.gross_amount_minor,
                # Pending values do not yet contain Paystack's actual fee. Do
                # not expose an estimate as if it were a final deduction.
                "fee_minor": (
                    settlement.fee_amount_minor
                    if settlement.status == SettlementStatus.SETTLED
                    else None
                ),
                "net_minor": (
                    settlement.net_amount_minor
                    if settlement.status == SettlementStatus.SETTLED
                    else None
                ),
                "currency": settlement.gross_amount_currency,
                "paid_at": (
                    settlement.transaction.paid_at.isoformat()
                    if settlement.transaction.paid_at
                    else None
                ),
                "settled_at": (
                    settlement.settled_at.isoformat() if settlement.settled_at else None
                ),
            }
            for settlement in recent_settlements
        ],
    })
    return payload


def owned_portfolio(user) -> Organization | None:
    """The one Portfolio this account owns, or nothing if it has none yet.

    Ownership is an active OWNER membership. A Portfolio somebody was invited
    into is theirs to work in and never theirs to own, which is the whole
    difference this function exists to state.
    """
    membership = (
        OrganizationMembership.objects.filter(
            user=user,
            role=MembershipRole.OWNER,
            ended_at__isnull=True,
            organization__is_active=True,
        )
        .select_related("organization")
        .order_by("created_at")
        .first()
    )
    return membership.organization if membership else None


def provisioned_portfolio_identity(user) -> tuple[str, str]:
    """What Danpa HQ calls the Portfolio it is about to provision.

    A business provider's Portfolio is the business: it takes the company or
    agency name the account registered, because that is the name its tenants,
    agreements and receipts will carry. An individual's is their own, and
    "{First name}'s Portfolio" is how a person refers to it out loud.

    Both are a starting point, not a decision. The owner renames it in
    Portfolio settings, which is the one Portfolio detail they may always
    change — and it is why Danpa HQ never has to ask for a name up front.
    """
    # A reverse one-to-one that does not exist raises an AttributeError
    # subclass, so the default here is reached rather than jumped over.
    landlord = getattr(user, "landlord_profile", None)
    agent = getattr(user, "agent_profile", None)
    company = (getattr(landlord, "company_name", "") or "").strip()
    agency = (getattr(agent, "agency_name", "") or "").strip()
    if getattr(landlord, "is_company", False) and company:
        return company[:180], OrganizationType.PROPERTY_COMPANY
    if agency:
        return agency[:180], OrganizationType.PROPERTY_MANAGER
    first = (getattr(user, "first_name", "") or "").strip()
    if not first:
        first = (getattr(user, "display_name", "") or "").strip().split(" ")[0]
    return (f"{first}'s Portfolio" if first else "My Portfolio")[:180], (
        OrganizationType.INDIVIDUAL_OWNER
    )


@transaction.atomic
def provision_provider_portfolio(*, user, actor=None) -> Organization:
    """Every provider owns exactly one Portfolio, and Danpa HQ makes it.

    Called when provider access is approved, which is the moment somebody
    becomes a provider. Idempotent by necessity as well as by design: approval
    can be decided more than once over an account's life — a lapse, a re-check,
    a restored account — and this is also the repair path for the accounts
    approved before Danpa HQ provisioned anything. Two calls, one Portfolio.

    The row lock is on the account, so two approvals arriving together resolve
    into the same Portfolio instead of racing to create a second one.
    """
    from apps.identity.models import User

    User.objects.select_for_update().filter(pk=user.pk).first()
    existing = owned_portfolio(user)
    if existing is not None:
        return existing

    name, organization_type = provisioned_portfolio_identity(user)
    return create_organization(
        user=user,
        actor=actor,
        provisioned=True,
        data={
            "name": name,
            "organization_type": organization_type,
            # Residential is where a Ghanaian provider almost always starts, and
            # the owner adds the rest in Portfolio settings. Asking first would
            # be a setup form, which is the thing this replaced.
            "activities": [OrganizationActivityType.RESIDENTIAL],
        },
    )


@transaction.atomic
def create_organization(*, user, data: dict, actor=None, provisioned: bool = False) -> Organization:
    """Write one Portfolio down. Deliberately not reachable from the API.

    Danpa HQ decides when a Portfolio exists — `provision_provider_portfolio` is
    the only caller in the product, and there is no endpoint behind which a
    normal user can reach this. A Portfolio used to be something somebody set
    up, which meant an account could accumulate them, and two Portfolios one
    person owns is two of everything: two subscriptions, two Teams, two places
    a Property could have been filed and one of them wrong.

    The guard below is the rule itself rather than a caller's good manners: an
    account owns one Portfolio, and a second is refused here.
    """
    name = str(data.get("name", "")).strip()
    organization_type = data.get("organization_type")
    activities = set(data.get("activities") or [])
    if not name:
        raise ValidationFailed("Give your Portfolio a name.")
    if organization_type not in OrganizationType.values:
        raise ValidationFailed("Choose a valid management type.")
    if not activities or not activities.issubset(set(OrganizationActivityType.values)):
        raise ValidationFailed("Choose at least one valid property activity.")
    if owned_portfolio(user) is not None:
        raise Conflict(
            "This account already has its Danpa HQ Portfolio. "
            "Rename it in Portfolio settings, or join another Portfolio by invitation.",
            details={"reason": "portfolio_already_provisioned"},
        )

    organization = Organization.objects.create(
        name=name,
        organization_type=organization_type,
        created_by=user,
    )
    OrganizationActivity.objects.bulk_create(
        [OrganizationActivity(organization=organization, activity=value) for value in activities]
    )
    OrganizationMembership.objects.create(
        organization=organization,
        user=user,
        role=MembershipRole.OWNER,
        invited_by=actor or user,
        joined_at=timezone.now(),
    )
    # A Portfolio is the subscriber, so it gets its billing account and its Free
    # subscription in the same transaction that creates it. Nobody is asked for
    # payment details; Free is the plan you are on until you choose otherwise.
    from apps.billing import enforcement as billing

    billing.on_portfolio_created(organization=organization, actor=actor or user)
    record(
        action=AuditAction.CREATE,
        aggregate_type="organization",
        aggregate_id=organization.id,
        actor=actor or user,
        metadata={
            "organization_type": organization_type,
            "activities": sorted(activities),
            # Who decided this Portfolio should exist. Everything Danpa HQ
            # provisions says so, so an audit reader never has to infer it from
            # the absence of a form.
            "provisioned": provisioned,
            "owner_id": str(user.id),
        },
    )
    emit(
        DomainEvent(
            "organization.created.v1",
            "organization",
            str(organization.id),
            {
                "owner_id": str(user.id),
                "organization_type": organization_type,
                "provisioned": provisioned,
            },
        )
    )
    return organization


@transaction.atomic
def update_organization(*, organization: Organization, actor, data: dict) -> Organization:
    assert_can_manage_organization(organization, actor)
    changes: dict[str, list] = {}
    if "name" in data:
        name = str(data["name"]).strip()
        if not name:
            raise ValidationFailed("Give your Portfolio a name.")
        if name != organization.name:
            changes["name"] = [organization.name, name]
            organization.name = name
    if "organization_type" in data:
        value = data["organization_type"]
        if value not in OrganizationType.values:
            raise ValidationFailed("Choose a valid Portfolio type.")
        if value != organization.organization_type:
            changes["organization_type"] = [organization.organization_type, value]
            organization.organization_type = value
    if changes:
        organization.save(update_fields=[*changes.keys(), "updated_at"])
    if "activities" in data:
        activities = set(data["activities"])
        if not activities or not activities.issubset(set(OrganizationActivityType.values)):
            raise ValidationFailed("Choose at least one valid property activity.")
        before = set(organization.activities.values_list("activity", flat=True))
        if activities != before:
            OrganizationActivity.objects.filter(organization=organization).exclude(
                activity__in=activities
            ).delete()
            OrganizationActivity.objects.bulk_create(
                [
                    OrganizationActivity(organization=organization, activity=value)
                    for value in activities - before
                ]
            )
            changes["activities"] = [sorted(before), sorted(activities)]
    if changes:
        record(
            action=AuditAction.UPDATE,
            aggregate_type="organization",
            aggregate_id=organization.id,
            actor=actor,
            changes=changes,
            metadata={"action": "portfolio_settings_changed"},
        )
        emit(
            DomainEvent(
                "organization.settings_changed.v1",
                "organization",
                str(organization.id),
                {"changed_fields": sorted(changes)},
            )
        )
    return organization


def invitation_token(invitation: OrganizationInvitation) -> str:
    return signing.dumps(
        {"invitation_id": str(invitation.id), "nonce": invitation.nonce},
        salt=INVITATION_SIGNING_SALT,
        compress=True,
    )


def _assert_invitation_token(invitation: OrganizationInvitation, token: str) -> None:
    try:
        payload = signing.loads(token, salt=INVITATION_SIGNING_SALT, max_age=INVITATION_LIFETIME)
    except signing.BadSignature as exc:
        raise PermissionDenied("That Portfolio invitation link is invalid or has expired.") from exc
    if payload != {"invitation_id": str(invitation.id), "nonce": invitation.nonce}:
        raise PermissionDenied("That Portfolio invitation link is invalid.")


def _record_invitation_event(*, invitation, actor, action: str, event_name: str) -> None:
    record(
        action=AuditAction.PERMISSION_CHANGE,
        aggregate_type="organization",
        aggregate_id=invitation.organization_id,
        actor=actor,
        metadata={
            "action": action,
            "invitation_id": str(invitation.id),
            "role": invitation.role,
            "invitee_user_id": str(invitation.invitee_user_id or ""),
        },
    )
    emit(
        DomainEvent(
            event_name,
            "organization_invitation",
            str(invitation.id),
            {
                "organization_id": str(invitation.organization_id),
                "invitee_user_id": str(invitation.invitee_user_id or ""),
                "role": invitation.role,
            },
        )
    )


@transaction.atomic
def create_invitation(
    *, organization: Organization, actor, invitee_phone: str, role: str, property_ids=None
) -> OrganizationInvitation:
    from apps.billing import enforcement as billing

    assert_can_manage_organization(organization, actor)
    if role not in MembershipRole.values:
        raise ValidationFailed("Choose a valid Portfolio role.")
    if role not in INVITABLE_ROLES:
        raise ValidationFailed(
            "Ownership is not granted by invitation. Transferring a Portfolio is its own "
            "deliberate workflow.",
            details={"reason": "ownership_transfer_required"},
        )
    # Told now rather than at the door. Inviting somebody the plan has no seat
    # for turns one person's problem into two people's.
    billing.assert_feature(organization=organization, key="TEAM_MANAGEMENT")
    billing.assert_can_add_team_member(organization=organization)
    # Deciding who may operate a business is the elevated act, so it is asked of
    # the person doing it now rather than once, whenever they joined.
    assert_elevated_authority(actor)

    from apps.identity.models import User

    invitee = User.objects.filter(phone=invitee_phone, is_active=True).first()
    if (
        invitee
        and OrganizationMembership.objects.filter(
            organization=organization, user=invitee, ended_at__isnull=True
        ).exists()
    ):
        raise Conflict("That person is already an active Portfolio member.")
    existing_invitation = OrganizationInvitation.objects.filter(
        organization=organization,
        invitee_phone=invitee_phone,
        status=OrganizationInvitationStatus.PENDING,
    ).first()
    if existing_invitation is not None:
        existing_invitation = expire_invitation(existing_invitation)
        if existing_invitation.status == OrganizationInvitationStatus.PENDING:
            raise Conflict("A pending invitation already exists for that phone number.")

    invitation = OrganizationInvitation.objects.create(
        organization=organization,
        invitee_phone=invitee_phone,
        invitee_user=invitee,
        role=role,
        invited_by=actor,
        expires_at=timezone.now() + INVITATION_LIFETIME,
    )
    requested_ids = set(property_ids or [])
    if requested_ids:
        if role not in ASSIGNABLE_ROLES:
            raise ValidationFailed("Owners and administrators already have Portfolio-wide access.")
        valid = list(
            OrganizationPropertyRelationship.objects.filter(
                organization=organization,
                property_id__in=requested_ids,
                ended_at__isnull=True,
            ).values_list("property_id", flat=True)
        )
        if len(set(valid)) != len(requested_ids):
            raise ValidationFailed("Choose only Properties in this Portfolio.")
        OrganizationInvitationProperty.objects.bulk_create(
            [
                OrganizationInvitationProperty(invitation=invitation, property_id=property_id)
                for property_id in valid
            ]
        )
    _record_invitation_event(
        invitation=invitation,
        actor=actor,
        action="invitation_created",
        event_name="organization.invitation_created.v1",
    )
    return invitation


@transaction.atomic
def expire_invitation(invitation: OrganizationInvitation) -> OrganizationInvitation:
    invitation = OrganizationInvitation.objects.select_for_update().get(id=invitation.id)
    if invitation.status != OrganizationInvitationStatus.PENDING:
        return invitation
    if invitation.expires_at > timezone.now():
        return invitation
    invitation.status = OrganizationInvitationStatus.EXPIRED
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=["status", "responded_at", "updated_at"])
    _record_invitation_event(
        invitation=invitation,
        actor=None,
        action="invitation_expired",
        event_name="organization.invitation_expired.v1",
    )
    return invitation


def invitations_for_invitee(user, *, include_history: bool = False):
    """Invitations addressed to this person's number.

    Pending ones are the work. Recent history is included on request, because
    "nothing is waiting" and "the one you were sent expired last week" are
    different things to be told, and a screen that could say only the first was
    the screen people reported as broken after following an old link.
    """
    rows = OrganizationInvitation.objects.filter(invitee_phone=user.phone)
    if not include_history:
        rows = rows.filter(status=OrganizationInvitationStatus.PENDING)
    else:
        rows = rows.filter(
            Q(status=OrganizationInvitationStatus.PENDING)
            | Q(created_at__gte=timezone.now() - INVITATION_HISTORY_WINDOW)
        )
    resolved = [
        expire_invitation(row)
        for row in rows.select_related("organization", "invited_by").order_by("-created_at")[:40]
    ]
    if not include_history:
        resolved = [row for row in resolved if row.status == OrganizationInvitationStatus.PENDING]
    # Pending first; the rest stay newest-first behind them.
    return sorted(resolved, key=lambda row: row.status != OrganizationInvitationStatus.PENDING)


def invitation_by_token(*, invitation_id, token: str) -> OrganizationInvitation:
    """The invitation a secure link points at, whatever state it is now in.

    The signature is checked without an age limit on purpose. Age is not what
    decides this: the invitation's own status does, and an expired link whose
    holder is told "expired" is a working screen, while one that 403s on the
    signature is the blank page this endpoint exists to replace. A bad or
    unmatched signature is a 404, so the endpoint cannot be used to discover
    that an invitation exists.
    """
    invitation = (
        OrganizationInvitation.objects.filter(id=invitation_id)
        .select_related("organization", "invited_by")
        .first()
    )
    if invitation is None:
        raise NotFound("We could not find that Portfolio invitation.")
    try:
        payload = signing.loads(token, salt=INVITATION_SIGNING_SALT)
    except signing.BadSignature as exc:
        raise NotFound("We could not find that Portfolio invitation.") from exc
    if payload != {"invitation_id": str(invitation.id), "nonce": invitation.nonce}:
        raise NotFound("We could not find that Portfolio invitation.")
    return expire_invitation(invitation)


#: Why an invitation can no longer be answered, said to the person holding it.
#:
#: "No longer pending" was the whole of what four different endings used to say,
#: and a client with one sentence for all of them cannot tell somebody whether to
#: wait, ask again, or look at the account they are signed in as.
INVITATION_REFUSALS: dict[str, str] = {
    OrganizationInvitationStatus.EXPIRED: (
        "That Portfolio invitation expired. Ask them to send a new one."
    ),
    OrganizationInvitationStatus.DECLINED: (
        "That Portfolio invitation was declined. Ask them to send a new one."
    ),
    OrganizationInvitationStatus.REVOKED: "That Portfolio invitation was withdrawn.",
    OrganizationInvitationStatus.ACCEPTED: "That Portfolio invitation has already been used.",
}


@transaction.atomic
def accept_invitation(*, invitation: OrganizationInvitation, actor, token: str):
    invitation = (
        OrganizationInvitation.objects.select_for_update()
        .select_related("organization")
        .get(id=invitation.id)
    )
    _assert_invitation_token(invitation, token)
    # Before the state of the invitation, because its state is not a stranger's
    # business: whoever opened this link either is the invitee or learns nothing.
    if actor.phone != invitation.invitee_phone:
        raise PermissionDenied(
            "This Portfolio invitation belongs to another phone number.",
            details={"reason": "wrong_account"},
        )
    invitation = expire_invitation(invitation)
    existing = OrganizationMembership.objects.filter(
        organization=invitation.organization, user=actor, ended_at__isnull=True
    ).first()
    if invitation.status == OrganizationInvitationStatus.ACCEPTED:
        # Accepting twice is one person pressing a button twice — a double tap, a
        # retried request, the link opened again from the SMS. The first one
        # decided it, so this returns what it decided instead of an error about
        # a membership they already hold.
        if invitation.invitee_user_id == actor.id and existing is not None:
            return existing
        raise Conflict(
            INVITATION_REFUSALS[OrganizationInvitationStatus.ACCEPTED],
            details={"reason": "already_used"},
        )
    if invitation.status != OrganizationInvitationStatus.PENDING:
        raise Conflict(
            INVITATION_REFUSALS.get(invitation.status, "That Portfolio invitation is closed."),
            details={"reason": invitation.status},
        )
    if existing is not None:
        raise Conflict(
            "You already belong to this Portfolio.", details={"reason": "already_member"}
        )
    if invitation.role not in INVITABLE_ROLES:
        # A pending invitation written before ownership left this path.
        raise Conflict(
            "Ownership is not granted by invitation. Transferring a Portfolio is its own "
            "deliberate workflow.",
            details={"reason": "ownership_transfer_required"},
        )
    if invitation.role in FULL_ORGANIZATION_ROLES:
        # Routine roles walk in and are told what their first tasks need. A
        # Portfolio-wide one reaches the Team, the plan and the money, so it is
        # the one role whose holder we insist on identifying first.
        missing = elevated_authority_missing(actor)
        if missing:
            raise PermissionDenied(
                "Verify your identity before accepting administrator access to a Portfolio.",
                details={"reason": "verification_required", "requirements": missing},
            )

    # The authoritative seat check, inside the transaction that takes the seat.
    # The invitation was checked too, but a plan can change or another invitee
    # can accept between the two, and this is the moment the seat exists.
    from apps.billing import enforcement as billing

    billing.assert_can_add_team_member(organization=invitation.organization)

    membership = OrganizationMembership.objects.create(
        organization=invitation.organization,
        user=actor,
        role=invitation.role,
        invited_by=invitation.invited_by,
        joined_at=timezone.now(),
    )
    activated_assignments = []
    if invitation.role in ASSIGNABLE_ROLES:
        activated_assignments = [
            PropertyAssignment(
                membership=membership,
                property_id=selection.property_id,
                assigned_by=invitation.invited_by,
            )
            for selection in invitation.property_selections.all()
        ]
        PropertyAssignment.objects.bulk_create(activated_assignments)
    invitation.status = OrganizationInvitationStatus.ACCEPTED
    invitation.invitee_user = actor
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=["status", "invitee_user", "responded_at", "updated_at"])
    _record_invitation_event(
        invitation=invitation,
        actor=actor,
        action="invitation_accepted",
        event_name="organization.invitation_accepted.v1",
    )
    record(
        action=AuditAction.PERMISSION_CHANGE,
        aggregate_type="organization",
        aggregate_id=invitation.organization_id,
        actor=actor,
        metadata={
            "action": "membership_activated",
            "membership_id": str(membership.id),
            "role": membership.role,
        },
    )
    emit(
        DomainEvent(
            "organization.membership_activated.v1",
            "organization_membership",
            str(membership.id),
            {
                "organization_id": str(invitation.organization_id),
                "user_id": str(actor.id),
                "role": membership.role,
            },
        )
    )
    for assignment in activated_assignments:
        record(
            action=AuditAction.PERMISSION_CHANGE,
            aggregate_type="property",
            aggregate_id=assignment.property_id,
            actor=actor,
            metadata={
                "action": "property_assigned",
                "membership_id": str(membership.id),
                "invitation_id": str(invitation.id),
            },
        )
        emit(
            DomainEvent(
                "organization.property_assigned.v1",
                "property_assignment",
                str(assignment.id),
                {
                    "organization_id": str(invitation.organization_id),
                    "membership_id": str(membership.id),
                    "property_id": str(assignment.property_id),
                },
            )
        )
    return membership


@transaction.atomic
def decline_invitation(*, invitation: OrganizationInvitation, actor, token: str):
    invitation = OrganizationInvitation.objects.select_for_update().get(id=invitation.id)
    _assert_invitation_token(invitation, token)
    if actor.phone != invitation.invitee_phone:
        raise PermissionDenied(
            "This Portfolio invitation belongs to another phone number.",
            details={"reason": "wrong_account"},
        )
    invitation = expire_invitation(invitation)
    if invitation.status != OrganizationInvitationStatus.PENDING:
        raise Conflict(
            INVITATION_REFUSALS.get(invitation.status, "That Portfolio invitation is closed."),
            details={"reason": invitation.status},
        )
    invitation.status = OrganizationInvitationStatus.DECLINED
    invitation.invitee_user = actor
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=["status", "invitee_user", "responded_at", "updated_at"])
    _record_invitation_event(
        invitation=invitation,
        actor=actor,
        action="invitation_declined",
        event_name="organization.invitation_declined.v1",
    )
    return invitation


@transaction.atomic
def revoke_invitation(*, invitation: OrganizationInvitation, actor):
    assert_can_manage_organization(invitation.organization, actor)
    invitation = expire_invitation(invitation)
    if invitation.status != OrganizationInvitationStatus.PENDING:
        raise Conflict("That Portfolio invitation is no longer pending.")
    invitation.status = OrganizationInvitationStatus.REVOKED
    invitation.revoked_by = actor
    invitation.responded_at = timezone.now()
    invitation.save(update_fields=["status", "revoked_by", "responded_at", "updated_at"])
    _record_invitation_event(
        invitation=invitation,
        actor=actor,
        action="invitation_revoked",
        event_name="organization.invitation_revoked.v1",
    )
    return invitation


@transaction.atomic
def add_membership(*, organization: Organization, actor, user, role: str):
    """Internal compatibility helper; public APIs must use invitations."""
    assert_can_manage_organization(organization, actor)
    if role not in MembershipRole.values:
        raise ValidationFailed("Choose a valid Portfolio role.")
    if OrganizationMembership.objects.filter(
        organization=organization, user=user, ended_at__isnull=True
    ).exists():
        raise Conflict("That person already belongs to this Portfolio.")
    return OrganizationMembership.objects.create(
        organization=organization,
        user=user,
        role=role,
        invited_by=actor,
        joined_at=timezone.now(),
    )


@transaction.atomic
def assign_property(*, organization: Organization, property, membership, actor):
    assert_can_manage_organization(organization, actor)
    assert_elevated_authority(actor)
    if membership.organization_id != organization.id or membership.ended_at is not None:
        raise ValidationFailed("Choose an active member of this organization.")
    if membership.role not in ASSIGNABLE_ROLES:
        raise ValidationFailed("Owners and administrators already have Portfolio-wide access.")
    if not OrganizationPropertyRelationship.objects.filter(
        organization=organization, property=property, ended_at__isnull=True
    ).exists():
        raise PermissionDenied("This property does not belong to this Portfolio.")
    assignment, created = PropertyAssignment.objects.get_or_create(
        membership=membership,
        property=property,
        ended_at=None,
        defaults={"assigned_by": actor},
    )
    if not created:
        raise Conflict("That member is already assigned to this property.")
    record(
        action=AuditAction.PERMISSION_CHANGE,
        aggregate_type="property",
        aggregate_id=property.id,
        actor=actor,
        metadata={"membership_id": str(membership.id), "action": "property_assigned"},
    )
    emit(
        DomainEvent(
            "organization.property_assigned.v1",
            "property_assignment",
            str(assignment.id),
            {
                "organization_id": str(organization.id),
                "membership_id": str(membership.id),
                "property_id": str(property.id),
            },
        )
    )
    return assignment


def _assert_actor_may_manage_target(*, organization, actor_membership, target_membership) -> None:
    if (
        target_membership.role == MembershipRole.OWNER
        and actor_membership.role != MembershipRole.OWNER
    ):
        raise PermissionDenied("Only a Portfolio owner can change another owner's access.")


@transaction.atomic
def change_membership_role(*, organization, membership, actor, role: str):
    actor_membership = assert_can_manage_organization(organization, actor)
    assert_elevated_authority(actor)
    if membership.organization_id != organization.id or membership.ended_at is not None:
        raise NotFound("We could not find that active Portfolio member.")
    if role not in MembershipRole.values:
        raise ValidationFailed("Choose a valid Portfolio role.")
    if role not in INVITABLE_ROLES:
        raise ValidationFailed(
            "Ownership is not granted from the Team roster. Transferring a Portfolio is its own "
            "deliberate workflow.",
            details={"reason": "ownership_transfer_required"},
        )
    _assert_actor_may_manage_target(
        organization=organization,
        actor_membership=actor_membership,
        target_membership=membership,
    )
    previous = membership.role
    if previous == role:
        return membership
    if role in FULL_ORGANIZATION_ROLES:
        # The same rule acceptance applies, applied to a promotion: nobody holds
        # Portfolio-wide authority whose identity is not currently established.
        missing = elevated_authority_missing(membership.user)
        if missing:
            raise Conflict(
                f"{membership.user.display_name} must verify their identity before taking "
                "administrator access.",
                details={"reason": "grantee_verification_required", "requirements": missing},
            )
    if previous == MembershipRole.OWNER and role != MembershipRole.OWNER:
        remaining = organization.memberships.filter(
            role=MembershipRole.OWNER, ended_at__isnull=True
        ).exclude(id=membership.id)
        if not remaining.exists():
            raise Conflict("A Portfolio must always have at least one owner.")
    membership.role = role
    membership.save(update_fields=["role", "updated_at"])
    if role in FULL_ORGANIZATION_ROLES:
        membership.property_assignments.filter(ended_at__isnull=True).update(
            ended_at=timezone.now(), note="Ended because the role now has Portfolio-wide access."
        )
    record(
        action=AuditAction.PERMISSION_CHANGE,
        aggregate_type="organization",
        aggregate_id=organization.id,
        actor=actor,
        changes={"role": [previous, role]},
        metadata={"action": "role_changed", "membership_id": str(membership.id)},
    )
    emit(
        DomainEvent(
            "organization.member_role_changed.v1",
            "organization_membership",
            str(membership.id),
            {"organization_id": str(organization.id), "from": previous, "to": role},
        )
    )
    return membership


@transaction.atomic
def remove_membership(*, organization, membership, actor, reason: str = "Access revoked"):
    actor_membership = assert_can_manage_organization(organization, actor)
    if membership.organization_id != organization.id or membership.ended_at is not None:
        raise NotFound("We could not find that active Portfolio member.")
    _assert_actor_may_manage_target(
        organization=organization,
        actor_membership=actor_membership,
        target_membership=membership,
    )
    if membership.role == MembershipRole.OWNER:
        remaining = organization.memberships.filter(
            role=MembershipRole.OWNER, ended_at__isnull=True
        ).exclude(id=membership.id)
        if not remaining.exists():
            raise Conflict("A Portfolio must always have at least one owner.")
    now = timezone.now()
    membership.ended_at = now
    membership.ended_reason = reason.strip()[:200] or "Access revoked"
    membership.save(update_fields=["ended_at", "ended_reason", "updated_at"])
    membership.property_assignments.filter(ended_at__isnull=True).update(
        ended_at=now, note="Ended when Portfolio membership was revoked."
    )
    record(
        action=AuditAction.PERMISSION_CHANGE,
        aggregate_type="organization",
        aggregate_id=organization.id,
        actor=actor,
        metadata={
            "action": "member_removed",
            "membership_id": str(membership.id),
            "member_id": str(membership.user_id),
            "reason": membership.ended_reason,
        },
    )
    emit(
        DomainEvent(
            "organization.member_removed.v1",
            "organization_membership",
            str(membership.id),
            {"organization_id": str(organization.id), "user_id": str(membership.user_id)},
        )
    )
    return membership


@transaction.atomic
def unassign_property(*, organization, assignment, actor):
    assert_can_manage_organization(organization, actor)
    if assignment.membership.organization_id != organization.id or assignment.ended_at is not None:
        raise NotFound("We could not find that active Property assignment.")
    assignment.ended_at = timezone.now()
    assignment.note = "Unassigned by a Portfolio owner or administrator."
    assignment.save(update_fields=["ended_at", "note", "updated_at"])
    record(
        action=AuditAction.PERMISSION_CHANGE,
        aggregate_type="property",
        aggregate_id=assignment.property_id,
        actor=actor,
        metadata={
            "action": "property_unassigned",
            "membership_id": str(assignment.membership_id),
            "assignment_id": str(assignment.id),
        },
    )
    emit(
        DomainEvent(
            "organization.property_unassigned.v1",
            "property_assignment",
            str(assignment.id),
            {
                "organization_id": str(organization.id),
                "membership_id": str(assignment.membership_id),
                "property_id": str(assignment.property_id),
            },
        )
    )
    return assignment


def organization_contexts_for_user(user) -> list[dict]:
    """The Portfolios this person may work in, and what each one currently is.

    Each context carries its own `access`, so a client can put the Portfolio in
    the switcher, offer only the navigation the role allows, and explain a
    capability that is waiting on verification — rather than matching role names
    of its own and finding out from a refusal.
    """
    from apps.core.memo import memoized

    memberships = OrganizationMembership.objects.filter(
        user=user,
        ended_at__isnull=True,
        organization__is_active=True,
    ).select_related("organization", "user")
    # A pure read, and the same identity check is asked once per Portfolio.
    with memoized():
        return [
            {
                "id": f"organization:{membership.organization_id}",
                "type": "organization",
                "label": membership.organization.name,
                "subtitle": (
                    "Personal Portfolio"
                    if membership.organization.organization_type
                    == OrganizationType.INDIVIDUAL_OWNER
                    else "Property business"
                ),
                "organization_id": str(membership.organization_id),
                "organization_type": membership.organization.organization_type,
                "role": membership.role,
                "access": membership_access(membership),
                "mobile_route": "/(app)/(provider-tabs)",
                "web_route": "/properties",
            }
            for membership in memberships
        ]


@transaction.atomic
def ensure_personal_organization(*, owner, actor=None, activity=None) -> Organization:
    """This provider's Portfolio, for a path that needs it to exist right now.

    Provisioning happens when provider access is approved, so by the time
    anybody adds a Property the Portfolio is already there and this returns it.
    It stays because a Property flow must not depend on that having happened —
    accounts approved before Danpa HQ provisioned anything still exist, and this
    is where they get theirs.

    It no longer creates a *personal* Portfolio in particular. Matching only
    `individual_owner` meant an owner whose Portfolio is a company got a second
    one the first time they added a Property of their own, which is the exact
    accumulation this architecture exists to prevent.
    """
    organization = provision_provider_portfolio(user=owner, actor=actor)
    chosen_activity = (
        activity
        if activity in OrganizationActivityType.values
        else OrganizationActivityType.RESIDENTIAL
    )
    OrganizationActivity.objects.get_or_create(organization=organization, activity=chosen_activity)
    return organization


@transaction.atomic
def ensure_personal_organization_for_property(*, owner, prop, actor=None) -> Organization:
    """Compatibility bridge for a verified individual-owner property.

    It is safe to retry and intentionally does not infer representative or team
    memberships from legacy direct property relationships.
    """
    relationship = (
        OrganizationPropertyRelationship.objects.filter(
            property=prop,
            relationship_type=OrganizationPropertyRole.OWNER,
            ended_at__isnull=True,
        )
        .select_related("organization")
        .first()
    )
    if relationship:
        return relationship.organization

    organization = ensure_personal_organization(
        owner=owner,
        actor=actor,
        activity=prop.property_type,
    )
    OrganizationPropertyRelationship.objects.get_or_create(
        organization=organization,
        property=prop,
        relationship_type=OrganizationPropertyRole.OWNER,
        ended_at=None,
        defaults={"granted_by": actor or owner, "note": "Legacy individual owner bridge."},
    )
    return organization

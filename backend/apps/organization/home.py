"""The provider Home, read as one thing.

Home used to make six requests, and each of them read and serialized its whole
collection: every Property through the full Properties serializer, every
agreement with its acceptances, up to a hundred enquiries. Home then counted
them and drew three or four rows. This reads what Home draws: every count in
one statement, and full rows only for the handful it shows.

The scope rules are the ones the separate routes use (`properties_for_organization_member`
for Portfolio reads, `seller_enquiry_rows` for the seller inbox), so a person sees
exactly what they would have seen on those screens.
"""

from __future__ import annotations

from django.db.models import F, IntegerField, Q, Subquery
from django.utils import timezone

#: How many rows of each kind Home draws. The web renders exactly these.
PROPERTIES_SHOWN = 4
AGENDA_SHOWN = 7
ACCEPTED_LEASES_SHOWN = 5
ENQUIRIES_SHOWN = 3

#: A Property in one of these review states asks its provider to act.
NEEDS_ACTION = ("changes_required", "rejected", "suspended", "expired")


class _Count(Subquery):
    """`(SELECT count(*) FROM (<query>))`, so several counts share one statement."""

    template = "(SELECT count(*) FROM (%(subquery)s) _counted)"
    output_field = IntegerField()


def provider_home(*, organization, user, with_enquiries: bool) -> dict:
    """Home's three independent reads, side by side where enabled.

    The Portfolio summary, the Property glance and the work counts share
    nothing but the scope, so `side_by_side` overlaps their database waits.
    """
    from apps.core.parallel import side_by_side

    from .services import portfolio_summary, properties_for_organization_member

    scope = properties_for_organization_member(organization=organization, user=user)
    summary, properties, work = side_by_side(
        lambda: portfolio_summary(organization=organization, user=user, home_only=True),
        lambda: _property_glance(scope),
        lambda: _work(
            organization=organization, user=user, scope=scope, with_enquiries=with_enquiries
        ),
    )
    return {"summary": summary, "properties": properties, **work}


def _work(*, organization, user, scope, with_enquiries: bool) -> dict:
    """What is waiting on the provider: every count in one statement, then the few rows shown."""
    from apps.application.models import OPEN_STATUSES as OPEN_APPLICATIONS
    from apps.application.models import RentalApplication
    from apps.lease.models import Lease, LeaseStatus
    from apps.organization.models import Organization
    from apps.sale import services as sale_services
    from apps.viewing.models import OPEN_STATUSES as OPEN_VIEWINGS
    from apps.viewing.models import ViewingRequest

    in_scope = scope.values("pk")
    applications = RentalApplication.objects.filter(
        unit__property__in=in_scope, superseded_by__isnull=True, status__in=OPEN_APPLICATIONS
    )
    open_viewings = ViewingRequest.objects.filter(
        listing__unit__property__in=in_scope, status__in=OPEN_VIEWINGS
    )
    leases = Lease.objects.filter(unit__property__in=in_scope)
    counts = {
        "open_applications": _Count(applications.values("pk")),
        "open_viewings": _Count(open_viewings.values("pk")),
        "draft_leases": _Count(leases.filter(status=LeaseStatus.DRAFT).values("pk")),
    }
    if with_enquiries:
        enquiries = sale_services.seller_enquiry_rows(user)
        counts["enquiries"] = _Count(enquiries.values("pk"))
        counts["unread_enquiries"] = _Count(
            enquiries.filter(last_message_at__isnull=False)
            .filter(Q(seller_read_at__isnull=True) | Q(seller_read_at__lt=F("last_message_at")))
            .values("pk")
        )
    totals = Organization.objects.filter(pk=organization.pk).values(**counts).get()

    work = {
        "open_application_count": totals["open_applications"],
        "viewings": {
            "count": totals["open_viewings"],
            "upcoming": viewing_agenda(open_viewings),
        },
        "leases": {
            "draft_count": totals["draft_leases"],
            "recently_accepted": _recently_accepted(leases),
        },
    }
    if with_enquiries:
        from apps.sale.serializers import EnquirySerializer

        latest = sale_services.with_inbox_preview(enquiries)[:ENQUIRIES_SHOWN]
        work["enquiries"] = {
            "count": totals["enquiries"],
            "unread": totals["unread_enquiries"],
            "latest": EnquirySerializer(latest, many=True, context={"user": user}).data,
        }
    return work


def viewing_agenda(open_viewings) -> list:
    """The confirmed viewings still ahead, soonest first: at most what Home draws."""
    from apps.viewing.models import ViewingStatus
    from apps.viewing.serializers import ViewingAgendaSerializer

    upcoming = (
        open_viewings.filter(
            status=ViewingStatus.CONFIRMED, confirmed_slot__starts_at__gte=timezone.now()
        )
        .select_related("confirmed_slot", "tenant", "listing__unit__property")
        .only(
            "id", "status", "confirmed_slot__starts_at", "listing__headline",
            "listing__unit__label", "listing__unit__property__title",
            "tenant__preferred_name", "tenant__first_name", "tenant__last_name",
            "tenant__phone", "tenant__email",
        )
        .order_by("confirmed_slot__starts_at", "-created_at")
    )[:AGENDA_SHOWN]
    return ViewingAgendaSerializer(upcoming, many=True).data


def _recently_accepted(leases) -> list:
    rows = (
        leases.filter(tenant_accepted_at__isnull=False)
        .select_related("tenant", "unit")
        .only(
            "id", "tenant_accepted_at", "unit__label",
            "tenant__preferred_name", "tenant__first_name", "tenant__last_name",
            "tenant__phone", "tenant__email",
        )
        .order_by("-tenant_accepted_at")[:ACCEPTED_LEASES_SHOWN]
    )
    return [
        {
            "id": str(row.id),
            "tenant_accepted_at": row.tenant_accepted_at.isoformat().replace("+00:00", "Z"),
            "tenant_name": row.tenant.display_name if row.tenant_id else "",
            "unit_label": row.unit.label,
        }
        for row in rows
    ]


def _property_glance(scope) -> dict:
    """How many Properties need their provider, and the few Home shows.

    Review state is decided per Property from its verifications, so every
    Property in scope is read, with its reviews batched. Photographs and
    addresses are read only for the ones shown.
    """
    from django.db.models import Prefetch, prefetch_related_objects

    from apps.files.photos import inline_image_url, is_renderable_photo
    from apps.property.models import PropertyAmenity, PropertyMedia
    from apps.property.read_models import prepare_property_reviews, property_counts
    from apps.property.serializers import AddressShortSerializer
    from apps.property.verification import lifecycle
    from apps.trust.condition import cover_photographs

    rows = list(
        scope.select_related(
            "provider_application",
            "address__locality__district__region",
            "address__locality__region",
        )
        .defer("address__locality__district__boundary")
        # The review state reads which amenities the compound declares.
        .prefetch_related(
            Prefetch(
                "property_amenities",
                queryset=PropertyAmenity.objects.filter(removed_at__isnull=True).select_related(
                    "amenity"
                ),
                to_attr="_property_list_amenities",
            )
        )
        .annotate(**property_counts())
        .order_by("-_home_unit_count", "-_home_occupied_unit_count", "title", "pk")
    )
    prepare_property_reviews(rows)
    needs_action = sum(1 for row in rows if lifecycle(row)["review_state"] in NEEDS_ACTION)

    shown = rows[:PROPERTIES_SHOWN]
    prefetch_related_objects(
        shown,
        Prefetch(
            "media",
            queryset=PropertyMedia.objects.filter(kind__in=("exterior", "interior"))
            .select_related("file")
            .order_by("sort_order", "created_at"),
            to_attr="_home_media",
        ),
    )
    covers = cover_photographs([row.id for row in shown]) if shown else {}

    def cover(row):
        own = sorted(
            row._home_media,
            key=lambda media: (media.kind != "exterior", media.sort_order, media.created_at),
        )
        for media in own:
            if is_renderable_photo(media.file):
                return media.file
        return covers.get(str(row.id))

    return {
        "count": len(rows),
        "needs_action": needs_action,
        "shown": [
            {
                "id": str(row.id),
                "title": row.title,
                "unit_count": row._home_unit_count,
                "occupied_unit_count": row._home_occupied_unit_count,
                "vacant_unit_count": max(row._home_unit_count - row._home_occupied_unit_count, 0),
                "address": AddressShortSerializer(row.address).data if row.address_id else None,
                "cover_url": inline_image_url(cover(row)),
                "review_state": lifecycle(row)["review_state"],
            }
            for row in shown
        ],
    }

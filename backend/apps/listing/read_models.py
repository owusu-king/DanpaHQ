"""Read models for public rental discovery.

Public visibility is intentionally defined once. Search and recommendations
must never disagree about whether an advertised space is still available.
"""

from django.db.models import (
    BigIntegerField,
    Case,
    Count,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Value,
    When,
    prefetch_related_objects,
)
from django.db.models.functions import Abs

from apps.occupancy.models import Occupancy, OccupancyStatus

from .models import Listing, ListingMedia, ListingStatus, RentPeriod


def _media_relations():
    from apps.property.models import UnitMedia

    return (
        Prefetch("media", queryset=ListingMedia.objects.select_related("file")),
        Prefetch("unit__media", queryset=UnitMedia.objects.select_related("file")),
    )


def prepare_listing_detail(listing: Listing) -> None:
    """Load what the public detail asks for, once, instead of field by field.

    Media and amenities for the Unit and its Property, and every check on the
    Property, the Unit and the person who listed it, in one read. The checks
    are handed to the same prepared attributes the Property and Unit lists use,
    and primed into `apps.core.memo` for `trust_summary` and `current_for` —
    which only holds inside a declared read, so call this within `memoized()`.
    """
    from apps.property.models import PropertyAmenity, PropertyProviderApplication, UnitAmenity
    from apps.trust.models import SubjectType, Verification, VerificationKind, VerificationStatus
    from apps.trust.services import prime_subject_verifications

    unit = listing.unit
    prop = unit.property
    prefetch_related_objects([listing], *_media_relations())
    prefetch_related_objects(
        [unit],
        Prefetch(
            "unit_amenities",
            queryset=UnitAmenity.objects.filter(removed_at__isnull=True).select_related("amenity"),
        ),
    )
    prefetch_related_objects(
        [prop],
        Prefetch(
            "property_amenities",
            queryset=PropertyAmenity.objects.filter(removed_at__isnull=True).select_related(
                "amenity"
            ),
            to_attr="_property_list_amenities",
        ),
    )

    subjects = {
        SubjectType.PROPERTY: str(prop.pk),
        SubjectType.SPACE: str(unit.pk),
        SubjectType.USER: str(listing.created_by_id),
    }
    match = Q()
    for subject_type, subject_id in subjects.items():
        match |= Q(subject_type=subject_type, subject_id=subject_id)
    rows = list(
        Verification.objects.filter(match)
        .select_related("queue_entry")
        .prefetch_related("evidence")
        .order_by("-created_at")
    )
    by_subject = {subject_type: [] for subject_type in subjects}
    for row in rows:
        by_subject[row.subject_type].append(row)

    # The same shapes `prepare_property_reviews` and `prepare_unit_card_rows` give.
    prop._property_list_verifications = by_subject[SubjectType.PROPERTY]
    try:
        prop._property_list_provider_application = prop.provider_application
    except PropertyProviderApplication.DoesNotExist:
        prop._property_list_provider_application = None
    unit._condition_reviews = [
        row
        for row in by_subject[SubjectType.SPACE]
        if row.kind == VerificationKind.SPACE_CONDITION
        and row.status != VerificationStatus.SUPERSEDED
    ]
    for subject_type, subject_id in subjects.items():
        prime_subject_verifications(
            subject_type=subject_type, subject_ids=[subject_id], rows=by_subject[subject_type]
        )


def with_listing_cards(queryset: QuerySet[Listing]) -> QuerySet[Listing]:
    """Load card photos with their file metadata in the same relation reads."""
    return (
        queryset.select_related(
            "unit__property__address__locality__district",
            "unit__property__address__locality__region",
            "created_by",
        )
        .defer("unit__property__address__locality__district__boundary")
        .prefetch_related(
            *_media_relations(),
            "highlighted_amenities",
        )
    )


def public_listings() -> QuerySet[Listing]:
    """Listings a tenant may act on: published, available, unoccupied and fully active."""
    from apps.billing import enforcement as billing

    active_occupancy = Occupancy.objects.filter(
        unit_id=OuterRef("unit_id"),
        status=OccupancyStatus.ACTIVE,
        ended_at__isnull=True,
    )
    return (
        Listing.objects.filter(
            status=ListingStatus.ACTIVE, moderation_state="approved",
            publication_state="published", availability_state="available",
        )
        .filter(~Exists(active_occupancy))
        # A unit above its Portfolio's plan allowance takes no new tenants, so it
        # is offered to nobody. The listing itself is left exactly as it was, and
        # is back in discovery the moment the unit is deliberately reactivated.
        .filter(~billing.restricted_unit_exists("unit_id"))
    )


def related_listings(listing: Listing, *, limit: int = 4) -> QuerySet[Listing]:
    """Return a small, deterministic set of useful alternatives.

    Location leads, then affordability after yearly rents are normalized to a
    monthly amount. Physical similarity refines those choices rather than
    overpowering them: an identical flat far away is not more useful than an
    affordable option in the tenant's chosen neighbourhood.
    """

    monthly_rent = listing.rent_minor or 0
    if listing.rent_period == RentPeriod.YEARLY:
        monthly_rent //= 12

    normalized_rent = Case(
        When(
            rent_period=RentPeriod.YEARLY,
            then=ExpressionWrapper(F("rent_minor") / Value(12), output_field=BigIntegerField()),
        ),
        default=F("rent_minor"),
        output_field=BigIntegerField(),
    )

    locality_id = listing.locality_id_cache
    locality = listing.unit.property.address.locality
    district_id = locality.district_id if locality else None
    property_type = listing.unit.property.property_type
    space_type = listing.unit.space_type
    bedrooms = listing.unit.bedrooms
    furnished = listing.unit.is_furnished
    amenity_ids = list(
        listing.unit.unit_amenities.filter(removed_at__isnull=True).values_list(
            "amenity_id", flat=True
        )
    )
    property_amenity_ids = list(
        listing.unit.property.property_amenities.filter(removed_at__isnull=True).values_list(
            "amenity_id", flat=True
        )
    )

    # Relative bands keep "affordable" meaningful for both a GH₵600 room and
    # a GH₵8,000 apartment. A zero rent is defensive only; published listings
    # are required to carry a positive amount by the service layer.
    close_low, close_high = int(monthly_rent * 0.85), int(monthly_rent * 1.15)
    near_low, near_high = int(monthly_rent * 0.70), int(monthly_rent * 1.30)
    broad_low, broad_high = int(monthly_rent * 0.50), int(monthly_rent * 1.50)

    location_cases = []
    location_candidates = Q(pk__in=[])
    if locality_id:
        location_cases.append(When(locality_id_cache=locality_id, then=Value(1000)))
        location_candidates |= Q(locality_id_cache=locality_id)
    if district_id:
        location_cases.append(
            When(
                unit__property__address__locality__district_id=district_id,
                then=Value(500),
            )
        )
        location_candidates |= Q(unit__property__address__locality__district_id=district_id)
    location_score = Case(
        *location_cases,
        default=Value(0),
        output_field=IntegerField(),
    )
    affordability_score = Case(
        When(normalized_rent__range=(close_low, close_high), then=Value(400)),
        When(normalized_rent__range=(near_low, near_high), then=Value(250)),
        When(normalized_rent__range=(broad_low, broad_high), then=Value(100)),
        default=Value(0),
        output_field=IntegerField(),
    )
    physical_score = (
        Case(
            When(unit__property__property_type=property_type, then=Value(40)),
            default=Value(0),
            output_field=IntegerField(),
        )
        + Case(
            When(unit__space_type=space_type, then=Value(50)),
            default=Value(0),
            output_field=IntegerField(),
        )
        + Case(
            When(unit__bedrooms=bedrooms, then=Value(30)),
            default=Value(0),
            output_field=IntegerField(),
        )
        + Case(
            When(unit__is_furnished=furnished, then=Value(10)),
            default=Value(0),
            output_field=IntegerField(),
        )
    )

    candidates = (
        public_listings()
        .exclude(pk=listing.pk)
        .annotate(
            normalized_rent=normalized_rent,
        )
    )
    # Do not manufacture relevance from the whole catalogue. A candidate must
    # share geography or a core physical/affordability trait.
    candidates = candidates.filter(
        location_candidates
        | Q(normalized_rent__range=(broad_low, broad_high))
        | Q(unit__property__property_type=property_type)
        | Q(unit__space_type=space_type)
    )

    if amenity_ids:
        candidates = candidates.annotate(
            amenity_overlap=Count(
                "unit__unit_amenities__amenity_id",
                filter=Q(
                    unit__unit_amenities__removed_at__isnull=True,
                    unit__unit_amenities__amenity_id__in=amenity_ids,
                ),
                distinct=True,
            )
        )
    else:
        candidates = candidates.annotate(amenity_overlap=Value(0, output_field=IntegerField()))

    if property_amenity_ids:
        candidates = candidates.annotate(
            property_amenity_overlap=Count(
                "unit__property__property_amenities__amenity_id",
                filter=Q(
                    unit__property__property_amenities__removed_at__isnull=True,
                    unit__property__property_amenities__amenity_id__in=property_amenity_ids,
                ),
                distinct=True,
            )
        )
    else:
        candidates = candidates.annotate(
            property_amenity_overlap=Value(0, output_field=IntegerField())
        )

    return with_listing_cards(
        candidates.annotate(
            location_score=location_score,
            affordability_score=affordability_score,
            physical_score=physical_score,
            rent_distance=Abs(F("normalized_rent") - Value(monthly_rent)),
        )
        .annotate(
            relevance_score=ExpressionWrapper(
                F("location_score")
                + F("affordability_score")
                + F("physical_score")
                + F("amenity_overlap") * Value(5)
                + F("property_amenity_overlap") * Value(5),
                output_field=IntegerField(),
            )
        )
        .order_by("-relevance_score", "rent_distance", "-created_at")[:limit]
    )

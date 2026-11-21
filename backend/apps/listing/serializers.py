from uuid import UUID

from django.db.models import Q
from rest_framework import serializers

from apps.core.money import Money
from apps.files.models import FilePurpose
from apps.property.models import Amenity

from .models import Listing, ListingMedia, ListingStatus, RentPeriod, SavedListing


def _live_unit_amenities(unit):
    """A Unit's current amenities, from `prepare_listing_detail` when it ran."""
    prefetched = getattr(unit, "_prefetched_objects_cache", {}).get("unit_amenities")
    if prefetched is None:
        return unit.unit_amenities.filter(removed_at__isnull=True).select_related("amenity")
    return [row for row in prefetched if row.removed_at is None]


def _live_property_amenities(prop):
    """A Property's current amenities, from `prepare_listing_detail` when it ran."""
    prepared = getattr(prop, "_property_list_amenities", None)
    if prepared is None:
        return prop.property_amenities.filter(removed_at__isnull=True).select_related("amenity")
    return [row for row in prepared if row.removed_at is None]


class AmenitySerializer(serializers.ModelSerializer):
    class Meta:
        model = Amenity
        fields = ["id", "name", "category", "icon"]
        read_only_fields = fields


class ListingMediaSerializer(serializers.ModelSerializer):
    file_id = serializers.UUIDField(source="file.id", read_only=True)
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = ListingMedia
        fields = ["id", "file_id", "is_cover", "sort_order", "caption", "download_url"]
        read_only_fields = fields

    def get_download_url(self, obj) -> str | None:
        """Marketing photographs render for anyone; the rest stays audited.

        Both branches now produce something an `<img>` can load. The second one
        used to return the files endpoint, which answers JSON — so a listing
        that was not currently advertised showed a broken frame to the very
        provider editing it.
        """
        from apps.files.photos import inline_image_url, viewable_url

        if not obj.file.is_usable:
            return None
        if obj.listing.status == ListingStatus.ACTIVE:
            # The object itself stays private and the URL expires. Evidence
            # never enters this branch — enforced again when media is attached.
            return inline_image_url(obj.file)
        return viewable_url(obj.file, obj.file_id)


class ListingListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        from apps.core.memo import memoized
        from apps.property.models import PropertyRelationship
        from apps.trust.models import SubjectType, Verification
        from apps.trust.services import prime_subject_verifications

        rows = list(data)
        if not rows:
            return []
        people = {str(row.created_by_id) for row in rows}
        properties = {str(row.unit.property_id) for row in rows}
        relationships = {}
        for property_id, user_id, kind in PropertyRelationship.objects.filter(
            property_id__in=properties, user_id__in=people, ended_at__isnull=True,
            authority_verified_at__isnull=False,
        ).order_by("-authority_verified_at").values_list(
            "property_id", "user_id", "relationship_type",
        ):
            relationships.setdefault((property_id, user_id), kind)
        self.child.page_relationships = relationships

        verifications = list(Verification.objects.filter(
            Q(subject_type=SubjectType.USER, subject_id__in=people)
            | Q(subject_type=SubjectType.PROPERTY, subject_id__in=properties)
        ))
        with memoized():
            subjects = ((SubjectType.USER, people), (SubjectType.PROPERTY, properties))
            for subject_type, ids in subjects:
                prime_subject_verifications(
                    subject_type=subject_type, subject_ids=ids,
                    rows=(row for row in verifications if row.subject_type == subject_type),
                )
            return super().to_representation(rows)


class ListingSerializer(serializers.ModelSerializer):
    rent_formatted = serializers.SerializerMethodField()
    total_move_in_minor = serializers.IntegerField(read_only=True)
    media = ListingMediaSerializer(many=True, read_only=True)
    # The model field is highlighted_amenities; the wire name stays "amenities"
    # so the mobile and web clients do not have to change.
    amenities = AmenitySerializer(source="highlighted_amenities", many=True, read_only=True)

    # A search result has to say where the place is and how big it is, or the
    # tenant is choosing between identical grey cards. The search queryset
    # already selects this chain, so it costs nothing.
    locality_name = serializers.CharField(
        source="unit.property.address.locality_label", read_only=True, default=None
    )
    district_name = serializers.CharField(
        source="unit.property.address.district_label", read_only=True, default=None
    )
    landmark = serializers.CharField(
        source="unit.property.address.landmark", read_only=True, default=None
    )
    bedrooms = serializers.IntegerField(source="unit.bedrooms", read_only=True, default=None)
    bathrooms = serializers.IntegerField(source="unit.bathrooms", read_only=True, default=None)
    is_furnished = serializers.BooleanField(
        source="unit.is_furnished", read_only=True, default=None
    )
    property_type = serializers.CharField(
        source="unit.property.property_type", read_only=True, default=None
    )
    space_type = serializers.CharField(source="unit.space_type", read_only=True, default=None)
    map_latitude = serializers.DecimalField(
        source="unit.property.address.locality.latitude",
        max_digits=9,
        decimal_places=6,
        read_only=True,
        default=None,
    )
    map_longitude = serializers.DecimalField(
        source="unit.property.address.locality.longitude",
        max_digits=9,
        decimal_places=6,
        read_only=True,
        default=None,
    )
    advance_label = serializers.SerializerMethodField()
    trust_stamps = serializers.SerializerMethodField()
    provider_label = serializers.SerializerMethodField()
    cover_url = serializers.SerializerMethodField()
    card_media = serializers.SerializerMethodField()
    public_location = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        list_serializer_class = ListingListSerializer
        fields = [
            # unit is here so a console can group listings under the unit they
            # advertise without a second call per listing.
            "id",
            "unit",
            "status",
            "headline",
            "description",
            "rent_minor",
            "rent_currency",
            "rent_period",
            "rent_formatted",
            "advance_months",
            "advance_label",
            "caution_months",
            "agency_fee_months",
            "total_move_in_minor",
            "available_from",
            "minimum_lease_months",
            "amenities",
            "media",
            "cover_url",
            "card_media",
            "locality_name",
            "district_name",
            "landmark",
            "property_type",
            "space_type",
            "bedrooms",
            "bathrooms",
            "is_furnished",
            "map_latitude",
            "map_longitude",
            "public_location",
            "trust_stamps",
            "provider_label",
            "review_note",
            "reviewed_at",
            "locality_id_cache",
            "bedrooms_cache",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "unit",
            "status",
            "rent_formatted",
            "total_move_in_minor",
            "review_note",
            "reviewed_at",
            "locality_id_cache",
            "bedrooms_cache",
            "created_at",
            "updated_at",
        ]

    def get_rent_formatted(self, obj) -> str | None:
        if obj.rent_minor is None:
            return None
        return str(Money(obj.rent_minor, obj.rent_currency or "GHS"))

    def get_cover_url(self, obj) -> str | None:
        """The one photograph a card shows, from where photographs actually are.

        `media` is *campaign* media — a separate, optional set a provider may
        attach to an advertisement. Nothing in the normal flow creates any: the
        photographs are uploaded to the **Unit**, because that is what the
        condition check is decided on and what `SpacePhotos` manages. There are
        currently zero `ListingMedia` rows in the database and twelve
        `UnitMedia`, which is why every card read `media[0]`, found nothing and
        said "Photo pending".

        So the cover follows the same order the detail gallery does: the Unit's
        own primary photograph first, then the rest of the Unit's, then the
        campaign's.

        No trust snapshot per listing. An ACTIVE listing has already passed
        `can_publish`, which asserts `space_condition_ok(unit)`, and if that
        check later lapses `suspend_for_verification` takes the listing out of
        discovery — the same reasoning `application.services.submit_application`
        records. A provider reading their own draft is authorized by the
        endpoint itself.
        """
        items = self._card_media_items(obj)
        return items[0]["download_url"] if items else None

    def get_card_media(self, obj) -> list[dict]:
        """A small, ordered photo set for discovery-card swiping.

        Search already prefetches both sources for ``cover_url``. Returning up
        to five resolved photographs uses that same data and file policy; it
        avoids either client calling Listing Detail once per card.
        """
        return self._card_media_items(obj)

    def get_public_location(self, obj) -> dict | None:
        """The approximate public point, never the address. See `listing.location`."""
        from .location import public_location_payload

        return public_location_payload(obj)

    def _card_media_items(self, obj) -> list[dict]:
        cache = getattr(self, "_card_media_cache", None)
        if cache is None:
            self._card_media_cache: dict[str, list[dict]] = {}
            cache = self._card_media_cache
        key = str(obj.id)
        if key in cache:
            return cache[key]

        ordered = [
            *sorted(
                obj.unit.media.all(),
                key=lambda media: (not media.is_primary, media.sort_order, media.created_at),
            ),
            *sorted(
                obj.media.all(),
                key=lambda media: (not media.is_cover, media.sort_order, media.created_at),
            ),
        ]
        seen: set[str] = set()
        items: list[dict] = []
        for media in ordered:
            file_id = str(media.file_id)
            if file_id in seen:
                continue
            url = _listing_photo_url(media.file, public=obj.is_live)
            if url is not None:
                seen.add(file_id)
                items.append(
                    {
                        "file_id": file_id,
                        "caption": media.caption,
                        "download_url": url,
                    }
                )
            if len(items) == 5:
                break
        cache[key] = items
        return items

    def get_advance_label(self, obj) -> str:
        """ "24 months" is how it is stored; "2 years" is how it is understood.

        Two-year advance is the single biggest obstacle to a tenancy here, so
        the number gets said in the units people actually think in.
        """
        months = obj.advance_months or 0
        if months == 0:
            return "No advance"
        if months < 12:
            return f"{months} month{'s' if months > 1 else ''}"
        years = months / 12
        if months % 12 == 0:
            whole = months // 12
            return f"{whole} year{'s' if whole > 1 else ''}"
        return f"{months} months (about {years:.1f} years)"

    def _public_trust(self, obj) -> dict:
        cache = getattr(self, "_public_trust_cache", None)
        if cache is None:
            self._public_trust_cache: dict[str, dict] = {}
            cache = self._public_trust_cache
        key = str(obj.id)
        if key in cache:
            return cache[key]

        from apps.property.models import PropertyRelationship
        from apps.trust.models import SubjectType, VerificationKind
        from apps.trust.services import trust_summary

        relationships = getattr(self, "page_relationships", None)
        if relationships is None:
            relationship_type = (
                PropertyRelationship.objects.filter(
                    property_id=obj.unit.property_id,
                    user_id=obj.created_by_id,
                    ended_at__isnull=True,
                    authority_verified_at__isnull=False,
                ).order_by("-authority_verified_at").values_list("relationship_type", flat=True)
                .first()
            ) or ""
        else:
            relationship_type = relationships.get((obj.unit.property_id, obj.created_by_id), "")
        person = trust_summary(SubjectType.USER, obj.created_by_id)
        prop = trust_summary(SubjectType.PROPERTY, obj.unit.property_id)
        labels = {
            "owner": "Verified owner",
            "agent": "Authorized agent",
            "manager": "Verified property manager",
            "company_representative": "Verified company representative",
            "listing_manager": "Authorized listing manager",
        }
        cache[key] = {
            "phone": person[VerificationKind.PHONE],
            "identity": person[VerificationKind.IDENTITY],
            "property": prop[VerificationKind.PROPERTY_AUTHORITY],
            "relationship": relationship_type,
            "relationship_label": labels.get(relationship_type, "Property representative"),
        }
        return cache[key]

    def get_trust_stamps(self, obj) -> dict:
        return self._public_trust(obj)

    def get_provider_label(self, obj) -> str:
        return self._public_trust(obj)["relationship_label"]


class ListingDetailSerializer(ListingSerializer):
    """One listing, told in the order a tenant actually asks about it.

    Two questions, and they are different questions:

    * **"What exactly am I renting?"** — the space. Its photographs, what kind of
      space it is, what it has, what it costs, whether it has been checked.
    * **"Where is it?"** — the property. The building, its surroundings, what the
      compound has, who holds it and what has been confirmed about them.

    The public search shape is unchanged and stays on `ListingSerializer`: this
    is the detail only, because the blocks below cost a query each and a page of
    twenty results does not need any of them.

    What is deliberately *not* here: the street, the house number and the
    entrance note. Those are how somebody finds the door, and the product
    releases them when a viewing is confirmed rather than to anyone who opens a
    page. The locality, district and landmark are enough to judge a location,
    which is what this page is for.
    """

    provider_passports = serializers.SerializerMethodField()
    space = serializers.SerializerMethodField()
    property_context = serializers.SerializerMethodField()
    gallery = serializers.SerializerMethodField()

    class Meta(ListingSerializer.Meta):
        fields = [
            *ListingSerializer.Meta.fields,
            "gallery",
            "space",
            "property_context",
            "provider_passports",
        ]

    def get_provider_passports(self, obj):
        from apps.passport.provider import public_for_property

        return public_for_property(obj.unit.property)

    def get_gallery(self, obj) -> list[dict]:
        """One ordered public gallery without copying any stored file.

        The Unit is the subject, so its primary photograph is always first.
        Campaign photographs follow, then the approved Property-condition
        evidence that explains the wider building and compound. A file reused
        in more than one role appears once.
        """
        from apps.trust.condition import ConditionState, snapshot

        public = obj.is_live
        seen: set[str] = set()
        gallery: list[dict] = []

        if snapshot(obj.unit)["state"] == ConditionState.VERIFIED:
            unit_photos = sorted(
                obj.unit.media.all(),
                key=lambda photo: (
                    not photo.is_primary, photo.sort_order, photo.created_at, photo.id
                ),
            )
            for media in unit_photos:
                file_id = str(media.file_id)
                url = _listing_photo_url(media.file, public=public)
                if file_id in seen or url is None:
                    continue
                seen.add(file_id)
                gallery.append(
                    {
                        "id": str(media.id),
                        "file_id": file_id,
                        "source": "unit",
                        "source_label": "This unit",
                        "kind": "unit",
                        "caption": media.caption,
                        "is_primary": media.is_primary,
                        "download_url": url,
                    }
                )

        for media in sorted(
            obj.media.all(),
            key=lambda photo: (not photo.is_cover, photo.sort_order, photo.created_at, photo.id),
        ):
            file_id = str(media.file_id)
            url = _listing_photo_url(media.file, public=public)
            if file_id in seen or url is None:
                continue
            seen.add(file_id)
            gallery.append(
                {
                    "id": str(media.id),
                    "file_id": file_id,
                    "source": "listing",
                    "source_label": "This unit",
                    "kind": "listing",
                    "caption": media.caption,
                    "is_primary": not gallery and media.is_cover,
                    "download_url": url,
                }
            )

        for photo in self._verified_property_photos(obj):
            if photo["file_id"] in seen:
                continue
            seen.add(photo["file_id"])
            gallery.append(photo)

        return gallery

    def _verified_property_photos(self, obj) -> list[dict]:
        cache = getattr(self, "_verified_property_photo_cache", None)
        if cache is None:
            self._verified_property_photo_cache: dict[str, list[dict]] = {}
            cache = self._verified_property_photo_cache
        key = str(obj.id)
        if key not in cache:
            cache[key] = _verified_property_photo_items(obj)
        return cache[key]

    def get_space(self, obj) -> dict:
        from apps.property.serializers import UnitAmenitySerializer, UnitMediaSerializer
        from apps.trust.condition import snapshot

        unit = obj.unit
        check = snapshot(unit)
        from apps.files.videos import video_payload
        return {
            "video": video_payload(unit, public=True),
            "id": str(unit.id),
            "label": unit.label,
            "space_type": unit.space_type,
            "space_type_label": unit.get_space_type_display(),
            "description": unit.description,
            "bedrooms": unit.bedrooms,
            "bathrooms": unit.bathrooms,
            "floor_level": unit.floor_level,
            "floor_area_sqm": str(unit.floor_area_sqm) if unit.floor_area_sqm else None,
            "wing": unit.wing,
            "is_furnished": unit.is_furnished,
            "has_private_bathroom": unit.has_private_bathroom,
            "has_private_toilet": unit.has_private_toilet,
            "has_private_kitchen": unit.has_private_kitchen,
            "has_air_conditioning": unit.has_air_conditioning,
            "amenities": UnitAmenitySerializer(_live_unit_amenities(unit), many=True).data,
            "photos": UnitMediaSerializer(
                unit.media.all(),
                many=True,
                # Presigned and short-lived. The listing is public, so its
                # space's photographs are readable without an account — the same
                # rule listing media already applies, and nothing else about the
                # file becomes readable with it.
                context={"public": obj.is_live},
            ).data,
            "verification": {
                "state": check["state"],
                "state_label": check["state_label"],
                "checked": check["state"] == "verified",
            },
        }

    def get_property_context(self, obj) -> dict:
        """Where the space sits, and what is known about the place around it."""
        from apps.property.serializers import PropertyAmenitySerializer
        from apps.trust.condition import state_of
        from apps.trust.models import SubjectType, VerificationKind
        from apps.trust.services import trust_summary

        prop = obj.unit.property
        address = prop.address
        from apps.files.videos import video_payload
        return {
            "video": video_payload(prop, public=True),
            "id": str(prop.id),
            "title": prop.title,
            "property_type": prop.property_type,
            "property_type_label": prop.get_property_type_display(),
            "locality_name": address.locality_label or None,
            "district_name": address.district_label or None,
            "region_name": address.region_label or None,
            "landmark": address.landmark,
            # Kept for installed-client compatibility. New clients render the
            # combined top-level gallery, but this array now draws from the
            # approved Property-condition evidence rather than arbitrary media.
            "photos": [
                {
                    "id": photo["id"],
                    "file_id": photo["file_id"],
                    "kind": photo["kind"],
                    "caption": photo["caption"],
                    "download_url": photo["download_url"],
                }
                for photo in self._verified_property_photos(obj)
            ],
            "amenities": PropertyAmenitySerializer(_live_property_amenities(prop), many=True).data,
            # The Ghana-specific facts that decide what living here costs and
            # feels like. They are columns on the property rather than amenity
            # rows because each is a single choice from a fixed set, not a
            # presence or absence — see `apps.property.models`.
            "features": {
                "water_source": prop.water_source,
                "water_source_label": prop.get_water_source_display(),
                "power_meter_type": prop.power_meter_type,
                "power_meter_label": prop.get_power_meter_type_display(),
                "compound_type": prop.compound_type,
                "compound_label": prop.get_compound_type_display(),
            },
            "condition_state": state_of(prop),
            "authority": trust_summary(SubjectType.PROPERTY, prop.id)[
                VerificationKind.PROPERTY_AUTHORITY
            ],
            "provider_label": self.get_provider_label(obj),
        }


def _is_public_photo(file) -> bool:
    return bool(
        file.is_usable and not file.is_sensitive and file.purpose == FilePurpose.PROPERTY_PHOTO
    )


def participant_cover_url(*, unit, listing=None) -> str | None:
    """The photograph of this place, for someone already party to it.

    The listing cover comes first where there is a listing, because it is the
    image the tenant clicked in Explore and so the one they will recognize; the
    Unit's own primary photograph stands in when a campaign carried none, and
    is the whole answer for a tenancy, which may never have been advertised at
    all.

    Presigned regardless of whether any listing is still being advertised. Every
    caller is a participant-scoped read — an application, a viewing or a tenancy
    belonging to the reader — and taking a listing out of discovery does not
    unshow somebody a photograph they were shown while deciding. The file gate
    is unchanged: evidence and anything sensitive never reach here.

    Shared by the application, viewing and tenancy read models so "which
    photograph" is answered in one place rather than copied per domain.
    """
    candidates = [
        *(
            sorted(
                listing.media.all(),
                key=lambda media: (not media.is_cover, media.sort_order, media.created_at),
            )
            if listing is not None
            else []
        ),
        *sorted(
            unit.media.all(),
            key=lambda media: (not media.is_primary, media.sort_order, media.created_at),
        ),
    ]
    for media in candidates:
        if _is_public_photo(media.file):
            return _public_photo_url(media.file)
    return None


def _listing_photo_url(file, *, public: bool) -> str | None:
    """Public or not, this has to be something a browser can paint.

    The `not public` branch returned the files endpoint, which answers JSON, so
    the gallery of a withdrawn or paused listing was a column of broken frames
    for the provider who owned it.
    """
    if not _is_public_photo(file):
        return None
    return _public_photo_url(file)


def _public_photo_url(file) -> str | None:
    """A short-lived read URL for a photograph on a live listing.

    Presigned rather than public: the object stays private, and the link stops
    working. Evidence never reaches here — property media of kind `document` is
    excluded above, and every photograph attached to a space is checked for
    purpose and sensitivity when it is attached.
    """
    from apps.files.photos import inline_image_url

    return inline_image_url(file)


def _verified_property_photo_items(listing) -> list[dict]:
    """Photographs that support the Property's current successful review."""
    return verified_property_photos(listing.unit.property, public=listing.is_live)


def verified_property_photos(
    prop,
    *,
    public: bool,
    allowed: set | None = None,
    priority: dict | None = None,
    source_label: str = "The wider property",
    limit: int | None = None,
) -> list[dict]:
    """Photographs that support a Property's current successful review.

    `PropertyMedia` is editable presentation data and is therefore not proof
    that a reviewer saw a file. The immutable evidence rows are the authority
    for that claim. Only visual evidence on the current approved condition
    review can cross this public boundary.

    A listing shows the building around a Unit; a property for sale is the
    thing being bought, so `apps.sale` passes its own wider `allowed` set —
    the interior, the kitchen, the plot boundary — and its own label.
    """
    from apps.property.verification import PropertyReviewState, lifecycle
    from apps.trust.condition import settled_review
    from apps.trust.models import EvidenceType, VerificationKind, VerificationStatus

    if lifecycle(prop)["review_state"] != PropertyReviewState.VERIFIED:
        return []

    review = settled_review(prop)
    if (
        review is None
        or review.kind != VerificationKind.PROPERTY_CONDITION
        or review.status != VerificationStatus.APPROVED
        or not review.is_current
    ):
        return []

    if allowed is None:
        allowed = {
            EvidenceType.PROPERTY_FRONT,
            EvidenceType.PROPERTY_SIDE,
            EvidenceType.PROPERTY_SURROUNDINGS,
            EvidenceType.EXTERIOR,
            EvidenceType.COMPOUND,
            EvidenceType.INTERIOR_OVERVIEW,
            EvidenceType.WATER_SOURCE_VIEW,
        }
    if priority is None:
        priority = {
            EvidenceType.PROPERTY_FRONT: 0,
            EvidenceType.EXTERIOR: 0,
            EvidenceType.PROPERTY_SIDE: 1,
            EvidenceType.COMPOUND: 2,
            EvidenceType.PROPERTY_SURROUNDINGS: 3,
            EvidenceType.INTERIOR_OVERVIEW: 4,
            EvidenceType.WATER_SOURCE_VIEW: 5,
        }
    prepared = getattr(review, "_prefetched_objects_cache", {}).get("evidence")
    if prepared is not None and all(
        row.file_id is None or "file" in row._state.fields_cache for row in prepared
    ):
        evidence = [
            row for row in prepared if row.file_id and row.evidence_type in allowed
        ]
    else:
        evidence = list(
            review.evidence.select_related("file")
            .filter(file__isnull=False, evidence_type__in=allowed)
            .order_by("collected_at", "id")
        )
    evidence.sort(
        key=lambda row: (
            priority.get(row.evidence_type, 99),
            row.collected_at,
            str(row.id),
        )
    )

    photos: list[dict] = []
    seen: set[str] = set()
    for row in evidence:
        file_id = str(row.file_id)
        url = _listing_photo_url(row.file, public=public)
        if file_id in seen or url is None:
            continue
        seen.add(file_id)
        photos.append(
            {
                "id": str(row.id),
                "file_id": file_id,
                "source": "property",
                "source_label": source_label,
                "kind": row.evidence_type,
                "caption": row.get_evidence_type_display(),
                "is_primary": False,
                "download_url": url,
            }
        )
        if limit is not None and len(photos) >= limit:
            break
    return photos


class CreateListingSerializer(serializers.Serializer):
    unit_id = serializers.UUIDField()
    rent_minor = serializers.IntegerField(min_value=1)
    rent_currency = serializers.CharField(max_length=3, default="GHS")
    rent_period = serializers.ChoiceField(choices=RentPeriod.choices, default=RentPeriod.MONTHLY)
    advance_months = serializers.IntegerField(min_value=0, max_value=36, default=1)
    caution_months = serializers.IntegerField(min_value=0, max_value=12, default=0)
    agency_fee_months = serializers.IntegerField(min_value=0, max_value=6, default=0)
    headline = serializers.CharField(max_length=160, required=False, allow_blank=True)
    description = serializers.CharField(max_length=3000, required=False, allow_blank=True)
    available_from = serializers.DateField(required=False, allow_null=True)
    minimum_lease_months = serializers.IntegerField(min_value=1, max_value=60, default=6)


class UpdateListingSerializer(serializers.Serializer):
    rent_minor = serializers.IntegerField(min_value=1, required=False)
    rent_currency = serializers.CharField(max_length=3, required=False)
    rent_period = serializers.ChoiceField(choices=RentPeriod.choices, required=False)
    advance_months = serializers.IntegerField(min_value=0, max_value=36, required=False)
    caution_months = serializers.IntegerField(min_value=0, max_value=12, required=False)
    agency_fee_months = serializers.IntegerField(min_value=0, max_value=6, required=False)
    headline = serializers.CharField(max_length=160, required=False)
    description = serializers.CharField(max_length=3000, required=False)
    available_from = serializers.DateField(required=False, allow_null=True)
    minimum_lease_months = serializers.IntegerField(min_value=1, max_value=60, required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Change at least one listing detail.")
        return attrs


class SavedListingSerializer(serializers.ModelSerializer):
    listing = ListingSerializer(read_only=True)

    class Meta:
        model = SavedListing
        fields = ["id", "listing", "note", "created_at"]
        read_only_fields = ["id", "listing", "created_at"]


class SaveListingSerializer(serializers.Serializer):
    listing_id = serializers.UUIDField()
    note = serializers.CharField(max_length=200, required=False, allow_blank=True)


class ListingSearchSerializer(serializers.Serializer):
    """Public search parameters."""

    q = serializers.CharField(required=False, allow_blank=True, max_length=120)
    locality_id = serializers.UUIDField(required=False)
    property_type = serializers.CharField(required=False, max_length=20)
    #: What is being let, which is not what the building is. P1 made this
    #: expressible — a room, a bed space, a whole property — and without it
    #: here a student cannot search for the thing they actually want.
    space_type = serializers.CharField(required=False, max_length=20)
    amenity_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=20
    )
    bedrooms_min = serializers.IntegerField(required=False, min_value=0)
    bedrooms_max = serializers.IntegerField(required=False, min_value=0)
    rent_min = serializers.IntegerField(required=False, min_value=0)
    rent_max = serializers.IntegerField(required=False, min_value=0)
    advance_max = serializers.IntegerField(required=False, min_value=0)
    furnished = serializers.BooleanField(required=False, allow_null=True)
    #: Newest first is a reasonable default and a poor only option: the question
    #: after "where" is usually "what does it cost".
    sort = serializers.ChoiceField(
        choices=["newest", "rent_asc", "rent_desc"], required=False, default="newest"
    )
    #: The search box, sent whole: what "Search this area" searched, or the
    #: bounds of the place the tenant chose.
    west = serializers.FloatField(required=False, min_value=-180, max_value=180)
    south = serializers.FloatField(required=False, min_value=-90, max_value=90)
    east = serializers.FloatField(required=False, min_value=-180, max_value=180)
    north = serializers.FloatField(required=False, min_value=-90, max_value=90)
    #: Specific listings, for a map preview — still only what public search allows.
    ids = serializers.CharField(required=False, max_length=40 * 37)

    def validate_ids(self, value: str) -> list[UUID]:
        parts = [part.strip() for part in value.split(",") if part.strip()]
        if len(parts) > 40:
            raise serializers.ValidationError("Ask for at most 40 listings at a time.")
        try:
            return [UUID(part) for part in parts]
        except ValueError as exc:
            raise serializers.ValidationError("Listing ids must be UUIDs.") from exc

    def validate(self, attrs):
        return _whole_bounds(attrs)


def _whole_bounds(attrs: dict, prefix: str = "") -> dict:
    """A box arrives with all four edges, the right way round, or not at all."""
    edges = [f"{prefix}{edge}" for edge in ("west", "south", "east", "north")]
    present = [edge for edge in edges if edge in attrs]
    if present and len(present) != 4:
        raise serializers.ValidationError(
            {f"{prefix}bounds": "Send west, south, east and north together."}
        )
    if present and (attrs[edges[0]] >= attrs[edges[2]] or attrs[edges[1]] >= attrs[edges[3]]):
        raise serializers.ValidationError(
            {f"{prefix}bounds": "West must be less than east, and south less than north."}
        )
    return attrs


class ListingMapSerializer(ListingSearchSerializer):
    """The same search as `ListingSearchSerializer`, drawn for a map at a zoom level."""

    zoom = serializers.IntegerField(required=False, min_value=0, max_value=22, default=12)
    #: The part of the map on screen. Markers are drawn for it; the count is not.
    view_west = serializers.FloatField(required=False, min_value=-180, max_value=180)
    view_south = serializers.FloatField(required=False, min_value=-90, max_value=90)
    view_east = serializers.FloatField(required=False, min_value=-180, max_value=180)
    view_north = serializers.FloatField(required=False, min_value=-90, max_value=90)
    #: False when only the window moved: the count and extent belong to the
    #: search, so a pan need not pay for them again. Nullable, because a
    #: missing boolean in a query string would otherwise read as False.
    summary = serializers.BooleanField(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        return _whole_bounds(super().validate(attrs), prefix="view_")

import logging
from django.db import transaction
from django.db.models import Count, Max, OuterRef, Q, F, Subquery
from django.db.models.functions import Coalesce
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.response import Response
from rest_framework.decorators import action

from weeklypulls.apps.pulls.models import Pull
from weeklypulls.apps.comicvine.models import ComicVineIssue, ComicVineVolume
from rest_framework import routers, serializers, viewsets, status
from rest_framework.permissions import IsAuthenticated
from datetime import datetime, timedelta
from weeklypulls.apps.comicvine.services import ComicVineService

from weeklypulls.apps.base.filters import IsOwnerFilterBackend
from weeklypulls.apps.pull_lists.models import PullList
from weeklypulls.apps.pulls.permissions import IsPullListOwner
from weeklypulls.settings.pagination import StandardResultsPagination

import django_filters


class IssueFilter(django_filters.FilterSet):
    since = django_filters.DateFilter(field_name="date", lookup_expr="gte")
    series_id = django_filters.NumberFilter(field_name="volume__cv_id")
    search = django_filters.CharFilter(method="filter_search")

    def filter_search(self, queryset, name, value):
        if not value:
            return queryset
        # Search by volume (series) name; case-insensitive partial match
        return queryset.filter(volume__name__icontains=value)

    class Meta:
        model = ComicVineIssue
        fields = ["since", "series_id", "search"]


logger = logging.getLogger(__name__)


class PullSerializer(serializers.HyperlinkedModelSerializer):
    pull_list_id = serializers.PrimaryKeyRelatedField(
        source="pull_list", queryset=PullList.objects.all()
    )
    series_title = serializers.SerializerMethodField()
    series_start_year = serializers.SerializerMethodField()
    series_publisher = serializers.SerializerMethodField()

    def validate_pull_list_id(self, pull_list):
        request = self.context.get("request")
        if request and pull_list.owner_id != request.user.id:
            raise serializers.ValidationError("Not your pull list.")
        return pull_list

    def _volume_field(self, obj, field):
        # PullViewSet.get_queryset annotates these; fall back to a lookup for
        # instances that didn't come from it (e.g. just created).
        if hasattr(obj, field):
            return getattr(obj, field)
        model_field = {
            "series_title": "name",
            "series_start_year": "start_year",
            "series_publisher": "publisher__name",
        }[field]
        return (
            ComicVineVolume.objects.filter(cv_id=obj.series_id)
            .values_list(model_field, flat=True)
            .first()
        )

    def get_series_title(self, obj):
        return self._volume_field(obj, "series_title")

    def get_series_start_year(self, obj):
        return self._volume_field(obj, "series_start_year")

    def get_series_publisher(self, obj):
        return self._volume_field(obj, "series_publisher")

    class Meta:
        model = Pull
        fields = (
            "id",
            "series_id",
            "read",
            "pull_list_id",
            "series_title",
            "series_start_year",
            "series_publisher",
            "created_at",
        )
        read_only_fields = ("created_at",)


class PublisherSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()


class IssueVolumeSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(required=False, allow_null=True)
    start_year = serializers.IntegerField(required=False, allow_null=True)
    publisher = PublisherSerializer(required=False, allow_null=True)


class PullContextSerializer(serializers.Serializer):
    id = serializers.CharField()
    pulled = serializers.BooleanField()
    read = serializers.BooleanField()
    pull_list_id = serializers.CharField(required=False, allow_null=True)


class IIssueSerializer(serializers.Serializer):
    id = serializers.CharField()
    number = serializers.CharField(required=False, allow_null=True)
    name = serializers.CharField(required=False, allow_null=True)
    title = serializers.CharField()
    date = serializers.DateField(required=False, allow_null=True)
    images = serializers.ListField(child=serializers.CharField())
    site_url = serializers.CharField(required=False, allow_null=True)
    description = serializers.CharField(required=False, allow_null=True)
    volume = IssueVolumeSerializer()
    pull = PullContextSerializer(required=False, allow_null=True)


class PrimingSerializer(serializers.Serializer):
    complete = serializers.BooleanField()
    next_date = serializers.DateField(required=False, allow_null=True)
    next_page = serializers.IntegerField(required=False, allow_null=True)


class WeekSerializer(serializers.Serializer):
    week_of = serializers.DateField()
    comics = IIssueSerializer(many=True)
    priming = PrimingSerializer(required=False)


"""Common helpers for issue querying / serialization"""

# Image resolution preference order (first non-null wins)
IMAGE_FIELD_CANDIDATES = (
    "image_medium_url",
    "image_super_url",
    "image_original_url",
    "image_screen_url",
    "image_small_url",
    "image_thumbnail_url",
    "image_tiny_url",
    "image_icon_url",
)

# Minimal fields required for unread issues endpoint (with volume context)
ISSUE_BASE_ONLY_FIELDS = (
    "cv_id",
    "name",
    "number",
    "date",
    "description",
    *IMAGE_FIELD_CANDIDATES,
    "volume__cv_id",
    "volume__name",
    "volume__start_year",
    # publisher fields when available
    "volume__publisher__cv_id",
    "volume__publisher__name",
)


def with_issue_image_annotation(qs):
    """Annotate a queryset with a unified image_url using first non-null candidate."""
    return qs.annotate(image_url=Coalesce(*[F(f) for f in IMAGE_FIELD_CANDIDATES]))


ALLOWED_UNREAD_ORDERINGS = {
    # Canonical date only; 'date' = ascending, '-date' = descending
    "date": ("date",),
    "-date": ("-date",),
}


def _images_from_issue(issue):
    """Return a single best image URL using the annotation or first non-null fallback."""
    # Prefer the annotated unified image if present
    image = issue.image_url
    if image:
        return [image]
    # Fallback to the first non-null candidate
    for field in IMAGE_FIELD_CANDIDATES:
        val = getattr(issue, field, None)
        if val:
            return [val]
    return []


def issue_to_iissue(issue, pull=None):
    """Map ComicVineIssue (+ optional Pull) to IIssue-shaped dict."""
    vol = issue.volume
    vol_name = vol.name if vol else ""
    number = issue.number
    title = (
        f"{vol_name} #{number}".strip() if vol_name or number else (issue.name or "")
    )

    volume_payload = {
        "id": str(vol.cv_id) if vol else "",
        "name": vol.name if vol else None,
        "start_year": vol.start_year if vol else None,
    }
    publisher = vol.publisher if vol else None
    if publisher:
        volume_payload["publisher"] = {
            "id": str(publisher.cv_id),
            "name": publisher.name,
        }

    pull_payload = None
    if pull is not None:
        read_set = set(pull.read or [])
        pull_payload = {
            "id": str(pull.id),
            "pulled": True,
            "read": int(issue.cv_id) in read_set,
            "pull_list_id": str(pull.pull_list_id) if pull.pull_list_id else None,
        }

    return {
        "id": str(issue.cv_id),
        "number": issue.number,
        "name": issue.name,
        "title": title,
        "date": issue.date,
        "images": _images_from_issue(issue),
        "site_url": issue.site_url,
        "description": issue.description,
        "volume": volume_payload,
        "pull": pull_payload,
    }


class PullViewSet(viewsets.ModelViewSet):
    queryset = Pull.objects.all()
    serializer_class = PullSerializer

    owner_lookup_field = "pull_list__owner"

    permission_classes = (IsAuthenticated, IsPullListOwner)
    filter_backends = (IsOwnerFilterBackend, SearchFilter, OrderingFilter)
    pagination_class = StandardResultsPagination
    search_fields = ("series_title", "pull_list__title")
    ordering_fields = (
        "series_title",
        "series_start_year",
        "series_publisher",
        "pull_list__title",
        "created_at",
    )
    ordering = ("series_title",)

    def get_queryset(self):
        # Annotate series_title/series_start_year/series_publisher (joined by cv_id, not a real FK) so
        # OrderingFilter/SearchFilter can sort/search on them at the DB level.
        volumes = ComicVineVolume.objects.filter(cv_id=OuterRef("series_id"))
        return (
            super()
            .get_queryset()
            .select_related("pull_list")
            .annotate(
                series_title=Subquery(volumes.values("name")[:1]),
                series_start_year=Subquery(volumes.values("start_year")[:1]),
                series_publisher=Subquery(volumes.values("publisher__name")[:1]),
            )
        )

    def create(self, request, *args, **kwargs):
        """overridden to allow for bulk-creation."""
        is_multiple = isinstance(request.data, list)
        serializer = self.get_serializer(data=request.data, many=is_multiple)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )

    def perform_create(self, serializer):
        """Ensure owner is set for new Pulls and support bulk create."""
        # When many=True, DRF's ListSerializer doesn't forward **kwargs to child.create,
        # so we need to handle creation manually to set owner.
        validated = serializer.validated_data
        if isinstance(validated, list):
            objs = []
            for attrs in validated:
                # attrs is a dict with keys like 'pull_list', 'series_id', 'read'
                obj = Pull.objects.create(owner=self.request.user, **attrs)
                objs.append(obj)
            serializer.instance = objs
        else:
            pull = serializer.save(owner=self.request.user)
            self._load_new_series_issues(pull.series_id)

    # A new pull's issues are loaded right away so its page isn't empty
    # until the nightly backfill. Only series that fit in one request (100
    # issues, ~10s), which keeps the single web worker well inside its
    # timeout; longer series are left to the nightly job, since backfill
    # fetches a whole series once it starts on it.
    NEW_PULL_MAX_ISSUES = 100

    def _load_new_series_issues(self, series_id):
        volume = (
            ComicVineVolume.objects.filter(cv_id=series_id)
            .annotate(stored=Count("issues"))
            .first()
        )
        if (
            volume is None
            or volume.stored >= volume.count_of_issues
            or volume.count_of_issues > self.NEW_PULL_MAX_ISSUES
        ):
            return
        try:
            ComicVineService().backfill_issues([volume], max_requests=1)
        except Exception:
            # The pull is saved either way; the nightly job will retry.
            logger.exception("Loading issues for new pull of %s failed", series_id)

    def _set_read(self, request, read: bool):
        """Add or remove one issue id in this pull's read list.

        Row-locked so two quick clicks on different issues of the same pull
        can't overwrite each other.
        """
        pull = self.get_object()
        try:
            issue_id = int(request.data.get("issue_id"))
        except (TypeError, ValueError):
            return Response(
                {"detail": "issue_id required"}, status=status.HTTP_400_BAD_REQUEST
            )
        with transaction.atomic():
            locked = Pull.objects.select_for_update().get(pk=pull.pk)
            current = set(locked.read or [])
            changed = (issue_id not in current) if read else (issue_id in current)
            if changed:
                if read:
                    current.add(issue_id)
                else:
                    current.discard(issue_id)
                locked.read = sorted(current)
                locked.save(update_fields=["read", "modified_at"])
        pull.read = locked.read
        serializer = self.get_serializer(pull)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"])
    def mark_read(self, request, pk=None):
        """Mark a single issue id as read for this pull."""
        return self._set_read(request, read=True)

    @action(detail=True, methods=["post"])
    def mark_unread(self, request, pk=None):
        """Mark a single issue id as unread for this pull."""
        return self._set_read(request, read=False)

    @action(detail=False, methods=["get"])
    def unread_issues(self, request):
        """
            Return all unread issues for the authenticated user's pull lists.

            This endpoint finds all ComicVine issues that:
            1. Belong to series in the user's pull lists
            2. Are not in the 'read' array of the corresponding Pull
        3. Are ordered by date (newest first)
        """
        # Get user's pull lists with prefetch for efficiency
        user_pulls = (
            Pull.objects.filter(pull_list__owner=request.user)
            .select_related("pull_list")
            .only("id", "series_id", "read", "pull_list_id", "pull_list__owner")
        )

        if not user_pulls.exists():
            # Return empty paginated envelope for consistency with DRF pagination responses
            return Response(
                {"count": 0, "next": None, "previous": None, "results": []},
                status=status.HTTP_200_OK,
            )

        # Build query for unread issues more efficiently
        unread_conditions = Q()

        # Map each series to the user's pull that has the FEWEST read issues so links go to
        # the pull that actually has unread items when duplicates exist across pull lists.
        series_to_pull = {}

        for pull in user_pulls:
            # Prefer the pull with the fewest reads for this series
            rc = len(pull.read or [])
            prev = series_to_pull.get(pull.series_id)
            if prev is None or rc < prev[0]:
                series_to_pull[pull.series_id] = (rc, pull.id)
            # For each pull, find issues in that series that aren't read
            series_condition = Q(volume__cv_id=pull.series_id)

            # Exclude issues that are in the read array
            if pull.read:
                series_condition &= ~Q(cv_id__in=pull.read)

            unread_conditions |= series_condition

        # Determine ordering preference (default: newest date first)
        ordering_param = request.query_params.get("ordering")
        order_tuple = ALLOWED_UNREAD_ORDERINGS.get(ordering_param or "date", ("-date",))

        base_qs = ComicVineIssue.objects.filter(unread_conditions).select_related(
            "volume",
            "volume__publisher",
        )
        unread_issues = with_issue_image_annotation(base_qs).only(
            *ISSUE_BASE_ONLY_FIELDS, "site_url"
        )
        # Apply django-filter (since/series_id) and ordering
        filterset = IssueFilter(request.GET, queryset=unread_issues)
        qs = filterset.qs.order_by(*order_tuple)
        # Paginate using DRF paginator (envelope: count/next/previous/results)
        paginator = StandardResultsPagination()
        page = paginator.paginate_queryset(qs, request)

        # Build IIssue-shaped results with minimal pull context (unread => read: False)
        pulls_by_id = {p.id: p for p in user_pulls}
        results = []
        for issue in page:
            series_id = issue.volume.cv_id if issue.volume else None
            pull_tuple = series_to_pull.get(series_id)
            selected_pull = pulls_by_id.get(pull_tuple[1]) if pull_tuple else None
            # For unread endpoint, we can pass the Pull for context or minimal context if not found
            payload = issue_to_iissue(issue, pull=selected_pull)
            if payload.get("pull") is None and pull_tuple:
                payload["pull"] = {
                    "id": str(pull_tuple[1]),
                    "pulled": True,
                    "read": False,
                }
            results.append(payload)

        return paginator.get_paginated_response(results)


class WeeksViewSet(viewsets.ViewSet):
    def retrieve(self, request, pk=None):
        # Expect pk as YYYY-MM-DD; compute Monday-Sunday range for that week
        req_id = request.META.get("HTTP_X_REQUEST_ID")
        logger.info("WeeksViewSet.retrieve start week=%s req_id=%s", pk, req_id)
        try:
            target_date = datetime.strptime(pk, "%Y-%m-%d").date()
        except Exception:
            logger.warning(
                "WeeksViewSet.retrieve invalid date pk=%s req_id=%s", pk, req_id
            )
            return Response(
                {"detail": "Invalid date. Expected YYYY-MM-DD."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # ISO weekday: Monday=1..Sunday=7
        days_from_monday = target_date.isoweekday() - 1
        start_date = target_date - timedelta(days=days_from_monday)
        end_date = start_date + timedelta(days=6)

        # Fetch the week from ComicVine if it's never been fully fetched or
        # its data has expired; otherwise serve what's already stored.
        priming_info: dict = {"complete": True, "next_date": None, "next_page": None}
        if request.query_params.get("prime", "true").lower() != "false":
            priming_info = ComicVineService().prime_week(start_date, max_batches=1)

        # Discovery mode: return ALL issues in the Monday–Sunday range (inclusive)
        base_week_qs = ComicVineIssue.objects.filter(
            date__gte=start_date, date__lte=end_date
        ).select_related("volume", "volume__publisher")
        week_qs = with_issue_image_annotation(base_week_qs).only(
            *ISSUE_BASE_ONLY_FIELDS, "site_url"
        )
        # Ordering: date alias maps to canonical date
        ordering_param = request.query_params.get("ordering") or "date"
        if ordering_param == "-date":
            order_tuple = ("-date", "-volume__name", "-number")
        else:
            order_tuple = ("date", "volume__name", "number")
        week_qs = week_qs.order_by(*order_tuple)
        # Limit results to keep payloads reasonable
        try:
            limit = int(request.query_params.get("limit", "1000"))
        except Exception:
            limit = 1000
        limit = max(1, min(2000, limit))
        issues = week_qs[:limit]
        try:
            issues_count = issues.count()
        except Exception:
            issues_count = -1
        logger.info(
            "WeeksViewSet.retrieve query week=%s..%s count=%s req_id=%s",
            start_date,
            end_date,
            issues_count,
            req_id,
        )

        # Build mapping of series -> user's Pull (preferring the one with fewest reads if duplicates exist)
        user_pulls = (
            Pull.objects.filter(pull_list__owner=request.user)
            .only("id", "series_id", "read", "pull_list_id", "pull_list__owner")
            .select_related("pull_list")
        )
        series_to_pull = {}
        for pull in user_pulls:
            rc = len(pull.read or [])
            prev = series_to_pull.get(pull.series_id)
            if prev is None or rc < prev[0]:
                series_to_pull[pull.series_id] = (rc, pull)

        comics = []
        try:
            for issue in issues:
                # Choose appropriate pull (if any) for this series
                series_id = issue.volume.cv_id if issue.volume else None
                pull_tuple = series_to_pull.get(series_id)
                pull = pull_tuple[1] if pull_tuple else None
                payload = issue_to_iissue(issue, pull=pull)
                comics.append(payload)
        except Exception:
            logger.exception(
                "WeeksViewSet.retrieve build payload error week=%s..%s req_id=%s",
                start_date,
                end_date,
                req_id,
            )
            raise

        serializer = WeekSerializer(
            {
                "week_of": start_date,
                "comics": comics,
                "priming": priming_info,
            }
        )
        return Response(serializer.data, status=status.HTTP_200_OK)


class SeriesSerializer(serializers.Serializer):
    series_id = serializers.CharField()
    title = serializers.CharField()
    comics = IIssueSerializer(many=True)


class SeriesViewSet(viewsets.ViewSet):
    permission_classes = (IsAuthenticated,)

    def list(self, request):
        """Search ComicVine volumes (series).
        By default searches the locally cached copy - supports partial
        case-insensitive name search, publisher id filter, start_year exact
        filter, and ordering by name/start_year. Falls back to a live
        ComicVine lookup if there are no local results: an exact id fetch for
        a numeric 'q', otherwise a live text search.
        Pass live=true to search ComicVine directly instead (results are
        still upserted into the local cache), for when the title you want
        isn't cached but a *different* local match means the fallback above
        never fires.
        """
        from weeklypulls.apps.comicvine.models import ComicVineVolume

        q = (request.query_params.get("q") or "").strip()
        live = (request.query_params.get("live") or "").lower() in (
            "1",
            "true",
            "yes",
        )
        publisher_id = request.query_params.get("publisher")
        year = request.query_params.get("year")

        try:
            limit = int(request.query_params.get("limit", "50"))
        except Exception:
            limit = 50
        limit = max(1, min(200, limit))

        if live and q:
            svc = ComicVineService()
            if q.isdigit():
                vol = svc.get_volume(int(q))
                results = [vol] if vol else []
            else:
                results = svc.search_volumes(q, limit=limit)
            if publisher_id:
                try:
                    pid = int(publisher_id)
                    results = [
                        v
                        for v in results
                        if v.publisher_id and v.publisher.cv_id == pid
                    ]
                except Exception:
                    pass
            if year:
                try:
                    y = int(year)
                    results = [v for v in results if v.start_year == y]
                except Exception:
                    pass
        else:
            qs = ComicVineVolume.objects.select_related("publisher")

            if q:
                if q.isdigit():
                    qs = qs.filter(cv_id=int(q)) | qs.filter(name__icontains=q)
                else:
                    qs = qs.filter(name__icontains=q)

            if publisher_id:
                try:
                    qs = qs.filter(publisher__cv_id=int(publisher_id))
                except Exception:
                    pass

            if year:
                try:
                    qs = qs.filter(start_year=int(year))
                except Exception:
                    pass

            ordering = request.query_params.get("ordering") or "name"
            order_fields = []
            for token in ordering.split(","):
                token = token.strip()
                if token.lstrip("-") in {"name", "start_year"}:
                    order_fields.append(token)
            if not order_fields:
                order_fields = ["name", "start_year"]
            qs = qs.order_by(*order_fields)

            results = list(qs[:limit])

            # If no local results, fall back to a live ComicVine lookup: an
            # exact id fetch for a numeric query, otherwise a live text
            # search - covers series that haven't been primed/cached locally
            # yet (e.g. new titles) when nothing else matches locally either.
            if not results and q:
                svc = ComicVineService()
                if q.isdigit():
                    vol = svc.get_volume(int(q))
                    if vol:
                        results = [vol]
                else:
                    results = svc.search_volumes(q, limit=limit)

        return Response(
            {"results": self._search_payload(request, results, live)},
            status=status.HTTP_200_OK,
        )

    def _search_payload(self, request, results, live):
        """Results with what helps choose between them: cover, summary, first
        and latest issue, and whether the user already pulls it."""
        ids = [v.cv_id for v in results]
        # Volumes saved before details were stored get them in one batched
        # request (100 per request); after that they come from our database.
        missing = [v.cv_id for v in results if v.details_fetched_at is None]
        if missing and not live:
            ComicVineService().refresh_volumes(
                missing[: ComicVineService.VOLUME_BATCH_SIZE]
            )
        volumes = {
            v.cv_id: v
            for v in ComicVineVolume.objects.filter(cv_id__in=ids)
            .select_related("publisher")
            .annotate(latest_issue_date=Max("issues__date"))
        }
        pull_ids = dict(
            Pull.objects.filter(
                pull_list__owner=request.user, series_id__in=ids
            ).values_list("series_id", "id")
        )

        def issue(number, name):
            return {"number": number, "name": name} if number or name else None

        payload = []
        for cv_id in ids:
            v = volumes.get(cv_id)
            if v is None:
                continue
            payload.append(
                {
                    "id": v.cv_id,
                    "name": v.name,
                    "start_year": v.start_year,
                    "issue_count": v.count_of_issues,
                    "publisher": (
                        {"id": v.publisher.cv_id, "name": v.publisher.name}
                        if v.publisher
                        else None
                    ),
                    "summary": v.summary,
                    "image_small_url": v.image_small_url,
                    "image_medium_url": v.image_medium_url,
                    "site_url": v.site_url,
                    "first_issue": issue(v.first_issue_number, v.first_issue_name),
                    "last_issue": issue(v.last_issue_number, v.last_issue_name),
                    "latest_issue_date": v.latest_issue_date,
                    "pull_id": (str(pull_ids[cv_id]) if cv_id in pull_ids else None),
                }
            )
        return payload

    def retrieve(self, request, pk=None):
        """Return ComicVine volume details and issues for a given series (volume cv_id)."""
        try:
            volume = ComicVineVolume.objects.get(cv_id=int(pk))
        except (ComicVineVolume.DoesNotExist, ValueError):
            return Response(status=status.HTTP_404_NOT_FOUND)

        # Fetch issues for this volume with standard sort/filter
        base_series_qs = ComicVineIssue.objects.filter(volume__cv_id=volume.cv_id)
        series_qs = with_issue_image_annotation(base_series_qs).only(
            *ISSUE_BASE_ONLY_FIELDS, "site_url"
        )
        # Filters: since
        try:
            since = request.query_params.get("since")
            if since:
                series_qs = series_qs.filter(date__gte=since)
        except Exception:
            pass
        # Ordering
        ordering_param = request.query_params.get("ordering") or "date"
        if ordering_param == "-date":
            order_tuple = ("-date", "-number")
        else:
            order_tuple = ("date", "number")
        series_qs = series_qs.order_by(*order_tuple)
        # Limit
        try:
            limit = int(request.query_params.get("limit", "1000"))
        except Exception:
            limit = 1000
        limit = max(1, min(2000, limit))
        issues = series_qs[:limit]

        comics = [issue_to_iissue(issue) for issue in issues]

        series_payload = {
            "series_id": str(volume.cv_id),
            "title": (volume.name if not volume.start_year else f"{volume.name}"),
            "comics": comics,
        }
        serializer = SeriesSerializer(series_payload)
        return Response(serializer.data, status=status.HTTP_200_OK)


router = routers.DefaultRouter()
router.register(r"pulls", PullViewSet)
# Register new weeks and series routes
router.register(r"weeks", WeeksViewSet, basename="weeks")
router.register(r"series", SeriesViewSet, basename="series")

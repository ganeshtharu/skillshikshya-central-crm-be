from django.db.models import Count, F, Q
from django.shortcuts import get_object_or_404
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.filters import SearchFilter, OrderingFilter
from rest_framework.permissions import IsAuthenticated

from django_filters.rest_framework import DjangoFilterBackend

from apps.course import closing, services
from apps.course.models import Course, Batch, BatchCost, BatchShift, Certificate, CourseBatch, CourseCategory
from apps.course.filters import CourseFilter, BatchFilter, CourseBatchFilter, CourseCategoryFilter
from apps.course.money import batch_figures, figures_json
from apps.course.serializers import (
    AddCostSerializer, BatchClosingSerializer, BatchCostSerializer, BatchSerializer,
    CertificateSerializer, CloseSerializer, CourseBatchSerializer, CourseCategorySerializer, CourseSerializer,
)
from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import IsStaffOrHasPermission, OPEN, ReadRights, can, needs


class CourseCategoryViewSet(ReadRights, viewsets.ModelViewSet):
    read_perm = OPEN
    queryset = CourseCategory.objects.all()
    serializer_class = CourseCategorySerializer
    pagination_class = CustomPagination
    filterset_class = CourseCategoryFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'description']
    ordering_fields = ['id', 'name']
    ordering = ['name']

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
        else:
            permission_classes = [IsAuthenticated]
        return [p() for p in permission_classes]


class CourseViewSet(ReadRights, viewsets.ModelViewSet):
    read_perm = OPEN
    queryset = Course.objects.all()
    serializer_class = CourseSerializer
    pagination_class = CustomPagination
    filterset_class = CourseFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'remarks']
    ordering_fields = ['id', 'name', 'full_amount', 'course_type']
    ordering = ['name']

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
        else:
            permission_classes = [IsAuthenticated]
        return [p() for p in permission_classes]


class BatchViewSet(ReadRights, viewsets.ModelViewSet):
    read_perm = OPEN
    queryset = Batch.objects.all()
    serializer_class = BatchSerializer
    pagination_class = CustomPagination
    filterset_class = BatchFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'description']
    ordering_fields = ['id', 'name', 'start_time']
    # Morning first; a shift with no time set goes last.
    ordering = [F('start_time').asc(nulls_last=True), 'name']

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
        else:
            permission_classes = [IsAuthenticated]
        return [p() for p in permission_classes]


class CourseBatchViewSet(ReadRights, viewsets.ModelViewSet):
    read_perm = 'course.view_coursebatch'
    read_perms = {
        'money': 'course.view_batchcost',
        'interested': 'lead.view_lead',
    }
    queryset = CourseBatch.objects.all()
    serializer_class = CourseBatchSerializer
    pagination_class = CustomPagination
    filterset_class = CourseBatchFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'coursebatch_id', 'batch_number']
    ordering_fields = ['id', 'name', 'coursebatch_id', 'batch_number', 'start_date', 'end_date']
    ordering = ['-created_at']

    def get_queryset(self):
        """Batches with their seat counts, counted in the same query."""
        from apps.lead.models import Enrollment

        return CourseBatch.objects.select_related(
            'course', 'batch', 'learning_mode', 'created_by', 'dues_owner',
        ).prefetch_related(
            'shifts__shift', 'shifts__completed_by',
        ).annotate(
            seats_taken=Count(
                'seated_enrollments',
                filter=Q(seated_enrollments__status__in=Enrollment.SEAT_STATUSES),
                distinct=True,
            ),
            waiting_count=Count(
                'enrollments',
                filter=Q(enrollments__status=Enrollment.Status.PENDING),
                distinct=True,
            ),
        )

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def perform_destroy(self, instance):
        """Delete the batch with its enrollments, payments, certificates and seat history,
        and the students left with nothing (apps.course.delete_batch)."""
        from apps.course.delete_batch import delete_batch

        delete_batch(instance, user=self.request.user)

    @action(detail=True, methods=['post'], url_path='dues-owner')
    def dues_owner(self, request, *args, **kwargs):
        """Who chases this batch's dues (Dues page › By batch). Body: {"user": id or null}."""
        from apps.course.serializers import DuesOwnerSerializer

        body = DuesOwnerSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        batch = self.get_object()
        batch.dues_owner = body.validated_data['user']
        batch.save(update_fields=['dues_owner', 'updated_at'])
        return Response({
            'batch': batch.pk, 'dues_owner': batch.dues_owner_id,
            'dues_owner_name': batch.dues_owner.name if batch.dues_owner_id else None,
        })

    @action(detail=True, methods=['get'])
    def interested(self, request, *args, **kwargs):
        """Leads waiting for this batch (Interested in next batch, requirement 21), soonest
        call first: the lead, counselor, start date and the follow-up set a week before."""
        from apps.lead.models import NextBatchInterest

        batch = self.get_object()
        rows = NextBatchInterest._base_manager.filter(
            course_batch=batch, status=NextBatchInterest.Status.ACTIVE,
            lead__is_deleted=False,
        ).select_related('lead', 'lead__assigned_counselor', 'lead__status', 'followup', 'created_by').order_by(
            'followup__scheduled_at', 'id',
        )
        return Response({
            'batch': batch.pk, 'count': len(rows),
            'results': [
                {
                    'id': r.id, 'lead': r.lead_id, 'lead_name': r.lead.display_name, 'phone': r.lead.phone,
                    'counselor': r.lead.assigned_counselor_id,
                    'counselor_name': r.lead.assigned_counselor.name if r.lead.assigned_counselor_id else None,
                    'status_name': r.lead.status.name if r.lead.status_id else None,
                    'start_date': r.start_date.isoformat(),
                    'followup': r.followup_id,
                    'followup_at': r.followup.scheduled_at.isoformat() if r.followup_id else None,
                    'followup_status': r.followup.status if r.followup_id else None,
                    'added_by_name': r.created_by.name if r.created_by_id else None,
                    'added_at': r.created_at.isoformat(),
                }
                for r in rows
            ],
        })

    @action(detail=True, methods=['get'], url_path='delete-check')
    def delete_check(self, request, *args, **kwargs):
        """What deleting this batch would remove, for the warning before Delete."""
        from apps.course.delete_batch import batch_delete_counts

        batch = self.get_object()
        return Response({'batch': batch.pk, 'name': batch.name, **batch_delete_counts(batch)})

    # Batch actions that aren't plain create/update need their own permission.
    ACTION_PERMS = {
        'add_cost': 'course.add_batchcost',
        'void_cost': 'course.change_batchcost',
        'close': 'course.change_coursebatch',
        'reopen': 'course.change_coursebatch',
        'complete_shift': 'course.change_coursebatch',
        'reopen_shift': 'course.change_coursebatch',
        'dues_owner': 'course.change_coursebatch',
    }

    def get_permissions(self):
        if self.action in self.ACTION_PERMS:
            permission_classes = [IsAuthenticated, needs(self.ACTION_PERMS[self.action])]
        elif self.action in ['create', 'update', 'partial_update', 'destroy']:
            permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
        else:
            permission_classes = [IsAuthenticated]
        return [p() for p in permission_classes]

    def _money_reply(self, batch):
        """Figures now and, for a closed batch, at close and after close.

        Without view_batchcost the reply carries only the batch and its status.
        """
        if not can(self.request.user, 'course.view_batchcost'):
            return Response({'batch': batch.pk, 'status': batch.status})
        now = batch_figures([batch.pk])[batch.pk]
        closing = services.last_close(batch)
        at_close = services.close_figures(closing) if closing else None
        costs = batch.costs.select_related('created_by', 'voided_by')
        closings = batch.closings.select_related('created_by')
        return Response({
            'batch': batch.pk,
            'status': batch.status,
            'figures': figures_json(now),
            'at_close': figures_json(at_close) if at_close else None,
            'after_close': figures_json(services.after_close(now, at_close)) if at_close else None,
            'closed_at': closing.created_at if closing else None,
            'costs': BatchCostSerializer(costs, many=True).data,
            'closings': BatchClosingSerializer(closings, many=True).data,
        })

    def _checklist(self, check):
        """Who owes on the batch is shown only with view_payment."""
        if not can(self.request.user, 'lead.view_payment'):
            check = {**check, 'owing': None}
        return check

    def _reason(self, request):
        from apps.lead.serializers import ReasonSerializer

        body = ReasonSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return body.validated_data['reason']

    @action(detail=True, methods=['post'])
    def close(self, request, *args, **kwargs):
        """Close the batch with a reason. Students in it are marked completed and
        its figures are kept as they are today.

        With open checklist items it closes only when close_anyway is true;
        otherwise the reply is 400 with the checklist.
        """
        body = CloseSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            batch = services.close_batch(self.get_object(), user=request.user, **body.validated_data)
        except closing.CloseBlocked as blocked:
            return Response(
                {'detail': str(blocked.detail), 'checklist': self._checklist(blocked.check)}, status=400,
            )
        reply = self._money_reply(batch)
        reply.data['certificates'] = self._given(batch.certificates_given, body.validated_data['send'])
        return reply

    @staticmethod
    def _given(made, send):
        """How many certificates marking it complete gave, and whether they were emailed."""
        from apps.course.certificates import auto_email_on

        emailed = send if send is not None else auto_email_on()
        return {'issued': len(made), 'sent': bool(emailed) and bool(made), 'send': send}

    @action(detail=True, methods=['get'], url_path='close-check')
    def close_check(self, request, *args, **kwargs):
        """What is still open before the batch can close: students, Teams, who owes."""
        return Response(self._checklist(closing.close_check(self.get_object())))

    @action(detail=True, methods=['post'])
    def reopen(self, request, *args, **kwargs):
        batch = services.reopen_batch(self.get_object(), reason=self._reason(request), user=request.user)
        return self._money_reply(batch)

    def _shift(self, shift_pk):
        return get_object_or_404(BatchShift.objects.all(), pk=shift_pk, course_batch=self.get_object())

    def _batch_reply(self, batch_pk):
        return Response(self.get_serializer(self.get_queryset().get(pk=batch_pk)).data)

    @action(detail=True, methods=['post'], url_path=r'shifts/(?P<shift_pk>\d+)/complete')
    def complete_shift(self, request, shift_pk=None, *args, **kwargs):
        """Mark a shift complete, with a reason: its students still studying are
        completed and each gets a certificate. Body: {"reason", "send"}: send true
        emails the certificates ("Save and send"), false only saves them
        ("Save only"), left out follows the automatic Certificate email switch."""
        from apps.course.serializers import CompleteShiftSerializer

        body = CompleteShiftSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        shift = services.complete_shift(self._shift(shift_pk), user=request.user, **body.validated_data)
        reply = self._batch_reply(shift.course_batch_id)
        reply.data['certificates'] = self._given(shift.certificates_given, body.validated_data['send'])
        return reply

    @action(detail=True, methods=['post'], url_path=r'shifts/(?P<shift_pk>\d+)/reopen')
    def reopen_shift(self, request, shift_pk=None, *args, **kwargs):
        """Open a completed shift again: its students go back and their certificates are cancelled."""
        shift = services.reopen_shift(self._shift(shift_pk), reason=self._reason(request), user=request.user)
        return self._batch_reply(shift.course_batch_id)

    @action(detail=True, methods=['get'])
    def money(self, request, *args, **kwargs):
        """Fees, collected, owed, costs and profit of the batch, with its costs."""
        return self._money_reply(self.get_object())

    @action(detail=True, methods=['post'], url_path='costs')
    def add_cost(self, request, *args, **kwargs):
        batch = self.get_object()
        body = AddCostSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        services.add_cost(batch, user=request.user, **body.validated_data)
        return Response(self._money_reply(batch).data, status=201)

    @action(detail=True, methods=['post'], url_path=r'costs/(?P<cost_pk>\d+)/void')
    def void_cost(self, request, cost_pk=None, *args, **kwargs):
        batch = self.get_object()
        cost = get_object_or_404(BatchCost, pk=cost_pk, course_batch=batch)
        services.void_cost(cost, reason=self._reason(request), user=request.user)
        return self._money_reply(batch)

    @action(detail=True, methods=['get'])
    def students(self, request, *args, **kwargs):
        """Who sits in this batch now, who moved in from another batch, and who is paused."""
        from apps.lead.services import batch_students

        return Response(batch_students(self.get_object()))

    @action(detail=False, methods=['get'], url_path='by-course')
    def by_course(self, request, *args, **kwargs):
        """Every course with its batches counted (by status), the students sitting
        in them, and the next upcoming start. Courses with batches come first."""
        from django.db.models import Max, Min

        from apps.lead.models import Enrollment

        batches = CourseBatch.objects.all()
        stats = {
            row['course']: row for row in batches.values('course').annotate(
                batches=Count('id'),
                running=Count('id', filter=Q(status=CourseBatch.Status.RUNNING)),
                upcoming=Count('id', filter=Q(status=CourseBatch.Status.UPCOMING)),
                closed=Count('id', filter=Q(status=CourseBatch.Status.CLOSED)),
                next_start=Min('start_date', filter=Q(status=CourseBatch.Status.UPCOMING)),
                last_start=Max('start_date'),
            )
        }
        students = dict(
            Enrollment.objects.filter(current_batch__in=batches, status__in=Enrollment.SEAT_STATUSES)
            .values('current_batch__course').annotate(n=Count('id')).values_list('current_batch__course', 'n')
        )
        rows = []
        for course in Course.objects.prefetch_related('categories').order_by('name'):
            got = stats.get(course.pk, {})
            rows.append({
                'id': course.pk,
                'name': course.name,
                'course_type': course.course_type,
                'full_amount': str(course.full_amount),
                'category_names': [c.name for c in course.categories.all()],
                'batches': got.get('batches', 0),
                'running': got.get('running', 0),
                'upcoming': got.get('upcoming', 0),
                'closed': got.get('closed', 0),
                'students': students.get(course.pk, 0),
                'next_start': got.get('next_start'),
                'last_start': got.get('last_start'),
            })
        rows.sort(key=lambda r: (r['batches'] == 0, -(r['last_start'].toordinal() if r['last_start'] else 0), r['name']))
        return Response(rows)

    @action(detail=True, methods=['get'])
    def sheet(self, request, *args, **kwargs):
        """The batch as the team's batch sheet (apps/course/sheet.py). Money only with lead.view_payment."""
        from apps.course.sheet import batch_sheet

        user = request.user
        return Response(batch_sheet(
            self.get_object(), sees_money=user.is_staff or user.has_perm('lead.view_payment'),
        ))


class GiveCertificatesSerializer(serializers.Serializer):
    course_batch = serializers.IntegerField()
    enrollments = serializers.ListField(child=serializers.IntegerField(), min_length=1, max_length=500)
    # The date on the certificate; today when left out. A later day is issuing
    # early: it needs course.issue_early and early_reason, and warns the Chat space.
    completed_on = serializers.DateField(required=False)
    early_reason = serializers.CharField(required=False, allow_blank=True, max_length=255)
    # "Save and send" (true) or "Save only" (false).
    send = serializers.BooleanField(default=True)


class CertificateViewSet(ReadRights, mixins.DestroyModelMixin, viewsets.ReadOnlyModelViewSet):
    """Completion certificates: ?course_batch=, ?enrollment=, ?status=valid|cancelled,
    ?early=true (live ones dated after today), ?search=.
    The PDF, sending it again, giving them by hand and cancelling one.
    DELETE removes one for good (course.delete_certificate); emails that sent
    it keep their row, unlinked. The PDF is made on request, never stored."""

    read_perm = 'lead.view_enrollment'
    queryset = Certificate.objects.select_related(
        'batch_shift__shift', 'issued_by', 'cancelled_by', 'enrollment__student',
    )
    serializer_class = CertificateSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend, SearchFilter]
    filterset_fields = ['course_batch', 'enrollment', 'batch_shift']
    search_fields = ['number', 'student_name', 'course_name', 'batch_name']

    def get_permissions(self):
        if self.action == 'destroy':
            return [IsAuthenticated(), needs('course.delete_certificate')()]
        if self.action in ('send', 'give', 'cancel'):
            return [IsAuthenticated(), needs('lead.change_enrollment')()]
        return [IsAuthenticated()]

    def perform_destroy(self, instance):
        from apps.lead.hard_delete import delete_certificate

        delete_certificate(instance)

    def get_queryset(self):
        qs = super().get_queryset()
        status = self.request.query_params.get('status')
        if status == 'valid':
            qs = qs.filter(cancelled_at__isnull=True)
        elif status == 'cancelled':
            qs = qs.filter(cancelled_at__isnull=False)
        if self.request.query_params.get('early', '').lower() in ('true', '1'):
            from apps.course.closing import nepal_today

            qs = qs.filter(cancelled_at__isnull=True, completed_on__gt=nepal_today())
        return qs

    @action(detail=False, methods=['post'])
    def give(self, request, *args, **kwargs):
        """Give certificates to students sitting in a batch: saved only, or saved and emailed."""
        from django.db import transaction

        from apps.course import certificates

        body = GiveCertificatesSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        batch = get_object_or_404(CourseBatch.objects.all(), pk=body.validated_data['course_batch'])
        try:
            with transaction.atomic():
                made, had = certificates.give(
                    body.validated_data['enrollments'], batch, user=request.user,
                    completed_on=body.validated_data.get('completed_on'), email=body.validated_data['send'],
                    early_reason=body.validated_data.get('early_reason', ''),
                )
        except certificates.Refused as e:
            return Response({'detail': str(e)}, status=400)
        return Response({'given': self.get_serializer(made, many=True).data, 'had': had}, status=201)

    @action(detail=True, methods=['post'])
    def cancel(self, request, *args, **kwargs):
        """Cancel the certificate, with a reason."""
        from apps.course import certificates
        from apps.lead.serializers import ReasonSerializer

        body = ReasonSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            cert = certificates.cancel_one(self.get_object(), reason=body.validated_data['reason'], user=request.user)
        except certificates.Refused as e:
            return Response({'detail': str(e)}, status=400)
        return Response(self.get_serializer(cert).data)

    @action(detail=True, methods=['get'])
    def pdf(self, request, *args, **kwargs):
        from django.http import HttpResponse

        from apps.course.certificates import certificate_pdf

        cert = self.get_object()
        response = HttpResponse(certificate_pdf(cert), content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="Certificate-{cert.number}.pdf"'
        return response

    @action(detail=True, methods=['post'])
    def send(self, request, *args, **kwargs):
        """Email the certificate to the student (a saved-only one), or again."""
        from apps.course.certificates import send_by_hand
        from apps.lead.emails import recipient

        cert = self.get_object()
        if cert.is_cancelled:
            return Response({'detail': 'This certificate is cancelled.'}, status=400)
        if not recipient(cert.enrollment):
            return Response({'detail': 'The student has no email address.'}, status=400)
        log = send_by_hand(cert, user=request.user)
        return Response({
            'detail': 'Certificate sent.', 'to': log.to_email,
            'certificate': self.get_serializer(cert).data,
        })

import csv
import io
import json
import logging
import time
import secrets
import zipfile
from datetime import date, datetime
from functools import wraps
from urllib.parse import quote
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import IntegrityError, OperationalError, connections, transaction
from django.db.models import Q, Avg
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from .models import (
    AdminProfile, PartnerCollege, SupportTicket, AdminProject, SyllabusUpdate,
    TopProgram, AdminScheduleItem,
    CollegeProfile, Department, CollegeTrendPoint, CollegeQuickReport,
    TrainerProfile, Batch, TrainerAssessment, PendingTask, TrainerTrendPoint,
    CompanyProfile, Candidate, CompanyInterview,
    AdminStudentRecord, AdminAttendanceSummary, AdminInvoice, Announcement,
    CollegeStudent, CollegeAssessment, CollegeProgram, PlacementRecord,
    Faculty, SyllabusCoverage, CollegeNotification,
    BatchAttendanceEntry, TrainerAssignment, TrainerStudent, QuestionBankItem,
    TrainerCalendarEvent, TrainerAvailability, OnlineTest, OnlineTestQuestion,
    OnlineTestAttempt, OnlineTestAnswer, JobDrive, Offer,
    ACADEMIC_YEAR_CHOICES,
    TrainingFeedback,
)
from .forms import (
    CollegeAssessmentForm, CollegeExternalTestForm, CollegeInvoiceForm, CollegeProgramForm, CollegeQuickReportForm,
    CollegeInvoiceForm, CollegeQuickReportForm, CollegeStudentAccountForm, CollegeStudentForm,
    DepartmentAttendanceForm, FacultyForm, OnlineTestForm, PlacementRecordForm, SyllabusCoverageForm,
    TrainingFeedbackForm,
)
from dashboard.models import Assessment, Certificate, DailyAttendance, StudentProfile


logger = logging.getLogger(__name__)


ADMIN_NAV = [
    ("fa-solid fa-house", "Platform Dashboard", "admin_dashboard"),
    ("fa-solid fa-building-columns", "Colleges", "admin_colleges"),
    ("fa-solid fa-chalkboard-user", "Trainers", "admin_trainers"),
    ("fa-solid fa-users-gear", "Users & Roles", "admin_users"),
    ("fa-solid fa-file-import", "Bulk Import", "bulk_import"),
    ("fa-solid fa-headset", "Support & Issues", "admin_support"),
    ("fa-solid fa-bullhorn", "Communications", "admin_communications"),
    ("fa-solid fa-comment-dots", "Training Feedback", "admin_feedback"),
    ("fa-solid fa-gear", "Settings", "admin_settings"),
]


TEMPORARY_PASSWORD_MIN_LENGTH = 4
TEMPORARY_PASSWORD_MAX_LENGTH = 5


def _generate_temporary_password():
    """Return a short password suitable for first-time sign-in."""
    return secrets.token_hex(2)

COLLEGE_NAV = [
    ("fa-solid fa-house", "Dashboard", "college_dashboard"),
    ("fa-solid fa-sitemap", "Department Overview", "college_departments"),
    ("fa-solid fa-user-graduate", "Student Performance", "college_students"),
    ("fa-solid fa-clipboard-list", "Assessments", "college_assessments"),
    ("fa-solid fa-calendar-check", "Attendance", "college_attendance"),
    ("fa-solid fa-chalkboard-user", "Training Programs", "college_programs"),
    ("fa-solid fa-file-invoice-dollar", "Payments", "college_payments"),
    ("fa-solid fa-briefcase", "Placements", "college_placements"),
    ("fa-solid fa-chart-line", "Reports & Analytics", "college_reports"),
    ("fa-solid fa-chalkboard-teacher", "Trainer Performance", "college_faculty"),
    ("fa-solid fa-book-open", "Syllabus Coverage", "college_syllabus"),
    ("fa-regular fa-bell", "Notifications", "college_notifications"),
    ("fa-solid fa-gear", "Settings", "college_settings"),
]

TRAINER_NAV = [
    ("fa-solid fa-house", "Dashboard", "trainer_dashboard"),
    ("fa-solid fa-people-group", "My Batches", "trainer_batches"),
    ("fa-solid fa-calendar-check", "Attendance", "trainer_attendance"),
    ("fa-solid fa-clipboard-list", "Assessments", "trainer_assessments"),
    ("fa-solid fa-list-check", "Assignments", "trainer_assignments"),
    ("fa-solid fa-chart-line", "Student Performance", "trainer_students"),
    ("fa-solid fa-database", "Question Bank", "trainer_question_bank"),
    ("fa-solid fa-comment-dots", "Student Feedback", "trainer_feedback"),
    ("fa-solid fa-file-lines", "Reports", "trainer_reports"),
    ("fa-solid fa-calendar-days", "Training Calendar", "trainer_calendar"),
    ("fa-solid fa-gear", "Settings", "trainer_settings"),
]

COMPANY_NAV = [
    ("fa-solid fa-house", "Dashboard", "company_dashboard"),
    ("fa-solid fa-magnifying-glass", "Search Students", "company_search"),
    ("fa-solid fa-star", "Shortlisted Candidates", "company_shortlisted"),
    ("fa-solid fa-people-arrows", "Interviews", "company_interviews"),
    ("fa-solid fa-car-side", "Job Drives", "company_drives"),
    ("fa-solid fa-file-signature", "Offers", "company_offers"),
    ("fa-solid fa-chart-line", "Reports", "company_reports"),
    ("fa-solid fa-building", "Company Profile", "company_profile"),
    ("fa-solid fa-gear", "Settings", "company_settings"),
]


def _spreadsheet_rows(uploaded):
    """Return (headers, row dictionaries) for CSV or Excel uploads."""
    filename = (uploaded.name or "").casefold()
    if filename.endswith(".xlsx"):
        from openpyxl import load_workbook

        workbook = load_workbook(uploaded, read_only=True, data_only=True)
        values = workbook.active.iter_rows(values_only=True)
        raw_headers = list(next(values, ()))
        headers = [str(header or "").strip().lower() for header in raw_headers]
        rows = [
            {
                headers[index]: "" if value is None else str(value).strip()
                for index, value in enumerate(row)
                if index < len(headers) and headers[index]
            }
            for row in values
        ]
        return raw_headers, rows

    content = uploaded.read().decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(content))
    return reader.fieldnames or [], list(reader)


def _cell_text(value):
    """Normalize CSV and Excel cells without losing valid numeric zeroes."""
    return "" if value is None else str(value).strip()


def _nav_context(nav_list, active_label, role_title, role_tagline):
    return {
        "nav_items": [
            {"icon": icon, "label": label, "url": url, "active": label == active_label}
            for icon, label, url in nav_list
        ],
        "role_title": role_title,
        "role_tagline": role_tagline,
    }


def _page_ctx(profile, nav_list, active_label, title, subtitle, role_label, **extra):
    ctx = {
        "profile": profile,
        "show_college_brand_logo": (
            getattr(profile, "college_name", "").strip().casefold() == "anrvsa"
        ),
        "page_title": title,
        "page_subtitle": subtitle,
        "user_role_label": role_label,
        **_nav_context(nav_list, active_label, "TRANSIT NEXUS", "LEARN · ASSESS · GROW"),
    }
    ctx.update(extra)
    return ctx


def platform_admin_required(view_func):
    @login_required
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not (request.user.is_staff or hasattr(request.user, "admin_profile")):
            return HttpResponseForbidden("Platform administrator access is required.")
        return view_func(request, *args, **kwargs)
    return wrapped


def college_account_required(view_func):
    @login_required
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if request.user.is_staff or hasattr(request.user, "admin_profile") or not hasattr(request.user, "college_profile"):
            return HttpResponseForbidden("College account access is required.")
        return view_func(request, *args, **kwargs)
    return wrapped


def _college_workspace(request):
    """Return the shared college data workspace for any college account."""
    account = request.user.college_profile
    return account.workspace or account


def _college_account(request):
    return request.user.college_profile


def _college_department_scope(request):
    account = _college_account(request)
    if account.account_role != "hod":
        return ""
    return _canonical_department_name(account.department_scope)


def _college_role_label(request):
    return dict(CollegeProfile.ACCOUNT_ROLE_CHOICES).get(
        _college_account(request).account_role, "College Admin"
    )


def trainer_account_required(view_func):
    @login_required
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if (
            request.user.is_staff
            or hasattr(request.user, "admin_profile")
            or hasattr(request.user, "college_profile")
            or hasattr(request.user, "company_profile")
            or not hasattr(request.user, "trainer_profile")
        ):
            return HttpResponseForbidden("Trainer account access is required.")
        return view_func(request, *args, **kwargs)
    return wrapped


def home_view(request):
    """Root '/' — sends people to the dashboard that matches their role.
    The Admin Dashboard is the default landing page for the site's admin account,
    and the first dashboard shown if no role-specific profile is found."""
    if not request.user.is_authenticated:
        return redirect("login")
    user = request.user
    if hasattr(user, "admin_profile") or user.is_staff:
        return redirect("admin_dashboard")
    if hasattr(user, "college_profile"):
        return redirect("college_dashboard")
    if hasattr(user, "trainer_profile"):
        return redirect("trainer_dashboard")
    if hasattr(user, "company_profile"):
        return redirect("company_dashboard")
    if hasattr(user, "profile"):  # student
        return redirect("dashboard")
    return redirect("admin_dashboard")


def _scheduled_test_keys(college_ids=None):
    """Return one key for each test actually scheduled for a college.

    Uploaded results create Assessment and CollegeAssessment records, but they
    are reporting data and must not increase the scheduled-test total. Tests
    can be scheduled either through the platform schedule or as OnlineTests.
    """
    online_tests = OnlineTest.objects.filter(college__isnull=False)
    colleges = CollegeProfile.objects.all()
    if college_ids is not None:
        online_tests = online_tests.filter(college_id__in=college_ids)
        colleges = colleges.filter(pk__in=college_ids)

    college_ids_by_name = {
        college_name.strip().casefold(): college_id
        for college_id, college_name in colleges.values_list("pk", "college_name")
        if college_name and college_name.strip()
    }
    scheduled_keys = {
        (college_id, "online", test_id)
        for college_id, test_id in online_tests.values_list("college_id", "pk")
    }
    for schedule_id, college_name in AdminScheduleItem.objects.filter(
        kind="assessment"
    ).values_list("pk", "college_name"):
        college_id = college_ids_by_name.get((college_name or "").strip().casefold())
        if college_id:
            scheduled_keys.add((college_id, "platform", schedule_id))
    return scheduled_keys


@platform_admin_required
def admin_dashboard(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    selected_semester = request.GET.get("semester", "").strip()
    selected_academic_year = request.GET.get("academic_year", "").strip()
    valid_academic_years = {value for value, _label in ACADEMIC_YEAR_CHOICES}
    if selected_academic_year not in valid_academic_years:
        selected_academic_year = ""

    partner_by_name = {college.name.casefold(): college for college in PartnerCollege.objects.all()}
    colleges = []
    for college in CollegeProfile.objects.select_related("user").filter(
        user__admin_profile__isnull=True,
        user__is_staff=False,
        workspace__isnull=True,
        account_role="college_admin",
    ):
        if selected_academic_year and college.academic_year != selected_academic_year:
            continue
        partner = partner_by_name.get(college.college_name.casefold())
        colleges.append({
            "profile": college,
            "name": college.college_name,
            "students_count": _college_unique_student_count(college, semester_scope=selected_semester),
            "active_programs": college.programs.filter(status="active").count(),
            "pending_payment": partner.pending_payment if partner else 0,
            "status": partner.status if partner else "active",
        })
    total_students = sum(c["students_count"] for c in colleges)
    total_pending_payment = sum(float(summary.pending_payment) for summary in PartnerCollege.objects.all())

    tickets = SupportTicket.objects.all()
    open_tickets = tickets.exclude(status="Resolved")

    projects = AdminProject.objects.all()

    payment_buckets = {"Overdue (>30 Days)": 0, "Due (16-30 Days)": 0, "Due (1-15 Days)": 0, "Not Due": 0}
    # simple deterministic split of the outstanding total for the donut visual
    if total_pending_payment:
        payment_buckets["Overdue (>30 Days)"] = round(total_pending_payment * 0.39)
        payment_buckets["Due (16-30 Days)"] = round(total_pending_payment * 0.29)
        payment_buckets["Due (1-15 Days)"] = round(total_pending_payment * 0.17)
        payment_buckets["Not Due"] = round(total_pending_payment * 0.15)

    schedule_items = AdminScheduleItem.objects.all()
    assessment_schedule = schedule_items.filter(kind="assessment")[:5]
    interview_schedule = schedule_items.filter(kind="interview")[:5]

    today = timezone.localdate()
    trainer_rows = []
    for trainer in TrainerProfile.objects.select_related("user", "college").order_by("college__college_name", "user__first_name", "user__last_name", "user__username"):
        availability = trainer.availability.filter(date=today).order_by("date").first()
        trainer_rows.append({
            "trainer": trainer,
            "college_name": trainer.college.college_name if trainer.college else "Unassigned",
            "status": "Available" if availability is None or availability.is_available else "Not available",
            "note": availability.note if availability and availability.note else "Open for assignment",
            "assignments": trainer.assignments.all()[:3],
        })

    top_programs = TopProgram.objects.all()[:5]
    syllabus_updates = SyllabusUpdate.objects.all()[:5]

    scheduled_test_keys = _scheduled_test_keys(
        [summary["profile"].pk for summary in colleges]
    )
    assessment_counts = {}
    for college_id, _source, _test_id in scheduled_test_keys:
        assessment_counts[college_id] = assessment_counts.get(college_id, 0) + 1
    for summary in colleges:
        summary["assessments_count"] = assessment_counts.get(summary["profile"].pk, 0)

    context = {
        "profile": profile,
        "page_title": "Platform Operations Dashboard",
        "page_subtitle": "Transit Training and Recruitment Partner · Platform Administration",
        "user_role_label": "Super Admin",
        **_nav_context(ADMIN_NAV, "Platform Dashboard", "TRANSIT NEXUS", "LEARN · ASSESS · GROW"),
        "total_colleges": len(colleges),
        "total_students": total_students,
        "active_trainings": profile.active_trainings,
        "assessments_conducted": len(scheduled_test_keys),
        "total_pending_payment": round(total_pending_payment),
        "open_issues": open_tickets.count(),
        "colleges": colleges[:8],
        "payment_buckets": payment_buckets,
        "tickets": tickets[:5],
        "projects": projects,
        "total_projects": projects.count(),
        "active_projects": projects.filter(status="In Progress").count(),
        "completed_projects": projects.filter(status="Completed").count(),
        "on_hold_projects": projects.filter(status="On Hold").count(),
        "assessment_schedule": assessment_schedule,
        "interview_schedule": interview_schedule,
        "trainer_roster": trainer_rows,
        "top_programs": top_programs,
        "syllabus_updates": syllabus_updates,
        "semester_options": _semester_options(),
        "selected_semester": selected_semester,
        "academic_year_choices": ACADEMIC_YEAR_CHOICES,
        "selected_academic_year": selected_academic_year,
    }
    return render(request, "portal/admin_dashboard.html", context)


@platform_admin_required
def admin_feedback(request):
    selected_date = request.GET.get("date", "").strip()
    try:
        feedback_date = date.fromisoformat(selected_date) if selected_date else timezone.localdate()
    except ValueError:
        feedback_date = timezone.localdate()
        selected_date = feedback_date.isoformat()
    selected_college = request.GET.get("college", "").strip()
    feedback = TrainingFeedback.objects.select_related("student__user", "college", "trainer__user").filter(
        submitted_date=feedback_date
    )
    if selected_college.isdigit():
        feedback = feedback.filter(college_id=int(selected_college))
    else:
        selected_college = ""
    if request.GET.get("download") == "csv":
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Date", "College", "Academic Year", "Student", "USN", "Branch", "Trainer",
            "Content", "Clarity", "Completion", "Communication", "Objectives", "Organization",
            "Doubts", "Materials", "Understandable", "Participation", "Useful", "Comments",
        ])
        for item in feedback:
            writer.writerow([
                item.submitted_date, item.college.college_name, item.academic_year, item.student_name,
                item.usn, item.branch, item.trainer_name, item.content_hold, item.clarity,
                item.topic_completion, item.communication, item.objectives_followed, item.organization,
                item.doubt_clarification, item.materials_useful, item.topic_understandable,
                item.participation_appreciation, item.session_useful, item.comments,
            ])
        response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="training-feedback-{feedback_date.isoformat()}.csv"'
        return response
    if request.GET.get("download") == "pdf":
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

        feedback_items = list(feedback)
        rating_values = {"Excellent": 3, "Good": 2, "Average": 1}
        rating_fields = (
            "content_hold", "clarity", "topic_completion", "communication", "objectives_followed",
            "organization", "doubt_clarification", "materials_useful", "topic_understandable",
            "participation_appreciation", "session_useful",
        )
        scores = [rating_values[getattr(item, field)] for item in feedback_items for field in rating_fields]
        average_rating = round(sum(scores) / len(scores), 2) if scores else 0
        college_name = feedback_items[0].college.college_name if selected_college and feedback_items else "All colleges"
        buffer = io.BytesIO()
        document = SimpleDocTemplate(
            buffer, pagesize=A4, rightMargin=14 * mm, leftMargin=14 * mm,
            topMargin=14 * mm, bottomMargin=14 * mm,
        )
        styles = getSampleStyleSheet()
        story = [
            Paragraph("Transit Nexus — Training Feedback Report", styles["Title"]),
            Spacer(1, 4 * mm),
            Paragraph(f"College: {college_name}", styles["Normal"]),
            Paragraph(f"Submission date: {feedback_date.strftime('%d %b %Y')}", styles["Normal"]),
            Spacer(1, 5 * mm),
        ]
        summary = [
            ["Total submissions", str(len(feedback_items))],
            ["Average rating", f"{average_rating} / 3" if scores else "No ratings yet"],
            ["Excellent session-useful ratings", str(sum(item.session_useful == "Excellent" for item in feedback_items))],
        ]
        summary_table = Table(summary, colWidths=[66 * mm, 92 * mm])
        summary_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eaf2f8")),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#b9c9d6")),
            ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#d7e1e8")),
            ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
            ("PADDING", (0, 0), (-1, -1), 6),
        ]))
        story.extend([summary_table, Spacer(1, 7 * mm), Paragraph("Submissions", styles["Heading2"])])
        rows = [["Student", "College", "Trainer", "Useful?", "Comments"]]
        rows.extend([
            [
                item.student_name, item.college.college_name, item.trainer_name,
                item.session_useful, (item.comments or "—")[:90],
            ]
            for item in feedback_items
        ])
        details_table = Table(rows, colWidths=[30 * mm, 35 * mm, 30 * mm, 24 * mm, 56 * mm], repeatRows=1)
        details_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#16324f")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#d7e1e8")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 5),
        ]))
        story.append(details_table)
        document.build(story)
        filename_part = slugify(college_name) or "all-colleges"
        response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="training-feedback-{filename_part}-{feedback_date.isoformat()}.pdf"'
        return response
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    colleges = CollegeProfile.objects.order_by("college_name")
    ctx = _page_ctx(
        profile, ADMIN_NAV, "Training Feedback", "Training Feedback",
        f"{feedback.count()} submissions on {feedback_date.isoformat()}", "Super Admin",
        feedback=feedback, selected_date=feedback_date.isoformat(), feedback_date=feedback_date,
        colleges=colleges, selected_college=selected_college,
    )
    return render(request, "portal/admin_feedback.html", ctx)


PREFERRED_DEPARTMENT_ORDER = [
    "Engineering",
    "Arts & Commerce",
    "Pharmacy",
    "Allied Health Science",
    "Architecture & Design",
    "Nursing",
    "Management",
    "BBA",
    "MBA (Master of Business Administration)",
]

DEPARTMENT_ALIASES = {
    "Engineering": {"Engineering", "ENG"},
    "Arts & Commerce": {"Arts & Commerce", "Arts and Commerce", "Commerce"},
    "Pharmacy": {"Pharmacy", "Pharmcy", "B.Pharm"},
    "Allied Health Science": {"Allied Health Science", "Allied Health Sciences"},
    "Architecture & Design": {"Architecture & Design", "Architecture and Design", "B.Arch", "Architecture"},
    "Nursing": {"Nursing", "B.Sc Nursing", "BSc Nursing"},
    # MBA and BBA are distinct programmes.  Keeping them separate prevents an
    # MBA student's dashboard data from being grouped and displayed as BBA.
    "Management": {"Management"},
    "BBA": {"BBA", "Bachelor of Business Administration"},
    "MBA (Master of Business Administration)": {
        "MBA", "MBA (Master of Business Administration)",
        "Master of Business Administration",
    },
}


def _canonical_department_name(value):
    raw_name = (value or "").strip()
    if not raw_name:
        return ""
    lookup = raw_name.casefold()
    for canonical_name, aliases in DEPARTMENT_ALIASES.items():
        if lookup == canonical_name.casefold() or lookup in {alias.casefold() for alias in aliases}:
            return canonical_name
    return raw_name


def _college_assessment_rows(college):
    """Return summaries, completed results, and scheduled external tests."""
    rows_by_key = {}
    for assessment in college.assessments.all():
        key = (
            assessment.name.strip().casefold(),
            _canonical_department_name(assessment.department).casefold(),
            assessment.date,
        )
        rows_by_key[key] = {
            "name": assessment.name,
            "department": assessment.department,
            "date": assessment.date,
            "avg_score": assessment.avg_score,
            "status_label": assessment.get_status_display(),
        }

    result_groups = {}
    completed_results = Assessment.objects.filter(
        student__college=college, status="completed", score__isnull=False,
    ).values("name", "student__department", "date", "score")
    for result in completed_results:
        department = _canonical_department_name(result["student__department"])
        key = (result["name"].strip().casefold(), department.casefold(), result["date"])
        result_groups.setdefault(key, {
            "scores": [], "name": result["name"], "department": department,
            "date": result["date"],
        })["scores"].append(float(result["score"]))

    for key, result in result_groups.items():
        if key not in rows_by_key:
            scores = result["scores"]
            rows_by_key[key] = {
                "name": result["name"],
                "department": result["department"],
                "date": result["date"],
                "avg_score": round(sum(scores) / len(scores), 1),
                "status_label": "Completed",
            }

    # A Testmoz link is itself an assessment scheduled for this college.  It
    # must be visible to Transit Admin before score rows are uploaded.
    listed_titles = {row["name"].strip().casefold() for row in rows_by_key.values()}
    for test in college.online_tests.filter(external_url__gt=""):
        if test.title.strip().casefold() in listed_titles:
            continue
        rows_by_key[(test.title.strip().casefold(), "", test.opens_at.date())] = {
            "name": test.title,
            "department": "All Departments",
            "date": timezone.localtime(test.opens_at).date(),
            "avg_score": None,
            "status_label": "Scheduled",
        }

    return sorted(rows_by_key.values(), key=lambda row: row["date"], reverse=True)


def _department_sort_key(name):
    normalized = _canonical_department_name(name)
    try:
        return (0, PREFERRED_DEPARTMENT_ORDER.index(normalized))
    except ValueError:
        return (1, normalized.casefold())


def _semester_sort_key(label):
    normalized = (label or "").strip().casefold()
    if normalized.startswith("semester "):
        try:
            return (0, int(normalized.removeprefix("semester ").strip()))
        except ValueError:
            pass
    if normalized == "odd semester":
        return (1, 1)
    if normalized == "even semester":
        return (1, 2)
    return (2, normalized)


def _semester_options():
    options = {f"Semester {number}" for number in range(1, 9)}
    options.update({"Odd Semester", "Even Semester"})
    options.update(value.strip() for value in CollegeProfile.objects.values_list("semester_label", flat=True) if value and value.strip() and value.strip() != "Current Semester")
    return sorted(options, key=str.casefold)


def _semester_matches(value, selected, college_semester=""):
    if not selected:
        return True
    effective = (value or "").strip()
    if not effective or effective.casefold() == "current semester":
        effective = (college_semester or "").strip()
    return effective.casefold() == selected.casefold()


def _department_code_for_name(name):
    canonical = _canonical_department_name(name)
    aliases = DEPARTMENT_ALIASES.get(canonical, set())
    for alias in sorted(aliases, key=lambda value: (len(value), value)):
        if alias.isupper():
            return alias
    letters = "".join(ch for ch in canonical if ch.isalpha())[:4].upper()
    return letters or "GEN"


def _student_identity_key(name, department=""):
    """Return a stable key used to avoid showing the same student twice."""
    normalized_name = " ".join((name or "").split()).casefold()
    normalized_department = _canonical_department_name(department).casefold()
    return normalized_name, normalized_department


def _dedupe_student_rows(rows):
    """Keep the first row for each student identity across legacy data sources."""
    unique_rows = []
    seen = set()
    for row in rows:
        key = (
            (row.get("college_name") or "").strip().casefold(),
            _student_identity_key(row["name"], row["department"]),
        )
        if key in seen:
            continue
        seen.add(key)
        unique_rows.append(row)
    return unique_rows


def _college_student_accounts(profile, department_scope=""):
    """Return one live account per student identity for college-facing lists."""
    accounts = StudentProfile.objects.select_related("user").prefetch_related("assessments").filter(college=profile)
    if department_scope:
        accounts = accounts.filter(department__iexact=department_scope)

    unique_accounts = []
    seen = set()
    for student in accounts.order_by("user__first_name", "user__last_name", "user__username", "pk"):
        key = _student_identity_key(
            student.user.get_full_name() or student.user.username,
            student.department,
        )
        if key in seen:
            continue
        seen.add(key)
        unique_accounts.append(student)
    return unique_accounts


def _student_matches_academic_year(student, academic_year_scope, college_academic_year):
    """Match a student's assigned year, falling back to the college's current year."""
    if not academic_year_scope:
        return True
    effective_year = (student.academic_year or college_academic_year or "").strip()
    return effective_year == academic_year_scope


def _college_unique_student_count(profile, department_scope="", semester_scope="", academic_year_scope=""):
    """Count current student accounts and manually managed student rows.

    ``AdminStudentRecord`` is an import/audit companion to a student account,
    not an independent enrolment.  Including unmatched companion rows here
    makes a deleted student continue to contribute to dashboard totals.
    """
    keys = set()
    accounts = profile.student_accounts.select_related("user")
    manual_students = profile.students.all()
    if department_scope:
        accounts = accounts.filter(department__iexact=department_scope)
        manual_students = manual_students.filter(department__iexact=department_scope)

    for student in accounts:
        if not _semester_matches(student.semester_label, semester_scope, profile.semester_label):
            continue
        if not _student_matches_academic_year(student, academic_year_scope, profile.academic_year):
            continue
        keys.add(_student_identity_key(
            student.user.get_full_name() or student.user.username,
            student.department,
        ))
    for student in manual_students:
        if academic_year_scope and academic_year_scope != profile.academic_year:
            continue
        if semester_scope and not _semester_matches("", semester_scope, profile.semester_label):
            continue
        keys.add(_student_identity_key(student.name, student.department))
    return len(keys)


def _college_semester_summary_rows(profile, academic_year_scope=""):
    """Count students by their assigned semester without combining cohorts."""
    groups = {}
    live_student_keys = set()
    for student in profile.student_accounts.select_related("user"):
        if not _student_matches_academic_year(student, academic_year_scope, profile.academic_year):
            continue
        semester = (student.semester_label or profile.semester_label or "Unassigned").strip()
        if semester.casefold() == "current semester":
            semester = profile.semester_label or "Unassigned"
        groups.setdefault(semester, {"semester": semester, "students": 0})["students"] += 1
        live_student_keys.add(_student_identity_key(
            student.user.get_full_name() or student.user.username,
            student.department,
        ))

    # Manual entries are legacy records without a semester field, so they are
    # placed only in the college's current semester and never double-counted.
    if not academic_year_scope or academic_year_scope == profile.academic_year:
        semester = profile.semester_label or "Unassigned"
        for student in profile.students.all():
            key = _student_identity_key(student.name, student.department)
            if key in live_student_keys:
                continue
            groups.setdefault(semester, {"semester": semester, "students": 0})["students"] += 1

    return sorted(groups.values(), key=lambda group: _semester_sort_key(group["semester"]))


def _admin_student_records_by_name(profile):
    records_by_name = {}
    records = AdminStudentRecord.objects.filter(college_name__iexact=profile.college_name).order_by("pk")
    for record in records:
        record_key = record.name.strip().casefold()
        records_by_name.setdefault(record_key, []).append(record)
    return records_by_name


def _unmatched_admin_student_records(profile):
    records_by_name = _admin_student_records_by_name(profile)
    for student in profile.student_accounts.select_related("user"):
        student_name = (student.user.get_full_name() or student.user.username).strip().casefold()
        matching_records = records_by_name.get(student_name, [])
        if matching_records:
            matching_records.pop(0)
    unmatched = []
    seen = set()
    for records in records_by_name.values():
        for record in records:
            key = _student_identity_key(record.name, record.department)
            if key in seen:
                continue
            seen.add(key)
            unmatched.append(record)
    return unmatched


def _department_summary_rows(profile, semester_scope="", academic_year_scope=""):
    summary = {}
    admin_records_by_name = _admin_student_records_by_name(profile)

    include_college_defaults = (
        (not semester_scope or _semester_matches(profile.semester_label, semester_scope, profile.semester_label))
        and (not academic_year_scope or academic_year_scope == profile.academic_year)
    )
    for department in (profile.departments.all() if include_college_defaults else []):
        department_name = _canonical_department_name(department.name or department.code)
        if not department_name:
            continue
        summary[department_name] = {
            "pk": department.pk,
            "name": department_name,
            "code": department.code or _department_code_for_name(department_name),
            "total_students": department.total_students,
            "avg_performance": float(department.avg_performance or 0),
            "attendance_pct": float(department.attendance_pct or 0),
            "assessments_taken": department.assessments_taken,
            "training_hours": department.training_hours,
            "live_students": 0,
            "performance_values": [],
            "attendance_present": 0,
            "attendance_classes": 0,
            "live_training_hours": 0,
            "live_assessments": 0,
        }

    def get_entry(department_name):
        return summary.setdefault(department_name, {
            "name": department_name,
            "code": _department_code_for_name(department_name),
            "total_students": 0,
            "avg_performance": 0,
            "attendance_pct": 0,
            "assessments_taken": 0,
            "training_hours": 0,
            "live_students": 0,
            "performance_values": [],
            "attendance_present": 0,
            "attendance_classes": 0,
            "live_training_hours": 0,
            "live_assessments": 0,
        })

    live_student_keys = set()
    for student in profile.student_accounts.prefetch_related(
        "enrollments", "attendance_records", "daily_attendance", "assessments"
    ).all():
        if not _semester_matches(student.semester_label, semester_scope, profile.semester_label):
            continue
        if not _student_matches_academic_year(student, academic_year_scope, profile.academic_year):
            continue
        student_name = (student.user.get_full_name() or student.user.username).strip().casefold()
        matching_records = admin_records_by_name.get(student_name, [])
        matching_record = matching_records.pop(0) if matching_records else None
        department_name = _canonical_department_name(
            student.department or (matching_record.department if matching_record else "")
        )
        if not department_name:
            continue
        student_key = _student_identity_key(student_name, department_name)
        if student_key in live_student_keys:
            continue
        live_student_keys.add(student_key)
        entry = get_entry(department_name)
        entry["live_students"] += 1
        entry["live_training_hours"] += int(student.total_learning_hours or 0)
        enrollments = list(student.enrollments.all())
        assessment_scores = [
            assessment.score_percentage
            for assessment in student.assessments.all()
            if assessment.status == "completed" and assessment.score is not None
        ]
        if assessment_scores:
            entry["performance_values"].extend(assessment_scores)
        elif enrollments:
            entry["performance_values"].extend(float(enrollment.avg_score or 0) for enrollment in enrollments)
        elif matching_record:
            entry["performance_values"].append(float(matching_record.performance_pct or 0))
        daily_attendance = list(student.daily_attendance.all())
        if daily_attendance:
            entry["attendance_present"] += sum(record.is_present for record in daily_attendance)
            entry["attendance_classes"] += len(daily_attendance)
        else:
            for attendance in student.attendance_records.all():
                entry["attendance_present"] += attendance.present
                entry["attendance_classes"] += attendance.total_classes
        assessment_names = entry.setdefault("_assessment_names", set())
        assessment_names.update(
            assessment.name.casefold() for assessment in student.assessments.all()
        )
        entry["live_assessments"] = len(assessment_names)

    manual_student_keys = set()
    for student in profile.students.all().order_by("name", "pk"):
        if academic_year_scope and academic_year_scope != profile.academic_year:
            continue
        if semester_scope and not _semester_matches("", semester_scope, profile.semester_label):
            continue
        department_name = _canonical_department_name(student.department)
        if not department_name:
            continue
        student_key = _student_identity_key(student.name, department_name)
        if student_key in live_student_keys or student_key in manual_student_keys:
            continue
        manual_student_keys.add(student_key)
        entry = get_entry(department_name)
        entry["live_students"] += 1
        entry["performance_values"].append(float(student.avg_score or 0))
        entry["attendance_present"] += float(student.attendance_pct or 0)
        entry["attendance_classes"] += 100

    for assessment in profile.assessments.all():
        if academic_year_scope and academic_year_scope != profile.academic_year:
            continue
        if semester_scope and not _semester_matches("", semester_scope, profile.semester_label):
            continue
        department_name = _canonical_department_name(assessment.department)
        if not department_name:
            continue
        entry = get_entry(department_name)
        assessment_names = entry.setdefault("_assessment_names", set())
        assessment_names.add(assessment.name.casefold())
        entry["live_assessments"] = len(assessment_names)

    rows = []
    has_live_students = any(values["live_students"] for values in summary.values())
    for values in summary.values():
        if has_live_students:
            values["total_students"] = values["live_students"]
        if values["performance_values"]:
            values["avg_performance"] = round(sum(values["performance_values"]) / len(values["performance_values"]), 1)
        if values["attendance_classes"]:
            values["attendance_pct"] = round(values["attendance_present"] / values["attendance_classes"] * 100, 1)
        if values["live_students"]:
            values["training_hours"] = values["live_training_hours"]
        if values["live_assessments"]:
            values["assessments_taken"] = values["live_assessments"]
        # Older workspaces sometimes retained a generic Management/MANA row
        # after MBA was configured. It has no cohort of its own and otherwise
        # appears as a misleading second department beside MBA.
        if (
            values["name"] == "Management"
            and values["code"].casefold() == "mana"
            and not values["live_students"]
            and "MBA (Master of Business Administration)" in summary
        ):
            continue
        row = Department(
            pk=values.get("pk"),
            name=values["name"],
            code=values["code"],
            total_students=values["total_students"],
            avg_performance=values["avg_performance"],
            attendance_pct=values["attendance_pct"],
            assessments_taken=values["assessments_taken"],
            training_hours=values["training_hours"],
        )
        # Keep the underlying counts available for the branch-wise attendance view.
        row.attendance_present = round(values["attendance_present"])
        row.attendance_classes = round(values["attendance_classes"])
        row.attendance_absent = max(row.attendance_classes - row.attendance_present, 0)
        rows.append(row)
    return sorted(rows, key=lambda department: _department_sort_key(department.name or department.code))


@college_account_required
def college_dashboard(request):
    profile = _college_workspace(request)
    selected_semester = request.GET.get("semester", "").strip() or profile.semester_label
    selected_academic_year = request.GET.get("academic_year", "").strip() or profile.academic_year
    departments = _department_summary_rows(
        profile, selected_semester, selected_academic_year,
    )
    department_scope = _college_department_scope(request)
    if department_scope:
        departments = [d for d in departments if _canonical_department_name(d.name) == department_scope]

    tracked_students = _college_unique_student_count(
        profile, department_scope, selected_semester, selected_academic_year,
    )
    total_students = tracked_students or sum(d.total_students for d in departments)
    if departments:
        avg_performance = round(sum(float(d.avg_performance) * d.total_students for d in departments) / total_students, 1) if total_students else 0
        avg_attendance = round(sum(float(d.attendance_pct) * d.total_students for d in departments) / total_students, 1) if total_students else 0
    else:
        avg_performance, avg_attendance = 0, 0

    total_assessments = len(_scheduled_test_keys([profile.pk]))
    total_training_hours = sum(d.training_hours for d in departments)

    dist_buckets = {"Excellent (>=85%)": 0, "Good (70% - 84%)": 0, "Average (50% - 69%)": 0, "Needs Improvement (<50%)": 0}
    for d in departments:
        weight = d.total_students
        if d.avg_performance >= 85:
            dist_buckets["Excellent (>=85%)"] += weight
        elif d.avg_performance >= 70:
            dist_buckets["Good (70% - 84%)"] += weight
        elif d.avg_performance >= 50:
            dist_buckets["Average (50% - 69%)"] += weight
        else:
            dist_buckets["Needs Improvement (<50%)"] += weight

    dist_total = total_students or 1
    performance_distribution = [
        {"label": k, "count": v, "pct": round(v / dist_total * 100)} for k, v in dist_buckets.items()
    ]

    trend = profile.trend_points.all()
    trend_json = json.dumps({
        "labels": [t.month_label for t in trend],
        "values": [float(t.avg_percentage) for t in trend],
    })

    # This panel is a performance leaderboard, so rank the highest averages
    # first.  Keep the usual department ordering as a deterministic tiebreaker.
    top_departments = sorted(
        departments,
        key=lambda d: (-float(d.avg_performance or 0), _department_sort_key(d.name or d.code)),
    )[:3]
    quick_reports = profile.quick_reports.all()
    semester_summary = _college_semester_summary_rows(profile, selected_academic_year)

    context = {
        "profile": profile,
        "page_title": f"{profile.college_name} — Dashboard",
        "page_subtitle": f"Academic Year: {selected_academic_year} · {selected_semester}",
        "user_role_label": _college_role_label(request),
        **_nav_context(COLLEGE_NAV, "Dashboard", "TRANSIT NEXUS", "LEARN · ASSESS · GROW"),
        "departments": departments,
        "total_students": total_students,
        "avg_performance": avg_performance,
        "avg_attendance": avg_attendance,
        "total_assessments": total_assessments,
        "total_training_hours": total_training_hours,
        "placement_eligible": profile.placement_eligible,
        "performance_distribution": performance_distribution,
        "trend_json": trend_json,
        "top_departments": top_departments,
        "quick_reports": quick_reports,
        "semester_summary": semester_summary,
        "semester_options": _semester_options(),
        "selected_semester": selected_semester,
        "academic_year_choices": ACADEMIC_YEAR_CHOICES,
        "selected_academic_year": selected_academic_year,
        "has_dashboard_data": bool(departments),
    }
    return render(request, "portal/college_dashboard.html", context)


@login_required
def trainer_dashboard(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    batches = profile.batches.all()
    total_students = sum(b.total_students for b in batches)
    total_present = sum(b.present_count for b in batches)
    total_absent = sum(b.absent_count for b in batches)
    overall_attendance = round((total_present / (total_present + total_absent)) * 100) if (total_present + total_absent) else 0

    assessment_average = profile.assessments.aggregate(average=Avg("avg_score"))["average"]
    assessment_average = round(float(assessment_average), 1) if assessment_average is not None else None
    assessments = profile.assessments.all()[:5]
    pending_tasks = profile.pending_tasks.all()
    feedback = profile.training_feedback.select_related("student__user").all()
    feedback_count = feedback.count()
    recent_feedback = feedback[:5]
    rating_fields = (
        "content_hold", "clarity", "topic_completion", "communication",
        "objectives_followed", "organization", "doubt_clarification",
        "materials_useful", "topic_understandable", "participation_appreciation",
        "session_useful",
    )
    rating_values = {"Excellent": 100, "Good": 75, "Average": 50}
    feedback_values = [
        rating_values[getattr(item, field)]
        for item in feedback
        for field in rating_fields
    ]
    feedback_score = round(sum(feedback_values) / len(feedback_values), 1) if feedback_values else None
    overall_performance = (
        round(sum(value for value in (assessment_average, overall_attendance, feedback_score) if value is not None)
              / sum(value is not None for value in (assessment_average, overall_attendance, feedback_score)), 1)
        if any(value is not None for value in (assessment_average, feedback_score)) else overall_attendance
    )
    if overall_performance >= 85:
        performance_label = "Excellent"
    elif overall_performance >= 70:
        performance_label = "Good"
    elif overall_performance >= 50:
        performance_label = "Average"
    else:
        performance_label = "Needs Improvement"
    trend = profile.trend_points.all()
    trend_json = json.dumps({
        "labels": [t.month_label for t in trend],
        "values": [float(t.avg_percentage) for t in trend],
    })

    context = {
        "profile": profile,
        "page_title": f"Good Morning, {profile.user.first_name}!",
        "page_subtitle": "Here's what's happening with your batches",
        "user_role_label": "Trainer",
        **_nav_context(TRAINER_NAV, "Dashboard", "TRANSIT NEXUS", "LEARN · ASSESS · GROW"),
        "batches": batches,
        "total_batches": batches.count(),
        "total_students": total_students,
        "overall_attendance": overall_attendance,
        "total_present": total_present,
        "total_absent": total_absent,
        "assessments": assessments,
        "assessment_average": assessment_average,
        "pending_tasks": pending_tasks,
        "recent_feedback": recent_feedback,
        "feedback_count": feedback_count,
        "feedback_score": feedback_score,
        "overall_performance": overall_performance,
        "performance_label": performance_label,
        "trend_json": trend_json,
    }
    return render(request, "portal/trainer_dashboard.html", context)


@login_required
def company_dashboard(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    candidates = profile.candidates.all()
    interviews = profile.interviews.all()

    stage_counts = {
        "Scheduled": interviews.filter(status="scheduled").count(),
        "In Progress": interviews.filter(status="in_progress").count(),
        "Completed": interviews.filter(status="completed").count(),
        "Cancelled": interviews.filter(status="cancelled").count(),
    }
    total_interviews = interviews.count()

    top_candidates = sorted(candidates, key=lambda c: -c.overall_score)[:5]

    context = {
        "profile": profile,
        "page_title": f"Welcome, {profile.company_name}",
        "page_subtitle": "Track your hiring pipeline",
        "user_role_label": "Company / HR",
        **_nav_context(COMPANY_NAV, "Dashboard", "TRANSIT NEXUS", "LEARN · ASSESS · GROW"),
        "total_drives": profile.total_drives,
        "shortlisted": candidates.count(),
        "total_interviews": total_interviews,
        "hired": profile.hired,
        "candidates": candidates,
        "top_candidates": top_candidates,
        "upcoming_interviews": interviews.filter(status="scheduled")[:5],
        "stage_counts": stage_counts,
    }
    return render(request, "portal/company_dashboard.html", context)


# =========================================================
# ADMIN — sub-pages
# =========================================================

@platform_admin_required
def admin_colleges(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    partner_by_name = {college.name.casefold(): college for college in PartnerCollege.objects.all()}
    colleges = []
    profiles = CollegeProfile.objects.select_related("user").filter(
        user__admin_profile__isnull=True,
        user__is_staff=False,
        workspace__isnull=True,
        account_role="college_admin",
    )
    for college in profiles:
        partner = partner_by_name.get(college.college_name.casefold())
        colleges.append({
            "profile": college,
            "name": college.college_name,
            "location": college.location,
            "students_count": _college_unique_student_count(college),
            "active_programs": college.programs.filter(status="active").count(),
            "pending_payment": partner.pending_payment if partner else 0,
            "status": partner.status if partner else "active",
        })
    ctx = _page_ctx(profile, ADMIN_NAV, "Colleges", "Colleges",
                    f"{len(colleges)} college workspaces", "Platform Admin",
                    colleges=colleges)
    return render(request, "portal/admin_colleges.html", ctx)


@platform_admin_required
def admin_college_detail(request, college_id):
    admin_profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    college = get_object_or_404(
        CollegeProfile.objects.select_related("user").filter(
            user__admin_profile__isnull=True,
            user__is_staff=False,
            workspace__isnull=True,
            account_role="college_admin",
        ),
        pk=college_id,
    )
    entry_forms = {
        "add_student": (CollegeStudentForm, "students", "Student"),
        "add_program": (CollegeProgramForm, "programs", "Training program"),
        "add_assessment": (CollegeAssessmentForm, "assessments", "Assessment"),
        "add_department": (DepartmentAttendanceForm, "attendance", "Department attendance"),
        "add_payment": (CollegeInvoiceForm, "payments", "Invoice"),
        "add_placement": (PlacementRecordForm, "placements", "Placement"),
        "add_syllabus": (SyllabusCoverageForm, "syllabus", "Syllabus coverage"),
        "add_report": (CollegeQuickReportForm, "reports", "Report"),
    }
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "delete_college":
            college_name = college.college_name
            workspace_users = list(
                User.objects.filter(
                    Q(pk=college.user_id) | Q(college_profile__workspace=college)
                ).distinct()
            )
            with transaction.atomic():
                # These older admin records use the college name instead of a
                # foreign key, so clean them up along with the workspace.
                PartnerCollege.objects.filter(name__iexact=college_name).delete()
                for model in (
                    SupportTicket, AdminProject, SyllabusUpdate,
                    AdminScheduleItem, AdminStudentRecord, AdminAttendanceSummary,
                    AdminInvoice,
                ):
                    model.objects.filter(college_name__iexact=college_name).delete()
                college.delete()
                for user in workspace_users:
                    user.delete()
            messages.success(request, f"College '{college_name}' and its data were deleted.")
            return redirect("admin_colleges")
        if action == "toggle_attendance":
            department = college.departments.filter(pk=request.POST.get("department_id", "")).first()
            enabled_value = request.POST.get("enabled", "")
            if department is None or enabled_value not in {"0", "1"}:
                messages.error(request, "Choose a valid department attendance setting.")
            else:
                department.attendance_enabled = enabled_value == "1"
                department.save(update_fields=["attendance_enabled"])
                messages.success(request, f"Attendance tracking {'enabled' if department.attendance_enabled else 'disabled'} for {department.name}.")
            return redirect(f"{reverse('admin_college_detail', args=[college.pk])}#attendance")
        if action in entry_forms:
            form_class, section, record_label = entry_forms[action]
            form = form_class(request.POST)
            if form.is_valid():
                record = form.save(commit=False)
                if isinstance(record, AdminInvoice):
                    record.college_name = college.college_name
                else:
                    record.college = college
                record.save()
                messages.success(request, f"{record_label} saved for {college.college_name}.")
            else:
                for field_name, errors in form.errors.items():
                    field_label = form.fields[field_name].label or field_name
                    for error in errors:
                        messages.error(request, f"{field_label}: {error}")
            return redirect(f"{reverse('admin_college_detail', args=[college.pk])}#{section}")

    partner = PartnerCollege.objects.filter(name__iexact=college.college_name).first()
    manual_students = college.students.all()
    student_accounts = college.student_accounts.select_related("user").prefetch_related(
        "enrollments", "attendance_records", "daily_attendance", "assessments"
    )
    imported_student_records = _admin_student_records_by_name(college)
    students = []
    for student in manual_students:
        students.append({
            "name": student.name,
            "department": _canonical_department_name(student.department) or "Unassigned",
            "semester": college.semester_label or "Unassigned",
            "avg_score": student.avg_score,
            "attendance_pct": student.attendance_pct,
            "is_account": False,
        })
    for account in student_accounts:
        display_name = account.user.get_full_name() or account.user.username
        matching_records = imported_student_records.get(display_name.strip().casefold(), [])
        imported_record = matching_records.pop(0) if matching_records else None
        enrollments = list(account.enrollments.all())
        assessment_scores = [
            assessment.score_percentage
            for assessment in account.assessments.all()
            if assessment.status == "completed" and assessment.score is not None
        ]
        attendance_rows = list(account.attendance_records.all())
        daily_attendance = list(account.daily_attendance.all())
        semester = account.semester_label
        if not semester or semester == "Current Semester":
            semester = college.semester_label
        students.append({
            "name": display_name,
            "department": _canonical_department_name(
                account.department or (imported_record.department if imported_record else "")
            ) or "Unassigned",
            "semester": semester or "Unassigned",
            "avg_score": (
                round(sum(assessment_scores) / len(assessment_scores), 1)
                if assessment_scores else (
                round(sum(float(item.avg_score or 0) for item in enrollments) / len(enrollments), 1)
                if enrollments else (imported_record.performance_pct if imported_record else None))
            ),
            "attendance_pct": (
                round(sum(record.is_present for record in daily_attendance) / len(daily_attendance) * 100, 1)
                if daily_attendance else (
                    round(sum(item.percentage for item in attendance_rows) / len(attendance_rows), 1)
                    if attendance_rows else None
                )
            ),
            "is_account": True,
        })
    for records in imported_student_records.values():
        for record in records:
            students.append({
                "name": record.name,
                "department": _canonical_department_name(record.department) or "Unassigned",
                "semester": college.semester_label or "Unassigned",
                "avg_score": record.performance_pct,
                "attendance_pct": None,
                "is_account": False,
            })
    students = _dedupe_student_rows(students)
    students.sort(key=lambda row: (
        _department_sort_key(row["department"]),
        _semester_sort_key(row["semester"]),
        row["name"].casefold(),
    ))
    student_groups = []
    for student in students:
        group_key = (student["department"], student["semester"])
        if not student_groups or student_groups[-1]["key"] != group_key:
            student_groups.append({
                "key": group_key,
                "department": student["department"],
                "semester": student["semester"],
                "students": [],
            })
        student_groups[-1]["students"].append(student)
    programs = college.programs.all()
    assessments = _college_assessment_rows(college)
    departments = college.departments.all()
    placements = college.placements.all()
    faculty = college.faculty.all()
    syllabus_coverage = college.syllabus_coverage.all()
    invoices = AdminInvoice.objects.filter(college_name__iexact=college.college_name)
    reports = college.quick_reports.all()
    total_pending = partner.pending_payment if partner else sum(
        invoice.amount for invoice in invoices if invoice.status in {"due", "overdue"}
    )
    ctx = _page_ctx(
        admin_profile, ADMIN_NAV, "Colleges", college.college_name,
        f"{college.location} · College workspace", "Platform Admin",
        college=college, students=students, student_groups=student_groups,
        programs=programs, assessments=assessments,
        departments=departments, placements=placements, faculty=faculty,
        syllabus_coverage=syllabus_coverage, invoices=invoices, reports=reports,
        student_form=CollegeStudentForm(), program_form=CollegeProgramForm(),
        assessment_form=CollegeAssessmentForm(), attendance_form=DepartmentAttendanceForm(),
        payment_form=CollegeInvoiceForm(), placement_form=PlacementRecordForm(),
        syllabus_form=SyllabusCoverageForm(), report_form=CollegeQuickReportForm(),
        total_students=len(students), total_programs=programs.count(),
        total_assessments=len(_scheduled_test_keys([college.pk])), total_faculty=faculty.count(),
        total_placed=sum(item.students_placed for item in placements),
        total_pending_payment=total_pending,
    )
    return render(request, "portal/admin_college_detail.html", ctx)


@platform_admin_required
def admin_trainers(request):
    admin_profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "") or _generate_temporary_password()
        email = request.POST.get("email", "").strip()
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        phone = request.POST.get("phone", "").strip()
        domain = request.POST.get("domain", "").strip()
        college_id = request.POST.get("college", "").strip()
        if not username or not first_name or not email or not domain:
            messages.error(request, "Username, name, email, and domain are required.")
        elif not TEMPORARY_PASSWORD_MIN_LENGTH <= len(password) <= TEMPORARY_PASSWORD_MAX_LENGTH:
            messages.error(request, "Temporary passwords must be 4 or 5 characters.")
        elif User.objects.filter(username=username).exists():
            messages.error(request, f"Username '{username}' is already in use.")
        elif User.objects.filter(email__iexact=email).exists():
            messages.error(request, f"Email '{email}' is already in use.")
        elif college_id and not CollegeProfile.objects.filter(pk=college_id).exists():
            messages.error(request, "Choose a valid college.")
        else:
            with transaction.atomic():
                user = User.objects.create_user(
                    username=username, password=password, email=email,
                    first_name=first_name, last_name=last_name, is_active=True,
                )
                college = CollegeProfile.objects.filter(pk=college_id).first() if college_id else None
                TrainerProfile.objects.create(user=user, college=college, domain=domain, phone=phone)
            portal_url = request.build_absolute_uri(reverse("login"))
            send_mail(
                subject="Your Transit Nexus trainer portal access",
                message=(
                    f"Hello {user.get_full_name() or user.username},\n\n"
                    "Your Transit Nexus trainer account is ready.\n\n"
                    f"Portal: {portal_url}\nTrainer ID: {user.username}\n"
                    f"Temporary password: {password}\n\nKeep these credentials private."
                ),
                from_email=None,
                recipient_list=[user.email],
                fail_silently=True,
            )
            response = HttpResponse(
                _student_credentials_pdf(
                    student=user,
                    college_name=college.college_name if college else "Transit Nexus",
                    portal_url=portal_url,
                    temporary_password=password,
                    account_type="trainer",
                ),
                content_type="application/pdf",
            )
            response["Content-Disposition"] = f'attachment; filename="transit-nexus-{user.username}-trainer-credentials.pdf"'
            return response

    trainers = TrainerProfile.objects.select_related("user", "college").order_by(
        "user__first_name", "user__last_name", "user__username"
    )
    ctx = _page_ctx(
        admin_profile, ADMIN_NAV, "Trainers", "Trainer Directory",
        f"{trainers.count()} trainers", "Platform Admin",
        trainers=trainers, colleges=CollegeProfile.objects.order_by("college_name"),
    )
    return render(request, "portal/admin_trainers.html", ctx)


@platform_admin_required
def admin_students(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    student_rows = []
    colleges = CollegeProfile.objects.order_by("college_name")
    for college in colleges:
        records_by_name = _admin_student_records_by_name(college)
        for student in college.student_accounts.select_related("user").prefetch_related(
            "enrollments", "attendance_records", "daily_attendance", "assessments"
        ):
            name = student.user.get_full_name() or student.user.username
            matching_records = records_by_name.get(name.strip().casefold(), [])
            matching_record = matching_records.pop(0) if matching_records else None
            enrollments = list(student.enrollments.all())
            assessment_scores = [
                assessment.score_percentage
                for assessment in student.assessments.all()
                if assessment.status == "completed" and assessment.score is not None
            ]
            attendance_rows = list(student.attendance_records.all())
            daily_attendance = list(student.daily_attendance.all())
            semester = student.semester_label
            if not semester or semester == "Current Semester":
                semester = college.semester_label
            student_rows.append({
                "name": name,
                "college_name": college.college_name,
                "academic_year": college.academic_year,
                "department": _canonical_department_name(
                    student.department or (matching_record.department if matching_record else "")
                ) or "Unassigned",
                "semester": semester or "Unassigned",
                "performance_pct": (
                    round(sum(assessment_scores) / len(assessment_scores), 1)
                    if assessment_scores else (
                    round(sum(float(e.avg_score or 0) for e in enrollments) / len(enrollments), 1)
                    if enrollments else (matching_record.performance_pct if matching_record else None))
                ),
                "attendance_pct": (
                    round(sum(record.is_present for record in daily_attendance) / len(daily_attendance) * 100, 1)
                    if daily_attendance else (
                        round(sum(row.percentage for row in attendance_rows) / len(attendance_rows), 1)
                        if attendance_rows else None
                    )
                ),
                "status": "Active" if student.user.is_active else "Pending",
                "has_account": True,
            })
        for records in records_by_name.values():
            for record in records:
                student_rows.append({
                    "name": record.name,
                    "college_name": college.college_name,
                    "academic_year": college.academic_year,
                    "department": _canonical_department_name(record.department) or "Unassigned",
                    "semester": college.semester_label or "Unassigned",
                    "performance_pct": record.performance_pct,
                    "attendance_pct": None,
                    "status": record.status,
                    "has_account": False,
                })
        for student in college.students.all():
            student_rows.append({
                "name": student.name,
                "college_name": college.college_name,
                "academic_year": college.academic_year,
                "department": _canonical_department_name(student.department) or "Unassigned",
                "semester": college.semester_label or "Unassigned",
                "performance_pct": student.avg_score,
                "attendance_pct": student.attendance_pct,
                "status": "Active",
                "has_account": False,
            })
    student_rows = _dedupe_student_rows(student_rows)
    student_rows.sort(key=lambda row: (
        row["college_name"].casefold(), _department_sort_key(row["department"]),
        _semester_sort_key(row["semester"]), row["name"].casefold(),
    ))
    student_groups = []
    for row in student_rows:
        key = (row["college_name"], row["department"], row["semester"])
        if not student_groups or student_groups[-1]["key"] != key:
            student_groups.append({
                "key": key,
                "college_name": row["college_name"],
                "academic_year": row["academic_year"],
                "department": row["department"],
                "semester": row["semester"],
                "students": [],
            })
        student_groups[-1]["students"].append(row)
    ctx = _page_ctx(profile, ADMIN_NAV, "Students Management", "Students Management",
                    f"{len(student_rows)} students across the platform", "Super Admin",
                    students=student_rows, student_groups=student_groups)
    return render(request, "portal/admin_students.html", ctx)


@platform_admin_required
def admin_programs(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    programs = TopProgram.objects.all()
    ctx = _page_ctx(profile, ADMIN_NAV, "Training Programs", "Training Programs",
                    f"{programs.count()} programs running", "Super Admin", programs=programs)
    return render(request, "portal/admin_programs.html", ctx)


@platform_admin_required
def admin_assessments(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    if request.method == "POST" and request.FILES.get("file"):
        return _import_testmoz_results(request, request.FILES["file"])
    items = AdminScheduleItem.objects.filter(kind="assessment")
    online_tests = OnlineTest.objects.filter(external_url__gt="").select_related("college", "trainer__user")
    ctx = _page_ctx(profile, ADMIN_NAV, "Assessments", "Assessments",
                    f"{items.count() + online_tests.count()} assessments scheduled platform-wide", "Super Admin",
                    items=items, online_tests=online_tests)
    return render(request, "portal/admin_assessments.html", ctx)


def _sync_college_assessment_summary(student, assessment_name, department, subject, result_date):
    """Mirror a student result into the college/platform assessment summary."""
    del subject  # CollegeAssessment stores one average per assessment, not per subject.
    department_name = _canonical_department_name(department) or department.strip()
    results = Assessment.objects.filter(
        student__college=student.college,
        student__department=student.department,
        name=assessment_name,
        date=result_date,
    )
    scored_results = [result.score_percentage for result in results.filter(score__isnull=False)]
    average = round(sum(scored_results) / len(scored_results), 1) if scored_results else None
    CollegeAssessment.objects.update_or_create(
        college=student.college,
        name=assessment_name,
        department=department_name,
        date=result_date,
        defaults={
            "avg_score": average,
            "status": "completed" if results.filter(status="completed").exists() else "scheduled",
        },
    )


def _import_testmoz_results(request, uploaded):
    """Import Testmoz scores into student dashboards and trainer summaries."""
    required = {"student_id", "college_name", "department", "semester", "test_name", "subject", "score", "date"}
    try:
        raw_headers, spreadsheet_rows = _spreadsheet_rows(uploaded)
        headers = [str(header or "").strip().lower() for header in raw_headers]
        missing = sorted(required - set(headers))
        if missing:
            raise ValueError("Missing required columns: " + ", ".join(missing))

        prepared = []
        errors = []
        seen = set()
        for row_number, raw_row in enumerate(spreadsheet_rows, start=2):
            row = {(key or "").strip().lower(): _cell_text(value) for key, value in raw_row.items() if key is not None}
            if not any(row.values()):
                continue
            student = StudentProfile.objects.select_related("user", "college").filter(
                user__username__iexact=row.get("student_id", ""),
                college__college_name__iexact=row.get("college_name", ""),
            ).first()
            if student is None:
                errors.append(f"Row {row_number}: student ID and college do not match an account.")
                continue
            if _canonical_department_name(student.department) != _canonical_department_name(row["department"]):
                errors.append(f"Row {row_number}: department does not match {student.user.username}.")
            expected_semester = (student.semester_label or student.college.semester_label or "").strip()
            if expected_semester == "Current Semester":
                expected_semester = student.college.semester_label
            if row["semester"].casefold() != expected_semester.casefold():
                errors.append(f"Row {row_number}: semester does not match {student.user.username}.")
            test = OnlineTest.objects.filter(
                college=student.college, title__iexact=row["test_name"], external_url__gt="",
            ).select_related("trainer").first()
            if test is None:
                errors.append(f"Row {row_number}: Testmoz test '{row['test_name']}' was not scheduled for this college.")
                continue
            try:
                score = float(row["score"])
                total_marks = int(row.get("total_marks", "100") or 100)
                if not 0 <= score <= total_marks or total_marks <= 0:
                    raise ValueError
                result_date = datetime.strptime(row["date"][:10], "%Y-%m-%d").date()
            except ValueError:
                errors.append(f"Row {row_number}: score must be between 0 and total_marks, and date must use YYYY-MM-DD.")
                continue
            status = row.get("status", "completed").casefold() or "completed"
            if status not in {"completed", "pending"}:
                errors.append(f"Row {row_number}: status must be completed or pending.")
                continue
            key = (student.pk, test.pk, row["subject"].casefold(), result_date)
            if key in seen:
                errors.append(f"Row {row_number}: duplicate student/test result.")
            seen.add(key)
            prepared.append((student, test, row, score, total_marks, result_date, status))

        if errors:
            for error in errors[:30]:
                messages.error(request, error)
            return redirect("admin_assessments")
        if not prepared:
            messages.error(request, "The file contains no valid Testmoz result rows.")
            return redirect("admin_assessments")

        with transaction.atomic():
            trainer_scores = {}
            for student, test, row, score, total_marks, result_date, status in prepared:
                Assessment.objects.update_or_create(
                    student=student, name=row["test_name"], subject=row["subject"], date=result_date,
                    defaults={"score": score, "total_marks": total_marks, "status": status},
                )
                _sync_college_assessment_summary(
                    student, row["test_name"], row["department"], row["subject"], result_date,
                )
                if test.trainer_id:
                    trainer_scores.setdefault((test.trainer_id, test.title, result_date), []).append(score / total_marks * 100)
            for (trainer_id, test_name, result_date), scores in trainer_scores.items():
                TrainerAssessment.objects.update_or_create(
                    trainer_id=trainer_id, name=test_name, date=result_date,
                    defaults={"avg_score": round(sum(scores) / len(scores), 1)},
                )
        messages.success(request, f"Imported {len(prepared)} Testmoz result(s). Student and trainer dashboards are updated.")
    except (UnicodeDecodeError, csv.Error, ValueError, KeyError, ImportError) as error:
        messages.error(request, str(error) or "Could not read the Testmoz result file.")
    return redirect("admin_assessments")


@platform_admin_required
def admin_interviews(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    items = AdminScheduleItem.objects.filter(kind="interview")
    ctx = _page_ctx(profile, ADMIN_NAV, "Interviews", "Interviews",
                    f"{items.count()} interview drives scheduled", "Super Admin", items=items)
    return render(request, "portal/admin_interviews.html", ctx)


@platform_admin_required
def admin_projects(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    projects = AdminProject.objects.all()
    ctx = _page_ctx(profile, ADMIN_NAV, "Projects", "Projects",
                    f"{projects.count()} projects across all colleges", "Super Admin", projects=projects)
    return render(request, "portal/admin_projects.html", ctx)


@platform_admin_required
def admin_syllabus(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    updates = SyllabusUpdate.objects.all()
    ctx = _page_ctx(profile, ADMIN_NAV, "Syllabus Management", "Syllabus Management",
                    f"{updates.count()} recent updates", "Super Admin", updates=updates)
    return render(request, "portal/admin_syllabus.html", ctx)


@platform_admin_required
def admin_schedules(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    items = AdminScheduleItem.objects.all()
    ctx = _page_ctx(profile, ADMIN_NAV, "Schedules", "Schedules",
                    "All assessments & interviews across the platform", "Super Admin", items=items)
    return render(request, "portal/admin_schedules.html", ctx)


@platform_admin_required
def admin_attendance(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    summaries = AdminAttendanceSummary.objects.all()
    avg_pct = round(sum(float(s.attendance_pct) for s in summaries) / len(summaries), 1) if summaries else 0
    ctx = _page_ctx(profile, ADMIN_NAV, "Attendance", "Attendance",
                    "Attendance summary across all colleges", "Super Admin",
                    summaries=summaries, avg_pct=avg_pct)
    return render(request, "portal/admin_attendance.html", ctx)


@platform_admin_required
def admin_payments(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    invoices = AdminInvoice.objects.all()
    total_paid = sum(float(i.amount) for i in invoices if i.status == "paid")
    total_due = sum(float(i.amount) for i in invoices if i.status in ("due", "overdue"))
    ctx = _page_ctx(profile, ADMIN_NAV, "Payments & Invoices", "Payments & Invoices",
                    "Track invoices across every partner college", "Super Admin",
                    invoices=invoices, total_paid=round(total_paid), total_due=round(total_due))
    return render(request, "portal/admin_payments.html", ctx)


@platform_admin_required
def admin_reports(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    ctx = _page_ctx(profile, ADMIN_NAV, "Reports & Analytics", "Reports & Analytics",
                    "Platform-wide reports", "Super Admin")
    return render(request, "portal/admin_reports.html", ctx)


@platform_admin_required
def admin_support(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    tickets = SupportTicket.objects.all()
    ctx = _page_ctx(profile, ADMIN_NAV, "Support & Issues", "Support & Issues",
                    f"{tickets.exclude(status='Resolved').count()} open tickets", "Super Admin", tickets=tickets)
    return render(request, "portal/admin_support.html", ctx)


@platform_admin_required
def admin_users(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    if request.method == "POST" and request.user.is_staff:
        if request.POST.get("action") == "approve_pending":
            pending_users = User.objects.filter(is_active=False).exclude(pk=request.user.pk)
            approved_count = pending_users.update(is_active=True)
            messages.success(request, f"Approved {approved_count} pending account(s).")
            return redirect("admin_users")
        if request.POST.get("action") == "create":
            username = request.POST.get("username", "").strip()
            password = request.POST.get("password", "")
            role = request.POST.get("role", "student")
            college_name = request.POST.get("college_name", "").strip()
            if not username or not password:
                messages.error(request, "Username and password are required.")
            elif not TEMPORARY_PASSWORD_MIN_LENGTH <= len(password) <= TEMPORARY_PASSWORD_MAX_LENGTH:
                messages.error(request, "Temporary passwords must be 4 or 5 characters.")
            elif role == "college" and not college_name:
                messages.error(request, "College name is required for a College account.")
            elif role == "college" and CollegeProfile.objects.filter(college_name__iexact=college_name, workspace__isnull=True).exists():
                messages.error(request, "A college account with that college name already exists.")
            elif role in {"student", "trainer", "principal", "placement", "hod"} and not college_name:
                messages.error(request, "College name is required for a Student or Trainer account.")
            elif role == "student" and not request.POST.get("department", "").strip():
                messages.error(request, "Department is required for a Student account.")
            elif role == "student" and not CollegeProfile.objects.filter(college_name__iexact=college_name).exists():
                messages.error(request, "Create the college account before creating its student accounts.")
            elif role == "student":
                department = request.POST.get("department", "").strip()
                canonical_department = _canonical_department_name(department)
                allowed_departments = set(PREFERRED_DEPARTMENT_ORDER)
                if canonical_department not in allowed_departments:
                    messages.error(request, "Choose a valid department for the student account.")
                    return redirect("admin_users")
            elif role in {"trainer", "principal", "placement", "hod"} and not CollegeProfile.objects.filter(college_name__iexact=college_name, workspace__isnull=True).exists():
                messages.error(request, "Create the college account before creating its trainer accounts.")
            elif role == "hod" and not request.POST.get("department", "").strip():
                messages.error(request, "Department is required for an HOD account.")
            elif User.objects.filter(username=username).exists():
                messages.error(request, f"Username '{username}' already exists.")
            else:
                student_college = CollegeProfile.objects.filter(college_name__iexact=college_name, workspace__isnull=True).first() if role == "student" else None
                trainer_college = CollegeProfile.objects.filter(college_name__iexact=college_name, workspace__isnull=True).first() if role == "trainer" else None
                student_department = canonical_department if role == "student" else ""
                user = User.objects.create_user(
                    username=username,
                    password=password,
                    first_name=request.POST.get("first_name", "").strip(),
                    last_name=request.POST.get("last_name", "").strip(),
                    email=request.POST.get("email", "").strip(),
                    is_active=False,
                )
                if role == "owner":
                    user.is_staff = True
                    user.is_superuser = True
                    user.save(update_fields=["is_staff", "is_superuser"])
                    AdminProfile.objects.create(user=user)
                elif role == "college":
                    college_location = request.POST.get("college_location", "").strip()
                    academic_year = request.POST.get("academic_year", "").strip()
                    valid_years = {value for value, _ in ACADEMIC_YEAR_CHOICES}
                    CollegeProfile.objects.create(
                        user=user,
                        college_name=college_name,
                        location=college_location or "Not specified",
                        academic_year=academic_year if academic_year in valid_years else "2024-26",
                        semester_label="Odd Semester" if academic_year == "2025-27" else "Even Semester",
                    )
                    PartnerCollege.objects.get_or_create(name=college_name)
                elif role == "trainer":
                    TrainerProfile.objects.create(user=user, college=trainer_college)
                elif role in {"principal", "placement", "hod"}:
                    college = CollegeProfile.objects.filter(
                        college_name__iexact=college_name, workspace__isnull=True,
                    ).first()
                    CollegeProfile.objects.create(
                        user=user,
                        workspace=college,
                        account_role=role,
                        department_scope=request.POST.get("department", "").strip() if role == "hod" else "",
                        college_name=college.college_name,
                        location=college.location,
                        academic_year=college.academic_year,
                        semester_label=college.semester_label,
                    )
                elif role == "company":
                    CompanyProfile.objects.create(user=user, company_name=user.get_full_name() or username)
                elif role == "student":
                    StudentProfile.objects.create(
                        user=user,
                        college=student_college,
                        department=student_department,
                        phone=request.POST.get("phone", "").strip(),
                        academic_year=student_college.academic_year if student_college else "",
                    )
                    AdminStudentRecord.objects.create(
                        name=user.get_full_name() or user.username,
                        college_name=college_name,
                        department=student_department,
                        status="Pending",
                    )
                messages.success(request, f"{role.title()} account created as Pending.")
            return redirect("admin_users")

        user_id = request.POST.get("user_id")
        target = User.objects.filter(pk=user_id).first()
        if target is None:
            messages.error(request, "That account no longer exists.")
        elif target == request.user:
            messages.error(request, "You cannot change or delete your own administrator account.")
        elif request.POST.get("action") == "delete":
            username = target.username
            target.delete()
            messages.success(request, f"Account '{username}' deleted.")
        else:
            target.is_active = request.POST.get("action") == "approve"
            target.save(update_fields=["is_active"])
            status = "approved" if target.is_active else "disabled"
            messages.success(request, f"Account '{target.username}' {status}.")
        return redirect("admin_users")

    selected_college = request.GET.get("college_filter", "").strip()
    selected_role_tab = request.GET.get("role_tab", "all").strip().lower()
    college_options = list(CollegeProfile.objects.order_by("college_name").values_list("college_name", flat=True).distinct())
    department_options = PREFERRED_DEPARTMENT_ORDER
    users = User.objects.all().order_by("username")
    rows = []
    for u in users:
        if hasattr(u, "admin_profile"):
            role = "Super Admin"
            normalized_role = "admin"
        elif hasattr(u, "college_profile"):
            role = dict(CollegeProfile.ACCOUNT_ROLE_CHOICES).get(
                u.college_profile.account_role, "College Admin"
            )
            normalized_role = "college"
        elif hasattr(u, "trainer_profile"):
            role = "Trainer"
            normalized_role = "trainer"
        elif hasattr(u, "company_profile"):
            role = "Company / HR"
            normalized_role = "company"
        elif hasattr(u, "profile"):
            role = "Student"
            normalized_role = "student"
        else:
            role = "Unassigned"
            normalized_role = "all"

        if selected_role_tab != "all" and normalized_role != selected_role_tab:
            continue

        if selected_college:
            if role == "Student":
                student_profile = getattr(u, "profile", None)
                if not student_profile or not student_profile.college or student_profile.college.college_name != selected_college:
                    continue
            elif hasattr(u, "college_profile"):
                college_profile = u.college_profile
                college_workspace = college_profile.workspace or college_profile
                if college_workspace.college_name != selected_college:
                    continue
            else:
                continue

        rows.append({"user": u, "role": role})

    total_accounts = len(rows)
    student_accounts = sum(1 for row in rows if row["role"] == "Student")
    college_accounts = sum(1 for row in rows if row["role"] == "College Admin")
    pending_accounts = sum(1 for row in rows if not row["user"].is_active)

    ctx = _page_ctx(profile, ADMIN_NAV, "Users & Roles", "Users & Roles",
                    f"{total_accounts} total accounts", "Super Admin",
                    rows=rows, college_options=college_options, department_options=department_options,
                    academic_year_choices=ACADEMIC_YEAR_CHOICES,
                    selected_college=selected_college, selected_role_tab=selected_role_tab,
                    total_accounts=total_accounts, student_accounts=student_accounts,
                    college_accounts=college_accounts, pending_accounts=pending_accounts)
    return render(request, "portal/admin_users.html", ctx)


@platform_admin_required
def bulk_import(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    templates = {
        "students": ["username", "password", "first_name", "last_name", "email", "phone", "college_name", "department"],
        "colleges": ["username", "password", "first_name", "last_name", "email", "college_name", "location"],
        "trainers": ["username", "password", "first_name", "last_name", "email"],
        "companies": ["username", "password", "first_name", "last_name", "email", "company_name"],
    }
    ctx = _page_ctx(profile, ADMIN_NAV, "Bulk Import", "Bulk Import",
                    "Import accounts and profile records from CSV files", "Super Admin")

    requested_template = request.GET.get("template")
    if requested_template in templates:
        response = HttpResponse(",".join(templates[requested_template]) + "\n", content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="{requested_template}_template.csv"'
        return response

    errors = []
    if request.method == "POST":
        role = request.POST.get("role", "").strip().lower()
        uploaded = request.FILES.get("file")
        if role not in templates:
            errors.append("Choose a valid account type.")
        elif not uploaded:
            errors.append("Choose a CSV or Excel file to import.")
        elif uploaded.size > 5 * 1024 * 1024:
            errors.append("The CSV file must be 5 MB or smaller.")
        else:
            try:
                raw_headers, spreadsheet_rows = _spreadsheet_rows(uploaded)
                headers = [str(header or "").strip().lower() for header in raw_headers]
                required = {"username", "password"}
                if role == "students":
                    required = {"first_name", "email", "college_name", "department"}
                elif role == "colleges":
                    required.add("college_name")
                if role == "companies":
                    required.add("company_name")
                missing = sorted(required - set(headers))
                if missing:
                    errors.append("Missing required columns: " + ", ".join(missing))
                else:
                    rows = []
                    seen_usernames = set()
                    # A college can have several role accounts (principal, HOD,
                    # placement, etc.) that share its displayed name.  Students
                    # must always belong to the one top-level workspace, rather
                    # than looking up a CollegeProfile by name during saving.
                    college_workspaces = {}
                    existing_usernames = {
                        username.casefold() for username in User.objects.values_list("username", flat=True)
                    }
                    for row_number, raw_row in enumerate(spreadsheet_rows, start=2):
                        row = {
                            (key or "").strip().lower(): _cell_text(value)
                            for key, value in raw_row.items()
                            if key is not None
                        }
                        if not any(row.values()):
                            continue
                        username = row.get("username", "")
                        if role == "students":
                            if not row.get("first_name"):
                                errors.append(f"Row {row_number}: first_name is required.")
                            if not row.get("email"):
                                errors.append(f"Row {row_number}: email is required for password reset.")
                            else:
                                try:
                                    validate_email(row["email"])
                                except ValidationError:
                                    errors.append(f"Row {row_number}: enter a valid email address.")
                            if not username:
                                username_base = slugify(row.get("email", "").split("@", 1)[0]) or slugify(
                                    f"{row.get('first_name', '')} {row.get('last_name', '')}"
                                ) or "student"
                                username = username_base[:150]
                                suffix = 1
                                while username.casefold() in existing_usernames or username.casefold() in seen_usernames:
                                    suffix_text = str(suffix)
                                    username = f"{username_base[:150 - len(suffix_text)]}{suffix_text}"
                                    suffix += 1
                                row["username"] = username
                        if not username:
                            errors.append(f"Row {row_number}: username is required.")
                        elif username.casefold() in seen_usernames:
                            errors.append(f"Row {row_number}: duplicate username '{username}' in this file.")
                        elif username.casefold() in existing_usernames:
                            errors.append(f"Row {row_number}: username '{username}' already exists.")
                        else:
                            seen_usernames.add(username.casefold())
                        password = row.get("password", "")
                        if role != "students" and not password:
                            errors.append(f"Row {row_number}: password is required.")
                        elif role == "students" and password and not TEMPORARY_PASSWORD_MIN_LENGTH <= len(password) <= TEMPORARY_PASSWORD_MAX_LENGTH:
                            errors.append(
                                f"Row {row_number}: student temporary passwords must be 4 or 5 characters."
                            )
                        for field in required - {"username", "password"}:
                            if not row.get(field):
                                errors.append(f"Row {row_number}: {field} is required.")
                        if role == "students" and row.get("college_name"):
                            college_key = row["college_name"].casefold()
                            workspace = college_workspaces.get(college_key)
                            if workspace is None:
                                workspace = CollegeProfile.objects.filter(
                                    college_name__iexact=row["college_name"],
                                    workspace__isnull=True,
                                ).first()
                                if workspace is not None:
                                    college_workspaces[college_key] = workspace
                            if workspace is None:
                                errors.append(f"Row {row_number}: college '{row['college_name']}' has no college account.")
                            else:
                                row["college_workspace_id"] = workspace.pk
                        rows.append((row_number, row))

                    if len(rows) > 10000:
                        errors.append("A single import can contain at most 10,000 records.")
                    if not rows:
                        errors.append("The CSV file contains no data rows.")
                    if errors:
                        errors = errors[:30]
                    else:
                        import_succeeded = False
                        for attempt in range(3):
                            try:
                                imported_credentials = []
                                with transaction.atomic():
                                    for _, row in rows:
                                        # Student credentials are downloaded after import, so keep
                                        # generated temporary passwords short and easy to enter.
                                        temporary_password = row.get("password") or _generate_temporary_password()
                                        user = User.objects.create_user(
                                            username=row["username"],
                                            password=temporary_password,
                                            first_name=row.get("first_name", ""),
                                            last_name=row.get("last_name", ""),
                                            email=row.get("email", ""),
                                            is_active=(role == "students"),
                                        )
                                        if role == "students":
                                            student_college = CollegeProfile.objects.get(pk=row["college_workspace_id"])
                                            StudentProfile.objects.create(
                                                user=user, college=student_college, department=row["department"],
                                                phone=row.get("phone", ""), must_change_password=True,
                                            )
                                            AdminStudentRecord.objects.create(
                                                name=user.get_full_name() or user.username,
                                                college_name=row["college_name"],
                                                department=row["department"],
                                                status="Active",
                                            )
                                            imported_credentials.append({
                                                "student": user.get_full_name() or user.username,
                                                "college": row["college_name"],
                                                "student_id": user.username,
                                                "temporary_password": temporary_password,
                                                "email": user.email,
                                            })
                                        elif role == "colleges":
                                            college_name = row["college_name"]
                                            CollegeProfile.objects.create(
                                                user=user,
                                                college_name=college_name,
                                                location=row.get("location", ""),
                                            )
                                            PartnerCollege.objects.get_or_create(name=college_name)
                                        elif role == "trainers":
                                            TrainerProfile.objects.create(user=user)
                                        else:
                                            CompanyProfile.objects.create(
                                                user=user,
                                                company_name=row["company_name"],
                                            )
                                import_succeeded = True
                                break
                            except OperationalError as exc:
                                if "locked" not in str(exc).casefold() or attempt == 2:
                                    break
                                connections["default"].close()
                                time.sleep(0.5 * (attempt + 1))

                        if import_succeeded:
                            if role == "students":
                                output = io.StringIO(newline="")
                                writer = csv.DictWriter(
                                    output,
                                    fieldnames=["student", "college", "student_id", "temporary_password", "email"],
                                )
                                writer.writeheader()
                                writer.writerows(imported_credentials)
                                response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
                                response["Content-Disposition"] = 'attachment; filename="student_credentials.csv"'
                                return response
                            messages.success(request, f"Imported {len(rows)} pending {role} account(s). Review and approve them in Users & Roles.")
                            return redirect("bulk_import")
                        errors.append("The database is busy. Stop any other Django server, shell, or import process and try again.")
            except (IntegrityError, OperationalError, UnicodeDecodeError, csv.Error, ValueError, KeyError, ImportError) as error:
                errors.append(str(error) or "Could not read that file. Use a valid UTF-8 CSV or .xlsx Excel file.")
            except Exception:
                # A malformed workbook or an unexpected database constraint must
                # never become an HTTP 500. The transaction above rolls back all
                # rows and the traceback remains available in the service logs.
                logger.exception("Bulk %s import failed for user %s", role, request.user.username)
                errors.append("Import failed unexpectedly. No student accounts were created; please check the file and try again.")

    ctx["errors"] = errors
    ctx["template_roles"] = templates.keys()
    return render(request, "portal/bulk_import.html", ctx)


@platform_admin_required
def admin_communications(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    announcements = Announcement.objects.all()
    ctx = _page_ctx(profile, ADMIN_NAV, "Communications", "Communications",
                    "Announcements sent to colleges", "Super Admin", announcements=announcements)
    return render(request, "portal/admin_communications.html", ctx)


@platform_admin_required
def admin_settings(request):
    profile, _ = AdminProfile.objects.get_or_create(user=request.user)
    user = profile.user
    if request.method == "POST":
        user.first_name = request.POST.get("first_name", user.first_name).strip()
        user.last_name = request.POST.get("last_name", user.last_name).strip()
        user.email = request.POST.get("email", user.email).strip()
        user.save()
        messages.success(request, "Settings updated successfully.")
        return redirect("admin_settings")
    ctx = _page_ctx(profile, ADMIN_NAV, "Settings", "Settings", "Manage your admin account", "Super Admin")
    return render(request, "portal/admin_settings.html", ctx)


# =========================================================
# COLLEGE — sub-pages
# =========================================================

def _college_record_context(request, profile, model, form_class, page_name):
    records = model.objects.filter(college=profile)
    record_id = request.POST.get("record_id", "").strip() if request.method == "POST" else request.GET.get("edit", "")
    if record_id and not record_id.isdecimal():
        if request.method == "POST":
            messages.error(request, "That record was not found for your college.")
        return redirect(page_name)
    instance = records.filter(pk=record_id).first() if record_id else None

    if request.method == "POST":
        if request.POST.get("action") == "delete":
            if instance is None:
                messages.error(request, "That record was not found for your college.")
            else:
                instance.delete()
                messages.success(request, "Record deleted.")
            return redirect(page_name)
        if record_id and instance is None:
            messages.error(request, "That record was not found for your college.")
            return redirect(page_name)

        form = form_class(request.POST, instance=instance)
        if form.is_valid():
            record = form.save(commit=False)
            record.college = profile
            record.save()
            messages.success(request, "Record updated." if instance else "Record created.")
            return redirect(page_name)
    else:
        form = form_class(instance=instance)

    return {
        "records": records,
        "edit_record": instance,
        "record_form": form,
    }


CERTIFICATE_IMPORT_HEADERS = [
    "student_id", "title", "issuer", "issued_date", "credential_id", "filename",
]


@college_account_required
def college_certificate_bulk_import(request):
    """Issue many certificate PDFs from a ZIP without exposing files publicly."""
    profile = _college_workspace(request)
    if request.method == "GET" and request.GET.get("template") == "1":
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(CERTIFICATE_IMPORT_HEADERS)
        writer.writerow([
            "student-username", "Python Foundations", profile.college_name,
            "2026-12-21", "TN-001", "student-username-certificate.pdf",
        ])
        response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="certificates_template.csv"'
        return response

    if request.method != "POST":
        return HttpResponseForbidden("Upload a ZIP file from the College Students page.")
    uploaded = request.FILES.get("file")
    if not uploaded or not uploaded.name.lower().endswith(".zip"):
        messages.error(request, "Choose a ZIP file containing certificates.csv and the certificate PDFs.")
        return redirect("college_students")
    if uploaded.size > 25 * 1024 * 1024:
        messages.error(request, "Certificate ZIP files must be 25 MB or smaller.")
        return redirect("college_students")

    try:
        archive = zipfile.ZipFile(uploaded)
        entries = [entry for entry in archive.infolist() if not entry.is_dir()]
        if not entries or len(entries) > 1001:
            raise ValueError("The ZIP must contain certificates.csv and at most 1,000 PDF files.")
        if any(entry.flag_bits & 0x1 for entry in entries):
            raise ValueError("Password-protected ZIP files are not supported.")
        if sum(entry.file_size for entry in entries) > 100 * 1024 * 1024:
            raise ValueError("The uncompressed certificate files must total 100 MB or less.")

        files_by_name = {entry.filename: entry for entry in entries}
        if len(files_by_name) != len(entries) or "certificates.csv" not in files_by_name:
            raise ValueError("The ZIP must contain one root-level file named certificates.csv.")
        csv_content = archive.read(files_by_name["certificates.csv"]).decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(csv_content))
        headers = [header.strip().lower() for header in (reader.fieldnames or [])]
        if set(CERTIFICATE_IMPORT_HEADERS) - set(headers):
            raise ValueError("certificates.csv must include: " + ", ".join(CERTIFICATE_IMPORT_HEADERS))

        students_by_username = {
            student.user.username.casefold(): student
            for student in profile.student_accounts.select_related("user")
        }
        prepared = []
        errors = []
        seen_files = set()
        for row_number, raw_row in enumerate(reader, start=2):
            row = {(key or "").strip().lower(): (value or "").strip() for key, value in raw_row.items()}
            if not any(row.values()):
                continue
            student = students_by_username.get(row.get("student_id", "").casefold())
            filename = row.get("filename", "")
            if student is None:
                errors.append(f"Row {row_number}: student_id does not belong to this college.")
            if not row.get("title") or len(row["title"]) > 150:
                errors.append(f"Row {row_number}: title is required and must be 150 characters or fewer.")
            if len(row.get("issuer", "") or profile.college_name) > 120:
                errors.append(f"Row {row_number}: issuer must be 120 characters or fewer.")
            if len(row.get("credential_id", "")) > 60:
                errors.append(f"Row {row_number}: credential_id must be 60 characters or fewer.")
            try:
                issued_date = date.fromisoformat(row.get("issued_date", ""))
            except ValueError:
                issued_date = None
                errors.append(f"Row {row_number}: issued_date must use YYYY-MM-DD.")
            entry = files_by_name.get(filename)
            if not filename.lower().endswith(".pdf") or entry is None:
                errors.append(f"Row {row_number}: filename must match a PDF included in the ZIP.")
            elif entry.file_size > 10 * 1024 * 1024:
                errors.append(f"Row {row_number}: certificate PDFs must be 10 MB or smaller.")
            elif filename in seen_files:
                errors.append(f"Row {row_number}: each PDF can be assigned only once.")
            else:
                seen_files.add(filename)
            if student and issued_date and entry and filename.lower().endswith(".pdf"):
                pdf_content = archive.read(entry)
                if not pdf_content.startswith(b"%PDF-"):
                    errors.append(f"Row {row_number}: {filename} is not a valid PDF.")
                else:
                    prepared.append((student, row, issued_date, filename, pdf_content))

        if not prepared:
            errors.append("certificates.csv contains no certificate rows.")
        if errors:
            raise ValueError(" ".join(errors[:20]))
        with transaction.atomic():
            for student, row, issued_date, filename, pdf_content in prepared:
                certificate = Certificate(
                    student=student,
                    title=row["title"],
                    issuer=row.get("issuer") or profile.college_name,
                    issued_date=issued_date,
                    credential_id=row.get("credential_id", ""),
                )
                certificate.certificate_file.save(filename.rsplit("/", 1)[-1], ContentFile(pdf_content), save=False)
                certificate.save()
        messages.success(request, f"Uploaded {len(prepared)} e-certificate(s). Students can now download them from their dashboards.")
    except (UnicodeDecodeError, csv.Error, ValueError, zipfile.BadZipFile) as error:
        messages.error(request, str(error) or "Could not import that certificate ZIP file.")
    return redirect("college_students")


COLLEGE_CSV_IMPORTS = {
    "students": {
        "filename": "students_template.csv",
        "headers": ["name", "department", "avg_score", "attendance_pct"],
        "required": {"name", "department"},
        "form": CollegeStudentForm,
        "model": CollegeStudent,
    },
    "programs": {
        "filename": "programs_template.csv",
        "headers": ["name", "students_count", "status"],
        "required": {"name"},
        "form": CollegeProgramForm,
        "model": CollegeProgram,
    },
    "assessments": {
        "filename": "assessments_template.csv",
        "headers": ["name", "department", "date", "avg_score", "status"],
        "required": {"name", "department", "date"},
        "form": CollegeAssessmentForm,
        "model": CollegeAssessment,
    },
    "student_results": {
        "filename": "student_results_template.csv",
        "headers": ["student_id", "department", "semester", "assessment_name", "subject", "score", "total_marks", "date", "status"],
        "required": {"student_id", "department", "semester", "assessment_name", "subject", "date"},
        "student_dashboard": True,
    },
    "student_attendance": {
        "filename": "student_attendance_template.csv",
        "headers": ["student_id", "department", "semester", "date", "session_label", "status"],
        "required": {"student_id", "department", "semester", "date", "session_label", "status"},
        "student_dashboard": True,
    },
    "attendance": {
        "filename": "attendance_template.csv",
        "headers": ["code", "name", "total_students", "attendance_pct", "avg_performance", "assessments_taken", "training_hours"],
        "required": {"code", "name", "attendance_pct"},
        "form": DepartmentAttendanceForm,
        "model": Department,
        "upsert": "code",
    },
    "payments": {
        "filename": "payments_template.csv",
        "headers": ["invoice_no", "amount", "issued_date", "status"],
        "required": {"invoice_no", "amount", "issued_date"},
        "form": CollegeInvoiceForm,
        "model": AdminInvoice,
        "upsert": "invoice_no",
    },
    "placements": {
        "filename": "placements_template.csv",
        "headers": ["company_name", "students_placed", "package_lpa", "drive_date"],
        "required": {"company_name", "drive_date"},
        "form": PlacementRecordForm,
        "model": PlacementRecord,
    },
    "syllabus": {
        "filename": "syllabus_template.csv",
        "headers": ["subject", "department", "coverage_pct"],
        "required": {"subject", "department", "coverage_pct"},
        "form": SyllabusCoverageForm,
        "model": SyllabusCoverage,
    },
    "faculty": {
        "filename": "faculty_template.csv",
        "headers": ["name", "department", "rating", "classes_taken"],
        "required": {"name", "department"},
        "form": FacultyForm,
        "model": Faculty,
    },
    "reports": {
        "filename": "reports_template.csv",
        "headers": ["title"],
        "required": {"title"},
        "form": CollegeQuickReportForm,
        "model": CollegeQuickReport,
    },
}

COLLEGE_UPLOAD_PAGE = {
    "student_accounts": "college_students",
    "students": "college_students",
    "student_results": "college_assessments",
    "student_attendance": "college_attendance",
    "programs": "college_programs",
    "assessments": "college_assessments",
    "attendance": "college_attendance",
    "payments": "college_payments",
    "placements": "college_placements",
    "syllabus": "college_syllabus",
    "faculty": "college_faculty",
    "reports": "college_reports",
}


def _import_college_student_accounts(request, uploaded):
    """Create student portal accounts for the signed-in college only."""
    profile = _college_workspace(request)
    required = {"username", "first_name", "email", "department"}

    try:
        raw_headers, spreadsheet_rows = _spreadsheet_rows(uploaded)
        headers = [str(header or "").strip().lower() for header in raw_headers]
        if not headers or any(not header for header in headers) or len(headers) != len(set(headers)):
            raise ValueError("CSV must have one unique, non-empty header for each column.")
        missing = sorted(required - set(headers))
        if missing:
            raise ValueError("Missing required columns: " + ", ".join(missing))

        rows = []
        errors = []
        seen_usernames = set()
        for row_number, raw_row in enumerate(spreadsheet_rows, start=2):
            row = {
                (key or "").strip().lower(): _cell_text(value)
                for key, value in raw_row.items() if key is not None
            }
            if not any(row.values()):
                continue
            username = row.get("username", "")
            for field in required:
                if not row.get(field):
                    errors.append(f"Row {row_number}: {field} is required.")
            if username:
                username_key = username.casefold()
                if username_key in seen_usernames:
                    errors.append(f"Row {row_number}: duplicate username '{username}' in this file.")
                seen_usernames.add(username_key)
            password = row.get("password", "")
            if password and not TEMPORARY_PASSWORD_MIN_LENGTH <= len(password) <= TEMPORARY_PASSWORD_MAX_LENGTH:
                errors.append(f"Row {row_number}: temporary passwords must be 4 or 5 characters.")
            if row.get("email"):
                try:
                    validate_email(row["email"])
                except ValidationError:
                    errors.append(f"Row {row_number}: email is invalid.")
            rows.append((row_number, row))

        if len(rows) > 10000:
            errors.append("A single import can contain at most 10,000 records.")
        if not rows:
            errors.append("The CSV file contains no data rows.")

        usernames = [row["username"] for _, row in rows if row.get("username")]
        existing = set(User.objects.filter(username__in=usernames).values_list("username", flat=True))
        for row_number, row in rows:
            if row.get("username") in existing:
                errors.append(f"Row {row_number}: username '{row['username']}' already exists.")
        if errors:
            for error in errors[:30]:
                messages.error(request, error)
            return redirect("college_students")

        with transaction.atomic():
            for _, row in rows:
                user = User.objects.create_user(
                    username=row["username"],
                    password=row.get("password") or _generate_temporary_password(),
                    first_name=row["first_name"],
                    last_name=row.get("last_name", ""),
                    email=row["email"],
                    is_active=True,
                )
                StudentProfile.objects.create(
                    user=user, college=profile, department=row["department"],
                    phone=row.get("phone", ""),
                    semester_label=row.get("semester_label") or profile.semester_label,
                    must_change_password=True,
                )
                AdminStudentRecord.objects.create(
                    name=user.get_full_name() or user.username,
                    college_name=profile.college_name,
                    department=row["department"], status="Active",
                )
        messages.success(request, f"Imported {len(rows)} student account(s) for {profile.college_name}.")
    except (IntegrityError, OperationalError, UnicodeDecodeError, csv.Error, ValueError, KeyError, ImportError) as error:
        messages.error(request, str(error) or "Could not import that file. Use a valid CSV or .xlsx spreadsheet.")

    return redirect("college_students")


def _import_student_dashboard_rows(request, dataset, config, uploaded):
    """Import student-linked attendance/results with strict college scoping."""
    profile = _college_workspace(request)
    try:
        raw_headers, spreadsheet_rows = _spreadsheet_rows(uploaded)
        headers = [str(header or "").strip().lower() for header in raw_headers]
        if not headers or any(not header for header in headers) or len(headers) != len(set(headers)):
            raise ValueError("The spreadsheet must have unique, non-empty headers.")
        missing = sorted(config["required"] - set(headers))
        if missing:
            raise ValueError("Missing required columns: " + ", ".join(missing))

        prepared = []
        errors = []
        seen_keys = set()
        for row_number, raw_row in enumerate(spreadsheet_rows, start=2):
            row = {
                (key or "").strip().lower(): _cell_text(value)
                for key, value in raw_row.items() if key is not None
            }
            if not any(row.values()):
                continue
            student = profile.student_accounts.select_related("user").filter(
                user__username__iexact=row.get("student_id", ""),
            ).first()
            if student is None:
                errors.append(f"Row {row_number}: student_id is not registered with this college.")
                continue

            expected_department = _canonical_department_name(student.department)
            expected_semester = (student.semester_label or profile.semester_label or "").strip()
            if expected_semester == "Current Semester":
                expected_semester = profile.semester_label
            if _canonical_department_name(row.get("department", "")) != expected_department:
                errors.append(f"Row {row_number}: department does not match student {student.user.username}.")
            if row.get("semester", "").casefold() != expected_semester.casefold():
                errors.append(f"Row {row_number}: semester does not match student {student.user.username} ({expected_semester}).")

            try:
                row_date = datetime.strptime(row.get("date", "")[:10], "%Y-%m-%d").date()
            except ValueError:
                errors.append(f"Row {row_number}: date must use YYYY-MM-DD format.")
                continue

            if dataset == "student_attendance":
                status = row.get("status", "").casefold()
                if status not in {"present", "absent"}:
                    errors.append(f"Row {row_number}: status must be Present or Absent.")
                    continue
                key = (student.pk, row_date, row.get("session_label", ""))
                if key in seen_keys:
                    errors.append(f"Row {row_number}: duplicate student/date/session row.")
                seen_keys.add(key)
                prepared.append((student, row_date, row, status == "present"))
            else:
                status = row.get("status", "completed").casefold() or "completed"
                if status not in {"completed", "pending"}:
                    errors.append(f"Row {row_number}: result status must be Completed or Pending.")
                    continue
                score = row.get("score", "")
                total_marks = row.get("total_marks", "100") or "100"
                try:
                    score_value = float(score) if score else None
                    total_marks_value = int(total_marks)
                    if total_marks_value <= 0 or (score_value is not None and not 0 <= score_value <= total_marks_value):
                        raise ValueError
                except ValueError:
                    errors.append(f"Row {row_number}: score must be between 0 and total marks.")
                    continue
                prepared.append((student, row_date, row, score_value, total_marks_value, status))

        if len(prepared) > 10000:
            errors.append("A single upload can contain at most 10,000 rows.")
        if not prepared and not errors:
            errors.append("The spreadsheet contains no data rows.")
        if errors:
            for error in errors[:30]:
                messages.error(request, error)
            return redirect(COLLEGE_UPLOAD_PAGE[dataset])

        with transaction.atomic():
            if dataset == "student_attendance":
                for student, row_date, row, is_present in prepared:
                    DailyAttendance.objects.update_or_create(
                        student=student, date=row_date, session_label=row["session_label"],
                        defaults={"is_present": is_present},
                    )
            else:
                for student, row_date, row, score, total_marks, status in prepared:
                    Assessment.objects.update_or_create(
                        student=student, name=row["assessment_name"], subject=row["subject"], date=row_date,
                        defaults={"score": score, "total_marks": total_marks, "status": status},
                    )
                    _sync_college_assessment_summary(
                        student, row["assessment_name"], row["department"], row["subject"], row_date,
                    )
        messages.success(request, f"Uploaded {len(prepared)} student {dataset.replace('_', ' ')} row(s) for {profile.college_name}.")
    except Exception as error:
        # Keep the college user on the assessments page and retain the
        # traceback in the service log for an administrator to investigate.
        logger.exception("Student-results import failed for college %s", profile.college_name)
        messages.error(request, str(error) or "Could not import that file. Please contact the administrator.")
    return redirect(COLLEGE_UPLOAD_PAGE[dataset])


@college_account_required
def college_csv_upload(request, dataset):
    student_account_headers = [
        "username", "password", "first_name", "last_name", "email", "phone", "department", "semester_label",
    ]
    if dataset == "student_accounts":
        if request.method == "GET" and request.GET.get("template") == "1":
            output = io.StringIO(newline="")
            csv.writer(output).writerow(student_account_headers)
            response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
            response["Content-Disposition"] = 'attachment; filename="student_accounts_template.csv"'
            return response
        if request.method != "POST":
            return HttpResponseForbidden("Upload a CSV or Excel file using the college page form.")
        uploaded = request.FILES.get("file")
        if not uploaded:
            messages.error(request, "Choose a CSV or Excel file to upload.")
            return redirect("college_students")
        if uploaded.size > 5 * 1024 * 1024:
            messages.error(request, "CSV and Excel files must be 5 MB or smaller.")
            return redirect("college_students")
        return _import_college_student_accounts(request, uploaded)

    config = COLLEGE_CSV_IMPORTS.get(dataset)
    if config is None:
        raise Http404("Unknown college data type.")
    if request.method == "GET" and request.GET.get("template") == "1":
        output = io.StringIO(newline="")
        csv.writer(output).writerow(config["headers"])
        response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{config["filename"]}"'
        return response
    if request.method != "POST":
        return HttpResponseForbidden("Upload a CSV or Excel file using the college page form.")

    uploaded = request.FILES.get("file")
    if not uploaded:
        messages.error(request, "Choose a CSV or Excel file to upload.")
        return redirect(COLLEGE_UPLOAD_PAGE[dataset])
    if uploaded.size > 5 * 1024 * 1024:
        messages.error(request, "CSV and Excel files must be 5 MB or smaller.")
        return redirect(COLLEGE_UPLOAD_PAGE[dataset])

    if config.get("student_dashboard"):
        return _import_student_dashboard_rows(request, dataset, config, uploaded)

    try:
        raw_headers, spreadsheet_rows = _spreadsheet_rows(uploaded)
        headers = [(header or "").strip().lower() for header in raw_headers]
        if not headers or any(not header for header in headers) or len(headers) != len(set(headers)):
            raise ValueError("CSV must have one unique, non-empty header for each column.")
        missing = sorted(config["required"] - set(headers))
        if missing:
            raise ValueError("Missing required columns: " + ", ".join(missing))

        prepared = []
        errors = []
        seen_keys = set()
        for row_number, raw_row in enumerate(spreadsheet_rows, start=2):
            row = {
                (key or "").strip().lower(): _cell_text(value)
                for key, value in raw_row.items()
                if key is not None
            }
            if not any(row.values()):
                continue
            for required in config["required"]:
                if not row.get(required):
                    errors.append(f"Row {row_number}: {required} is required.")

            instance = None
            upsert_field = config.get("upsert")
            identity = row.get(upsert_field, "") if upsert_field else ""
            if upsert_field and identity:
                if identity in seen_keys:
                    errors.append(f"Row {row_number}: duplicate {upsert_field} '{identity}' in this file.")
                seen_keys.add(identity)
                if dataset == "attendance":
                    instance = request.user.college_profile.departments.filter(code=identity).first()
                else:
                    instance = AdminInvoice.objects.filter(
                        college_name__iexact=request.user.college_profile.college_name,
                        invoice_no=identity,
                    ).first()

            form_data = {key: value for key, value in row.items() if value != ""}
            form = config["form"](form_data, instance=instance)
            if not form.is_valid():
                for field, field_errors in form.errors.items():
                    errors.extend(f"Row {row_number}: {field}: {error}" for error in field_errors)
            prepared.append((form, instance))

        if len(prepared) > 10000:
            errors.append("A single upload can contain at most 10,000 rows.")
        if not prepared:
            errors.append("The CSV file contains no data rows.")
        if errors:
            for error in errors[:30]:
                messages.error(request, error)
            return redirect(COLLEGE_UPLOAD_PAGE[dataset])

        profile = _college_workspace(request)
        with transaction.atomic():
            for form, _ in prepared:
                record = form.save(commit=False)
                if isinstance(record, AdminInvoice):
                    record.college_name = profile.college_name
                else:
                    record.college = profile
                record.save()
        messages.success(request, f"Uploaded {len(prepared)} {dataset} row(s) for {profile.college_name}.")
    except (UnicodeDecodeError, csv.Error, ValueError, KeyError, ImportError) as error:
        messages.error(request, str(error) or "Could not read that file. Use a valid UTF-8 CSV or .xlsx Excel file.")

    return redirect(COLLEGE_UPLOAD_PAGE[dataset])

@college_account_required
def college_departments(request):
    profile = _college_workspace(request)
    departments = _department_summary_rows(profile)
    ctx = _page_ctx(profile, COLLEGE_NAV, "Department Overview", "Department Overview",
                    f"{len(departments)} departments", "College Admin", departments=departments)
    return render(request, "portal/college_departments.html", ctx)


def _college_student_rows(profile, department_scope="", semester_scope=""):
    rows = []
    admin_records_by_name = _admin_student_records_by_name(profile)
    student_accounts = _college_student_accounts(profile, department_scope)
    account_keys = set()
    for student in student_accounts:
        if not _semester_matches(student.semester_label, semester_scope, profile.semester_label):
            continue
        student_name = (student.user.get_full_name() or student.user.username).strip().casefold()
        matching_records = admin_records_by_name.get(student_name, [])
        matching_record = matching_records.pop(0) if matching_records else None
        account_keys.add(_student_identity_key(student_name, student.department or (matching_record.department if matching_record else "")))
        assessment_scores = [
            assessment.score_percentage
            for assessment in student.assessments.all()
            if assessment.status == "completed" and assessment.score is not None
        ]
        rows.append({
            "pk": f"student-profile:{student.pk}",
            "name": student.user.get_full_name() or student.user.username,
            "department": _canonical_department_name(
                student.department or (matching_record.department if matching_record else "")
            ) or "Unassigned",
            "semester": (
                student.semester_label
                if student.semester_label and student.semester_label.casefold() != "current semester"
                else profile.semester_label
            ) or "Unassigned",
            "avg_score": round(sum(assessment_scores) / len(assessment_scores), 1) if assessment_scores else 0,
            "attendance_pct": 0,
            "read_only": True,
            "student_account": True,
            "username": student.user.username,
            "email": student.user.email or "—",
            "phone": student.phone or "—",
        })
    manual_students = profile.students.all()
    if department_scope:
        manual_students = manual_students.filter(department__iexact=department_scope)
    manual_keys = set()
    for record in manual_students.order_by("name", "pk"):
        # Legacy manual records predate per-student semesters, so they belong
        # to the college's currently configured semester.
        if not _semester_matches("", semester_scope, profile.semester_label):
            continue
        key = _student_identity_key(record.name, record.department)
        if key in account_keys or key in manual_keys:
            continue
        manual_keys.add(key)
        rows.append({
            "pk": record.pk,
            "name": record.name,
            "department": _canonical_department_name(record.department),
            "semester": profile.semester_label or "Unassigned",
            "avg_score": record.avg_score,
            "attendance_pct": record.attendance_pct,
            "read_only": False,
            "student_account": False,
        })
    rows.sort(key=lambda item: (
        _semester_sort_key(item["semester"]),
        _department_sort_key(item["department"]),
        item["name"].casefold(),
    ))
    return rows


def _student_credentials_pdf(*, student, college_name, portal_url, temporary_password, account_type="student"):
    """Build a one-page credential handout for a newly created portal account."""
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer, pagesize=A4, rightMargin=22 * mm, leftMargin=22 * mm,
        topMargin=22 * mm, bottomMargin=22 * mm,
    )
    styles = getSampleStyleSheet()
    title = ParagraphStyle(
        "CredentialTitle", parent=styles["Title"], alignment=TA_CENTER,
        fontName="Helvetica-Bold", fontSize=20, textColor=colors.HexColor("#16324f"),
    )
    subtitle = ParagraphStyle(
        "CredentialSubtitle", parent=styles["Normal"], alignment=TA_CENTER,
        fontSize=10, textColor=colors.HexColor("#5f6b76"),
    )
    label = ParagraphStyle("CredentialLabel", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=10)
    value = ParagraphStyle("CredentialValue", parent=styles["Normal"], fontSize=11)

    story = [
        Paragraph("TRANSIT NEXUS", title),
        Spacer(1, 4 * mm),
        Paragraph(f"{account_type.title()} Portal Credentials", subtitle),
        Spacer(1, 12 * mm),
        Paragraph(f"Welcome, {student.get_full_name() or student.username}", styles["Heading2"]),
        Paragraph(f"College: {college_name}", value),
        Spacer(1, 8 * mm),
    ]
    details = [
        [Paragraph("Portal", label), Paragraph(portal_url, value)],
        [Paragraph("Student ID", label), Paragraph(student.username, value)],
        [Paragraph("Temporary password", label), Paragraph(temporary_password, value)],
    ]
    table = Table(details, colWidths=[42 * mm, 116 * mm], hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#eaf2f8")),
        ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#b9c9d6")),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d7e1e8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    story.extend([
        table,
        Spacer(1, 12 * mm),
        Paragraph("Security instruction", styles["Heading3"]),
        Paragraph(
            f"Use these credentials to sign in to the Transit Nexus {account_type} dashboard. Keep this document private and do not share your password.",
            value,
        ),
    ])
    document.build(story)
    return buffer.getvalue()


@college_account_required
def college_students(request):
    profile = _college_workspace(request)
    account_form = CollegeStudentAccountForm(initial={"semester_label": profile.semester_label})
    if request.method == "POST" and request.POST.get("action") == "create_account":
        account_form = CollegeStudentAccountForm(request.POST)
        if account_form.is_valid():
            data = account_form.cleaned_data
            temporary_password = data["password"] or _generate_temporary_password()
            with transaction.atomic():
                user = User.objects.create_user(
                    username=data["username"],
                    password=temporary_password,
                    first_name=data["first_name"],
                    last_name=data["last_name"],
                    email=data["email"],
                    is_active=True,
                )
                StudentProfile.objects.create(
                    user=user, college=profile, department=data["department"], phone=data["phone"],
                    semester_label=data["semester_label"] or profile.semester_label,
                    academic_year=profile.academic_year,
                    must_change_password=True,
                )
                AdminStudentRecord.objects.create(
                    name=user.get_full_name() or user.username,
                    college_name=profile.college_name,
                    department=data["department"],
                    status="Active",
                )
            portal_url = request.build_absolute_uri(reverse("login"))
            email_sent = False
            try:
                send_mail(
                    subject="Your Transit Nexus student portal access",
                    message=(
                        f"Hello {user.get_full_name() or user.username},\n\n"
                        f"Your Transit Nexus portal account has been created for {profile.college_name}.\n\n"
                        f"Portal: {portal_url}\n"
                        f"Student ID: {user.username}\n"
                        f"Temporary password: {temporary_password}\n\n"
                        "Sign in with these details. You will be asked to change the temporary password before accessing the portal."
                    ),
                    from_email=None,
                    recipient_list=[user.email],
                    fail_silently=False,
                )
                email_sent = True
            except Exception:
                # Account creation must remain successful if SMTP is not configured.
                pass
            if email_sent:
                messages.success(request, f"Student account '{user.username}' was created. The portal ID and temporary password were emailed to {user.email}.")
            else:
                messages.success(request, f"Student account '{user.username}' was created. Email delivery is unavailable. Share ID '{user.username}' and temporary password '{temporary_password}' securely with the student.")
            pdf = _student_credentials_pdf(
                student=user,
                college_name=profile.college_name,
                portal_url=portal_url,
                temporary_password=temporary_password,
            )
            response = HttpResponse(pdf, content_type="application/pdf")
            response["Content-Disposition"] = f'attachment; filename="transit-nexus-{user.username}-credentials.pdf"'
            return response
    selected_semester = request.GET.get("semester", "").strip()
    all_students = _college_student_rows(profile, _college_department_scope(request))
    semester_options = sorted(
        {student["semester"] for student in all_students if student["semester"] != "Unassigned"}
        | {profile.semester_label},
        key=_semester_sort_key,
    )
    if selected_semester and selected_semester not in semester_options:
        selected_semester = ""
    students = _college_student_rows(
        profile, _college_department_scope(request), selected_semester
    )
    raw_department_options = {_canonical_department_name(student["department"]) for student in students if student["department"] != "—" and student["department"]}
    department_options = sorted(raw_department_options, key=_department_sort_key)
    selected_department = _canonical_department_name(request.GET.get("department", "").strip())
    if selected_department and selected_department not in department_options:
        selected_department = ""
    if selected_department and selected_department in department_options:
        students = [student for student in students if _canonical_department_name(student["department"]) == selected_department]
    elif selected_department:
        selected_department = ""
    student_groups = []
    for semester in sorted({student["semester"] for student in students}, key=_semester_sort_key):
        for department in department_options:
            department_students = [
                student for student in students
                if student["semester"] == semester and student["department"] == department
            ]
            if department_students:
                student_groups.append({
                    "semester": semester,
                    "department": department,
                    "students": department_students,
                })
    management = _college_record_context(request, profile, CollegeStudent, CollegeStudentForm, "college_students")
    if not isinstance(management, dict):
        return management
    ctx = _page_ctx(profile, COLLEGE_NAV, "Student Performance", "Student Performance",
                    f"{len(students)} students tracked", "College Admin", students=students,
                    student_groups=student_groups, department_options=department_options,
                    selected_department=selected_department, semester_options=semester_options,
                    selected_semester=selected_semester, account_form=account_form,
                    csv_dataset="students", **management)
    return render(request, "portal/college_students.html", ctx)


@college_account_required
def college_assessments(request):
    profile = _college_workspace(request)
    assessments = profile.assessments.all()
    linked_tests = profile.online_tests.filter(external_url__gt="", trainer__isnull=True).all()
    external_form = CollegeExternalTestForm()
    external_action = request.method == "POST" and request.POST.get("action") in {"add_external_test", "delete_external_test"}

    if external_action and request.POST.get("action") == "add_external_test":
        external_form = CollegeExternalTestForm(request.POST)
        if external_form.is_valid():
            online_test = external_form.save(commit=False)
            online_test.college = profile
            online_test.trainer = None
            online_test.save()
            messages.success(request, "Test link scheduled for students at your college.")
            return redirect("college_assessments")
    elif external_action and request.POST.get("action") == "delete_external_test":
        test_id = request.POST.get("test_id", "")
        linked_test = profile.online_tests.filter(
            pk=test_id, external_url__gt="", trainer__isnull=True,
        ).first() if test_id.isdecimal() else None
        if linked_test:
            linked_test.delete()
            messages.success(request, "Test link removed.")
        else:
            messages.error(request, "That test link was not found for your college.")
        return redirect("college_assessments")

    if external_action:
        management = {
            "records": assessments,
            "edit_record": None,
            "record_form": CollegeAssessmentForm(),
        }
    else:
        management = _college_record_context(request, profile, CollegeAssessment, CollegeAssessmentForm, "college_assessments")
    if not isinstance(management, dict):
        return management
    ctx = _page_ctx(profile, COLLEGE_NAV, "Assessments", "Assessments",
                    f"{assessments.count()} assessments", "College Admin", assessments=assessments,
                    linked_tests=linked_tests, external_form=external_form,
                    csv_dataset="student_results", **management)
    return render(request, "portal/college_assessments.html", ctx)


@college_account_required
def college_attendance(request):
    profile = _college_workspace(request)
    today = timezone.localdate()
    department_scope = _college_department_scope(request)
    available_departments = sorted({
        _canonical_department_name(student.department)
        for student in _college_student_accounts(profile, department_scope)
        if student.department
    }, key=_department_sort_key)

    requested_date = request.POST.get("attendance_date", "") if request.method == "POST" else request.GET.get("date", "")
    try:
        selected_date = date.fromisoformat(requested_date) if requested_date else today
    except ValueError:
        selected_date = today
    session_label = (request.POST.get("session_label", "") if request.method == "POST" else request.GET.get("session", "")).strip()[:120]
    session_label = session_label or "Regular Session"
    selected_department = _canonical_department_name(
        request.POST.get("department", "") if request.method == "POST" else request.GET.get("department", "")
    )
    if department_scope:
        selected_department = department_scope
    elif selected_department and selected_department not in available_departments:
        selected_department = ""
    students = _college_student_accounts(profile, selected_department)
    # Keep the attendance sheet and its CSV/PDF exports together by department,
    # then alphabetically by student within each department.
    students.sort(key=lambda student: (
        _department_sort_key(_canonical_department_name(student.department)),
        (student.user.get_full_name() or student.user.username).casefold(),
        student.pk,
    ))

    if request.method == "GET" and request.GET.get("download") == "attendance":
        attendance_by_student = {
            record.student_id: record
            for record in DailyAttendance.objects.filter(
                student__in=students, date=selected_date, session_label=session_label,
            )
        }
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["date", "session", "department", "student", "username", "status", "marked_at"])
        for student in students:
            record = attendance_by_student.get(student.pk)
            writer.writerow([
                selected_date.isoformat(), session_label,
                _canonical_department_name(student.department),
                student.user.get_full_name() or student.user.username,
                student.user.username,
                "Present" if record and record.is_present else "Absent",
                timezone.localtime(record.marked_at).isoformat() if record else "",
            ])
        response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="attendance-{selected_date.isoformat()}.csv"'
        return response

    if request.method == "GET" and request.GET.get("download") == "attendance_pdf":
        from io import BytesIO
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

        attendance_by_student = {
            record.student_id: record
            for record in DailyAttendance.objects.filter(
                student__in=students, date=selected_date, session_label=session_label,
            )
        }
        buffer = BytesIO()
        document = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=14 * mm, leftMargin=14 * mm)
        styles = getSampleStyleSheet()
        title = f"Day-wise Attendance — {selected_date.strftime('%d %b %Y')}"
        subtitle = f"{profile.college_name} · {session_label}"
        if selected_department:
            subtitle += f" · {selected_department}"
        data = [["#", "Student", "Department", "Status"]]
        for index, student in enumerate(students, start=1):
            record = attendance_by_student.get(student.pk)
            data.append([
                str(index), student.user.get_full_name() or student.user.username,
                _canonical_department_name(student.department),
                "Present" if record and record.is_present else "Absent",
            ])
        table = Table(data, colWidths=[12 * mm, 65 * mm, 75 * mm, 28 * mm], repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#16274d")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
            ("PADDING", (0, 0), (-1, -1), 6),
        ]))
        document.build([Paragraph(title, styles["Title"]), Paragraph(subtitle, styles["Normal"]), Spacer(1, 8), table])
        response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="attendance-{selected_date.isoformat()}.pdf"'
        return response

    if request.method == "POST" and request.POST.get("action") == "mark_department_attendance":
        if not selected_department:
            messages.error(request, "Choose a department before updating attendance.")
        else:
            is_present = request.POST.get("attendance_status") == "present"
            with transaction.atomic():
                for student in students:
                    DailyAttendance.objects.update_or_create(
                        student=student, date=selected_date, session_label=session_label,
                        defaults={"is_present": is_present},
                    )
            messages.success(
                request,
                f"Updated {len(students)} student(s) in {selected_department} as "
                f"{'present' if is_present else 'absent'} for {session_label}.",
            )
        return redirect(
            f"{reverse('college_attendance')}?date={selected_date.isoformat()}"
            f"&session={quote(session_label)}&department={quote(selected_department)}"
        )

    if request.method == "POST" and request.POST.get("action") == "save_attendance_sheet":
        visible_student_ids = {str(student.pk) for student in students}
        submitted_student_ids = set(request.POST.getlist("attendance_student_ids"))
        present_student_ids = set(request.POST.getlist("present_student_ids"))
        submitted_student_ids &= visible_student_ids
        present_student_ids &= submitted_student_ids
        with transaction.atomic():
            for student in students:
                if str(student.pk) not in submitted_student_ids:
                    continue
                DailyAttendance.objects.update_or_create(
                    student=student,
                    date=selected_date,
                    session_label=session_label,
                    defaults={"is_present": str(student.pk) in present_student_ids},
                )
        messages.success(
            request,
            f"Attendance saved for {len(submitted_student_ids)} student(s) for {selected_date.isoformat()}.",
        )
        return redirect(
            f"{reverse('college_attendance')}?date={selected_date.isoformat()}"
            f"&session={quote(session_label)}&department={quote(selected_department)}"
        )

    if request.method == "POST" and request.POST.get("action") == "toggle_student_attendance":
        student_id = request.POST.get("student_id", "")
        student = profile.student_accounts.filter(pk=student_id).first() if student_id.isdecimal() else None
        if student:
            record, created = DailyAttendance.objects.get_or_create(
                student=student, date=selected_date, session_label=session_label,
            )
            if not created:
                record.is_present = not record.is_present
                record.save(update_fields=["is_present"])
            messages.success(
                request,
                f"{student.user.get_full_name() or student.user.username} marked "
                f"{'present' if record.is_present else 'absent'} for today.",
            )
        else:
            messages.error(request, "That student is not registered with this college.")
        return redirect(
            f"{reverse('college_attendance')}?date={selected_date.isoformat()}"
            f"&session={quote(session_label)}&department={quote(selected_department)}"
        )

    today_attendance = {
        record.student_id: record
        for record in DailyAttendance.objects.filter(
            student__in=students, date=selected_date, session_label=session_label,
        )
    }
    for student in students:
        student.today_attendance = today_attendance.get(student.pk)
    departments = _department_summary_rows(profile)
    management = _college_record_context(request, profile, Department, DepartmentAttendanceForm, "college_attendance")
    if not isinstance(management, dict):
        return management
    total_students = sum(d.total_students for d in departments) or 1
    avg_attendance = round(sum(float(d.attendance_pct) * d.total_students for d in departments) / total_students, 1) if departments else 0
    trend = profile.trend_points.all()
    trend_json = json.dumps({"labels": [t.month_label for t in trend], "values": [float(t.avg_percentage) for t in trend]})
    ctx = _page_ctx(profile, COLLEGE_NAV, "Attendance", "Attendance",
                    f"{avg_attendance}% average attendance", "College Admin",
                    departments=departments, students=students, today=selected_date,
                    selected_date=selected_date, session_label=session_label,
                    selected_department=selected_department,
                    available_departments=available_departments,
                    avg_attendance=avg_attendance, trend_json=trend_json,
                    csv_dataset="student_attendance", **management)
    return render(request, "portal/college_attendance.html", ctx)


@college_account_required
def college_programs(request):
    profile = _college_workspace(request)
    programs = profile.programs.all()
    edit_program = programs.filter(pk=request.GET.get("edit")).first() if request.GET.get("edit") else None
    form_values = {
        "name": edit_program.name if edit_program else "",
        "students_count": edit_program.students_count if edit_program else 0,
        "status": edit_program.status if edit_program else "active",
    }

    if request.method == "POST":
        form_values = {
            "name": request.POST.get("name", "").strip(),
            "students_count": request.POST.get("students_count", "").strip(),
            "status": request.POST.get("status", "active").strip(),
        }
        program_id = request.POST.get("program_id", "").strip()
        target = programs.filter(pk=program_id).first() if program_id else CollegeProgram(college=profile)
        errors = []
        if target is None:
            errors.append("That program was not found for your college.")
        if not form_values["name"]:
            errors.append("Program name is required.")
        elif len(form_values["name"]) > 150:
            errors.append("Program name must be 150 characters or fewer.")
        try:
            student_count = int(form_values["students_count"])
            if student_count < 0:
                errors.append("Student count cannot be negative.")
        except ValueError:
            student_count = 0
            errors.append("Enter a valid student count.")
        if form_values["status"] not in dict(CollegeProgram.STATUS_CHOICES):
            errors.append("Choose a valid program status.")

        if errors:
            for error in errors:
                messages.error(request, error)
            edit_program = target
        else:
            target.name = form_values["name"]
            target.students_count = student_count
            target.status = form_values["status"]
            target.save()
            messages.success(request, "Program updated." if program_id else "Program created.")
            return redirect("college_programs")

    ctx = _page_ctx(profile, COLLEGE_NAV, "Training Programs", "Training Programs",
                    f"{programs.count()} programs", "College Admin", programs=programs,
                    edit_program=edit_program, form_values=form_values,
                    status_choices=CollegeProgram.STATUS_CHOICES, csv_dataset="programs")
    return render(request, "portal/college_programs.html", ctx)


@college_account_required
def college_payments(request):
    profile = _college_workspace(request)
    invoices = AdminInvoice.objects.filter(college_name__iexact=profile.college_name).order_by("-issued_date")
    record_id = request.POST.get("record_id", "").strip() if request.method == "POST" else request.GET.get("edit", "")
    edit_invoice = invoices.filter(pk=record_id).first() if record_id else None
    payment_form = CollegeInvoiceForm(instance=edit_invoice)
    if request.method == "POST":
        if request.POST.get("action") == "delete":
            if edit_invoice:
                edit_invoice.delete()
                messages.success(request, "Invoice deleted.")
            else:
                messages.error(request, "That invoice was not found for your college.")
            return redirect("college_payments")
        payment_form = CollegeInvoiceForm(request.POST, instance=edit_invoice)
        if payment_form.is_valid():
            invoice = payment_form.save(commit=False)
            invoice.college_name = profile.college_name
            invoice.save()
            messages.success(request, "Invoice updated." if edit_invoice else "Invoice created.")
            return redirect("college_payments")
    outstanding = sum(invoice.amount for invoice in invoices if invoice.status in {"due", "overdue"})
    ctx = _page_ctx(profile, COLLEGE_NAV, "Payments", "Payments",
                    f"{invoices.count()} invoices · outstanding ₹{outstanding}", "College Admin",
                    invoices=invoices, payment_form=payment_form, edit_invoice=edit_invoice,
                    csv_dataset="payments")
    return render(request, "portal/college_payments.html", ctx)


@college_account_required
def college_placements(request):
    profile = _college_workspace(request)
    placements = profile.placements.all()
    management = _college_record_context(request, profile, PlacementRecord, PlacementRecordForm, "college_placements")
    if not isinstance(management, dict):
        return management
    total_placed = sum(p.students_placed for p in placements)
    ctx = _page_ctx(profile, COLLEGE_NAV, "Placements", "Placements",
                    f"{total_placed} students placed so far", "College Admin",
                    placements=placements, total_placed=total_placed,
                    csv_dataset="placements", **management)
    return render(request, "portal/college_placements.html", ctx)


@college_account_required
def college_reports(request):
    profile = _college_workspace(request)
    quick_reports = profile.quick_reports.all()
    management = _college_record_context(request, profile, CollegeQuickReport, CollegeQuickReportForm, "college_reports")
    if not isinstance(management, dict):
        return management
    ctx = _page_ctx(profile, COLLEGE_NAV, "Reports & Analytics", "Reports & Analytics",
                    "Download or view detailed reports", "College Admin", quick_reports=quick_reports,
                    csv_dataset="reports", **management)
    return render(request, "portal/college_reports.html", ctx)


@college_account_required
def college_faculty(request):
    profile = _college_workspace(request)
    faculty = profile.faculty.all()
    syllabus_coverage = profile.syllabus_coverage.all()
    management = _college_record_context(request, profile, Faculty, FacultyForm, "college_faculty")
    if not isinstance(management, dict):
        return management
    ctx = _page_ctx(profile, COLLEGE_NAV, "Trainer Performance", "Trainer Performance",
                    f"{faculty.count()} trainers", _college_role_label(request), faculty=faculty,
                    syllabus_coverage=syllabus_coverage, csv_dataset="faculty", **management)
    return render(request, "portal/college_faculty.html", ctx)


@college_account_required
def college_syllabus(request):
    profile = _college_workspace(request)
    coverage = profile.syllabus_coverage.all()
    management = _college_record_context(request, profile, SyllabusCoverage, SyllabusCoverageForm, "college_syllabus")
    if not isinstance(management, dict):
        return management
    ctx = _page_ctx(profile, COLLEGE_NAV, "Syllabus Coverage", "Syllabus Coverage",
                    f"{coverage.count()} subjects tracked", "College Admin", coverage=coverage,
                    csv_dataset="syllabus", **management)
    return render(request, "portal/college_syllabus.html", ctx)


@college_account_required
def college_notifications(request):
    profile = _college_workspace(request)
    notifications = profile.notifications.all()
    notifications.filter(is_read=False).update(is_read=True)
    ctx = _page_ctx(profile, COLLEGE_NAV, "Notifications", "Notifications",
                    "Recent platform notifications", "College Admin", notifications=notifications)
    return render(request, "portal/college_notifications.html", ctx)


@college_account_required
def college_settings(request):
    profile = _college_workspace(request)
    if request.method == "POST":
        profile.college_name = request.POST.get("college_name", profile.college_name).strip()
        profile.location = request.POST.get("location", profile.location).strip()
        profile.academic_year = request.POST.get("academic_year", profile.academic_year).strip()
        profile.semester_label = request.POST.get("semester_label", profile.semester_label).strip()
        profile.save()
        messages.success(request, "Settings updated successfully.")
        return redirect("college_settings")
    ctx = _page_ctx(profile, COLLEGE_NAV, "Settings", "Settings", "Manage your college profile", "College Admin")
    return render(request, "portal/college_settings.html", ctx)


# =========================================================
# TRAINER — sub-pages
# =========================================================

@login_required
def trainer_batches(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    batches = profile.batches.all()
    ctx = _page_ctx(profile, TRAINER_NAV, "My Batches", "My Batches",
                    f"{batches.count()} active batches", "Trainer", batches=batches)
    return render(request, "portal/trainer_batches.html", ctx)


@login_required
def trainer_attendance(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    batches = profile.batches.all()
    entries = BatchAttendanceEntry.objects.filter(batch__trainer=profile).select_related("batch")
    ctx = _page_ctx(profile, TRAINER_NAV, "Attendance", "Attendance",
                    "Attendance across all your batches", "Trainer", batches=batches, entries=entries)
    return render(request, "portal/trainer_attendance.html", ctx)


@trainer_account_required
def trainer_assessments(request):
    profile = request.user.trainer_profile
    assessments = profile.assessments.all()
    tests = profile.online_tests.all()
    colleges = CollegeProfile.objects.filter(user__admin_profile__isnull=True, user__is_staff=False)
    schedule_form = OnlineTestForm()
    schedule_form.fields["college"].queryset = colleges
    errors = []

    if request.method == "POST":
        schedule_form = OnlineTestForm(request.POST)
        schedule_form.fields["college"].queryset = colleges
        prompts = request.POST.getlist("question_prompt")
        types = request.POST.getlist("question_type")
        options_rows = request.POST.getlist("question_options")
        answers_rows = request.POST.getlist("question_answers")
        points_rows = request.POST.getlist("question_points")
        question_rows = []
        if not schedule_form.is_valid():
            errors.extend(f"{field}: {error}" for field, field_errors in schedule_form.errors.items() for error in field_errors)
        is_external_assessment = bool(request.POST.get("external_url", "").strip())
        if not is_external_assessment and (not prompts or not any(prompt.strip() for prompt in prompts)):
            errors.append("Add at least one question.")

        for index, prompt in enumerate(prompts):
            prompt = prompt.strip()
            if not prompt and not (options_rows[index] if index < len(options_rows) else "").strip() and not (answers_rows[index] if index < len(answers_rows) else "").strip():
                continue
            question_type = types[index] if index < len(types) else ""
            options = [line.strip() for line in (options_rows[index] if index < len(options_rows) else "").splitlines() if line.strip()]
            correct_answers = [line.strip() for line in (answers_rows[index] if index < len(answers_rows) else "").splitlines() if line.strip()]
            try:
                points = int(points_rows[index]) if index < len(points_rows) and points_rows[index] else 1
            except ValueError:
                points = 0
            if not prompt:
                errors.append(f"Question {index + 1}: question text is required.")
            if question_type not in {choice[0] for choice in OnlineTestQuestion.TYPE_CHOICES}:
                errors.append(f"Question {index + 1}: choose a supported question type.")
            if points < 1 or points > 100:
                errors.append(f"Question {index + 1}: points must be between 1 and 100.")
            if question_type in {"single", "multiple", "matching"} and len(options) < 2:
                errors.append(f"Question {index + 1}: add at least two options or items, one per line.")
            if question_type in {"single", "true_false", "short", "multiple", "fill_blank", "numeric", "matching"} and not correct_answers:
                errors.append(f"Question {index + 1}: add at least one correct answer, one per line.")
            if question_type == "single" and len(correct_answers) != 1:
                errors.append(f"Question {index + 1}: multiple choice needs exactly one correct answer.")
            if question_type in {"single", "multiple"} and any(answer not in options for answer in correct_answers):
                errors.append(f"Question {index + 1}: each correct answer must exactly match an option.")
            if question_type == "matching" and (len(correct_answers) != len(options) or set(correct_answers) != set(options)):
                errors.append(f"Question {index + 1}: the correct order must contain each item exactly once.")
            if question_type == "true_false":
                options = ["True", "False"]
                correct_answers = [answer.title() for answer in correct_answers]
                if any(answer not in options for answer in correct_answers):
                    errors.append(f"Question {index + 1}: true/false answer must be True or False.")
            question_rows.append({
                "prompt": prompt, "question_type": question_type,
                "options": options, "correct_answers": correct_answers,
                "points": points,
            })

        if len(question_rows) != len([prompt for prompt in prompts if prompt.strip()]):
            errors.append("Complete or remove each partially filled question row.")

        if not errors and schedule_form.is_valid():
            with transaction.atomic():
                online_test = schedule_form.save(commit=False)
                online_test.trainer = profile
                online_test.save()
                for index, question in enumerate(question_rows):
                    OnlineTestQuestion.objects.create(test=online_test, order=index, **question)
            messages.success(request, "Test scheduled and published to students.")
            return redirect("trainer_test_results", test_id=online_test.pk)

    ctx = _page_ctx(profile, TRAINER_NAV, "Assessments", "Assessments",
                    f"{tests.count()} online tests · {assessments.count()} score summaries",
                    "Trainer", assessments=assessments, tests=tests,
                    schedule_form=schedule_form, question_types=OnlineTestQuestion.TYPE_CHOICES,
                    creation_errors=errors, colleges=colleges)
    return render(request, "portal/trainer_assessments.html", ctx)


@trainer_account_required
def trainer_test_results(request, test_id):
    trainer = request.user.trainer_profile
    online_test = get_object_or_404(trainer.online_tests.prefetch_related("questions", "attempts__student__user"), pk=test_id)
    now = timezone.now()
    results_available = now >= online_test.closes_at
    attempts = online_test.attempts.select_related("student__user").prefetch_related("answers__question")
    ctx = _page_ctx(
        trainer, TRAINER_NAV, "Assessments", online_test.title,
        "Student results" if results_available else "Results will be released after the scheduled end time.",
        "Trainer", online_test=online_test, attempts=attempts,
        results_available=results_available,
    )
    return render(request, "portal/trainer_test_results.html", ctx)


@trainer_account_required
def trainer_review_test_answer(request, test_id, answer_id):
    trainer = request.user.trainer_profile
    online_test = get_object_or_404(trainer.online_tests, pk=test_id)
    if timezone.now() < online_test.closes_at:
        return HttpResponseForbidden("Answers can only be reviewed after the test closes.")
    answer = get_object_or_404(
        OnlineTestAnswer.objects.select_related("attempt", "question"),
        pk=answer_id, attempt__test=online_test,
    )
    if answer.question.question_type not in {"essay", "file"}:
        return HttpResponseForbidden("Only written and file responses need manual review.")
    if request.method == "POST":
        try:
            points = int(request.POST.get("points_awarded", ""))
        except ValueError:
            points = -1
        if points < 0 or points > answer.question.points:
            messages.error(request, f"Score must be between 0 and {answer.question.points}.")
        else:
            answer.points_awarded = points
            answer.reviewed = True
            answer.save(update_fields=["points_awarded", "reviewed"])
            attempt = answer.attempt
            attempt.pending_manual_review = attempt.answers.filter(
                question__question_type__in=["essay", "file"], reviewed=False,
            ).count()
            attempt.score = sum(a.points_awarded for a in attempt.answers.all())
            attempt.save(update_fields=["pending_manual_review", "score"])
            messages.success(request, "Written response scored.")
        return redirect("trainer_test_results", test_id=online_test.pk)
    return HttpResponseForbidden("Submit a score to review this written response.")


@login_required
def trainer_assignments(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    assignments = profile.assignments.all()
    ctx = _page_ctx(profile, TRAINER_NAV, "Assignments", "Assignments",
                    f"{assignments.count()} assignments uploaded", "Trainer", assignments=assignments)
    return render(request, "portal/trainer_assignments.html", ctx)


@login_required
def trainer_students(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    if profile.college_id is None:
        students = StudentProfile.objects.none()
    else:
        students = StudentProfile.objects.select_related("user", "college").filter(college=profile.college).order_by(
            "user__first_name", "user__last_name", "user__username"
        )
    ctx = _page_ctx(profile, TRAINER_NAV, "Student Performance", "Student Performance",
                    f"{students.count()} students in {profile.college.college_name if profile.college else 'your college'}",
                    "Trainer", students=students)
    return render(request, "portal/trainer_students.html", ctx)


@login_required
def trainer_question_bank(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    items = profile.question_bank.all()
    ctx = _page_ctx(profile, TRAINER_NAV, "Question Bank", "Question Bank",
                    f"{items.count()} topics available", "Trainer", items=items)
    return render(request, "portal/trainer_question_bank.html", ctx)


@login_required
def trainer_feedback(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    feedback = profile.training_feedback.select_related("student__user", "college").all()
    ctx = _page_ctx(
        profile, TRAINER_NAV, "Student Feedback", "Student Feedback",
        f"{feedback.count()} student submissions", "Trainer", feedback=feedback,
    )
    return render(request, "portal/trainer_feedback.html", ctx)


@login_required
def trainer_reports(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    trend = profile.trend_points.all()
    trend_json = json.dumps({"labels": [t.month_label for t in trend], "values": [float(t.avg_percentage) for t in trend]})
    ctx = _page_ctx(profile, TRAINER_NAV, "Reports", "Reports",
                    "Your training performance reports", "Trainer", trend_json=trend_json)
    return render(request, "portal/trainer_reports.html", ctx)


@login_required
def trainer_calendar(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    events = profile.calendar_events.all()
    ctx = _page_ctx(profile, TRAINER_NAV, "Training Calendar", "Training Calendar",
                    "Upcoming sessions across your batches", "Trainer", events=events)
    return render(request, "portal/trainer_calendar.html", ctx)


@login_required
def trainer_settings(request):
    profile, _ = TrainerProfile.objects.get_or_create(user=request.user)
    user = profile.user
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "availability":
            raw_date = request.POST.get("availability_date", "").strip()
            if not raw_date:
                messages.error(request, "Please choose a date for availability.")
                return redirect("trainer_settings")
            try:
                availability_date = date.fromisoformat(raw_date)
            except ValueError:
                messages.error(request, "The selected availability date is invalid.")
                return redirect("trainer_settings")
            availability, _ = TrainerAvailability.objects.get_or_create(trainer=profile, date=availability_date)
            availability.is_available = request.POST.get("is_available") not in {"false", "0", "no", "No"}
            availability.note = request.POST.get("availability_note", "").strip()
            availability.save()
            messages.success(request, "Availability updated successfully.")
            return redirect("trainer_settings")

        user.first_name = request.POST.get("first_name", user.first_name).strip()
        user.last_name = request.POST.get("last_name", user.last_name).strip()
        user.email = request.POST.get("email", user.email).strip()
        user.save()
        messages.success(request, "Settings updated successfully.")
        return redirect("trainer_settings")

    availability_entries = profile.availability.order_by("date")
    ctx = _page_ctx(profile, TRAINER_NAV, "Settings", "Settings", "Manage your trainer account", "Trainer",
                    availability_entries=availability_entries)
    return render(request, "portal/trainer_settings.html", ctx)


# =========================================================
# COMPANY — sub-pages
# =========================================================

@login_required
def company_search(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    candidates = profile.candidates.all()

    dept = request.GET.get("department", "").strip()
    min_score = request.GET.get("min_score", "").strip()
    if dept:
        candidates = candidates.filter(department__iexact=dept)
    if min_score.isdigit():
        candidates = [c for c in candidates if c.overall_score >= int(min_score)]

    all_departments = sorted(set(c.department for c in profile.candidates.all()))
    ctx = _page_ctx(profile, COMPANY_NAV, "Search Students", "Search Students",
                    "Filter and find the right candidates", "Company / HR",
                    candidates=candidates, all_departments=all_departments,
                    selected_department=dept, min_score=min_score)
    return render(request, "portal/company_search.html", ctx)


@login_required
def company_shortlisted(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    candidates = profile.candidates.filter(shortlist_status="shortlisted")
    ctx = _page_ctx(profile, COMPANY_NAV, "Shortlisted Candidates", "Shortlisted Candidates",
                    f"{candidates.count()} candidates shortlisted", "Company / HR", candidates=candidates)
    return render(request, "portal/company_shortlisted.html", ctx)


@login_required
def company_interviews(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    interviews = profile.interviews.all()
    ctx = _page_ctx(profile, COMPANY_NAV, "Interviews", "Interviews",
                    f"{interviews.count()} interviews total", "Company / HR", interviews=interviews)
    return render(request, "portal/company_interviews.html", ctx)


@login_required
def company_drives(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    drives = profile.job_drives.all()
    ctx = _page_ctx(profile, COMPANY_NAV, "Job Drives", "Job Drives",
                    f"{drives.count()} drives", "Company / HR", drives=drives)
    return render(request, "portal/company_drives.html", ctx)


@login_required
def company_offers(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    offers = profile.offers.all()
    ctx = _page_ctx(profile, COMPANY_NAV, "Offers", "Offers",
                    f"{offers.count()} offers extended", "Company / HR", offers=offers)
    return render(request, "portal/company_offers.html", ctx)


@login_required
def company_reports(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    candidates = profile.candidates.all()
    interviews = profile.interviews.all()
    ctx = _page_ctx(profile, COMPANY_NAV, "Reports", "Reports",
                    "Your hiring pipeline at a glance", "Company / HR",
                    total_candidates=candidates.count(), total_interviews=interviews.count(),
                    hired=profile.hired)
    return render(request, "portal/company_reports.html", ctx)


@login_required
def company_profile_view(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    if request.method == "POST":
        profile.company_name = request.POST.get("company_name", profile.company_name).strip()
        profile.save()
        messages.success(request, "Company profile updated successfully.")
        return redirect("company_profile")
    ctx = _page_ctx(profile, COMPANY_NAV, "Company Profile", "Company Profile",
                    "Manage your company details", "Company / HR")
    return render(request, "portal/company_profile.html", ctx)


@login_required
def company_settings(request):
    profile, _ = CompanyProfile.objects.get_or_create(user=request.user)
    user = profile.user
    if request.method == "POST":
        user.first_name = request.POST.get("first_name", user.first_name).strip()
        user.email = request.POST.get("email", user.email).strip()
        user.save()
        messages.success(request, "Settings updated successfully.")
        return redirect("company_settings")
    ctx = _page_ctx(profile, COMPANY_NAV, "Settings", "Settings", "Manage your account", "Company / HR")
    return render(request, "portal/company_settings.html", ctx)

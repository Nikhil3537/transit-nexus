import json
import re
import secrets
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta

from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.views import PasswordChangeView
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden
from django.http import FileResponse, Http404
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.utils.text import slugify

from .models import (
    StudentProfile,
    Assignment,
    Certificate,
    Message,
    CalendarEvent,
    Payment,
    Skill,
    DailyAttendance,
)
from portal.models import ACADEMIC_YEAR_CHOICES, AdminStudentRecord, CollegeProfile, OnlineTest, OnlineTestAnswer, OnlineTestAttempt, TrainingFeedback
from portal.forms import ACADEMIC_PROGRAMME_CHOICES, TrainingFeedbackForm


DEFAULT_DEPARTMENT_NAMES = [
    value
    for _group_label, group_choices in ACADEMIC_PROGRAMME_CHOICES
    for value, _display_name in group_choices
    if value != "__custom__"
]


def _generate_name_based_username(first_name, last_name):
    """Create a readable student username from the student's name."""
    username_base = slugify(f"{first_name} {last_name}") or "student"
    username = username_base[:150]
    suffix = 2
    while User.objects.filter(username__iexact=username).exists():
        suffix_text = f"-{suffix}"
        username = f"{username_base[:150 - len(suffix_text)]}{suffix_text}"
        suffix += 1
    return username


def _redirect_for_role(user):
    """Send each authenticated user to the dashboard matching their role."""

    # ADMIN
    if user.is_superuser or user.is_staff or hasattr(user, "admin_profile"):
        return redirect("admin_dashboard")

    # COLLEGE
    if hasattr(user, "college_profile"):
        return redirect("college_dashboard")

    # TRAINER
    if hasattr(user, "trainer_profile"):
        return redirect("trainer_dashboard")

    # COMPANY
    if hasattr(user, "company_profile"):
        return redirect("company_dashboard")

    # STUDENT
    if hasattr(user, "profile"):
        return redirect("dashboard")

    # UNKNOWN ROLE
    return redirect("login")


def login_view(request):
    if request.user.is_authenticated:
        return _redirect_for_role(request.user)

    login_role = request.POST.get("login_role", request.GET.get("role", "college")).strip().lower()
    if login_role not in {"admin", "college", "trainer", "student"}:
        login_role = "college"

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user is not None:
            is_admin = user.is_staff or user.is_superuser or hasattr(user, "admin_profile")
            profile_attr = {
                "college": "college_profile",
                "trainer": "trainer_profile",
                "student": "profile",
            }.get(login_role)
            has_expected_account = is_admin if login_role == "admin" else hasattr(user, profile_attr)
            if not has_expected_account:
                messages.error(request, f"This account is not a {login_role} account. Please choose the correct account type.")
            login(request, user)
            if login_role == "student" and user.profile.must_change_password:
                return redirect("password_change")
            return _redirect_for_role(user)
        if User.objects.filter(username=username, is_active=False).exists():
            messages.error(request, "This account is waiting for administrator approval.")
        else:
            messages.error(request, "Invalid username or password.")

    return render(request, "dashboard/login.html", {"login_role": login_role})


def student_register_view(request):
    if request.user.is_authenticated:
        return _redirect_for_role(request.user)

    colleges = list(
        CollegeProfile.objects.select_related("user").prefetch_related("departments").filter(
            user__is_active=True,
            user__is_staff=False,
            user__admin_profile__isnull=True,
        ).order_by("college_name", "pk")
    )
    departments_by_college = {}
    for college in colleges:
        department_names = {
            department.name.strip()
            for department in college.departments.all()
            if department.name and department.name.strip()
        }
        department_names.update(
            name.strip()
            for name in AdminStudentRecord.objects.filter(college_name__iexact=college.college_name)
            .values_list("department", flat=True)
            if name and name.strip()
        )
        department_names.update(
            name.strip()
            for name in college.students.values_list("department", flat=True)
            if name and name.strip()
        )
        # JVIT's MBA option must remain available even for older workspaces
        # whose department row was created as just "MBA" or is missing.
        college_name_key = college.college_name.casefold()
        if "jvit" in college_name_key or "jnanavikas" in college_name_key:
            department_names = {
                "MBA (Master of Business Administration)"
                if name.casefold() == "mba" else name
                for name in department_names
            }
            department_names.add("MBA (Master of Business Administration)")
        departments_by_college[str(college.pk)] = sorted(department_names, key=str.casefold)

    legacy_departments = {
        "engineering": "Engineering",
        "arts and commerce": "Arts & Commerce",
        "pharmacy": "Pharmacy",
        "allied health science": "Allied Health Science",
        "architecture and design": "Architecture & Design",
        "nursing": "Nursing",
        "management": "Management",
    }
    form_values = {
        field: request.POST.get(field, "").strip()
        for field in ("username", "first_name", "last_name", "email", "phone", "college_id", "department_name", "academic_year")
    } if request.method == "POST" else {}

    if request.method == "POST":
        username = form_values["username"]
        password = request.POST.get("password", "")
        generate_credentials = request.POST.get("generate_credentials") == "on"
        college_id = form_values["college_id"]
        if not college_id:
            college_name = request.POST.get("college_name", "").strip()
            college = next((item for item in colleges if item.college_name.casefold() == college_name.casefold()), None)
        else:
            college = next((item for item in colleges if str(item.pk) == college_id), None)
        department_name = form_values["department_name"] or request.POST.get("department", "").strip()
        academic_year = form_values["academic_year"]
        valid_academic_years = {value for value, _label in ACADEMIC_YEAR_CHOICES}
        valid_department_names = departments_by_college.get(str(college.pk), []) if college else []
        has_configured_departments = college.departments.exists() if college else False
        canonical_legacy_name = legacy_departments.get(department_name.casefold())

        if generate_credentials:
            username = _generate_name_based_username(
                form_values["first_name"], form_values["last_name"],
            )
            password = secrets.token_hex(2)

        if generate_credentials and not form_values["first_name"]:
            messages.error(request, "Enter your first name to generate a username from it.")
        elif not username or not password:
            messages.error(request, "Username and password are required.")
        elif college is None:
            messages.error(request, "Choose a college from the list.")
        elif academic_year not in valid_academic_years:
            messages.error(request, "Choose a valid academic year.")
        elif (
            (has_configured_departments and not department_name)
            or (department_name and department_name not in valid_department_names and not (
                not has_configured_departments and canonical_legacy_name
            ))
        ):
            messages.error(request, "Choose a department that belongs to the selected college.")
        elif User.objects.filter(username__iexact=username).exists():
            messages.error(request, f"Username '{username}' is already taken.")
        else:
            department_name = department_name if department_name in valid_department_names else canonical_legacy_name or "Unassigned"
            with transaction.atomic():
                user = User.objects.create_user(
                    username=username,
                    password=password,
                    first_name=form_values["first_name"],
                    last_name=form_values["last_name"],
                    email=form_values["email"],
                    is_active=False,
                )
                StudentProfile.objects.create(
                    user=user,
                    college=college,
                    department=department_name,
                    phone=form_values["phone"],
                    academic_year=academic_year,
                    must_change_password=generate_credentials,
                )
                AdminStudentRecord.objects.create(
                    name=user.get_full_name() or user.username,
                    college_name=college.college_name,
                    department=department_name,
                    status="Pending",
                )
            credential_note = (
                f" Generated username: {username}; temporary password: {password}."
                if generate_credentials else ""
            )
            messages.success(
                request,
                "Your student account has been created. Please wait for college or administrator approval before signing in."
                + credential_note,
            )
            return redirect("login")

    return render(request, "dashboard/student_register.html", {
        "form_values": form_values,
        "colleges": colleges,
        "departments_by_college": departments_by_college,
        "academic_year_choices": ACADEMIC_YEAR_CHOICES,
    })


class StudentPasswordChangeView(PasswordChangeView):
    template_name = "dashboard/password_change.html"
    form_class = PasswordChangeForm
    success_url = "/"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("login")
        if not hasattr(request.user, "profile"):
            return _redirect_for_role(request.user)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        response = super().form_valid(form)
        profile = self.request.user.profile
        if profile.must_change_password:
            profile.must_change_password = False
            profile.save(update_fields=["must_change_password"])
        messages.success(self.request, "Your password has been changed successfully.")
        return response

def logout_view(request):
    logout(request)
    return redirect("login")


def _base_context(profile):
    """Common context every page needs (unread message badge, etc.)"""
    college = profile.college
    configured_semester = (
        college.semester_label
        if college and college.semester_label
        else profile.semester_label
    ).strip()
    # The 2025-27 cohort is in its third semester (Odd Semester).
    if college and college.academic_year == "2025-27":
        display_semester_label = "Semester 3"
    else:
        semester_match = re.search(r"\b([1-9]|[1-9][0-9]+)\b", configured_semester)
        if semester_match:
            display_semester_label = f"Semester {semester_match.group(1)}"
        elif configured_semester.casefold().startswith("odd"):
            display_semester_label = "Semester 1"
        elif configured_semester.casefold().startswith("even"):
            display_semester_label = "Semester 2"
        else:
            display_semester_label = configured_semester or "Semester 1"
    return {
        "profile": profile,
        "show_college_brand_logo": bool(
            college and college.college_name.strip().casefold() == "anrvsa"
        ),
        "display_semester_label": display_semester_label,
        "display_semester_range": college.academic_year if college else profile.semester_range,
        "unread_message_count": profile.messages.filter(is_read=False).count(),
    }


@login_required
def student_colleges_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    colleges = [profile.college] if profile.college else []

    context = {
        **_base_context(profile),
        "active_page": "student_colleges",
        "page_title": "My College",
        "page_subtitle": "Your assigned college details",
        "colleges": colleges,
    }
    return render(request, "dashboard/student_colleges.html", context)


@login_required
def student_dashboard(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    college_year = profile.academic_year or (profile.college.academic_year if profile.college else "")
    valid_years = {value for value, _label in ACADEMIC_YEAR_CHOICES}
    year_choices = list(ACADEMIC_YEAR_CHOICES)
    if college_year and college_year not in valid_years:
        year_choices.insert(0, (college_year, college_year))
    selected_academic_year = request.GET.get("academic_year", "").strip()
    if selected_academic_year not in valid_years and selected_academic_year != college_year:
        selected_academic_year = college_year
    has_year_data = not college_year or selected_academic_year == college_year

    colleges = [profile.college] if profile.college else []
    enrollments = profile.enrollments.select_related("course").all() if has_year_data else profile.enrollments.none()
    attendance_records = list(profile.attendance_records.all()) if has_year_data else []
    daily_attendance_records = list(profile.daily_attendance.all()) if has_year_data else []
    daily_attendance = daily_attendance_records[:12]
    assessments = list(profile.assessments.all()) if has_year_data else []
    strengths = profile.strengths.all() if has_year_data else profile.strengths.none()
    improvements = profile.improvement_areas.all() if has_year_data else profile.improvement_areas.none()
    activities = profile.activities.all()[:6] if has_year_data else profile.activities.none()

    # ---- Attendance summary ----
    if daily_attendance_records:
        total_classes = len(daily_attendance_records)
        total_present = sum(record.is_present for record in daily_attendance_records)
        total_absent = total_classes - total_present
        total_late = 0
    else:
        total_classes = sum(a.total_classes for a in attendance_records)
        total_present = sum(a.present for a in attendance_records)
        total_absent = sum(a.absent for a in attendance_records)
        total_late = sum(a.late for a in attendance_records)
    overall_attendance = round((total_present / total_classes) * 100) if total_classes else 0

    attendance_trend = {
        "labels": [a.month_label for a in attendance_records],
        "values": [a.percentage for a in attendance_records],
    }

    # ---- Assessment summary ----
    completed_assessments = [a for a in assessments if a.status == "completed"]
    pending_assessments = [a for a in assessments if a.status == "pending"]
    scored = [a for a in completed_assessments if a.score is not None]
    average_score = round(sum(a.score_percentage for a in scored) / len(scored), 1) if scored else 0

    buckets = {"Excellent": 0, "Good": 0, "Average": 0, "Needs Improvement": 0}
    for a in scored:
        buckets[a.performance_label] += 1
    total_scored = len(scored) or 1
    score_distribution = [
        {"label": k, "count": v, "pct": round(v / total_scored * 100)} for k, v in buckets.items()
    ]

    score_trend_source = sorted(scored, key=lambda a: a.date)[-4:]
    score_trend = {
        "labels": [a.date.strftime("%b") for a in score_trend_source],
        "values": [a.score_percentage for a in score_trend_source],
    }

    # ---- Overall grade ----
    if average_score >= 90:
        overall_grade, grade_label = "A+", "Outstanding"
    elif average_score >= 80:
        overall_grade, grade_label = "A", "Very Good"
    elif average_score >= 70:
        overall_grade, grade_label = "B", "Good"
    elif average_score >= 50:
        overall_grade, grade_label = "C", "Average"
    else:
        overall_grade, grade_label = "D", "Needs Work"

    recent_assessments = assessments[:5]

    context = {
        **_base_context(profile),
        "academic_year_choices": year_choices,
        "selected_academic_year": selected_academic_year,
        "has_year_data": has_year_data,
        "active_page": "dashboard",
        "colleges": colleges,
        "enrollments": enrollments,
        "courses_enrolled": enrollments.count(),
        "overall_attendance": overall_attendance,
        "total_classes": total_classes,
        "total_present": total_present,
        "total_absent": total_absent,
        "total_late": total_late,
        "attendance_trend_json": json.dumps(attendance_trend),
        "daily_attendance": daily_attendance,
        "assessments_taken": len(assessments),
        "assessments_completed": len(completed_assessments),
        "assessments_pending": len(pending_assessments),
        "average_score": average_score,
        "score_distribution": score_distribution,
        "score_trend_json": json.dumps(score_trend),
        "overall_grade": overall_grade,
        "grade_label": grade_label,
        "recent_assessments": recent_assessments,
        "strengths": strengths,
        "improvements": improvements,
        "activities": activities,
        "total_learning_hours": profile.total_learning_hours,
    }
    return render(request, "dashboard/student_dashboard.html", context)


@login_required
def training_feedback_view(request):
    if not _require_student(request):
        return HttpResponseForbidden("Student access is required.")
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    if profile.college_id is None:
        return HttpResponseForbidden("A college must be assigned before submitting feedback.")
    if request.method == "POST":
        form = TrainingFeedbackForm(request.POST, college=profile.college)
        if form.is_valid():
            feedback = form.save(commit=False)
            feedback.student = profile
            feedback.college = profile.college
            feedback.academic_year = profile.academic_year or profile.college.academic_year
            feedback.student_name = profile.user.get_full_name() or profile.user.username
            feedback.usn = profile.user.username
            feedback.branch = profile.department
            feedback.trainer_name = feedback.trainer.user.get_full_name() or feedback.trainer.user.username
            feedback.save()
            messages.success(request, "Thank you. Your training feedback was submitted successfully.")
            return redirect("training_feedback")
    else:
        form = TrainingFeedbackForm(college=profile.college)
    context = {
        **_base_context(profile),
        "active_page": "training_feedback",
        "page_title": "Training Feedback",
        "page_subtitle": "Submit feedback at the end of today’s training session",
        "feedback_form": form,
    }
    return render(request, "dashboard/training_feedback.html", context)


@login_required
def profile_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    user = profile.user

    if request.method == "POST":
        user.first_name = request.POST.get("first_name", user.first_name).strip()
        user.last_name = request.POST.get("last_name", user.last_name).strip()
        user.email = request.POST.get("email", user.email).strip()
        user.save()
        messages.success(request, "Profile updated successfully.")
        return redirect("profile")

    context = {
        **_base_context(profile),
        "active_page": "profile",
        "page_title": "My Profile",
        "page_subtitle": "Manage your personal information",
        "courses_enrolled": profile.enrollments.count(),
        "certificates_count": profile.certificates.count(),
    }
    return render(request, "dashboard/profile.html", context)


@login_required
def courses_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    enrollments = profile.enrollments.select_related("course").all()
    context = {
        **_base_context(profile),
        "active_page": "courses",
        "page_title": "My Courses",
        "page_subtitle": f"You are enrolled in {enrollments.count()} courses",
        "enrollments": enrollments,
    }
    return render(request, "dashboard/courses.html", context)


@login_required
def live_classes_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    today = timezone.localdate()
    events = profile.events.filter(event_type="class")
    upcoming = events.filter(date__gte=today)
    past = events.filter(date__lt=today)
    context = {
        **_base_context(profile),
        "active_page": "live_classes",
        "page_title": "Live Classes",
        "page_subtitle": "Join scheduled sessions with your instructors",
        "upcoming": upcoming,
        "past": past,
    }
    return render(request, "dashboard/live_classes.html", context)


@login_required
def attendance_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    today = timezone.localdate()
    if request.method == "POST":
        if request.POST.get("action") == "toggle_daily_attendance":
            record, created = DailyAttendance.objects.get_or_create(
                student=profile, date=today, session_label="Regular Session",
            )
            if not created:
                record.is_present = not record.is_present
                record.save(update_fields=["is_present"])
            messages.success(request, "Attendance marked present for today." if record.is_present else "Today's attendance marked off.")
        return redirect("attendance")
    today_attendance = DailyAttendance.objects.filter(
        student=profile, date=today, session_label="Regular Session",
    ).first()
    records = list(profile.attendance_records.all())
    daily_records = list(profile.daily_attendance.all())
    if daily_records:
        total_classes = len(daily_records)
        total_present = sum(record.is_present for record in daily_records)
        total_absent = total_classes - total_present
        total_late = 0
    else:
        total_classes = sum(a.total_classes for a in records)
        total_present = sum(a.present for a in records)
        total_absent = sum(a.absent for a in records)
        total_late = sum(a.late for a in records)
    overall_attendance = round((total_present / total_classes) * 100) if total_classes else 0

    trend = {
        "labels": [a.month_label for a in records],
        "values": [a.percentage for a in records],
    }

    context = {
        **_base_context(profile),
        "active_page": "attendance",
        "page_title": "My Attendance",
        "page_subtitle": "Track your attendance across all courses",
        "records": records,
        "today_attendance": today_attendance,
        "daily_attendance": list(profile.daily_attendance.all()[:30]),
        "today": today,
        "total_classes": total_classes,
        "total_present": total_present,
        "total_absent": total_absent,
        "total_late": total_late,
        "overall_attendance": overall_attendance,
        "trend_json": json.dumps(trend),
    }
    return render(request, "dashboard/attendance.html", context)


@login_required
def assessments_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    assessments = profile.assessments.all()
    completed = assessments.filter(status="completed")
    pending = assessments.filter(status="pending")
    context = {
        **_base_context(profile),
        "active_page": "assessments",
        "page_title": "Assessments",
        "page_subtitle": f"{completed.count()} completed &middot; {pending.count()} pending",
        "assessments": assessments,
    }
    return render(request, "dashboard/assessments.html", context)


@login_required
def trainer_directory_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    from portal.models import TrainerAvailability, TrainerProfile

    query = request.GET.get("q", "").strip()
    selected_date_raw = request.GET.get("date", "").strip()
    selected_date = None
    if selected_date_raw:
        try:
            selected_date = date.fromisoformat(selected_date_raw)
        except ValueError:
            selected_date = None

    trainers = TrainerProfile.objects.select_related("user", "college").all()
    if profile.college_id:
        trainers = trainers.filter(college=profile.college)

    trainers = list(trainers)
    if query:
        trainer_query = query.casefold()
        trainers = [
            trainer for trainer in trainers
            if trainer_query in (trainer.user.get_full_name() or "").casefold()
            or trainer_query in (trainer.user.username or "").casefold()
            or trainer_query in (trainer.user.email or "").casefold()
            or (trainer.college and trainer_query in trainer.college.college_name.casefold())
        ]

    if selected_date:
        availability_by_trainer = {
            item.trainer_id: item for item in TrainerAvailability.objects.filter(date=selected_date, trainer__in=trainers)
        }
        for trainer in trainers:
            availability = availability_by_trainer.get(trainer.pk)
            trainer.is_available_on_date = availability.is_available if availability else True
            trainer.availability_status = "Available" if trainer.is_available_on_date else "Not available"
            trainer.availability_note = availability.note if availability else "Open for booking"
    else:
        for trainer in trainers:
            trainer.is_available_on_date = True
            trainer.availability_status = "Available"
            trainer.availability_note = "Open for booking"

    context = {
        **_base_context(profile),
        "active_page": "trainers",
        "page_title": "Trainers",
        "page_subtitle": "Search and connect with available trainers",
        "trainers": trainers,
        "query": query,
        "selected_date": selected_date.isoformat() if selected_date else "",
        "trainer_count": len(trainers),
    }
    return render(request, "dashboard/trainers.html", context)


def _require_student(request):
    user = request.user
    return not (
        user.is_staff
        or hasattr(user, "admin_profile")
        or hasattr(user, "college_profile")
        or hasattr(user, "trainer_profile")
        or hasattr(user, "company_profile")
    ) and not user.is_anonymous


def _normalize_answer(value):
    return " ".join(str(value).strip().casefold().split())


def _answers_match(question, submitted):
    expected = [str(value).strip() for value in question.correct_answers]
    if question.question_type == "multiple":
        return {_normalize_answer(value) for value in expected} == {_normalize_answer(value) for value in submitted}
    if question.question_type == "matching":
        return [_normalize_answer(value) for value in expected] == [_normalize_answer(value) for value in submitted]
    if question.question_type == "numeric":
        for expected_value in expected:
            try:
                if Decimal(str(submitted[0])) == Decimal(expected_value):
                    return True
            except (InvalidOperation, IndexError):
                continue
        return False
    return len(submitted) == 1 and any(_normalize_answer(submitted[0]) == _normalize_answer(value) for value in expected)


@login_required
def scheduled_tests_view(request):
    if not _require_student(request):
        return HttpResponseForbidden("Student access is required.")
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    now = timezone.now()
    tests = OnlineTest.objects.select_related("trainer__user").prefetch_related("questions").filter(college=profile.college) if profile.college_id else OnlineTest.objects.none()
    attempts = {attempt.test_id: attempt for attempt in profile.online_test_attempts.select_related("test")}
    rows = [{"test": online_test, "attempt": attempts.get(online_test.pk)} for online_test in tests]
    context = {
        **_base_context(profile),
        "active_page": "scheduled_tests",
        "page_title": "Scheduled Tests",
        "page_subtitle": "Take scheduled assessments and review results after they close.",
        "test_rows": rows,
        "now": now,
    }
    return render(request, "dashboard/scheduled_tests.html", context)


@login_required
def take_online_test_view(request, test_id):
    if not _require_student(request):
        return HttpResponseForbidden("Student access is required.")
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    if profile.college_id is None:
        raise Http404("This student account is not assigned to a college.")
    online_test = get_object_or_404(
        OnlineTest.objects.select_related("trainer", "college").prefetch_related("questions"),
        pk=test_id, college=profile.college,
    )
    now = timezone.now()
    attempt = profile.online_test_attempts.filter(test=online_test).first()
    results_released = now >= online_test.closes_at
    available = online_test.opens_at <= now < online_test.closes_at
    if request.method == "GET" and attempt and attempt.status == "in_progress":
        deadline = min(attempt.started_at + timedelta(minutes=online_test.duration_minutes), online_test.closes_at)
        if now >= deadline:
            for question in online_test.questions.all():
                OnlineTestAnswer.objects.get_or_create(attempt=attempt, question=question)
            attempt.status = "submitted"
            attempt.submitted_at = deadline
            attempt.score = 0
            attempt.possible_points = sum(question.points for question in online_test.questions.all())
            attempt.pending_manual_review = 0
            attempt.save(update_fields=["status", "submitted_at", "score", "possible_points", "pending_manual_review"])

    if request.method == "POST":
        if attempt is None or attempt.status != "in_progress":
            return HttpResponseForbidden("There is no active attempt for this test.")
        deadline = min(attempt.started_at + timedelta(minutes=online_test.duration_minutes), online_test.closes_at)
        if now > deadline + timedelta(seconds=5):
            for question in online_test.questions.all():
                OnlineTestAnswer.objects.get_or_create(attempt=attempt, question=question)
            attempt.status = "submitted"
            attempt.submitted_at = deadline
            attempt.score = 0
            attempt.possible_points = sum(question.points for question in online_test.questions.all())
            attempt.pending_manual_review = 0
            attempt.save(update_fields=["status", "submitted_at", "score", "possible_points", "pending_manual_review"])
            messages.info(request, "The test deadline passed before submission. No late answers were accepted.")
            return redirect("take_online_test", test_id=online_test.pk)
        for question in online_test.questions.filter(question_type="file"):
            uploaded_file = request.FILES.get(f"answer_{question.pk}")
            if uploaded_file:
                suffix = uploaded_file.name.rsplit(".", 1)[-1].casefold() if "." in uploaded_file.name else ""
                if uploaded_file.size > 10 * 1024 * 1024 or suffix not in {"pdf", "png", "jpg", "jpeg", "doc", "docx"}:
                    messages.error(request, "File answers must be PDF, image, or Word files up to 10 MB.")
                    return redirect("take_online_test", test_id=online_test.pk)
        with transaction.atomic():
            earned = 0
            possible = 0
            manual_count = 0
            for question in online_test.questions.all():
                possible += question.points
                field_name = f"answer_{question.pk}"
                uploaded_file = None
                if question.question_type in {"single", "multiple", "true_false"}:
                    responses = request.POST.getlist(field_name)
                elif question.question_type == "file":
                    uploaded_file = request.FILES.get(field_name)
                    responses = [uploaded_file.name] if uploaded_file else []
                else:
                    value = request.POST.get(field_name, "").strip()
                    responses = [line.strip() for line in value.splitlines() if line.strip()] if question.question_type == "matching" else ([value] if value else [])
                answer = OnlineTestAnswer.objects.filter(attempt=attempt, question=question).first()
                if answer is None:
                    answer = OnlineTestAnswer(attempt=attempt, question=question)
                answer.response = responses
                if question.question_type in {"essay", "file"}:
                    answer.points_awarded = 0
                    answer.reviewed = False
                    if uploaded_file:
                        answer.uploaded_file = uploaded_file
                    if responses or uploaded_file:
                        manual_count += 1
                else:
                    is_correct = _answers_match(question, responses)
                    answer.points_awarded = question.points if is_correct else 0
                    answer.reviewed = True
                answer.save()
                earned += answer.points_awarded
            attempt.status = "submitted"
            attempt.submitted_at = min(now, deadline)
            attempt.score = earned
            attempt.possible_points = possible
            attempt.pending_manual_review = manual_count
            attempt.save(update_fields=["status", "submitted_at", "score", "possible_points", "pending_manual_review"])
        return redirect("take_online_test", test_id=online_test.pk)

    if attempt is None and available:
        attempt = OnlineTestAttempt.objects.create(test=online_test, student=profile)

    deadline = min(attempt.started_at + timedelta(minutes=online_test.duration_minutes), online_test.closes_at) if attempt and attempt.status == "in_progress" else None
    answers = {answer.question_id: answer for answer in attempt.answers.all()} if attempt else {}
    context = {
        **_base_context(profile),
        "active_page": "scheduled_tests",
        "online_test": online_test,
        "attempt": attempt,
        "available": available,
        "results_released": results_released,
        "now": now,
        "deadline": deadline,
        "answers": answers,
        "questions": online_test.questions.all(),
        "total_points": sum(question.points for question in online_test.questions.all()),
    }
    return render(request, "dashboard/take_online_test.html", context)


@login_required
def download_test_answer_file(request, answer_id):
    if not _require_student(request) and not hasattr(request.user, "trainer_profile"):
        return HttpResponseForbidden("Test participant access is required.")
    answer = get_object_or_404(
        OnlineTestAnswer.objects.select_related("attempt__student", "attempt__test__trainer"),
        pk=answer_id,
    )
    is_student_owner = hasattr(request.user, "profile") and answer.attempt.student.user_id == request.user.pk
    is_test_trainer = hasattr(request.user, "trainer_profile") and answer.attempt.test.trainer.user_id == request.user.pk
    if not (is_student_owner or is_test_trainer):
        return HttpResponseForbidden("You cannot access this answer file.")
    if not answer.uploaded_file:
        raise Http404("No file was uploaded for this answer.")
    if is_student_owner and timezone.now() < answer.attempt.test.closes_at:
        return HttpResponseForbidden("Answer files are available after the test closes.")
    return FileResponse(answer.uploaded_file.open("rb"), as_attachment=True, filename=answer.uploaded_file.name.rsplit("/", 1)[-1])


@login_required
def results_reports_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    college_year = profile.academic_year or (profile.college.academic_year if profile.college else "")
    valid_years = {value for value, _label in ACADEMIC_YEAR_CHOICES}
    year_choices = list(ACADEMIC_YEAR_CHOICES)
    if college_year and college_year not in valid_years:
        year_choices.insert(0, (college_year, college_year))
    selected_academic_year = request.GET.get("academic_year", "").strip()
    if selected_academic_year not in valid_years and selected_academic_year != college_year:
        selected_academic_year = college_year
    has_year_data = not college_year or selected_academic_year == college_year
    enrollments = profile.enrollments.select_related("course").all() if has_year_data else profile.enrollments.none()
    assessments = list(profile.assessments.filter(status="completed", score__isnull=False)) if has_year_data else []

    trend_source = sorted(assessments, key=lambda a: a.date)[-6:]
    trend = {
        "labels": [a.date.strftime("%d %b") for a in trend_source],
        "values": [a.score_percentage for a in trend_source],
    }
    avg_score = round(sum(a.score_percentage for a in assessments) / len(assessments), 1) if assessments else 0

    context = {
        **_base_context(profile),
        "academic_year_choices": year_choices,
        "selected_academic_year": selected_academic_year,
        "has_year_data": has_year_data,
        "active_page": "results_reports",
        "page_title": "Results & Reports",
        "page_subtitle": "Your academic performance at a glance",
        "enrollments": enrollments,
        "assessments": assessments,
        "avg_score": avg_score,
        "trend_json": json.dumps(trend),
    }
    return render(request, "dashboard/results_reports.html", context)


@login_required
def assignments_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    assignments = profile.assignments.select_related("course").all()
    context = {
        **_base_context(profile),
        "active_page": "assignments",
        "page_title": "Assignments",
        "page_subtitle": f"{assignments.filter(status='submitted').count()} submitted &middot; "
        f"{assignments.exclude(status='submitted').count()} pending",
        "assignments": assignments,
    }
    return render(request, "dashboard/assignments.html", context)


@login_required
def certificates_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    certificates = profile.certificates.all()
    context = {
        **_base_context(profile),
        "active_page": "certificates",
        "page_title": "Certificates",
        "page_subtitle": f"You have earned {certificates.count()} certificates",
        "certificates": certificates,
    }
    return render(request, "dashboard/certificates.html", context)


@login_required
def download_certificate_view(request, certificate_id):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    certificate = get_object_or_404(profile.certificates, pk=certificate_id)
    if certificate.certificate_file:
        filename = certificate.certificate_file.name.rsplit("/", 1)[-1]
        return FileResponse(
            certificate.certificate_file.open("rb"),
            as_attachment=True,
            filename=filename,
        )
    content = (
        "Transit Nexus Certificate\n\n"
        f"This certifies that {profile.user.get_full_name() or profile.user.username} "
        f"has earned {certificate.title}.\n"
        f"Issued by: {certificate.issuer}\n"
        f"Issued date: {certificate.issued_date:%d %b %Y}\n"
        f"Credential ID: {certificate.credential_id or 'Not assigned'}\n"
    )
    response = HttpResponse(content, content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="certificate-{certificate.pk}.txt"'
    return response


@login_required
def learning_path_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    enrollments = profile.enrollments.select_related("course").all()
    context = {
        **_base_context(profile),
        "active_page": "learning_path",
        "page_title": "Learning Path",
        "page_subtitle": "Your roadmap across every enrolled course",
        "enrollments": enrollments,
    }
    return render(request, "dashboard/learning_path.html", context)


@login_required
def skill_progress_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    skills = profile.skills.all()
    strengths = profile.strengths.all()
    improvements = profile.improvement_areas.all()
    context = {
        **_base_context(profile),
        "active_page": "skill_progress",
        "page_title": "Skill Progress",
        "page_subtitle": "How your skills are developing over time",
        "skills": skills,
        "strengths": strengths,
        "improvements": improvements,
    }
    return render(request, "dashboard/skill_progress.html", context)


@login_required
def messages_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    message_list = profile.messages.all()
    # Mark all as read once the student opens the inbox
    message_list.filter(is_read=False).update(is_read=True)
    context = {
        **_base_context(profile),
        "active_page": "messages",
        "page_title": "Messages",
        "page_subtitle": "Conversations with instructors and support",
        "message_list": message_list,
        "unread_message_count": 0,
    }
    return render(request, "dashboard/messages.html", context)


@login_required
def calendar_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    today = timezone.localdate()
    events = profile.events.filter(date__gte=today)
    context = {
        **_base_context(profile),
        "active_page": "calendar",
        "page_title": "Calendar",
        "page_subtitle": "Upcoming classes, exams and deadlines",
        "events": events,
    }
    return render(request, "dashboard/calendar.html", context)


@login_required
def payments_view(request):
    profile, _ = StudentProfile.objects.get_or_create(user=request.user)
    payments = profile.payments.all()
    total_paid = sum(float(p.amount) for p in payments if p.status == "paid")
    total_due = sum(float(p.amount) for p in payments if p.status in ("due", "overdue"))
    context = {
        **_base_context(profile),
        "active_page": "payments",
        "page_title": "My Payments",
        "page_subtitle": "Fees, invoices and payment history",
        "payments": payments,
        "total_paid": total_paid,
        "total_due": total_due,
    }
    return render(request, "dashboard/payments.html", context)

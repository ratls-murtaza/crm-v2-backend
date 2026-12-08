"""Defaults that ship with the code: plans and the base/profile config layers.

On every deploy the migrator writes these as a config.changes row of kind 'release'
(design doc section 9), then recompiles every client. Client-specific values never go
here; they belong in the client's own layer.
"""

PLANS = [
    {"key": "starter", "name": "Starter", "price_paise": 0, "interval": "month",
     "limits": {"users": 10, "branches": 1}, "features": ["leads", "tasks"]},
    {"key": "growth", "name": "Growth", "price_paise": 0, "interval": "month",
     "limits": {"users": 50, "branches": 5}, "features": ["leads", "tasks", "portal", "campaigns", "reports"]},
    {"key": "pro", "name": "Pro", "price_paise": 0, "interval": "month",
     "limits": {"users": 500, "branches": 50}, "features": ["leads", "tasks", "portal", "campaigns", "reports"]},
]

_STAGE_COLOURS = ["#64748B", "#2563EB", "#7C3AED", "#D97706", "#16A34A", "#DC2626"]


def _stages(names):
    return [{"id": i, "name": n, "color": _STAGE_COLOURS[i % len(_STAGE_COLOURS)]} for i, n in enumerate(names)]


BASE = [
    # Navigation
    {"doc": "ui", "path": "/features/leads", "value": {"label": "{{terms.enquiries}}", "order": 1, "mobile": True}},
    {"doc": "ui", "path": "/features/tasks", "value": {"label": "Tasks", "order": 2, "mobile": True}},
    {"doc": "ui", "path": "/features/campaigns", "value": {"label": "Campaigns", "order": 4}},
    {"doc": "ui", "path": "/features/reports", "value": {"label": "Reports", "order": 5}},
    # Terms used in labels: {{terms.grade}}
    {"doc": "ui", "path": "/terms", "value": {
        "enquiry": "Enquiry", "enquiries": "Enquiries", "grade": "Grade", "stage": "Stage",
        "counsellor": "Counsellor", "student": "Student"}},
    # Stages (copied into both documents when compiling)
    {"doc": "ui", "path": "/stages", "op": "replace",
     "value": _stages(["New", "Contacted", "Visit scheduled", "Application", "Admitted", "Lost"])},
    # Client-specific fields on the enquiry (leads.custom) and the student (students.custom)
    {"doc": "ui", "path": "/fields/grade",
     "value": {"type": "select", "label": "{{terms.grade}}", "options_from": "grade", "entity": "student"}},
    {"doc": "ui", "path": "/fields/relation",
     "value": {"type": "select", "label": "Relation", "entity": "lead",
               "options": ["Father", "Mother", "Guardian", "Self"]}},
    {"doc": "ui", "path": "/fields/occupation", "value": {"type": "text", "label": "Occupation", "entity": "lead"}},
    # Task types and the enquiries table
    {"doc": "ui", "path": "/tasks/types", "op": "replace", "value": [
        {"key": "call", "label": "Call"}, {"key": "follow_up", "label": "Follow-up"},
        {"key": "appointment", "label": "Appointment"}, {"key": "virtual_meeting", "label": "Virtual meeting"}]},
    {"doc": "ui", "path": "/tables/enquiries", "value": {"columns": [
        "first_name", "last_name", "phone", "source", "stage", "owner_user_id", "next_task_at", "created_at"]}},
    # Server defaults
    {"doc": "server", "path": "/reminders", "value": {"appointment_minutes_before": [1440, 60],
                                                     "virtual_meeting_minutes_before": [60, 10]}},
    {"doc": "server", "path": "/campaigns", "value": {"batch_size": 50, "delay_seconds": 2}},
]

PROFILES = {
    "school": [
        {"doc": "ui", "path": "/stages", "op": "replace", "value": _stages(
            ["Enquiry", "Contacted", "Campus visit", "Assessment", "Application", "Confirmed", "Lost"])},
        {"doc": "ui", "path": "/fields/previous_school",
         "value": {"type": "text", "label": "Previous school", "entity": "student"}},
    ],
    "coaching": [
        {"doc": "ui", "path": "/terms", "value": {"grade": "Course", "stage": "Status"}},
        {"doc": "ui", "path": "/stages", "op": "replace", "value": _stages(["Cold", "Warm", "Hot", "Enrolled", "Lost"])},
        {"doc": "ui", "path": "/fields/exam_target",
         "value": {"type": "select", "label": "Exam target", "entity": "student", "options_from": "exam_target"}},
    ],
    "preschool": [
        {"doc": "ui", "path": "/terms", "value": {"grade": "Programme"}},
        {"doc": "ui", "path": "/stages", "op": "replace", "value": _stages(
            ["Enquiry", "Contacted", "Visit", "Confirmed", "Lost"])},
    ],
    "university": [
        {"doc": "ui", "path": "/terms", "value": {"grade": "Programme", "student": "Applicant"}},
        {"doc": "ui", "path": "/stages", "op": "replace", "value": _stages(
            ["Enquiry", "Applied", "Shortlisted", "Offer", "Enrolled", "Lost"])},
    ],
}

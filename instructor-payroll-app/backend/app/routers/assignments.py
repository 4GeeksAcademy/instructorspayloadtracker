from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from app.core.categorize import suggest_work_category
from app.core.database import get_db
from app.core.deps import get_current_user, require_instructors, require_role
from app.models.models import (
    Assignment,
    AssignmentStatus,
    AuditLog,
    CohortEnrollment,
    PayPeriod,
    Person,
    Program,
    Role,
    User,
    UserRole,
    WorkCategory,
)
from app.schemas.schemas import (
    AssignmentCreate,
    AssignmentOut,
    AssignmentStatusChange,
    AssignmentUpdate,
    CategorySummary,
    CohortSummary,
    AssignmentReopen,
    PaymentStatusChange,
    PersonSummary,
    ProgramSummary,
)

router = APIRouter(prefix="/assignments", tags=["assignments"], dependencies=[Depends(require_instructors)])


def _log(db: Session, assignment_id: int, user_id: int, action: str, details: str | None = None):
    db.add(AuditLog(assignment_id=assignment_id, user_id=user_id, action=action, details=details))


def _validate_references(db: Session, payload) -> None:
    """
    Give a clean 400 for a bad person/program/role/period id instead of
    letting a ForeignKeyViolation bubble up as a raw 500.
    """
    checks = [
        (Person, payload.person_id, "person_id"),
        (Program, payload.program_id, "program_id"),
        (Role, payload.role_id, "role_id"),
        (PayPeriod, payload.period_id, "period_id"),
    ]
    for model, value, field in checks:
        if value is None:
            continue
        if not db.query(model.id).filter(model.id == value).first():
            raise HTTPException(status_code=400, detail=f"Invalid {field}: no record with id {value}")


def scope_to_user(query, user: User):
    """
    Program leads (Loreto, Diego) only ever see their own data: rows in their
    program, or rows they entered themselves. Admins (Kevin) and the owner see
    everything.
    """
    if user.role != UserRole.program_lead:
        return query
    own = or_(Assignment.created_by == user.id, Assignment.submitted_by == user.id)
    if user.program_id:
        return query.filter(or_(Assignment.program_id == user.program_id, own))
    return query.filter(own)


def can_touch(user: User, a: Assignment) -> bool:
    if user.role != UserRole.program_lead:
        return True
    if user.program_id and a.program_id == user.program_id:
        return True
    return user.id in (a.created_by, a.submitted_by)


def _with_relations(query):
    return query.options(
        joinedload(Assignment.person),
        joinedload(Assignment.program),
        joinedload(Assignment.role),
        joinedload(Assignment.period),
    )


@router.get("", response_model=list[AssignmentOut])
def list_assignments(
    period_id: Optional[int] = None,
    person_id: Optional[int] = None,
    program_id: Optional[int] = None,
    status_filter: Optional[AssignmentStatus] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    q = scope_to_user(_with_relations(db.query(Assignment)), user)

    if period_id:
        q = q.filter(Assignment.period_id == period_id)
    if person_id:
        q = q.filter(Assignment.person_id == person_id)
    if program_id:
        q = q.filter(Assignment.program_id == program_id)
    if status_filter:
        q = q.filter(Assignment.status == status_filter)

    return q.order_by(Assignment.id).all()


@router.post("", response_model=AssignmentOut)
def create_assignment(
    payload: AssignmentCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.program_lead, UserRole.admin, UserRole.owner)),
):
    if user.role == UserRole.program_lead and user.program_id and payload.program_id != user.program_id:
        raise HTTPException(status_code=403, detail="You can only submit hours for your own program")

    _validate_references(db, payload)

    data = payload.model_dump()
    if data.get("work_category") is None:
        data["work_category"] = suggest_work_category(data["work_reference"])

    assignment = Assignment(**data, status=AssignmentStatus.draft, created_by=user.id)
    db.add(assignment)
    db.flush()
    _log(db, assignment.id, user.id, "created")
    db.commit()
    db.refresh(assignment)
    return _with_relations(db.query(Assignment)).filter(Assignment.id == assignment.id).first()


@router.patch("/{assignment_id}", response_model=AssignmentOut)
def update_assignment(
    assignment_id: int,
    payload: AssignmentUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.program_lead, UserRole.admin, UserRole.owner)),
):
    """
    Three kinds of edit:
    - Before submission (draft / rejected): the submitter can change every
      field they entered. Program leads stay inside their own data.
    - During review (submitted / admin_reviewed): admins and the owner can
      correct cohort name, hours and rate before approving. Each change is
      logged with before -> after so the approver can see it.
    - After approval, even after payment (approved / registered / paid):
      admins and the owner can fix the record (cohort, hours, rate,
      adjustment, notes), but only with a reason, which is logged. This
      changes the record, not money: if money is still owed or was
      overpaid, raise a Correction instead so it shows up in Payments.
    """
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    if not can_touch(user, assignment):
        raise HTTPException(status_code=403, detail="You can only edit your own data")

    changes = payload.model_dump(exclude_unset=True)
    edit_reason = (changes.pop("edit_reason", None) or "").strip()
    in_review = assignment.status in (AssignmentStatus.submitted, AssignmentStatus.admin_reviewed)
    after_approval = assignment.status in PAYMENT_STATUSES

    if assignment.status in (AssignmentStatus.draft, AssignmentStatus.rejected):
        if user.role == UserRole.program_lead and user.program_id and changes.get("program_id", user.program_id) != user.program_id:
            raise HTTPException(status_code=403, detail="You can only submit hours for your own program")
    elif in_review:
        if user.role not in (UserRole.admin, UserRole.owner):
            raise HTTPException(status_code=400, detail="This item is already in review and can't be edited")
        not_allowed = set(changes) - REVIEW_EDITABLE_FIELDS
        if not_allowed:
            raise HTTPException(
                status_code=400,
                detail="During review only cohort name, hours and rate can be changed",
            )
    elif after_approval:
        if user.role not in (UserRole.admin, UserRole.owner):
            raise HTTPException(
                status_code=400,
                detail="This item is already approved. Add a correction instead and Kevin will review it.",
            )
        not_allowed = set(changes) - RECORD_FIX_FIELDS
        if not_allowed:
            raise HTTPException(status_code=400, detail="After approval only cohort, hours, rate, adjustment and notes can be fixed")
        if not edit_reason:
            raise HTTPException(status_code=400, detail="Say why you're changing an approved item")
    else:
        raise HTTPException(status_code=400, detail="This item can't be edited")

    for field in ("work_reference", "rate", "hours"):
        if field in changes and changes[field] is None:
            raise HTTPException(status_code=400, detail=f"{field} can't be empty")
    if "work_reference" in changes and not str(changes["work_reference"]).strip():
        raise HTTPException(status_code=400, detail="Cohort / work reference can't be empty")
    for field in ("rate", "hours"):
        if changes.get(field) is not None and changes[field] < 0:
            raise HTTPException(status_code=400, detail=f"{field} can't be negative")

    _validate_references(db, payload)

    diffs = []
    for field, value in changes.items():
        old = getattr(assignment, field)
        if old != value:
            diffs.append(f"{REVIEW_FIELD_LABELS.get(field, field)} {_fmt(old)} → {_fmt(value)}")
        setattr(assignment, field, value)

    if after_approval:
        _log(db, assignment.id, user.id, "record_fix",
             f"{'; '.join(diffs) or 'No value changed'} — {edit_reason} (status: {assignment.status.value})")
    elif in_review:
        if diffs:
            _log(db, assignment.id, user.id, "review_edit", "; ".join(diffs))
    else:
        _log(db, assignment.id, user.id, "edited", "; ".join(diffs) or None)
    db.commit()
    db.refresh(assignment)
    return _with_relations(db.query(Assignment)).filter(Assignment.id == assignment.id).first()


REVIEW_EDITABLE_FIELDS = {"work_reference", "hours", "rate"}
RECORD_FIX_FIELDS = {"work_reference", "hours", "rate", "adjustment_amount", "adjustment_reason", "notes", "work_category"}
REVIEW_FIELD_LABELS = {
    "work_reference": "Cohort", "hours": "Hours", "rate": "Rate",
    "adjustment_amount": "Adjustment", "adjustment_reason": "Adjustment reason", "notes": "Notes",
    "work_category": "Category",
}
PAYMENT_STATUSES = (AssignmentStatus.approved, AssignmentStatus.registered, AssignmentStatus.paid)


def _fmt(value) -> str:
    if value is None:
        return "—"
    if hasattr(value, "value"):
        return value.value
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return f'"{value}"'


def _transition(
    db: Session,
    assignment_id: int,
    user: User,
    allowed_from: list[AssignmentStatus],
    to_status: AssignmentStatus,
    action: str,
    reason: Optional[str] = None,
    stamp_field: Optional[str] = None,
):
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if not can_touch(user, assignment):
        raise HTTPException(status_code=403, detail="You can only act on your own data")
    if assignment.status not in allowed_from:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot move from {assignment.status.value} to {to_status.value}",
        )

    assignment.status = to_status
    now = datetime.now(timezone.utc)
    if stamp_field == "submitted":
        assignment.submitted_by, assignment.submitted_at = user.id, now
    elif stamp_field == "reviewed":
        assignment.reviewed_by, assignment.reviewed_at = user.id, now
    elif stamp_field == "approved":
        assignment.approved_by, assignment.approved_at = user.id, now

    _log(db, assignment.id, user.id, action, reason)
    db.commit()
    db.refresh(assignment)
    return _with_relations(db.query(Assignment)).filter(Assignment.id == assignment.id).first()


@router.delete("/{assignment_id}", status_code=204)
def delete_assignment(
    assignment_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.program_lead, UserRole.admin, UserRole.owner)),
):
    """Delete a row that was never approved (draft, submitted or sent back). Approved rows stay -- use a correction."""
    a = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not a:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if not can_touch(user, a):
        raise HTTPException(status_code=403, detail="You can only delete your own data")
    allowed = (AssignmentStatus.draft, AssignmentStatus.rejected)
    if user.role != UserRole.program_lead:
        allowed += (AssignmentStatus.submitted, AssignmentStatus.admin_reviewed)
    if a.status not in allowed:
        raise HTTPException(status_code=400, detail="Only items that aren't approved yet can be deleted")
    from app.models.models import Correction
    db.query(Correction).filter(Correction.assignment_id == a.id).delete()
    db.query(AuditLog).filter(AuditLog.assignment_id == a.id).delete()
    db.delete(a)
    db.commit()
    return None


@router.post("/{assignment_id}/submit", response_model=AssignmentOut)
def submit_assignment(
    assignment_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.program_lead, UserRole.admin, UserRole.owner)),
):
    """Program lead sends a draft for admin review."""
    return _transition(
        db, assignment_id, user,
        allowed_from=[AssignmentStatus.draft, AssignmentStatus.rejected],
        to_status=AssignmentStatus.submitted,
        action="submitted",
        stamp_field="submitted",
    )


@router.post("/{assignment_id}/admin-review", response_model=AssignmentOut)
def admin_review_assignment(
    assignment_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.admin, UserRole.owner)),
):
    """Admin financial/academic review -- second tier, mirrors Commission Tracker."""
    return _transition(
        db, assignment_id, user,
        allowed_from=[AssignmentStatus.submitted],
        to_status=AssignmentStatus.admin_reviewed,
        action="admin_reviewed",
        stamp_field="reviewed",
    )


@router.post("/{assignment_id}/approve", response_model=AssignmentOut)
def approve_assignment(
    assignment_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.admin, UserRole.owner)),
):
    """
    Approve for payment. Kevin (admin) or Marcelo (owner) approve in one
    step, straight from what the program lead submitted. Rows left in the
    old middle step (admin_reviewed) can be approved too.
    """
    return _transition(
        db, assignment_id, user,
        allowed_from=[AssignmentStatus.submitted, AssignmentStatus.admin_reviewed],
        to_status=AssignmentStatus.approved,
        action="approved",
        stamp_field="approved",
    )


@router.post("/{assignment_id}/reject", response_model=AssignmentOut)
def reject_assignment(
    assignment_id: int,
    payload: AssignmentStatusChange,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.admin, UserRole.owner)),
):
    """Send back to the program lead with a reason, from either review tier."""
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if assignment.status not in (AssignmentStatus.submitted, AssignmentStatus.admin_reviewed):
        raise HTTPException(status_code=400, detail="Only submitted or admin-reviewed items can be rejected")

    return _transition(
        db, assignment_id, user,
        allowed_from=[assignment.status],
        to_status=AssignmentStatus.rejected,
        action="rejected",
        reason=payload.reason,
    )


@router.post("/{assignment_id}/register", response_model=AssignmentOut)
def register_assignment(
    assignment_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.admin, UserRole.owner)),
):
    """Marks as entered into the payroll system -- equivalent to the old 'Registrado' status."""
    return _transition(
        db, assignment_id, user,
        allowed_from=[AssignmentStatus.approved],
        to_status=AssignmentStatus.registered,
        action="registered",
    )


@router.post("/{assignment_id}/mark-paid", response_model=AssignmentOut)
def mark_paid_assignment(
    assignment_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.admin, UserRole.owner)),
):
    """Equivalent to the old 'Registrado - pagado' status."""
    return _transition(
        db, assignment_id, user,
        allowed_from=[AssignmentStatus.registered],
        to_status=AssignmentStatus.paid,
        action="paid",
    )


@router.post("/reopen", response_model=list[AssignmentOut])
def reopen_assignments(
    payload: AssignmentReopen,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.admin, UserRole.owner)),
):
    """
    Undo an approval: send approved items that haven't been registered or
    paid back to pending approval (submitted), so hours can be fixed and the
    item approved again. Registered / paid items are refused -- money may
    already have moved; fix those with a record fix or a correction.
    """
    ids = list(dict.fromkeys(payload.assignment_ids))
    if not ids:
        return []
    rows = db.query(Assignment).filter(Assignment.id.in_(ids)).all()
    if len(rows) != len(ids):
        raise HTTPException(status_code=404, detail="Some assignments were not found")
    locked = [a for a in rows if a.status != AssignmentStatus.approved]
    if locked:
        raise HTTPException(
            status_code=400,
            detail=f"{len(locked)} item(s) are not in 'pending payment' (already registered, paid or not approved) and can't be sent back",
        )
    reason = (payload.reason or "").strip() or None
    for a in rows:
        a.status = AssignmentStatus.submitted
        a.approved_by, a.approved_at = None, None
        _log(db, a.id, user.id, "reopened", reason or "Approval undone — sent back to pending approval")
    db.commit()
    return _with_relations(db.query(Assignment)).filter(Assignment.id.in_(ids)).order_by(Assignment.id).all()


@router.post("/payment-status", response_model=list[AssignmentOut])
def set_payment_status(
    payload: PaymentStatusChange,
    db: Session = Depends(get_db),
    user: User = Depends(require_role(UserRole.admin, UserRole.owner)),
):
    """
    Payments desk: after final approval, set one or many rows to pending
    payment (approved), registered in the payroll system, or paid. Moving
    back (e.g. paid -> pending) is allowed to fix a mis-click; every change
    is audit-logged. Only works on rows that already have final approval.
    """
    if payload.status not in PAYMENT_STATUSES:
        raise HTTPException(status_code=400, detail="Status must be pending payment, registered or paid")
    if not payload.assignment_ids:
        return []

    rows = db.query(Assignment).filter(Assignment.id.in_(payload.assignment_ids)).all()
    if len(rows) != len(set(payload.assignment_ids)):
        raise HTTPException(status_code=404, detail="Some assignments were not found")
    not_ready = [a.id for a in rows if a.status not in PAYMENT_STATUSES]
    if not_ready:
        raise HTTPException(status_code=400, detail="Only items with final approval can be marked for payment")

    action = {
        AssignmentStatus.approved: "payment_pending",
        AssignmentStatus.registered: "registered",
        AssignmentStatus.paid: "paid",
    }[payload.status]
    for a in rows:
        if a.status != payload.status:
            _log(db, a.id, user.id, action, f"{a.status.value} → {payload.status.value}")
            a.status = payload.status
    db.commit()
    return (
        _with_relations(db.query(Assignment))
        .filter(Assignment.id.in_(payload.assignment_ids))
        .order_by(Assignment.id)
        .all()
    )


@router.get("/activity")
def period_activity(
    period_id: int,
    limit: int = 80,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """What happened this period, newest first: submissions, edits, approvals,
    payments, record fixes and corrections. Leads only see their own rows."""
    ids = [r.id for r in scope_to_user(db.query(Assignment.id), user).filter(Assignment.period_id == period_id)]
    if not ids:
        return []
    rows = (
        db.query(AuditLog, Assignment, Person)
        .join(Assignment, Assignment.id == AuditLog.assignment_id)
        .join(Person, Person.id == Assignment.person_id)
        .filter(AuditLog.assignment_id.in_(ids))
        .order_by(AuditLog.id.desc())
        .limit(min(limit, 300))
        .all()
    )
    return [
        {
            "id": log.id,
            "action": log.action,
            "details": log.details,
            "user": log.user.name if log.user else None,
            "at": log.created_at,
            "assignment_id": a.id,
            "person": p.name,
            "work_reference": a.work_reference,
        }
        for log, a, p in rows
    ]


# ---------- Rollups: per person / per program, for a given period ----------

@router.get("/summary/by-person", response_model=list[PersonSummary])
def summary_by_person(period_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = (
        db.query(
            Person.id.label("person_id"),
            Person.name.label("person_name"),
            func.count(Assignment.id).label("assignment_count"),
            func.coalesce(func.sum(Assignment.hours), 0).label("total_hours"),
            func.coalesce(func.sum(Assignment.hours * Assignment.rate + Assignment.adjustment_amount), 0).label("total_amount"),
        )
        .join(Assignment, Assignment.person_id == Person.id)
        .filter(Assignment.period_id == period_id)
        .filter(scope_to_user(db.query(Assignment.id), user).whereclause if user.role == UserRole.program_lead else True)
        .group_by(Person.id, Person.name)
        .order_by(Person.name)
        .all()
    )
    return [
        PersonSummary(
            person_id=r.person_id,
            person_name=r.person_name,
            assignment_count=r.assignment_count,
            total_hours=float(r.total_hours),
            total_amount=float(r.total_amount),
        )
        for r in rows
    ]


@router.get("/summary/by-program", response_model=list[ProgramSummary])
def summary_by_program(period_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = (
        db.query(
            Program.id.label("program_id"),
            Program.code.label("program_code"),
            func.count(Assignment.id).label("assignment_count"),
            func.coalesce(func.sum(Assignment.hours), 0).label("total_hours"),
            func.coalesce(func.sum(Assignment.hours * Assignment.rate + Assignment.adjustment_amount), 0).label("total_amount"),
        )
        .join(Assignment, Assignment.program_id == Program.id)
        .filter(Assignment.period_id == period_id)
        .filter(scope_to_user(db.query(Assignment.id), user).whereclause if user.role == UserRole.program_lead else True)
        .group_by(Program.id, Program.code)
        .order_by(Program.code)
        .all()
    )
    return [
        ProgramSummary(
            program_id=r.program_id,
            program_code=r.program_code,
            assignment_count=r.assignment_count,
            total_hours=float(r.total_hours),
            total_amount=float(r.total_amount),
        )
        for r in rows
    ]


@router.get("/summary/by-category", response_model=list[CategorySummary])
def summary_by_category(period_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """
    Cohort/Class Instruction vs Mentorship/Private Sessions vs Overhead/Admin
    -- the dashboard's top-level cost-center split.
    """
    rows = (
        db.query(
            Assignment.work_category.label("category"),
            func.count(Assignment.id).label("assignment_count"),
            func.coalesce(func.sum(Assignment.hours), 0).label("total_hours"),
            func.coalesce(func.sum(Assignment.hours * Assignment.rate + Assignment.adjustment_amount), 0).label("total_amount"),
        )
        .filter(Assignment.period_id == period_id)
        .filter(scope_to_user(db.query(Assignment.id), user).whereclause if user.role == UserRole.program_lead else True)
        .group_by(Assignment.work_category)
        .all()
    )
    return [
        CategorySummary(
            category=r.category,
            assignment_count=r.assignment_count,
            total_hours=float(r.total_hours),
            total_amount=float(r.total_amount),
        )
        for r in rows
    ]


# Roles whose headcount scales with class size -- used to flag a cohort with
# students but no instructional staff assigned. Deliberately narrow (not
# "any role") so a cohort staffed only by, say, a career mentor note doesn't
# read as fully staffed.
INSTRUCTIONAL_ROLE_NAMES = {"instructor", "ta"}


@router.get("/summary/by-cohort", response_model=list[CohortSummary])
def summary_by_cohort(period_id: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """
    Cost per real cohort/class, with the people and roles assigned to it --
    answers "what does this cohort cost, and who's staffed on it." Also folds
    in CohortEnrollment (manually entered headcount) to answer cost-per-
    student and whether a cohort with students has any instructional staff.
    Only includes work_category = cohort_class rows (mentorship/overhead
    live in their own views, since they aren't tied to one cohort).
    """
    assignments = (
        scope_to_user(_with_relations(db.query(Assignment)), user)
        .filter(Assignment.period_id == period_id, Assignment.work_category == WorkCategory.cohort_class)
        .all()
    )

    groups: dict[tuple[str, str], list[Assignment]] = {}
    program_ids: dict[str, int] = {}
    for a in assignments:
        key = (a.program.code, a.work_reference)
        groups.setdefault(key, []).append(a)
        program_ids[a.program.code] = a.program_id

    enrollments = {
        (e.program.code, e.work_reference): e
        for e in db.query(CohortEnrollment)
        .join(Program, CohortEnrollment.program_id == Program.id)
        .filter(CohortEnrollment.period_id == period_id)
        .filter(CohortEnrollment.program_id == user.program_id if user.role == UserRole.program_lead else True)
        .all()
    }

    results = []
    for (program_code, work_reference), items in groups.items():
        people = list(dict.fromkeys(a.person.name for a in items))
        roles = list(dict.fromkeys(a.role.name for a in items))
        total_amount = sum(a.total_amount for a in items)

        instructional_staff_count = len({
            a.person_id for a in items if a.role.name.strip().lower() in INSTRUCTIONAL_ROLE_NAMES
        })

        enrollment = enrollments.get((program_code, work_reference))
        current_students = enrollment.current_students if enrollment else None
        projected = enrollment.projected_end_of_month_students if enrollment else None

        cost_per_student = (
            total_amount / current_students if current_students else None
        )
        students_per_staff = (
            current_students / instructional_staff_count
            if current_students and instructional_staff_count
            else None
        )
        unstaffed_flag = bool(current_students and current_students > 0 and instructional_staff_count == 0)

        results.append(CohortSummary(
            program_code=program_code,
            work_reference=work_reference,
            people=people,
            roles=roles,
            assignment_count=len(items),
            total_hours=float(sum(a.hours for a in items)),
            total_amount=total_amount,
            current_students=current_students,
            projected_end_of_month_students=projected,
            cost_per_student=cost_per_student,
            instructional_staff_count=instructional_staff_count,
            students_per_staff=students_per_staff,
            unstaffed_flag=unstaffed_flag,
        ))

    # Cohorts that have enrollment entered but zero staffing wouldn't show up
    # above (no Assignment row at all) -- surface those too, since "0 people
    # assigned to a cohort with students" is exactly the gap this feature
    # exists to catch.
    seen = set(groups.keys())
    for (program_code, work_reference), enrollment in enrollments.items():
        if (program_code, work_reference) in seen:
            continue
        current_students = enrollment.current_students
        results.append(CohortSummary(
            program_code=program_code,
            work_reference=work_reference,
            people=[],
            roles=[],
            assignment_count=0,
            total_hours=0.0,
            total_amount=0.0,
            current_students=current_students,
            projected_end_of_month_students=enrollment.projected_end_of_month_students,
            cost_per_student=0.0 if current_students else None,
            instructional_staff_count=0,
            students_per_staff=None,
            unstaffed_flag=bool(current_students and current_students > 0),
        ))

    results.sort(key=lambda r: (r.program_code, r.work_reference))
    return results

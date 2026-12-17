from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.models import AssignmentStatus, UserRole, WorkCategory


# ---------- Auth ----------

class LoginRequest(BaseModel):
    email: str
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: "UserOut"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    email: str
    role: UserRole
    program_id: Optional[int] = None
    instructors_access: bool = True
    costs_access: str = "none"
    view_all: bool = False


class UserAdminOut(UserOut):
    active: bool


class UserCreate(BaseModel):
    name: str
    email: str
    password: str = Field(min_length=8)
    role: UserRole = UserRole.admin
    program_id: Optional[int] = None
    instructors_access: bool = True
    costs_access: str = Field("none", pattern="^(none|viewer|editor)$")
    view_all: bool = False


class UserUpdate(BaseModel):
    name: Optional[str] = None
    role: Optional[UserRole] = None
    program_id: Optional[int] = None
    instructors_access: Optional[bool] = None
    costs_access: Optional[str] = Field(None, pattern="^(none|viewer|editor)$")
    view_all: Optional[bool] = None
    active: Optional[bool] = None


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class AdminSetPasswordRequest(BaseModel):
    new_password: str = Field(min_length=8)


# ---------- Reference data ----------

class ProgramOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    code: str
    name: str
    active: bool


class RoleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    default_rate: Optional[Decimal] = None


class PersonOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    email: Optional[str] = None
    active: bool


class PersonCreate(BaseModel):
    name: str
    email: Optional[EmailStr] = None
    notes: Optional[str] = None


class PayPeriodOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    label: str
    start_date: date
    end_date: date
    locked: bool


class PayPeriodCreate(BaseModel):
    label: str
    start_date: date
    end_date: date


# ---------- Assignments ----------

class AssignmentCreate(BaseModel):
    person_id: int
    program_id: int
    role_id: int
    period_id: int
    work_reference: str
    work_category: Optional[WorkCategory] = None  # auto-suggested server-side if omitted
    rate: Decimal
    hours: Decimal = Decimal("0")
    adjustment_amount: Decimal = Decimal("0")
    adjustment_reason: Optional[str] = None
    hours_verified: bool = False
    notes: Optional[str] = None


class AssignmentUpdate(BaseModel):
    person_id: Optional[int] = None
    period_id: Optional[int] = None
    work_reference: Optional[str] = None
    work_category: Optional[WorkCategory] = None
    rate: Optional[Decimal] = None
    hours: Optional[Decimal] = None
    adjustment_amount: Optional[Decimal] = None
    adjustment_reason: Optional[str] = None
    hours_verified: Optional[bool] = None
    notes: Optional[str] = None
    role_id: Optional[int] = None
    program_id: Optional[int] = None
    edit_reason: Optional[str] = None   # required when fixing an item that's already approved / paid


class AssignmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    person: PersonOut
    program: ProgramOut
    role: RoleOut
    period: PayPeriodOut
    work_reference: str
    work_category: WorkCategory
    rate: Decimal
    hours: Decimal
    adjustment_amount: Decimal
    adjustment_reason: Optional[str] = None
    hours_verified: bool
    notes: Optional[str] = None
    status: AssignmentStatus
    calculated_amount: float
    total_amount: float
    submitted_at: Optional[datetime] = None
    reviewed_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    review_changes: list[str] = []
    rejection_reason: Optional[str] = None
    created_by: Optional[int] = None
    history: list[dict] = []


class AssignmentReopen(BaseModel):
    assignment_ids: list[int]
    reason: Optional[str] = None


class PaymentStatusChange(BaseModel):
    assignment_ids: list[int]
    status: AssignmentStatus  # approved (pending payment) / registered / paid


class AssignmentStatusChange(BaseModel):
    reason: Optional[str] = None


# ---------- Rollups ----------

class PersonSummary(BaseModel):
    person_id: int
    person_name: str
    assignment_count: int
    total_hours: float
    total_amount: float


class ProgramSummary(BaseModel):
    program_id: int
    program_code: str
    assignment_count: int
    total_hours: float
    total_amount: float


class CategorySummary(BaseModel):
    category: WorkCategory
    assignment_count: int
    total_hours: float
    total_amount: float


class CohortSummary(BaseModel):
    program_code: str
    work_reference: str
    people: list[str]
    roles: list[str]
    assignment_count: int
    total_hours: float
    total_amount: float

    # Enrollment-derived fields (see CohortEnrollment). None when no one has
    # entered a headcount for this cohort/period yet -- "not entered", not 0.
    current_students: Optional[int] = None
    projected_end_of_month_students: Optional[int] = None
    cost_per_student: Optional[float] = None
    instructional_staff_count: int = 0
    students_per_staff: Optional[float] = None
    unstaffed_flag: bool = False


# ---------- Cohort enrollment ----------

class CohortEnrollmentBase(BaseModel):
    current_students: int = 0
    projected_end_of_month_students: Optional[int] = None
    notes: Optional[str] = None


class CohortEnrollmentUpsert(CohortEnrollmentBase):
    program_id: int
    work_reference: str
    period_id: int


class CohortEnrollmentOut(CohortEnrollmentBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    program_id: int
    work_reference: str
    period_id: int
    updated_at: Optional[datetime] = None


# ---------- Student payments / revenue (owner-only) ----------

class StudentBase(BaseModel):
    name: str
    monthly_payment: Optional[Decimal] = None
    total_paid: Decimal = Decimal("0")
    total_committed: Optional[Decimal] = None
    notes: Optional[str] = None
    active: bool = True


class StudentCreate(StudentBase):
    program_id: int
    work_reference: str


class StudentUpdate(BaseModel):
    name: Optional[str] = None
    monthly_payment: Optional[Decimal] = None
    total_paid: Optional[Decimal] = None
    total_committed: Optional[Decimal] = None
    notes: Optional[str] = None
    active: Optional[bool] = None


class StudentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    program_id: int
    work_reference: str
    name: str
    monthly_payment: Optional[Decimal] = None
    total_paid: Decimal
    total_committed: Optional[Decimal] = None
    balance_remaining: Optional[float] = None
    notes: Optional[str] = None
    active: bool
    updated_at: Optional[datetime] = None


class CohortImpact(BaseModel):
    student_count: int
    enrollment_count: int
    assignment_count: int
    locked_assignment_count: int  # submitted / approved / registered / paid
    locked_amount: float
    can_delete: bool


class CohortRename(BaseModel):
    program_id: int
    work_reference: str
    new_work_reference: str


class CohortRevenueSummary(BaseModel):
    program_code: str
    work_reference: str
    student_count: int
    total_monthly: float
    total_paid: float
    total_committed: float
    total_balance_remaining: float
    # Cost-side context, pulled from the given (or most recent) pay period's
    # cohort_class assignments -- lets Marcelo see revenue next to what the
    # class actually costs to run, without this page needing its own period
    # picker semantics for the revenue data itself (which isn't period-scoped).
    period_label: Optional[str] = None
    period_cost: Optional[float] = None
    monthly_margin: Optional[float] = None


# ---------- Costs Hub ----------

class CostEntryBase(BaseModel):
    section: str = "people"
    division: Optional[str] = None
    department: Optional[str] = None
    name: str
    amount: Decimal = Decimal("0")
    status: str = "Pendiente"
    method: Optional[str] = None
    frequency: Optional[str] = None
    paid_by: str = "4Geeks USA"
    priority: Optional[str] = None
    notes: Optional[str] = None
    source: Optional[str] = "manual"
    target_amount: Optional[Decimal] = None
    due_date: Optional[date] = None
    paid_date: Optional[date] = None


class CostEntryCreate(CostEntryBase):
    period_id: int


class CostEntryUpdate(BaseModel):
    section: Optional[str] = None
    division: Optional[str] = None
    department: Optional[str] = None
    name: Optional[str] = None
    amount: Optional[Decimal] = None
    status: Optional[str] = None
    method: Optional[str] = None
    frequency: Optional[str] = None
    paid_by: Optional[str] = None
    priority: Optional[str] = None
    notes: Optional[str] = None
    source: Optional[str] = None
    target_amount: Optional[Decimal] = None
    due_date: Optional[date] = None
    paid_date: Optional[date] = None
    period_id: Optional[int] = None


class CostBulkUpdate(BaseModel):
    ids: list[int]
    section: Optional[str] = None
    status: Optional[str] = None
    paid: Optional[bool] = None          # True: Pagado + paid today; False: back to Pendiente
    paid_by: Optional[str] = None


class CostCategoryCreate(BaseModel):
    label: str = Field(min_length=2, max_length=80)


class CostEntryOut(CostEntryBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    period_id: int
    is_projection: bool
    confirmed: bool
    confirmed_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class LoanBase(BaseModel):
    name: str
    lender: Optional[str] = None
    kind: Optional[str] = None
    frequency: str = Field("weekly", pattern="^(weekly|monthly)$")
    payment: Decimal = Decimal("0")
    payment_day: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    original_amount: Optional[Decimal] = None
    total_payback: Optional[Decimal] = None
    balance_remaining: Optional[Decimal] = None
    balance_as_of: Optional[date] = None
    paid_by: str = "4Geeks USA"
    status: str = "Active"
    notes: Optional[str] = None


class LoanUpdate(BaseModel):
    name: Optional[str] = None
    lender: Optional[str] = None
    kind: Optional[str] = None
    frequency: Optional[str] = Field(None, pattern="^(weekly|monthly)$")
    payment: Optional[Decimal] = None
    payment_day: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    original_amount: Optional[Decimal] = None
    total_payback: Optional[Decimal] = None
    balance_remaining: Optional[Decimal] = None
    balance_as_of: Optional[date] = None
    paid_by: Optional[str] = None
    status: Optional[str] = None
    notes: Optional[str] = None


class LoanOut(LoanBase):
    model_config = ConfigDict(from_attributes=True)
    id: int
    updated_at: Optional[datetime] = None


# ---------- Corrections (notes / differences on any row, even after payment) ----------

class CorrectionCreate(BaseModel):
    assignment_id: int
    amount: Decimal = Decimal("0")   # + we owe more, - we overpaid, 0 = note only
    note: str = Field(min_length=3)


class CorrectionUpdate(BaseModel):
    amount: Optional[Decimal] = None
    note: Optional[str] = Field(None, min_length=3)


class CorrectionReject(BaseModel):
    reason: Optional[str] = None


class CorrectionPaymentStatus(BaseModel):
    correction_ids: list[int]
    status: str = Field(pattern="^(approved|registered|paid)$")


class CorrectionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    assignment_id: int
    period_id: int
    person_id: int
    person_name: str
    period_label: str
    assignment_label: str
    assignment_status: str
    amount: Decimal
    note: str
    status: str
    resolution: Optional[str] = None
    created_by_name: Optional[str] = None
    created_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    paid_at: Optional[datetime] = None

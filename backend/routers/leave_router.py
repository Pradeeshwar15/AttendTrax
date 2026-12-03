# =============================================================================
# AttendTrax Enterprise – Leave & Permission Workflow Router
# routers/leave_router.py  –  Faculty Leaves & Student Dual-Track Approval Queues
# =============================================================================
import uuid
import secrets
from datetime import datetime, date
from typing import List, Optional
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select, and_, or_, desc
from sqlalchemy.ext.asyncio import AsyncSession

from auth import get_trusted_client_ip, sanitize_text
from database import get_db
from dependencies import require_role
from models import (
    User, Student, ClassRoom, Department, FacultyLeave, 
    StudentLeave, HostelGatePass, Notification, AuditLog, Faculty
)

router = APIRouter(prefix="/leaves", tags=["Leaves & Permissions"])


# ─────────────────────────────────────────────────────────────────────────────
# Pydantic Schemas
# ─────────────────────────────────────────────────────────────────────────────

class FacultyLeaveApplyRequest(BaseModel):
    leave_category: str = Field(default="CASUAL", max_length=30)
    session_scope: str = Field(default="FULL_DAY", max_length=30)
    start_date: date
    end_date: date
    specific_time_window: Optional[str] = Field(default=None, max_length=50)
    reason: str = Field(..., min_length=2, max_length=1000)
    attachment_url: Optional[str] = Field(default=None, max_length=500)


class ReviewLeaveRequest(BaseModel):
    action: str = Field(..., max_length=20)
    remarks: Optional[str] = Field(default="", max_length=500)


class StudentLeaveApplyRequest(BaseModel):
    leave_type: str = Field(default="CASUAL", max_length=30)
    start_date: date
    end_date: date
    reason: str = Field(..., min_length=2, max_length=1000)
    attachment_url: Optional[str] = Field(default=None, max_length=500)


class GateVerificationRequest(BaseModel):
    pass_token: str = Field(..., min_length=4, max_length=128)
    action: str = Field(..., max_length=20)
    security_officer_name: Optional[str] = Field(default="Main Gate Security", max_length=100)


# ═════════════════════════════════════════════════════════════════════════════
# Helpers: Strict Integer Foreign Key Resolvers (Prevents Postgres 42883)
# ═════════════════════════════════════════════════════════════════════════════

async def _resolve_int_user_id(db: AsyncSession, current_user: dict) -> Optional[int]:
    raw_uid = current_user.get("user_id") or current_user.get("id") or current_user.get("ID")
    if raw_uid is not None and str(raw_uid).isdigit():
        uid_val = int(raw_uid)
        chk = await db.execute(select(User.id).where(User.id == uid_val))
        if chk.scalar_one_or_none():
            return uid_val

    sub = current_user.get("sub") or current_user.get("Username") or current_user.get("username")
    if sub:
        u_res = await db.execute(select(User.id).where(User.username == str(sub).strip().lower()))
        uid = u_res.scalar_one_or_none()
        if uid:
            return uid

        # Auto-provision user in PostgreSQL if missing so their own identity & name is preserved
        full_name = current_user.get("Name") or current_user.get("full_name") or str(sub).strip()
        role = (current_user.get("role") or current_user.get("Role") or "FACULTY").upper()
        int_did = await _resolve_int_dept_id(db, current_user) or 1
        new_u = User(
            username=str(sub).strip().lower(),
            full_name=full_name,
            password_hash="",
            role=role,
            department_id=int_did,
            status="ACTIVE",
        )
        db.add(new_u)
        await db.flush()

        # If faculty, also ensure Faculty profile exists
        if role in ("FACULTY", "CLASS_INCHARGE"):
            fac_code = str(current_user.get("UserID") or sub).strip()
            db.add(Faculty(
                faculty_code=fac_code,
                user_id=new_u.id,
                department_id=int_did,
                designation="Assistant Professor",
            ))
            await db.flush()

        return new_u.id
    return None

async def _resolve_int_dept_id(db: AsyncSession, current_user: dict) -> Optional[int]:
    sub = current_user.get("sub") or current_user.get("Username")
    uid = current_user.get("user_id") or current_user.get("UserID")

    # 1. Authoritative lookup in User table by username or user_id
    if sub:
        u_res = await db.execute(select(User.department_id).where(User.username == str(sub).strip().lower()))
        did = u_res.scalar_one_or_none()
        if did:
            return did
    if uid and str(uid).isdigit():
        u_res = await db.execute(select(User.department_id).where(User.id == int(uid)))
        did = u_res.scalar_one_or_none()
        if did:
            return did

    # 2. Check Faculty table by user_id or username
    if sub:
        f_res = await db.execute(
            select(Faculty.department_id)
            .join(User, Faculty.user_id == User.id)
            .where(User.username == str(sub).strip().lower())
        )
        did = f_res.scalar_one_or_none()
        if did:
            return did
    if uid and str(uid).isdigit():
        f_res = await db.execute(select(Faculty.department_id).where(Faculty.user_id == int(uid)))
        did = f_res.scalar_one_or_none()
        if did:
            return did

    # 3. Detect placement staff by username or designation
    if sub and ("placement" in str(sub).lower() or "tp" in str(sub).lower()):
        d_res = await db.execute(select(Department.id).where(Department.code == "PLACEMENT"))
        did = d_res.scalar_one_or_none()
        if did:
            return did

    # 4. If username starts with "hod.", infer dept code (e.g. hod.placement -> PLACEMENT)
    if sub and str(sub).lower().startswith("hod."):
        dept_slug = str(sub).lower().replace("hod.", "").strip().upper()
        from routers.admin_router import _normalize_dept_code
        norm_code = _normalize_dept_code(dept_slug)
        d_res = await db.execute(select(Department.id).where(Department.code == norm_code))
        did = d_res.scalar_one_or_none()
        if did:
            return did

    # 5. Check department_code in token or user dict
    dept_code = current_user.get("department_code") or current_user.get("dept") or current_user.get("department")
    if dept_code and isinstance(dept_code, str):
        from routers.admin_router import _normalize_dept_code
        norm = _normalize_dept_code(dept_code)
        d_res = await db.execute(select(Department.id).where(Department.code == norm))
        did = d_res.scalar_one_or_none()
        if did:
            return did

    # 6. Check candidate integer ID in departments table
    raw_did = current_user.get("department_id")
    if raw_did is not None and str(raw_did).isdigit():
        cand = int(raw_did)
        chk = await db.execute(select(Department.id).where(Department.id == cand))
        if chk.scalar_one_or_none():
            return cand

    return None


# ═════════════════════════════════════════════════════════════════════════════
# 1. FACULTY LEAVE WORKFLOW (Faculty -> HOD -> Principal/VP)
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/faculty/apply")
async def faculty_apply_leave(
    body: FacultyLeaveApplyRequest,
    current_user: dict = Depends(require_role("FACULTY", "CLASS_INCHARGE", "DEPT_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Faculty submits leave or short permission application."""
    int_user_id = await _resolve_int_user_id(db, current_user)
    if not int_user_id:
        raise HTTPException(status_code=401, detail="Faculty account profile not found.")
    int_dept_id = await _resolve_int_dept_id(db, current_user)
    if not int_dept_id:
        u_obj = await db.get(User, int_user_id)
        if u_obj and u_obj.department_id:
            int_dept_id = u_obj.department_id
        else:
            f_stmt = select(Faculty.department_id).where(Faculty.user_id == int_user_id)
            int_dept_id = (await db.execute(f_stmt)).scalar_one_or_none()
    if not int_dept_id:
        d_first = (await db.execute(select(Department.id).where(Department.is_active == True).order_by(Department.id))).scalar_one_or_none()
        int_dept_id = d_first or 1

    leave_app = FacultyLeave(
        faculty_id=int_user_id,
        department_id=int_dept_id,
        leave_category=body.leave_category.upper(),
        session_scope=body.session_scope.upper(),
        start_date=body.start_date,
        end_date=body.end_date,
        specific_time_window=body.specific_time_window,
        reason=body.reason.strip(),
        attachment_url=body.attachment_url,
        hod_status="PENDING",
        principal_status="PENDING",
        final_status="PENDING",
    )
    db.add(leave_app)
    await db.flush()

    # Log audit
    audit = AuditLog(
        user_id=int_user_id,
        action="FACULTY_LEAVE_APPLY",
        target_entity="FacultyLeave",
        target_id=leave_app.id,
        new_values={"category": body.leave_category, "scope": body.session_scope, "start": str(body.start_date)},
    )
    db.add(audit)

    # Automatically notify department HOD of pending leave ticket
    try:
        dept_obj = await db.get(Department, int_dept_id)
        hod_ids = set()
        if dept_obj and dept_obj.hod_user_id:
            hod_ids.add(dept_obj.hod_user_id)
        hod_stmt = select(User.id).where(User.department_id == int_dept_id, User.role == "DEPT_ADMIN")
        for hid in (await db.execute(hod_stmt)).scalars().all():
            hod_ids.add(hid)

        applicant_name = current_user.get("name") or current_user.get("full_name") or current_user.get("sub") or "Faculty member"
        for hid in hod_ids:
            db.add(Notification(
                user_id=hid,
                title=f"Faculty Leave Application ({body.session_scope})",
                message=f"Leave application submitted by {applicant_name} ({body.leave_category}) awaiting Level-1 review.",
                action_url="/admin.html#leaves"
            ))
    except Exception as n_err:
        pass

    await db.commit()

    return {
        "message": f"Leave application for {body.session_scope} submitted successfully. Routed to HOD for Level 1 review.",
        "leave_id": leave_app.id,
        "status": "PENDING",
    }


@router.get("/faculty/my-leaves")
async def get_my_faculty_leaves(
    current_user: dict = Depends(require_role("FACULTY", "CLASS_INCHARGE", "DEPT_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Return all leave applications raised by the logged-in faculty member."""
    int_user_id = await _resolve_int_user_id(db, current_user)
    if not int_user_id:
        return []
    stmt = select(FacultyLeave).where(FacultyLeave.faculty_id == int_user_id).order_by(desc(FacultyLeave.created_at))
    res = await db.execute(stmt)
    records = res.scalars().all()
    return records


@router.get("/faculty/pending-hod")
async def get_faculty_leaves_pending_hod(
    current_user: dict = Depends(require_role("DEPT_ADMIN", "SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Department HOD views faculty leave tickets awaiting Level 1 review."""
    int_dept_id = await _resolve_int_dept_id(db, current_user)
    stmt = select(FacultyLeave, User.full_name, User.username).join(
        User, FacultyLeave.faculty_id == User.id
    ).where(
        FacultyLeave.hod_status == "PENDING"
    ).order_by(FacultyLeave.created_at)

    if current_user.get("role") == "DEPT_ADMIN" and int_dept_id:
        stmt = stmt.where(FacultyLeave.department_id == int_dept_id)

    res = await db.execute(stmt)
    rows = res.all()
    return [
        {
            "id": r.FacultyLeave.id,
            "faculty_name": r.full_name,
            "faculty_username": r.username,
            "leave_category": r.FacultyLeave.leave_category,
            "session_scope": r.FacultyLeave.session_scope,
            "start_date": r.FacultyLeave.start_date,
            "end_date": r.FacultyLeave.end_date,
            "specific_time_window": r.FacultyLeave.specific_time_window,
            "reason": r.FacultyLeave.reason,
            "attachment_url": r.FacultyLeave.attachment_url,
            "created_at": r.FacultyLeave.created_at,
            "hod_status": r.FacultyLeave.hod_status,
        }
        for r in rows
    ]


@router.patch("/faculty/{leave_id}/hod-review")
async def hod_review_faculty_leave(
    leave_id: int,
    body: ReviewLeaveRequest,
    request: Request,
    current_user: dict = Depends(require_role("DEPT_ADMIN", "SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """HOD approves or rejects faculty leave. If approved, advances to Principal/VP review."""
    stmt = select(FacultyLeave).where(FacultyLeave.id == leave_id)
    res = await db.execute(stmt)
    leave = res.scalar_one_or_none()
    if not leave:
        raise HTTPException(status_code=404, detail="Faculty leave ticket not found.")

    role = (current_user.get("role") or current_user.get("Role") or "").upper()
    if role == "DEPT_ADMIN":
        int_did = await _resolve_int_dept_id(db, current_user)
        if not int_did or leave.department_id != int_did:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot review faculty leave outside your department.",
            )

    act = body.action.upper()
    clean_remarks = sanitize_text(body.remarks, max_len=500)
    int_user_id = await _resolve_int_user_id(db, current_user)

    if act == "APPROVE":
        leave.hod_status = "APPROVED"
        leave.hod_remarks = clean_remarks or "Recommended by HOD"
        leave.hod_action_at = datetime.utcnow()
        leave.hod_user_id = int_user_id
        leave.final_status = "HOD_APPROVED"
        msg = "Faculty leave recommended by HOD. Routed to Principal for final approval."
    else:
        leave.hod_status = "REJECTED"
        leave.hod_remarks = clean_remarks or "Rejected by HOD"
        leave.hod_action_at = datetime.utcnow()
        leave.hod_user_id = int_user_id
        leave.final_status = "REJECTED"
        msg = "Faculty leave rejected by HOD."

    # Audit Logging
    audit = AuditLog(
        user_id=int_user_id,
        ip_address=get_trusted_client_ip(request),
        action=f"FACULTY_LEAVE_HOD_{act}",
        target_entity="FacultyLeave",
        target_id=leave.id,
        old_values={"hod_status": "PENDING"},
        new_values={"hod_status": leave.hod_status, "remarks": leave.hod_remarks, "final_status": leave.final_status},
    )
    db.add(audit)

    # Notify faculty
    notif = Notification(
        user_id=leave.faculty_id,
        title=f"Leave Application Update ({leave.session_scope})",
        message=f"HOD has {act.lower()}ed your leave request. {leave.hod_remarks}",
        action_url="/faculty.html#leave",
    )
    db.add(notif)
    await db.commit()
    return {"message": msg, "leave_id": leave_id, "status": leave.final_status}


@router.get("/faculty/pending-principal")
async def get_faculty_leaves_pending_principal(
    current_user: dict = Depends(require_role("SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Super Admin (Principal / Vice Principal) views HOD-recommended leaves for final sign-off."""
    stmt = select(
        FacultyLeave, User.full_name, User.username, Department.code.label("dept_code")
    ).join(
        User, FacultyLeave.faculty_id == User.id
    ).join(
        Department, FacultyLeave.department_id == Department.id
    ).where(
        and_(FacultyLeave.hod_status == "APPROVED", FacultyLeave.principal_status == "PENDING")
    ).order_by(FacultyLeave.created_at)

    res = await db.execute(stmt)
    rows = res.all()
    return [
        {
            "id": r.FacultyLeave.id,
            "faculty_name": r.full_name,
            "faculty_username": r.username,
            "department": r.dept_code,
            "leave_category": r.FacultyLeave.leave_category,
            "session_scope": r.FacultyLeave.session_scope,
            "start_date": r.FacultyLeave.start_date,
            "end_date": r.FacultyLeave.end_date,
            "specific_time_window": r.FacultyLeave.specific_time_window,
            "reason": r.FacultyLeave.reason,
            "hod_remarks": r.FacultyLeave.hod_remarks,
            "created_at": r.FacultyLeave.created_at,
        }
        for r in rows
    ]


@router.patch("/faculty/{leave_id}/principal-review")
async def principal_review_faculty_leave(
    leave_id: int,
    body: ReviewLeaveRequest,
    request: Request,
    current_user: dict = Depends(require_role("SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Principal / Vice Principal grants final executive approval or rejection."""
    stmt = select(FacultyLeave).where(FacultyLeave.id == leave_id)
    res = await db.execute(stmt)
    leave = res.scalar_one_or_none()
    if not leave:
        raise HTTPException(status_code=404, detail="Faculty leave ticket not found.")

    act = body.action.upper()
    int_user_id = await _resolve_int_user_id(db, current_user)

    if act == "APPROVE":
        leave.principal_status = "APPROVED"
        leave.principal_remarks = body.remarks or "Approved by Principal"
        leave.principal_action_at = datetime.utcnow()
        leave.principal_user_id = int_user_id
        leave.final_status = "APPROVED"
        msg = "Faculty leave granted full executive approval by Principal. Notification sent."
    else:
        leave.principal_status = "REJECTED"
        leave.principal_remarks = body.remarks or "Rejected by Principal"
        leave.principal_action_at = datetime.utcnow()
        leave.principal_user_id = int_user_id
        leave.final_status = "REJECTED"
        msg = "Faculty leave rejected by Principal."

    # Audit Logging
    audit = AuditLog(
        user_id=int_user_id,
        ip_address=request.client.host if request and request.client else "127.0.0.1",
        action=f"FACULTY_LEAVE_PRINCIPAL_{act}",
        target_entity="FacultyLeave",
        target_id=leave.id,
        old_values={"principal_status": "PENDING"},
        new_values={"principal_status": leave.principal_status, "remarks": leave.principal_remarks, "final_status": leave.final_status},
    )
    db.add(audit)

    # Send Notification to Faculty
    docket_no = f"ACET/EST-LV/2026/{leave.id:04d}"
    notif = Notification(
        user_id=leave.faculty_id,
        title=f"Official Leave Decision: {leave.final_status}",
        message=f"Principal has {act.lower()}d your leave request ({leave.session_scope}). Docket Ref: {docket_no}. {leave.principal_remarks}",
        action_url="/faculty.html#leave",
    )
    db.add(notif)

    # Send Notification to Department HOD
    try:
        dept_obj = await db.get(Department, leave.department_id)
        hod_ids = set()
        if dept_obj and dept_obj.hod_user_id:
            hod_ids.add(dept_obj.hod_user_id)
        hod_stmt = select(User.id).where(User.department_id == leave.department_id, User.role == "DEPT_ADMIN")
        for hid in (await db.execute(hod_stmt)).scalars().all():
            hod_ids.add(hid)
        for hid in hod_ids:
            db.add(Notification(
                user_id=hid,
                title=f"Faculty Leave Sanctioned ({docket_no})",
                message=f"Principal has granted executive leave sanction for staff member. Official docket issued.",
                action_url="/admin.html#sanctioned-archive"
            ))
    except Exception:
        pass

    await db.commit()
    return {"message": msg, "leave_id": leave_id, "status": leave.final_status}


@router.get("/faculty/{leave_id}/sanction-docket")
async def get_faculty_leave_sanction_docket(
    leave_id: int,
    current_user: dict = Depends(require_role("FACULTY", "CLASS_INCHARGE", "DEPT_ADMIN", "SUPER_ADMIN", "CHAIRMAN", "CEO")),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns printable sanction order docket metadata for a faculty leave.
    Accessible by the leave applicant, their HOD, or Super Admin (Principal).
    """
    stmt = (
        select(
            FacultyLeave.id,
            FacultyLeave.faculty_id,
            FacultyLeave.department_id,
            FacultyLeave.leave_category,
            FacultyLeave.session_scope,
            FacultyLeave.start_date,
            FacultyLeave.end_date,
            FacultyLeave.specific_time_window,
            FacultyLeave.reason,
            FacultyLeave.hod_status,
            FacultyLeave.hod_remarks,
            FacultyLeave.hod_action_at,
            FacultyLeave.principal_status,
            FacultyLeave.principal_remarks,
            FacultyLeave.principal_action_at,
            FacultyLeave.final_status,
            FacultyLeave.created_at,
            User.full_name.label("faculty_name"),
            User.username.label("faculty_username"),
            User.email.label("faculty_email"),
            Department.code.label("department_code"),
            Department.name.label("department_name"),
            Faculty.faculty_code,
            Faculty.designation
        )
        .join(User, FacultyLeave.faculty_id == User.id)
        .join(Department, FacultyLeave.department_id == Department.id)
        .outerjoin(Faculty, Faculty.user_id == User.id)
        .where(FacultyLeave.id == leave_id)
    )

    res = await db.execute(stmt)
    r = res.one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Faculty leave record not found.")

    role = (current_user.get("role") or "").upper()
    int_uid = await _resolve_int_user_id(db, current_user)

    if role in ("FACULTY", "CLASS_INCHARGE") and r.faculty_id != int_uid:
        raise HTTPException(status_code=403, detail="Unauthorized to access this sanction docket.")
    elif role == "DEPT_ADMIN":
        int_did = await _resolve_int_dept_id(db, current_user)
        if not int_did or r.department_id != int_did:
            raise HTTPException(status_code=403, detail="Unauthorized to access sanction dockets outside your department.")

    total_days = (r.end_date - r.start_date).days + 1 if (r.start_date and r.end_date) else 1
    issue_date_str = r.principal_action_at.strftime("%d-%m-%Y") if r.principal_action_at else date.today().strftime("%d-%m-%Y")

    return {
        "status": "success",
        "docket_id": f"ACET/EST-LV/2026/{r.id:04d}",
        "leave_id": r.id,
        "issue_date": issue_date_str,
        "faculty": {
            "name": r.faculty_name,
            "faculty_code": r.faculty_code or f"FAC-{r.faculty_id:03d}",
            "username": r.faculty_username,
            "designation": r.designation or "Assistant Professor",
            "department_code": r.department_code,
            "department_name": r.department_name,
            "email": r.faculty_email or f"{r.faculty_username}@college.edu",
        },
        "leave": {
            "category": r.leave_category,
            "scope": r.session_scope,
            "time_window": r.specific_time_window,
            "start_date": str(r.start_date),
            "end_date": str(r.end_date),
            "total_days": total_days,
            "reason": r.reason,
            "applied_at": r.created_at.strftime("%d-%m-%Y %H:%M") if r.created_at else None,
        },
        "endorsements": {
            "hod": {
                "name": f"Head of Department ({r.department_code})",
                "status": r.hod_status,
                "remarks": r.hod_remarks or "Recommended for sanction.",
                "action_at": r.hod_action_at.strftime("%d-%m-%Y %H:%M:%S") if r.hod_action_at else None,
            },
            "principal": {
                "name": "Dr. Devaraju, Ph.D.",
                "title": "Principal & Head of Institution",
                "status": r.principal_status,
                "remarks": r.principal_remarks or "Official leave sanctioned.",
                "action_at": r.principal_action_at.strftime("%d-%m-%Y %H:%M:%S") if r.principal_action_at else None,
            }
        },
        "final_status": r.final_status,
        "verification": {
            "reference_token": f"ACET-SEC-{r.id:04d}-{r.faculty_id:03d}-VRF",
            "authority": "Office of the Principal, Adhi College of Engineering & Technology",
        }
    }




@router.get("/faculty/active-on-date")
async def get_faculty_active_on_date(
    query_date: Optional[date] = None,
    department_code: Optional[str] = None,
    current_user: dict = Depends(require_role("FACULTY", "CLASS_INCHARGE", "DEPT_ADMIN", "SUPER_ADMIN", "ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns list of faculties who are approved/sanctioned on leave on a given date (defaults to today).
    Includes full metadata for rendering the Daily Active Leave Register and printing dockets.
    """
    target_date = query_date or date.today()
    user_role = (current_user.get("role") or "").upper()
    username = (current_user.get("sub") or current_user.get("Username") or "").lower()

    stmt = (
        select(
            FacultyLeave.id,
            FacultyLeave.leave_category,
            FacultyLeave.session_scope,
            FacultyLeave.specific_time_window,
            FacultyLeave.start_date,
            FacultyLeave.end_date,
            FacultyLeave.reason,
            FacultyLeave.hod_status,
            FacultyLeave.hod_remarks,
            FacultyLeave.hod_action_at,
            FacultyLeave.principal_status,
            FacultyLeave.principal_remarks,
            FacultyLeave.principal_action_at,
            FacultyLeave.final_status,
            FacultyLeave.created_at,
            User.full_name.label("faculty_name"),
            User.username.label("faculty_username"),
            Department.code.label("department_code"),
            Department.name.label("department_name"),
            Faculty.faculty_code,
            Faculty.designation
        )
        .join(User, FacultyLeave.faculty_id == User.id)
        .join(Department, FacultyLeave.department_id == Department.id)
        .outerjoin(Faculty, Faculty.user_id == User.id)
        .where(
            and_(
                FacultyLeave.final_status == "APPROVED",
                FacultyLeave.start_date <= target_date,
                FacultyLeave.end_date >= target_date,
            )
        )
    )

    dept_filter = department_code
    if user_role == "DEPT_ADMIN":
        int_did = await _resolve_int_dept_id(db, current_user)
        if int_did:
            stmt = stmt.where(FacultyLeave.department_id == int_did)
        elif username.startswith("hod."):
            dept_filter = username.replace("hod.", "").upper()
        else:
            return []
    elif dept_filter and dept_filter.upper() != "ALL":
        stmt = stmt.where(Department.code == dept_filter.upper())

    stmt = stmt.order_by(Department.code, User.full_name)
    res = await db.execute(stmt)
    rows = res.all()

    active_leaves = []
    for r in rows:
        total_days = (r.end_date - r.start_date).days + 1 if (r.start_date and r.end_date) else 1
        active_leaves.append({
            "id": r.id,
            "docket_ref": f"ACET/EST-LV/2026/{r.id:04d}",
            "faculty_name": r.faculty_name,
            "faculty_username": r.faculty_username,
            "faculty_code": r.faculty_code or f"FAC-{r.id:03d}",
            "designation": r.designation or "Assistant Professor",
            "department_code": r.department_code,
            "department_name": r.department_name,
            "leave_category": r.leave_category,
            "session_scope": r.session_scope,
            "specific_time_window": r.specific_time_window,
            "start_date": str(r.start_date),
            "end_date": str(r.end_date),
            "total_days": total_days,
            "reason": r.reason,
            "hod_remarks": r.hod_remarks,
            "principal_remarks": r.principal_remarks,
            "principal_action_at": r.principal_action_at.isoformat() if r.principal_action_at else None,
            "final_status": r.final_status,
        })

    return {
        "date": str(target_date),
        "department_filter": dept_filter or "ALL",
        "count": len(active_leaves),
        "faculties_on_leave": active_leaves,
    }


# ═════════════════════════════════════════════════════════════════════════════
# 2. DUAL-TRACK STUDENT LEAVE & OUTPASS WORKFLOW
#    (Day Scholar: Incharge -> HOD)
#    (Hosteller: Incharge -> HOD -> Warden)
# ═════════════════════════════════════════════════════════════════════════════

@router.post("/student/apply")
async def student_apply_leave(
    body: StudentLeaveApplyRequest,
    current_user: dict = Depends(require_role("STUDENT")),
    db: AsyncSession = Depends(get_db),
):
    """Student submits leave or hostel outpass application."""
    sub = current_user.get("sub")
    raw_uid = current_user.get("user_id")

    # Fetch Student profile safely without PostgreSQL 42883 type mismatch
    student = None
    if sub:
        s_res = await db.execute(select(Student).where(Student.reg_no == str(sub)))
        student = s_res.scalar_one_or_none()
    if not student and raw_uid is not None:
        if str(raw_uid).isdigit():
            s_res = await db.execute(select(Student).where(Student.user_id == int(raw_uid)))
            student = s_res.scalar_one_or_none()
        else:
            s_res = await db.execute(select(Student).where(Student.reg_no == str(raw_uid)))
            student = s_res.scalar_one_or_none()

    if not student:
        raise HTTPException(status_code=404, detail="Student profile not found.")

    is_hosteller = (student.residence_type == "HOSTELLER")

    leave_app = StudentLeave(
        student_id=student.id,
        class_id=student.class_id,
        department_id=student.department_id,
        residence_type=student.residence_type,
        leave_type=body.leave_type.upper(),
        start_date=body.start_date,
        end_date=body.end_date,
        reason=body.reason.strip(),
        attachment_url=body.attachment_url,
        incharge_status="PENDING",
        hod_status="PENDING",
        warden_status="PENDING" if is_hosteller else "NOT_APPLICABLE",
        final_status="PENDING",
    )
    db.add(leave_app)
    await db.flush()

    audit_uid = student.user_id if student.user_id else None
    audit = AuditLog(
        user_id=audit_uid,
        action="STUDENT_LEAVE_APPLY",
        target_entity="StudentLeave",
        target_id=leave_app.id,
        new_values={"type": student.residence_type, "start": str(body.start_date), "end": str(body.end_date)},
    )
    db.add(audit)
    await db.commit()

    queue_desc = "Class Incharge -> HOD -> Hostel Warden" if is_hosteller else "Class Incharge -> HOD"
    return {
        "message": f"Leave application submitted. Routed to approval queue ({queue_desc}).",
        "leave_id": leave_app.id,
        "residence_type": student.residence_type,
        "status": "PENDING",
    }


@router.get("/student/my-leaves")
async def get_my_student_leaves(
    current_user: dict = Depends(require_role("STUDENT")),
    db: AsyncSession = Depends(get_db),
):
    """Return all leave and outpass tickets raised by the logged-in student."""
    sub = current_user.get("sub")
    raw_uid = current_user.get("user_id")

    student_id = None
    if sub:
        s_res = await db.execute(select(Student.id).where(Student.reg_no == str(sub)))
        student_id = s_res.scalar_one_or_none()
    if not student_id and raw_uid is not None:
        if str(raw_uid).isdigit():
            s_res = await db.execute(select(Student.id).where(Student.user_id == int(raw_uid)))
            student_id = s_res.scalar_one_or_none()
        else:
            s_res = await db.execute(select(Student.id).where(Student.reg_no == str(raw_uid)))
            student_id = s_res.scalar_one_or_none()

    if not student_id:
        return []

    stmt = select(StudentLeave, HostelGatePass.pass_token, HostelGatePass.pass_status).outerjoin(
        HostelGatePass, StudentLeave.id == HostelGatePass.leave_id
    ).where(
        StudentLeave.student_id == student_id
    ).order_by(desc(StudentLeave.created_at))

    res = await db.execute(stmt)
    results = []
    for row in res.all():
        l = row.StudentLeave
        results.append({
            "id": l.id,
            "leave_type": l.leave_type,
            "residence_type": l.residence_type,
            "start_date": l.start_date,
            "end_date": l.end_date,
            "reason": l.reason,
            "incharge_status": l.incharge_status,
            "hod_status": l.hod_status,
            "warden_status": l.warden_status,
            "final_status": l.final_status,
            "pass_token": row.pass_token,
            "pass_status": row.pass_status,
            "created_at": l.created_at,
        })
    return results


@router.get("/student/pending-incharge")
async def get_student_leaves_pending_incharge(
    current_user: dict = Depends(require_role("CLASS_INCHARGE", "FACULTY", "DEPT_ADMIN", "SUPER_ADMIN", "ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Class Incharge views pending student leave tickets for their assigned class(es)."""
    user_role = (current_user.get("role") or "").upper()
    int_user_id = await _resolve_int_user_id(db, current_user)

    stmt = select(
        StudentLeave, Student.name, Student.reg_no, ClassRoom.class_code, ClassRoom.class_name
    ).join(
        Student, StudentLeave.student_id == Student.id
    ).join(
        ClassRoom, StudentLeave.class_id == ClassRoom.id
    ).where(
        StudentLeave.incharge_status == "PENDING"
    )

    if user_role in ("FACULTY", "CLASS_INCHARGE"):
        if not int_user_id:
            return []
        # Strictly scope to classes where this faculty is assigned as Class Incharge
        incharge_class_subq = select(ClassRoom.id).where(ClassRoom.incharge_faculty_id == int_user_id)
        stmt = stmt.where(
            or_(
                StudentLeave.class_id.in_(incharge_class_subq),
                and_(Student.class_incharge_faculty_id.is_not(None), Student.class_incharge_faculty_id == int_user_id)
            )
        )
    elif user_role == "DEPT_ADMIN":
        int_dept_id = await _resolve_int_dept_id(db, current_user)
        if int_dept_id:
            stmt = stmt.where(StudentLeave.department_id == int_dept_id)

    stmt = stmt.order_by(StudentLeave.created_at)
    res = await db.execute(stmt)
    return [
        {
            "id": r.StudentLeave.id,
            "student_name": r.name,
            "reg_no": r.reg_no,
            "class_code": r.class_code,
            "class_name": r.class_name,
            "residence_type": r.StudentLeave.residence_type,
            "leave_type": r.StudentLeave.leave_type,
            "start_date": r.StudentLeave.start_date,
            "end_date": r.StudentLeave.end_date,
            "reason": r.StudentLeave.reason,
            "created_at": r.StudentLeave.created_at,
        }
        for r in res.all()
    ]


@router.patch("/student/{leave_id}/incharge-review")
async def incharge_review_student_leave(
    leave_id: int,
    body: ReviewLeaveRequest,
    request: Request,
    current_user: dict = Depends(require_role("CLASS_INCHARGE", "FACULTY", "DEPT_ADMIN", "SUPER_ADMIN", "ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Class Incharge approves Level 1 -> advances ticket to HOD."""
    stmt = select(StudentLeave).where(StudentLeave.id == leave_id)
    res = await db.execute(stmt)
    leave = res.scalar_one_or_none()
    if not leave:
        raise HTTPException(status_code=404, detail="Student leave ticket not found.")

    user_role = (current_user.get("role") or "").upper()
    int_user_id = await _resolve_int_user_id(db, current_user)

    # Scoped authorization check: only assigned Class Incharge or HOD/Admin can approve
    if user_role in ("FACULTY", "CLASS_INCHARGE"):
        if not int_user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Unable to determine your faculty identity."
            )
        cls_obj = (await db.execute(select(ClassRoom).where(ClassRoom.id == leave.class_id))).scalar_one_or_none()
        st_obj = (await db.execute(select(Student).where(Student.id == leave.student_id))).scalar_one_or_none()
        is_assigned = False
        if cls_obj and cls_obj.incharge_faculty_id is not None and cls_obj.incharge_faculty_id == int_user_id:
            is_assigned = True
        elif st_obj and st_obj.class_incharge_faculty_id is not None and st_obj.class_incharge_faculty_id == int_user_id:
            is_assigned = True

        if not is_assigned:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: You are not assigned as the Class Incharge for this student's class."
            )

    act = body.action.upper()

    if act == "APPROVE":
        leave.incharge_status = "APPROVED"
        leave.incharge_remarks = body.remarks or "Recommended by Class Incharge"
        leave.incharge_action_at = datetime.utcnow()
        leave.incharge_user_id = int_user_id
        leave.final_status = "INCHARGE_APPROVED"
        msg = "Student leave verified and recommended by Class Incharge. Routed to HOD."
    else:
        leave.incharge_status = "REJECTED"
        leave.incharge_remarks = body.remarks or "Rejected by Class Incharge"
        leave.incharge_action_at = datetime.utcnow()
        leave.incharge_user_id = int_user_id
        leave.final_status = "REJECTED"
        msg = "Student leave rejected by Class Incharge."

    # Audit Logging
    audit = AuditLog(
        user_id=int_user_id,
        ip_address=request.client.host if request and request.client else "127.0.0.1",
        action=f"STUDENT_LEAVE_INCHARGE_{act}",
        target_entity="StudentLeave",
        target_id=leave.id,
        old_values={"incharge_status": "PENDING"},
        new_values={"incharge_status": leave.incharge_status, "remarks": leave.incharge_remarks, "final_status": leave.final_status},
    )
    db.add(audit)

    await db.commit()
    return {"message": msg, "leave_id": leave_id, "status": leave.final_status}


@router.get("/student/pending-hod")
async def get_student_leaves_pending_hod(
    current_user: dict = Depends(require_role("DEPT_ADMIN", "SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Department HOD views student leaves verified by Class Incharge."""
    int_dept_id = await _resolve_int_dept_id(db, current_user)
    stmt = select(
        StudentLeave, Student.name, Student.reg_no, ClassRoom.class_code
    ).join(
        Student, StudentLeave.student_id == Student.id
    ).join(
        ClassRoom, StudentLeave.class_id == ClassRoom.id
    ).where(
        and_(StudentLeave.incharge_status == "APPROVED", StudentLeave.hod_status == "PENDING")
    ).order_by(StudentLeave.created_at)

    if current_user.get("role") == "DEPT_ADMIN" and int_dept_id:
        stmt = stmt.where(StudentLeave.department_id == int_dept_id)

    res = await db.execute(stmt)
    return [
        {
            "id": r.StudentLeave.id,
            "student_name": r.name,
            "reg_no": r.reg_no,
            "class_code": r.class_code,
            "residence_type": r.StudentLeave.residence_type,
            "leave_type": r.StudentLeave.leave_type,
            "start_date": r.StudentLeave.start_date,
            "end_date": r.StudentLeave.end_date,
            "reason": r.StudentLeave.reason,
            "incharge_remarks": r.StudentLeave.incharge_remarks,
            "created_at": r.StudentLeave.created_at,
        }
        for r in res.all()
    ]


@router.patch("/student/{leave_id}/hod-review")
async def hod_review_student_leave(
    leave_id: int,
    body: ReviewLeaveRequest,
    request: Request,
    current_user: dict = Depends(require_role("DEPT_ADMIN", "SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """HOD reviews Level 2. If Day Scholar, marks final APPROVED; if Hosteller, routes to Hostel Warden."""
    stmt = select(StudentLeave).where(StudentLeave.id == leave_id)
    res = await db.execute(stmt)
    leave = res.scalar_one_or_none()
    if not leave:
        raise HTTPException(status_code=404, detail="Student leave ticket not found.")

    role = (current_user.get("role") or current_user.get("Role") or "").upper()
    if role == "DEPT_ADMIN":
        int_did = await _resolve_int_dept_id(db, current_user)
        if not int_did or leave.department_id != int_did:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot review student leave outside your department.",
            )

    act = body.action.upper()
    clean_remarks = sanitize_text(body.remarks, max_len=500)
    int_user_id = await _resolve_int_user_id(db, current_user)

    if act == "APPROVE":
        leave.hod_status = "APPROVED"
        leave.hod_remarks = clean_remarks or "Approved by HOD"
        leave.hod_action_at = datetime.utcnow()
        leave.hod_user_id = int_user_id

        if leave.residence_type == "HOSTELLER":
            leave.final_status = "HOD_APPROVED"
            msg = "Leave approved by HOD. Routed to Hostel Warden for residential outpass approval."
        else:
            leave.final_status = "APPROVED"
            msg = "Day Scholar leave approved by HOD. Granted official leave permission."
    else:
        leave.hod_status = "REJECTED"
        leave.hod_remarks = clean_remarks or "Rejected by HOD"
        leave.hod_action_at = datetime.utcnow()
        leave.hod_user_id = int_user_id
        leave.final_status = "REJECTED"
        msg = "Student leave rejected by HOD."

    # Audit Logging
    audit = AuditLog(
        user_id=int_user_id,
        ip_address=get_trusted_client_ip(request),
        action=f"STUDENT_LEAVE_HOD_{act}",
        target_entity="StudentLeave",
        target_id=leave.id,
        old_values={"hod_status": "PENDING"},
        new_values={"hod_status": leave.hod_status, "remarks": leave.hod_remarks, "final_status": leave.final_status},
    )
    db.add(audit)

    await db.commit()
    return {"message": msg, "leave_id": leave_id, "status": leave.final_status}


def _warden_gender_scope(current_user: dict) -> Optional[str]:
    uname = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    if "boys" in uname:
        return "MALE"
    if "girls" in uname:
        return "FEMALE"
    return None


@router.get("/student/pending-warden")
async def get_student_leaves_pending_warden(
    current_user: dict = Depends(require_role("WARDEN", "SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Hostel Warden views hosteller leaves approved by HOD awaiting gate pass issuance."""
    conditions = [
        StudentLeave.residence_type == "HOSTELLER",
        StudentLeave.hod_status == "APPROVED",
        StudentLeave.warden_status == "PENDING",
    ]
    gender_scope = _warden_gender_scope(current_user)
    if gender_scope:
        conditions.append(Student.gender == gender_scope)

    stmt = select(
        StudentLeave, Student.name, Student.reg_no, Student.hostel_block_room, ClassRoom.class_code
    ).join(
        Student, StudentLeave.student_id == Student.id
    ).join(
        ClassRoom, StudentLeave.class_id == ClassRoom.id
    ).where(
        and_(*conditions)
    ).order_by(StudentLeave.created_at)

    res = await db.execute(stmt)
    return [
        {
            "id": r.StudentLeave.id,
            "student_name": r.name,
            "reg_no": r.reg_no,
            "class_code": r.class_code,
            "hostel_room": "Hosteller",
            "residence_type": "HOSTELLER",
            "leave_type": r.StudentLeave.leave_type,
            "start_date": r.StudentLeave.start_date,
            "end_date": r.StudentLeave.end_date,
            "reason": r.StudentLeave.reason,
            "hod_remarks": r.StudentLeave.hod_remarks,
            "created_at": r.StudentLeave.created_at,
        }
        for r in res.all()
    ]


@router.patch("/student/{leave_id}/warden-review")
async def warden_review_student_leave(
    leave_id: int,
    body: ReviewLeaveRequest,
    request: Request,
    current_user: dict = Depends(require_role("WARDEN", "SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Hostel Warden approves Level 3 $\rightarrow$ generates digital QR Gatepass Token."""
    stmt = select(StudentLeave, Student.gender).join(Student, StudentLeave.student_id == Student.id).where(StudentLeave.id == leave_id)
    res = await db.execute(stmt)
    row_w = res.first()
    if not row_w:
        raise HTTPException(status_code=404, detail="Student leave ticket not found.")
    leave, stu_gender = row_w
    gender_scope = _warden_gender_scope(current_user)
    if gender_scope and stu_gender and stu_gender.upper() != gender_scope:
        raise HTTPException(status_code=403, detail="Access denied: cannot review hostel outpass outside your assigned wing.")

    act = body.action.upper()
    clean_remarks = sanitize_text(body.remarks, max_len=500)
    int_user_id = await _resolve_int_user_id(db, current_user)

    if act == "APPROVE":
        leave.warden_status = "APPROVED"
        leave.warden_remarks = clean_remarks or "Approved by Hostel Warden"
        leave.warden_action_at = datetime.utcnow()
        leave.warden_user_id = int_user_id
        leave.final_status = "APPROVED"

        # Generate Cryptographic Outpass Token
        token = secrets.token_hex(16).upper()
        pass_obj = HostelGatePass(
            leave_id=leave.id,
            student_id=leave.student_id,
            pass_token=token,
            qr_code_data=f"ATTENDTRAX-PASS:{token}:{leave.student_id}",
            valid_from=datetime.combine(leave.start_date, datetime.min.time()),
            valid_until=datetime.combine(leave.end_date, datetime.max.time()),
            pass_status="ISSUED",
        )
        db.add(pass_obj)
        msg = f"Hostel outpass approved! Digital Gate Token #{token} generated."
    else:
        leave.warden_status = "REJECTED"
        leave.warden_remarks = clean_remarks or "Rejected by Hostel Warden"
        leave.warden_action_at = datetime.utcnow()
        leave.warden_user_id = int_user_id
        leave.final_status = "REJECTED"
        msg = "Hostel outpass rejected by Warden."

    # Audit Logging
    audit = AuditLog(
        user_id=int_user_id,
        ip_address=get_trusted_client_ip(request),
        action=f"STUDENT_LEAVE_WARDEN_{act}",
        target_entity="StudentLeave",
        target_id=leave.id,
        old_values={"warden_status": "PENDING"},
        new_values={"warden_status": leave.warden_status, "remarks": leave.warden_remarks, "final_status": leave.final_status},
    )
    db.add(audit)

    await db.commit()
    return {"message": msg, "leave_id": leave_id, "status": leave.final_status}


@router.post("/gatepass/verify")
async def verify_gate_outpass(
    body: GateVerificationRequest,
    request: Request,
    current_user: dict = Depends(require_role("WARDEN", "ADMIN", "SUPER_ADMIN")),
    db: AsyncSession = Depends(get_db),
):
    """Main Gate Security scans QR token to record Exit or Return timestamp (Authenticated Warden/Admin)."""
    clean_tok = sanitize_text(body.pass_token, max_len=128).upper()
    stmt = select(HostelGatePass, Student.name, Student.reg_no).join(
        Student, HostelGatePass.student_id == Student.id
    ).where(
        HostelGatePass.pass_token == clean_tok
    )
    res = await db.execute(stmt)
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="Invalid Gate Pass Token.")

    gp = row.HostelGatePass
    act = body.action.strip().upper()
    now = datetime.utcnow()
    officer_name = sanitize_text(current_user.get("Name") or body.security_officer_name or "Main Gate Security", max_len=100)

    if act == "EXIT":
        if gp.valid_until and now > gp.valid_until:
            raise HTTPException(status_code=400, detail="Gate pass validity has expired.")
        if gp.pass_status == "RETURNED":
            raise HTTPException(status_code=409, detail="This gate pass has already been completed and returned.")
        gp.gate_exit_at = now
        gp.pass_status = "EXITED"
        gp.security_officer_name = officer_name
        msg = f"Recorded EXIT for {row.name} ({row.reg_no}) at {now.strftime('%H:%M:%S')}."
    elif act == "RETURN":
        if gp.pass_status == "RETURNED":
            raise HTTPException(status_code=409, detail="Return already recorded for this gate pass.")
        gp.gate_return_at = now
        gp.pass_status = "RETURNED"
        gp.security_officer_name = officer_name
        msg = f"Recorded RETURN for {row.name} ({row.reg_no}) at {now.strftime('%H:%M:%S')}."
    else:
        raise HTTPException(status_code=400, detail="Action must be EXIT or RETURN.")

    int_uid = await _resolve_int_user_id(db, current_user)
    db.add(AuditLog(
        user_id=int_uid,
        ip_address=get_trusted_client_ip(request),
        action=f"GATEPASS_{act}",
        target_entity="HostelGatePass",
        target_id=gp.id,
        new_values={"pass_status": gp.pass_status, "officer": officer_name},
    ))
    await db.commit()
    return {
        "message": msg,
        "student_name": row.name,
        "reg_no": row.reg_no,
        "pass_status": gp.pass_status,
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
    }


# ═════════════════════════════════════════════════════════════════════════════
# 7. IN-APP NOTIFICATIONS & MESSAGES ENDPOINTS
# ═════════════════════════════════════════════════════════════════════════════

@router.get("/notifications/my")
@router.get("/notifications/unread")
async def get_my_notifications(
    current_user: dict = Depends(require_role("FACULTY", "CLASS_INCHARGE", "DEPT_ADMIN", "SUPER_ADMIN", "ADMIN", "CHAIRMAN", "CEO")),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve in-app notifications and approval messages for logged-in user."""
    int_uid = await _resolve_int_user_id(db, current_user)
    if not int_uid:
        return []
    stmt = (
        select(Notification)
        .where(Notification.user_id == int_uid)
        .order_by(desc(Notification.created_at))
        .limit(20)
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": n.id,
            "title": n.title,
            "message": n.message,
            "action_url": n.action_url,
            "is_read": n.is_read,
            "created_at": n.created_at.strftime("%d-%m-%Y %I:%M %p") if n.created_at else "",
        }
        for n in rows
    ]


@router.post("/notifications/{notif_id}/read")
async def mark_notification_read(
    notif_id: int,
    current_user: dict = Depends(require_role("FACULTY", "CLASS_INCHARGE", "DEPT_ADMIN", "SUPER_ADMIN", "ADMIN", "CHAIRMAN", "CEO")),
    db: AsyncSession = Depends(get_db),
):
    """Mark a single notification as read."""
    int_uid = await _resolve_int_user_id(db, current_user)
    if int_uid:
        stmt = select(Notification).where(and_(Notification.id == notif_id, Notification.user_id == int_uid))
        n = (await db.execute(stmt)).scalar_one_or_none()
        if n:
            n.is_read = True
            await db.commit()
    return {"status": "success"}


@router.post("/notifications/read-all")
async def mark_all_notifications_read(
    current_user: dict = Depends(require_role("FACULTY", "CLASS_INCHARGE", "DEPT_ADMIN", "SUPER_ADMIN", "ADMIN", "CHAIRMAN", "CEO")),
    db: AsyncSession = Depends(get_db),
):
    """Mark all notifications as read for current user."""
    from sqlalchemy import update
    int_uid = await _resolve_int_user_id(db, current_user)
    if int_uid:
        stmt = update(Notification).where(Notification.user_id == int_uid).values(is_read=True)
        await db.execute(stmt)
        await db.commit()
    return {"status": "success"}


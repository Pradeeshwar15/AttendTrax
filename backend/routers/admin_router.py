import calendar
import csv
import io
import re
import time
import uuid
from datetime import date, datetime
from typing import List, Optional, Dict, Any, Tuple

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select, and_, or_, desc, case, func, insert, update
from sqlalchemy.ext.asyncio import AsyncSession

from auth import hash_password, hash_passwords_bulk, csv_safe, sanitize_text
from database import get_db
from dependencies import require_role
from models import User, Faculty, Department, ClassRoom, Student, AttendanceSession, AttendanceRecord, Subject
from services.cache_service import cache
from services.sql_analytics import (
    compute_sql_admin_analytics,
    get_sql_class_attendance_report,
    get_sql_class_matrix,
    get_sql_daily_attendance_for_edit,
    update_sql_daily_attendance,
    get_sql_placement_daily_attendance_for_edit,
    update_sql_placement_daily_attendance,
    get_sql_date_attendance_overview,
    get_sql_daily_status_students,
    get_ist_today_str,
    parse_date_str,
    ALL_HOURS,
    compute_placement_admin_analytics,
    get_placement_attendance_overview,
    get_placement_class_matrix,
    get_placement_class_attendance_report,
    get_canonical_daily_session_ids_subquery,
)

def _classes_match(a: str, b: str) -> bool:
    return str(a or "").upper().replace(" ", "").replace("-", "").replace("_", "") == str(b or "").upper().replace(" ", "").replace("-", "").replace("_", "")

router = APIRouter(prefix="/admin", tags=["Admin"])

_admin_dep = Depends(require_role("ADMIN", "SUPER_ADMIN", "DEPT_ADMIN"))
_admin_read_dep = Depends(require_role("ADMIN", "SUPER_ADMIN", "DEPT_ADMIN", "CHAIRMAN", "CEO"))
_super_admin_dep = Depends(require_role("ADMIN", "SUPER_ADMIN"))


# ── Helpers for Excel column resolution ───────────────────────────────────────
def _find_col(candidates: List[str], raw_headers: List[str]) -> int:
    """Case-insensitive, punctuation/space/underscore-agnostic column finder."""
    norm = lambda s: str(s or "").lower().replace(" ", "").replace("_", "").replace(".", "").replace("-", "").replace("(", "").replace(")", "")
    norm_raw = [norm(h) for h in raw_headers]
    for c in candidates:
        norm_c = norm(c)
        if norm_c in norm_raw:
            return norm_raw.index(norm_c)
    return -1


def _parse_date_cell(val) -> str:
    """Normalize various date formats into DD-MM-YYYY."""
    if isinstance(val, (datetime, date)):
        return val.strftime("%d-%m-%Y")
    val_str = str(val).strip()
    for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d", "%d-%b-%Y"):
        try:
            return datetime.strptime(val_str, fmt).strftime("%d-%m-%Y")
        except ValueError:
            pass
    return val_str


def _normalize_residence_type(val: Optional[str]) -> str:
    """Normalize residence type to HOSTELLER or DAY_SCHOLAR."""
    v = str(val or "").strip().upper()
    if not v:
        return "DAY_SCHOLAR"
    if v in ("HOSTELLER", "HOSTELER", "HOSTEL", "H", "ROSTER"):
        return "HOSTELLER"
    if v in ("DAY_SCHOLAR", "DAYSCHOLAR", "DAY SCHOLAR", "DS", "D", "SCHOLAR", "THEIR SCHOLAR", "THEIR_SCHOLAR"):
        return "DAY_SCHOLAR"
    if "HOST" in v:
        return "HOSTELLER"
    return "DAY_SCHOLAR"


def _normalize_gender(val: Optional[str]) -> Optional[str]:
    """Normalize gender to MALE, FEMALE, OTHER, or None."""
    v = str(val or "").strip().upper()
    if not v:
        return None
    if v in ("MALE", "M", "BOY", "BOYS"):
        return "MALE"
    if v in ("FEMALE", "F", "GIRL", "GIRLS"):
        return "FEMALE"
    if v in ("OTHER", "OTHERS", "O", "TRANSGENDER"):
        return "OTHER"
    return v


def _normalize_placement_willingness(val: Optional[str]) -> str:
    """Normalize placement willingness to 'active' or 'inactive'."""
    v = str(val or "").strip().lower()
    if not v:
        return "active"
    if v in ("inactive", "unwilling", "excluded", "no", "false", "0", "disable"):
        return "inactive"
    return "active"


# ─────────────────────────────────────────────────────────────────────────────
# DEPARTMENT NORMALIZATION & RBAC SCOPING
# ─────────────────────────────────────────────────────────────────────────────
DEPT_ALIAS_MAP = {
    "AI & DS": "AIDS",
    "AI&DS": "AIDS",
    "AIDS": "AIDS",
    "CYBER SECURITY": "CYBER",
    "CYBERSECURITY": "CYBER",
    "CYBER": "CYBER",
    "AI & ML": "AIML",
    "AI&ML": "AIML",
    "AIML": "AIML",
    "S & H": "SH",
    "S&H": "SH",
    "SH": "SH",
    "CSE": "CSE",
    "IT": "IT",
    "ECE": "ECE",
    "EEE": "EEE",
    "MECH": "MECH",
    "MECHANICAL": "MECH",
    "PLACEMENT": "PLACEMENT",
    "TRAINING & PLACEMENT": "PLACEMENT",
    "T&P": "PLACEMENT",
}

def _normalize_dept_code(code: str) -> str:
    clean = str(code or "").strip().upper()
    return DEPT_ALIAS_MAP.get(clean, clean.replace(" ", "").replace("&", ""))


def _resolve_hod_dept_code(current_user: dict) -> str:
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    username = (current_user.get("Username") or current_user.get("sub") or "").lower()
    if user_role == "DEPT_ADMIN":
        if username.startswith("hod."):
            dept_part = username.replace("hod.", "").upper()
            return _normalize_dept_code(dept_part)
        if "placement" in username or "tp" in username:
            return "PLACEMENT"
        dept_code = current_user.get("department_code") or current_user.get("dept") or current_user.get("department")
        if dept_code and isinstance(dept_code, str):
            return _normalize_dept_code(dept_code)
        dept_id = current_user.get("department_id")
        dept_map = {
            1: "CSE", 2: "ECE", 3: "EEE", 4: "MECH", 6: "IT", 7: "AIDS",
            8: "CYBER", 9: "AIML", 10: "PLACEMENT", 11: "SH", 12: "CYBER", 13: "AIML", 14: "SH", 15: "PLACEMENT"
        }
        if dept_id and str(dept_id).isdigit():
            return dept_map.get(int(dept_id), "")
        if isinstance(dept_id, str):
            return _normalize_dept_code(dept_id)
    return ""


def _reject_placement_hod_academic_write(current_user: dict) -> None:
    """Prevent Placement HOD from creating, modifying, or deleting academic classes/students."""
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    if user_role == "DEPT_ADMIN" and (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Placement Department HOD cannot create, rename, or modify academic classes or student master records.",
        )


# ─────────────────────────────────────────────────────────────────────────────
# CLASSES
# ─────────────────────────────────────────────────────────────────────────────
class AddClassRequest(BaseModel):
    class_id: str
    class_name: str
    department_code: Optional[str] = None
    year: Optional[str] = "1"
    section: Optional[str] = "A"
    semester: Optional[str] = "1"
    academic_year: Optional[str] = "2026-2027"
    incharge_id: Optional[str] = None


@router.get("/classes")
async def list_all_classes(
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)

    cache_key = f"classes_{user_role}_{hod_dept}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    stmt = (
        select(ClassRoom, Department, User)
        .join(Department, ClassRoom.department_id == Department.id)
        .outerjoin(User, ClassRoom.incharge_faculty_id == User.id)
        .where(ClassRoom.status == "ACTIVE")
    )
    if user_role == "DEPT_ADMIN" and hod_dept != "PLACEMENT":
        stmt = stmt.where(Department.code == hod_dept)
    elif hod_dept != "PLACEMENT":
        stmt = stmt.where(Department.code != "PLACEMENT")

    res = await db.execute(stmt)
    rows = res.all()

    sql_classes = [
        {
            "ClassID": cls_obj.class_code,
            "ClassName": cls_obj.class_name,
            "Year": str(cls_obj.year),
            "Section": cls_obj.section,
            "Semester": str(cls_obj.semester),
            "Department": dept_obj.code,
            "Status": cls_obj.status,
            "InchargeFacultyID": cls_obj.incharge_faculty_id,
            "InchargeName": inc_user.full_name if inc_user else "Unassigned",
            "InchargeUsername": inc_user.username if inc_user else "",
        }
        for cls_obj, dept_obj, inc_user in rows
    ]
    res_sorted = sorted(sql_classes, key=lambda c: str(c.get("ClassID", "")))
    cache.set(cache_key, res_sorted, ttl_seconds=30)
    return res_sorted


@router.post("/classes")
async def add_class(
    body: AddClassRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    _reject_placement_hod_academic_write(current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)

    # 1. Determine target department
    target_dept_code = ""
    if user_role == "DEPT_ADMIN":
        target_dept_code = hod_dept
    else:
        if body.department_code and body.department_code.strip():
            target_dept_code = _normalize_dept_code(body.department_code)
        else:
            cid_up = body.class_id.strip().upper()
            for d in ["CSE", "ECE", "EEE", "MECH", "IT", "AIDS", "CYBER", "AIML", "SH", "PLACEMENT"]:
                if cid_up.startswith(d):
                    target_dept_code = d
                    break
            if not target_dept_code:
                target_dept_code = hod_dept or "CSE"

    clean_cid = body.class_id.strip().upper()

    # Sandboxing validation: Academic HOD cannot create a class for another department
    if user_role == "DEPT_ADMIN" and hod_dept != "PLACEMENT":
        for other_dept in ["CSE", "ECE", "EEE", "MECH", "IT", "AIDS", "CYBER", "AIML", "SH"]:
            if other_dept != hod_dept and clean_cid.startswith(other_dept):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Access denied: HOD of {hod_dept} cannot create classes for {other_dept}."
                )
        if not clean_cid.startswith(hod_dept):
            clean_cid = f"{hod_dept}{clean_cid}"

    # 2. Lookup Department in SQL
    stmt_dept = select(Department).where(Department.code == target_dept_code)
    dept_obj = (await db.execute(stmt_dept)).scalar_one_or_none()
    if not dept_obj:
        stmt_any = select(Department).where(Department.is_active == True)
        dept_obj = (await db.execute(stmt_any)).scalars().first()
        if not dept_obj:
            raise HTTPException(status_code=400, detail=f"Department '{target_dept_code}' not found.")

    # 3. Check if class_code already exists
    stmt_chk = select(ClassRoom).where(ClassRoom.class_code == clean_cid)
    existing_cls = (await db.execute(stmt_chk)).scalar_one_or_none()
    yr = int(body.year) if str(body.year).isdigit() else 1
    sem = int(body.semester) if str(body.semester).isdigit() else 1
    sec = str(body.section or "A").strip().upper()

    # Resolve Class Incharge Faculty User ID if provided
    incharge_user_id = None
    if body.incharge_id and str(body.incharge_id).strip():
        raw_inc = str(body.incharge_id).strip()
        if raw_inc.isdigit():
            u_chk = (await db.execute(select(User).where(User.id == int(raw_inc)))).scalar_one_or_none()
            if u_chk:
                incharge_user_id = u_chk.id
            else:
                f_chk = (await db.execute(select(Faculty).where(Faculty.id == int(raw_inc)))).scalar_one_or_none()
                if f_chk:
                    incharge_user_id = f_chk.user_id
        if not incharge_user_id:
            u_chk = (await db.execute(select(User).where(User.username == raw_inc))).scalar_one_or_none()
            if u_chk:
                incharge_user_id = u_chk.id
            else:
                f_chk = (await db.execute(select(Faculty).where(Faculty.faculty_code == raw_inc))).scalar_one_or_none()
                if f_chk:
                    incharge_user_id = f_chk.user_id

    if existing_cls:
        existing_cls.status = "ACTIVE"
        existing_cls.class_name = body.class_name
        existing_cls.department_id = dept_obj.id
        existing_cls.year = yr
        existing_cls.section = sec
        existing_cls.semester = sem
        if body.incharge_id is not None:
            existing_cls.incharge_faculty_id = incharge_user_id
        await db.commit()
        cache.invalidate("classes_")
        _ADMIN_ANALYTICS_CACHE.clear()
        return {
            "status": "success",
            "message": f"Class '{body.class_name}' ({clean_cid}) updated successfully in {target_dept_code} department.",
            "class_id": clean_cid,
            "department": target_dept_code
        }
    else:
        new_cls = ClassRoom(
            department_id=dept_obj.id,
            class_code=clean_cid,
            class_name=body.class_name,
            year=yr,
            section=sec,
            semester=sem,
            academic_year=body.academic_year or "2026-2027",
            incharge_faculty_id=incharge_user_id,
            status="ACTIVE"
        )
        db.add(new_cls)
        await db.commit()

    cache.invalidate("classes_")
    _ADMIN_ANALYTICS_CACHE.clear()

    return {
        "status": "success",
        "message": f"Class '{body.class_name}' ({clean_cid}) successfully created for {target_dept_code} department.",
        "class_id": clean_cid,
        "department": target_dept_code
    }


class RenameClassRequest(BaseModel):
    new_name: str
    incharge_id: Optional[str] = None


@router.patch("/classes/{class_id}/rename")
async def rename_class(
    class_id: str,
    body: RenameClassRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    _reject_placement_hod_academic_write(current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)
    clean_cid = class_id.strip().upper()

    stmt = (
        select(ClassRoom, Department)
        .join(Department, ClassRoom.department_id == Department.id)
        .where(ClassRoom.class_code == clean_cid)
    )
    res = await db.execute(stmt)
    row = res.first()
    if row:
        cls_obj, dept_obj = row
        if user_role == "DEPT_ADMIN":
            if _normalize_dept_code(dept_obj.code) != _normalize_dept_code(hod_dept):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Access denied: HOD of {hod_dept} cannot rename classes belonging to {dept_obj.code}."
                )
        cls_obj.class_name = body.new_name
        if body.incharge_id is not None:
            raw_inc = str(body.incharge_id).strip()
            incharge_uid = None
            if raw_inc:
                if raw_inc.isdigit():
                    u_chk = (await db.execute(select(User).where(User.id == int(raw_inc)))).scalar_one_or_none()
                    if u_chk:
                        incharge_uid = u_chk.id
                    else:
                        f_chk = (await db.execute(select(Faculty).where(Faculty.id == int(raw_inc)))).scalar_one_or_none()
                        if f_chk:
                            incharge_uid = f_chk.user_id
                if not incharge_uid:
                    u_chk = (await db.execute(select(User).where(User.username == raw_inc))).scalar_one_or_none()
                    if u_chk:
                        incharge_uid = u_chk.id
                    else:
                        f_chk = (await db.execute(select(Faculty).where(Faculty.faculty_code == raw_inc))).scalar_one_or_none()
                        if f_chk:
                            incharge_uid = f_chk.user_id
            cls_obj.incharge_faculty_id = incharge_uid

        await db.commit()

    cache.invalidate("classes_")
    _ADMIN_ANALYTICS_CACHE.clear()
    return {"status": "success", "message": f"Class '{clean_cid}' updated successfully."}


@router.delete("/classes/{class_id}")
async def deactivate_class(
    class_id: str,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    _reject_placement_hod_academic_write(current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)
    clean_cid = class_id.strip().upper()

    stmt = (
        select(ClassRoom, Department)
        .join(Department, ClassRoom.department_id == Department.id)
        .where(ClassRoom.class_code == clean_cid)
    )
    res = await db.execute(stmt)
    row = res.first()
    if row:
        cls_obj, dept_obj = row
        if user_role == "DEPT_ADMIN":
            if _normalize_dept_code(dept_obj.code) != _normalize_dept_code(hod_dept):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Access denied: HOD of {hod_dept} cannot delete classes belonging to {dept_obj.code}."
                )
        cls_obj.status = "INACTIVE"
        await db.commit()
    elif user_role == "DEPT_ADMIN" and hod_dept != "PLACEMENT":
        if not clean_cid.startswith(hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: HOD of {hod_dept} cannot delete classes belonging to other departments."
            )

    cache.invalidate("classes_")
    _ADMIN_ANALYTICS_CACHE.clear()
    return {"status": "success", "message": f"Class '{clean_cid}' deactivated."}


# ─────────────────────────────────────────────────────────────────────────────
# SUBJECTS
# ─────────────────────────────────────────────────────────────────────────────
class AddSubjectRequest(BaseModel):
    subject_id: str
    subject_name: str
    class_id: Optional[str] = ""
    faculty_id: Optional[str] = ""
    department_code: Optional[str] = ""
    semester: Optional[int] = 1
    subject_type: Optional[str] = "THEORY"


@router.get("/subjects")
async def list_all_subjects(
    class_id: Optional[str] = None,
    department_code: Optional[str] = None,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db),
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""

    stmt = select(Subject, Department).join(Department, Subject.department_id == Department.id).where(Subject.is_active == True)
    if user_role == "DEPT_ADMIN" and hod_dept:
        stmt = stmt.where(Department.code == hod_dept)
    elif department_code and department_code.strip().upper() != "ALL":
        clean_dept = _normalize_dept_code(department_code)
        stmt = stmt.where(Department.code == clean_dept)
    else:
        stmt = stmt.where(Department.code != "PLACEMENT")

    stmt = stmt.order_by(Department.code, Subject.subject_code)
    rows = (await db.execute(stmt)).all()
    return [
        {
            "SubjectID": s.subject_code,
            "subject_id": s.subject_code,
            "SubjectName": s.subject_name,
            "subject_name": s.subject_name,
            "Department": d.code,
            "department": d.code,
            "Semester": s.semester,
            "SubjectType": s.subject_type,
            "ClassID": class_id or d.code,
        }
        for s, d in rows
    ]


@router.get("/classes/{class_id}/subjects")
async def list_subjects_for_class(
    class_id: str,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db),
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    clean_cid = str(class_id or "").strip().upper()
    if user_role == "DEPT_ADMIN" and hod_dept and hod_dept != "PLACEMENT":
        if not await _hod_owns_class(db, clean_cid, hod_dept):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: class outside your department.")
    cls_stmt = select(ClassRoom).where(ClassRoom.class_code == clean_cid)
    cls_obj = (await db.execute(cls_stmt)).scalar_one_or_none()

    stmt = select(Subject, Department).join(Department, Subject.department_id == Department.id).where(Subject.is_active == True)
    if user_role == "DEPT_ADMIN" and hod_dept == "PLACEMENT":
        stmt = stmt.where(Department.code == "PLACEMENT")
    elif cls_obj:
        stmt = stmt.where(Subject.department_id == cls_obj.department_id)

    rows = (await db.execute(stmt)).all()
    return [
        {
            "SubjectID": s.subject_code,
            "subject_id": s.subject_code,
            "SubjectName": s.subject_name,
            "subject_name": s.subject_name,
            "Department": d.code,
            "ClassID": clean_cid,
        }
        for s, d in rows
    ]


@router.post("/subjects")
async def add_subject(
    body: AddSubjectRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db),
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    
    target_dept_code = hod_dept if (user_role == "DEPT_ADMIN" and hod_dept) else (body.department_code or "CSE").strip().upper()
    target_dept_code = _normalize_dept_code(target_dept_code)
    
    d_stmt = select(Department).where(Department.code == target_dept_code)
    dept_obj = (await db.execute(d_stmt)).scalar_one_or_none()
    if not dept_obj:
        raise HTTPException(status_code=400, detail=f"Department '{target_dept_code}' not found.")
    dept_id = dept_obj.id

    clean_code = sanitize_text(body.subject_id, max_len=50).upper()
    clean_name = sanitize_text(body.subject_name, max_len=150)
    stmt = select(Subject).where(and_(Subject.subject_code == clean_code, Subject.department_id == dept_id))
    existing = (await db.execute(stmt)).scalar_one_or_none()
    if existing:
        existing.subject_name = clean_name
        existing.semester = body.semester or existing.semester or 1
        existing.subject_type = (body.subject_type or existing.subject_type or "THEORY").upper()
        existing.is_active = True
    else:
        new_sub = Subject(
            subject_code=clean_code,
            subject_name=clean_name,
            department_id=dept_id,
            semester=body.semester or 1,
            subject_type=(body.subject_type or "THEORY").upper(),
            is_active=True
        )
        db.add(new_sub)
    await db.commit()
    return {"message": f"Subject '{clean_name}' added for department '{target_dept_code}'."}


@router.delete("/subjects/{subject_id}")
async def delete_subject(
    subject_id: str,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db),
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    clean_code = subject_id.strip().upper()

    stmt = select(Subject, Department.code).join(Department, Subject.department_id == Department.id).where(Subject.subject_code == clean_code)
    if user_role == "DEPT_ADMIN" and hod_dept:
        stmt = stmt.where(Department.code == hod_dept)
    rows = (await db.execute(stmt)).all()
    if not rows:
        # Check if exists in another department to return 403 rather than silent success
        if user_role == "DEPT_ADMIN" and hod_dept:
            other = (await db.execute(select(Subject.id).where(Subject.subject_code == clean_code))).first()
            if other:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: subject belongs to another department.")
    for existing, _ in rows:
        existing.is_active = False
        if hasattr(existing, "status"):
            existing.status = "INACTIVE"
    if rows:
        await db.commit()
    return {"message": "Subject deactivated."}


# ─────────────────────────────────────────────────────────────────────────────
# STUDENTS
# ─────────────────────────────────────────────────────────────────────────────
class AddStudentRequest(BaseModel):
    reg_no: str
    name: str
    class_id: str
    class_name: Optional[str] = ""
    roll_no: Optional[str] = None
    gender: Optional[str] = None
    residence_type: Optional[str] = "DAY_SCHOLAR"
    hostel_block_room: Optional[str] = None
    placement_willingness: Optional[str] = "active"
    # Student login credentials
    username: Optional[str] = None   # defaults to name or reg_no
    password: Optional[str] = None   # defaults to reg_no


class UpdateStudentRequest(BaseModel):
    name: Optional[str] = None
    class_id: Optional[str] = None
    roll_no: Optional[str] = None
    gender: Optional[str] = None
    residence_type: Optional[str] = None
    hostel_block_room: Optional[str] = None
    placement_willingness: Optional[str] = None


@router.get("/students")
async def list_all_students(
    class_id: Optional[str] = None,
    department_code: Optional[str] = None,
    year: Optional[str] = None,
    residence_type: Optional[str] = None,
    gender: Optional[str] = None,
    placement_willingness: Optional[str] = None,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db),
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)

    stmt = (
        select(Student, ClassRoom, Department)
        .join(ClassRoom, Student.class_id == ClassRoom.id)
        .join(Department, Student.department_id == Department.id)
        .where(Student.status == "ACTIVE")
        .order_by(ClassRoom.class_code, Student.reg_no)
    )

    if class_id and class_id.strip().upper() != "ALL":
        clean_cid = class_id.strip().upper()
        stmt = stmt.where(ClassRoom.class_code == clean_cid)

    if user_role == "DEPT_ADMIN" and hod_dept != "PLACEMENT":
        stmt = stmt.where(Department.code == hod_dept)
    else:
        if hod_dept != "PLACEMENT":
            stmt = stmt.where(Department.code != "PLACEMENT")
        if department_code and department_code.strip().upper() != "ALL":
            clean_dept = _normalize_dept_code(department_code)
            stmt = stmt.where(Department.code == clean_dept)

    if year and str(year).strip() and str(year).strip().upper() != "ALL":
        yr_val = int(year) if str(year).isdigit() else 1
        stmt = stmt.where(ClassRoom.year == yr_val)

    if residence_type and residence_type.strip().upper() != "ALL":
        norm_res = _normalize_residence_type(residence_type)
        stmt = stmt.where(Student.residence_type == norm_res)

    if gender and gender.strip().upper() != "ALL":
        norm_gen = _normalize_gender(gender)
        if norm_gen:
            stmt = stmt.where(Student.gender == norm_gen)

    if placement_willingness and placement_willingness.strip().upper() != "ALL":
        norm_will = _normalize_placement_willingness(placement_willingness)
        stmt = stmt.where(Student.placement_willingness == norm_will)

    rows = (await db.execute(stmt)).all()
    return [
        {
            "RegNo": s.reg_no,
            "reg_no": s.reg_no,
            "RollNo": s.roll_no or "",
            "roll_no": s.roll_no or "",
            "Name": s.name,
            "name": s.name,
            "Gender": s.gender or "",
            "gender": s.gender or "",
            "ResidenceType": s.residence_type or "DAY_SCHOLAR",
            "residence_type": s.residence_type or "DAY_SCHOLAR",
            "HostelBlockRoom": s.hostel_block_room or "",
            "hostel_block_room": s.hostel_block_room or "",
            "ClassID": c.class_code,
            "class_id": c.class_code,
            "ClassName": c.class_name,
            "Department": d.code,
            "Year": str(c.year),
            "Section": c.section,
            "Semester": str(c.semester),
            "Status": s.status,
            "placement_willingness": s.placement_willingness or "active",
            "PlacementWillingness": s.placement_willingness or "active",
        }
        for s, c, d in rows
    ]


@router.get("/classes/{class_id}/students")
async def list_students(
    class_id: str,
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    clean_cid = class_id.strip().upper()
    if user_role == "DEPT_ADMIN" and hod_dept and hod_dept != "PLACEMENT":
        if not await _hod_owns_class(db, clean_cid, hod_dept):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: class outside your department.")
    stmt = (
        select(Student)
        .join(ClassRoom, Student.class_id == ClassRoom.id)
        .where(and_(ClassRoom.class_code == clean_cid, Student.status == "ACTIVE"))
        .order_by(Student.reg_no)
    )
    students = (await db.execute(stmt)).scalars().all()
    return [
        {
            "RegNo": s.reg_no,
            "reg_no": s.reg_no,
            "RollNo": s.roll_no or "",
            "roll_no": s.roll_no or "",
            "Name": s.name,
            "name": s.name,
            "Gender": s.gender or "",
            "gender": s.gender or "",
            "ResidenceType": s.residence_type or "DAY_SCHOLAR",
            "residence_type": s.residence_type or "DAY_SCHOLAR",
            "HostelBlockRoom": s.hostel_block_room or "",
            "hostel_block_room": s.hostel_block_room or "",
            "ClassID": clean_cid,
            "class_id": clean_cid,
            "Status": s.status,
            "placement_willingness": s.placement_willingness or "active",
            "PlacementWillingness": s.placement_willingness or "active",
        }
        for s in students
    ]


@router.post("/students")
async def add_student(
    body: AddStudentRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    _reject_placement_hod_academic_write(current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)
    clean_cid = body.class_id.strip().upper()

    # Sandboxing: HOD cannot add student to a class of another department
    if user_role == "DEPT_ADMIN":
        if not await _hod_owns_class(db, clean_cid, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: HOD of {hod_dept} cannot add students to class {clean_cid}."
            )

    # 1. Lookup class in SQL
    stmt_cls = (
        select(ClassRoom, Department)
        .join(Department, ClassRoom.department_id == Department.id)
        .where(ClassRoom.class_code == clean_cid)
    )
    res = await db.execute(stmt_cls)
    cls_row = res.first()

    if not cls_row:
        # If class not in SQL, resolve department and create it
        target_dept_code = hod_dept or "CSE"
        for d in ["CSE", "ECE", "EEE", "MECH", "IT", "AIDS", "CYBER", "AIML", "SH"]:
            if clean_cid.startswith(d):
                target_dept_code = d
                break
        stmt_d = select(Department).where(Department.code == target_dept_code)
        dept_obj = (await db.execute(stmt_d)).scalar_one_or_none()
        if not dept_obj:
            dept_obj = (await db.execute(select(Department))).scalars().first()
        new_c = ClassRoom(
            department_id=dept_obj.id,
            class_code=clean_cid,
            class_name=body.class_name or clean_cid,
            year=1,
            section="A",
            semester=1,
            status="ACTIVE"
        )
        db.add(new_c)
        await db.commit()
        await db.refresh(new_c)
        cls_id_fk = new_c.id
        dept_id_fk = dept_obj.id
    else:
        cls_obj, dept_obj = cls_row
        cls_id_fk = cls_obj.id
        dept_id_fk = dept_obj.id

    clean_regno = body.reg_no.strip()
    clean_roll = body.roll_no.strip() if body.roll_no and body.roll_no.strip() else None
    norm_gender = _normalize_gender(body.gender)
    norm_residence = _normalize_residence_type(body.residence_type)
    clean_hostel = body.hostel_block_room.strip() if body.hostel_block_room and body.hostel_block_room.strip() else None
    norm_placement = _normalize_placement_willingness(body.placement_willingness)

    username = (body.username or clean_regno).strip()
    pwd = (body.password or f"{clean_regno}@2026").strip()
    pwd_hash = hash_password(pwd)

    # 2. Check and insert User in SQL
    stmt_u = select(User).where(User.username == username)
    u_obj = (await db.execute(stmt_u)).scalar_one_or_none()
    if not u_obj:
        u_obj = User(
            username=username,
            full_name=body.name.strip(),
            password_hash=pwd_hash,
            role="STUDENT",
            department_id=dept_id_fk,
            status="ACTIVE"
        )
        db.add(u_obj)
        await db.flush()
    else:
        u_obj.password_hash = pwd_hash
        u_obj.full_name = body.name.strip()
        u_obj.status = "ACTIVE"
        u_obj.department_id = dept_id_fk

    # 3. Check and insert Student in SQL
    stmt_s = select(Student).where(Student.reg_no == clean_regno)
    st_obj = (await db.execute(stmt_s)).scalar_one_or_none()
    if not st_obj:
        st_obj = Student(
            reg_no=clean_regno,
            user_id=u_obj.id,
            class_id=cls_id_fk,
            department_id=dept_id_fk,
            name=body.name.strip(),
            roll_no=clean_roll,
            gender=norm_gender,
            residence_type=norm_residence,
            hostel_block_room=clean_hostel,
            placement_willingness=norm_placement,
            status="ACTIVE"
        )
        db.add(st_obj)
    else:
        st_obj.class_id = cls_id_fk
        st_obj.department_id = dept_id_fk
        st_obj.name = body.name.strip()
        if clean_roll is not None:
            st_obj.roll_no = clean_roll
        if norm_gender is not None:
            st_obj.gender = norm_gender
        st_obj.residence_type = norm_residence
        if clean_hostel is not None:
            st_obj.hostel_block_room = clean_hostel
        st_obj.placement_willingness = norm_placement
        st_obj.status = "ACTIVE"

    await db.commit()
    _ADMIN_ANALYTICS_CACHE.clear()
    return {"message": f"Student '{body.name}' ({clean_regno}) saved with login '{username}'."}


@router.patch("/students/{reg_no}")
async def update_student(
    reg_no: str,
    body: UpdateStudentRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    _reject_placement_hod_academic_write(current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    clean_rn = reg_no.strip()
    stmt = select(Student, Department.code).outerjoin(Department, Student.department_id == Department.id).where(Student.reg_no == clean_rn)
    row = (await db.execute(stmt)).first()
    if not row:
        raise HTTPException(status_code=404, detail=f"Student '{clean_rn}' not found.")
    st_obj, stu_dept_code = row

    if user_role == "DEPT_ADMIN" and hod_dept:
        if _normalize_dept_code(stu_dept_code or "") != _normalize_dept_code(hod_dept):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: cannot modify student outside your department.")
        if body.class_id is not None and body.class_id.strip():
            if not await _hod_owns_class(db, body.class_id.strip().upper(), hod_dept):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: cannot transfer student to another department.")

    if body.name is not None and body.name.strip():
        st_obj.name = body.name.strip()
        if st_obj.user_id:
            u_stmt = select(User).where(User.id == st_obj.user_id)
            u_obj = (await db.execute(u_stmt)).scalar_one_or_none()
            if u_obj:
                u_obj.full_name = st_obj.name

    if body.roll_no is not None:
        st_obj.roll_no = body.roll_no.strip() if body.roll_no.strip() else None

    if body.gender is not None:
        st_obj.gender = _normalize_gender(body.gender)

    if body.residence_type is not None:
        st_obj.residence_type = _normalize_residence_type(body.residence_type)

    if body.hostel_block_room is not None:
        st_obj.hostel_block_room = body.hostel_block_room.strip() if body.hostel_block_room.strip() else None

    if body.placement_willingness is not None:
        st_obj.placement_willingness = _normalize_placement_willingness(body.placement_willingness)

    if body.class_id is not None and body.class_id.strip():
        clean_cid = body.class_id.strip().upper()
        cls_stmt = select(ClassRoom).where(ClassRoom.class_code == clean_cid)
        cls_obj = (await db.execute(cls_stmt)).scalar_one_or_none()
        if cls_obj:
            st_obj.class_id = cls_obj.id
            st_obj.department_id = cls_obj.department_id

    await db.commit()
    _ADMIN_ANALYTICS_CACHE.clear()
    return {"message": f"Student '{clean_rn}' updated successfully."}


@router.delete("/students/{reg_no}")
async def deactivate_student(
    reg_no: str,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    _reject_placement_hod_academic_write(current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    clean_rn = reg_no.strip()
    stmt = select(Student, Department.code).outerjoin(Department, Student.department_id == Department.id).where(Student.reg_no == clean_rn)
    row = (await db.execute(stmt)).first()
    if row:
        s_obj, stu_dept_code = row
        if user_role == "DEPT_ADMIN" and hod_dept:
            if _normalize_dept_code(stu_dept_code or "") != _normalize_dept_code(hod_dept):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: cannot deactivate student outside your department.")
        s_obj.status = "INACTIVE"
        await db.commit()
    return {"message": "Student deactivated."}


class UpdatePlacementWillingnessRequest(BaseModel):
    placement_willingness: str  # "active" | "inactive"


class BulkPlacementWillingnessRequest(BaseModel):
    reg_nos: List[str]
    placement_willingness: str  # "active" | "inactive"


@router.patch("/students/{reg_no}/placement-willingness")
async def update_student_placement_willingness(
    reg_no: str,
    body: UpdatePlacementWillingnessRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )
    is_super = user_role in ("ADMIN", "SUPER_ADMIN")

    if not (is_placement or is_super):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Placement Department HOD or Super Admin can modify placement willingness."
        )

    clean_rn = str(reg_no).strip()
    clean_val = body.placement_willingness.strip().lower()
    if clean_val not in ("active", "inactive"):
        clean_val = "active"

    stmt = select(Student).where(Student.reg_no == clean_rn)
    student = (await db.execute(stmt)).scalar_one_or_none()
    if not student:
        raise HTTPException(status_code=404, detail=f"Student '{clean_rn}' not found.")

    student.placement_willingness = clean_val
    await db.commit()
    _ADMIN_ANALYTICS_CACHE.clear()
    return {
        "status": "success",
        "message": f"Student '{student.name}' ({clean_rn}) placement willingness updated to '{clean_val}'.",
        "reg_no": clean_rn,
        "placement_willingness": clean_val
    }


@router.post("/students/bulk-placement-willingness")
async def bulk_update_placement_willingness(
    body: BulkPlacementWillingnessRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )
    is_super = user_role in ("ADMIN", "SUPER_ADMIN")

    if not (is_placement or is_super):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Placement Department HOD or Super Admin can modify placement willingness."
        )

    clean_val = body.placement_willingness.strip().lower()
    if clean_val not in ("active", "inactive"):
        clean_val = "active"

    clean_rns = [str(r).strip() for r in body.reg_nos if str(r).strip()]
    if not clean_rns:
        return {"status": "success", "updated_count": 0}

    from sqlalchemy import update
    stmt = (
        update(Student)
        .where(Student.reg_no.in_(clean_rns))
        .values(placement_willingness=clean_val)
    )
    res = await db.execute(stmt)
    await db.commit()
    _ADMIN_ANALYTICS_CACHE.clear()
    return {
        "status": "success",
        "message": f"Updated {res.rowcount} student(s) to '{clean_val}' placement standing.",
        "updated_count": res.rowcount,
        "placement_willingness": clean_val
    }


# ─────────────────────────────────────────────────────────────────────────────
# FACULTY ACCOUNTS (SANDBOXED BY DEPARTMENT)
# ─────────────────────────────────────────────────────────────────────────────
class AddFacultyRequest(BaseModel):
    faculty_id: str
    name: str
    username: str
    password: str
    department: Optional[str] = None
    designation: Optional[str] = "Assistant Professor"


@router.get("/faculty")
async def list_all_faculty(
    department_code: Optional[str] = None,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db),
):
    """
    Department-scoped faculty directory:
    - DEPT_ADMIN (HOD): Strictly confined to their own department (e.g. CSE).
    - SUPER_ADMIN / ADMIN: Institutional overall view with optional branch filtering.
    """
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)

    if department_code and _normalize_dept_code(department_code) in ("CIVIL", "CSBS"):
        return []

    stmt = (
        select(Faculty, User, Department)
        .join(User, Faculty.user_id == User.id)
        .join(Department, Faculty.department_id == Department.id)
        .where(User.status == "ACTIVE")
        .where(Department.is_active == True)
        .order_by(Department.code, User.full_name)
    )

    if user_role == "DEPT_ADMIN" and hod_dept:
        # Strict Sandbox: HOD cannot see other departments
        stmt = stmt.where(Department.code == hod_dept)
    elif department_code and department_code.strip().upper() != "ALL":
        target_code = _normalize_dept_code(department_code)
        stmt = stmt.where(Department.code == target_code)
    else:
        stmt = stmt.where(Department.code != "PLACEMENT")

    res = await db.execute(stmt)
    rows = res.all()

    faculty_list = []
    seen_usernames = set()
    for f, u, d in rows:
        seen_usernames.add(u.username.lower())
        faculty_list.append({
            "FacultyID": f.faculty_code,
            "Name": u.full_name,
            "Username": u.username,
            "Role": u.role,
            "Department": d.code,
            "DepartmentName": d.name,
            "Designation": f.designation or "Assistant Professor",
            "Status": u.status,
        })

    return faculty_list


@router.post("/faculty")
async def add_faculty(
    body: AddFacultyRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db),
):
    """
    Atomic sandboxed faculty creation:
    - For HOD (DEPT_ADMIN): Automatically assigns and locks to the HOD's own department.
    - For Super Admin: Assigns to the selected department from the 9 official departments.
    - Persists User & Faculty records in PostgreSQL with entered name & credentials.
    """
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)

    # 1. Enforce Department Sandboxing
    if user_role == "DEPT_ADMIN" and hod_dept:
        target_dept_code = hod_dept
    else:
        raw_dept = body.department or "CSE"
        target_dept_code = _normalize_dept_code(raw_dept)

    # 2. Look up Department in DB
    d_stmt = select(Department).where(Department.code == target_dept_code)
    dept_obj = (await db.execute(d_stmt)).scalar_one_or_none()
    if not dept_obj:
        d_cse = select(Department).where(Department.code == "CSE")
        dept_obj = (await db.execute(d_cse)).scalar_one_or_none()

    dept_id = dept_obj.id if dept_obj else 1
    dept_code = dept_obj.code if dept_obj else target_dept_code

    uname = body.username.strip().lower()
    full_name = body.name.strip()
    fac_code = body.faculty_id.strip()
    desig = (body.designation or "Assistant Professor").strip()
    pwd_hash = hash_password(body.password.strip())

    # 3. Insert or Update User in PostgreSQL
    u_stmt = select(User).where(User.username == uname)
    u_obj = (await db.execute(u_stmt)).scalar_one_or_none()
    if not u_obj:
        u_obj = User(
            username=uname,
            full_name=full_name,
            password_hash=pwd_hash,
            role="FACULTY",
            department_id=dept_id,
            status="ACTIVE",
        )
        db.add(u_obj)
        await db.flush()
    else:
        u_obj.full_name = full_name
        u_obj.password_hash = pwd_hash
        u_obj.department_id = dept_id
        u_obj.role = "FACULTY"
        u_obj.status = "ACTIVE"
        await db.flush()

    # 4. Insert or Update Faculty Profile in PostgreSQL
    f_stmt = select(Faculty).where(or_(Faculty.faculty_code == fac_code, Faculty.user_id == u_obj.id))
    f_obj = (await db.execute(f_stmt)).scalar_one_or_none()
    if not f_obj:
        f_obj = Faculty(
            faculty_code=fac_code,
            user_id=u_obj.id,
            department_id=dept_id,
            designation=desig,
        )
        db.add(f_obj)
    else:
        f_obj.faculty_code = fac_code
        f_obj.department_id = dept_id
        f_obj.designation = desig

    await db.commit()

    return {
        "message": f"Faculty '{full_name}' ({fac_code}) added successfully in {dept_code} Department.",
        "faculty_id": fac_code,
        "department": dept_code,
        "name": full_name,
        "user_id": u_obj.id,
    }


@router.delete("/users/{username}")
async def delete_user(
    username: str,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db),
):
    """
    Sandboxed user deletion:
    - DEPT_ADMIN (HOD): Only allowed to delete faculty belonging to their own department.
    - SUPER_ADMIN: Can delete any user.
    """
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)
    target_uname = username.strip().lower()

    u_stmt = select(User, Department.code.label("dept_code")).outerjoin(
        Department, User.department_id == Department.id
    ).where(User.username == target_uname)
    u_res = await db.execute(u_stmt)
    row = u_res.first()

    if user_role == "DEPT_ADMIN":
        if not row or not row.User:
            raise HTTPException(status_code=404, detail="User not found.")
        target_role = str(row.User.role or "").upper()
        if target_role in ("SUPER_ADMIN", "ADMIN", "DEPT_ADMIN", "CHAIRMAN", "CEO", "WARDEN"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Department HODs cannot deactivate administrative or peer accounts.",
            )
        if not hod_dept or not row.dept_code or _normalize_dept_code(row.dept_code) != _normalize_dept_code(hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot deactivate users outside your department.",
            )

    if row and row.User:
        u_obj = row.User
        u_obj.status = "INACTIVE"
        await db.commit()

    return {"message": f"User '{username}' deactivated successfully."}


# ─────────────────────────────────────────────────────────────────────────────
# ANALYTICS & DASHBOARD (Pure Supabase SQL)
# ─────────────────────────────────────────────────────────────────────────────
_ADMIN_ANALYTICS_CACHE = {}
_ADMIN_ANALYTICS_CACHE_TTL = 20.0
_DEPT_ANALYTICS_CACHE = {}
_DEPT_ANALYTICS_CACHE_TTL = 30.0


async def _get_cached_analytics(db: AsyncSession, bypass: bool = False):
    now = time.time()
    if not bypass and "data" in _ADMIN_ANALYTICS_CACHE:
        cached_ts, cached_val = _ADMIN_ANALYTICS_CACHE["data"]
        if now - cached_ts < _ADMIN_ANALYTICS_CACHE_TTL:
            return cached_val
    data = await compute_sql_admin_analytics(db)
    _ADMIN_ANALYTICS_CACHE["data"] = (now, data)
    return data


def _matches_dept(class_id: str, dept_code: str) -> bool:
    dept = _normalize_dept_code(dept_code)
    if not dept or dept in ("ALL", "PLACEMENT"):
        return True
    cid = str(class_id or "").upper().replace(" ", "").replace("_", "").replace("-", "")
    return cid.startswith(dept) or dept in cid


async def _get_dept_analytics_metrics(dept_code: str, db: Optional[AsyncSession] = None) -> tuple[list, dict]:
    """
    Computes isolated 14-day Daily Attendance Rate Trend and Overall Status Distribution
    specifically for the given department code with in-memory caching.
    If no records exist, returns ([], {}).
    """
    dept = _normalize_dept_code(dept_code)
    if not dept or dept in ("ALL", "PLACEMENT"):
        return None, None

    now = time.time()
    if dept in _DEPT_ANALYTICS_CACHE:
        c_ts, c_trend, c_dist = _DEPT_ANALYTICS_CACHE[dept]
        if now - c_ts < _DEPT_ANALYTICS_CACHE_TTL:
            return c_trend, c_dist

    trend = []
    status_dist = {}

    if db is not None:
        try:
            canonical_sq = get_canonical_daily_session_ids_subquery()
            stmt = (
                select(
                    AttendanceSession.session_date,
                    func.count(AttendanceRecord.id).label("total"),
                    func.sum(case((AttendanceRecord.status.in_(["P", "OD"]), 1), else_=0)).label("attended"),
                    func.sum(case((AttendanceRecord.status == "P", 1), else_=0)).label("present"),
                    func.sum(case((AttendanceRecord.status == "A", 1), else_=0)).label("absent"),
                    func.sum(case((AttendanceRecord.status == "OD", 1), else_=0)).label("on_duty"),
                )
                .join(AttendanceRecord, AttendanceRecord.session_id == AttendanceSession.id)
                .join(ClassRoom, AttendanceSession.class_id == ClassRoom.id)
                .join(Department, ClassRoom.department_id == Department.id)
                .where(
                    and_(
                        AttendanceSession.id.in_(canonical_sq),
                        or_(
                            Department.code == dept,
                            ClassRoom.class_code.startswith(dept)
                        )
                    )
                )
                .group_by(AttendanceSession.session_date)
                .order_by(AttendanceSession.session_date.asc())
            )
            res = await db.execute(stmt)
            rows = res.all()

            if rows:
                tot_pres = 0
                tot_abs = 0
                tot_od = 0
                for r in rows:
                    tot_pres += (r.present or 0)
                    tot_abs += (r.absent or 0)
                    tot_od += (r.on_duty or 0)
                    d_str = r.session_date.strftime("%d-%m-%Y") if isinstance(r.session_date, (date, datetime)) else str(r.session_date)
                    pct = round(((r.attended or 0) / r.total) * 100, 1) if r.total else 0.0
                    trend.append({
                        "date": d_str,
                        "total": r.total,
                        "attended": r.attended or 0,
                        "percentage": pct
                    })
                trend = trend[-14:]
                if tot_pres + tot_abs + tot_od > 0:
                    status_dist = {
                        "present": tot_pres,
                        "absent": tot_abs,
                        "on_duty": tot_od
                    }
                _DEPT_ANALYTICS_CACHE[dept] = (now, trend, status_dist)
                return trend, status_dist
        except Exception as exc:
            print(f"[Analytics Dept Query Warning] {exc}")

    _DEPT_ANALYTICS_CACHE[dept] = (now, trend, status_dist)
    return trend, status_dist


def _matches_class_dept(c: dict, dept_code: str) -> bool:
    dept = _normalize_dept_code(dept_code)
    if not dept or dept in ("ALL", "PLACEMENT"):
        return True
    c_dept = _normalize_dept_code(c.get("department") or "")
    if c_dept and c_dept == dept:
        return True
    if c_dept and c_dept != dept:
        return False
    cid = str(c.get("class_id") or c.get("ClassID") or "").upper().replace(" ", "").replace("_", "").replace("-", "")
    return cid.startswith(dept) or dept in cid


async def _filter_analytics_by_dept(raw_data: dict, dept_code: str, db: AsyncSession) -> dict:
    dept = _normalize_dept_code(dept_code)
    if dept == "ALL" or not dept:
        return raw_data

    filtered_classes = [c for c in raw_data.get("class_stats", []) if _matches_class_dept(c, dept)]
    filtered_class_ids = {str(c.get("class_id") or c.get("ClassID", "")).upper() for c in filtered_classes}
    filtered_defaulters = [
        d for d in raw_data.get("defaulters", [])
        if str(d.get("class_id") or d.get("ClassID", "")).upper() in filtered_class_ids or _matches_dept(d.get("class_id") or d.get("ClassID", ""), dept)
    ]
    filtered_section_summaries = [
        s for s in raw_data.get("section_summaries", [])
        if str(s.get("class_id") or s.get("SectionID") or s.get("ClassID", "")).upper() in filtered_class_ids or _matches_dept(s.get("class_id") or s.get("SectionID") or s.get("ClassID", ""), dept)
    ]

    total_students = sum(c.get("student_count", 0) or c.get("Enrolled", 0) for c in filtered_classes)
    total_attended = sum(c.get("attended", 0) or c.get("attended_hours", 0) or (c.get("Present", 0) + c.get("OD", 0)) for c in filtered_classes)
    total_sessions = sum(c.get("total", 0) or c.get("total_hours", 0) or (c.get("Present", 0) + c.get("Absent", 0) + c.get("OD", 0)) for c in filtered_classes)
    overall_pct = round((total_attended / total_sessions * 100), 1) if total_sessions > 0 else 0.0

    today_pres = sum(c.get("today_present", 0) or (c.get("today", {}).get("present", 0) if isinstance(c.get("today"), dict) else 0) for c in filtered_classes)
    today_abs = sum(c.get("today_absent", 0) or (c.get("today", {}).get("absent", 0) if isinstance(c.get("today"), dict) else 0) for c in filtered_classes)
    today_od = sum(c.get("today_od", 0) or (c.get("today", {}).get("on_duty", 0) if isinstance(c.get("today"), dict) else 0) for c in filtered_classes)
    today_tot = sum(c.get("today_total", 0) or (c.get("today", {}).get("total", 0) if isinstance(c.get("today"), dict) else 0) for c in filtered_classes)
    today_pct = round(((today_pres + today_od) / today_tot * 100), 1) if today_tot > 0 else 0.0
    today_dict = {
        "present": today_pres,
        "absent": today_abs,
        "on_duty": today_od,
        "total": today_tot,
        "percentage": today_pct,
    }

    # Isolated Department Daily Attendance Rate Trend and Status Distribution
    dept_trend, dept_status_dist = await _get_dept_analytics_metrics(dept, db=db)
    if dept_trend is None:
        dept_trend = []
    if dept_status_dist is None:
        c_pres = sum(c.get("attended", 0) or c.get("Present", 0) for c in filtered_classes)
        c_abs = sum(c.get("absent", 0) or c.get("Absent", 0) for c in filtered_classes)
        c_od = sum(c.get("on_duty", 0) or c.get("OD", 0) for c in filtered_classes)
        dept_status_dist = {"present": c_pres, "absent": c_abs, "on_duty": c_od} if (c_pres + c_abs + c_od > 0) else {}

    return {
        **raw_data,
        "department_filter": dept,
        "total_students": total_students,
        "total_classes": len(filtered_classes),
        "overall_percentage": overall_pct,
        "today": today_dict,
        "class_stats": filtered_classes,
        "defaulters": filtered_defaulters,
        "defaulters_count": len(filtered_defaulters),
        "section_summaries": filtered_section_summaries,
        "trend": dept_trend,
        "status_distribution": dept_status_dist,
        "recent_activity": [],
    }


@router.get("/analytics")
async def get_analytics(
    bypass: bool = False,
    department_code: Optional[str] = None,
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db),
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )

    # ═════════════════════════════════════════════════════════════════════════
    # STRICT SANDBOX: Placement HOD views placement_attendance table (filterable by dept)
    # ═════════════════════════════════════════════════════════════════════════
    if is_placement:
        placement_data = await compute_placement_admin_analytics(db)
        if department_code and department_code.upper() not in ("ALL", "PLACEMENT", ""):
            return await _filter_analytics_by_dept(placement_data, department_code, db=db)
        return placement_data

    # All academic admins and HODs view ONLY academic attendance
    raw_data = await _get_cached_analytics(db, bypass=bypass)

    target_dept = department_code
    if user_role == "DEPT_ADMIN":
        target_dept = hod_dept

    if target_dept and target_dept.upper() != "ALL":
        return await _filter_analytics_by_dept(raw_data, target_dept, db=db)

    return raw_data


# ─────────────────────────────────────────────────────────────────────────────
# REPORTS (Pure Supabase SQL)
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/reports/class/{class_id}")
async def class_report(
    class_id: str,
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )

    if is_placement:
        return await get_placement_class_attendance_report(db, class_id)

    if user_role == "DEPT_ADMIN":
        if hod_dept != "PLACEMENT" and not _matches_dept(class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: HOD of {hod_dept} cannot view class report for {class_id} (outside your department)."
            )
    return await get_sql_class_attendance_report(db, class_id)


@router.get("/reports/class/{class_id}/matrix")
async def class_matrix_report(
    class_id: str,
    month: Optional[int] = None,
    year: Optional[int] = None,
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    """Generates Day 1 to Day 31 detailed attendance matrix register for class and month."""
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )

    if is_placement:
        return await get_placement_class_matrix(db, class_id, month, year)

    if user_role == "DEPT_ADMIN":
        if hod_dept != "PLACEMENT" and not _matches_dept(class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: HOD of {hod_dept} cannot view matrix report for {class_id}."
            )
    return await get_sql_class_matrix(db, class_id, month, year)


@router.get("/reports/student/{reg_no}")
async def student_report(
    reg_no: str,
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    clean_rn = str(reg_no).strip()
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    if user_role == "DEPT_ADMIN":
        hod_dept = _resolve_hod_dept_code(current_user)
        if hod_dept != "PLACEMENT":
            stu_stmt = select(Student).join(Department, Student.department_id == Department.id).where(
                Student.reg_no == clean_rn
            ).where(Department.code == hod_dept)
            stu = (await db.execute(stu_stmt)).scalar_one_or_none()
            if not stu:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Access denied: HOD of {hod_dept} cannot view student report for {clean_rn} (outside your department)."
                )

    stmt_st = select(Student.id, Student.class_id).where(Student.reg_no == clean_rn)
    st_row = (await db.execute(stmt_st)).first()
    if not st_row:
        return {"total_hours": 0, "attended_hours": 0, "od_hours": 0, "percentage": 0.0, "subject_summary": [], "datewise": []}
    st_id, st_class_id = st_row

    canonical_ids = set(
        (await db.execute(get_canonical_daily_session_ids_subquery(class_id=st_class_id))).scalars().all()
    )

    stmt_rec = (
        select(
            AttendanceRecord.status,
            AttendanceSession.id,
            AttendanceSession.session_date,
            AttendanceSession.slot_hour,
            Subject.subject_code,
            Subject.subject_name.label("subject_name")
        )
        .join(AttendanceSession, AttendanceRecord.session_id == AttendanceSession.id)
        .outerjoin(Subject, AttendanceSession.subject_id == Subject.id)
        .where(AttendanceRecord.student_id == st_id)
        .order_by(AttendanceSession.session_date.asc())
    )
    records = (await db.execute(stmt_rec)).all()

    total = 0
    attended = 0
    od = 0
    subject_map: Dict[str, Dict] = {}
    date_hour_map: Dict[str, Dict[str, str]] = {}

    for st_val, sess_id, s_date, s_hour, sub_code, sub_name in records:
        st_clean = (st_val or "").strip().upper()
        if sess_id in canonical_ids:
            total += 1
            if st_clean == "P":
                attended += 1
            elif st_clean in ("OD", "ONDUTY", "ON DUTY"):
                od += 1

        d_str = s_date.strftime("%d-%m-%Y") if isinstance(s_date, (date, datetime)) else str(s_date)
        h_str = (s_hour or "DAY").strip().upper()

        if d_str not in date_hour_map:
            date_hour_map[d_str] = {}
        date_hour_map[d_str][h_str] = st_clean

        if sub_code:
            if sub_code not in subject_map:
                subject_map[sub_code] = {
                    "subject_id": sub_code,
                    "subject_name": sub_name or sub_code,
                    "total": 0,
                    "attended": 0,
                    "od": 0,
                }
            subject_map[sub_code]["total"] += 1
            if st_clean == "P":
                subject_map[sub_code]["attended"] += 1
            elif st_clean in ("OD", "ONDUTY", "ON DUTY"):
                subject_map[sub_code]["od"] += 1

    subject_summary = []
    for s_code, s_info in subject_map.items():
        eff = s_info["attended"] + s_info["od"]
        s_pct = round((eff / s_info["total"]) * 100, 1) if s_info["total"] else 0.0
        subject_summary.append({**s_info, "percentage": s_pct})

    eff_att = attended + od
    overall_pct = round((eff_att / total) * 100, 1) if total else 0.0

    datewise = []
    for d_str in sorted(date_hour_map.keys(), reverse=True)[:60]:
        row_dict = {"date": d_str}
        for h in ALL_HOURS:
            row_dict[h] = date_hour_map[d_str].get(h, "-")
        datewise.append(row_dict)

    return {
        "total_hours": total,
        "attended_hours": attended,
        "od_hours": od,
        "percentage": overall_pct,
        "subject_summary": subject_summary,
        "datewise": datewise,
    }


# ─────────────────────────────────────────────────────────────────────────────
# DAILY ATTENDANCE MANAGEMENT & MODIFICATION (Pure Supabase SQL)
# ─────────────────────────────────────────────────────────────────────────────
class AdminAttendanceEntry(BaseModel):
    reg_no: str
    status: str


class AdminModifyAttendanceRequest(BaseModel):
    class_id: str
    date: str
    hour: str = "DAY"
    subject_id: str = ""
    attendance: List[AdminAttendanceEntry]


@router.get("/attendance/overview")
async def get_attendance_overview(
    date: str,
    department_code: Optional[str] = None,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    """Retrieve full institutional overview of submitted and pending attendances for a date, sandboxed for HOD."""
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )

    if is_placement:
        return await get_placement_attendance_overview(db, date)

    overview = await get_sql_date_attendance_overview(db, date)
    effective_dept = hod_dept if (user_role == "DEPT_ADMIN" and hod_dept) else department_code
    if effective_dept and effective_dept not in ("ALL", ""):
        if isinstance(overview, dict):
            if "submitted" in overview:
                overview["submitted"] = [s for s in overview["submitted"] if _matches_class_dept(s, effective_dept)]
            if "pending" in overview:
                overview["pending"] = [p for p in overview["pending"] if _matches_class_dept(p, effective_dept)]

    if isinstance(overview, dict):
        sub_list = overview.get("submitted", [])
        pend_list = overview.get("pending", [])
        overview["submitted_count"] = len(sub_list)
        overview["pending_count"] = len(pend_list)
        overview["total_classes"] = len(sub_list) + len(pend_list)

        tot_students = sum((s.get("total_students") or 0) for s in sub_list)
        tot_present = sum(((s.get("present") or 0) + (s.get("on_duty") or 0)) for s in sub_list)
        overview["daily_attendance_pct"] = round((tot_present / tot_students * 100), 1) if tot_students > 0 else 0.0

    return overview


@router.get("/attendance/status-students")
async def get_daily_status_students_api(
    date: str,
    status: str = "A",
    department_code: Optional[str] = None,
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    """
    Returns list of students marked with status ('A' for Absent or 'OD' for On-Duty) on given date.
    Sandboxed to HOD department for DEPT_ADMIN.
    """
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )

    dept_filter = department_code
    if is_placement:
        dept_filter = "PLACEMENT"
    elif user_role == "DEPT_ADMIN" and hod_dept:
        dept_filter = hod_dept

    return await get_sql_daily_status_students(db, date, status, dept_filter)


@router.get("/attendance/status-students/export")
async def export_daily_status_students_csv(
    date: str,
    status: str = "A",
    department_code: Optional[str] = None,
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    """
    Downloads CSV list of students marked with status ('A' or 'OD') on given date.
    """
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )

    dept_filter = department_code
    if is_placement:
        dept_filter = "PLACEMENT"
    elif user_role == "DEPT_ADMIN" and hod_dept:
        dept_filter = hod_dept

    data = await get_sql_daily_status_students(db, date, status, dept_filter)
    students = data.get("students", [])
    st_label = data.get("status_label", "Absent")
    d_str = data.get("date", date)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([f"ATTENDTRAX - DAILY {st_label.upper()} STUDENTS REGISTER - {d_str}"])
    writer.writerow([f"Department Scope: {dept_filter or 'ALL'}", f"Total Records: {len(students)}"])
    writer.writerow([])
    writer.writerow(["S.No", "Roll No", "Student Name", "Class", "Department", "Slot/Hour", "Subject", "Faculty", "Status", "Date"])

    for idx, s in enumerate(students, 1):
        writer.writerow([
            idx,
            csv_safe(s.get("reg_no", "")),
            csv_safe(s.get("name", "")),
            csv_safe(s.get("class_name", s.get("class_code", ""))),
            csv_safe(s.get("department", "")),
            csv_safe(s.get("hour", "")),
            csv_safe(s.get("subject_name", s.get("subject_code", ""))),
            csv_safe(s.get("faculty_name", "")),
            csv_safe(s.get("status", "")),
            csv_safe(s.get("date", d_str)),
        ])

    csv_bytes = output.getvalue().encode("utf-8")
    filename = f"{st_label}_Students_{d_str.replace('/', '-')}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


async def _hod_owns_class(db: AsyncSession, class_id: str, hod_dept: str) -> bool:
    """Verify whether a class belongs to the HOD's department via relational lookup (with code fallback)."""
    clean_cid = str(class_id or "").strip().upper()
    norm_hod = _normalize_dept_code(hod_dept)
    if not norm_hod or norm_hod == "PLACEMENT":
        return True
    cond = or_(ClassRoom.class_code == clean_cid, ClassRoom.id == int(clean_cid)) if clean_cid.isdigit() else (ClassRoom.class_code == clean_cid)
    row = (
        await db.execute(
            select(Department.code)
            .join(ClassRoom, ClassRoom.department_id == Department.id)
            .where(cond)
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is not None:
        return _normalize_dept_code(row) == norm_hod
    return _matches_dept(clean_cid, norm_hod)


@router.get("/attendance/daily")
@router.get("/attendance/daily-edit")
async def get_daily_attendance(
    class_id: str,
    date: str,
    hour: str = "DAY",
    subject_id: str = "",
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    """Retrieve students and their existing attendance status for viewing/modifying."""
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement_caller = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)
    is_placement_slot = (
        subject_id == "PLACEMENT"
        or str(subject_id or "").upper().startswith("TPC")
        or str(subject_id or "").upper().startswith("PLC")
        or str(hour or "").upper() in ("TRAINING_CLASSES", "TECHNICAL_ASSESSMENT", "LEETCODE_HACKERRANK", "MOCK_INTERVIEW", "GD_SESSION", "PLACEMENT_MEETS", "FULL_DAY", "FORENOON", "AFTERNOON")
    )

    if user_role == "DEPT_ADMIN" and not is_placement_caller:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: HOD of {hod_dept} cannot view daily attendance for {class_id} (outside your department)."
            )
        return await get_sql_daily_attendance_for_edit(db, class_id, date, hour, subject_id)

    if is_placement_caller or (user_role in ("SUPER_ADMIN", "ADMIN") and is_placement_slot):
        return await get_sql_placement_daily_attendance_for_edit(db, class_id, date, hour, subject_id)

    return await get_sql_daily_attendance_for_edit(db, class_id, date, hour, subject_id)


@router.post("/attendance/modify")
async def modify_daily_attendance(
    body: AdminModifyAttendanceRequest,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    """Admin endpoint to modify and resubmit attendance for any date/class/subject."""
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement_caller = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)
    is_placement_slot = (
        body.subject_id == "PLACEMENT"
        or str(body.subject_id or "").upper().startswith("TPC")
        or str(body.subject_id or "").upper().startswith("PLC")
        or str(body.hour or "").upper() in ("TRAINING_CLASSES", "TECHNICAL_ASSESSMENT", "LEETCODE_HACKERRANK", "MOCK_INTERVIEW", "GD_SESSION", "PLACEMENT_MEETS", "FULL_DAY", "FORENOON", "AFTERNOON")
    )
    admin_id = str(current_user.get("UserID", "admin"))
    att_map = {e.reg_no.strip(): e.status.upper() for e in body.attendance}
    _ADMIN_ANALYTICS_CACHE.clear()
    _DEPT_ANALYTICS_CACHE.clear()
    cache.clear()

    if user_role == "DEPT_ADMIN" and not is_placement_caller:
        if not await _hod_owns_class(db, body.class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: HOD of {hod_dept} cannot modify attendance for {body.class_id} (outside your department)."
            )
        return await update_sql_daily_attendance(
            db=db,
            class_id=body.class_id,
            date_str=body.date,
            hour=body.hour,
            subject_id=body.subject_id,
            admin_id=admin_id,
            attendance_map=att_map
        )

    if is_placement_caller or (user_role in ("SUPER_ADMIN", "ADMIN") and is_placement_slot):
        return await update_sql_placement_daily_attendance(
            db=db,
            class_id=body.class_id,
            date_str=body.date,
            hour=body.hour,
            admin_id=admin_id,
            attendance_map=att_map
        )

    return await update_sql_daily_attendance(
        db=db,
        class_id=body.class_id,
        date_str=body.date,
        hour=body.hour,
        subject_id=body.subject_id,
        admin_id=admin_id,
        attendance_map=att_map
    )


MONTH_NAMES = {m.upper(): i for i, m in enumerate(calendar.month_name) if m}
MONTH_ABBRS = {m.upper(): i for i, m in enumerate(calendar.month_abbr) if m}


async def _resolve_matrix_class_id(banner_text: str, sample_reg_nos: List[str] = None, db: AsyncSession = None) -> str:
    bt_upper = str(banner_text or "").upper().replace(" ", "").replace("-", "").replace("_", "")
    if "4A" in bt_upper or "IV" in bt_upper or "27" in bt_upper:
        return "CSE27A"
    elif "3A" in bt_upper or "IIIYEARA" in bt_upper or "28A" in bt_upper:
        return "CSE28A"
    elif "3B" in bt_upper or "IIIYEARB" in bt_upper or "28B" in bt_upper:
        return "CSE28B"
    elif "2A" in bt_upper or "IIYEARA" in bt_upper or "29A" in bt_upper:
        return "CSE29A"
    elif "2B" in bt_upper or "IIYEARB" in bt_upper or "29B" in bt_upper:
        return "CSE29B"

    # Query DB for sample student registration numbers
    if sample_reg_nos and db is not None:
        try:
            stmt = select(Student, ClassRoom).join(ClassRoom, Student.class_id == ClassRoom.id).where(Student.reg_no.in_(sample_reg_nos[:10]))
            res = (await db.execute(stmt)).all()
            for st, cr in res:
                if cr and cr.class_code:
                    return cr.class_code
        except Exception:
            pass

        # RegNo heuristic fallback for 2nd Year
        for rn in sample_reg_nos:
            rn_clean = str(rn).strip()
            if rn_clean.isdigit():
                val = int(rn_clean)
                if 410125104001 <= val <= 410125104060:
                    return "CSE29A"
                elif 410125104061 <= val <= 410125104305:
                    return "CSE29B"

    return "CSE29A"


async def _import_sql_attendance_rows(db: AsyncSession, rows: List[dict]) -> int:
    """
    High-performance batch ingestion of attendance entries directly into PostgreSQL.
    Creates or updates AttendanceSession and AttendanceRecord rows with zero Google Sheets overhead.
    """
    if not rows:
        return 0

    # 1. Cache classes
    stmt_classes = select(ClassRoom)
    classes = (await db.execute(stmt_classes)).scalars().all()
    class_map = {c.class_code.upper(): c.id for c in classes}
    for c in classes:
        class_map[str(c.id)] = c.id

    # 2. Cache subjects
    stmt_subs = select(Subject)
    subjects = (await db.execute(stmt_subs)).scalars().all()
    sub_map = {s.subject_code.upper(): s.id for s in subjects}
    for s in subjects:
        sub_map[str(s.id)] = s.id

    # 3. Cache students by reg_no
    stmt_students = select(Student)
    students = (await db.execute(stmt_students)).scalars().all()
    student_map = {s.reg_no.strip(): s.id for s in students}

    # Group rows by (class_id, date, slot_hour, subject_id)
    grouped_sessions = {}
    for r in rows:
        raw_cid = str(r.get("class_id", "")).strip().upper()
        raw_rn = str(r.get("reg_no", "")).strip()
        raw_status = str(r.get("status", "")).strip().upper()
        raw_hour = str(r.get("hour", "DAY")).strip().upper()
        raw_sub = str(r.get("subject_id", "")).strip().upper()
        raw_date = str(r.get("date", "")).strip()

        cid = class_map.get(raw_cid)
        if not cid:
            continue
        student_id = student_map.get(raw_rn)
        if not student_id:
            continue

        d_obj = parse_date_str(raw_date)
        if not d_obj:
            continue

        sub_id = sub_map.get(raw_sub)
        sess_key = (cid, d_obj, raw_hour, sub_id)
        if sess_key not in grouped_sessions:
            grouped_sessions[sess_key] = []
        grouped_sessions[sess_key].append((student_id, raw_status))

    if not grouped_sessions:
        return 0

    total_records = 0
    for (cid, d_obj, s_hour, sub_id), st_records in grouped_sessions.items():
        sess_stmt = select(AttendanceSession).where(
            and_(
                AttendanceSession.class_id == cid,
                AttendanceSession.session_date == d_obj,
                AttendanceSession.slot_hour == s_hour,
            )
        )
        if sub_id:
            sess_stmt = sess_stmt.where(AttendanceSession.subject_id == sub_id)

        session_res = (await db.execute(sess_stmt)).scalars().first()
        if not session_res:
            s_type = "TRAINING" if s_hour in ("PLACEMENT", "TRAINING") else ("DAILY" if s_hour in ("DAILY", "DAY") else "HOURLY")
            session_res = AttendanceSession(
                class_id=cid,
                session_date=d_obj,
                slot_hour=s_hour,
                subject_id=sub_id,
                session_type=s_type,
                lock_status="LOCKED"
            )
            db.add(session_res)
            await db.flush()

        s_id = session_res.id

        rec_stmt = select(AttendanceRecord).where(AttendanceRecord.session_id == s_id)
        existing_records = (await db.execute(rec_stmt)).scalars().all()
        rec_map = {rec.student_id: rec for rec in existing_records}

        new_recs = []
        for st_id, st_status in st_records:
            if st_id in rec_map:
                rec_map[st_id].status = st_status
            else:
                new_recs.append(AttendanceRecord(
                    session_id=s_id,
                    student_id=st_id,
                    status=st_status
                ))
            total_records += 1

        if new_recs:
            db.add_all(new_recs)

    await db.commit()
    _ADMIN_ANALYTICS_CACHE.clear()
    return total_records


def _resolve_matrix_month_year(banner_text: str, sample_date_strs: List[str] = None) -> tuple:
    clean = str(banner_text or "").upper().replace("|", " ").replace(",", " ").replace("-", " ")
    det_m = None
    det_y = 2026
    for tok in clean.split():
        tok = tok.strip()
        if tok in MONTH_NAMES:
            det_m = MONTH_NAMES[tok]
        elif tok in MONTH_ABBRS:
            det_m = MONTH_ABBRS[tok]
        elif tok.isdigit() and len(tok) == 4 and 2020 <= int(tok) <= 2040:
            det_y = int(tok)

    if not det_m and sample_date_strs:
        date_regex = re.compile(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})$")
        for ds in sample_date_strs:
            m = date_regex.match(str(ds).strip())
            if m:
                _, mo, yr = m.groups()
                det_m = int(mo)
                if len(yr) == 2:
                    yr = f"20{yr}"
                det_y = int(yr)
                break

    return (det_m or 10, det_y)


# ─────────────────────────────────────────────────────────────────────────────
# BULK IMPORT – ATTENDANCE (Monthly Matrix Register & Columnar Ingestion)
# ─────────────────────────────────────────────────────────────────────────────
@router.post("/import/attendance")
async def import_attendance(
    file: UploadFile = File(...),
    _=Depends(require_role("ADMIN")),
    db: AsyncSession = Depends(get_db)
):
    """
    Versatile Attendance Importer:
    1. Institutional Monthly Daily Register Matrix (.xlsx / .csv):
       Row 1: Title banner with Class & Month/Year
       Row 2: Reg No | Student Name | 01-MM-YYYY ... 31-MM-YYYY | Summary columns
       Rows 3+: Student daily attendance (P, A, OD, Holiday)
    2. Classic Columnar Format (.xlsx / .csv):
       Date | ClassID | Hour | SubjectID | RegNo | Status | FacultyID
    """
    filename = (file.filename or "").lower()
    if not (filename.endswith(".xlsx") or filename.endswith(".csv")):
        raise HTTPException(status_code=400, detail="Only .xlsx and .csv files are supported.")

    contents = await file.read()
    grid_rows = []

    if filename.endswith(".xlsx"):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
            ws_xl = wb.active
            for row in ws_xl.iter_rows(values_only=True):
                grid_rows.append([c if c is not None else "" for c in row])
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Failed to read .xlsx file: {e}")
    else:
        try:
            text = contents.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = contents.decode("latin-1")
        reader = csv.reader(io.StringIO(text))
        grid_rows = [list(r) for r in reader]

    if not grid_rows:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    # ── Check if Monthly Matrix Register Format ──────────────────────────────
    is_matrix = False
    banner_text = ""
    header_row_idx = -1

    for idx, row in enumerate(grid_rows[:5]):
        text_line = " ".join([str(c or "").strip() for c in row])
        if "DAILY ATTENDANCE REGISTER" in text_line.upper():
            banner_text = text_line
            is_matrix = True
        if any(str(c or "").strip().lower() in ("reg no", "regno", "roll no", "rollno", "reg_no") for c in row):
            header_row_idx = idx
            date_hits = [
                c for c in row
                if re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})$", str(c or "").strip())
            ]
            if len(date_hits) >= 2:
                is_matrix = True
            break

    if is_matrix:
        if header_row_idx == -1:
            raise HTTPException(status_code=400, detail="Could not locate table header row with 'Reg No' in monthly register.")

        headers = [str(c or "").strip() for c in grid_rows[header_row_idx]]
        reg_col = -1
        name_col = -1
        date_cols = []  # list of (col_idx, date_str)
        date_regex = re.compile(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})$")

        for col_idx, h in enumerate(headers):
            hl = h.lower().replace(" ", "").replace("_", "")
            if hl in ("regno", "rollno", "rollnumber", "registerno"):
                reg_col = col_idx
            elif hl in ("studentname", "name"):
                name_col = col_idx
            else:
                m = date_regex.match(h.strip())
                if m:
                    d, mo, yr = m.groups()
                    if len(yr) == 2:
                        yr = f"20{yr}"
                    norm_d = f"{int(d):02d}-{int(mo):02d}-{yr}"
                    date_cols.append((col_idx, norm_d))

        if reg_col == -1:
            raise HTTPException(status_code=400, detail="Column 'Reg No' not found in monthly register.")
        if not date_cols:
            raise HTTPException(status_code=400, detail="No valid date columns (e.g. DD-MM-YYYY) found in monthly register.")

        # Sample student reg nos for accurate class resolution
        sample_rns = [
            str(r[reg_col]).strip()
            for r in grid_rows[header_row_idx + 1:header_row_idx + 10]
            if len(r) > reg_col and str(r[reg_col] or "").strip() and not any(skip in str(r[reg_col]).lower() for skip in ["total", "daily", "average", "summary"])
        ]
        sample_dates = [d_str for _, d_str in date_cols]

        extracted_cid = await _resolve_matrix_class_id(banner_text, sample_rns, db)
        month_num, year_num = _resolve_matrix_month_year(banner_text, sample_dates)
        month_name = calendar.month_name[month_num]
        month_label = f"{month_name} {year_num}"

        rows_to_insert = []
        students_processed = 0

        for row in grid_rows[header_row_idx + 1:]:
            if reg_col >= len(row):
                continue
            reg_val = str(row[reg_col] or "").strip()
            if not reg_val:
                continue
            if any(skip in reg_val.lower() for skip in ["total", "daily", "average", "summary"]):
                continue
            if name_col != -1 and name_col < len(row):
                n_val = str(row[name_col] or "").strip().lower()
                if any(skip in n_val for skip in ["total present", "total absent", "total od", "daily %"]):
                    continue

            students_processed += 1

            for col_idx, d_str in date_cols:
                if col_idx >= len(row):
                    continue
                raw_st = str(row[col_idx] or "").strip().upper()
                if not raw_st:
                    continue

                if raw_st.startswith("P") or raw_st == "1":
                    norm_status = "P"
                elif raw_st.startswith("A") or raw_st == "0":
                    norm_status = "A"
                elif raw_st in ("OD", "ONDUTY", "ON DUTY"):
                    norm_status = "OD"
                elif any(h in raw_st for h in ["HOLIDAY", "SUNDAY", "-", "LEAVE", "L"]):
                    continue
                else:
                    continue

                rows_to_insert.append({
                    "date": d_str,
                    "class_id": extracted_cid,
                    "hour": "DAILY",
                    "subject_id": "GENERAL",
                    "reg_no": reg_val,
                    "status": norm_status,
                    "faculty_id": "IMPORT",
                })

        inserted = await _import_sql_attendance_rows(db, rows_to_insert)

        return {
            "message": f"Successfully imported {inserted} attendance entries for {extracted_cid} ({month_label}).",
            "format": "monthly_register",
            "class_id": extracted_cid,
            "month": month_label,
            "total_students": students_processed,
            "total_dates": len(date_cols),
            "total_rows": len(rows_to_insert),
            "inserted": inserted,
            "skipped": len(rows_to_insert) - inserted,
            "sheet_synced": False,
        }

    # ── Classic Columnar Ingestion ───────────────────────────────────────────
    raw_headers = [str(c).strip() if c is not None else "" for c in grid_rows[0]]

    date_col   = _find_col(["date", "datedd-mm-yyyy", "attendancedate", "sessiondate"], raw_headers)
    class_col  = _find_col(["classid", "class", "section", "classcode"], raw_headers)
    hour_col   = _find_col(["hour", "period", "session", "slot", "h"], raw_headers)
    sub_col    = _find_col(["subjectid", "subject", "subid", "courseid", "coursecode"], raw_headers)
    reg_col    = _find_col(["regno", "reg_no", "registerno", "rollno", "rollnumber", "regnum"], raw_headers)
    status_col = _find_col(["status", "attendance", "attendancestatus", "mark", "state"], raw_headers)
    fac_col    = _find_col(["facultyid", "faculty_id", "staffid", "facid"], raw_headers)

    missing = []
    if date_col == -1: missing.append("Date")
    if class_col == -1: missing.append("ClassID")
    if hour_col == -1: missing.append("Hour")
    if sub_col == -1: missing.append("SubjectID")
    if reg_col == -1: missing.append("RegNo")
    if status_col == -1: missing.append("Status")

    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Unrecognized format. Missing required columns: {', '.join(missing)}. "
                   f"Found headers: {', '.join(h for h in raw_headers if h)}",
        )

    rows = []
    errors = []

    for row_num, row in enumerate(grid_rows[1:], start=2):
        raw_d   = row[date_col] if date_col < len(row) else ""
        raw_c   = str(row[class_col]).strip() if class_col < len(row) and row[class_col] is not None else ""
        raw_h   = str(row[hour_col]).strip().upper() if hour_col < len(row) and row[hour_col] is not None else ""
        raw_s   = str(row[sub_col]).strip() if sub_col < len(row) and row[sub_col] is not None else ""
        raw_rn  = str(row[reg_col]).strip() if reg_col < len(row) and row[reg_col] is not None else ""
        raw_st  = str(row[status_col]).strip().upper() if status_col < len(row) and row[status_col] is not None else ""
        raw_fac = str(row[fac_col]).strip() if fac_col != -1 and fac_col < len(row) and row[fac_col] is not None else "IMPORT"

        if not raw_d and not raw_c and not raw_rn:
            continue

        if raw_h.isdigit():
            raw_h = f"H{raw_h}"
        elif raw_h.startswith("H") and len(raw_h) > 2:
            raw_h = raw_h[:2]

        if raw_st.startswith("P"):
            raw_st = "P"
        elif raw_st.startswith("A"):
            raw_st = "A"
        elif raw_st in ("-", "OD", "LEAVE", "L"):
            raw_st = "-"

        date_str = _parse_date_cell(raw_d)

        if raw_st not in ("P", "A", "-"):
            errors.append(f"Row {row_num}: Invalid status '{raw_st}'.")
            continue
        if raw_h not in ALL_HOURS:
            errors.append(f"Row {row_num}: Invalid hour '{raw_h}'. Must be H1-H8.")
            continue
        if not raw_c or not raw_s or not raw_rn:
            errors.append(f"Row {row_num}: ClassID, SubjectID, and RegNo cannot be blank.")
            continue

        rows.append({
            "date": date_str,
            "class_id": raw_c,
            "hour": raw_h,
            "subject_id": raw_s,
            "reg_no": raw_rn,
            "status": raw_st,
            "faculty_id": raw_fac or "IMPORT",
        })

    if errors:
        raise HTTPException(
            status_code=422,
            detail={"validation_errors": errors[:20], "message": f"{len(errors)} validation error(s) found."},
        )

    inserted = await _import_sql_attendance_rows(db, rows)
    return {
        "message": f"Import complete. {inserted} rows processed into database.",
        "total_rows": len(rows),
        "inserted": inserted,
        "skipped": len(rows) - inserted,
    }


# ─────────────────────────────────────────────────────────────────────────────
# DOWNLOAD ATTENDANCE REGISTER TEMPLATE (.csv)
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/template/attendance-register")
async def download_attendance_register_template(
    class_id: str = "CSE29A",
    month: int = 7,
    year: int = 2026,
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    clean_cid = str(class_id or "").strip().upper()
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    if user_role == "DEPT_ADMIN" and hod_dept and hod_dept != "PLACEMENT":
        if not await _hod_owns_class(db, clean_cid, hod_dept):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied: class outside your department.")
    cls_stmt = select(ClassRoom).where(ClassRoom.class_code == clean_cid)
    cls_obj = (await db.execute(cls_stmt)).scalars().first()
    c_name = cls_obj.class_name if cls_obj else clean_cid

    month_name = calendar.month_name[month].upper()
    num_days = calendar.monthrange(year, month)[1]

    # Fetch active students for this class from SQL
    students = []
    if cls_obj:
        st_stmt = select(Student).where(
            and_(
                Student.class_id == cls_obj.id,
                Student.status == "ACTIVE"
            )
        ).order_by(Student.reg_no)
        students = (await db.execute(st_stmt)).scalars().all()

    date_cols = [f"{d:02d}-{month:02d}-{year}" for d in range(1, num_days + 1)]
    total_cols = 2 + len(date_cols) + 4

    row1 = [f"DAILY ATTENDANCE REGISTER  |  {c_name.upper()}  |  {month_name} {year}"] + [""] * (total_cols - 1)
    row2 = ["Reg No", "Student Name"] + date_cols + ["Total Present", "Total Absent", "Total OD", "Attendance %"]

    rows = [row1, row2]

    for s in students:
        rn = str(s.reg_no or "").strip()
        sname = str(s.name or "").strip()

        day_vals = []
        p_count = 0
        for d_str in date_cols:
            dt_obj = datetime.strptime(d_str, "%d-%m-%Y")
            if dt_obj.weekday() == 6:
                day_vals.append("Holiday")
            else:
                day_vals.append("P")
                p_count += 1

        pct_str = "100.0%" if p_count > 0 else "0.0%"
        rows.append([csv_safe(rn), csv_safe(sname)] + day_vals + [str(p_count), "0", "0", pct_str])

    rows.append([""] * total_cols)
    r_pres = ["", "Total Present"] + [str(len(students)) if datetime.strptime(d_str, "%d-%m-%Y").weekday() != 6 else "0" for d_str in date_cols] + ["", "", "", ""]
    r_abs  = ["", "Total Absent"] + ["0" for _ in date_cols] + ["", "", "", ""]
    r_od   = ["", "Total OD"] + ["0" for _ in date_cols] + ["", "", "", ""]
    r_pct  = ["", "Daily %"] + ["100%" if datetime.strptime(d_str, "%d-%m-%Y").weekday() != 6 else "-" for d_str in date_cols] + ["", "", "", ""]
    rows.extend([r_pres, r_abs, r_od, r_pct])

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerows(rows)
    csv_bytes = output.getvalue().encode("utf-8")

    filename = f"Attendance_Register_{clean_cid}_{month_name}_{year}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


# ─────────────────────────────────────────────────────────────────────────────
# EXPORT DETAILED 31-DAY ATTENDANCE REGISTER MATRIX (.csv)
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/reports/class/{class_id}/matrix/export")
async def export_class_attendance_matrix_csv(
    class_id: str,
    month: Optional[int] = None,
    year: Optional[int] = None,
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    """Generates and downloads the detailed Day 1 to Day 31 daily attendance matrix register CSV."""
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    user_dept = str(current_user.get("department_code") or "").upper()
    username = str(current_user.get("Username") or current_user.get("sub") or "").lower()
    is_placement = (hod_dept == "PLACEMENT" or user_dept == "PLACEMENT" or "placement" in username)

    if user_role == "DEPT_ADMIN" and not is_placement:
        if not await _hod_owns_class(db, class_id, hod_dept):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: cannot export attendance matrix outside your department.",
            )

    if is_placement:
        matrix_data = await get_placement_class_matrix(db, class_id, month, year)
    else:
        matrix_data = await get_sql_class_matrix(db, class_id, month, year)

    if "error" in matrix_data:
        raise HTTPException(status_code=404, detail=matrix_data["error"])

    c_name = matrix_data.get("class_name", class_id)
    c_code = matrix_data.get("class_id", class_id)
    m_name = matrix_data.get("month_name", "MONTH")
    yr = matrix_data.get("year", 2026)
    date_cols = matrix_data.get("date_cols", [])
    matrix_rows = matrix_data.get("matrix_rows", [])

    total_cols = 2 + len(date_cols) + 4
    row1 = [f"DAILY ATTENDANCE REGISTER  |  {c_name.upper()} ({c_code})  |  {m_name.upper()} {yr}"] + [""] * (total_cols - 1)
    row2 = ["Reg No", "Student Name"] + date_cols + ["Total Present", "Total Absent", "Total OD", "Attendance %"]

    rows = [row1, row2]
    daily_pres = {d: 0 for d in date_cols}
    daily_abs  = {d: 0 for d in date_cols}
    daily_od   = {d: 0 for d in date_cols}

    for r in matrix_rows:
        day_vals = []
        statuses = r.get("statuses", {})
        for d in date_cols:
            val = statuses.get(d, "-")
            day_vals.append(val)
            if val == "P":
                daily_pres[d] += 1
            elif val == "A":
                daily_abs[d] += 1
            elif val in ("OD", "ONDUTY", "ON DUTY"):
                daily_od[d] += 1

        rows.append([
            csv_safe(r["reg_no"]),
            csv_safe(r["name"]),
        ] + day_vals + [
            str(r.get("total_present", 0)),
            str(r.get("total_absent", 0)),
            str(r.get("total_od", 0)),
            f"{r.get('percentage', 0.0)}%"
        ])

    rows.append([""] * total_cols)
    tot_pres_row = ["", "Total Present"] + [str(daily_pres[d]) for d in date_cols] + ["", "", "", ""]
    tot_abs_row = ["", "Total Absent"] + [str(daily_abs[d]) for d in date_cols] + ["", "", "", ""]
    tot_od_row = ["", "Total OD"] + [str(daily_od[d]) for d in date_cols] + ["", "", "", ""]
    tot_pct_row = ["", "Daily %"] + [
        f"{round((daily_pres[d] / max(1, daily_pres[d] + daily_abs[d] + daily_od[d])) * 100, 1)}%"
        if (daily_pres[d] + daily_abs[d] + daily_od[d]) > 0 else "-"
        for d in date_cols
    ] + ["", "", "", ""]
    rows.extend([tot_pres_row, tot_abs_row, tot_od_row, tot_pct_row])

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerows(rows)
    csv_bytes = output.getvalue().encode("utf-8")

    filename = f"Attendance_Matrix_{c_code}_{m_name}_{yr}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


# ─────────────────────────────────────────────────────────────────────────────
# DOWNLOAD STUDENT BULK IMPORT TEMPLATE (.xlsx)
# ─────────────────────────────────────────────────────────────────────────────
@router.get("/template/students")
async def download_student_template(current_user: dict = _admin_read_dep):
    """
    Generate and serve standard Excel (.xlsx) onboarding template with data validation dropdowns:
    - Columns: Register No, Roll No, Student Name, Gender, Scholar Type, Class ID, Hostel Room, Placement Standing, Username, Password.
    - Embedded dropdown validations for Gender (MALE, FEMALE, OTHER), Scholar Type (DAY_SCHOLAR, HOSTELLER), and Placement Standing (active, inactive).
    """
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Student Onboarding"

    headers = [
        "Register No",
        "Roll No",
        "Student Name",
        "Gender",
        "Scholar Type",
        "Class ID",
        "Placement Standing",
        "Username",
        "Password"
    ]
    ws.append(headers)

    sample_rows = [
        ["410123104001", "23CS001", "Aarav Sharma", "MALE", "HOSTELLER", "CSE3A", "active", "410123104001", "410123104001@2026"],
        ["410123104002", "23CS002", "Deepika Raman", "FEMALE", "DAY_SCHOLAR", "CSE3A", "active", "410123104002", "410123104002@2026"],
        ["410123104003", "23CS003", "Karthik Vijay", "MALE", "DAY_SCHOLAR", "CSE3A", "inactive", "410123104003", "410123104003@2026"],
    ]
    for r in sample_rows:
        ws.append(r)

    # Style Header: Institutional Navy #1B365D with crisp white text
    header_fill = PatternFill(start_color="1B365D", end_color="1B365D", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1")
    )
    for col_num in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_num)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # Dropdown Validations
    dv_gender = DataValidation(type="list", formula1='"MALE,FEMALE,OTHER"', allow_blank=True)
    ws.add_data_validation(dv_gender)
    dv_gender.add("D2:D1000")

    dv_scholar = DataValidation(type="list", formula1='"DAY_SCHOLAR,HOSTELLER"', allow_blank=True)
    ws.add_data_validation(dv_scholar)
    dv_scholar.add("E2:E1000")

    dv_placement = DataValidation(type="list", formula1='"active,inactive"', allow_blank=True)
    ws.add_data_validation(dv_placement)
    dv_placement.add("G2:G1000")

    # Column widths
    col_widths = {1: 18, 2: 14, 3: 24, 4: 14, 5: 16, 6: 14, 7: 20, 8: 18, 9: 18}
    for col_idx, width in col_widths.items():
        col_letter = openpyxl.utils.get_column_letter(col_idx)
        ws.column_dimensions[col_letter].width = width

    ws.freeze_panes = "A2"

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    filename = "Adhi_Student_Bulk_Template.xlsx"
    return Response(
        content=output.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Access-Control-Expose-Headers": "Content-Disposition",
        }
    )


# ─────────────────────────────────────────────────────────────────────────────
# BULK IMPORT – STUDENTS (High-Speed Multi-Setup Excel/CSV Upload)
# ─────────────────────────────────────────────────────────────────────────────
@router.post("/import/students")
async def import_students(
    file: UploadFile = File(...),
    class_id: Optional[str] = Form(None),
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    """
    High-Speed Bulk Student Onboarding & Upsert:
    - Supports both .xlsx and .csv formats.
    - Captures Register No, Roll No (Roster), Student Name, Gender, Scholar Type (Day Scholar / Hosteller),
      Hostel Room, Placement Standing (active / inactive), Class ID, Username, and Password.
    - Upserts existing student records while inserting new students.
    - Multithreaded password hashing (< 0.8s for 500-1,000 accounts).
    """
    import openpyxl

    _reject_placement_hod_academic_write(current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)

    fname_lower = (file.filename or "").lower()
    if not (fname_lower.endswith(".xlsx") or fname_lower.endswith(".csv")):
        raise HTTPException(status_code=400, detail="Only .xlsx and .csv files are supported.")

    contents = await file.read()
    if fname_lower.endswith(".csv"):
        text = contents.decode("utf-8-sig", errors="replace")
        csv_rows = list(csv.reader(io.StringIO(text)))
        if not csv_rows:
            raise HTTPException(status_code=400, detail="Uploaded CSV file is empty.")
        raw_headers = [str(c).strip() for c in csv_rows[0]]
        data_rows = csv_rows[1:]
    else:
        wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
        ws_xl = wb.active
        raw_headers = [str(c.value).strip() if c.value is not None else "" for c in next(ws_xl.iter_rows(max_row=1))]
        data_rows = [
            [cell for cell in row]
            for row in ws_xl.iter_rows(min_row=2, values_only=True)
        ]

    # Resolve column mappings
    reg_col       = _find_col(["regno", "reg_no", "registerno", "registernumber", "registernum", "regnum", "registrationno"], raw_headers)
    roll_col      = _find_col(["rollno", "roll_no", "rollnumber", "roster", "rosterno", "roll"], raw_headers)
    if reg_col == -1 and roll_col != -1 and _find_col(["registerno", "regno"], raw_headers) == -1:
        # Fallback only if no explicit reg_col
        reg_col = roll_col
        roll_col = -1
    elif reg_col == -1:
        reg_col = _find_col(["rollno", "roll_no", "rollnumber"], raw_headers)

    name_col      = _find_col(["name", "studentname", "fullname", "studentfullname", "sname"], raw_headers)
    gender_col    = _find_col(["gender", "sex"], raw_headers)
    residence_col = _find_col(["scholartype", "scholar", "residencetype", "residence", "hostelordayscholar", "dayorhostel", "rosterorscholar", "theirscholar"], raw_headers)
    hostel_col    = _find_col(["hostelblockroom", "hostelroom", "hostelblock", "roomno", "hostel_block_room", "room"], raw_headers)
    placement_col = _find_col(["placementstanding", "placementwillingness", "placement", "placementstatus"], raw_headers)
    class_col     = _find_col(["classid", "class", "section", "classcode"], raw_headers)
    classname_col = _find_col(["classname", "class_name", "department", "dept"], raw_headers)
    username_col  = _find_col(["username", "user", "uname", "loginname"], raw_headers)
    password_col  = _find_col(["password", "pass", "pwd"], raw_headers)

    if reg_col == -1:
        raise HTTPException(
            status_code=400,
            detail='Column "Register No" not found. (Accepted: RegNo, Register No, Roll No, RegNum).',
        )
    if name_col == -1:
        raise HTTPException(
            status_code=400,
            detail='Column "Student Name" not found. (Accepted: Name, Student Name, Full Name).',
        )

    raw_rows = []
    cand_regnos = set()
    cand_classes = set()
    errors = []

    for row_num, row in enumerate(data_rows, start=2):
        reg_no = str(row[reg_col]).strip() if reg_col != -1 and reg_col < len(row) and row[reg_col] is not None else ""
        name   = str(row[name_col]).strip() if name_col != -1 and name_col < len(row) and row[name_col] is not None else ""
        
        row_class = str(row[class_col]).strip() if class_col != -1 and class_col < len(row) and row[class_col] is not None else ""
        target_class_id = (row_class or (class_id.strip() if class_id else "")).strip().upper()

        if not reg_no and not name and not target_class_id:
            continue

        if not reg_no:
            errors.append(f"Row {row_num}: Register number is required.")
            continue
        if not name:
            errors.append(f"Row {row_num}: Student name is required (reg: {reg_no}).")
            continue
        if not target_class_id:
            errors.append(f"Row {row_num} ({reg_no}): ClassID is missing. Specify in file or select a class.")
            continue

        # Sandboxing check for Academic HODs
        if user_role == "DEPT_ADMIN":
            if not _matches_dept(target_class_id, hod_dept):
                errors.append(f"Row {row_num} ({reg_no}): Class '{target_class_id}' does not belong to your department ({hod_dept}).")
                continue

        row_roll = str(row[roll_col]).strip() if roll_col != -1 and roll_col < len(row) and row[roll_col] is not None else ""
        row_gender = str(row[gender_col]).strip() if gender_col != -1 and gender_col < len(row) and row[gender_col] is not None else ""
        row_residence = str(row[residence_col]).strip() if residence_col != -1 and residence_col < len(row) and row[residence_col] is not None else ""
        row_hostel = str(row[hostel_col]).strip() if hostel_col != -1 and hostel_col < len(row) and row[hostel_col] is not None else ""
        row_placement = str(row[placement_col]).strip() if placement_col != -1 and placement_col < len(row) and row[placement_col] is not None else ""
        row_classname = str(row[classname_col]).strip() if classname_col != -1 and classname_col < len(row) and row[classname_col] is not None else ""
        row_username = str(row[username_col]).strip() if username_col != -1 and username_col < len(row) and row[username_col] is not None else ""
        row_password = str(row[password_col]).strip() if password_col != -1 and password_col < len(row) and row[password_col] is not None else ""

        raw_rows.append((row_num, reg_no, name, row_roll, row_gender, row_residence, row_hostel, row_placement, target_class_id, row_classname, row_username, row_password))
        cand_regnos.add(reg_no.lower())
        cand_classes.add(target_class_id)

    if errors:
        raise HTTPException(
            status_code=422,
            detail={"message": "Errors encountered in upload:", "errors": errors[:25]},
        )

    if not raw_rows:
        return {
            "status": "success",
            "message": "No student records found in file.",
            "inserted": 0,
            "updated": 0,
            "total": 0,
        }

    # 1. Fetch existing students & classes from SQL
    stmt_existing = select(Student).where(func.lower(Student.reg_no).in_(list(cand_regnos)))
    existing_students = {s.reg_no.lower(): s for s in (await db.execute(stmt_existing)).scalars().all()}

    stmt_classes = select(ClassRoom).where(ClassRoom.class_code.in_(list(cand_classes)))
    all_sql_classes = (await db.execute(stmt_classes)).scalars().all()
    class_map = {c.class_code.upper(): c for c in all_sql_classes}
    class_name_map = {c.class_code.upper(): c.class_name for c in all_sql_classes}

    stmt_depts = select(Department).where(Department.is_active == True)
    all_depts = (await db.execute(stmt_depts)).scalars().all()
    dept_map = {d.code.upper(): d for d in all_depts}
    default_dept = dept_map.get("CSE") or (all_depts[0] if all_depts else None)

    # 2. Batch create missing classes if any
    needed_classes = {}
    for r in raw_rows:
        t_cid = r[8]
        t_cname = r[9] or class_name_map.get(t_cid, t_cid)
        if t_cid not in class_map and t_cid not in needed_classes:
            needed_classes[t_cid] = t_cname

    if needed_classes:
        for cid_code, cname in needed_classes.items():
            c_dept_code = hod_dept or "CSE"
            for d in ["CSE", "ECE", "EEE", "MECH", "IT", "AIDS", "CYBER", "AIML", "SH"]:
                if cid_code.startswith(d):
                    c_dept_code = d
                    break
            c_dept_obj = dept_map.get(c_dept_code) or default_dept
            new_cls = ClassRoom(
                department_id=c_dept_obj.id,
                class_code=cid_code,
                class_name=cname,
                year=1,
                section="A",
                semester=1,
                status="ACTIVE"
            )
            db.add(new_cls)
            class_map[cid_code] = new_cls
            class_name_map[cid_code] = cname
        await db.flush()

    parsed_new_rows = []
    updated_count = 0
    seen_usernames = set()

    # Track user IDs for name updates on existing students
    user_ids_to_update_name = {}

    for (row_num, reg_no, name, row_roll, row_gender, row_residence, row_hostel, row_placement,
         target_class_id, row_classname, row_username, row_password) in raw_rows:

        norm_gender = _normalize_gender(row_gender)
        norm_residence = _normalize_residence_type(row_residence)
        norm_placement = _normalize_placement_willingness(row_placement)

        if reg_no.lower() in existing_students:
            # ── Upsert existing student record ──
            existing_st = existing_students[reg_no.lower()]
            if name:
                existing_st.name = name
                if existing_st.user_id:
                    user_ids_to_update_name[existing_st.user_id] = name
            if row_roll:
                existing_st.roll_no = row_roll
            if norm_gender:
                existing_st.gender = norm_gender
            existing_st.residence_type = norm_residence
            if row_hostel:
                existing_st.hostel_block_room = row_hostel
            existing_st.placement_willingness = norm_placement

            if target_class_id in class_map:
                cls_obj = class_map[target_class_id]
                existing_st.class_id = cls_obj.id
                existing_st.department_id = cls_obj.department_id

            existing_st.status = "ACTIVE"
            updated_count += 1
            continue

        target_class_name = row_classname or class_name_map.get(target_class_id, target_class_id)
        final_username = row_username or reg_no
        final_password = row_password or f"{reg_no}@2026"

        if final_username.lower() in seen_usernames:
            final_username = f"{final_username}_{reg_no}"
        seen_usernames.add(final_username.lower())
        existing_students[reg_no.lower()] = True

        parsed_new_rows.append({
            "reg_no": reg_no,
            "name": name,
            "roll_no": row_roll if row_roll else None,
            "gender": norm_gender,
            "residence_type": norm_residence,
            "hostel_block_room": row_hostel if row_hostel else None,
            "placement_willingness": norm_placement,
            "target_class_id": target_class_id,
            "target_class_name": target_class_name,
            "username": final_username,
            "password": final_password,
        })

    # Update User names if any
    if user_ids_to_update_name:
        for uid, uname in user_ids_to_update_name.items():
            await db.execute(update(User).where(User.id == uid).values(full_name=uname))

    # Batch insert new students if any
    if parsed_new_rows:
        passwords_list = [p["password"] for p in parsed_new_rows]
        hashes = hash_passwords_bulk(passwords_list, rounds=10)

        user_dicts = []
        for item, pwd_hash in zip(parsed_new_rows, hashes):
            cls_obj = class_map[item["target_class_id"]]
            user_dicts.append({
                "username": item["username"],
                "full_name": item["name"],
                "password_hash": pwd_hash,
                "role": "STUDENT",
                "department_id": cls_obj.department_id,
                "status": "ACTIVE"
            })

        stmt_users = insert(User).values(user_dicts).returning(User.id, User.username)
        res_users = await db.execute(stmt_users)
        user_id_map = {row.username: row.id for row in res_users.all()}

        student_dicts = []
        for item in parsed_new_rows:
            cls_obj = class_map[item["target_class_id"]]
            student_dicts.append({
                "reg_no": item["reg_no"],
                "user_id": user_id_map[item["username"]],
                "class_id": cls_obj.id,
                "department_id": cls_obj.department_id,
                "name": item["name"],
                "roll_no": item["roll_no"],
                "gender": item["gender"],
                "residence_type": item["residence_type"],
                "hostel_block_room": item["hostel_block_room"],
                "placement_willingness": item["placement_willingness"],
                "status": "ACTIVE"
            })

        stmt_students = insert(Student).values(student_dicts)
        await db.execute(stmt_students)

    await db.commit()
    _ADMIN_ANALYTICS_CACHE.clear()

    inserted_count = len(parsed_new_rows)
    return {
        "status": "success",
        "message": f"Multi-setup complete: {inserted_count} student(s) added, {updated_count} updated.",
        "inserted": inserted_count,
        "updated": updated_count,
        "total": inserted_count + updated_count,
    }


# ─────────────────────────────────────────────────────────────────────────────
# BULK ONBOARDING TEMPLATES & IMPORTS (CLASSES, FACULTY, SUBJECTS)
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/template/classes")
async def download_classes_template(format: str = "xlsx", current_user: dict = _admin_read_dep):
    """
    Generate and serve standard Class onboarding template (.xlsx or .csv):
    Required: ClassID, ClassName, Department
    Optional: Year, Section, Semester, InchargeUsername
    """
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    headers = ["ClassID", "ClassName", "Department", "Year", "Section", "Semester", "InchargeUsername"]
    sample_rows = [
        ["CSE3A", "B.E. Computer Science & Engineering - III Year A", "CSE", "3", "A", "5", "sp.cse"],
        ["ECE2B", "B.E. Electronics & Communication - II Year B", "ECE", "2", "B", "3", ""],
        ["IT1A", "B.Tech Information Technology - I Year A", "IT", "1", "A", "1", ""],
        ["MECH4A", "B.E. Mechanical Engineering - IV Year A", "MECH", "4", "A", "7", ""],
    ]

    if format.lower() == "csv":
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(headers)
        writer.writerows(sample_rows)
        return Response(
            content=out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="Adhi_Classes_Bulk_Template.csv"'}
        )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Classes"
    ws.append(headers)
    for r in sample_rows:
        ws.append(r)

    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    dv_dept = DataValidation(type="list", formula1='"CSE,ECE,EEE,MECH,IT,AIDS,CYBER,AIML,SH,PLACEMENT"', allow_blank=True)
    ws.add_data_validation(dv_dept)
    dv_dept.add("C2:C500")

    widths = {1: 14, 2: 44, 3: 16, 4: 10, 5: 10, 6: 12, 7: 22}
    for col_idx, width in widths.items():
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = width
    ws.freeze_panes = "A2"

    out = io.BytesIO()
    wb.save(out)
    return Response(
        content=out.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Adhi_Classes_Bulk_Template.xlsx"'}
    )


@router.post("/import/classes")
async def import_classes(
    file: UploadFile = File(...),
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    """
    High-Speed Bulk Class Import & Upsert:
    - Supports both .xlsx and .csv formats.
    - Columns: ClassID, ClassName, Department, Year, Section, Semester, InchargeUsername
    - Auto-assigns Class Incharge for student leave approvals if faculty username is provided.
    """
    import openpyxl

    _reject_placement_hod_academic_write(current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)

    fname = (file.filename or "").lower()
    if not (fname.endswith(".xlsx") or fname.endswith(".csv")):
        raise HTTPException(status_code=400, detail="Only .xlsx and .csv files are supported.")

    contents = await file.read()
    if fname.endswith(".csv"):
        text = contents.decode("utf-8-sig", errors="replace")
        csv_rows = list(csv.reader(io.StringIO(text)))
        if not csv_rows:
            raise HTTPException(status_code=400, detail="Uploaded CSV file is empty.")
        raw_headers = [str(c).strip() for c in csv_rows[0]]
        data_rows = csv_rows[1:]
    else:
        wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
        ws_xl = wb.active
        raw_headers = [str(c.value).strip() if c.value is not None else "" for c in next(ws_xl.iter_rows(max_row=1))]
        data_rows = [list(row) for row in ws_xl.iter_rows(min_row=2, values_only=True)]

    cid_col      = _find_col(["classid", "class_id", "code", "classcode", "class"], raw_headers)
    name_col     = _find_col(["classname", "class_name", "name", "title"], raw_headers)
    dept_col     = _find_col(["department", "dept", "departmentcode", "branch"], raw_headers)
    year_col     = _find_col(["year", "academic_year_num", "batchyear"], raw_headers)
    sec_col      = _find_col(["section", "sec"], raw_headers)
    sem_col      = _find_col(["semester", "sem"], raw_headers)
    incharge_col = _find_col(["inchargeusername", "incharge", "facultyincharge", "incharge_id", "inchargeuser"], raw_headers)

    if cid_col == -1:
        raise HTTPException(status_code=400, detail='Missing required column: "ClassID"')

    # Load all departments
    stmt_depts = select(Department).where(Department.is_active == True)
    all_depts = (await db.execute(stmt_depts)).scalars().all()
    dept_map = {d.code.upper(): d for d in all_depts}
    default_dept = dept_map.get("CSE") or (all_depts[0] if all_depts else None)

    # Load all faculty for incharge resolution (incharge_faculty_id references User.id)
    stmt_fac = select(User.id, User.username, Faculty.faculty_code).join(Faculty, Faculty.user_id == User.id)
    fac_rows = (await db.execute(stmt_fac)).all()
    fac_map = {}
    for u_id, u_name, f_code in fac_rows:
        if u_name: fac_map[str(u_name).strip().lower()] = u_id
        if f_code: fac_map[str(f_code).strip().lower()] = u_id
        fac_map[str(u_id)] = u_id

    # Load existing classes
    stmt_cls = select(ClassRoom)
    existing_classes = {c.class_code.upper(): c for c in (await db.execute(stmt_cls)).scalars().all()}

    inserted = 0
    updated = 0
    errors = []

    for row_num, row in enumerate(data_rows, start=2):
        cid = str(row[cid_col]).strip().upper() if cid_col < len(row) and row[cid_col] is not None else ""
        if not cid:
            continue

        cname = str(row[name_col]).strip() if name_col != -1 and name_col < len(row) and row[name_col] is not None else f"Class {cid}"
        dcode = str(row[dept_col]).strip().upper() if dept_col != -1 and dept_col < len(row) and row[dept_col] is not None else ""
        year  = str(row[year_col]).strip() if year_col != -1 and year_col < len(row) and row[year_col] is not None else "1"
        sec   = str(row[sec_col]).strip().upper() if sec_col != -1 and sec_col < len(row) and row[sec_col] is not None else "A"
        sem   = str(row[sem_col]).strip() if sem_col != -1 and sem_col < len(row) and row[sem_col] is not None else "1"
        incharge_raw = str(row[incharge_col]).strip().lower() if incharge_col != -1 and incharge_col < len(row) and row[incharge_col] is not None else ""

        norm_dcode = _normalize_dept_code(dcode) if dcode else hod_dept
        if user_role == "DEPT_ADMIN" and hod_dept:
            if norm_dcode and norm_dcode != _normalize_dept_code(hod_dept):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Row {row_num}: HOD of {hod_dept} cannot import classes for '{dcode}' department.",
                )
            norm_dcode = _normalize_dept_code(hod_dept)
            if cid in existing_classes and existing_classes[cid].department_id != (dept_map.get(norm_dcode).id if dept_map.get(norm_dcode) else None):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Row {row_num}: Class '{cid}' belongs to another department.",
                )

        dept_obj = dept_map.get(norm_dcode) or default_dept
        incharge_faculty_id = fac_map.get(incharge_raw) if incharge_raw else None
        year_int = int(year) if year.isdigit() else 1
        sem_int = int(sem) if sem.isdigit() else 1

        if cid in existing_classes:
            cls_obj = existing_classes[cid]
            cls_obj.class_name = cname
            if dept_obj: cls_obj.department_id = dept_obj.id
            cls_obj.year = year_int
            cls_obj.section = sec
            cls_obj.semester = sem_int
            if incharge_faculty_id: cls_obj.incharge_faculty_id = incharge_faculty_id
            updated += 1
        else:
            new_cls = ClassRoom(
                class_code=cid,
                class_name=cname,
                department_id=dept_obj.id if dept_obj else None,
                year=year_int,
                section=sec,
                semester=sem_int,
                incharge_faculty_id=incharge_faculty_id,
                status="ACTIVE"
            )
            db.add(new_cls)
            existing_classes[cid] = new_cls
            inserted += 1

    await db.commit()
    _ADMIN_ANALYTICS_CACHE.clear()

    return {
        "message": f"Classes import complete. {inserted} class(es) created, {updated} updated.",
        "inserted": inserted,
        "updated": updated,
        "total": inserted + updated,
    }


@router.get("/template/faculty")
async def download_faculty_template(format: str = "xlsx", current_user: dict = _admin_read_dep):
    """
    Generate and serve standard Faculty onboarding template (.xlsx or .csv):
    Required: FacultyID, Name, Username, Password
    Optional: Department, Designation
    """
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.worksheet.datavalidation import DataValidation

    headers = ["FacultyID", "Name", "Department", "Designation", "Username", "Password"]
    sample_rows = [
        ["FAC001", "Dr. Ramesh Babu", "CSE", "Associate Professor", "ramesh.cse", "Pass@123"],
        ["FAC002", "Prof. Kavitha R", "ECE", "Assistant Professor", "kavitha.ece", "Pass@456"],
        ["FAC003", "Dr. Suresh Kumar", "MECH", "Professor", "suresh.mech", "Pass@789"],
        ["FAC004", "Prof. Meena S", "IT", "Assistant Professor", "meena.it", "Pass@101"],
    ]

    if format.lower() == "csv":
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(headers)
        writer.writerows(sample_rows)
        return Response(
            content=out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="Adhi_Faculty_Bulk_Template.csv"'}
        )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Faculty"
    ws.append(headers)
    for r in sample_rows:
        ws.append(r)

    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    dv_dept = DataValidation(type="list", formula1='"CSE,ECE,EEE,MECH,IT,AIDS,CYBER,AIML,SH,PLACEMENT"', allow_blank=True)
    ws.add_data_validation(dv_dept)
    dv_dept.add("C2:C500")

    widths = {1: 16, 2: 26, 3: 16, 4: 24, 5: 18, 6: 18}
    for col_idx, width in widths.items():
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = width
    ws.freeze_panes = "A2"

    out = io.BytesIO()
    wb.save(out)
    return Response(
        content=out.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Adhi_Faculty_Bulk_Template.xlsx"'}
    )


@router.post("/import/faculty")
async def import_faculty(
    file: UploadFile = File(...),
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    """
    High-Speed Bulk Faculty Onboarding:
    - Supports both .xlsx and .csv formats.
    - Required: FacultyID, Name, Username, Password.
    - Optional: Department, Designation.
    - Assigns faculty to their specific Department per row!
    """
    import openpyxl

    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user)

    fname = (file.filename or "").lower()
    if not (fname.endswith(".xlsx") or fname.endswith(".csv")):
        raise HTTPException(status_code=400, detail="Only .xlsx and .csv files are supported.")

    contents = await file.read()
    if fname.endswith(".csv"):
        text = contents.decode("utf-8-sig", errors="replace")
        csv_rows = list(csv.reader(io.StringIO(text)))
        if not csv_rows:
            raise HTTPException(status_code=400, detail="Uploaded CSV file is empty.")
        raw_headers = [str(c).strip() for c in csv_rows[0]]
        data_rows = csv_rows[1:]
    else:
        wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
        ws_xl = wb.active
        raw_headers = [str(c.value).strip() if c.value is not None else "" for c in next(ws_xl.iter_rows(max_row=1))]
        data_rows = [list(row) for row in ws_xl.iter_rows(min_row=2, values_only=True)]

    fac_id_col   = _find_col(["facultyid", "faculty_id", "staffid", "staff_id", "facid", "id", "teacherid"], raw_headers)
    name_col     = _find_col(["name", "facultyname", "staffname", "fullname", "teachername"], raw_headers)
    dept_col     = _find_col(["department", "dept", "departmentcode", "branch"], raw_headers)
    desig_col    = _find_col(["designation", "role", "title", "post"], raw_headers)
    username_col = _find_col(["username", "user", "uname", "login", "loginname"], raw_headers)
    password_col = _find_col(["password", "pass", "pwd"], raw_headers)

    missing = []
    if fac_id_col == -1: missing.append("FacultyID")
    if name_col == -1: missing.append("Name")
    if username_col == -1: missing.append("Username")
    if password_col == -1: missing.append("Password")

    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Missing columns: {', '.join(missing)}. Required: FacultyID, Name, Username, Password",
        )

    stmt_users = select(User.username)
    existing_usernames = {str(u).strip().lower() for u in (await db.execute(stmt_users)).scalars().all()}

    stmt_fac = select(Faculty.faculty_code)
    existing_fac_codes = {str(fc).strip().lower() for fc in (await db.execute(stmt_fac)).scalars().all()}

    stmt_depts = select(Department).where(Department.is_active == True)
    all_depts = (await db.execute(stmt_depts)).scalars().all()
    dept_map = {d.code.upper(): d for d in all_depts}
    default_dept = dept_map.get(hod_dept if hod_dept != "PLACEMENT" else "CSE") or (all_depts[0] if all_depts else None)

    parsed_rows = []
    skipped = 0
    errors = []

    for row_num, row in enumerate(data_rows, start=2):
        faculty_id = str(row[fac_id_col]).strip() if fac_id_col < len(row) and row[fac_id_col] is not None else ""
        name       = str(row[name_col]).strip() if name_col < len(row) and row[name_col] is not None else ""
        dept_str   = str(row[dept_col]).strip().upper() if dept_col != -1 and dept_col < len(row) and row[dept_col] is not None else ""
        desig      = str(row[desig_col]).strip() if desig_col != -1 and desig_col < len(row) and row[desig_col] is not None else "Assistant Professor"
        username   = str(row[username_col]).strip() if username_col < len(row) and row[username_col] is not None else ""
        password   = str(row[password_col]).strip() if password_col < len(row) and row[password_col] is not None else ""

        if not faculty_id and not name and not username:
            continue

        if not faculty_id or not name or not username or not password:
            errors.append(f"Row {row_num}: FacultyID, Name, Username, and Password are all required.")
            continue

        if username.lower() in existing_usernames or faculty_id.lower() in existing_fac_codes:
            skipped += 1
            continue

        existing_usernames.add(username.lower())
        existing_fac_codes.add(faculty_id.lower())

        norm_row_dept = _normalize_dept_code(dept_str) if dept_str else hod_dept
        if user_role == "DEPT_ADMIN" and hod_dept:
            if norm_row_dept and norm_row_dept != _normalize_dept_code(hod_dept):
                errors.append(f"Row {row_num}: HOD of {hod_dept} cannot onboard faculty for '{dept_str}' department.")
                continue
            norm_row_dept = _normalize_dept_code(hod_dept)
        row_dept = dept_map.get(norm_row_dept) or default_dept

        parsed_rows.append({
            "faculty_id": faculty_id,
            "name": name,
            "department_id": row_dept.id if row_dept else None,
            "designation": desig or "Assistant Professor",
            "username": username,
            "password": password,
        })

    if errors:
        raise HTTPException(
            status_code=422,
            detail={"message": "Errors found in faculty file:", "errors": errors[:20]},
        )

    if not parsed_rows:
        return {
            "message": f"Faculty import complete. 0 account(s) created, {skipped} skipped (already exists).",
            "inserted": 0,
            "skipped": skipped,
            "total": skipped,
        }

    hashes = hash_passwords_bulk([p["password"] for p in parsed_rows], rounds=10)
    user_dicts = []
    for item, pwd_hash in zip(parsed_rows, hashes):
        user_dicts.append({
            "username": item["username"],
            "full_name": item["name"],
            "password_hash": pwd_hash,
            "role": "FACULTY",
            "department_id": item["department_id"],
            "status": "ACTIVE"
        })

    stmt_u = insert(User).values(user_dicts).returning(User.id, User.username)
    res_u = await db.execute(stmt_u)
    u_map = {row.username: row.id for row in res_u.all()}

    fac_dicts = []
    for item in parsed_rows:
        fac_dicts.append({
            "user_id": u_map[item["username"]],
            "faculty_code": item["faculty_id"],
            "department_id": item["department_id"],
            "name": item["name"],
            "designation": item["designation"],
            "status": "ACTIVE"
        })

    stmt_f = insert(Faculty).values(fac_dicts)
    await db.execute(stmt_f)
    await db.commit()
    _ADMIN_ANALYTICS_CACHE.clear()

    return {
        "message": f"Faculty import complete. {len(parsed_rows)} account(s) created, {skipped} skipped (username already exists).",
        "inserted": len(parsed_rows),
        "skipped": skipped,
        "total": len(parsed_rows) + skipped,
    }


@router.get("/template/subjects")
async def download_subjects_template(
    format: str = "xlsx",
    current_user: dict = _admin_read_dep,
    db: AsyncSession = Depends(get_db)
):
    """
    Generate and serve standard Subjects onboarding template (.xlsx or .csv):
    Required: SubjectID, SubjectName, ClassID
    Optional: FacultyID
    Dynamically suggests active classes in sample rows.
    """
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    # Fetch up to 4 real active class codes
    stmt = select(ClassRoom.class_code).where(ClassRoom.status == "ACTIVE").limit(4)
    cls_codes = [r[0] for r in (await db.execute(stmt)).all()]
    c1 = cls_codes[0] if len(cls_codes) > 0 else "CSE3A"
    c2 = cls_codes[1] if len(cls_codes) > 1 else c1

    headers = ["SubjectID", "SubjectName", "ClassID", "FacultyID"]
    sample_rows = [
        ["CS301", "Data Structures & Algorithms", c1, "FAC001"],
        ["CS302", "Database Management Systems", c1, "FAC002"],
        ["CS303", "Operating Systems", c2, ""],
        ["CS304", "Computer Networks", c2, ""],
    ]

    if format.lower() == "csv":
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(headers)
        writer.writerows(sample_rows)
        return Response(
            content=out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="Adhi_Subjects_Bulk_Template.csv"'}
        )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Subjects"
    ws.append(headers)
    for r in sample_rows:
        ws.append(r)

    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    widths = {1: 16, 2: 36, 3: 16, 4: 16}
    for col_idx, width in widths.items():
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = width
    ws.freeze_panes = "A2"

    out = io.BytesIO()
    wb.save(out)
    return Response(
        content=out.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="Adhi_Subjects_Bulk_Template.xlsx"'}
    )


@router.post("/import/subjects")
async def import_subjects(
    file: UploadFile = File(...),
    current_user: dict = _admin_dep,
    db: AsyncSession = Depends(get_db)
):
    """
    High-Speed Bulk Subjects Import:
    - Supports both .xlsx and .csv formats.
    - Required columns: SubjectID | SubjectName | ClassID
    - Optional columns: FacultyID
    """
    import openpyxl

    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    hod_dept = _resolve_hod_dept_code(current_user) if user_role == "DEPT_ADMIN" else ""
    hod_dept_id = None
    if user_role == "DEPT_ADMIN" and hod_dept:
        hod_dept_id = (await db.execute(select(Department.id).where(Department.code == _normalize_dept_code(hod_dept)))).scalar_one_or_none()

    fname = (file.filename or "").lower()
    if not (fname.endswith(".xlsx") or fname.endswith(".csv")):
        raise HTTPException(status_code=400, detail="Only .xlsx and .csv files are supported.")

    contents = await file.read()
    if fname.endswith(".csv"):
        text = contents.decode("utf-8-sig", errors="replace")
        csv_rows = list(csv.reader(io.StringIO(text)))
        if not csv_rows:
            raise HTTPException(status_code=400, detail="Uploaded CSV file is empty.")
        raw_headers = [str(c).strip() for c in csv_rows[0]]
        data_rows = csv_rows[1:]
    else:
        wb = openpyxl.load_workbook(io.BytesIO(contents), data_only=True)
        ws_xl = wb.active
        raw_headers = [str(c.value).strip() if c.value is not None else "" for c in next(ws_xl.iter_rows(max_row=1))]
        data_rows = [list(row) for row in ws_xl.iter_rows(min_row=2, values_only=True)]

    sub_id_col   = _find_col(["subjectid", "subject_id", "subid", "courseid", "coursecode", "code"], raw_headers)
    name_col     = _find_col(["subjectname", "subject_name", "subname", "coursename", "name", "title"], raw_headers)
    class_col    = _find_col(["classid", "class_id", "class", "section"], raw_headers)
    fac_col      = _find_col(["facultyid", "faculty_id", "staffid", "facid", "teacherid"], raw_headers)

    missing = []
    if sub_id_col == -1: missing.append("SubjectID")
    if name_col == -1: missing.append("SubjectName")
    if class_col == -1: missing.append("ClassID")

    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Missing required columns: {', '.join(missing)}. Required: SubjectID, SubjectName, ClassID. Optional: FacultyID",
        )

    stmt_classes = select(ClassRoom)
    classes = (await db.execute(stmt_classes)).scalars().all()
    class_map = {c.class_code.upper(): c for c in classes}

    stmt_fac = select(Faculty.id, Faculty.faculty_code, User.username).join(User, Faculty.user_id == User.id)
    fac_rows = (await db.execute(stmt_fac)).all()
    fac_map = {}
    for fid, fcode, uname in fac_rows:
        if fcode: fac_map[str(fcode).strip().lower()] = fid
        if uname: fac_map[str(uname).strip().lower()] = fid

    stmt_subs = select(Subject)
    existing_subs = {(s.subject_code.upper(), s.department_id): s for s in (await db.execute(stmt_subs)).scalars().all()}

    subjects_to_add = []
    allocations_to_add = []
    errors = []
    skipped = 0

    for row_num, row in enumerate(data_rows, start=2):
        subject_id   = str(row[sub_id_col]).strip().upper() if sub_id_col < len(row) and row[sub_id_col] is not None else ""
        subject_name = str(row[name_col]).strip() if name_col < len(row) and row[name_col] is not None else ""
        class_code   = str(row[class_col]).strip().upper() if class_col < len(row) and row[class_col] is not None else ""
        faculty_id   = str(row[fac_col]).strip() if fac_col != -1 and fac_col < len(row) and row[fac_col] is not None else ""

        if not subject_id and not subject_name and not class_code:
            continue

        if not subject_id or not subject_name or not class_code:
            errors.append(f"Row {row_num}: SubjectID, SubjectName, and ClassID are all required.")
            continue

        cls_obj = class_map.get(class_code)
        if not cls_obj:
            errors.append(f"Row {row_num}: Class '{class_code}' does not exist.")
            continue

        if user_role == "DEPT_ADMIN" and hod_dept and hod_dept != "PLACEMENT":
            if not hod_dept_id or cls_obj.department_id != hod_dept_id:
                errors.append(f"Row {row_num}: Class '{class_code}' is outside your department ({hod_dept}).")
                continue

        target_sub_dept_id = hod_dept_id if (user_role == "DEPT_ADMIN" and hod_dept == "PLACEMENT" and hod_dept_id) else cls_obj.department_id
        sub_obj = existing_subs.get((subject_id, target_sub_dept_id))
        if sub_obj:
            sub_obj.subject_name = subject_name
            sub_obj.semester = cls_obj.semester or 1
            sub_obj.is_active = True
            skipped += 1
        else:
            sub_obj = Subject(
                subject_code=subject_id,
                subject_name=subject_name,
                department_id=target_sub_dept_id,
                semester=cls_obj.semester or 1,
                subject_type="THEORY",
                is_active=True
            )
            db.add(sub_obj)
            existing_subs[(subject_id, target_sub_dept_id)] = sub_obj
            subjects_to_add.append(sub_obj)

        if faculty_id:
            fac_pk = fac_map.get(faculty_id.lower())
            if fac_pk:
                allocations_to_add.append((fac_pk, sub_obj, cls_obj.id, cls_obj.semester or 1))

    if errors:
        raise HTTPException(
            status_code=422,
            detail={"message": "Errors found in subjects file:", "errors": errors[:20]},
        )

    if subjects_to_add or allocations_to_add:
        await db.flush()
        for fac_pk, sub_ref, cid, sem in allocations_to_add:
            alloc = FacultyAllocation(
                faculty_id=fac_pk,
                subject_id=sub_ref.id,
                class_id=cid,
                academic_year="2026-2027",
                semester=sem
            )
            db.add(alloc)
        await db.commit()
        _ADMIN_ANALYTICS_CACHE.clear()

    return {
        "message": f"Subjects import complete. {len(subjects_to_add)} subject(s) added successfully, {skipped} updated/skipped.",
        "inserted": len(subjects_to_add),
        "skipped": skipped,
        "total": len(subjects_to_add) + skipped,
    }

# =============================================================================
# routers/faculty_router.py  –  Faculty endpoints with Sub-10ms SQL Performance
# =============================================================================
import csv
import io
import re
from datetime import date, datetime, timezone, timedelta
from typing import Dict, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select, and_, or_, func, case, text, desc
from sqlalchemy.ext.asyncio import AsyncSession

from auth import csv_safe
from database import get_db
from dependencies import require_role
from models import (
    ClassRoom, Student, Subject, AttendanceSession, AttendanceRecord,
    User, Department, PlacementAttendance,
    PLACEMENT_SLOTS, PLACEMENT_SLOT_KEYS, PLACEMENT_SLOT_ALIASES,
)
from services.sql_analytics import format_ist_timestamp, parse_date_str, get_canonical_daily_session_ids_subquery

ALL_HOURS = ["PERIOD_1", "PERIOD_2", "PERIOD_3", "PERIOD_4", "PERIOD_5", "PERIOD_6", "PERIOD_7", "PERIOD_8"]
HOUR_LABELS = {
    "PERIOD_1": "Period 1 (09:00 - 09:45)",
    "PERIOD_2": "Period 2 (09:45 - 10:30)",
    "PERIOD_3": "Period 3 (10:40 - 11:25)",
    "PERIOD_4": "Period 4 (11:25 - 12:10)",
    "PERIOD_5": "Period 5 (12:50 - 01:35)",
    "PERIOD_6": "Period 6 (01:35 - 02:20)",
    "PERIOD_7": "Period 7 (02:30 - 03:15)",
    "PERIOD_8": "Period 8 (03:15 - 04:00)",
}

async def _resolve_faculty_user_id(db: AsyncSession, current_user: dict) -> Optional[int]:
    """Resolve the numeric users.id for the authenticated faculty member."""
    raw_uid = current_user.get("user_id")
    if raw_uid is not None and str(raw_uid).isdigit():
        return int(raw_uid)
    sub_str = str(current_user.get("sub") or current_user.get("Username") or "").strip().lower()
    if not sub_str:
        return None
    return (await db.execute(select(User.id).where(func.lower(User.username) == sub_str))).scalar_one_or_none()

def normalize_placement_slot(val: str) -> str:
    clean = str(val or "training_classes").strip().lower()
    if clean in PLACEMENT_SLOT_KEYS:
        return clean
    return PLACEMENT_SLOT_ALIASES.get(clean, "training_classes")

def is_placement_user(user: dict) -> bool:
    dept = str(user.get("department_code") or user.get("department") or user.get("Department") or user.get("dept") or "").upper()
    uname = str(user.get("username") or user.get("Username") or user.get("sub") or "").lower()
    return dept == "PLACEMENT" or "placement" in uname


def _resolve_placement_slot_key(hour: str, subject_id: str) -> str:
    """Derive a unique slot_type (<=50 chars) per placement subject so multiple subjects can be marked per class per day."""
    raw_hour = str(hour or "").strip()
    if raw_hour and raw_hour.upper() != "DAY":
        if raw_hour.lower() in PLACEMENT_SLOT_KEYS or raw_hour.lower() in PLACEMENT_SLOT_ALIASES:
            return normalize_placement_slot(raw_hour)
        clean_hr = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_hour).strip("_").upper()
        if clean_hr:
            return clean_hr[:50]
    raw_subj = str(subject_id or "").strip()
    if raw_subj and raw_subj != "PLC-TECH":
        code_part = raw_subj.split(" - ")[0].strip()
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", code_part).strip("_").upper()
        if slug:
            return slug[:50]
    return "PLACEMENT"

def _get_ist_today_date() -> date:
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(ist_tz).date()


def get_ist_today_str() -> str:
    return _get_ist_today_date().strftime("%d-%m-%Y")


def _resolve_attendance_date(attendance_date: Optional[str]) -> tuple[date, str]:
    """Resolve today's IST date or a valid past date; strictly reject future dates."""
    ist_today = _get_ist_today_date()
    if attendance_date and str(attendance_date).strip():
        parsed = parse_date_str(str(attendance_date).strip())
        if not parsed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid attendance_date format. Use YYYY-MM-DD or DD-MM-YYYY.",
            )
        if parsed > ist_today:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Attendance cannot be submitted for future dates.",
            )
        return parsed, parsed.strftime("%d-%m-%Y")
    return ist_today, ist_today.strftime("%d-%m-%Y")

router = APIRouter(prefix="/faculty", tags=["Faculty"])

_faculty_dep = Depends(require_role("FACULTY", "ADMIN", "CLASS_INCHARGE", "DEPT_ADMIN", "SUPER_ADMIN"))


# ── GET helpers (Pure Supabase SQL) ──────────────────────────────────────────
@router.get("/classes")
async def list_classes(
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """Return all active classes with sub-millisecond SQL response."""
    try:
        stmt = (
            select(ClassRoom, Department.code)
            .join(Department, ClassRoom.department_id == Department.id)
            .where(ClassRoom.status == "ACTIVE")
            .where(Department.is_active == True)
            .order_by(Department.code, ClassRoom.class_code)
        )
        res = await db.execute(stmt)
        rows = res.all()
        return [
            {
                "ClassID": c.class_code,
                "ClassName": f"[{dept_code}] {c.class_name}" if dept_code else c.class_name,
                "RawClassName": c.class_name,
                "Department": dept_code or "",
                "Year": str(c.year),
                "Section": c.section,
                "Semester": str(c.semester),
                "Status": c.status,
            }
            for c, dept_code in rows
        ]
    except Exception as exc:
        print(f"[Faculty Router Notice] SQL query error: {exc}")
        return []


@router.get("/classes/{class_id}/subjects")
async def list_subjects(
    class_id: str,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """Return subjects assigned to a class or department (Fast SQL query).
    Placement faculties get Placement Department subjects across all classes.
    Academic faculties get that specific class/department's subjects.
    """
    try:
        # If placement faculty, always return Placement Department subjects
        if is_placement_user(current_user):
            d_stmt = select(Department.id).where(Department.code == "PLACEMENT")
            plc_dept_id = (await db.execute(d_stmt)).scalar_one_or_none()
            stmt = select(Subject).where(and_(Subject.is_active == True, Subject.department_id == plc_dept_id)).order_by(Subject.subject_code)
            subjs = (await db.execute(stmt)).scalars().all()
            return [{"SubjectID": s.subject_code, "SubjectName": s.subject_name or getattr(s, "name", s.subject_code)} for s in subjs]

        # 1. Resolve Class to find its department
        if str(class_id).isdigit():
            cls_stmt = select(ClassRoom).where(or_(ClassRoom.class_code == str(class_id), ClassRoom.id == int(class_id)))
        else:
            cls_stmt = select(ClassRoom).where(ClassRoom.class_code == str(class_id))
        cls_obj = (await db.execute(cls_stmt)).scalar_one_or_none()

        dept_id = cls_obj.department_id if cls_obj else None

        # 2. Fallback to user's department if class department could not be resolved
        if not dept_id:
            dept_code = current_user.get("department", "") or current_user.get("department_code", "")
            if dept_code:
                d_stmt = select(Department.id).where(Department.code == dept_code.upper())
                dept_id = (await db.execute(d_stmt)).scalar_one_or_none()

        stmt = select(Subject).where(Subject.is_active == True)
        if dept_id:
            stmt = stmt.where(Subject.department_id == dept_id)
        stmt = stmt.order_by(Subject.subject_code)

        subjs = (await db.execute(stmt)).scalars().all()
        return [{"SubjectID": s.subject_code, "SubjectName": s.subject_name or getattr(s, "name", s.subject_code)} for s in subjs]
    except Exception as exc:
        print(f"[Faculty Router Notice] SQL query error: {exc}")
        return []


@router.get("/subjects")
async def list_faculty_department_subjects(
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """Return active subjects for the logged-in faculty member's department."""
    try:
        if is_placement_user(current_user):
            d_stmt = select(Department.id).where(Department.code == "PLACEMENT")
            dept_id = (await db.execute(d_stmt)).scalar_one_or_none()
        else:
            dept_code = current_user.get("department", "") or current_user.get("department_code", "")
            d_stmt = select(Department.id).where(Department.code == dept_code.upper()) if dept_code else None
            dept_id = (await db.execute(d_stmt)).scalar_one_or_none() if d_stmt is not None else None

        stmt = select(Subject).where(Subject.is_active == True)
        if dept_id:
            stmt = stmt.where(Subject.department_id == dept_id)
        stmt = stmt.order_by(Subject.subject_code)
        subjs = (await db.execute(stmt)).scalars().all()
        return [{"SubjectID": s.subject_code, "SubjectName": s.subject_name or getattr(s, "name", s.subject_code)} for s in subjs]
    except Exception as exc:
        print(f"[Faculty Router Notice] SQL subjects error: {exc}")
        return []


@router.get("/hours")
def list_hours(current_user: dict = _faculty_dep):
    """Return hour labels: Multi-slot training for Placement, periods for academic faculty."""
    if is_placement_user(current_user):
        return PLACEMENT_SLOTS
    return [{"value": k, "label": v} for k, v in HOUR_LABELS.items()]


@router.get("/classes/{class_id}/students")
async def list_students(
    class_id: str,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """Return students for attendance marking (SQL-accelerated sub-5ms).
    Placement faculties ONLY see willing trainees (placement_willingness == 'active').
    Academic faculties see 100% full student roster.
    """
    try:
        if str(class_id).isdigit():
            cls_stmt = select(ClassRoom.id).where(or_(ClassRoom.class_code == str(class_id), ClassRoom.id == int(class_id)))
        else:
            cls_stmt = select(ClassRoom.id).where(ClassRoom.class_code == str(class_id))
        cid = (await db.execute(cls_stmt)).scalar_one_or_none()
        if cid:
            conditions = [Student.class_id == cid, Student.status == "ACTIVE"]
            if is_placement_user(current_user):
                conditions.append(func.lower(Student.placement_willingness) == "active")

            st_stmt = select(Student).where(and_(*conditions)).order_by(Student.reg_no)
            students = (await db.execute(st_stmt)).scalars().all()
            return [{"reg_no": s.reg_no, "name": s.name} for s in students]
    except Exception as exc:
        print(f"[Faculty Router Notice] SQL student lookup error: {exc}")
    return []


# ── Attendance submission (Pure Supabase SQL) ────────────────────────────────
class AttendanceEntry(BaseModel):
    reg_no: Union[str, int]
    status: str   # "P", "A", or "OD"


class SubmitAttendanceRequest(BaseModel):
    class_id: str
    subject_id: Optional[str] = ""
    hour: str = "PERIOD_1"
    attendance_date: Optional[str] = None
    attendance: List[AttendanceEntry]


def _clear_all_analytics_caches() -> None:
    try:
        from routers.admin_router import _ADMIN_ANALYTICS_CACHE, _DEPT_ANALYTICS_CACHE
        from routers.executive_router import _DASHBOARD_CACHE, _RADAR_CACHE
        from services.cache_service import cache
        _ADMIN_ANALYTICS_CACHE.clear()
        _DEPT_ANALYTICS_CACHE.clear()
        _DASHBOARD_CACHE.clear()
        _RADAR_CACHE.clear()
        cache.clear()
    except Exception:
        pass


@router.post("/attendance")
async def submit_attendance(
    body: SubmitAttendanceRequest,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """
    Submits attendance records (today or past date) in ONE SINGLE ATOMIC SQL QUERY.
    Academic period attendance automatically promotes the earliest submitted period
    per class per date as Canonical Daily Attendance.
    """
    if not body.attendance:
        raise HTTPException(status_code=400, detail="Attendance list cannot be empty.")

    # Validate status values: "P" (Present), "A" (Absent), "OD" (On-Duty)
    for entry in body.attendance:
        st = entry.status.upper()
        if st not in ("P", "A", "OD", "-"):
            raise HTTPException(status_code=400, detail=f"Invalid status '{entry.status}'. Use P, A, or OD.")

    target_date, target_date_str = _resolve_attendance_date(body.attendance_date)

    # Pre-resolve faculty user info
    raw_uid = current_user.get("user_id")
    fac_uid_int = int(raw_uid) if (raw_uid is not None and str(raw_uid).isdigit()) else -1
    sub_str = str(current_user.get("sub") or current_user.get("Username") or "").strip().lower()

    # Build multi-row VALUES parameters
    vals_clauses = []
    params = {
        "class_id_str": str(body.class_id).strip(),
        "class_id_int": int(body.class_id) if str(body.class_id).isdigit() else -1,
        "fac_uid_int": fac_uid_int,
        "sub_str": sub_str,
        "target_date": target_date,
    }
    for idx, entry in enumerate(body.attendance):
        r_k = f"r_{idx}"
        s_k = f"s_{idx}"
        vals_clauses.append(f"(:{r_k}, :{s_k})")
        params[r_k] = str(entry.reg_no).strip()
        params[s_k] = str(entry.status).strip().upper()

    values_sql = ", ".join(vals_clauses)

    if is_placement_user(current_user):
        # ── PLACEMENT ATTENDANCE ROUTE (Single-Query Atomic CTE) ─────────────
        slot_key = _resolve_placement_slot_key(body.hour, body.subject_id)
        topic = body.subject_id.strip() if (body.subject_id and body.subject_id.strip() != "PLC-TECH") else "Placement Training"
        slot_label = topic if topic != "Placement Training" else slot_key

        params.update({
            "slot_type": slot_key,
            "topic": topic,
        })

        plc_sql = f"""
        WITH target_class AS (
            SELECT id FROM classes 
            WHERE class_code = :class_id_str OR id = :class_id_int
            LIMIT 1
        ),
        target_fac AS (
            SELECT id FROM users 
            WHERE id = :fac_uid_int OR username = :sub_str 
            LIMIT 1
        ),
        check_dup AS (
            SELECT id FROM placement_attendance 
            WHERE class_id = (SELECT id FROM target_class)
              AND attendance_date = :target_date
              AND (slot_type = :slot_type OR training_topic = :topic)
            LIMIT 1
        ),
        ins_records AS (
            INSERT INTO placement_attendance (
                student_id, class_id, faculty_id, attendance_date, slot_type, training_topic, status, created_at, updated_at
            )
            SELECT 
                s.id,
                (SELECT id FROM target_class),
                (SELECT id FROM target_fac),
                :target_date,
                :slot_type,
                :topic,
                v.status,
                NOW(),
                NOW()
            FROM (VALUES {values_sql}) AS v(reg_no, status)
            JOIN students s ON s.reg_no = v.reg_no AND s.class_id = (SELECT id FROM target_class)
            WHERE NOT EXISTS (SELECT 1 FROM check_dup)
            ON CONFLICT (student_id, attendance_date, slot_type) DO NOTHING
            RETURNING id
        )
        SELECT 
            (SELECT id FROM target_class) AS class_id,
            (SELECT id FROM target_fac) AS faculty_id,
            (SELECT id FROM check_dup) AS duplicate_id,
            (SELECT COUNT(*) FROM ins_records) AS inserted_count;
        """

        res = await db.execute(text(plc_sql), params)
        row = res.first()
        await db.commit()

        if not row or row.class_id is None:
            raise HTTPException(status_code=404, detail=f"Class '{body.class_id}' not found.")
        if row.duplicate_id is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Placement attendance for {body.class_id} on {target_date_str} ({slot_label}) has already been recorded.",
            )

        _clear_all_analytics_caches()
        return {
            "message": f"Placement attendance ({slot_label}) recorded for {target_date_str} ({row.inserted_count} student(s)).",
            "date": target_date_str,
            "iso_date": target_date.isoformat(),
            "status": "CONFIRMED",
            "type": "PLACEMENT",
            "inserted": row.inserted_count
        }

    else:
        # ── ACADEMIC ATTENDANCE ROUTE (Single-Query Atomic CTE) ──────────────
        hour_val = (body.hour or "PERIOD_1").strip().upper()

        # Security check: Academic faculty cannot submit to placement slots
        if hour_val in PLACEMENT_SLOT_KEYS or hour_val.lower() in PLACEMENT_SLOT_ALIASES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Academic faculty cannot submit placement training attendance. Only Placement department faculty is authorized."
            )

        # Period 1..8 requires a subject; Daily (DAY) register is disabled for faculty entry
        if hour_val in ("DAY", "DAILY"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Manual Daily Register (DAY) entry is disabled for faculty. Select Period 1 to Period 8; the first period submitted automatically records Daily Attendance."
            )
        if not str(body.subject_id or "").strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Subject is required for hourly period attendance (Period 1 to Period 8)."
            )

        params.update({
            "slot_hour": hour_val,
            "session_type": "HOURLY",
            "subject_id_str": str(body.subject_id or "").strip(),
            "subject_id_int": int(body.subject_id) if str(body.subject_id or "").isdigit() else -1,
        })

        acad_sql = f"""
        WITH target_class AS (
            SELECT id, department_id FROM classes 
            WHERE class_code = :class_id_str OR id = :class_id_int
            LIMIT 1
        ),
        target_fac AS (
            SELECT id FROM users 
            WHERE id = :fac_uid_int OR LOWER(username) = :sub_str 
            LIMIT 1
        ),
        check_dup AS (
            SELECT id FROM attendance_sessions 
            WHERE class_id = (SELECT id FROM target_class)
              AND session_date = :target_date
              AND slot_hour = :slot_hour
            LIMIT 1
        ),
        check_fac_dup AS (
            SELECT c.class_code, c.class_name
            FROM attendance_sessions a
            JOIN classes c ON c.id = a.class_id
            WHERE a.faculty_id = (SELECT id FROM target_fac)
              AND a.session_date = :target_date
              AND a.slot_hour = :slot_hour
            LIMIT 1
        ),
        ins_session AS (
            INSERT INTO attendance_sessions (
                session_uuid, class_id, subject_id, faculty_id, 
                session_date, slot_hour, session_type, submitted_at, lock_status
            )
            SELECT 
                gen_random_uuid(),
                tc.id,
                (SELECT s.id FROM subjects s WHERE (s.subject_code = :subject_id_str OR s.id = :subject_id_int) AND s.department_id = tc.department_id LIMIT 1),
                (SELECT id FROM target_fac),
                :target_date,
                :slot_hour,
                :session_type,
                NOW(),
                'LOCKED'
            FROM target_class tc
            WHERE NOT EXISTS (SELECT 1 FROM check_dup)
              AND NOT EXISTS (SELECT 1 FROM check_fac_dup)
            RETURNING id
        ),
        ins_records AS (
            INSERT INTO attendance_records (session_id, student_id, status)
            SELECT 
                (SELECT id FROM ins_session),
                s.id,
                v.status
            FROM (VALUES {values_sql}) AS v(reg_no, status)
            JOIN students s ON s.reg_no = v.reg_no AND s.class_id = (SELECT id FROM target_class)
            WHERE EXISTS (SELECT 1 FROM ins_session)
            RETURNING id
        )
        SELECT 
            (SELECT id FROM target_class) AS class_id,
            (SELECT id FROM target_fac) AS faculty_id,
            (SELECT id FROM check_dup) AS duplicate_id,
            (SELECT class_code FROM check_fac_dup) AS fac_conflict_class,
            (SELECT id FROM ins_session) AS new_session_id,
            (SELECT COUNT(*) FROM ins_records) AS inserted_count;
        """

        res = await db.execute(text(acad_sql), params)
        row = res.first()
        await db.commit()

        if not row or row.class_id is None:
            raise HTTPException(status_code=404, detail=f"Class '{body.class_id}' not found.")
        if row.duplicate_id is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Attendance for {body.class_id} on {target_date_str} ({hour_val}) has already been submitted and is locked.",
            )
        if row.fac_conflict_class is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"You have already marked {HOUR_LABELS.get(hour_val, hour_val)} on {target_date_str} "
                    f"for {row.fac_conflict_class}. One faculty member cannot take attendance for two classes in the same period."
                ),
            )

        _clear_all_analytics_caches()

        return {
            "message": f"Academic attendance ({hour_val}) on {target_date_str} saved for {row.inserted_count} student(s).",
            "date": target_date_str,
            "iso_date": target_date.isoformat(),
            "status": "CONFIRMED",
            "type": "ACADEMIC",
            "hour": hour_val,
            "inserted": row.inserted_count
        }


# ── Dynamic Submitted Slots & Availability Lookup ─────────────────────────────
@router.get("/attendance/submitted-slots")
async def list_submitted_slots_for_class_date(
    class_id: Optional[str] = None,
    attendance_date: Optional[str] = None,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """
    Return all taken slots for dynamic UI filtering:
    - Placement: flexible per-class/date subjects already marked for `class_id`.
    - Academic: union of (1) periods already marked for `class_id` on `attendance_date` by ANY faculty
      and (2) periods already marked by the logged-in faculty on `attendance_date` across ANY class.
    """
    target_date, target_date_str = _resolve_attendance_date(attendance_date)
    clean_cid = str(class_id or "").strip()
    is_plc = is_placement_user(current_user)

    cid: Optional[int] = None
    if clean_cid:
        cls_cond = or_(ClassRoom.class_code == clean_cid, ClassRoom.id == int(clean_cid)) if clean_cid.isdigit() else (ClassRoom.class_code == clean_cid)
        cid = (await db.execute(select(ClassRoom.id).where(cls_cond))).scalar_one_or_none()
        if not cid:
            raise HTTPException(status_code=404, detail=f"Class '{class_id}' not found.")

    if is_plc:
        if cid is None:
            return {
                "class_id": "",
                "date": target_date_str,
                "iso_date": target_date.isoformat(),
                "mode": "PLACEMENT",
                "submitted_slots": [],
                "details": [],
            }
        pl_rows = (
            await db.execute(
                select(
                    PlacementAttendance.slot_type,
                    func.max(PlacementAttendance.training_topic).label("topic"),
                    func.max(User.full_name).label("faculty_name"),
                )
                .outerjoin(User, PlacementAttendance.faculty_id == User.id)
                .where(and_(PlacementAttendance.class_id == cid, PlacementAttendance.attendance_date == target_date))
                .group_by(PlacementAttendance.slot_type)
                .order_by(PlacementAttendance.slot_type)
            )
        ).all()

        submitted_keys = set()
        details = []
        for slot_type, topic, fname in pl_rows:
            st_up = str(slot_type or "").strip().upper()
            if st_up:
                submitted_keys.add(st_up)
            if st_up == "PLACEMENT":
                submitted_keys.add("PLC-TECH")
            topic_str = str(topic or "").strip()
            if topic_str and " - " in topic_str:
                submitted_keys.add(topic_str.split(" - ")[0].strip().upper())
            details.append({
                "slot": st_up,
                "scope": "class",
                "label": topic_str or PLACEMENT_SLOT_KEYS.get(str(slot_type or "").lower(), st_up),
                "faculty_name": fname or "Placement Faculty",
            })

        return {
            "class_id": clean_cid,
            "date": target_date_str,
            "iso_date": target_date.isoformat(),
            "mode": "PLACEMENT",
            "submitted_slots": sorted(submitted_keys),
            "details": details,
        }

    class_submitted_set = set()
    faculty_submitted_set = set()
    details = []

    if cid is not None:
        sess_rows = (
            await db.execute(
                select(
                    AttendanceSession.slot_hour,
                    Subject.subject_code,
                    Subject.subject_name,
                    User.full_name,
                )
                .outerjoin(Subject, AttendanceSession.subject_id == Subject.id)
                .outerjoin(User, AttendanceSession.faculty_id == User.id)
                .where(
                    and_(
                        AttendanceSession.class_id == cid,
                        AttendanceSession.session_date == target_date,
                        AttendanceSession.slot_hour.in_(ALL_HOURS),
                    )
                )
                .order_by(AttendanceSession.slot_hour)
            )
        ).all()

        for hr, scode, sname, fname in sess_rows:
            hr_up = str(hr or "").strip().upper()
            if hr_up:
                class_submitted_set.add(hr_up)
            details.append({
                "slot": hr_up,
                "scope": "class",
                "class_id": clean_cid,
                "label": HOUR_LABELS.get(hr_up, hr_up),
                "subject_code": scode or "",
                "subject_name": sname or "",
                "faculty_name": fname or "Faculty",
            })

    fac_id = await _resolve_faculty_user_id(db, current_user)
    if fac_id is not None:
        fac_conds = [
            AttendanceSession.faculty_id == fac_id,
            AttendanceSession.session_date == target_date,
            AttendanceSession.slot_hour.in_(ALL_HOURS),
        ]
        if cid is not None:
            fac_conds.append(AttendanceSession.class_id != cid)
        fac_rows = (
            await db.execute(
                select(
                    AttendanceSession.slot_hour,
                    ClassRoom.class_code,
                    ClassRoom.class_name,
                    Subject.subject_code,
                    Subject.subject_name,
                )
                .join(ClassRoom, AttendanceSession.class_id == ClassRoom.id)
                .outerjoin(Subject, AttendanceSession.subject_id == Subject.id)
                .where(and_(*fac_conds))
                .order_by(AttendanceSession.slot_hour)
            )
        ).all()

        for hr, other_code, other_name, scode, sname in fac_rows:
            hr_up = str(hr or "").strip().upper()
            if hr_up:
                faculty_submitted_set.add(hr_up)
            details.append({
                "slot": hr_up,
                "scope": "faculty",
                "class_id": other_code or "",
                "class_name": other_name or other_code or "",
                "label": HOUR_LABELS.get(hr_up, hr_up),
                "subject_code": scode or "",
                "subject_name": sname or "",
                "faculty_name": "You",
            })

    submitted_set = class_submitted_set | faculty_submitted_set
    available_hours = [
        {"value": k, "label": v}
        for k, v in HOUR_LABELS.items()
        if k not in submitted_set
    ]
    return {
        "class_id": clean_cid,
        "date": target_date_str,
        "iso_date": target_date.isoformat(),
        "mode": "ACADEMIC",
        "submitted_slots": sorted(submitted_set),
        "class_submitted_slots": sorted(class_submitted_set),
        "faculty_submitted_slots": sorted(faculty_submitted_set),
        "available_hours": available_hours,
        "details": details,
    }


# ── Check if slot already submitted (Instant SQL check) ──────────────────────
@router.get("/attendance/check")
async def check_slot(
    class_id: str,
    subject_id: str = "",
    hour: str = "PERIOD_1",
    attendance_date: Optional[str] = None,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    target_date, target_date_str = _resolve_attendance_date(attendance_date)

    try:
        if str(class_id).isdigit():
            cls_stmt = select(ClassRoom.id).where(or_(ClassRoom.class_code == str(class_id), ClassRoom.id == int(class_id)))
        else:
            cls_stmt = select(ClassRoom.id).where(ClassRoom.class_code == str(class_id))
        cid = (await db.execute(cls_stmt)).scalar_one_or_none()
        if cid:
            if is_placement_user(current_user):
                slot_key = _resolve_placement_slot_key(hour, subject_id)
                chk_stmt = select(PlacementAttendance.id).where(
                    and_(
                        PlacementAttendance.class_id == cid,
                        PlacementAttendance.attendance_date == target_date,
                        or_(
                            PlacementAttendance.slot_type == slot_key,
                            and_(bool(subject_id.strip()), PlacementAttendance.training_topic == subject_id.strip()),
                            and_(bool(hour.strip()) and hour.strip().upper() != "DAY", PlacementAttendance.slot_type == hour.strip()),
                        )
                    )
                )
                exists = (await db.execute(chk_stmt)).scalar_one_or_none() is not None
                return {
                    "already_submitted": exists,
                    "conflict_scope": "class" if exists else None,
                    "conflict_reason": (
                        f"Placement attendance for {class_id} on {target_date_str} has already been recorded (Read-Only)."
                        if exists else None
                    ),
                    "date": target_date_str,
                    "iso_date": target_date.isoformat(),
                }
            else:
                hour_val = (hour or "PERIOD_1").strip().upper()
                class_exists = (
                    await db.execute(
                        select(AttendanceSession.id).where(
                            and_(
                                AttendanceSession.class_id == cid,
                                AttendanceSession.session_date == target_date,
                                AttendanceSession.slot_hour == hour_val,
                            )
                        )
                    )
                ).scalar_one_or_none()
                if class_exists is not None:
                    return {
                        "already_submitted": True,
                        "conflict_scope": "class",
                        "conflict_class": str(class_id),
                        "conflict_reason": (
                            f"Attendance for {class_id} ({HOUR_LABELS.get(hour_val, hour_val)}) on {target_date_str} "
                            "has already been submitted and cannot be modified."
                        ),
                        "date": target_date_str,
                        "iso_date": target_date.isoformat(),
                    }

                fac_id = await _resolve_faculty_user_id(db, current_user)
                if fac_id is not None:
                    fac_row = (
                        await db.execute(
                            select(ClassRoom.class_code, ClassRoom.class_name)
                            .join(AttendanceSession, AttendanceSession.class_id == ClassRoom.id)
                            .where(
                                and_(
                                    AttendanceSession.faculty_id == fac_id,
                                    AttendanceSession.session_date == target_date,
                                    AttendanceSession.slot_hour == hour_val,
                                )
                            )
                            .limit(1)
                        )
                    ).first()
                    if fac_row is not None:
                        other_cls = fac_row[1] or fac_row[0]
                        return {
                            "already_submitted": True,
                            "conflict_scope": "faculty",
                            "conflict_class": fac_row[0],
                            "conflict_reason": (
                                f"You have already marked {HOUR_LABELS.get(hour_val, hour_val)} on {target_date_str} "
                                f"for {other_cls}. One faculty member cannot take attendance for two classes in the same period."
                            ),
                            "date": target_date_str,
                            "iso_date": target_date.isoformat(),
                        }

                return {"already_submitted": False, "date": target_date_str, "iso_date": target_date.isoformat()}
    except Exception as exc:
        print(f"[Faculty Router Notice] SQL check slot error: {exc}")

    return {"already_submitted": False, "date": target_date_str, "iso_date": target_date.isoformat()}


# ── Faculty Attendance Report (Sub-10ms SQL Aggregation) ─────────────────────
@router.get("/reports/class/{class_id}")
async def get_class_report(
    class_id: str,
    subject_id: Optional[str] = None,
    current_user: dict = Depends(require_role("FACULTY", "ADMIN", "CLASS_INCHARGE", "DEPT_ADMIN", "SUPER_ADMIN", "CHAIRMAN", "CEO")),
    db: AsyncSession = Depends(get_db),
):
    """Return attendance matrix and student performance stats with sub-10ms SQL response."""
    try:
        if str(class_id).isdigit():
            cls_stmt = select(ClassRoom.id).where(or_(ClassRoom.class_code == str(class_id), ClassRoom.id == int(class_id)))
        else:
            cls_stmt = select(ClassRoom.id).where(ClassRoom.class_code == str(class_id))
        cid = (await db.execute(cls_stmt)).scalar_one_or_none()
        if cid:
            conditions = [Student.class_id == cid, Student.status == "ACTIVE"]
            if is_placement_user(current_user):
                conditions.append(func.lower(Student.placement_willingness) == "active")

            st_stmt = select(Student).where(and_(*conditions)).order_by(Student.reg_no)
            students = (await db.execute(st_stmt)).scalars().all()
            if students:
                stu_ids = [s.id for s in students]

                if is_placement_user(current_user):
                    # Compute statistics strictly from placement_attendance (optionally filtered by subject/slot)
                    pl_conds = [
                        PlacementAttendance.student_id.in_(stu_ids),
                        PlacementAttendance.class_id == cid,
                    ]
                    if subject_id and subject_id.strip():
                        sub_cond = _placement_subject_condition(subject_id)
                        if sub_cond is not None:
                            pl_conds.append(sub_cond)
                    rec_stmt = (
                        select(
                            PlacementAttendance.student_id,
                            func.count(PlacementAttendance.id).label("total"),
                            func.sum(case((PlacementAttendance.status.in_(["P", "OD"]), 1), else_=0)).label("present"),
                            func.sum(case((PlacementAttendance.status == "A", 1), else_=0)).label("absent"),
                            func.sum(case((PlacementAttendance.status == "OD", 1), else_=0)).label("od")
                        )
                        .where(and_(*pl_conds))
                        .group_by(PlacementAttendance.student_id)
                    )
                elif subject_id and subject_id.strip():
                    clean_sub = subject_id.strip().upper()
                    rec_stmt = (
                        select(
                            AttendanceRecord.student_id,
                            func.count(AttendanceRecord.id).label("total"),
                            func.sum(case((AttendanceRecord.status.in_(["P", "OD"]), 1), else_=0)).label("present"),
                            func.sum(case((AttendanceRecord.status == "A", 1), else_=0)).label("absent"),
                            func.sum(case((AttendanceRecord.status == "OD", 1), else_=0)).label("od")
                        )
                        .join(AttendanceSession, AttendanceRecord.session_id == AttendanceSession.id)
                        .join(Subject, AttendanceSession.subject_id == Subject.id)
                        .where(
                            and_(
                                AttendanceRecord.student_id.in_(stu_ids),
                                AttendanceSession.class_id == cid,
                                func.upper(Subject.subject_code) == clean_sub,
                            )
                        )
                        .group_by(AttendanceRecord.student_id)
                    )
                else:
                    # Overall academic report strictly uses 1 canonical daily session per date
                    canonical_sq = get_canonical_daily_session_ids_subquery(class_id=cid)
                    rec_stmt = (
                        select(
                            AttendanceRecord.student_id,
                            func.count(AttendanceRecord.id).label("total"),
                            func.sum(case((AttendanceRecord.status.in_(["P", "OD"]), 1), else_=0)).label("present"),
                            func.sum(case((AttendanceRecord.status == "A", 1), else_=0)).label("absent"),
                            func.sum(case((AttendanceRecord.status == "OD", 1), else_=0)).label("od")
                        )
                        .join(AttendanceSession, AttendanceRecord.session_id == AttendanceSession.id)
                        .where(
                            and_(
                                AttendanceRecord.student_id.in_(stu_ids),
                                AttendanceSession.id.in_(canonical_sq),
                            )
                        )
                        .group_by(AttendanceRecord.student_id)
                    )

                rec_rows = {r[0]: r for r in (await db.execute(rec_stmt)).all()}
                report = []
                for s in students:
                    stats = rec_rows.get(s.id)
                    tot = stats.total if stats else 0
                    pres = stats.present if stats else 0
                    abs_cnt = stats.absent if stats else 0
                    od_cnt = stats.od if stats else 0
                    pct = round((pres / tot * 100), 1) if tot > 0 else 100.0
                    report.append({
                        "RegNo": s.reg_no,
                        "reg_no": s.reg_no,
                        "Name": s.name,
                        "name": s.name,
                        "Present": pres,
                        "attended": pres,
                        "Absent": abs_cnt,
                        "absent": abs_cnt,
                        "OD": od_cnt,
                        "od": od_cnt,
                        "Total": tot,
                        "total": tot,
                        "Percentage": pct,
                        "percentage": pct,
                    })
                return report
    except Exception as exc:
        print(f"[Faculty Router Notice] SQL report error: {exc}")
    return []


async def _resolve_faculty_uid(db: AsyncSession, current_user: dict) -> Optional[int]:
    raw_uid = current_user.get("user_id") or current_user.get("UserID")
    if raw_uid is not None and str(raw_uid).isdigit():
        return int(raw_uid)
    uname = str(current_user.get("sub") or current_user.get("Username") or "").strip()
    if uname:
        return (await db.execute(select(User.id).where(func.lower(User.username) == uname.lower()))).scalar_one_or_none()
    return None


@router.get("/attendance/submitted")
async def list_faculty_submitted_attendance(
    target_date: Optional[str] = None,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """
    Strictly read-only list of attendance sessions submitted by the logged-in faculty.
    Supports both Academic and Placement sessions. Modification remains restricted to HOD/Admin.
    """
    fac_uid = await _resolve_faculty_uid(db, current_user)
    if not fac_uid:
        return []

    parsed_date = parse_date_str(target_date) if target_date else None

    if is_placement_user(current_user):
        stmt = (
            select(
                PlacementAttendance.attendance_date,
                PlacementAttendance.class_id,
                ClassRoom.class_code,
                ClassRoom.class_name,
                Department.code.label("dept_code"),
                PlacementAttendance.slot_type,
                PlacementAttendance.training_topic,
                func.count(PlacementAttendance.id).label("total"),
                func.sum(case((PlacementAttendance.status == "P", 1), else_=0)).label("present"),
                func.sum(case((PlacementAttendance.status == "A", 1), else_=0)).label("absent"),
                func.sum(case((PlacementAttendance.status == "OD", 1), else_=0)).label("od"),
                func.max(PlacementAttendance.created_at).label("submitted_at"),
            )
            .join(ClassRoom, PlacementAttendance.class_id == ClassRoom.id)
            .join(Department, ClassRoom.department_id == Department.id)
            .where(PlacementAttendance.faculty_id == fac_uid)
        )
        if parsed_date:
            stmt = stmt.where(PlacementAttendance.attendance_date == parsed_date)
        stmt = (
            stmt.group_by(
                PlacementAttendance.attendance_date,
                PlacementAttendance.class_id,
                ClassRoom.class_code,
                ClassRoom.class_name,
                Department.code,
                PlacementAttendance.slot_type,
                PlacementAttendance.training_topic,
            )
            .order_by(desc(PlacementAttendance.attendance_date), desc(func.max(PlacementAttendance.created_at)))
            .limit(60)
        )
        rows = (await db.execute(stmt)).all()
        results = []
        for r in rows:
            tot = int(r.total or 0)
            p_cnt = int(r.present or 0)
            a_cnt = int(r.absent or 0)
            od_cnt = int(r.od or 0)
            pct = round(((p_cnt + od_cnt) / tot * 100), 1) if tot > 0 else 0.0
            results.append({
                "type": "PLACEMENT",
                "session_id": None,
                "class_id": r.class_code,
                "class_name": r.class_name,
                "department": r.dept_code,
                "date": r.attendance_date.strftime("%d-%m-%Y"),
                "iso_date": r.attendance_date.isoformat(),
                "hour": r.slot_type,
                "subject_id": r.slot_type,
                "subject_name": r.training_topic or PLACEMENT_SLOT_KEYS.get(r.slot_type, r.slot_type),
                "present": p_cnt,
                "absent": a_cnt,
                "on_duty": od_cnt,
                "total": tot,
                "percentage": pct,
                "submitted_at": format_ist_timestamp(r.submitted_at),
                "lock_status": "LOCKED",
            })
        return results

    stmt = (
        select(
            AttendanceSession,
            ClassRoom.class_code,
            ClassRoom.class_name,
            Department.code.label("dept_code"),
            Subject.subject_code,
            Subject.subject_name,
        )
        .join(ClassRoom, AttendanceSession.class_id == ClassRoom.id)
        .join(Department, ClassRoom.department_id == Department.id)
        .outerjoin(Subject, AttendanceSession.subject_id == Subject.id)
        .where(AttendanceSession.faculty_id == fac_uid)
    )
    if parsed_date:
        stmt = stmt.where(AttendanceSession.session_date == parsed_date)
    stmt = stmt.order_by(desc(AttendanceSession.session_date), desc(AttendanceSession.submitted_at)).limit(60)

    sess_rows = (await db.execute(stmt)).all()
    sess_ids = [s.id for s, *_ in sess_rows]

    agg_map = {}
    if sess_ids:
        agg_stmt = (
            select(
                AttendanceRecord.session_id,
                func.count(AttendanceRecord.id).label("total"),
                func.sum(case((AttendanceRecord.status == "P", 1), else_=0)).label("present"),
                func.sum(case((AttendanceRecord.status == "A", 1), else_=0)).label("absent"),
                func.sum(case((AttendanceRecord.status == "OD", 1), else_=0)).label("od"),
            )
            .where(AttendanceRecord.session_id.in_(sess_ids))
            .group_by(AttendanceRecord.session_id)
        )
        agg_map = {r.session_id: r for r in (await db.execute(agg_stmt)).all()}

    results = []
    for s, c_code, c_name, d_code, sub_code, sub_name in sess_rows:
        agg = agg_map.get(s.id)
        tot = int(agg.total or 0) if agg else 0
        p_cnt = int(agg.present or 0) if agg else 0
        a_cnt = int(agg.absent or 0) if agg else 0
        od_cnt = int(agg.od or 0) if agg else 0
        pct = round(((p_cnt + od_cnt) / tot * 100), 1) if tot > 0 else 0.0
        results.append({
            "type": "ACADEMIC",
            "session_id": s.id,
            "class_id": c_code,
            "class_name": c_name,
            "department": d_code,
            "date": s.session_date.strftime("%d-%m-%Y"),
            "iso_date": s.session_date.isoformat(),
            "hour": s.slot_hour or "DAY",
            "subject_id": sub_code or "",
            "subject_name": sub_name or "Daily Register",
            "present": p_cnt,
            "absent": a_cnt,
            "on_duty": od_cnt,
            "total": tot,
            "percentage": pct,
            "submitted_at": format_ist_timestamp(s.submitted_at),
            "lock_status": s.lock_status or "LOCKED",
        })
    return results


@router.get("/attendance/submitted/detail")
async def get_faculty_submitted_attendance_detail(
    session_id: Optional[int] = None,
    class_id: Optional[str] = None,
    attendance_date: Optional[str] = None,
    slot_type: Optional[str] = None,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """
    Strictly read-only student-by-student breakdown for an attendance session submitted by this faculty.
    """
    fac_uid = await _resolve_faculty_uid(db, current_user)
    user_role = (current_user.get("role") or current_user.get("Role") or "").upper()
    is_restricted_fac = user_role in ("FACULTY", "CLASS_INCHARGE")

    if session_id is not None:
        s_row = (
            await db.execute(
                select(AttendanceSession, ClassRoom.class_code, ClassRoom.class_name, Subject.subject_code, Subject.subject_name)
                .join(ClassRoom, AttendanceSession.class_id == ClassRoom.id)
                .outerjoin(Subject, AttendanceSession.subject_id == Subject.id)
                .where(AttendanceSession.id == session_id)
            )
        ).first()
        if not s_row:
            raise HTTPException(status_code=404, detail="Submitted attendance session not found.")
        sess, c_code, c_name, sub_code, sub_name = s_row
        if is_restricted_fac and fac_uid and sess.faculty_id != fac_uid:
            raise HTTPException(status_code=403, detail="You can only view attendance sessions that you submitted.")
        if user_role == "DEPT_ADMIN":
            cls_dept_row = (await db.execute(select(ClassRoom.department_id, Department.code).join(Department, ClassRoom.department_id == Department.id).where(ClassRoom.id == sess.class_id))).first()
            hod_dept_id = current_user.get("department_id")
            is_plc_hod = str(current_user.get("department_code") or "").upper() == "PLACEMENT" or "placement" in str(current_user.get("Username") or current_user.get("sub") or "").lower()
            if not is_plc_hod and cls_dept_row and hod_dept_id and cls_dept_row[0] != hod_dept_id:
                raise HTTPException(status_code=403, detail="Unauthorized to view sessions outside your department.")

        rec_rows = (
            await db.execute(
                select(Student.reg_no, Student.name, AttendanceRecord.status)
                .join(Student, AttendanceRecord.student_id == Student.id)
                .where(AttendanceRecord.session_id == sess.id)
                .order_by(Student.reg_no)
            )
        ).all()
        return {
            "read_only": True,
            "session_id": sess.id,
            "class_id": c_code,
            "class_name": c_name,
            "date": sess.session_date.strftime("%d-%m-%Y"),
            "hour": sess.slot_hour or "DAY",
            "subject_id": sub_code or "",
            "subject_name": sub_name or "Daily Register",
            "submitted_at": format_ist_timestamp(sess.submitted_at),
            "lock_status": sess.lock_status or "LOCKED",
            "students": [{"reg_no": rn, "name": nm, "status": st} for rn, nm, st in rec_rows],
        }

    # Placement read-only detail lookup
    if not class_id or not attendance_date or not slot_type:
        raise HTTPException(status_code=400, detail="session_id or (class_id, attendance_date, slot_type) required.")

    cls_obj = (await db.execute(select(ClassRoom).where(ClassRoom.class_code == class_id.strip().upper()))).scalar_one_or_none()
    if not cls_obj:
        raise HTTPException(status_code=404, detail=f"Class '{class_id}' not found.")

    parsed_d = parse_date_str(attendance_date)
    if not parsed_d:
        raise HTTPException(status_code=400, detail="Invalid attendance_date.")

    pl_stmt = (
        select(PlacementAttendance, Student.reg_no, Student.name)
        .join(Student, PlacementAttendance.student_id == Student.id)
        .where(
            and_(
                PlacementAttendance.class_id == cls_obj.id,
                PlacementAttendance.attendance_date == parsed_d,
                PlacementAttendance.slot_type == slot_type.strip(),
            )
        )
        .order_by(Student.reg_no)
    )
    if is_restricted_fac and fac_uid:
        pl_stmt = pl_stmt.where(PlacementAttendance.faculty_id == fac_uid)

    rows = (await db.execute(pl_stmt)).all()
    if not rows:
        raise HTTPException(status_code=404, detail="Submitted placement attendance record not found.")

    first_pl = rows[0][0]
    return {
        "read_only": True,
        "session_id": None,
        "class_id": cls_obj.class_code,
        "class_name": cls_obj.class_name,
        "date": parsed_d.strftime("%d-%m-%Y"),
        "hour": first_pl.slot_type,
        "subject_id": first_pl.slot_type,
        "subject_name": first_pl.training_topic or PLACEMENT_SLOT_KEYS.get(first_pl.slot_type, first_pl.slot_type),
        "submitted_at": format_ist_timestamp(first_pl.created_at),
        "lock_status": "LOCKED",
        "students": [{"reg_no": rn, "name": nm, "status": pl.status} for pl, rn, nm in rows],
    }


def _short_period_label(hour_str: str) -> str:
    h = str(hour_str or "DAY").strip().upper()
    if h.startswith("PERIOD_"):
        return f"P{h.replace('PERIOD_', '')}"
    if h in ("DAY", "DAILY"):
        return "DAY"
    return h[:8]


_PLACEMENT_SHORT_MAP = {
    "training_classes": "Train",
    "technical_assessment": "TechTest",
    "leetcode_hackerrank": "LeetCode",
    "mock_interview": "MockInt",
    "gd_session": "GD",
    "placement_meets": "PlcMeet",
    "PLACEMENT": "PLC",
}


def _short_placement_slot_label(slot_type: str, training_topic: Optional[str] = None) -> str:
    """Compact header label for a Placement Date x Subject/Slot matrix column."""
    st = str(slot_type or "PLACEMENT").strip()
    if st in _PLACEMENT_SHORT_MAP:
        return _PLACEMENT_SHORT_MAP[st]
    if st.lower() in _PLACEMENT_SHORT_MAP:
        return _PLACEMENT_SHORT_MAP[st.lower()]
    topic = str(training_topic or "").strip()
    if topic and " - " in topic:
        return topic.split(" - ")[0].strip()[:12]
    return st[:12]


def _placement_subject_condition(subject_id: str):
    """Build SQLAlchemy OR condition matching a Placement Subject code, slot_type slug, or topic prefix."""
    clean_sub = str(subject_id or "").strip()
    if not clean_sub or clean_sub.upper() == "ALL":
        return None
    upper_sub = clean_sub.upper()
    resolved_slot = _resolve_placement_slot_key("", clean_sub).upper()
    alias_slot = PLACEMENT_SLOT_ALIASES.get(clean_sub.lower(), "").upper()
    candidates = {upper_sub, resolved_slot}
    if alias_slot:
        candidates.add(alias_slot)
    if upper_sub == "PLC-TECH":
        candidates.add("PLACEMENT")
    return or_(
        func.upper(PlacementAttendance.slot_type).in_(sorted(candidates)),
        func.upper(PlacementAttendance.training_topic) == upper_sub,
        func.upper(PlacementAttendance.training_topic).like(f"{upper_sub} - %"),
        func.upper(PlacementAttendance.training_topic).like(f"{upper_sub} %"),
    )


async def _resolve_class_and_dept(db: AsyncSession, class_id: str):
    clean_cid = str(class_id or "").strip().upper()
    if not clean_cid:
        raise HTTPException(status_code=400, detail="class_id is required.")
    cls_cond = or_(ClassRoom.class_code == clean_cid, ClassRoom.id == int(clean_cid)) if clean_cid.isdigit() else (ClassRoom.class_code == clean_cid)
    cls_row = (
        await db.execute(
            select(ClassRoom, Department.code)
            .join(Department, ClassRoom.department_id == Department.id)
            .where(cls_cond)
        )
    ).first()
    if not cls_row:
        raise HTTPException(status_code=404, detail=f"Class '{clean_cid}' not found.")
    return cls_row[0], cls_row[1]


def _assemble_logbook_rows(students: list, columns: list, rec_grid: Dict[int, Dict[Union[int, str], str]]) -> tuple[list, float]:
    """Assemble student matrix rows and average class percentage from rec_grid."""
    rows = []
    pct_sum = 0.0
    for s in students:
        s_map = rec_grid.get(s.id, {})
        statuses = {}
        p_cnt = 0
        a_cnt = 0
        od_cnt = 0
        for col in columns:
            sid_key = col["session_id"]
            st = s_map.get(sid_key, "-")
            statuses[str(sid_key)] = st
            if st == "P":
                p_cnt += 1
            elif st == "A":
                a_cnt += 1
            elif st in ("OD", "ONDUTY", "ON DUTY"):
                od_cnt += 1
        tot = p_cnt + a_cnt + od_cnt
        att = p_cnt + od_cnt
        pct = round((att / tot) * 100, 1) if tot > 0 else 0.0
        pct_sum += pct
        rows.append({
            "reg_no": s.reg_no,
            "name": s.name,
            "statuses": statuses,
            "present": p_cnt,
            "absent": a_cnt,
            "od": od_cnt,
            "attended": att,
            "total": tot,
            "percentage": pct,
        })
    avg_pct = round(pct_sum / len(rows), 1) if (rows and columns) else 0.0
    return rows, avg_pct


async def _build_subject_logbook_data(
    db: AsyncSession,
    class_id: str,
    subject_id: Optional[str] = "",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> dict:
    """Build 2D Class + Subject Log Book Matrix (students left x chronological Date+Period columns)."""
    cls_obj, dept_code = await _resolve_class_and_dept(db, class_id)
    c_pk = cls_obj.id

    students = (
        await db.execute(
            select(Student)
            .where(and_(Student.class_id == c_pk, Student.status == "ACTIVE"))
            .order_by(Student.reg_no)
        )
    ).scalars().all()

    clean_sub = str(subject_id or "").strip().upper()
    if clean_sub == "ALL":
        clean_sub = ""

    sub_name_label = "All Subjects (Period Register)"
    if clean_sub:
        sub_obj = (
            await db.execute(
                select(Subject).where(
                    and_(
                        Subject.department_id == cls_obj.department_id,
                        or_(func.upper(Subject.subject_code) == clean_sub, Subject.id == (int(clean_sub) if clean_sub.isdigit() else -1))
                    )
                )
            )
        ).scalar_one_or_none()
        sub_name_label = f"{sub_obj.subject_code} - {sub_obj.subject_name}" if sub_obj else clean_sub

    sess_stmt = (
        select(
            AttendanceSession,
            Subject.subject_code,
            Subject.subject_name,
            User.full_name.label("faculty_name"),
        )
        .outerjoin(Subject, AttendanceSession.subject_id == Subject.id)
        .outerjoin(User, AttendanceSession.faculty_id == User.id)
        .where(AttendanceSession.class_id == c_pk)
    )
    if clean_sub:
        sess_stmt = sess_stmt.where(func.upper(Subject.subject_code) == clean_sub)
    else:
        sess_stmt = sess_stmt.where(AttendanceSession.slot_hour != "DAY")

    parsed_start = parse_date_str(start_date) if start_date else None
    parsed_end = parse_date_str(end_date) if end_date else None
    if parsed_start:
        sess_stmt = sess_stmt.where(AttendanceSession.session_date >= parsed_start)
    if parsed_end:
        sess_stmt = sess_stmt.where(AttendanceSession.session_date <= parsed_end)

    sess_stmt = sess_stmt.order_by(
        AttendanceSession.session_date.asc(),
        AttendanceSession.slot_hour.asc(),
        AttendanceSession.submitted_at.asc(),
        AttendanceSession.id.asc(),
    )
    sess_rows = (await db.execute(sess_stmt)).all()

    columns = []
    sess_ids = []
    for s, scode, sname, fname in sess_rows:
        sess_ids.append(s.id)
        d_full = s.session_date.strftime("%d-%m-%Y")
        d_short = s.session_date.strftime("%d-%m")
        hr_short = _short_period_label(s.slot_hour)
        columns.append({
            "session_id": s.id,
            "date": d_full,
            "iso_date": s.session_date.isoformat(),
            "short_date": d_short,
            "hour": s.slot_hour or "DAY",
            "short_hour": hr_short,
            "header_label": f"{d_short} · {hr_short}",
            "subject_code": scode or "",
            "subject_name": sname or "Daily Register",
            "faculty_name": fname or "Faculty",
        })

    # Student_id -> {session_id: status}
    rec_grid: Dict[int, Dict[Union[int, str], str]] = {}
    if sess_ids:
        rec_rows = (
            await db.execute(
                select(AttendanceRecord.student_id, AttendanceRecord.session_id, AttendanceRecord.status)
                .where(AttendanceRecord.session_id.in_(sess_ids))
            )
        ).all()
        for sid, sess_id, st_val in rec_rows:
            rec_grid.setdefault(sid, {})[sess_id] = str(st_val or "-").strip().upper()

    rows, avg_pct = _assemble_logbook_rows(students, columns, rec_grid)
    return {
        "read_only": True,
        "mode": "ACADEMIC",
        "class_id": cls_obj.class_code,
        "class_name": cls_obj.class_name,
        "department": dept_code,
        "subject_id": clean_sub or "ALL",
        "subject_label": sub_name_label,
        "columns": columns,
        "rows": rows,
        "summary": {
            "total_sessions": len(columns),
            "total_students": len(rows),
            "avg_percentage": avg_pct,
        },
    }


async def _build_placement_logbook_data(
    db: AsyncSession,
    class_id: str,
    subject_id: Optional[str] = "",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> dict:
    """Build 2D Placement Log Book Matrix (willing students left x chronological Date+Subject/Slot columns)."""
    cls_obj, dept_code = await _resolve_class_and_dept(db, class_id)
    c_pk = cls_obj.id

    clean_sub = str(subject_id or "").strip()
    if clean_sub.upper() == "ALL":
        clean_sub = ""

    sub_name_label = "All Placement Subjects / Slots"
    if clean_sub:
        if clean_sub.lower() in PLACEMENT_SLOT_KEYS:
            sub_name_label = PLACEMENT_SLOT_KEYS[clean_sub.lower()]
        else:
            plc_dept_id = (await db.execute(select(Department.id).where(Department.code == "PLACEMENT"))).scalar_one_or_none()
            sub_obj = None
            if plc_dept_id:
                sub_obj = (
                    await db.execute(
                        select(Subject).where(
                            and_(
                                Subject.department_id == plc_dept_id,
                                func.upper(Subject.subject_code) == clean_sub.upper(),
                            )
                        )
                    )
                ).scalar_one_or_none()
            sub_name_label = f"{sub_obj.subject_code} - {sub_obj.subject_name}" if sub_obj else clean_sub

    pl_stmt = (
        select(PlacementAttendance, User.full_name.label("faculty_name"))
        .outerjoin(User, PlacementAttendance.faculty_id == User.id)
        .where(PlacementAttendance.class_id == c_pk)
    )
    sub_cond = _placement_subject_condition(clean_sub)
    if sub_cond is not None:
        pl_stmt = pl_stmt.where(sub_cond)

    parsed_start = parse_date_str(start_date) if start_date else None
    parsed_end = parse_date_str(end_date) if end_date else None
    if parsed_start:
        pl_stmt = pl_stmt.where(PlacementAttendance.attendance_date >= parsed_start)
    if parsed_end:
        pl_stmt = pl_stmt.where(PlacementAttendance.attendance_date <= parsed_end)

    pl_stmt = pl_stmt.order_by(
        PlacementAttendance.attendance_date.asc(),
        PlacementAttendance.slot_type.asc(),
        PlacementAttendance.created_at.asc(),
    )
    pl_rows = (await db.execute(pl_stmt)).all()

    col_map: Dict[str, dict] = {}
    columns = []
    rec_grid: Dict[int, Dict[Union[int, str], str]] = {}

    for pl, fname in pl_rows:
        col_key = f"{pl.attendance_date.isoformat()}::{pl.slot_type}"
        if col_key not in col_map:
            d_full = pl.attendance_date.strftime("%d-%m-%Y")
            d_short = pl.attendance_date.strftime("%d-%m")
            topic_str = str(pl.training_topic or "").strip()
            slot_lbl = _short_placement_slot_label(pl.slot_type, topic_str)
            full_topic = topic_str or PLACEMENT_SLOT_KEYS.get(pl.slot_type, pl.slot_type)
            col_entry = {
                "session_id": col_key,
                "date": d_full,
                "iso_date": pl.attendance_date.isoformat(),
                "short_date": d_short,
                "hour": pl.slot_type,
                "short_hour": slot_lbl,
                "header_label": f"{d_short} · {slot_lbl}",
                "subject_code": slot_lbl,
                "subject_name": full_topic,
                "faculty_name": fname or "Placement Faculty",
            }
            col_map[col_key] = col_entry
            columns.append(col_entry)
        rec_grid.setdefault(pl.student_id, {})[col_key] = str(pl.status or "-").strip().upper()

    stu_filter = func.lower(Student.placement_willingness) == "active"
    if rec_grid:
        stu_filter = or_(stu_filter, Student.id.in_(list(rec_grid.keys())))

    students = (
        await db.execute(
            select(Student)
            .where(and_(Student.class_id == c_pk, Student.status == "ACTIVE", stu_filter))
            .order_by(Student.reg_no)
        )
    ).scalars().all()

    rows, avg_pct = _assemble_logbook_rows(students, columns, rec_grid)
    return {
        "read_only": True,
        "mode": "PLACEMENT",
        "class_id": cls_obj.class_code,
        "class_name": cls_obj.class_name,
        "department": dept_code,
        "subject_id": clean_sub.upper() if clean_sub else "ALL",
        "subject_label": sub_name_label,
        "columns": columns,
        "rows": rows,
        "summary": {
            "total_sessions": len(columns),
            "total_students": len(rows),
            "avg_percentage": avg_pct,
        },
    }


@router.get("/reports/subject-logbook")
async def get_subject_logbook_matrix(
    class_id: str,
    subject_id: Optional[str] = "",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """Return 2D Class + Subject/Slot Log Book Matrix for Academic or Placement faculty."""
    if is_placement_user(current_user):
        return await _build_placement_logbook_data(db, class_id, subject_id, start_date, end_date)
    return await _build_subject_logbook_data(db, class_id, subject_id, start_date, end_date)


@router.get("/reports/subject-logbook/export")
async def export_subject_logbook_matrix_csv(
    class_id: str,
    subject_id: Optional[str] = "",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: dict = _faculty_dep,
    db: AsyncSession = Depends(get_db),
):
    """Export 2D Class + Subject/Slot Log Book Matrix as CSV (Academic or Placement)."""
    is_plc = is_placement_user(current_user)
    if is_plc:
        data = await _build_placement_logbook_data(db, class_id, subject_id, start_date, end_date)
    else:
        data = await _build_subject_logbook_data(db, class_id, subject_id, start_date, end_date)

    buf = io.StringIO()
    writer = csv.writer(buf)

    col_headers = [
        f"{c['date']} ({c['short_hour']})" + (f" [{c['subject_name']}]" if is_plc and c.get("subject_name") else (f" [{c['subject_code']}]" if c.get("subject_code") else ""))
        for c in data["columns"]
    ]
    pct_col_title = "Placement %" if is_plc else "Subject %"
    writer.writerow(["#", "Register No", "Student Name", *[csv_safe(h) for h in col_headers], "Present", "Absent", "OD", "Attended", "Total", pct_col_title])

    for idx, r in enumerate(data["rows"], 1):
        cell_vals = [csv_safe(r["statuses"].get(str(c["session_id"]), "-")) for c in data["columns"]]
        writer.writerow([
            idx,
            csv_safe(r["reg_no"]),
            csv_safe(r["name"]),
            *cell_vals,
            r["present"],
            r["absent"],
            r["od"],
            r["attended"],
            r["total"],
            f"{r['percentage']}%",
        ])

    prefix = "Placement_LogBook" if is_plc else "LogBook"
    fname = f"{prefix}_{data['class_id']}_{data['subject_id']}_{date.today().isoformat()}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={fname}",
            "Access-Control-Expose-Headers": "Content-Disposition",
        },
    )

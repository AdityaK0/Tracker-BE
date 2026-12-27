from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from users.dependencies import get_current_user
from utils.exceptions import AppException
from .schema import (
    TrackerCreate, TrackerUpdate, TrackerStructureUpdate, TrackerSummary, TrackerDetail,
    ProgressUpdate, ProgressResponse,
)
from .service import TrackerService
from .analytics_service import TrackerAnalyticsService
from .models import TrackerStatus

trackers_router = APIRouter(prefix="/trackers", tags=["Trackers"])


class DayNoteBody(BaseModel):
    content: str = ""


@trackers_router.get("", response_model=list[TrackerSummary])
def list_trackers(
    status: TrackerStatus | None = Query(None),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    svc = TrackerService(db)
    svc.repo.sync_statuses()
    return svc.list_trackers(current_user.id, status=status)


@trackers_router.post("", response_model=TrackerDetail, status_code=201)
def create_tracker(data: TrackerCreate, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    svc = TrackerService(db)
    tracker = svc.create(current_user.id, data)
    return svc.get_detail(tracker.id, current_user.id)


@trackers_router.get("/{tracker_id}", response_model=TrackerDetail)
def get_tracker(tracker_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    return TrackerService(db).get_detail(tracker_id, current_user.id)


@trackers_router.get("/{tracker_id}/insights")
def get_tracker_insights(tracker_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    """Chart-ready analytics: daily series, weekly and weekday patterns, per-habit stats, streaks, highlights."""
    return TrackerAnalyticsService(db).load(tracker_id, current_user.id).insights()


@trackers_router.patch("/{tracker_id}", response_model=TrackerDetail)
def update_tracker(tracker_id: int, data: TrackerUpdate, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    svc = TrackerService(db)
    svc.update(tracker_id, current_user.id, data)
    return svc.get_detail(tracker_id, current_user.id)


@trackers_router.put("/{tracker_id}/structure", response_model=TrackerDetail)
def update_tracker_structure(
    tracker_id: int,
    data: TrackerStructureUpdate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Edit the tracker's setup: name, description, duration/start date and its habit columns.

    `habits` is the full ordered list after the edit. Items with a `habit_id` are kept
    (renamed/reordered), items without one are added from today, and omitted habits are removed.
    """
    svc = TrackerService(db)
    svc.revise_structure(tracker_id, current_user.id, data)
    return svc.get_detail(tracker_id, current_user.id)


@trackers_router.delete("/{tracker_id}", status_code=204)
def delete_tracker(tracker_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    TrackerService(db).delete(tracker_id, current_user.id)


@trackers_router.patch("/{tracker_id}/pin", response_model=TrackerDetail)
def toggle_pin(tracker_id: int, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    svc = TrackerService(db)
    tracker = svc.repo.get_by_id(tracker_id, current_user.id)
    if not tracker:
        raise AppException("Tracker not found", status_code=404, error_code="TRACKER_NOT_FOUND")
    tracker.is_pinned = not tracker.is_pinned
    svc.repo.update(tracker)
    return svc.get_detail(tracker_id, current_user.id)


@trackers_router.patch("/{tracker_id}/progress", response_model=ProgressResponse)
def update_progress(
    tracker_id: int,
    data: ProgressUpdate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    progress = TrackerService(db).update_progress(
        tracker_id, current_user.id, data.day_index, data.habit_id, completed=data.completed, value=data.value,
    )
    return ProgressResponse(
        day_index=progress.day_index, habit_id=progress.habit_id, completed=progress.completed, value=progress.value,
    )


@trackers_router.put("/{tracker_id}/notes/{day_index}", response_model=TrackerDetail)
def upsert_day_note(
    tracker_id: int,
    day_index: int,
    body: DayNoteBody,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    svc = TrackerService(db)
    tracker = svc.repo.set_day_note(tracker_id, current_user.id, day_index, body.content)
    if not tracker:
        raise AppException("Tracker not found", status_code=404, error_code="TRACKER_NOT_FOUND")
    return svc.get_detail(tracker_id, current_user.id)

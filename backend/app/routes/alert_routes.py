import asyncio

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.database import SessionLocal, get_db
from app.core.security import get_current_user, get_user_from_token
from app.core.permissions import can_view_nearby_alerts, has_rescuer_privileges
from app.schemas.alert_schema import (
    AlertCreate,
    AlertUpdate,
    AdminAlertAssignment,
    AlertResponse,
    AlertHistoryResponse,
    RescuerAlertStatusUpdate,
    RescuerDashboardStats
)
from app.services.alert_service import AlertService
from app.services.crypto_service import is_rescue_role, normalize_role
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.services.websocket_manager import websocket_manager

router = APIRouter(
    prefix="/alerts",
    tags=["Alerts"]
)

WEBSOCKET_AUTH_CHECK_SECONDS = 60


def _authenticate_websocket_user(token: str, role: str):
    with SessionLocal() as db:
        current_user = get_user_from_token(token, db)
        if not current_user:
            return None

        if role == "admin":
            if current_user["role"] != "admin":
                return None
            return current_user["id"]

        if role == "user":
            current_role = normalize_role(current_user["role"])
            if current_role not in {
                "user", "rescuer", "admin", "operator"
            }:
                return None
            if is_rescue_role(current_role) and not has_rescuer_privileges(current_user):
                return None
            return current_user["id"]

        if not has_rescuer_privileges(current_user):
            return None
        return current_user["id"]


def _load_initial_alerts(role: str, user_id: str, token: str | None = None):
    with SessionLocal() as db:
        if role == "admin":
            return AlertService.get_active_alerts_for_admin(db)
        if role == "user":
            current_user = get_user_from_token(token, db)
            if not current_user or current_user["id"] != user_id:
                return None
            return AlertService.get_alerts(db, current_user, limit=500)
        return AlertService.get_assigned_alerts_for_rescuer(db, user_id)


async def _receive_while_authorized(websocket: WebSocket, token: str, role: str, user_id: str):
    loop = asyncio.get_running_loop()
    next_check = loop.time() + WEBSOCKET_AUTH_CHECK_SECONDS
    while True:
        timed_out = False
        try:
            await asyncio.wait_for(
                websocket.receive_text(), timeout=max(0, next_check - loop.time())
            )
        except asyncio.TimeoutError:
            timed_out = True

        if timed_out or loop.time() >= next_check:
            authorized_id = await run_in_threadpool(
                _authenticate_websocket_user, token, role
            )
            if authorized_id != user_id:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return
            next_check = loop.time() + WEBSOCKET_AUTH_CHECK_SECONDS


@router.post("/", response_model=AlertResponse)
def create_alert(
    alert: AlertCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):

    created_alert = AlertService.create_alert(
        db,
        alert,
        current_user
    )

    # Le broadcast WebSocket et le geocodage inverse partent apres la reponse :
    # la creation HTTP reste limitee au commit SQL et ne depend pas des admins connectes.
    admin_alert = {
        **created_alert,
        "recipient_keys": [
            {
                "recipient_user_id": str(key.recipient_user_id),
                "encrypted_key": key.encrypted_key,
                "key_encryption_algorithm": key.key_encryption_algorithm,
            }
            for key in alert.recipient_keys
        ],
    }
    background_tasks.add_task(
        websocket_manager.notify_admins_new_alert,
        admin_alert
    )
    for index, recipient_key in enumerate(alert.recipient_keys):
        recipient_id = str(recipient_key.recipient_user_id)
        recipient_alert = {
            **created_alert,
            "recipient_keys": [admin_alert["recipient_keys"][index]],
        }
        background_tasks.add_task(
            websocket_manager.notify_user,
            recipient_id,
            {
                "type": "new_alert",
                "data": recipient_alert
            }
        )
    background_tasks.add_task(
        AlertService.resolve_alert_address,
        created_alert["id"]
    )

    return created_alert


@router.websocket("/ws/admin")
async def admin_alerts_websocket(
    websocket: WebSocket,
    token: str = Query(...)
):
    user_id = await run_in_threadpool(
        _authenticate_websocket_user, token, "admin"
    )
    if user_id is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        await websocket_manager.connect_admin(websocket)
        initial_alerts = await run_in_threadpool(_load_initial_alerts, "admin", user_id)
        initial_sent = await websocket_manager.send_initial_alerts(
            websocket,
            initial_alerts
        )

        if not initial_sent:
            return

        await _receive_while_authorized(websocket, token, "admin", user_id)
    except (RuntimeError, WebSocketDisconnect):
        pass
    finally:
        websocket_manager.disconnect_admin(websocket)


@router.websocket("/ws/user")
async def user_alerts_websocket(
    websocket: WebSocket,
    token: str = Query(...)
):
    user_id = await run_in_threadpool(_authenticate_websocket_user, token, "user")
    if user_id is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        await websocket_manager.connect_user(user_id, websocket)
        initial_alerts = await run_in_threadpool(
            _load_initial_alerts, "user", user_id, token
        )
        if initial_alerts is None:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        initial_sent = await websocket_manager.send_to_user(
            user_id, websocket, {"type": "initial_alerts", "data": initial_alerts}
        )
        if not initial_sent:
            return

        await _receive_while_authorized(websocket, token, "user", user_id)
    except (RuntimeError, WebSocketDisconnect):
        pass
    finally:
        websocket_manager.disconnect_user(user_id, websocket)


@router.websocket("/ws")
async def legacy_admin_alerts_websocket(
    websocket: WebSocket,
    token: str = Query(...)
):
    await admin_alerts_websocket(websocket, token)



@router.get("/")
def get_alerts(
    skip: int = Query(0, ge=0),
    limit: int | None = Query(None, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):

    return AlertService.get_alerts(
        db,
        current_user,
        skip,
        limit
    )


@router.put("/{alert_id}")
def update_alert(
    alert_id: str,
    payload: AlertUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):

    updated_alert = AlertService.update_alert(
        db,
        alert_id,
        payload,
        current_user
    )

    if updated_alert.get("assigned_to"):
        background_tasks.add_task(
            websocket_manager.notify_user,
            updated_alert["assigned_to"],
            {
                "type": "alert_updated",
                "data": updated_alert
            }
        )
        # Also notify rescuer if assigned
        background_tasks.add_task(
            websocket_manager.notify_rescuer_alert_assigned,
            updated_alert["assigned_to"],
            updated_alert
        )

    background_tasks.add_task(
        websocket_manager.broadcast_to_admins,
        {
            "type": "alert_updated",
            "data": updated_alert
        }
    )

    return updated_alert


@router.put("/{alert_id}/assign", response_model=AlertResponse)
def assign_alert_by_admin(
    alert_id: str,
    payload: AdminAlertAssignment,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    """Affecte une alerte à un secouriste choisi par un admin/opérateur."""
    assigned_alert = AlertService.assign_alert(db, alert_id, payload, current_user)

    background_tasks.add_task(
        websocket_manager.notify_rescuer_alert_assigned,
        assigned_alert["assigned_to"],
        assigned_alert
    )
    background_tasks.add_task(
        websocket_manager.broadcast_to_admins,
        {"type": "alert_assigned", "data": assigned_alert}
    )
    return assigned_alert


@router.put("/{alert_id}/claim", response_model=AlertResponse)
def claim_alert_by_rescuer(
    alert_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    """Permet à un secouriste de s'assigner une alerte disponible."""
    claimed_alert = AlertService.claim_alert(db, alert_id, current_user)

    background_tasks.add_task(
        websocket_manager.notify_rescuer_alert_assigned,
        claimed_alert["assigned_to"],
        claimed_alert
    )
    background_tasks.add_task(
        websocket_manager.broadcast_to_admins,
        {"type": "alert_claimed", "data": claimed_alert}
    )
    return claimed_alert


@router.get("/{alert_id}/history", response_model=list[AlertHistoryResponse])
def get_alert_history(
    alert_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    return AlertService.get_alert_history(
        db,
        alert_id,
        current_user
    )


@router.get("/nearby/")
def nearby_alerts(
    latitude: float = Query(..., ge=-90, le=90),
    longitude: float = Query(..., ge=-180, le=180),
    radius_meters: float = Query(1000, ge=1, le=100000),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not can_view_nearby_alerts(current_user):
        return []

    return AlertService.nearby_alerts(
        db,
        latitude,
        longitude,
        radius_meters
    )


@router.websocket("/ws/rescuer")
async def rescuer_alerts_websocket(
    websocket: WebSocket,
    token: str = Query(...)
):
    rescuer_id = await run_in_threadpool(
        _authenticate_websocket_user, token, "rescuer"
    )
    if rescuer_id is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        await websocket_manager.connect_rescuer(rescuer_id, websocket)
        initial_alerts = await run_in_threadpool(
            _load_initial_alerts, "rescuer", rescuer_id
        )
        initial_sent = await websocket_manager.send_initial_alerts_to_rescuer(
            websocket,
            initial_alerts
        )

        if not initial_sent:
            return

        await _receive_while_authorized(websocket, token, "rescuer", rescuer_id)
    except (RuntimeError, WebSocketDisconnect):
        pass
    finally:
        websocket_manager.disconnect_rescuer(rescuer_id, websocket)


# Rescuer-specific routes

@router.get("/rescuer/assigned")
def get_assigned_alerts(
    status: str = Query(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not has_rescuer_privileges(current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    return AlertService.get_assigned_alerts_for_rescuer(
        db,
        current_user["id"],
        status
    )


@router.put("/{alert_id}/accept")
def accept_alert(
    alert_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not has_rescuer_privileges(current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    return AlertService.accept_alert(db, alert_id, current_user)


@router.put("/{alert_id}/start")
def start_intervention(
    alert_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not has_rescuer_privileges(current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    return AlertService.start_intervention(db, alert_id, current_user)


@router.put("/{alert_id}/resolve")
def resolve_alert(
    alert_id: str,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not has_rescuer_privileges(current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    return AlertService.resolve_alert_by_rescuer(db, alert_id, current_user)


@router.get("/rescuer/dashboard/stats")
def get_rescuer_dashboard_stats(
    latitude: float = Query(None, ge=-90, le=90),
    longitude: float = Query(None, ge=-180, le=180),
    radius_meters: float = Query(5000, ge=1, le=100000),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    if not has_rescuer_privileges(current_user):
        raise HTTPException(status_code=403, detail="Access denied")

    return AlertService.get_rescuer_dashboard_stats(
        db,
        current_user["id"],
        latitude,
        longitude,
        radius_meters
    )

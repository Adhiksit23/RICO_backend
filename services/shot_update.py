"""
PLC shot IoT sync — auth + fetch + upsert into rico.part / operating_parameter.
Credentials and base URLs come from services.config (env).
"""
from __future__ import annotations

import json
import logging
from collections import OrderedDict
from hashlib import sha256
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode

import psycopg2
import requests

from services.config import (
    DB_CONFIG,
    IOT_AUTH_TIMEOUT,
    IOT_DATA_BASE_URL,
    IOT_DATA_TIMEOUT,
    IOT_MACHINE_IP,
    IOT_SHOT_OVERLAP_SECONDS,
    IOT_SHOT_PASSWORD,
    IOT_SHOT_USERNAME,
    IOT_AUTH_PATH_SHOT
)
from services.history_scan import IncompleteScan, scan_windows
from services.predict_monitor_outbox import enqueue_in_transaction

logger = logging.getLogger(__name__)


TOKEN_JSON_PATH = "token"

DIE_LIST = ["S14", "S16", "S17", "S18"]

SHIFT_CODE = "all"
LIMIT = "100"
SHOT_RESULT = "all"
PRODUCTION_DAY_OFFSET = timedelta(hours=6)

STATE_FILE = Path(__file__).resolve().parent.parent / "data" / "shot_sync_state.json"
IST = timezone(timedelta(hours=5, minutes=30))
# A speed-up for the overlap only. SQL remains idempotent after cache loss.
_committed_snapshots = OrderedDict()


def _save_position(field, stamp):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps({field: stamp.isoformat()}), encoding='utf-8')
    tmp.replace(STATE_FILE)


def _scan_position(now):
    try:
        state = json.loads(STATE_FILE.read_text(encoding='utf-8'))
    except FileNotFoundError:
        anchor = now
    else:
        for field in ('completed_through', 'resume_from'):
            if field in state:
                stamp = datetime.fromisoformat(state[field])
                if stamp.tzinfo is None or stamp > now:
                    raise ValueError('invalid shot sync timestamp')
                return stamp.astimezone(IST), field == 'completed_through'
        if 'last_synced_shot_key' not in state:
            raise ValueError('unrecognized shot sync state')
        # The old key has no year. Replay the day the old poll last saved it.
        anchor = min(now, datetime.fromtimestamp(STATE_FILE.stat().st_mtime, IST))
    start = anchor.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(seconds=IOT_SHOT_OVERLAP_SECONDS)
    _save_position('resume_from', start)  # pin first-run boundary across outages
    return start, False

names_UOM = {
    'accel_point': 'mm',
    'biscuit_thickness': 'mm',
    'clamp_force_pct': '%',
    'clamp_tonnage': 'Mn',
    'curing_time': 'sec',
    'deaccel_point': 'mm',
    'die_open_core_out_time': 'sec',
    'die_close_core_in_time': 'sec',
    'ejector_time': 'sec',
    'extract_time': 'sec',
    'furnace_metal_temp': 'C',
    'intensification_time': 'msec',
    'intensification_acc_pressure': 'mPa',
    'metal_pressure': 'mPa',
    'pouring_time': 'sec',
    'shot_acc_pressure': 'Mpa',
    'shot_fwd_time': 'sec',
    'spray_time': 'sec',
    'v1_speed': 'm/sec',
    'v2_speed': 'm/sec',
    'v3_speed': 'm/sec',
    'v4_speed': 'm/sec',
    'cycle_time': 'sec',
    'jet_cooling_pressure': '',
    'vacuum_pressure': '',
    'cooling_water_mov': '',
    'cooling_water_sta': '',
    'fixed_die_temp_f1': '',
    'fixed_die_temp_f2': '',
    'moving_die_temp_m1': '',
    'moving_die_temp_m2': '',
    'slide_temp_s1': '',
}

PARAM_LIST = [
    "cycle_time",
    "die_close_core_in_time",
    "pouring_time",
    "shot_fwd_time",
    "curing_time",
    "die_open_core_out_time",
    "ejector_time",
    "extract_time",
    "spray_time",
    "v1_speed",
    "v2_speed",
    "v3_speed",
    "v4_speed",
    "accel_point",
    "deaccel_point",
    "intensification_time",
    "metal_pressure",
    "biscuit_thickness",
    "clamp_force_pct",
    "clamp_tonnage",
    "shot_acc_pressure",
    "intensification_acc_pressure",
    "furnace_metal_temp",
    "jet_cooling_pressure",
    "vacuum_pressure",
    "cooling_water_mov",
    "cooling_water_sta",
    "fixed_die_temp_f1",
    "fixed_die_temp_f2",
    "moving_die_temp_m1",
    "moving_die_temp_m2",
    "slide_temp_s1",
]

def update_date_path_shot(start, end, page) -> str:
    query = urlencode(
        {
            "ip": IOT_MACHINE_IP,
            "from": start.strftime('%Y-%m-%dT%H:%M:%S'),
            "to": end.strftime('%Y-%m-%dT%H:%M:%S'),
            "limit": LIMIT,
            "page": page,
            "shift": SHIFT_CODE,
            "shotResult": SHOT_RESULT,
        }
    )
    return f"/plc-monitor/readings/history?{query}"


def get_auth_token_shot() -> str:
    """POST credentials, return Bearer token string."""
    if not IOT_SHOT_USERNAME or not IOT_SHOT_PASSWORD:
        raise ValueError(
            "IOT_USERNAME / IOT_PASSWORD are not set. Add them to the backend .env file."
        )

    url = f"{IOT_DATA_BASE_URL}{IOT_AUTH_PATH_SHOT}"
    payload = {"username": IOT_SHOT_USERNAME, "password": IOT_SHOT_PASSWORD}

    resp = requests.post(url, json=payload, timeout=IOT_AUTH_TIMEOUT)
    resp.raise_for_status()
    body = resp.json()

    token = body['data']
    for key in TOKEN_JSON_PATH.split("."):
        token = token[key]

    if not isinstance(token, str):
        raise ValueError(f"Expected a string token at '{TOKEN_JSON_PATH}', got: {token!r}")
    return token


def get_iot_data_shot(token: str, *, trigger='scheduler', now=None) -> list[tuple[str, str]]:
    """Checkpoint completed time windows, never individual shot IDs."""
    end = (now or datetime.now(IST)).astimezone(IST).replace(microsecond=0)
    position, completed = _scan_position(end)
    checkpoint = position if completed else None
    start = position - timedelta(seconds=IOT_SHOT_OVERLAP_SECONDS) if completed else position
    headers = {"Authorization": f"Bearer {token}"}

    def fetch_page(lo, hi, page):
        page_path = update_date_path_shot(lo, hi, page)
        resp = requests.get(
            f"{IOT_DATA_BASE_URL}{page_path}",
            headers=headers,
            timeout=IOT_DATA_TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()

    saved = []
    try:
        while start < end:
            hi = min(start + timedelta(hours=6), end)
            for through, rows in scan_windows(start, hi, fetch_page, 'data'):
                for page, row in reversed(rows):
                    try:
                        result = process_data_shot(row, trigger=trigger)
                    except Exception as exc:
                        raise IncompleteScan(start, through, page, str(exc)) from exc
                    if result:
                        saved.append(result)
                if checkpoint is None or through > checkpoint:
                    try:
                        _save_position('completed_through', through)
                    except OSError as exc:
                        raise IncompleteScan(start, through, None, f'checkpoint write failed: {exc}') from exc
                    checkpoint = through
                start = through
    except IncompleteScan as exc:
        exc.checkpoint = checkpoint.isoformat() if checkpoint else None
        exc.saved = len(saved)
        raise
    return saved


def date_processing(raw_date: str) -> datetime:
    naive = datetime.fromisoformat(raw_date.replace("Z", ""))
    ist = timezone(timedelta(hours=5, minutes=30))
    return naive.replace(tzinfo=ist)


def derive_production_date(row: dict, date_ist: datetime) -> date:
    return (date_ist - PRODUCTION_DAY_OFFSET).date()


def build_part_id(row: dict) -> str:
    fields = ("shot_month", "shot_day", "shot_hour", "shot_minute")
    prefix = "".join(str(row[field]).zfill(2) for field in fields)
    machine_digit = (row.get("machine_name") or "")[-1:]
    return f"{prefix}{machine_digit}{int(row['shot_number']):04d}"


def process_data_shot(data: dict, *, trigger='scheduler') -> Optional[tuple[str, str]]:
    """Upsert the shot part; return ``(id_die, id_part)`` when a part was saved."""
    id_die = data["die_name"]
    logger.info("[shot_update] die_name=%s", id_die)
    if id_die not in DIE_LIST:
        return None

    machine_id = data["machine_name"]
    if machine_id[-1:] != "2":
        logger.info("[shot_update] Skipping machine %s (not UBE 850T-02)", machine_id)
        return None

    part_id = build_part_id(data)
    digest = sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode()).digest()
    if _committed_snapshots.get(part_id) == digest:
        return None
    shot_number = int(data["shot_number"])
    date_ist = date_processing(data["recorded_at"])
    production_date = derive_production_date(data, date_ist)
    logger.info(
        "[shot_update] part_id=%s shot_number=%s production_date=%s",
        part_id, shot_number, production_date,
    )

    conn = psycopg2.connect(**DB_CONFIG)
    try:
        cur = conn.cursor()
        cur.execute("SELECT id_client FROM client WHERE name = %s", ("Suzuki",))
        client_row = cur.fetchone()
        if not client_row:
            raise RuntimeError("Client 'Suzuki' not found in rico.client")
        id_client = client_row[0]

        cur.execute("SELECT id_machine FROM machine WHERE id_client = %s", ("1",))
        machine_row = cur.fetchone()
        if not machine_row:
            raise RuntimeError("No machine found for id_client=1")
        id_machine = machine_row[0]

        cur.execute(
            """
            INSERT INTO part (
                id_part, id_die, id_client, id_machine,
                manufactored_on, created_at, enabled, shot_number, production_date, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id_part) DO UPDATE SET
                id_die = EXCLUDED.id_die,
                id_client = EXCLUDED.id_client,
                id_machine = EXCLUDED.id_machine,
                manufactored_on = EXCLUDED.manufactored_on,
                enabled = TRUE,
                shot_number = EXCLUDED.shot_number,
                production_date = EXCLUDED.production_date
            WHERE (part.id_die, part.id_client, part.id_machine, part.manufactored_on,
                   part.enabled, part.shot_number, part.production_date)
                IS DISTINCT FROM (EXCLUDED.id_die, EXCLUDED.id_client, EXCLUDED.id_machine,
                   EXCLUDED.manufactored_on, TRUE, EXCLUDED.shot_number, EXCLUDED.production_date)
            """,
            (
                part_id,
                id_die,
                id_client,
                id_machine,
                date_ist,
                datetime.now(),
                True,
                shot_number,
                production_date,
                "in_progress",
            ),
        )

        changed = cur.rowcount > 0
        for param, val in data.items():
            if param not in PARAM_LIST:
                continue
            param_name = param
            param_lower_tolerance = data.get(f"{param}_lower_limit") or 0
            param_upper_tolerance = data.get(f"{param}_upper_limit") or 0
            uom = names_UOM[param]
            cur.execute(
                """
                INSERT INTO operating_parameter (
                    id_part, id_die, id_client, id_machine, parameter_name, "UOM", enabled,
                    value, recomended_lower_tolerance, recomended_upper_tolerance,
                    created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (id_part, parameter_name) DO UPDATE SET
                    id_die = EXCLUDED.id_die,
                    id_client = EXCLUDED.id_client,
                    id_machine = EXCLUDED.id_machine,
                    enabled = TRUE,
                    value = EXCLUDED.value,
                    updated_at = EXCLUDED.updated_at
                WHERE (operating_parameter.id_die, operating_parameter.id_client,
                       operating_parameter.id_machine, operating_parameter.enabled, operating_parameter.value)
                    IS DISTINCT FROM (EXCLUDED.id_die, EXCLUDED.id_client,
                       EXCLUDED.id_machine, TRUE, EXCLUDED.value)
                """,
                (
                    part_id,
                    id_die,
                    id_client,
                    id_machine,
                    param_name,
                    uom,
                    True,
                    val,
                    param_lower_tolerance,
                    param_upper_tolerance,
                    date_ist,
                    datetime.now(),
                ),
            )

            changed |= cur.rowcount > 0
        if changed:
            enqueue_in_transaction(cur, part_id, id_die, f'shot_sync:{trigger}')
        conn.commit()
        _committed_snapshots[part_id] = digest
        _committed_snapshots.move_to_end(part_id)
        if len(_committed_snapshots) > 8192:
            _committed_snapshots.popitem(last=False)
        return (id_die, part_id) if changed else None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

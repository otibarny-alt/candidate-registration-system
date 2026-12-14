"""Exclusive candidate-agent assignments in the shared voters database."""
from contextlib import contextmanager
from types import SimpleNamespace
import re

import psycopg
from psycopg.rows import dict_row

from agent_stations import permitted_station

ORDINARY = "Ordinary Member"
OFFICIAL = "Election Official"


class AgentPhoneRequired(ValueError):
    def __init__(self, agent_name):
        super().__init__("Enter a valid Kenyan mobile number.")
        self.agent_name = agent_name


@contextmanager
def connect(database_url):
    if not database_url:
        raise RuntimeError("The shared master voters register is unavailable.")
    with psycopg.connect(database_url, row_factory=dict_row, connect_timeout=5,
                         options="-c statement_timeout=12000 -c lock_timeout=6000") as conn:
        yield conn


def initialize(conn, read_legacy):
    conn.execute("SELECT pg_advisory_xact_lock(48122701)")
    conn.execute("""CREATE TABLE IF NOT EXISTS candidate_agent_assignments(
        candidate_id INTEGER NOT NULL, station_key TEXT NOT NULL,
        full_name TEXT NOT NULL, national_id TEXT NOT NULL, phone TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL, verified_at TIMESTAMPTZ,
        PRIMARY KEY(candidate_id,station_key))""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS candidate_agent_one_active_assignment
        ON candidate_agent_assignments(national_id) WHERE verified_at IS NOT NULL""")
    conn.execute("""CREATE INDEX IF NOT EXISTS candidate_agent_assignment_station
        ON candidate_agent_assignments(station_key)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS candidate_agent_assignment_national_id
        ON candidate_agent_assignments(national_id)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS candidate_agent_migrations(
        name TEXT PRIMARY KEY)""")
    migrant=conn.execute("""INSERT INTO candidate_agent_migrations VALUES('legacy_rosters_v1')
        ON CONFLICT DO NOTHING RETURNING name""").fetchone()
    if migrant:
        with conn.cursor() as cursor:
            cursor.executemany("""INSERT INTO candidate_agent_assignments
                (candidate_id,station_key,full_name,national_id,phone,updated_at)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""", read_legacy())


class AgentMissingFromMaster(ValueError):
    """The master register has no active voter for this ID."""


def agent_area_message(voter, station, scope):
    scope="county" if scope=="national" else scope
    if permitted_station(SimpleNamespace(**voter), station, scope):
        return ""
    label=station["labels"][scope].strip().title()
    if not str(voter.get(scope) or "").strip():
        return f"This National ID was found, but registration in {label} {scope} could not be verified."
    return f"This National ID does not belong to {label} {scope}."


def registered_agent(conn, national_id, station, scope, *, lock=False):
    if not re.fullmatch(r"[0-9]{7,8}", national_id):
        raise ValueError("Enter a 7- or 8-digit National ID.")
    suffix=" FOR UPDATE" if lock else ""
    voter=conn.execute("""SELECT national_id, full_name, first_name, middle_name, surname,
                                county,constituency,ward,membership_type,active,phone
                         FROM master_voters WHERE national_id=%s""" + suffix, (national_id,)).fetchone()
    if not voter or not voter["active"]:
        raise AgentMissingFromMaster("This National ID was not found in the active master voters register.")
    area_error=agent_area_message(voter,station,scope)
    if area_error:
        raise ValueError(area_error)
    name=" ".join((voter["full_name"] or "").split())
    if not name:
        name=" ".join(str(voter[field] or "").strip() for field in ("first_name","middle_name","surname")).strip()
    if not name or len(name)>180:
        raise ValueError("The voter record has no usable full name. Ask an administrator to check the register.")
    return name, voter["membership_type"], voter["phone"] or ""


def require_empty_assignment(conn, candidate_id, station_key):
    assigned=conn.execute("""SELECT 1 FROM candidate_agent_assignments
        WHERE candidate_id=%s AND station_key=%s""",(candidate_id,station_key)).fetchone()
    if assigned:
        raise ValueError("Release the saved agent before verifying or saving another agent for this polling station.")


def verify(conn, candidate_id, station_key, national_id, station, scope):
    conn.execute("SELECT pg_advisory_xact_lock_shared(48122702)")
    require_empty_assignment(conn,candidate_id,station_key)
    name, membership_type, phone=registered_agent(conn, national_id, station, scope)
    check_availability(conn, candidate_id, station_key, national_id, membership_type)
    return name, phone if phone.strip() else ""


def check_availability(conn, candidate_id, station_key, national_id, membership_type):
    assignments=conn.execute("""SELECT candidate_id,station_key,verified_at FROM candidate_agent_assignments
            WHERE national_id=%s""", (national_id,)).fetchall()
    slot=(candidate_id,station_key)
    if any((row["candidate_id"],row["station_key"])!=slot for row in assignments):
        raise ValueError("This agent already has an assignment. The assigning aspirant must release the agent first.")
    owns_official=any(row["verified_at"] for row in assignments)
    if membership_type==OFFICIAL and owns_official:
        return
    if membership_type!=ORDINARY:
        raise ValueError("This voter already has a different membership classification and is unavailable for an agent assignment.")


def release(conn, candidate_id, station_key):
    conn.execute("SELECT pg_advisory_xact_lock(48122702)")
    assignment=conn.execute("""DELETE FROM candidate_agent_assignments
        WHERE candidate_id=%s AND station_key=%s RETURNING national_id,verified_at""",
        (candidate_id,station_key)).fetchone()
    if assignment and assignment["verified_at"]:
        conn.execute("""UPDATE master_voters SET membership_type=%s,updated_at=NOW()
                        WHERE national_id=%s AND membership_type=%s""",
                     (ORDINARY,assignment["national_id"],OFFICIAL))


def save(conn, candidate_id, station_key, national_id, phone, station, scope):
    conn.execute("SELECT pg_advisory_xact_lock(48122702)")
    require_empty_assignment(conn,candidate_id,station_key)
    name, membership_type, registered_phone=registered_agent(conn,national_id,station,scope,lock=True)
    check_availability(conn,candidate_id,station_key,national_id,membership_type)
    if registered_phone.strip():
        phone=registered_phone
    else:
        phone=re.sub(r"[ +()-]", "", phone)
        if re.fullmatch(r"254[17][0-9]{8}", phone):
            phone="0"+phone[-9:]
        if not re.fullmatch(r"0[17][0-9]{8}", phone):
            raise AgentPhoneRequired(name)
    conn.execute("""INSERT INTO candidate_agent_assignments
        (candidate_id,station_key,full_name,national_id,phone,updated_at,verified_at)
        VALUES (%s,%s,%s,%s,%s,NOW(),NOW())""",
        (candidate_id,station_key,name,national_id,phone))
    conn.execute("""UPDATE master_voters
                    SET membership_type=%s,
                        phone=CASE WHEN COALESCE(phone,'') ~ '^[[:space:]]*$' THEN %s ELSE phone END,
                        updated_at=NOW()
                    WHERE national_id=%s""",
                 (OFFICIAL,phone,national_id))

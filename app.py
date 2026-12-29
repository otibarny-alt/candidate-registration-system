
# V1.32: candidate photos may use a plain background of any colour.
import os, csv, re, uuid, base64, hmac, time, json, secrets
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from functools import lru_cache
from io import BytesIO, StringIO
import requests
import cv2
import numpy as np
import psycopg
from psycopg.rows import dict_row
from flask import Flask, render_template, request, redirect, url_for, session, jsonify, Response, abort, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text, func
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import check_password_hash
from pypdf import PdfReader
from kenyan_id_upload import validate_kenyan_id_copy
from party_branding_client import get_brand, register_party_branding
from agent_stations import area_key, permitted_station, polling_stations
import agent_assignments
import agent_report

app=Flask(__name__)
app.secret_key=os.getenv("FLASK_SECRET_KEY","candidate-portal-change-me")
register_party_branding(app)

@app.get("/.well-known/assetlinks.json")
def android_assetlinks():
    return send_from_directory(app.static_folder, "assetlinks.json", mimetype="application/json")


@app.get("/download-app")
def download_android_app():
    return render_template("download_app.html")

@app.get("/download-apk")
def download_android_apk():
    return send_from_directory(os.path.join(app.static_folder, "downloads"), "ODM_2027_Party_Primaries_V1.1.0.apk", as_attachment=True, mimetype="application/vnd.android.package-archive", max_age=0)

db_url=(os.getenv("CANDIDATE_DATABASE_URL","").strip()
        or os.getenv("MASTER_REGISTER_DATABASE_URL","").strip()
        or os.getenv("DATABASE_URL","").strip()
        or "sqlite:///candidates.db")
# Render provides a PostgreSQL URL without an explicit driver.
# This application installs Psycopg 3, so tell SQLAlchemy to use it.
if db_url.startswith("postgres://"):
    db_url="postgresql+psycopg://"+db_url[len("postgres://"):]
elif db_url.startswith("postgresql://"):
    db_url="postgresql+psycopg://"+db_url[len("postgresql://"):]
app.config["SQLALCHEMY_DATABASE_URI"]=db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"]=False
app.config["MAX_CONTENT_LENGTH"]=45*1024*1024
db=SQLAlchemy(app)
SYSTEM_RESET_TOKEN=os.getenv("SYSTEM_RESET_TOKEN","").strip()
CANDIDATE_ELIGIBILITY_TOKEN=os.getenv("CANDIDATE_ELIGIBILITY_TOKEN",SYSTEM_RESET_TOKEN).strip()

COUNTY_MAIN=os.getenv("COUNTY_MAIN_FILENAME","county_main.csv")
AUTH_USERNAME=os.getenv("AUTH_USERNAME","admin")
AUTH_PASSWORD_HASH=os.getenv("AUTH_PASSWORD_HASH","")
LEVEL2_ADMIN_USERNAME=os.getenv("LEVEL2_ADMIN_USERNAME","").strip()
LEVEL2_ADMIN_PASSWORD_HASH=os.getenv("LEVEL2_ADMIN_PASSWORD_HASH","").strip()
_CANDIDATE_LOGIN_ATTEMPTS={}

# Central navigation destinations. Every external address may be changed in
# Render without editing the application again.
VOTING_SYSTEM_BASE_URL=os.getenv("VOTING_SYSTEM_BASE_URL","https://voting-simulation-system.onrender.com").strip().rstrip("/")
VERIFICATION_SYSTEM_BASE_URL=os.getenv("VERIFICATION_SYSTEM_BASE_URL","https://odm-member-photo-verifier.onrender.com").strip().rstrip("/")
OFFICIAL_ODM_MEMBERSHIP_URL=os.getenv(
    "OFFICIAL_ODM_MEMBERSHIP_URL","https://www.odmmembership.com/web/"
).strip()

def normalized_results_url(value):
    """Repair the obsolete -results-dashboard host and open the login page."""
    url=str(value or "").strip().rstrip("/")
    url=url.replace("-simulation-results-dashboard.onrender.com","-simulation-results.onrender.com")
    legacy_hosts={
        "https://senatorial-simulation-results.onrender.com":"https://senatorial-results-dashboard.onrender.com",
        "https://women-representative-simulation-results.onrender.com":"https://women-rep-results-dashboard.onrender.com",
        "https://mna-simulation-results.onrender.com":"https://member-of-na-results-dashboard.onrender.com",
        "https://mca-simulation-results.onrender.com":"https://member-of-ca-results-dashboard.onrender.com",
    }
    for old_host,new_host in legacy_hosts.items():
        if url.lower().startswith(old_host):
            url=new_host+url[len(old_host):]
            break
    if url and not url.lower().endswith("/login"):
        url=f"{url}/login"
    return url

RESULT_DASHBOARD_URLS={
    "presidential":normalized_results_url(os.getenv("PRESIDENTIAL_RESULTS_URL","https://presidential-simulation-results.onrender.com/login")),
    "gubernatorial":normalized_results_url(os.getenv("GUBERNATORIAL_RESULTS_URL","https://gubernatorial-simulation-results.onrender.com/login")),
    "senatorial":normalized_results_url(os.getenv("SENATORIAL_RESULTS_URL","https://senatorial-results-dashboard.onrender.com/login")),
    "women_representative":normalized_results_url(os.getenv("WOMEN_REP_RESULTS_URL","https://women-rep-results-dashboard.onrender.com/login")),
    "mna":normalized_results_url(os.getenv("MNA_RESULTS_URL","https://member-of-na-results-dashboard.onrender.com/login")),
    "mca":normalized_results_url(os.getenv("MCA_RESULTS_URL","https://member-of-ca-results-dashboard.onrender.com/login")),
}

def service_url(base,path=""):
    return f"{str(base or '').rstrip('/')}/{str(path or '').lstrip('/')}".rstrip("/")

KOBO_BASE_URL=os.getenv("KOBO_BASE_URL","https://kf.kobotoolbox.org").rstrip("/")
MEMBERSHIP_ASSET_UID=os.getenv("MEMBERSHIP_ASSET_UID","").strip()
KOBO_API_TOKEN=os.getenv("KOBO_API_TOKEN","").strip()
MEMBERSHIP_CSV_FILENAME=os.getenv("MEMBERSHIP_CSV_FILENAME","membership_registration.csv").strip()
MEMBERSHIP_CSV_CACHE_SECONDS=int(os.getenv("MEMBERSHIP_CSV_CACHE_SECONDS","300") or 300)
_MEMBERSHIP_CSV_CACHE={"loaded_at":0.0,"rows":{}}
MASTER_REGISTER_DATABASE_URL=os.getenv("MASTER_REGISTER_DATABASE_URL","").strip()
MASTER_REGISTER_STRICT=os.getenv("MASTER_REGISTER_STRICT","true").strip().lower() in {"1","true","yes","on"}

def set_master_membership_type(national_id,membership_type):
    """Reflect an approved candidate classification in the shared voters register."""
    national_id=re.sub(r"\D","",str(national_id or ""))
    if not MASTER_REGISTER_DATABASE_URL:
        raise RuntimeError("MASTER_REGISTER_DATABASE_URL is not configured.")
    if not national_id:
        raise ValueError("The aspirant has no valid National ID.")
    with psycopg.connect(MASTER_REGISTER_DATABASE_URL,connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE master_voters ADD COLUMN IF NOT EXISTS membership_type TEXT NOT NULL DEFAULT 'Ordinary Member'")
            cur.execute("""UPDATE master_voters SET membership_type=%s,updated_at=NOW()
                           WHERE active AND national_id=%s AND membership_type IS DISTINCT FROM 'Election Official'""",(membership_type,national_id))
            if cur.rowcount!=1:
                raise ValueError("The voter must be active in the master register and released from any election-official assignment.")
        conn.commit()

def sync_approved_candidate_membership_types():
    ids=[re.sub(r"\D","",str(row.national_id or "")) for row in Candidate.query.filter_by(approval_status="approved").all()]
    ids=sorted({value for value in ids if value})
    if not ids or not MASTER_REGISTER_DATABASE_URL:
        return 0
    with psycopg.connect(MASTER_REGISTER_DATABASE_URL,connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE master_voters ADD COLUMN IF NOT EXISTS membership_type TEXT NOT NULL DEFAULT 'Ordinary Member'")
            cur.execute("""UPDATE master_voters SET membership_type='Life Member',updated_at=NOW()
                           WHERE active AND national_id=ANY(%s)
                             AND membership_type IS DISTINCT FROM 'Election Official'""",(ids,))
            changed=cur.rowcount
        conn.commit()
    return changed

POSITIONS=[
 ("president","President","national"),
 ("deputy_president","Deputy President","national"),
 ("governor","Governor","county"),
 ("deputy_governor","Deputy Governor","county"),
 ("senator","Senator","county"),
 ("woman_rep","Woman Representative","county"),
 ("mna","MNA","constituency"),
 ("mca","MCA","ward"),
]

APPLICATION_POSITIONS = [
    position for position in POSITIONS if position[0] not in {"president", "deputy_president"}
]


ODM_NOMINATION_FEES={
    "president": 1_000_000,
    "deputy_president": 500_000,
    "governor": 500_000,
    "deputy_governor": 250_000,
    "senator": 250_000,
    "woman_rep": 250_000,
    "mna": 250_000,
    "mca": 50_000,
}

def nomination_payment_options():
    """Return only complete, operator-configured payment instructions."""
    paybill = os.getenv("ODM_NOMINATION_PAYBILL", "").strip()
    paybill_account = os.getenv("ODM_NOMINATION_PAYBILL_ACCOUNT", "").strip()
    bank_fields = {
        "Bank": os.getenv("ODM_NOMINATION_BANK_NAME", "").strip(),
        "Account name": os.getenv("ODM_NOMINATION_BANK_ACCOUNT_NAME", "").strip(),
        "Account number": os.getenv("ODM_NOMINATION_BANK_ACCOUNT_NUMBER", "").strip(),
    }
    return (
        ("M-PESA Express", {}, 250_000),
        ("M-PESA PayBill", {"Business number": paybill, "Account": paybill_account}
         if re.fullmatch(r"[0-9]+", paybill) and paybill_account else {}, 250_000),
        ("Debit/Credit Card", {}, None),
        ("PayPal", {}, None),
        ("Bank Transfer", bank_fields if all(bank_fields.values()) else {}, None),
    )


PDF_DOCUMENTS=[
 ("id_copy","Copy of ID"),
 ("signed_application_form","Scanned and Signed Application Form"),
 ("eacc_clearance","EACC Clearance"),
 ("income_tax_clearance","Income Tax Clearance"),
 ("good_conduct_certificate","Certificate of Good Conduct"),
 ("life_membership_certificate","Life Membership Certificate Copy"),
 ("signed_code_of_conduct","Signed Code of Conduct"),
 ("payment_receipts","Copy of Payment Receipts"),
 ("summarized_cv","Summarized Curriculum Vitae – 2 page maximum"),
]
GOVERNOR_PDF_DOCUMENT=("academic_certificate","Copy of Highest Academic Certificate")
PLWD_PDF_DOCUMENT=("plwd_identification_card","PLWD Identification Card")
PUBLIC_OFFICER_PDF_DOCUMENT=("acknowledged_resignation_letter","Acknowledged Resignation Letter")
BANKRUPTCY_PDF_DOCUMENT=("bankruptcy_discharge_evidence","Evidence of Discharge")
APPEAL_REVIEW_PDF_DOCUMENT=("appeal_or_review_evidence","Evidence of the Appeal or Review")
CHAPTER_SIX_APPEAL_PDF_DOCUMENT=("chapter_six_appeal_review_evidence","Chapter Six Evidence of the Appeal or Review")

class Candidate(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    candidate_id=db.Column(db.String(80),unique=True,nullable=False,index=True)
    party_code=db.Column(db.String(10),nullable=False,default="ODM",index=True)
    principal_aspirant_id=db.Column(db.String(80),index=True)
    full_name=db.Column(db.String(180),nullable=False)
    national_id=db.Column(db.String(40))
    phone=db.Column(db.String(40))
    date_of_birth=db.Column(db.String(40))
    gender=db.Column(db.String(30))
    email=db.Column(db.String(160))
    membership_no=db.Column(db.String(100))
    declarations_confirmed=db.Column(db.Boolean,default=False,nullable=False)
    living_with_disability=db.Column(db.Boolean,default=False,nullable=False)
    public_officer_recently_resigned=db.Column(db.Boolean,default=False,nullable=False)
    ever_declared_bankrupt=db.Column(db.Boolean,default=False,nullable=False)
    sentence_decision_appealed=db.Column(db.Boolean,default=False,nullable=False)
    chapter_six_conviction_appealed=db.Column(db.Boolean,default=False,nullable=False)
    position=db.Column(db.String(40),nullable=False,index=True)
    county=db.Column(db.String(160),index=True)
    constituency=db.Column(db.String(160),index=True)
    ward=db.Column(db.String(160),index=True)
    bio=db.Column(db.Text)
    photo=db.Column(db.LargeBinary)
    photo_mime=db.Column(db.String(80))
    photo_validated=db.Column(db.Boolean,default=False,nullable=False)
    id_copy=db.Column(db.LargeBinary)
    id_copy_validated=db.Column(db.Boolean,nullable=False,default=False,server_default=text("FALSE"))
    signed_application_form=db.Column(db.LargeBinary)
    eacc_clearance=db.Column(db.LargeBinary)
    income_tax_clearance=db.Column(db.LargeBinary)
    good_conduct_certificate=db.Column(db.LargeBinary)
    life_membership_certificate=db.Column(db.LargeBinary)
    signed_code_of_conduct=db.Column(db.LargeBinary)
    payment_receipts=db.Column(db.LargeBinary)
    summarized_cv=db.Column(db.LargeBinary)
    academic_certificate=db.Column(db.LargeBinary)
    plwd_identification_card=db.Column(db.LargeBinary)
    acknowledged_resignation_letter=db.Column(db.LargeBinary)
    bankruptcy_discharge_evidence=db.Column(db.LargeBinary)
    appeal_or_review_evidence=db.Column(db.LargeBinary)
    chapter_six_appeal_review_evidence=db.Column(db.LargeBinary)
    status=db.Column(db.String(20),default="active",nullable=False,index=True)
    approval_status=db.Column(db.String(20),default="not_submitted",nullable=False,index=True)
    rejection_reason=db.Column(db.String(80))
    rejection_reasons=db.Column(db.Text)
    application_date=db.Column(db.String(40),index=True)

class CandidateAgent(db.Model):
    candidate_id = db.Column(db.Integer, db.ForeignKey("candidate.id"), primary_key=True)
    station_key = db.Column(db.String(64), primary_key=True)
    full_name = db.Column(db.String(180), nullable=False)
    national_id = db.Column(db.String(8), nullable=False)
    phone = db.Column(db.String(13), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False)
    verified_at = db.Column(db.DateTime(timezone=True))
    __table_args__ = (db.Index("ix_candidate_agent_station", "station_key"),)


class CandidateDeletionRequest(db.Model):
    candidate_id = db.Column(db.Integer, primary_key=True)
    candidate_code = db.Column(db.String(80), nullable=False)
    party_code = db.Column(db.String(10), nullable=False)
    state = db.Column(db.String(16), nullable=False)
    requested_by = db.Column(db.String(160), nullable=False)
    requested_at = db.Column(db.DateTime(timezone=True), nullable=False)
    reviewed_by = db.Column(db.String(160))
    reviewed_at = db.Column(db.DateTime(timezone=True))


class PortalState(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    party_code=db.Column(db.String(10),nullable=False,default="ODM",index=True)
    candidate_list_final=db.Column(db.Boolean,default=False,nullable=False)
    locked_at=db.Column(db.String(40))
    locked_by=db.Column(db.String(100))

with app.app_context():
    db.create_all()
    agent_columns={column["name"] for column in inspect(db.engine).get_columns("candidate_agent")}
    if "verified_at" not in agent_columns:
        add_column="ADD COLUMN IF NOT EXISTS" if db.engine.dialect.name=="postgresql" else "ADD COLUMN"
        db.session.execute(text(f"ALTER TABLE candidate_agent {add_column} verified_at TIMESTAMP"))
    # create_all() does not add columns to an existing Render PostgreSQL table.
    # Apply this small, backwards-compatible migration during deployment.
    candidate_columns={column["name"] for column in inspect(db.engine).get_columns("candidate")}
    if "principal_aspirant_id" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN principal_aspirant_id VARCHAR(80)"))
    db.session.execute(text("CREATE INDEX IF NOT EXISTS idx_candidate_principal_aspirant_id ON candidate (principal_aspirant_id)"))
    if "id_copy_validated" not in candidate_columns:
        add_column = "ADD COLUMN IF NOT EXISTS" if db.engine.dialect.name == "postgresql" else "ADD COLUMN"
        db.session.execute(text(f"ALTER TABLE candidate {add_column} id_copy_validated BOOLEAN NOT NULL DEFAULT FALSE"))
    if "party_code" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN party_code VARCHAR(10) NOT NULL DEFAULT 'ODM'"))
    db.session.execute(text("UPDATE candidate SET party_code='ODM' WHERE party_code IS NULL OR party_code=''"))
    db.session.execute(text("CREATE INDEX IF NOT EXISTS idx_candidate_party_code ON candidate (party_code)"))
    db.session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_candidate_party_national_id ON candidate (party_code,national_id) WHERE national_id IS NOT NULL AND national_id<>''"))
    if "photo_validated" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN photo_validated BOOLEAN NOT NULL DEFAULT FALSE"))
    if "approval_status" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN approval_status VARCHAR(20) NOT NULL DEFAULT 'pending'"))
    if "rejection_reason" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN rejection_reason VARCHAR(80)"))
    if "rejection_reasons" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN rejection_reasons TEXT"))
    if "application_date" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN application_date VARCHAR(40)"))
    if "date_of_birth" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN date_of_birth VARCHAR(40)"))
    if "gender" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN gender VARCHAR(30)"))
    if "declarations_confirmed" not in candidate_columns:
        add_column="ADD COLUMN IF NOT EXISTS" if db.engine.dialect.name=="postgresql" else "ADD COLUMN"
        db.session.execute(text(f"ALTER TABLE candidate {add_column} declarations_confirmed BOOLEAN NOT NULL DEFAULT FALSE"))
    if "living_with_disability" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN living_with_disability BOOLEAN NOT NULL DEFAULT FALSE"))
    if "public_officer_recently_resigned" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN public_officer_recently_resigned BOOLEAN NOT NULL DEFAULT FALSE"))
    if "ever_declared_bankrupt" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN ever_declared_bankrupt BOOLEAN NOT NULL DEFAULT FALSE"))
    if "sentence_decision_appealed" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN sentence_decision_appealed BOOLEAN NOT NULL DEFAULT FALSE"))
    if "chapter_six_conviction_appealed" not in candidate_columns:
        db.session.execute(text("ALTER TABLE candidate ADD COLUMN chapter_six_conviction_appealed BOOLEAN NOT NULL DEFAULT FALSE"))
    for document_column,_document_label in (*PDF_DOCUMENTS,GOVERNOR_PDF_DOCUMENT,PLWD_PDF_DOCUMENT,PUBLIC_OFFICER_PDF_DOCUMENT,BANKRUPTCY_PDF_DOCUMENT,APPEAL_REVIEW_PDF_DOCUMENT,CHAPTER_SIX_APPEAL_PDF_DOCUMENT):
        if document_column not in candidate_columns:
            db.session.execute(text(f"ALTER TABLE candidate ADD COLUMN {document_column} BYTEA"))
    portal_state_columns={column["name"] for column in inspect(db.engine).get_columns("portal_state")}
    if "party_code" not in portal_state_columns:
        db.session.execute(text("ALTER TABLE portal_state ADD COLUMN party_code VARCHAR(10) NOT NULL DEFAULT 'ODM'"))
    db.session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_portal_state_party_code ON portal_state (party_code)"))
    if db.session.get(PortalState,1) is None:
        db.session.add(PortalState(id=1,party_code="ODM",candidate_list_final=False))
    else:
        db.session.execute(text("UPDATE portal_state SET party_code='ODM' WHERE id=1 AND (party_code IS NULL OR party_code='')"))
    # Older incomplete records must be reviewed again and cannot remain accepted.
    db.session.execute(text(
        "UPDATE candidate SET approval_status='pending' "
        "WHERE approval_status='approved' AND (photo IS NULL OR photo_validated=FALSE)"
    ))
    # An application is not submitted for review until passport-photo
    # validation succeeds. Existing unverified pending records become drafts.
    db.session.execute(text(
        "UPDATE candidate SET approval_status='not_submitted' "
        "WHERE approval_status='pending' AND "
        "(photo IS NULL OR photo_validated=FALSE)"
    ))
    db.session.commit()
    try:
        sync_approved_candidate_membership_types()
    except Exception as exc:
        app.logger.warning("Approved aspirant membership types could not be synchronized at startup: %s",exc)

def logged_in():
    return bool(session.get("admin"))

def candidate_logged_in():
    return bool(session.get("candidate_national_id"))

def normalized_party_code(value=None):
    code=str(value or "").strip().upper()
    return code if code in {"ODM","UDA"} else "ODM"

def active_candidate_party_code():
    return normalized_party_code((get_brand() or {}).get("code"))

def explicit_candidate_entry_party():
    return {
        "uda_candidate_register": "UDA", "uda_candidate_access": "UDA",
        "odm_candidate_register": "ODM", "odm_candidate_access": "ODM",
    }.get(request.endpoint)


def candidate_session_party_code():
    return normalized_party_code(session.get("candidate_party_code") or active_candidate_party_code())

@app.before_request
def prevent_cross_party_candidate_session():
    """Never show one party's application under the other party's branding."""
    if (candidate_logged_in() and not logged_in() and
        not session.get("candidate_entry_party_pinned") and
        request.path.startswith("/candidate") and
        request.endpoint not in {"candidate_logout","candidate_access","candidate_register"} and
        candidate_session_party_code()!=active_candidate_party_code()):
        session.clear()
        session["candidate_entry_message"]="Party branding changed. Sign in again to open the active party's aspirant portal."
        return redirect(url_for("candidate_access"))

@app.errorhandler(SQLAlchemyError)
def candidate_database_error(exc):
    """Keep candidate database outages off the generic white HTTP 500 page."""
    app.logger.exception("Aspirant portal database request failed")
    try:db.session.rollback()
    except Exception:pass
    if request.path.startswith("/api/"):
        return jsonify({"ok":False,"error":"The aspirant registration database is temporarily unavailable."}),503
    return render_template("database_unavailable.html"),503

@app.post("/api/admin/reset-test-data")
def api_admin_reset_test_data():
    """Internal reset called by the voting-system administrator."""
    supplied=request.headers.get("Authorization","")
    expected="Bearer "+SYSTEM_RESET_TOKEN
    if not SYSTEM_RESET_TOKEN or not hmac.compare_digest(supplied,expected):
        return jsonify({"ok":False,"error":"Unauthorized"}),403
    deleted=Candidate.query.delete(synchronize_session=False)
    state=portal_state()
    state.candidate_list_final=False
    state.locked_at=None
    state.locked_by=None
    db.session.commit()
    return jsonify({"ok":True,"deleted_candidates":deleted})

@app.get("/api/internal/candidate-registration/<national_id>")
def api_internal_candidate_registration(national_id):
    """Tell trusted services whether an ID has any candidate record."""
    supplied=request.headers.get("Authorization","")
    expected="Bearer "+CANDIDATE_ELIGIBILITY_TOKEN
    if not CANDIDATE_ELIGIBILITY_TOKEN or not hmac.compare_digest(supplied,expected):
        return jsonify({"ok":False,"error":"Unauthorized"}),403
    normalized=re.sub(r"\D","",str(national_id or ""))
    if not normalized:
        return jsonify({"ok":False,"error":"A valid National ID is required."}),400
    # Membership changes remain locked if the ID is a candidate for either
    # party. This endpoint intentionally does not apply the active-party filter.
    candidate=Candidate.query.filter_by(national_id=normalized).first()
    return jsonify({"ok":True,"registered":bool(candidate)})

def require_login():
    if not logged_in():
        return redirect(url_for("login"))
    return None

def portal_state(party_code=None):
    code=normalized_party_code(party_code or active_candidate_party_code())
    state=PortalState.query.filter_by(party_code=code).first()
    if state is None:
        state=PortalState(party_code=code,candidate_list_final=False)
        db.session.add(state)
        db.session.commit()
    return state

def candidate_list_is_final():
    code=candidate_session_party_code() if candidate_logged_in() and not logged_in() else active_candidate_party_code()
    return bool(portal_state(code).candidate_list_final)

def admin_csrf_token():
    token=session.get("admin_csrf_token")
    if not token:
        token=uuid.uuid4().hex
        session["admin_csrf_token"]=token
    return token

def valid_admin_csrf():
    supplied=request.form.get("csrf_token","")
    expected=session.get("admin_csrf_token","")
    return bool(supplied and expected and hmac.compare_digest(supplied,expected))

def candidate_session_national_id():
    return str(session.get("candidate_national_id") or "").strip()

def candidate_can_access(c):
    same_party=normalized_party_code(c.party_code)==(active_candidate_party_code() if logged_in() else candidate_session_party_code())
    return same_party and (logged_in() or (
        candidate_logged_in() and
        hmac.compare_digest(str(c.national_id or "").strip(),candidate_session_national_id())
    ))

def norm(v):
    return re.sub(r"[^a-z0-9]+","_",str(v or "").strip().lower()).strip("_")

def phone_key(value):
    """Compare Kenyan phone formats by their stable final nine digits."""
    digits=re.sub(r"\D+","",str(value or ""))
    return digits[-9:] if len(digits)>=9 else digits

DEPUTY_PRINCIPALS = {"deputy_governor": "governor", "deputy_president": "president"}


def lock_aspirant_updates():
    # All contact and running-mate writes use the same transaction lock.
    if db.engine.dialect.name == "postgresql":
        db.session.execute(text("SELECT pg_advisory_xact_lock(106094, 21)"))
    elif db.engine.dialect.name == "sqlite":
        db.session.execute(text("UPDATE candidate SET id=id WHERE 1=0"))


def contact_phone_key(value):
    digits = re.sub(r"\D", "", value or "")
    if digits.startswith("00254") and len(digits) == 14:
        return digits[5:]
    if digits.startswith("254") and len(digits) == 12:
        return digits[3:]
    if digits.startswith("0") and len(digits) == 10:
        return digits[1:]
    return digits


def aspirant_contact_error(candidate_id, phone, email):
    phone_value = contact_phone_key(phone)
    email_value = (email or "").strip().casefold()
    rows = db.session.query(Candidate.id, Candidate.phone, Candidate.email)
    for other_id, other_phone, other_email in rows:
        if other_id == candidate_id:
            continue
        if phone_value and phone_value == contact_phone_key(other_phone):
            return "This phone number is already used by another aspirant."
        if email_value and email_value == (other_email or "").strip().casefold():
            return "This email address is already used by another aspirant."
    return None


def linked_principal(candidate, code):
    position = DEPUTY_PRINCIPALS.get(candidate.position)
    if not position or not code:
        return None
    principal = Candidate.query.filter_by(candidate_id=code, party_code=candidate.party_code,
                                          position=position, status="active").first()
    if position == "governor" and principal and norm(principal.county) != norm(candidate.county):
        return None
    return principal


def validate_deputy_link(c, value, require_accepted=False):
    principal_position = DEPUTY_PRINCIPALS.get(c.position)
    if not principal_position:
        return None
    code = str(value or "").strip().upper()
    principal = linked_principal(c, code)
    if not principal:
        raise ValueError("Enter the Aspirant ID of your running mate for the same party and electoral area.")
    if require_accepted and principal.approval_status != "approved":
        raise ValueError("Accept the principal aspirant before accepting the deputy.")
    duplicate = Candidate.query.filter_by(principal_aspirant_id=code, status="active", position=c.position).filter(
        Candidate.id != c.id, Candidate.approval_status != "rejected").first()
    if duplicate:
        raise ValueError("This aspirant already has a deputy application linked to their ticket.")
    return code


def running_mate_confirmation_key(candidate, code):
    return [
        candidate_session_national_id(), candidate.party_code, candidate.position,
        norm(candidate.county) if candidate.position == "deputy_governor" else "", code,
    ]


def confirmed_deputy_link(candidate, form):
    code = validate_deputy_link(candidate, form.get("principal_aspirant_id"))
    if code and code != (candidate.principal_aspirant_id or "").strip().upper() and (
        form.get("confirm_running_mate") != "yes"
        or session.get("verified_running_mate") != running_mate_confirmation_key(candidate, code)
    ):
        raise ValueError("Verify your running mate’s Aspirant ID and confirm their name before saving.")
    return code


@app.post("/api/running-mate-lookup")
def running_mate_lookup():
    if not candidate_logged_in() or logged_in():
        return jsonify(error="Sign in as an aspirant to verify your running mate."), 401
    if not request.is_json:
        return jsonify(error="Use the Verify Aspirant ID button in your application."), 415
    session.pop("verified_running_mate", None)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Enter your running mate’s Aspirant ID."), 400
    code = str(data.get("aspirant_id") or "").strip().upper()
    if not code or code.isdigit() or len(code) > 80:
        return jsonify(error="Enter the Aspirant ID shown on your running mate’s application, for example ODM-CAND-000123."), 400
    party = candidate_session_party_code()
    candidate = existing_candidate_for_national_id(candidate_session_national_id(), party_code=party)
    if candidate is None:
        member = session.get("candidate_member") or {}
        candidate = Candidate(party_code=party, position=str(data.get("position") or ""),
                              county=str(member.get("county") or ""))
    if candidate.position not in DEPUTY_PRINCIPALS:
        return jsonify(error="Select Deputy Governor or Deputy President first."), 400
    if candidate.position == "deputy_governor" and (
        not norm(candidate.county) or norm(candidate.county) != norm(data.get("county"))
    ):
        return jsonify(error="Select your verified county before checking your running mate."), 400
    try:
        code = validate_deputy_link(candidate, code)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    principal = Candidate.query.filter_by(candidate_id=code, party_code=party).first()
    if principal is None:
        return jsonify(error="This Aspirant ID is no longer available. Please check it again."), 404
    session["verified_running_mate"] = running_mate_confirmation_key(candidate, code)
    response = jsonify(name=principal.full_name, aspirant_id=code,
                       photo_url=url_for("running_mate_photo", code=code) if principal.photo else None)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/candidate/running-mate-photo/<code>")
def running_mate_photo(code):
    if not candidate_logged_in() or logged_in():
        abort(404)
    party = candidate_session_party_code()
    national_id = candidate_session_national_id()
    candidate = existing_candidate_for_national_id(national_id, party_code=party)
    verified = session.get("verified_running_mate")
    is_verified = isinstance(verified, list) and len(verified) == 5 and (
        verified[0] == national_id and verified[1] == party and verified[4] == code
    )
    if candidate is None and is_verified:
        candidate = Candidate(party_code=party, position=verified[2], county=verified[3])
    if candidate is None or (
        candidate.principal_aspirant_id != code and
        (not is_verified or verified != running_mate_confirmation_key(candidate, code))
    ):
        abort(404)
    principal = linked_principal(candidate, code)
    if principal is None or not principal.photo:
        abort(404)
    return Response(principal.photo, content_type=principal.photo_mime or "image/jpeg",
                    headers={"Cache-Control": "private, no-store"})


def deputy_for_principal(principal):
    positions = {"governor": "deputy_governor", "president": "deputy_president"}
    position = positions.get(principal.position)
    if not position:
        return None
    linked = Candidate.query.filter_by(
        principal_aspirant_id=principal.candidate_id, position=position,
        party_code=principal.party_code, status="active"
    ).order_by(Candidate.id.desc()).all()
    if position == "deputy_governor":
        linked = [deputy for deputy in linked if norm(deputy.county) == norm(principal.county)]
    # Prefer the current ticket over a rejected application retained in history.
    return next((deputy for deputy in linked if deputy.approval_status != "rejected"),
                linked[0] if linked else None)


def deputy_portrait_context(principal):
    roles = {"governor": "Deputy Governor", "president": "Deputy President"}
    if principal is None or principal.position not in roles:
        return None
    deputy = deputy_for_principal(principal)
    status = {"approved": "Accepted", "rejected": "Rejected"}.get(
        deputy.approval_status, "Pending"
    ) if deputy else "Not applied"
    return {
        "role": roles[principal.position],
        "name": deputy.full_name if deputy else "",
        "status": status,
        "draft": bool(deputy and deputy.approval_status == "not_submitted"),
        "photo_url": url_for("linked_deputy_photo") if deputy and deputy.photo else None,
    }


@app.get("/candidate/linked-deputy-photo")
def linked_deputy_photo():
    if not candidate_logged_in() or logged_in():
        abort(404)
    principal = existing_candidate_for_national_id(
        candidate_session_national_id(), party_code=candidate_session_party_code()
    )
    deputy = deputy_for_principal(principal) if principal else None
    if not deputy or not deputy.photo:
        abort(404)
    return Response(deputy.photo, content_type=deputy.photo_mime or "image/jpeg",
                    headers={"Cache-Control": "private, no-store"})


def ballot_running_mates(rows):
    principals = {row.candidate_id: row for row in rows if row.position in DEPUTY_PRINCIPALS.values()}
    mates = {}
    for deputy in rows:
        principal = principals.get(deputy.principal_aspirant_id)
        if not principal or DEPUTY_PRINCIPALS.get(deputy.position) != principal.position:
            continue
        if principal.position == "governor" and norm(deputy.county) != norm(principal.county):
            continue
        mates[principal.candidate_id] = {
            "name": deputy.full_name,
            "photo_url": url_for("candidate_photo", candidate_id=deputy.id, _external=True),
        }
    return mates


def candidate_login_rate_limited(client_key):
    now=time.time()
    recent=[stamp for stamp in _CANDIDATE_LOGIN_ATTEMPTS.get(client_key,[]) if now-stamp<900]
    _CANDIDATE_LOGIN_ATTEMPTS[client_key]=recent
    return len(recent)>=8

def record_candidate_login_failure(client_key):
    _CANDIDATE_LOGIN_ATTEMPTS.setdefault(client_key,[]).append(time.time())

def validated_image_upload(upload, field_label, max_bytes=5*1024*1024):
    """Read and validate a JPG, PNG or WebP upload by its actual signature."""
    if not upload or not str(upload.filename or "").strip():
        return None, None
    data=upload.read(max_bytes+1)
    if not data:
        raise ValueError(f"{field_label} is empty.")
    if len(data)>max_bytes:
        raise ValueError(f"{field_label} must not exceed 5 MB.")
    if data.startswith(b"\xff\xd8\xff"):
        mime="image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime="image/png"
    elif len(data)>=12 and data[:4]==b"RIFF" and data[8:12]==b"WEBP":
        mime="image/webp"
    else:
        raise ValueError(f"{field_label} must be a valid JPG, PNG or WebP image.")
    return data, mime

def validated_pdf_upload(upload,field_label,max_bytes=5*1024*1024,max_pages=None):
    """Accept only a real PDF payload, not a renamed image or executable."""
    if not upload or not str(upload.filename or "").strip():
        return None
    data=upload.read(max_bytes+1)
    if not data:
        raise ValueError(f"{field_label} is empty.")
    if len(data)>max_bytes:
        raise ValueError(f"{field_label} must not exceed 5 MB.")
    if not data.startswith(b"%PDF-"):
        raise ValueError(f"{field_label} must be a valid PDF file.")
    if b"%%EOF" not in data[-4096:]:
        raise ValueError(f"{field_label} is incomplete or damaged. Upload a complete PDF.")
    if max_pages is not None:
        try:
            page_count=len(PdfReader(BytesIO(data)).pages)
        except Exception as exc:
            raise ValueError(f"{field_label} could not be read. Upload a valid, unencrypted PDF.") from exc
        if page_count>max_pages:
            raise ValueError(f"{field_label} must not exceed {max_pages} pages. The uploaded PDF has {page_count} pages.")
    return data

def validated_id_copy(upload, national_id):
    pdf = validated_pdf_upload(upload, "Copy of ID")
    if pdf is None:
        raise ValueError("Choose a PDF showing both sides of your Kenyan National ID.")
    validate_kenyan_id_copy(pdf, national_id)
    return pdf


@app.post("/api/candidate/verify-id-copy")
def verify_candidate_id_copy():
    if not candidate_logged_in() or logged_in():
        return jsonify(error="Sign in as an aspirant to verify your ID copy."), 401
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        abort(403)
    national_id = candidate_session_national_id()
    if not national_id:
        return jsonify(error="Sign in again to confirm your registered National ID."), 401
    try:
        validated_id_copy(request.files.get("id_copy"), national_id)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True)


def candidate_required_documents(c):
    documents=list(PDF_DOCUMENTS)
    if c and c.position=="governor":
        documents.append(GOVERNOR_PDF_DOCUMENT)
    if c and c.living_with_disability:
        documents.append(PLWD_PDF_DOCUMENT)
    if c and c.public_officer_recently_resigned:
        documents.append(PUBLIC_OFFICER_PDF_DOCUMENT)
    if c and c.ever_declared_bankrupt:
        documents.append(BANKRUPTCY_PDF_DOCUMENT)
    if c and c.sentence_decision_appealed:
        documents.append(APPEAL_REVIEW_PDF_DOCUMENT)
    if c and c.chapter_six_conviction_appealed:
        documents.append(CHAPTER_SIX_APPEAL_PDF_DOCUMENT)
    return documents

def candidate_document_is_ready(candidate, field):
    return bool(candidate and getattr(candidate, field, None)
                and (field != "id_copy" or candidate.id_copy_validated))


def candidate_missing_documents(c):
    return [label for field,label in candidate_required_documents(c) if not candidate_document_is_ready(c,field)]

def candidate_nomination_payment_state(candidate, list_locked):
    """Evaluate saved application data before exposing payment instructions."""
    if not candidate:
        return "incomplete", []
    if candidate.payment_receipts:
        return "receipt_saved", []
    if list_locked or candidate.approval_status not in {"not_submitted","pending"}:
        return "closed", []

    missing = [
        label for field,label in candidate_required_documents(candidate)
        if field!="payment_receipts" and not candidate_document_is_ready(candidate,field)
    ]
    if not (candidate.photo and candidate.photo_validated):
        missing.insert(0,"Validated passport photo")
    if not candidate.declarations_confirmed:
        missing.insert(0,"All declaration answers")
    return ("incomplete" if missing else "ready"), missing

def receipt_payment_options(candidate, list_locked):
    """Offer configured methods only once the saved application is ready."""
    if not candidate or list_locked or normalized_party_code(candidate.party_code) != "ODM":
        return ()
    status = candidate.approval_status
    if status not in {"not_submitted", "pending"} and not (
        status == "rejected" and "payment_receipts" in candidate_rejection_keys(candidate)
    ):
        return ()
    if not (candidate.photo and candidate.photo_validated and candidate.declarations_confirmed):
        return ()
    if any(field != "payment_receipts" and not candidate_document_is_ready(candidate, field)
           for field, _ in candidate_required_documents(candidate)):
        return ()
    fee = ODM_NOMINATION_FEES.get(candidate.position)
    gender = str(candidate.gender or "").strip().lower()
    if fee is None or gender not in {"m", "male", "f", "female"}:
        return ()
    male = gender in {"m", "male"}
    if candidate.position == "woman_rep" and male:
        return ()
    raw = str(candidate.date_of_birth or "").strip()
    iso = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:$|[T ])", raw)
    local = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", raw)
    if not iso and not local:
        return ()
    try:
        year, month, day = map(int, iso.groups() if iso else reversed(local.groups()))
        birthday = datetime(year, month, day).date()
    except ValueError:
        return ()
    today = datetime.now(ZoneInfo("Africa/Nairobi")).date()
    age = today.year - birthday.year - ((today.month, today.day) < (birthday.month, birthday.day))
    if age < 18:
        return ()
    if not male or age < 35 or candidate.living_with_disability:
        fee /= 2
    return tuple((method, details, limit) for method, details, limit in nomination_payment_options()
                 if details and (limit is None or fee <= limit))


def candidate_application_progress(c):
    documents=candidate_required_documents(c) if c else list(PDF_DOCUMENTS)
    total=1+len(documents)
    completed=0
    if c and c.photo and c.photo_validated:
        completed+=1
    if c:
        completed+=sum(1 for field,_label in documents if getattr(c,field,None))
    percent=round((completed*100)/total) if total else 100
    return {"completed":completed,"total":total,"percent":percent}

DECLARATION_FIELDS=(
    ("living_with_disability","Are you a Person Living with Disability?"),
    ("public_officer_recently_resigned","Are you a Public Officer who has recently Resigned?"),
    ("ever_declared_bankrupt","Have you ever been declared bankrupt?"),
    ("sentence_decision_appealed","Are You subject of a Sentence and have appealed the Decision?"),
    ("chapter_six_conviction_appealed","Have you ever been convicted of contravening Chapter Six of the Constitution and have appealed the Decision?"),
)

def update_candidate_editable_fields(c, form):
    email=form.get("email",c.email or "").strip()[:160]
    if email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",email):
        raise ValueError("Enter a valid email address.")
    declarations={}
    for field,label in DECLARATION_FIELDS:
        if field not in form:
            continue
        answer=form[field].strip().lower()
        if answer not in {"yes","no"}:
            raise ValueError(f"Select YES or NO for {label}")
        declarations[field]=answer=="yes"
    contact_error = aspirant_contact_error(c.id, c.phone, email)
    if contact_error:
        raise ValueError(contact_error)
    c.principal_aspirant_id = confirmed_deputy_link(c, form)
    c.email=email
    c.bio=form.get("bio",c.bio or "").strip()
    for field,value in declarations.items():
        setattr(c,field,value)
    if len(declarations)==len(DECLARATION_FIELDS):
        c.declarations_confirmed=True

def candidate_document_catalog(c):
    return [
        ("passport_photo","Passport Photo",bool(c and c.photo and c.photo_validated)),
        *[(field,label,candidate_document_is_ready(c,field)) for field,label in candidate_required_documents(c)]
    ]

def candidate_rejection_keys(c):
    try:
        values=json.loads(c.rejection_reasons or "[]")
        if isinstance(values,list):
            return [str(value) for value in values]
    except (TypeError,ValueError):
        pass
    if c.rejection_reason=="improper_candidate_picture":
        return ["passport_photo"]
    return []

def candidate_rejection_labels(c):
    selected=set(candidate_rejection_keys(c))
    return [label for key,label,_present in candidate_document_catalog(c) if key in selected]

def save_candidate_uploads(c, allowed=None):
    """Apply valid uploads independently, retaining any saved version on error."""
    removals = set(request.form.getlist("remove_saved_pdf"))
    receipt = request.files.get("payment_receipts")
    selected_method = request.form.get("nomination_payment_method", "").strip()
    receipt_allowed = False
    if receipt and str(receipt.filename or "").strip():
        receipt_allowed = not (removals - {"payment_receipts"}) and selected_method in {
            method for method, _, _ in receipt_payment_options(c, candidate_list_is_final())
        }
    saved=set()
    errors=[]
    if allowed is None or "passport_photo" in allowed:
        cropped_photo=request.form.get("cropped_photo","").strip()
        if cropped_photo:
            try:
                photo,mime=validated_candidate_photo(cropped_photo)
            except (ValueError,RuntimeError) as exc:
                errors.append(str(exc))
            else:
                c.photo,c.photo_mime=photo,mime
                c.photo_validated=True
                saved.add("passport_photo")
        elif request.form.get("photo_crop_pending")=="1":
            errors.append("To save the selected passport photo, crop it and select Crop & Use Photo.")
    for field,label in candidate_required_documents(c):
        if allowed is not None and field not in allowed:
            continue
        upload=request.files.get(field)
        if not upload or not str(upload.filename or "").strip():
            if field in removals:
                setattr(c, field, None)
                if field == "id_copy":
                    c.id_copy_validated = False
            continue
        if field == "payment_receipts" and not receipt_allowed:
            errors.append("Save the required application details, then select an available payment method before uploading your receipt.")
            continue
        try:
            if field == "id_copy":
                pdf = validated_id_copy(upload, c.national_id)
            else:
                pdf = validated_pdf_upload(upload,label,max_pages=2 if field=="summarized_cv" else None)
        except ValueError as exc:
            errors.append(str(exc))
        else:
            setattr(c,field,pdf)
            if field == "id_copy":
                c.id_copy_validated = True
            saved.add(field)
    return saved,errors


def persist_candidate_progress(c,saved_uploads,errors):
    if candidate_list_is_final():
        db.session.rollback()
        return render_candidate_form_page(c,error="The aspirant list became FINAL while this form was open. Your changes were not saved."),423
    c.application_date=datetime.now(timezone.utc).isoformat(timespec="seconds")
    db.session.commit()
    if errors:
        return render_candidate_form_page(c,upload_errors=errors,saved_uploads=len(saved_uploads)),400
    return redirect(url_for("candidate_edit",candidate_id=c.id,saved=1,
                            photo_saved=1 if "passport_photo" in saved_uploads else None))


_FACE_CASCADES=[cv2.CascadeClassifier(os.path.join(cv2.data.haarcascades,name)) for name in (
    "haarcascade_frontalface_default.xml",
    "haarcascade_frontalface_alt2.xml",
    "haarcascade_frontalface_alt.xml",
)]

def validated_candidate_photo(cropped_photo):
    """Decode a crop and require a readable candidate portrait."""
    try:
        header,encoded=str(cropped_photo or "").split(",",1)
        if header.lower() not in {"data:image/jpeg;base64","data:image/jpg;base64"}:
            raise ValueError("Passport Photo must be cropped using the photo tool.")
        if len(encoded)>8*1024*1024:
            raise ValueError("Passport Photo is too large. Select and crop a smaller image.")
        data=base64.b64decode(encoded,validate=True)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Passport Photo could not be decoded. Select and crop it again.") from exc

    image=cv2.imdecode(np.frombuffer(data,dtype=np.uint8),cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("Passport Photo is not a readable image.")
    height,width=image.shape[:2]
    if width<300 or height<375:
        raise ValueError("Passport Photo is too small. Use a clearer, higher-resolution photograph.")
    if all(cascade.empty() for cascade in _FACE_CASCADES):
        raise RuntimeError("Passport photo validation is temporarily unavailable. Please contact the administrator.")

    gray=cv2.equalizeHist(cv2.cvtColor(image,cv2.COLOR_BGR2GRAY))
    min_face=max(44,int(min(width,height)*0.12))
    raw_faces=[]
    # Try increasingly tolerant frontal-face models. Stop at the first model
    # that detects a face so the same face is not counted once per model.
    for cascade in _FACE_CASCADES:
        if cascade.empty():continue
        detected=cascade.detectMultiScale(
            gray,scaleFactor=1.06,minNeighbors=3,minSize=(min_face,min_face)
        )
        if len(detected):
            raw_faces=detected;break
    # Haar cascades can return two strongly overlapping boxes for the same
    # person, especially after a small source portrait is enlarged by the
    # cropper. Merge those duplicates but retain genuinely separate faces.
    faces=[]
    for candidate in sorted(raw_faces,key=lambda box:int(box[2])*int(box[3]),reverse=True):
        cx,cy,cw,ch=[int(value) for value in candidate]
        duplicate=False
        for kept in faces:
            kx,ky,kw,kh=kept
            ix=max(0,min(cx+cw,kx+kw)-max(cx,kx))
            iy=max(0,min(cy+ch,ky+kh)-max(cy,ky))
            intersection=ix*iy
            union=cw*ch+kw*kh-intersection
            if union and intersection/union>0.35:
                duplicate=True;break
        if not duplicate:faces.append((cx,cy,cw,ch))
    if len(faces)==0:
        raise ValueError("No clear front-facing face was detected. Use a passport-style photograph.")
    # The largest detection is the candidate. Other Haar detections are not a
    # reliable multiple-person signal: patterned clothing, textured hair,
    # jewellery and shadows regularly produce false face boxes. Candidate
    # suitability beyond the primary detected face remains an admin decision.
    faces.sort(key=lambda box:int(box[2])*int(box[3]),reverse=True)
    primary=faces[0]
    x,y,face_width,face_height=[int(value) for value in primary]
    face_ratio=(face_width*face_height)/float(width*height)
    if face_ratio<0.055:
        raise ValueError("The face is too small. Crop closer so the face is clearly visible.")
    if face_ratio>0.62:
        raise ValueError("The face is cropped too closely. Include the full head and some background.")
    face_center_x=x+face_width/2
    face_center_y=y+face_height/2
    if abs(face_center_x-width/2)>width*0.22 or not height*0.22<=face_center_y<=height*0.58:
        raise ValueError("Center the applicant's face in the passport-photo frame and crop again.")

    face_gray=gray[max(0,y):min(height,y+face_height),max(0,x):min(width,x+face_width)]
    if face_gray.size==0 or cv2.Laplacian(face_gray,cv2.CV_64F).var()<12:
        raise ValueError("The face appears blurred. Upload a sharper photograph with good lighting.")

    return data,"image/jpeg"

def hierarchy_rows():
    try:
        with open(COUNTY_MAIN,encoding="utf-8-sig",errors="replace",newline="") as f:
            return list(csv.DictReader(f))
    except Exception:
        return []

def hierarchy_payload():
    rows=hierarchy_rows()
    return {
      "counties":[{"name":r["name"],"label":r.get("label") or r["name"]} for r in rows if r.get("list_name")=="county"],
      "constituencies":[{"name":r["name"],"label":r.get("label") or r["name"],"county_key":r.get("county_key","")} for r in rows if r.get("list_name")=="constituency"],
      "wards":[{"name":r["name"],"label":r.get("label") or r["name"],"constituency_key":r.get("constituency_key","")} for r in rows if r.get("list_name")=="ward"],
    }

def voter_geography_from_membership(row):
    """Resolve a member's authoritative electoral area, preferring station code."""
    county=first_value(row,"electorals_units/county","electorals_units/selected_county","electorals_units/county_name","county")
    constituency=first_value(row,"electorals_units/constituency","electorals_units/selected_constituency","electorals_units/selected_constituency1","constituency")
    ward=first_value(row,"electorals_units/ward","electorals_units/selected_ward","electorals_units/selected_ward1","ward")
    station=first_value(row,"electorals_units/selected_poll_station1","electorals_units/poll_station_label","poll_station")
    station_code=first_value(row,"electorals_units/selected_poll_station1_code","electorals_units/poll_station_code","poll_station_code")

    rows=hierarchy_rows()
    counties={norm(r.get("name")):r for r in rows if r.get("list_name")=="county"}
    constituencies={norm(r.get("name")):r for r in rows if r.get("list_name")=="constituency"}
    wards={norm(r.get("name")):r for r in rows if r.get("list_name")=="ward"}
    stations=[r for r in rows if r.get("list_name")=="poll_station"]
    matches=[]
    code_digits=re.sub(r"\D+","",station_code)
    if code_digits:
        matches=[r for r in stations if re.sub(r"\D+","",str(r.get("poll_station_code") or ""))==code_digits]
    if not matches and station:
        matches=[r for r in stations if norm(r.get("name"))==norm(station) or norm(r.get("label"))==norm(station)]
    # Direct Kobo geography safely disambiguates a repeated polling-station name.
    if len(matches)>1 and ward:
        matches=[r for r in matches if norm(r.get("ward_key"))==norm(ward)]
    if len(matches)==1:
        ward_row=wards.get(norm(matches[0].get("ward_key")),{})
        constituency_row=constituencies.get(norm(ward_row.get("constituency_key")),{})
        county_row=counties.get(norm(constituency_row.get("county_key")),{})
        ward=ward_row.get("name") or ward
        constituency=constituency_row.get("name") or constituency
        county=county_row.get("name") or county
    return {
        "county":county,"constituency":constituency,"ward":ward,
        "polling_station":station,"polling_station_code":station_code,
        "geography_verified":bool(county and constituency and ward)
    }

def application_area_error(position,county,constituency,ward,member):
    if position_scope(position)=="national":
        return ""
    voter_county=member.get("county","")
    voter_constituency=member.get("constituency","")
    voter_ward=member.get("ward","")
    if not member.get("geography_verified"):
        return "Your voter county, constituency and ward could not be verified from Membership Registration. Update the voter registration record before applying for a position tied to an electoral area."
    if norm(county)!=norm(voter_county):
        return f"This application is not allowed. You are registered as a voter in {voter_county}, not {county or 'the selected county'}."
    if position=="mna" and norm(constituency)!=norm(voter_constituency):
        return f"This MNA application is not allowed. You are registered as a voter in {voter_constituency} Constituency."
    if position=="mca" and (norm(constituency)!=norm(voter_constituency) or norm(ward)!=norm(voter_ward)):
        return f"This MCA application is not allowed. You are registered as a voter in {voter_ward} Ward, {voter_constituency} Constituency."
    return ""

def position_scope(position):
    return dict((k,scope) for k,_,scope in POSITIONS).get(position,"national")


def kobo_headers():
    return {"Authorization": f"Token {KOBO_API_TOKEN}"}

def first_value(row, *keys):
    for key in keys:
        value=row.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""

def _lookup_membership_kobo(national_id):
    """Return the most recent live Kobo membership record for a National ID."""
    if not MEMBERSHIP_ASSET_UID or not KOBO_API_TOKEN:
        raise RuntimeError("Kobo Membership Registration connection is not configured in Render.")

    url=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/data/"
    query={"basics/national_id_no": str(national_id).strip()}
    r=requests.get(
        url,
        headers=kobo_headers(),
        params={"query": __import__("json").dumps(query)},
        timeout=25
    )
    r.raise_for_status()
    payload=r.json()
    rows=payload.get("results", payload if isinstance(payload, list) else [])
    if not rows:
        return None

    # Prefer the newest submission when duplicates exist.
    rows=sorted(rows, key=lambda x: str(x.get("_submission_time","")), reverse=True)
    row=rows[0]

    first=first_value(
        row,
        "members_particulars/first_name",
        "basics/first_name",
        "first_name"
    )
    other=first_value(
        row,
        "members_particulars/other_names",
        "members_particulars/other_name",
        "basics/other_names",
        "other_names"
    )
    surname=first_value(
        row,
        "members_particulars/surname",
        "members_particulars/last_name",
        "basics/surname",
        "surname"
    )
    full_name=" ".join(x for x in [first, other, surname] if x).strip()
    if not full_name:
        full_name=first_value(
            row,
            "members_particulars/full_name",
            "basics/full_name",
            "full_name",
            "name"
        )

    phone=first_value(
        row,
        "basics/phone_no",
        "basics/phone_number",
        "members_particulars/phone_no",
        "members_particulars/phone_number",
        "phone_no",
        "phone_number",
        "phone"
    )
    email=first_value(
        row,
        "basics/email",
        "basics/email_address",
        "members_particulars/email",
        "members_particulars/email_address",
        "email",
        "email_address"
    )
    membership_no=first_value(
        row,
        "members_particulars/odm_membership_no",
        "members_particulars/membership_no",
        "odm_membership_no",
        "membership_no"
    )
    date_of_birth=first_value(
        row,
        "basics/dob","basics/date_of_birth",
        "members_particulars/dob","members_particulars/date_of_birth",
        "dob","date_of_birth"
    )
    gender=first_value(
        row,
        "basics/gender","basics/sex",
        "members_particulars/gender","members_particulars/sex",
        "gender","sex"
    )

    geography=voter_geography_from_membership(row)
    return {
        "national_id": first_value(row, "basics/national_id_no", "national_id_no") or str(national_id).strip(),
        "full_name": full_name,
        "phone": phone,
        "date_of_birth": date_of_birth,
        "gender": gender,
        "email": email,
        "membership_no": membership_no,
        "submission_id": row.get("_id"),
        **geography
    }

def _kobo_media_files():
    results=[]
    url=f"{KOBO_BASE_URL}/api/v2/assets/{MEMBERSHIP_ASSET_UID}/files/"
    while url:
        response=requests.get(url,headers=kobo_headers(),timeout=30)
        response.raise_for_status()
        payload=response.json()
        results.extend(payload.get("results",[]))
        url=payload.get("next")
    return results

def _load_membership_csv():
    now=time.time()
    if _MEMBERSHIP_CSV_CACHE["rows"] and now-_MEMBERSHIP_CSV_CACHE["loaded_at"]<MEMBERSHIP_CSV_CACHE_SECONDS:
        return _MEMBERSHIP_CSV_CACHE["rows"]
    content=None
    media_error=None
    if MEMBERSHIP_ASSET_UID and KOBO_API_TOKEN:
        try:
            for item in _kobo_media_files():
                filename=str((item.get("metadata") or {}).get("filename") or "").strip()
                if filename.lower()==MEMBERSHIP_CSV_FILENAME.lower() and item.get("content"):
                    response=requests.get(item["content"],headers=kobo_headers(),timeout=60)
                    response.raise_for_status()
                    content=response.content
                    break
        except Exception as exc:
            media_error=exc
    if content is None:
        local_path=os.path.join(app.root_path,MEMBERSHIP_CSV_FILENAME)
        if os.path.isfile(local_path):
            with open(local_path,"rb") as source:
                content=source.read()
        elif media_error:
            raise RuntimeError(f"Unable to load {MEMBERSHIP_CSV_FILENAME} from Kobo media: {media_error}")
        else:
            return {}
    rows={}
    for raw in csv.DictReader(StringIO(content.decode("utf-8-sig",errors="replace"))):
        row={str(k or "").strip():("" if v is None else str(v).strip()) for k,v in raw.items()}
        national_id=re.sub(r"\D","",row.get("national_id_no",""))
        if national_id:
            rows[national_id]=row
    _MEMBERSHIP_CSV_CACHE.update(loaded_at=now,rows=rows)
    return rows

def _membership_from_csv(national_id):
    row=_load_membership_csv().get(re.sub(r"\D","",str(national_id or "")))
    if not row:
        return None
    geography=voter_geography_from_membership(row)
    return {
        "national_id":row.get("national_id_no",""),
        "full_name":" ".join(filter(None,[row.get("first_name"),row.get("middle_name"),row.get("surname")])).strip(),
        "phone":row.get("phone_no",""),
        "date_of_birth":row.get("dob","") or row.get("date_of_birth",""),
        "gender":row.get("gender",""),
        "email":row.get("email",""),
        "membership_no":row.get("odm_membership_no",""),
        "submission_id":"membership-csv:"+row.get("national_id_no",""),
        "membership_source":MEMBERSHIP_CSV_FILENAME,
        **geography,
    }

def _membership_from_master_register(national_id, *, include_inactive=False):
    """Read the authoritative voter record imported into PostgreSQL."""
    if not MASTER_REGISTER_DATABASE_URL:
        raise RuntimeError("MASTER_REGISTER_DATABASE_URL is not configured in Render.")
    normalized=re.sub(r"\D","",str(national_id or ""))
    if not normalized:
        return None
    with psycopg.connect(
        MASTER_REGISTER_DATABASE_URL,
        row_factory=dict_row,
        connect_timeout=3,
        options="-c statement_timeout=5000",
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT national_id,party_membership_number,first_name,middle_name,
                                  surname,full_name,phone,date_of_birth,gender,county,constituency,ward,
                                  polling_station,polling_station_code,active
                           FROM master_voters
                           WHERE national_id=%s AND (active OR %s) LIMIT 1""",(normalized,include_inactive))
            row=cur.fetchone()
    if not row:
        return None
    if include_inactive and not row["active"]:
        return {"active":False}
    full_name=str(row.get("full_name") or "").strip() or " ".join(
        str(row.get(key) or "").strip()
        for key in ("first_name","middle_name","surname")
        if str(row.get(key) or "").strip()
    )
    county=str(row.get("county") or "").strip()
    constituency=str(row.get("constituency") or "").strip()
    ward=str(row.get("ward") or "").strip()
    return {
        "national_id":str(row.get("national_id") or normalized).strip(),
        "full_name":full_name,
        "phone":str(row.get("phone") or "").strip(),
        "date_of_birth":str(row.get("date_of_birth") or "").strip(),
        "gender":str(row.get("gender") or "").strip(),
        "email":"",
        "membership_no":str(row.get("party_membership_number") or "").strip(),
        "county":county,
        "constituency":constituency,
        "ward":ward,
        "polling_station":str(row.get("polling_station") or "").strip(),
        "polling_station_code":str(row.get("polling_station_code") or "").strip(),
        "geography_verified":bool(county and constituency and ward),
        "submission_id":"master-voters:"+normalized,
        "membership_source":"postgresql_master_voters",
    }

def membership_demographic(value):
    value=str(value or "").strip()
    return "" if value.casefold() in {"none","null","nan","n/a"} else value


def fill_membership_demographics(member, national_id):
    fields=("date_of_birth","gender")
    missing=[field for field in fields if not membership_demographic(member.get(field))]
    if not missing:
        return member
    # The imported master row can be older than the membership CSV. Use the
    # matching CSV record for missing demographics, without changing eligibility.
    try:
        legacy=_membership_from_csv(national_id) or {}
    except (RuntimeError, OSError):
        legacy={}
    return {**member, **{field:membership_demographic(legacy.get(field)) for field in missing}}


def lookup_membership(national_id, *, reject_inactive=False):
    """Use master_voters first, then retain eligible pre-migration Kobo members."""
    if MASTER_REGISTER_DATABASE_URL:
        try:
            member=_membership_from_master_register(national_id, include_inactive=reject_inactive)
        except Exception as exc:
            if MASTER_REGISTER_STRICT or reject_inactive:
                raise RuntimeError("Unable to contact the new master voters register. Please try again.") from exc
            member=None
        if member:
            return None if member.get("active") is False else fill_membership_demographics(member,national_id)
    elif MASTER_REGISTER_STRICT:
        raise RuntimeError("MASTER_REGISTER_DATABASE_URL is not configured in Render.")
    live_error=None
    try:
        member=_lookup_membership_kobo(national_id)
        if member:
            member["membership_source"]="kobo_submission"
            return fill_membership_demographics(member,national_id)
    except Exception as exc:
        live_error=exc
    member=_membership_from_csv(national_id)
    if member:
        return member
    if live_error:
        raise live_error
    return None


def existing_candidate_for_national_id(national_id, exclude_candidate_id=None, party_code=None):
    code=normalized_party_code(party_code or (candidate_session_party_code() if candidate_logged_in() else active_candidate_party_code()))
    q=Candidate.query.filter_by(national_id=str(national_id).strip(),party_code=code)
    if exclude_candidate_id is not None:
        q=q.filter(Candidate.id != exclude_candidate_id)
    return q.first()

def candidate_dict(c):
    return {
      "id":c.id,
      "candidate_id":c.candidate_id,
      "party_code":normalized_party_code(c.party_code),
      "full_name":c.full_name,
      "national_id":c.national_id or "",
      "phone":c.phone or "",
      "date_of_birth":c.date_of_birth or "",
      "gender":c.gender or "",
      "email":c.email or "",
      "membership_no":c.membership_no or "",
      "living_with_disability":bool(c.living_with_disability),
      "public_officer_recently_resigned":bool(c.public_officer_recently_resigned),
      "ever_declared_bankrupt":bool(c.ever_declared_bankrupt),
      "sentence_decision_appealed":bool(c.sentence_decision_appealed),
      "chapter_six_conviction_appealed":bool(c.chapter_six_conviction_appealed),
      "position":c.position,
      "county":c.county or "",
      "constituency":c.constituency or "",
      "ward":c.ward or "",
      "bio":c.bio or "",
      "status":c.status,
      "approval_status":c.approval_status,
      "photo_url":url_for("candidate_photo",candidate_id=c.id,_external=True) if c.photo else None
    }

def render_candidate_form_page(candidate=None, **context):
    self_service=not logged_in()
    raw_member=session.get("candidate_member",{})
    verified_member=dict(raw_member) if isinstance(raw_member,dict) else {}
    required_member_fields=("national_id","full_name","phone","date_of_birth","gender","email","membership_no","county","constituency","ward","polling_station","polling_station_code")
    for field in required_member_fields:
        verified_member[field]=str(verified_member.get(field,"") or "")
    verified_member["geography_verified"]=bool(verified_member.get("geography_verified"))

    # Candidates who remained logged in across the V1.13 deployment have an
    # older session without voter-area fields. Refresh it transparently instead
    # of allowing an Undefined value to trigger an HTTP 500 in the template.
    if self_service and candidate_logged_in() and (
        not verified_member["geography_verified"] or
        any(not membership_demographic(verified_member.get(field)) for field in ("date_of_birth","gender"))
    ):
        try:
            refreshed=lookup_membership(candidate_session_national_id())
            if refreshed and (
                not verified_member["phone"] or
                hmac.compare_digest(phone_key(refreshed.get("phone","")),phone_key(verified_member["phone"]))
            ):
                verified_member={
                    field:(bool(refreshed.get(field)) if field=="geography_verified" else str(refreshed.get(field,"") or ""))
                    for field in (*required_member_fields,"geography_verified")
                }
                session["candidate_member"]=verified_member
        except Exception:
            # Safe empty defaults keep the page usable. The save route performs
            # a fresh authoritative lookup and blocks unverifiable geography.
            pass
    list_locked=candidate_list_is_final()
    payment_state,payment_missing=candidate_nomination_payment_state(candidate,list_locked)
    if payment_state=="ready" and (context.get("error") or context.get("upload_errors")):
        payment_state="incomplete"
    principal = linked_principal(candidate, candidate.principal_aspirant_id) if candidate else None
    running_mate_portrait = None
    if principal:
        running_mate_portrait = {
            "name": principal.full_name,
            "photo_url": url_for("running_mate_photo", code=principal.candidate_id) if principal.photo else None,
            "position": "Governor" if principal.position == "governor" else "President",
        }
    return render_template(
        "candidate_form.html",
        candidate=candidate,
        running_mate_portrait=running_mate_portrait,
        linked_deputy=deputy_portrait_context(candidate) if self_service else None,
        positions=[option for option in POSITIONS
                   if option in APPLICATION_POSITIONS or (candidate and option[0] == candidate.position)],
        self_service=self_service,
        verified_member=verified_member,
        register_date_of_birth=membership_demographic(verified_member.get("date_of_birth")),
        register_gender=membership_demographic(verified_member.get("gender")),
        list_locked=list_locked,
        pdf_documents=PDF_DOCUMENTS,
        nomination_fees=ODM_NOMINATION_FEES if normalized_party_code(
            candidate.party_code if candidate else candidate_session_party_code()
        )=="ODM" else {},
        nomination_fee_date=datetime.now(ZoneInfo("Africa/Nairobi")).date().isoformat(),
        nomination_payment_state=payment_state,
        nomination_payment_missing=payment_missing,
        nomination_payment_options=receipt_payment_options(candidate,list_locked),
        governor_pdf_document=GOVERNOR_PDF_DOCUMENT,
        plwd_pdf_document=PLWD_PDF_DOCUMENT,
        public_officer_pdf_document=PUBLIC_OFFICER_PDF_DOCUMENT,
        bankruptcy_pdf_document=BANKRUPTCY_PDF_DOCUMENT,
        appeal_review_pdf_document=APPEAL_REVIEW_PDF_DOCUMENT,
        chapter_six_appeal_pdf_document=CHAPTER_SIX_APPEAL_PDF_DOCUMENT,
        rejection_document_keys=candidate_rejection_keys(candidate) if candidate else [],
        rejection_document_labels=candidate_rejection_labels(candidate) if candidate else [],
        application_progress=candidate_application_progress(candidate),
        **context
    )

@app.get("/main-dashboard")
@app.get("/navigation")
def main_navigation_dashboard():
    party_code=active_candidate_party_code()
    candidate_entry="uda_candidate_register" if party_code=="UDA" else "odm_candidate_register"
    services=[
        {"group":"Registration & Lookup","title":"Voters Registration","description":"Register as a voter or check and update your voter registration.","url":service_url(VOTING_SYSTEM_BASE_URL,"membership"),"icon":"MEM"},
        {"group":"Registration & Lookup","title":"Official ODM Membership Registration","description":"Open the official ODM membership website to register through ODM Membership.","url":OFFICIAL_ODM_MEMBERSHIP_URL,"icon":"ODM","external":True},
        {"group":"Registration & Lookup","title":party_code+" Aspirant Registration","description":"Start an aspirant application or access an existing "+party_code+" application.","url":url_for(candidate_entry),"icon":"ASP"},
        {"group":"Registration & Lookup","title":"Aspirants Agent Assignment","description":"Assign one authorized agent per polling station in your contest area.","url":url_for("candidate_agents"),"icon":"AGT"},
        {"group":"Registration & Lookup","title":"View Registered Aspirants","description":"View aspirant names and photographs by area and position.","url":url_for("public_candidate_applicants"),"icon":"LIST"},
        {"group":"Polling Terminals","title":"ID to Serial Number Lookup","description":"Sign in to the polling-station lookup terminal and retrieve a voter serial number.","url":service_url(VOTING_SYSTEM_BASE_URL,"id-serial-lookup"),"icon":"ID"},
        {"group":"Registration & Lookup","title":"Voters/Polling Center Lookup","description":"Use a National ID to find the voter's registered name and polling centre.","url":service_url(VOTING_SYSTEM_BASE_URL,"voter-polling-center-lookup"),"icon":"LOC"},
        {"group":"Polling Terminals","title":"Entrance Verification Terminal","description":"Log in to verify voters before they proceed to vote.","url":service_url(VERIFICATION_SYSTEM_BASE_URL,"login"),"icon":"VER"},
        {"group":"Polling Terminals","title":"Voting Terminal","description":"Log in to the station voting terminal after entrance verification is active.","url":service_url(VOTING_SYSTEM_BASE_URL,"terminal-login"),"icon":"VOTE"},
        {"group":"Polling Terminals","title":"Terminals License","description":"Choose a polling stream and pay KES 2,600 by M-PESA for its three terminal credentials.","url":service_url(VOTING_SYSTEM_BASE_URL,"stream-licences")+"/","icon":"LIC"},
        {"group":"Results Dashboards","title":"Gubernatorial Results","description":"Open the Gubernatorial nomination results dashboard.","url":RESULT_DASHBOARD_URLS["gubernatorial"],"icon":"G"},
        {"group":"Results Dashboards","title":"Senatorial Results","description":"Open the Senatorial nomination results dashboard.","url":RESULT_DASHBOARD_URLS["senatorial"],"icon":"S"},
        {"group":"Results Dashboards","title":"Women Representative Results","description":"Open the Women Representative nomination results dashboard.","url":RESULT_DASHBOARD_URLS["women_representative"],"icon":"WR"},
        {"group":"Results Dashboards","title":"MNA Results","description":"Open the Member of National Assembly results dashboard.","url":RESULT_DASHBOARD_URLS["mna"],"icon":"MNA"},
        {"group":"Results Dashboards","title":"MCA Results","description":"Open the Member of County Assembly results dashboard.","url":RESULT_DASHBOARD_URLS["mca"],"icon":"MCA"},
    ]
    groups=[]
    for name in ("Registration & Lookup","Polling Terminals","Results Dashboards"):
        groups.append((name,[item for item in services if item["group"]==name]))
    return render_template("main_dashboard.html",groups=groups)

def competitor_gallery_scope(national_id, party_code):
    if not national_id:
        return None, None, ()
    applicant=Candidate.query.filter_by(
        national_id=national_id,party_code=party_code,status="active"
    ).with_entities(
        Candidate.id,Candidate.full_name,Candidate.position,Candidate.county,Candidate.constituency,Candidate.ward,
    ).first()
    if not applicant:
        return None, None, ()
    contest=next(((label,scope) for key,label,scope in POSITIONS if key==applicant.position),None)
    if not contest:
        return applicant, None, ()
    fields={
        "national":(), "county":("county",), "constituency":("county","constituency"),
        "ward":("county","constituency","ward"),
    }[contest[1]]
    if any(not str(getattr(applicant,field) or "").strip() for field in fields):
        return applicant, None, ()
    return applicant, contest, fields


def competitor_gallery_query(applicant, party_code, fields):
    query=Candidate.query.filter(
        Candidate.party_code==party_code,
        Candidate.position==applicant.position,
        Candidate.status=="active",
        (Candidate.id == applicant.id) | Candidate.approval_status.in_(("pending","approved")),
    )
    for field in fields:
        query=query.filter(func.lower(func.trim(getattr(Candidate,field)))==getattr(applicant,field).strip().lower())
    return query


def gallery_request_context():
    uda = request.endpoint.startswith("uda_")
    return ("UDA" if uda else active_candidate_party_code()), ("uda_" if uda else "")


@app.get("/uda/candidate-applicants", endpoint="uda_public_candidate_applicants")
@app.get("/candidate-applicants")
@app.get("/public/candidate-applicants")
def public_candidate_applicants():
    party, prefix = gallery_request_context()
    national_id=session.get("public_gallery_voter_id")
    if not national_id or session.get("public_gallery_party") != party:
        return redirect(url_for(prefix+"public_candidate_applicants_login"))
    applicant,contest,fields=competitor_gallery_scope(national_id,party)
    if not applicant:
        for key in ("public_gallery_voter_id","public_gallery_voter_name","public_gallery_logout_csrf","public_gallery_party"):
            session.pop(key,None)
        session["public_gallery_error"]="An active aspirant application is required to view competitors for the current party."
        return redirect(url_for(prefix+"public_candidate_applicants_login"))

    contest_aspirants=[]
    if contest:
        contest_aspirants=competitor_gallery_query(applicant,party,fields).with_entities(
            Candidate.id,Candidate.full_name,Candidate.approval_status,
            (func.length(Candidate.photo)>0).label("has_photo"),
        ).order_by(Candidate.full_name,Candidate.id).all()
    response=app.make_response(render_template(
        "public_candidate_applicants.html", candidates=contest_aspirants,
        applicant=applicant, party=party, gallery_route_prefix=prefix, contest_title=contest[0] if contest else "",
        contest_area=" · ".join(getattr(applicant,field).replace("_"," ").title() for field in reversed(fields))
            if fields else "National" if contest else "",
        gallery_logout_csrf=session.setdefault("public_gallery_logout_csrf",secrets.token_urlsafe(24)),
    ))
    response.headers["Cache-Control"]="private, no-store"
    return response


@app.get("/uda/candidate-applicants/photo/<int:candidate_id>", endpoint="uda_competitor_gallery_photo")
@app.get("/candidate-applicants/photo/<int:candidate_id>")
def competitor_gallery_photo(candidate_id):
    party, _ = gallery_request_context()
    if session.get("public_gallery_party") != party:
        abort(404)
    applicant,contest,fields=competitor_gallery_scope(session.get("public_gallery_voter_id"),party)
    if not contest:
        abort(404)
    row=competitor_gallery_query(applicant,party,fields).filter(Candidate.id==candidate_id).with_entities(
        Candidate.photo,Candidate.photo_mime,
    ).first_or_404()
    if not row.photo:
        abort(404)
    response=Response(row.photo,content_type=row.photo_mime or "image/jpeg")
    response.headers["Cache-Control"]="private, no-store"
    response.headers["X-Content-Type-Options"]="nosniff"
    return response


@app.route("/uda/candidate-applicants/login",methods=["GET","POST"],endpoint="uda_public_candidate_applicants_login")
@app.route("/candidate-applicants/login",methods=["GET","POST"])
def public_candidate_applicants_login():
    party, prefix = gallery_request_context()
    if session.get("public_gallery_voter_id") and session.get("public_gallery_party") == party:
        return redirect(url_for(prefix+"public_candidate_applicants"))
    token=session.get("public_gallery_login_csrf") or secrets.token_urlsafe(24)
    session["public_gallery_login_csrf"]=token
    error=session.pop("public_gallery_error",None)
    if request.method=="POST":
        supplied=request.form.get("csrf_token","")
        client_key="public-gallery:"+request.headers.get("X-Forwarded-For",request.remote_addr or "").split(",")[0].strip()
        national_id=request.form.get("national_id","").strip()
        phone=request.form.get("phone","").strip()
        if not supplied or not hmac.compare_digest(supplied,token):
            error="Security token expired. Reload the page and try again."
        elif candidate_login_rate_limited(client_key):
            error="Too many unsuccessful attempts. Please wait 15 minutes before trying again."
        elif not national_id.isdigit() or not phone_key(phone):
            record_candidate_login_failure(client_key)
            error="Enter a valid National ID and registered phone number."
        else:
            try:
                member=lookup_membership(national_id)
                registered_phone=phone_key((member or {}).get("phone",""))
                if not member or not registered_phone or not hmac.compare_digest(registered_phone,phone_key(phone)):
                    record_candidate_login_failure(client_key)
                    error="The National ID and phone number do not match an active registered voter."
                elif not competitor_gallery_scope(national_id,party)[0]:
                    error="An active aspirant application is required to view competitors for the current party."
                else:
                    _CANDIDATE_LOGIN_ATTEMPTS.pop(client_key,None)
                    session["public_gallery_voter_id"]=national_id
                    session["public_gallery_party"]=party
                    session.pop("public_gallery_logout_csrf",None)
                    session.pop("public_gallery_login_csrf",None)
                    return redirect(url_for(prefix+"public_candidate_applicants"))
            except Exception:
                app.logger.exception("Public aspirant gallery voter login failed")
                error="The voters register could not be checked. Please try again."
    return render_template("public_candidate_applicants_login.html",error=error,csrf_token=token,gallery_route_prefix=prefix)

@app.post("/uda/candidate-applicants/logout",endpoint="uda_public_candidate_applicants_logout")
@app.post("/candidate-applicants/logout")
def public_candidate_applicants_logout():
    party, prefix = gallery_request_context()
    if session.get("public_gallery_party") != party:
        abort(400)
    supplied=request.form.get("csrf_token","")
    expected=session.get("public_gallery_logout_csrf","")
    if not supplied or not expected or not hmac.compare_digest(supplied,expected):
        abort(400)
    for key in ("public_gallery_voter_id","public_gallery_voter_name","public_gallery_logout_csrf","public_gallery_party"):
        session.pop(key,None)
    return redirect(url_for(prefix+"public_candidate_applicants_login"))

@app.get("/candidate-applicants/banner/<party_code>")
def public_candidate_applicant_banner(party_code):
    """Serve the filter-selected banner without the global brand rewriter."""
    filename="brand_uda_header.png" if normalized_party_code(party_code)=="UDA" else "odm_orange_voting_banner.png"
    response=send_from_directory(app.static_folder,filename,max_age=3600)
    response.headers["X-Content-Type-Options"]="nosniff"
    return response

@app.get("/login")
def login():
    return render_template("login.html")

@app.post("/login")
def login_post():
    u=request.form.get("username","")
    p=request.form.get("password","")
    ok=(u==AUTH_USERNAME and AUTH_PASSWORD_HASH and check_password_hash(AUTH_PASSWORD_HASH,p))
    if not ok:
        return render_template("login.html",error="Invalid username or password.")
    session.clear()
    session["admin"]=True
    return redirect(url_for("dashboard"))

@app.route("/odm/candidate-access",methods=["GET","POST"],endpoint="odm_candidate_access")
@app.route("/uda/candidate-access",methods=["GET","POST"],endpoint="uda_candidate_access")
@app.route("/candidate-access",methods=["GET","POST"])
def candidate_access():
    if request.method=="GET":
        return render_template("candidate_access.html",message=session.pop("candidate_entry_message",None))
    client_key=request.headers.get("X-Forwarded-For",request.remote_addr or "").split(",")[0].strip()
    if candidate_login_rate_limited(client_key):
        return render_template("candidate_access.html",error="Too many unsuccessful attempts. Please wait 15 minutes before trying again."),429
    national_id=request.form.get("national_id","").strip()
    phone=request.form.get("phone","").strip()
    if not national_id.isdigit() or not phone_key(phone):
        record_candidate_login_failure(client_key)
        return render_template("candidate_access.html",error="Enter a valid National ID and registered phone number."),400
    try:
        member=lookup_membership(national_id)
    except requests.RequestException:
        return render_template("candidate_access.html",error="Unable to contact the membership lookup sources. Please try again."),502
    except RuntimeError as exc:
        return render_template("candidate_access.html",error=str(exc)),500
    registered_phone=phone_key((member or {}).get("phone",""))
    if not member or not registered_phone or not hmac.compare_digest(registered_phone,phone_key(phone)):
        record_candidate_login_failure(client_key)
        return render_template("candidate_access.html",error="The National ID and phone number do not match the membership record."),403
    entry_party=explicit_candidate_entry_party()
    party_code=entry_party or active_candidate_party_code()
    if not existing_candidate_for_national_id(national_id,party_code=party_code):
        if request.args.get("next")=="agents":
            return render_template("candidate_access.html",error="No aspirant application was found for this National ID. Agent assignments are available to approved aspirants."),404
        return render_template("candidate_access.html",error="No aspirant application was found for this National ID. Select New Aspirant Application to apply."),404
    _CANDIDATE_LOGIN_ATTEMPTS.pop(client_key,None)
    session.clear()
    session["candidate_national_id"]=national_id
    session["candidate_party_code"]=party_code
    session["candidate_entry_party_pinned"]=bool(entry_party)
    session["candidate_member"]={k:(member.get(k,False) if k=="geography_verified" else str(member.get(k,"") or "")) for k in ("national_id","full_name","phone","date_of_birth","gender","email","membership_no","county","constituency","ward","polling_station","polling_station_code","geography_verified")}
    return redirect(url_for("candidate_agents" if request.args.get("next")=="agents" else "candidate_home"))

@app.route("/odm/candidate/register",methods=["GET","POST"],endpoint="odm_candidate_register")
@app.route("/uda/candidate/register",methods=["GET","POST"],endpoint="uda_candidate_register")
@app.route("/candidate/register",methods=["GET","POST"])
def candidate_register():
    if request.method=="GET":
        return render_template("candidate_register.html")
    client_key=request.headers.get("X-Forwarded-For",request.remote_addr or "").split(",")[0].strip()
    if candidate_login_rate_limited(client_key):
        return render_template("candidate_register.html",error="Too many unsuccessful attempts. Please wait 15 minutes before trying again."),429
    national_id=request.form.get("national_id","").strip()
    phone=request.form.get("phone","").strip()
    if not national_id.isdigit() or not phone_key(phone):
        record_candidate_login_failure(client_key)
        return render_template("candidate_register.html",error="Enter a valid National ID and registered phone number."),400
    try:
        member=lookup_membership(national_id)
    except requests.RequestException:
        return render_template("candidate_register.html",error="Unable to contact the membership lookup sources. Please try again."),502
    except RuntimeError as exc:
        return render_template("candidate_register.html",error=str(exc)),500
    registered_phone=phone_key((member or {}).get("phone",""))
    if not member or not registered_phone or not hmac.compare_digest(registered_phone,phone_key(phone)):
        record_candidate_login_failure(client_key)
        return render_template("candidate_register.html",error="The National ID and phone number do not match the membership record."),403
    entry_party=explicit_candidate_entry_party()
    party_code=entry_party or active_candidate_party_code()
    other_party="ODM" if party_code=="UDA" else "UDA"
    if existing_candidate_for_national_id(national_id,party_code=other_party):
        return render_template("candidate_register.html",error="This National ID already has an application with another party."),409
    existing=existing_candidate_for_national_id(national_id,party_code=party_code)
    if existing:
        return render_template("candidate_register.html",error=f"This National ID already has an aspirant application {existing.candidate_id}. Use View Application Status to open it."),409
    if portal_state(party_code).candidate_list_final:
        return render_template("candidate_list_final.html"),423
    _CANDIDATE_LOGIN_ATTEMPTS.pop(client_key,None)
    session.clear()
    session["candidate_national_id"]=national_id
    session["candidate_party_code"]=party_code
    session["candidate_entry_party_pinned"]=bool(entry_party)
    session["candidate_member"]={k:(member.get(k,False) if k=="geography_verified" else str(member.get(k,"") or "")) for k in ("national_id","full_name","phone","date_of_birth","gender","email","membership_no","county","constituency","ward","polling_station","polling_station_code","geography_verified")}
    return redirect(url_for("candidate_new"))

@app.get("/candidate/logout")
def candidate_logout():
    session.clear()
    if request.args.get("next")=="agents":
        return redirect(url_for("candidate_access",next="agents"))
    return redirect(url_for("candidate_access"))

AGENT_AREA_FIELDS = ("county", "constituency", "ward")
AGENT_STATIONS_PER_PAGE = 40


def editable_candidate_agent_scope(lock=False):
    query = db.session.query(Candidate.id, Candidate.full_name, Candidate.position, Candidate.county,
                             Candidate.constituency, Candidate.ward, Candidate.email,
                             (func.length(Candidate.photo) > 0).label("has_photo")).filter_by(
        national_id=candidate_session_national_id(), party_code=candidate_session_party_code(),
        status="active", approval_status="approved",
    )
    if lock:
        query = query.with_for_update()
    return query.order_by(Candidate.id).first()


def filter_agent_stations(stations, defaults=None):
    remaining = stations
    options = {}
    selected = {}
    for field in AGENT_AREA_FIELDS:
        choices = {station["keys"][field]: station["labels"][field] for station in remaining.values()}
        options[field] = sorted(choices.items(), key=lambda item: item[1].casefold())
        value = request.args.get(field, (defaults or {}).get(field, ""))
        selected[field] = value if value in choices else ""
        if selected[field]:
            remaining = {key: row for key, row in remaining.items() if row["keys"][field]==value}
    return remaining, options, selected


@lru_cache(maxsize=1)
def initialize_candidate_agent_store(database_url):
    def legacy_rows():
        return [tuple(row) for row in db.session.query(
            CandidateAgent.candidate_id, CandidateAgent.station_key, CandidateAgent.full_name,
            CandidateAgent.national_id, CandidateAgent.phone, CandidateAgent.updated_at,
        ).all()]
    with agent_assignments.connect(database_url) as conn:
        agent_assignments.initialize(conn, legacy_rows)


@app.route("/candidate/agents", methods=["GET", "POST"])
def candidate_agents():
    if not candidate_logged_in():
        if logged_in():
            return redirect(url_for("authorized_candidate_agents"))
        return redirect(url_for("candidate_access", next="agents"))
    # A simultaneous administrator login never broadens a candidate's area.
    if not session.get("candidate_entry_party_pinned") and candidate_session_party_code()!=active_candidate_party_code():
        return redirect(url_for("candidate_access", next="agents"))
    candidate = editable_candidate_agent_scope(lock=request.method=="POST" and request.form.get("action")!="verify")
    if candidate is None:
        return render_template("candidate_agents.html", error="An active, approved aspirant application is required."),403
    try:
        directory = polling_stations(COUNTY_MAIN)
        initialize_candidate_agent_store(MASTER_REGISTER_DATABASE_URL)
    except (OSError, ValueError, KeyError, RuntimeError, psycopg.Error):
        app.logger.exception("Aspirant agent register unavailable")
        return render_template("candidate_agents.html", error="The polling-station directory or master voters register is temporarily unavailable."),503

    position = next(((label, scope) for key, label, scope in POSITIONS if key==candidate.position), None)
    if not position:
        return render_template("candidate_agents.html", error="This application has no recognized contest area."),409
    title, scope = position
    agent_scope = "constituency" if candidate.position in {"governor","senator","woman_rep"} else scope
    stations = {key: row for key, row in directory.items() if permitted_station(candidate, row, scope)}
    contest_fields = AGENT_AREA_FIELDS[:{"national": 0, "county": 1, "constituency": 2, "ward": 3}[scope]]
    contest_station = next(iter(stations.values()), None)
    defaults = {field: contest_station["keys"][field] for field in contest_fields} if contest_station else {}
    filtered, options, selected = filter_agent_stations(stations, defaults)
    filter_areas = sorted({
        tuple((row["keys"][field], row["labels"][field]) for field in AGENT_AREA_FIELDS)
        for row in stations.values()
    })
    filtered = filtered if scope!="national" or selected["county"] else {}
    ordered = sorted(filtered, key=lambda key: (
        *(filtered[key]["labels"][field].casefold() for field in AGENT_AREA_FIELDS),
        filtered[key]["name"].casefold(), key,
    ))
    total = len(ordered)
    pages = max(1, (total + AGENT_STATIONS_PER_PAGE - 1)//AGENT_STATIONS_PER_PAGE)
    page = max(1, min(request.args.get("page", 1, type=int), pages))
    keys = ordered[(page - 1)*AGENT_STATIONS_PER_PAGE:page*AGENT_STATIONS_PER_PAGE]
    token = session.get("candidate_agents_csrf") or secrets.token_urlsafe(32)
    session["candidate_agents_csrf"] = token
    message = session.pop("candidate_agents_message", "")
    report_error = session.pop("candidate_agents_report_error", "")
    errors = {}
    attempted = {}
    verified_station = None
    error_status = 400
    if request.method=="POST":
        if not hmac.compare_digest(request.form.get("csrf_token", "").encode(), token.encode()):
            abort(403)
        station_key = request.form.get("station_key", "")
        if station_key not in stations:
            abort(403)
        if station_key not in keys:
            abort(400, "Select the polling station through the filters before saving.")
        action = request.form.get("action")
        national_id = request.form.get("national_id", "").strip()
        phone = request.form.get("phone", "").strip()[:24]
        name=""
        registered_phone=""
        if action not in {"remove","verify","save"}:
            abort(400)
        try:
            with agent_assignments.connect(MASTER_REGISTER_DATABASE_URL) as conn:
                if action=="remove":
                    agent_assignments.release(conn,candidate.id,station_key)
                elif action=="verify":
                    name,registered_phone=agent_assignments.verify(conn,candidate.id,station_key,national_id,stations[station_key],agent_scope)
                    verified_station=station_key
                else:
                    agent_assignments.save(conn,candidate.id,station_key,national_id,phone,stations[station_key],agent_scope)
        except agent_assignments.AgentPhoneRequired as exc:
            name=exc.agent_name
            verified_station=station_key
            errors[station_key]=str(exc)
        except agent_assignments.AgentMissingFromMaster as exc:
            # The legacy membership sources can confirm a location mismatch.
            # Only an active master-register record can authorize assignment.
            errors[station_key]=str(exc)
            for lookup in (_membership_from_csv, _lookup_membership_kobo):
                try:
                    member=lookup(national_id)
                except (requests.RequestException, RuntimeError, OSError, ValueError):
                    continue
                if member:
                    area_error=agent_assignments.agent_area_message(member,stations[station_key],agent_scope)
                    if area_error:
                        errors[station_key]=area_error
                    else:
                        errors[station_key]="This National ID exists in the membership register but does not have an active record in the master voters register."
                    break
        except ValueError as exc:
            errors[station_key]=str(exc)
        except psycopg.errors.UniqueViolation:
            errors[station_key]="This agent already has an assignment and must be released first."
        except (RuntimeError, psycopg.Error):
            app.logger.exception("Aspirant agent assignment could not be verified or changed")
            errors[station_key]="The master voters register is temporarily unavailable. Please try again."
            error_status=503
        attempted[station_key] = {"full_name": name, "national_id": national_id,
                                  "phone": registered_phone or phone, "registered_phone": registered_phone}
        if action!="verify" and not errors:
            session["candidate_agents_message"] = ("Agent released." if action=="remove" else
                "Authorized agent saved for " + stations[station_key]["name"] + ".")
            return redirect(url_for("candidate_agents", page=page, **selected), code=303)

    try:
        with agent_assignments.connect(MASTER_REGISTER_DATABASE_URL) as conn:
            saved=conn.execute("""SELECT a.*, CASE WHEN COALESCE(v.phone,'') ~ '^[[:space:]]*$'
                      THEN '' ELSE v.phone END AS registered_phone
                FROM candidate_agent_assignments a
                LEFT JOIN master_voters v ON v.national_id=a.national_id AND v.active
                WHERE a.candidate_id=%s AND a.station_key=ANY(%s)""",(candidate.id,keys)).fetchall() if keys else []
    except (RuntimeError, psycopg.Error):
        app.logger.exception("Could not load aspirant agent assignments")
        return render_template("candidate_agents.html",error="Agent assignments are temporarily unavailable."),503
    agents = {agent["station_key"]: agent for agent in saved}
    response = app.make_response((render_template(
        "candidate_agents.html", candidate=candidate, contest_title=title, agent_scope=agent_scope,
        stations=[(key, filtered[key]) for key in keys], agents=agents, errors=errors,
        attempted=attempted, options=options, selected=selected, total=total, filter_areas=filter_areas,
        page=page, pages=pages, message=message, csrf_token=token, national=scope=="national",
        verified_station=verified_station, report_error=report_error,
    ),error_status if errors else 200))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.post("/candidate/agents/email-report")
def email_candidate_agent_report():
    if not candidate_logged_in() or (not session.get("candidate_entry_party_pinned") and candidate_session_party_code()!=active_candidate_party_code()):
        return redirect(url_for("candidate_access",next="agents"))
    token=str(session.get("candidate_agents_csrf") or "")
    if not token or not hmac.compare_digest(request.form.get("csrf_token","").encode(),token.encode()):
        abort(403)
    candidate=editable_candidate_agent_scope()
    if candidate is None:
        abort(403)
    document = request.form.get("document")
    download = document == "download-badges"
    badges = download or document == "badges"
    if not download:
        recipient = str(candidate.email or (session.get("candidate_member") or {}).get("email") or "").strip()
        if not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", recipient, flags=re.ASCII):
            session["candidate_agents_report_error"] = "No valid email address is recorded for your candidacy. Ask an administrator to check your email."
            return redirect(url_for("candidate_agents"), code=303)
    contest=next(((title,scope) for key,title,scope in POSITIONS if key==candidate.position),None)
    if contest is None:
        abort(409)
    title,scope=contest
    document_label = "agent badges" if badges else "agent report"
    try:
        stations={key: station for key,station in polling_stations(COUNTY_MAIN).items()
                  if permitted_station(candidate,station,scope)}
        if not stations:
            raise RuntimeError("No polling stations were found for this contest area.")
        initialize_candidate_agent_store(MASTER_REGISTER_DATABASE_URL)
        with agent_assignments.connect(MASTER_REGISTER_DATABASE_URL) as conn:
            agents=conn.execute("""SELECT a.station_key,a.full_name,a.national_id,a.phone,
                        (a.verified_at IS NOT NULL AND COALESCE(v.active,FALSE)
                         AND v.membership_type='Election Official') AS authorized
                  FROM candidate_agent_assignments a
                  LEFT JOIN master_voters v ON v.national_id=a.national_id
                  WHERE a.candidate_id=%s""",(candidate.id,)).fetchall()
        if badges:
            photo = db.session.query(Candidate.photo).filter_by(
                id=candidate.id, party_code=candidate_session_party_code()
            ).scalar()
            pdf = agent_report.build_badges_pdf(candidate.full_name, title, stations, agents,
                                               candidate_session_party_code(), photo=photo)
        else:
            pdf = agent_report.build_pdf(candidate.full_name, title, stations, agents)
    except RuntimeError as exc:
        session["candidate_agents_report_error"] = str(exc)
        return redirect(url_for("candidate_agents"), code=303)
    except Exception:
        app.logger.exception("Aspirant %s PDF generation failed", document_label)
        session["candidate_agents_report_error"] = f"Your {document_label} PDF could not be generated. Please try again."
        return redirect(url_for("candidate_agents"), code=303)

    if download:
        return Response(pdf, mimetype="application/pdf", headers={
            "Content-Disposition": 'attachment; filename="Polling_Station_Agent_Badges.pdf"',
            "Cache-Control": "private, no-store",
        })
    try:
        agent_report.email_pdf(recipient, pdf, badges=badges)
    except agent_report.AgentEmailError as exc:
        cause = exc.__cause__
        app.logger.warning("Aspirant email delivery failed: %s (SMTP code %s)",
                           type(cause).__name__ if cause else "configuration",
                           getattr(cause, "smtp_code", None))
        session["candidate_agents_report_error"] = str(exc)
    except Exception:
        app.logger.exception("Aspirant %s email failed", document_label)
        session["candidate_agents_report_error"] = "The PDF was generated, but the portal could not confirm email delivery."
    else:
        session["candidate_agents_message"] = f"Your {document_label} PDF was emailed to your registered address."
    return redirect(url_for("candidate_agents"),code=303)


@app.get("/admin/candidate-agents")
def authorized_candidate_agents():
    if not logged_in():
        return redirect(url_for("login"))
    try:
        directory = polling_stations(COUNTY_MAIN)
    except (OSError, ValueError, KeyError):
        app.logger.exception("Authorized aspirant agent directory unavailable")
        return render_template("candidate_agents.html", error="The polling-station directory is temporarily unavailable.", admin_roster=True),503
    filtered, options, selected = filter_agent_stations(directory)
    roster = []
    positions={key: label for key,label,_scope in POSITIONS}
    requested_position=request.args.get("position","")
    position=requested_position if requested_position in positions else ""
    station_key = request.args.get("station", "")
    station_options=sorted(filtered.items(), key=lambda item: item[1]["name"].casefold()) if selected["county"] else []
    station = filtered.get(station_key) if station_options else None
    selected_stations = {station_key: station} if station else filtered if not station_key else {}
    if selected["county"] and selected_stations:
        try:
            initialize_candidate_agent_store(MASTER_REGISTER_DATABASE_URL)
            with agent_assignments.connect(MASTER_REGISTER_DATABASE_URL) as conn:
                assignments=conn.execute("""SELECT a.* FROM candidate_agent_assignments a
                  JOIN master_voters v ON v.national_id=a.national_id
                  WHERE a.station_key=ANY(%s) AND a.verified_at IS NOT NULL
                    AND v.active AND v.membership_type='Election Official'""",(list(selected_stations),)).fetchall()
        except (RuntimeError, psycopg.Error):
            app.logger.exception("Authorized agent roster could not be loaded")
            return render_template("candidate_agents.html", error="The authorized roster is temporarily unavailable.", admin_roster=True),503
        ids={agent["candidate_id"] for agent in assignments}
        candidate_query = db.session.query(Candidate.id, Candidate.full_name, Candidate.position,
                                           Candidate.county, Candidate.constituency, Candidate.ward).filter(
            Candidate.id.in_(ids),Candidate.party_code==active_candidate_party_code(),
            Candidate.status=="active",Candidate.approval_status=="approved",
        )
        if position:
            candidate_query=candidate_query.filter(Candidate.position==position)
        candidates = {row.id:row for row in candidate_query.all()} if ids else {}
        scopes = {key: scope for key, _label, scope in POSITIONS}
        for agent in assignments:
            candidate=candidates.get(agent["candidate_id"])
            location=selected_stations[agent["station_key"]]
            if candidate and permitted_station(candidate,location,scopes.get(candidate.position)):
                roster.append((location, positions[candidate.position], candidate.full_name, agent))
        roster.sort(key=lambda row: (
            row[0]["labels"]["constituency"].casefold(),row[0]["labels"]["ward"].casefold(),
            row[0]["name"].casefold(),row[1],row[2].casefold(),
        ))
    total=len(roster)
    pages=max(1,(total+AGENT_STATIONS_PER_PAGE-1)//AGENT_STATIONS_PER_PAGE)
    page=max(1,min(request.args.get("page",1,type=int),pages))
    response = app.make_response(render_template(
        "candidate_agents.html", admin_roster=True,
        roster=roster[(page-1)*AGENT_STATIONS_PER_PAGE:page*AGENT_STATIONS_PER_PAGE],
        total=total,page=page,pages=pages,options=options,selected=selected,
        station=station,station_key=station_key,station_options=station_options,
        contest_positions=positions,selected_position=position,
    ))
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/candidate/my-application")
def candidate_home():
    if not candidate_logged_in():
        return redirect(url_for("candidate_access"))
    existing=existing_candidate_for_national_id(candidate_session_national_id())
    if existing:
        return redirect(url_for("candidate_edit",candidate_id=existing.id))
    return redirect(url_for("candidate_register"))

@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

def admin_filter_key(column):
    """Match stored labels and hierarchy keys using the same area spelling."""
    folded = func.lower(func.trim(column))
    if db.engine.dialect.name == "postgresql":
        return func.trim(func.regexp_replace(folded, "[^a-z0-9]+", "_", "g"), "_")
    return func.trim(func.replace(func.replace(folded, "-", "_"), " ", "_"), "_")


def administrative_governor_links(candidates, party_code):
    deputies = [c for c in candidates if norm(c.position) == "deputy_governor"]
    codes = {c.principal_aspirant_id.strip().upper() for c in deputies if c.principal_aspirant_id}
    if not codes:
        return {}
    governors = db.session.query(
        Candidate.id, Candidate.candidate_id, Candidate.full_name, Candidate.county,
        Candidate.approval_status, Candidate.photo.isnot(None).label("has_photo"),
        Candidate.application_date,
    ).filter(
        Candidate.party_code == party_code, Candidate.position == "governor",
        Candidate.status == "active", Candidate.candidate_id.in_(codes),
    ).all()
    by_code = {governor.candidate_id: governor for governor in governors}
    links = {}
    for deputy in deputies:
        governor = by_code.get((deputy.principal_aspirant_id or "").strip().upper())
        if not governor or norm(governor.county) != norm(deputy.county):
            continue
        links[deputy.id] = admin_ticket_portrait(governor)
    return links


def admin_ticket_portrait(aspirant):
    decision = aspirant.approval_status
    labels = {"approved": "Accepted", "rejected": "Rejected", "not_submitted": "In progress"}
    return {
        "name": aspirant.full_name,
        "status": labels.get(decision, "Pending"),
        "decision": decision if decision in {"approved", "rejected"} else "pending",
        "photo_url": url_for("candidate_photo", candidate_id=aspirant.id,
                             v=aspirant.application_date or "") if aspirant.has_photo else None,
    }


def administrative_deputy_links(candidates, party_code):
    governors = {c.candidate_id: c for c in candidates if norm(c.position) == "governor"}
    if not governors:
        return {}
    deputies = db.session.query(
        Candidate.id, Candidate.principal_aspirant_id, Candidate.full_name, Candidate.county,
        Candidate.approval_status, Candidate.photo.isnot(None).label("has_photo"),
        Candidate.application_date,
    ).filter(
        Candidate.party_code == party_code, Candidate.position == "deputy_governor",
        Candidate.status == "active", Candidate.principal_aspirant_id.in_(governors),
    ).order_by(Candidate.id.desc()).all()

    links = {}
    # Prefer a current deputy over rejected history, retaining the latest within each group.
    for deputy in sorted(deputies, key=lambda row: row.approval_status == "rejected"):
        governor = governors[deputy.principal_aspirant_id]
        if norm(governor.county) == norm(deputy.county) and governor.id not in links:
            links[governor.id] = admin_ticket_portrait(deputy)
    return links


@app.get("/")
def dashboard():
    if not logged_in():
        if candidate_logged_in():
            return redirect(url_for("candidate_home"))
        return redirect(url_for("candidate_access"))
    selected_filters={
        "county":request.args.get("county","").strip()[:160],
        "constituency":request.args.get("constituency","").strip()[:160],
        "ward":request.args.get("ward","").strip()[:160],
        "position":request.args.get("position","").strip()[:40],
    }
    party_code=active_candidate_party_code()
    # Candidate volumes can be very large. Never issue or display a nationwide
    # candidate query: an administrator must select a county first. Lower-level
    # filters may then narrow that county's saved applications, including drafts.
    county_selected=bool(selected_filters["county"])
    candidates=[]
    if county_selected:
        query=Candidate.query.filter(
            Candidate.party_code==party_code,
            admin_filter_key(Candidate.county)==norm(selected_filters["county"]),
        )
        for field in ("constituency","ward","position"):
            value=selected_filters[field]
            if value:
                query=query.filter(admin_filter_key(getattr(Candidate,field))==norm(value))
        candidates=query.order_by(Candidate.position,Candidate.constituency,Candidate.ward,Candidate.full_name).all()
    state=portal_state()
    return render_template(
        "dashboard.html",candidates=candidates,positions=POSITIONS,state=state,active_party_code=party_code,
        governor_links=administrative_governor_links(candidates,party_code),
        deputy_links=administrative_deputy_links(candidates,party_code),
        hierarchy=hierarchy_payload(),selected_filters=selected_filters,county_selected=county_selected,
        pdf_documents=PDF_DOCUMENTS,governor_pdf_document=GOVERNOR_PDF_DOCUMENT,
        plwd_pdf_document=PLWD_PDF_DOCUMENT,
        public_officer_pdf_document=PUBLIC_OFFICER_PDF_DOCUMENT,
        bankruptcy_pdf_document=BANKRUPTCY_PDF_DOCUMENT,
        appeal_review_pdf_document=APPEAL_REVIEW_PDF_DOCUMENT,
        chapter_six_appeal_pdf_document=CHAPTER_SIX_APPEAL_PDF_DOCUMENT,
        candidate_rejection_keys=candidate_rejection_keys,
        candidate_rejection_labels=candidate_rejection_labels,
        candidate_deletion_block=candidate_deletion_block,
        csrf_token=admin_csrf_token(),level2_configured=bool(LEVEL2_ADMIN_USERNAME and LEVEL2_ADMIN_PASSWORD_HASH),
        message=session.pop("candidate_admin_message",None),
        error=session.pop("candidate_admin_error",None)
    )

@app.post("/admin/candidate-list/finalize")
def finalize_candidate_list():
    auth=require_login()
    if auth:
        return auth
    if not valid_admin_csrf():
        abort(400)
    if not LEVEL2_ADMIN_USERNAME or not LEVEL2_ADMIN_PASSWORD_HASH:
        session["candidate_admin_error"]="Configure the Level 2 administrator credentials before marking the aspirant list Final."
        return redirect(url_for("dashboard"))
    state=portal_state()
    if not state.candidate_list_final:
        state.candidate_list_final=True
        state.locked_at=time.strftime("%Y-%m-%d %H:%M:%S UTC",time.gmtime())
        state.locked_by=AUTH_USERNAME
        db.session.commit()
    session["candidate_admin_message"]="Aspirant list marked FINAL. All registration and application changes are locked."
    return redirect(url_for("dashboard"))

@app.post("/admin/candidate-list/unlock")
def unlock_candidate_list():
    auth=require_login()
    if auth:
        return auth
    if not valid_admin_csrf():
        abort(400)
    username=request.form.get("level2_username","").strip()
    password=request.form.get("level2_password","")
    username_ok=bool(LEVEL2_ADMIN_USERNAME) and hmac.compare_digest(username,LEVEL2_ADMIN_USERNAME)
    try:
        password_ok=bool(LEVEL2_ADMIN_PASSWORD_HASH) and check_password_hash(LEVEL2_ADMIN_PASSWORD_HASH,password)
    except (ValueError,TypeError):
        password_ok=False
    if not username_ok or not password_ok:
        session["candidate_admin_error"]="Level 2 administrator credentials were not accepted. The aspirant list remains Final and locked."
        return redirect(url_for("dashboard"))
    state=portal_state()
    state.candidate_list_final=False
    state.locked_at=None
    state.locked_by=None
    db.session.commit()
    session["candidate_admin_message"]="Level 2 administrator unlocked the aspirant list. Editing is available again."
    return redirect(url_for("dashboard"))

def candidate_deletion_block(candidate):
    if candidate.approval_status == "approved":
        return "This application has been marked Accepted."
    if candidate.payment_receipts:
        return "A nomination payment receipt is on file."
    return ""


@app.post("/admin/candidates/<int:candidate_id>/contact")
def update_candidate_contact(candidate_id):
    auth = require_login()
    if auth:
        return auth
    if not valid_admin_csrf() or not {"email", "phone"} <= request.form.keys():
        abort(400)

    lock_aspirant_updates()
    party = active_candidate_party_code()
    state = portal_state(party)
    state = PortalState.query.filter_by(id=state.id).populate_existing().with_for_update().first_or_404()
    candidate = Candidate.query.filter_by(id=candidate_id, party_code=party).with_for_update().first_or_404()
    email = request.form["email"].strip()
    phone = request.form["phone"].strip()
    error = None
    if state.candidate_list_final:
        error = "Unlock the final aspirant list before editing contact details."
    elif email != (candidate.email or "").strip() and email and (
        len(email) > 160 or not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+", email, flags=re.ASCII)
    ):
        error = "Enter a valid email address."
    elif phone != (candidate.phone or "").strip() and phone and (
        len(phone) > 40 or not re.fullmatch(r"\+?[0-9 ()-]+", phone)
        or not 9 <= len(re.sub(r"[^0-9]", "", phone)) <= 15
    ):
        error = "Enter a valid phone number with 9 to 15 digits."

    if error is None:
        error = aspirant_contact_error(candidate.id, phone, email)
    if error:
        db.session.rollback()
        session["candidate_admin_error"] = error
    else:
        candidate.email = email
        candidate.phone = phone
        db.session.commit()
        session["candidate_admin_message"] = "Aspirant contact details updated."

    filters = {field: request.args.get(field, "").strip()[:160]
               for field in ("county", "constituency", "ward", "position")}
    return redirect(url_for("dashboard", _anchor=f"aspirant-{candidate_id}", **filters), code=303)


@app.route("/admin/candidates/<int:candidate_id>/delete", methods=["GET", "POST"])
def candidate_delete_request(candidate_id):
    auth=require_login()
    if auth:
        return auth
    party=active_candidate_party_code()
    filters={key:request.values.get(key,"").strip()[:160] for key in ("county","constituency","ward","position")}
    dashboard_url=url_for("dashboard",**{key:value for key,value in filters.items() if value})
    if request.method=="POST" and not valid_admin_csrf():
        abort(400)
    state=portal_state(party)
    query=Candidate.query.filter_by(id=candidate_id,party_code=party)
    if request.method=="POST":
        state=PortalState.query.filter_by(id=state.id).populate_existing().with_for_update().first_or_404()
        query=query.populate_existing().with_for_update()
    candidate=query.first_or_404()
    deletion=db.session.get(CandidateDeletionRequest,candidate_id)
    if deletion and (deletion.party_code!=party or deletion.candidate_code!=candidate.candidate_id):
        deletion=None
    configured=bool(LEVEL2_ADMIN_USERNAME and LEVEL2_ADMIN_PASSWORD_HASH
                    and LEVEL2_ADMIN_USERNAME.casefold()!=AUTH_USERNAME.casefold())
    blocked=candidate_deletion_block(candidate)
    error=None
    if request.method=="POST":
        action=request.form.get("action")
        if action not in {"request","approve","decline"}:
            abort(400)
        if request.form.get("candidate_code")!=candidate.candidate_id:
            error="The aspirant record changed. Reopen the deletion page."
        elif state.candidate_list_final:
            error="The aspirant list is FINAL. Unlock it before making deletion changes."
        elif blocked and action in {"request","approve"}:
            error=blocked
        elif not configured:
            error="A separate Level 2 administrator account must be configured."
        elif action=="request":
            if deletion and deletion.state=="pending":
                error="A deletion request already awaits Level 2 review."
            else:
                deletion=deletion or db.session.get(CandidateDeletionRequest,candidate_id) or CandidateDeletionRequest(candidate_id=candidate_id)
                deletion.candidate_code=candidate.candidate_id
                deletion.party_code=party
                deletion.requested_by=AUTH_USERNAME
                deletion.requested_at=datetime.now(timezone.utc)
                deletion.state="pending"
                deletion.reviewed_by=None
                deletion.reviewed_at=None
                db.session.add(deletion)
                db.session.commit()
                session["candidate_admin_message"]="Deletion request saved for Level 2 review."
                return redirect(dashboard_url,code=303)
        elif not deletion or deletion.state!="pending":
            error="There is no pending deletion request to review."
        elif request.form.get("request_version")!=deletion.requested_at.isoformat():
            error="The deletion request changed. Review the current request before deciding."
        else:
            client_key=("level2-delete",request.remote_addr)
            username=request.form.get("level2_username","").strip()
            password=request.form.get("level2_password","")
            if candidate_login_rate_limited(client_key):
                error="Too many Level 2 approval attempts. Try again later."
            else:
                try:
                    authorized=(hmac.compare_digest(username.encode(),LEVEL2_ADMIN_USERNAME.encode())
                                and check_password_hash(LEVEL2_ADMIN_PASSWORD_HASH,password))
                except (ValueError,TypeError):
                    authorized=False
                if not authorized:
                    record_candidate_login_failure(client_key)
                    error="Level 2 credentials were not accepted."
                else:
                    if action=="approve":
                        # Assignments live in another database. Require release first
                        # to avoid orphaning agents during a partial database failure.
                        try:
                            assigned=False
                            if MASTER_REGISTER_DATABASE_URL:
                                initialize_candidate_agent_store(MASTER_REGISTER_DATABASE_URL)
                                with agent_assignments.connect(MASTER_REGISTER_DATABASE_URL) as conn:
                                    assigned=bool(conn.execute(
                                        "SELECT 1 FROM candidate_agent_assignments WHERE candidate_id=%s LIMIT 1",
                                        (candidate.id,),
                                    ).fetchone())
                            else:
                                assigned=CandidateAgent.query.filter_by(candidate_id=candidate.id).first() is not None
                        except (RuntimeError,psycopg.Error):
                            app.logger.exception("Could not check agent assignments for aspirant deletion")
                            error="Agent assignments could not be checked. Try again when the register is available."
                        if assigned:
                            error="Release this aspirant’s agent assignments before approving deletion."
                        if not error:
                            CandidateAgent.query.filter_by(candidate_id=candidate.id).delete(synchronize_session=False)
                            db.session.delete(candidate)
                    if not error:
                        deletion.state="approved" if action=="approve" else "declined"
                        deletion.reviewed_by=LEVEL2_ADMIN_USERNAME
                        deletion.reviewed_at=datetime.now(timezone.utc)
                        db.session.commit()
                        session["candidate_admin_message"]=(
                            "Aspirant deleted after Level 2 approval." if action=="approve"
                            else "Aspirant deletion request declined."
                        )
                        return redirect(dashboard_url,code=303)
    return render_template("candidate_delete.html",candidate=candidate,deletion=deletion,
                           state=state,configured=configured,csrf_token=admin_csrf_token(),
                           dashboard_url=dashboard_url,filters=filters,error=error,blocked=blocked)


@app.post("/candidate/<int:candidate_id>/decision")
def candidate_decision(candidate_id):
    auth=require_login()
    if auth:
        return auth
    return_filters={key:request.form.get(key,"").strip()[:160] for key in ("county","constituency","ward","position")}
    def return_to_filtered_dashboard():
        return redirect(url_for("dashboard",**{key:value for key,value in return_filters.items() if value}))
    if not valid_admin_csrf():
        abort(400)
    if candidate_list_is_final():
        session["candidate_admin_error"]="The aspirant list is FINAL. Application decisions cannot be changed until a Level 2 administrator unlocks it."
        return return_to_filtered_dashboard()
    lock_aspirant_updates()
    c=Candidate.query.get_or_404(candidate_id)
    if normalized_party_code(c.party_code)!=active_candidate_party_code():
        abort(404)
    decision=request.form.get("approval_status","").strip().lower()
    if decision not in {"pending","approved","rejected"}:
        abort(400)
    if decision=="approved" and (not c.photo or not c.photo_validated):
        session["candidate_admin_error"]="This application cannot be Accepted until the passport photo has passed validation."
        return return_to_filtered_dashboard()
    if decision=="approved":
        try:
            validate_deputy_link(c,c.principal_aspirant_id,require_accepted=True)
            contact_error = aspirant_contact_error(c.id,c.phone,c.email)
            if contact_error:
                raise ValueError(contact_error)
        except ValueError as exc:
            session["candidate_admin_error"]=str(exc)
            return return_to_filtered_dashboard()
    missing_documents=candidate_missing_documents(c)
    if decision=="approved" and missing_documents:
        session["candidate_admin_error"]="This application cannot be Accepted until these PDF documents are attached: "+", ".join(missing_documents)+"."
        return return_to_filtered_dashboard()
    catalog=candidate_document_catalog(c)
    allowed_rejection_keys={key for key,_label,_present in catalog}
    selected_rejection_keys={
        key for key in request.form.getlist("rejection_documents")
        if key in allowed_rejection_keys
    }
    selected_rejection_keys.update(key for key,_label,present in catalog if not present)
    if decision=="rejected" and not selected_rejection_keys:
        session["candidate_admin_error"]="Select at least one missing or unacceptable document before rejecting the application."
        return return_to_filtered_dashboard()
    if candidate_list_is_final():
        session["candidate_admin_error"]="The aspirant list became FINAL. The application decision was not changed."
        return return_to_filtered_dashboard()
    previous_decision=c.approval_status
    previous_rejection_reason=c.rejection_reason
    previous_rejection_reasons=c.rejection_reasons
    c.approval_status=decision
    c.rejection_reason="document_review" if decision=="rejected" else None
    c.rejection_reasons=json.dumps(sorted(selected_rejection_keys)) if decision=="rejected" else None
    db.session.commit()
    if decision=="approved":
        try:
            set_master_membership_type(c.national_id,"Life Member")
        except Exception as exc:
            c.approval_status=previous_decision
            c.rejection_reason=previous_rejection_reason
            c.rejection_reasons=previous_rejection_reasons
            db.session.commit()
            session["candidate_admin_error"]="Aspirant approval was not saved because the voters register could not be updated: "+str(exc)
            return return_to_filtered_dashboard()
    return return_to_filtered_dashboard()

@app.get("/api/hierarchy")
def api_hierarchy():
    return jsonify(hierarchy_payload())


@app.get("/api/member-lookup")
def api_member_lookup():
    if not logged_in() and not candidate_logged_in():
        return jsonify({"ok":False,"error":"Login required."}), 401

    national_id=request.args.get("national_id","").strip()
    if candidate_logged_in() and not logged_in() and not hmac.compare_digest(national_id,candidate_session_national_id()):
        return jsonify({"ok":False,"error":"You may verify only your own membership record."}),403
    if not national_id:
        return jsonify({"ok":False,"error":"Enter a National ID number."}), 400
    if not national_id.isdigit():
        return jsonify({"ok":False,"error":"National ID must contain numbers only."}), 400

    try:
        member=lookup_membership(national_id)
    except requests.RequestException:
        return jsonify({
            "ok":False,
            "error":"Unable to contact the membership lookup sources. Please try again."
        }), 502
    except RuntimeError as e:
        return jsonify({"ok":False,"error":str(e)}), 500

    if not member:
        return jsonify({
            "ok":False,
            "not_found":True,
            "error":"National ID not found in the master voters register, Kobo submissions or membership_registration.csv. The applicant must first be registered as a member before aspirant registration can continue."
        }), 404

    existing=existing_candidate_for_national_id(national_id)
    if existing:
        area=(
            "National" if position_scope(existing.position)=="national"
            else existing.ward if existing.position=="mca"
            else existing.constituency if existing.position=="mna"
            else existing.county
        )
        return jsonify({
            "ok":False,
            "already_registered":True,
            "candidate_id":existing.candidate_id,
            "position":existing.position,
            "elective_area":area or "",
            "error":f"This National ID is already registered as aspirant {existing.candidate_id} for {existing.position.upper()} in {area or 'the selected electoral area'}. One National ID can submit only one aspirant application."
        }), 409

    return jsonify({"ok":True,"member":member})


@app.route("/candidate/new",methods=["GET","POST"])
def candidate_new():
    if logged_in():
        # A shared browser may still carry the administrator cookie. Explicitly
        # entering candidate registration switches to the private candidate
        # identity flow instead of bouncing back to the admin dashboard.
        session.clear()
        return redirect(url_for("candidate_register"))
    if not logged_in() and not candidate_logged_in():
        return redirect(url_for("candidate_register"))
    if candidate_logged_in() and not logged_in():
        existing=existing_candidate_for_national_id(candidate_session_national_id(),party_code=candidate_session_party_code())
        if existing:
            if request.method=="POST":
                return save_candidate(existing)
            return redirect(url_for("candidate_edit",candidate_id=existing.id))
    if candidate_list_is_final():
        if logged_in():
            session["candidate_admin_error"]="The aspirant list is FINAL. New registrations are locked."
            return redirect(url_for("dashboard"))
        return render_template("candidate_list_final.html"),423
    if request.method=="GET":
        return render_candidate_form_page()
    return save_candidate(None)

@app.route("/candidate/<int:candidate_id>/edit",methods=["GET","POST"])
def candidate_edit(candidate_id):
    if logged_in():
        session["candidate_admin_error"]="Use Edit Contact in the aspirant list to update email or phone. Use Application Decision to accept or reject the application."
        return redirect(url_for("dashboard"))
    if not logged_in() and not candidate_logged_in():
        return redirect(url_for("candidate_access"))
    c=Candidate.query.get_or_404(candidate_id)
    if not candidate_can_access(c):
        abort(403)
    if request.method=="GET":
        return render_candidate_form_page(c,saved=request.args.get("saved")=="1",
                                          photo_saved=request.args.get("photo_saved")=="1")
    return save_candidate(c)

def save_candidate(c):
    if logged_in():
        abort(403)
    lock_aspirant_updates()
    if candidate_list_is_final():
        return render_candidate_form_page(c,error="The aspirant list is FINAL. No application changes are permitted until a Level 2 administrator unlocks it."),423

    if c is not None and candidate_logged_in():
        c=Candidate.query.filter_by(id=c.id).populate_existing().with_for_update().first_or_404()
        if not candidate_can_access(c):
            abort(403)
        if c.approval_status=="approved":
            return render_candidate_form_page(c,error="This accepted application is view-only. No fields can be changed."),423
        if c.approval_status not in {"pending","not_submitted","rejected"}:
            return render_candidate_form_page(c,error="This application is not open for editing."),423

        errors=[]
        try:
            update_candidate_editable_fields(c,request.form)
        except ValueError as exc:
            db.session.rollback()
            return render_candidate_form_page(c,error=str(exc)),400

        rejected=c.approval_status=="rejected"
        applicable={key for key,_label,_present in candidate_document_catalog(c)}
        rejection_keys=set(candidate_rejection_keys(c)) & applicable if rejected else set()
        editable_documents = rejection_keys | ({"id_copy"} if not c.id_copy_validated else set())
        saved_uploads,upload_errors=save_candidate_uploads(c,editable_documents if rejected else None)
        errors.extend(upload_errors)
        rejection_keys-=saved_uploads
        if rejection_keys:
            c.approval_status="rejected"
            c.rejection_reason="document_review"
            c.rejection_reasons=json.dumps(sorted(rejection_keys))
        else:
            complete=bool(c.photo and c.photo_validated and not candidate_missing_documents(c))
            c.approval_status="pending" if complete else "not_submitted"
            if rejected:
                c.rejection_reason=None
                c.rejection_reasons=None
        return persist_candidate_progress(c,saved_uploads,errors)

    f=request.form
    position=f.get("position","").strip()
    scope=position_scope(position)
    name=f.get("full_name","").strip()
    if not name or position not in dict((k,label) for k,label,_ in APPLICATION_POSITIONS):
        return render_candidate_form_page(c,error="Enter your full name and select an available position."),400

    is_new = c is None
    if is_new:
        # Candidate ID is system-generated and never entered by the user.
        # A temporary unique value satisfies the NOT NULL/UNIQUE constraint
        # until PostgreSQL assigns the numeric primary key.
        c=Candidate(
            candidate_id="PENDING-"+uuid.uuid4().hex,
            party_code=candidate_session_party_code(),
            full_name=name,
            position=position
        )
        db.session.add(c)
        db.session.flush()
        c.candidate_id=f"{normalized_party_code(c.party_code)}-CAND-{c.id:06d}"

    national_id=f.get("national_id","").strip()
    if candidate_logged_in() and not logged_in() and not hmac.compare_digest(national_id,candidate_session_national_id()):
        abort(403)
    if not national_id:
        return render_candidate_form_page(c,error="National ID is required and must be verified against Kobo Membership Registration.")

    other_party="ODM" if normalized_party_code(c.party_code)=="UDA" else "UDA"
    if existing_candidate_for_national_id(national_id,c.id,party_code=other_party):
        db.session.rollback()
        return render_candidate_form_page(None,error="This National ID already has an application with another party."),409

    duplicate=existing_candidate_for_national_id(national_id, c.id if c else None,party_code=normalized_party_code(c.party_code))
    if duplicate:
        area=(
            "National" if position_scope(duplicate.position)=="national"
            else duplicate.ward if duplicate.position=="mca"
            else duplicate.constituency if duplicate.position=="mna"
            else duplicate.county
        )
        return render_candidate_form_page(
            c,
            error=f"This National ID is already registered as aspirant {duplicate.candidate_id} for {duplicate.position.upper()} in {area or 'the selected electoral area'}. One National ID can submit only one aspirant application."
        )

    try:
        member=lookup_membership(national_id)
    except requests.RequestException:
        return render_candidate_form_page(c,error="Unable to contact the membership lookup sources. Aspirant was not saved.")
    except RuntimeError as e:
        return render_candidate_form_page(c,error=str(e))

    if not member:
        return render_candidate_form_page(
            c,
            error="National ID not found in the master voters register, Kobo submissions or membership_registration.csv. The applicant must first be registered as a member."
        )

    # Membership-controlled fields come from Kobo, not manual data entry.
    c.full_name=member.get("full_name") or name
    c.national_id=national_id
    c.phone=member.get("phone","")
    c.date_of_birth=member.get("date_of_birth","")
    c.gender=member.get("gender","")
    c.email=f.get("email",member.get("email","")).strip()[:160]
    if c.email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",c.email):
        return render_candidate_form_page(c,error="Enter a valid email address.")
    c.membership_no=member.get("membership_no","")
    disability_answer=f.get("living_with_disability","").strip().lower()
    if not disability_answer and not is_new:
        disability_answer="yes" if c.living_with_disability else "no"
    if disability_answer not in {"yes","no"}:
        return render_candidate_form_page(c,error="Select YES or NO for Are you a Person Living with Disability?")
    c.living_with_disability=disability_answer=="yes"
    public_officer_answer=f.get("public_officer_recently_resigned","").strip().lower()
    if not public_officer_answer and not is_new:
        public_officer_answer="yes" if c.public_officer_recently_resigned else "no"
    if public_officer_answer not in {"yes","no"}:
        return render_candidate_form_page(c,error="Select YES or NO for Are you a Public Officer who has recently Resigned?")
    c.public_officer_recently_resigned=public_officer_answer=="yes"
    bankruptcy_answer=f.get("ever_declared_bankrupt","").strip().lower()
    if not bankruptcy_answer and not is_new:
        bankruptcy_answer="yes" if c.ever_declared_bankrupt else "no"
    if bankruptcy_answer not in {"yes","no"}:
        return render_candidate_form_page(c,error="Select YES or NO for Have you ever been declared bankrupt?")
    c.ever_declared_bankrupt=bankruptcy_answer=="yes"
    appeal_answer=f.get("sentence_decision_appealed","").strip().lower()
    if not appeal_answer and not is_new:
        appeal_answer="yes" if c.sentence_decision_appealed else "no"
    if appeal_answer not in {"yes","no"}:
        return render_candidate_form_page(c,error="Select YES or NO for Are You subject of a Sentence and have appealed the Decision?")
    c.sentence_decision_appealed=appeal_answer=="yes"
    chapter_six_answer=f.get("chapter_six_conviction_appealed","").strip().lower()
    if not chapter_six_answer and not is_new:
        chapter_six_answer="yes" if c.chapter_six_conviction_appealed else "no"
    if chapter_six_answer not in {"yes","no"}:
        return render_candidate_form_page(c,error="Select YES or NO for Have you ever been convicted of contravening Chapter Six of the Constitution and have appealed the Decision?")
    c.chapter_six_conviction_appealed=chapter_six_answer=="yes"
    c.declarations_confirmed=True
    c.position=position
    c.bio=f.get("bio","").strip()
    c.status=(f.get("status","active").strip() or "active") if logged_in() else "active"
    if logged_in():
        decision=f.get("approval_status",c.approval_status or "pending").strip().lower()
        c.approval_status=decision if decision in {"pending","approved","rejected"} else "pending"
        rejection_reason=f.get("rejection_reason",c.rejection_reason or "").strip().lower()
        if c.approval_status=="rejected" and rejection_reason!="improper_candidate_picture":
            return render_candidate_form_page(c,error="Select a rejection reason before rejecting this application.")
        c.rejection_reason=rejection_reason if c.approval_status=="rejected" else None
    elif is_new:
        c.approval_status="not_submitted"

    c.county="" if scope=="national" else f.get("county","").strip()
    c.constituency=f.get("constituency","").strip() if scope in ("constituency","ward") else ""
    c.ward=f.get("ward","").strip() if scope=="ward" else ""

    if scope=="county" and not c.county:
        return render_candidate_form_page(c,error="County is required for this position.")
    if scope=="constituency" and (not c.county or not c.constituency):
        return render_candidate_form_page(c,error="County and Constituency are required for MNA.")
    if scope=="ward" and (not c.county or not c.constituency or not c.ward):
        return render_candidate_form_page(c,error="County, Constituency and Ward are required for MCA.")

    area_error=application_area_error(position,c.county,c.constituency,c.ward,member)
    if area_error:
        return render_candidate_form_page(c,error=area_error)

    contact_error = aspirant_contact_error(c.id, c.phone, c.email)
    if contact_error:
        return render_candidate_form_page(c,error=contact_error),400
    try:
        c.principal_aspirant_id = confirmed_deputy_link(c, f)
    except ValueError as exc:
        return render_candidate_form_page(c,error=str(exc)),400

    if is_new:
        # Persist a private draft before image validation. It is not visible to
        # administrators and cannot enter a ballot while not_submitted.
        c.application_date=datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.session.commit()

    saved_uploads,errors=save_candidate_uploads(c)
    complete=bool(c.photo and c.photo_validated and not candidate_missing_documents(c))
    c.approval_status="pending" if complete else "not_submitted"
    return persist_candidate_progress(c,saved_uploads,errors)


@app.get("/candidate-photo/<int:candidate_id>")
def candidate_photo(candidate_id):
    c=Candidate.query.get_or_404(candidate_id)
    if not c.photo:
        abort(404)
    return Response(c.photo,content_type=c.photo_mime or "image/jpeg",
                    headers={"Cache-Control":"no-cache"})

@app.get("/candidate-document/<int:candidate_id>/<document_key>")
def candidate_document(candidate_id,document_key):
    c=Candidate.query.get_or_404(candidate_id)
    if not candidate_can_access(c):
        abort(403)
    allowed=dict((*PDF_DOCUMENTS,GOVERNOR_PDF_DOCUMENT,PLWD_PDF_DOCUMENT,PUBLIC_OFFICER_PDF_DOCUMENT,BANKRUPTCY_PDF_DOCUMENT,APPEAL_REVIEW_PDF_DOCUMENT,CHAPTER_SIX_APPEAL_PDF_DOCUMENT))
    if document_key not in allowed:
        abort(404)
    data=getattr(c,document_key,None)
    if not data:
        abort(404)
    filename=f"{c.candidate_id}_{document_key}.pdf"
    return Response(
        data,
        content_type="application/pdf",
        headers={"Content-Disposition":f'inline; filename="{filename}"',"X-Content-Type-Options":"nosniff"}
    )

@app.get("/api/internal/station-agents")
def api_internal_station_agents():
    """Return authorized agent assignments for a station to the voting service."""
    expected = "Bearer " + CANDIDATE_ELIGIBILITY_TOKEN
    supplied = request.headers.get("Authorization", "")
    if not CANDIDATE_ELIGIBILITY_TOKEN or not hmac.compare_digest(supplied.encode(), expected.encode()):
        abort(403)

    geography = {field: area_key(request.args.get(field))
                 for field in ("county", "constituency", "ward")}
    station_name = area_key(request.args.get("poll_station"))
    party_code = request.args.get("party_code", "").upper()
    if not all(geography.values()) or not station_name or party_code not in {"ODM", "UDA"}:
        abort(400)

    try:
        matches = [(key, station) for key, station in polling_stations(COUNTY_MAIN).items()
                   if station_name in {area_key(station[field])
                                       for field in ("name", "source_name", "source_label")}
                   and all(value in {station["keys"][field], area_key(station["labels"][field])}
                           for field, value in geography.items())]
        if len(matches) > 1:
            station_code = request.args.get("poll_station_code", "").strip()
            matches = [(key, station) for key, station in matches if station_code == station["code"]]
        if len(matches) != 1:
            return jsonify(ok=False, error="Polling station could not be identified uniquely."), 409
        station_key, station = matches[0]
        with agent_assignments.connect(MASTER_REGISTER_DATABASE_URL) as conn:
            if conn.execute("SELECT to_regclass('candidate_agent_assignments') AS roster").fetchone()["roster"]:
                agents = conn.execute("""SELECT a.candidate_id, a.full_name, a.national_id, a.phone
                    FROM candidate_agent_assignments a
                    JOIN master_voters v ON v.national_id = a.national_id
                    WHERE a.station_key = %s AND a.verified_at IS NOT NULL
                      AND v.active AND v.membership_type = 'Election Official'""",
                    (station_key,)).fetchall()
            else:
                agents = []
        candidates = Candidate.query.filter_by(party_code=party_code, status="active").filter(
            Candidate.id.in_([agent["candidate_id"] for agent in agents])
        ).all() if agents else []
        public_ids = {candidate.id: candidate.candidate_id for candidate in candidates
                      if permitted_station(candidate, station, position_scope(candidate.position))}
        roster = {public_ids[agent["candidate_id"]]: {
            field: agent[field] for field in ("full_name", "national_id", "phone")
        } for agent in agents if agent["candidate_id"] in public_ids}
    except (OSError, ValueError, RuntimeError, psycopg.Error):
        app.logger.exception("Could not load authorized polling-station agents")
        return jsonify(ok=False, error="Agent roster temporarily unavailable."), 503
    return jsonify(ok=True, agents=roster), 200, {"Cache-Control": "private, no-store"}


@app.get("/api/internal/winner-candidates")
def api_internal_winner_candidates():
    token = request.headers.get("Authorization", "")
    expected = "Bearer " + CANDIDATE_ELIGIBILITY_TOKEN
    if not CANDIDATE_ELIGIBILITY_TOKEN or not hmac.compare_digest(token.encode(), expected.encode()):
        abort(403)
    party = request.args.get("party_code", "")
    position = request.args.get("position", "")
    if party != active_candidate_party_code():
        abort(409)
    if position not in {"governor", "senator", "woman_rep", "mna", "mca"}:
        abort(400)
    fields = (Candidate.candidate_id, Candidate.full_name, Candidate.email,
              Candidate.county, Candidate.constituency, Candidate.ward)
    rows = Candidate.query.filter_by(party_code=party, position=position, status="active",
                                     approval_status="approved").filter(
        Candidate.photo.isnot(None), Candidate.photo_validated.is_(True)
    ).with_entities(*fields).all()
    return jsonify(party_code=party, position=position, results=[dict(row._mapping) for row in rows]), 200, {
        "Cache-Control": "private, no-store"
    }


def ballot_approval_statuses(party_code):
    return ("not_submitted", "pending", "approved") if party_code == "UDA" else ("approved",)


@app.get("/api/candidates")
def api_candidates():
    party_code=normalized_party_code(request.args.get("party_code") or active_candidate_party_code())
    if party_code!=active_candidate_party_code():
        return jsonify({"ok":False,"error":"The requested party is not currently active."}),409
    county=request.args.get("county","")
    constituency=request.args.get("constituency","")
    ward=request.args.get("ward","")
    rows=(Candidate.query.filter_by(status="active",party_code=party_code)
          .filter(Candidate.approval_status.in_(ballot_approval_statuses(party_code)),
                          Candidate.photo.isnot(None), Candidate.photo_validated.is_(True)).all())
    pairing_rows = rows
    if party_code == "ODM":
        linked_drafts = (
            Candidate.query.filter_by(
                party_code="ODM", position="deputy_governor", status="active",
                approval_status="not_submitted",
            )
            .filter(Candidate.photo.isnot(None), Candidate.photo_validated.is_(True))
            .all()
        )
        pairing_rows = rows + linked_drafts
    mates = ballot_running_mates(pairing_rows)
    out=[]
    for c in rows:
        scope=position_scope(c.position)
        allowed=False
        if scope=="national":
            allowed=True
        elif scope=="county":
            allowed=norm(c.county)==norm(county)
        elif scope=="constituency":
            allowed=norm(c.county)==norm(county) and norm(c.constituency)==norm(constituency)
        elif scope=="ward":
            allowed=(norm(c.county)==norm(county) and norm(c.constituency)==norm(constituency) and norm(c.ward)==norm(ward))
        if allowed and c.position not in DEPUTY_PRINCIPALS:
            out.append(dict(candidate_dict(c), running_mate=mates.get(c.candidate_id)))
    out.sort(key=lambda x:(x["position"],x["full_name"]))
    return jsonify({"party_code":party_code,"results":out})

@app.get("/api/candidates/<position>")
def api_candidates_position(position):
    party_code=normalized_party_code(request.args.get("party_code") or active_candidate_party_code())
    if party_code!=active_candidate_party_code():
        return jsonify({"ok":False,"error":"The requested party is not currently active."}),409
    county=request.args.get("county","")
    constituency=request.args.get("constituency","")
    ward=request.args.get("ward","")
    rows=(Candidate.query.filter_by(position=position,status="active",party_code=party_code)
          .filter(Candidate.approval_status.in_(ballot_approval_statuses(party_code)),
                          Candidate.photo.isnot(None), Candidate.photo_validated.is_(True)).all())
    mates={}
    if position in DEPUTY_PRINCIPALS.values():
        deputy_position=next(key for key,value in DEPUTY_PRINCIPALS.items() if value==position)
        deputy_statuses = ballot_approval_statuses(party_code)
        if party_code == "ODM" and deputy_position == "deputy_governor":
            deputy_statuses += ("not_submitted",)
        deputies=(Candidate.query.filter_by(position=deputy_position,status="active",party_code=party_code)
                  .filter(Candidate.approval_status.in_(deputy_statuses),
                          Candidate.photo.isnot(None), Candidate.photo_validated.is_(True)).all())
        mates=ballot_running_mates(rows+deputies)
    out=[]
    scope=position_scope(position)
    for c in rows:
        allowed=(scope=="national" or
                 (scope=="county" and norm(c.county)==norm(county)) or
                 (scope=="constituency" and norm(c.county)==norm(county) and norm(c.constituency)==norm(constituency)) or
                 (scope=="ward" and norm(c.county)==norm(county) and norm(c.constituency)==norm(constituency) and norm(c.ward)==norm(ward)))
        if allowed: out.append(dict(candidate_dict(c), running_mate=mates.get(c.candidate_id)))
    out.sort(key=lambda x:x["full_name"])
    return jsonify({"party_code":party_code,"position":position,"results":out})

from system_usage import install_usage_tracking

def _usage_active_services(response):
    services=set()
    if session.get("candidate_national_id"):
        if request.endpoint in {"candidate_access","candidate_register"} and response.status_code==302 and request.args.get("next")!="agents":
            session["_usage_aspirant_registration"]=True
        if request.endpoint in {"candidate_home","candidate_new","candidate_edit"} and response.status_code==200:
            session["_usage_aspirant_registration"]=True
        if request.endpoint=="candidate_agents" and response.status_code==200:
            session["_usage_agent_assignment"]=True
        if session.get("_usage_aspirant_registration"):
            services.add("aspirants_registration")
        if session.get("_usage_agent_assignment"):
            services.add("agent_assignment")
    if session.get("public_gallery_voter_id"):
        services.add("registered_aspirants")
    return services

install_usage_tracking(app,("aspirants_registration","agent_assignment","registered_aspirants"),_usage_active_services)

if __name__=="__main__":
    app.run(host="0.0.0.0",port=int(os.getenv("PORT","5000")))

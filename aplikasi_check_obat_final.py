import os
import json
import re
import uuid
import hashlib
import random
import string
import sqlite3
from datetime import datetime, timezone, timedelta
from html import escape

import requests
import streamlit as st
from streamlit_autorefresh import st_autorefresh

# ============================================================
# CHECK OBAT V3
# Dokter -> Farmasi/Apoteker -> Pasien -> BPJS
# + Master Obat + ICD-10 demo + Pharmacy Queue
# + Patient Report + Claim Screening + Fraud Monitoring
# + Local FHIR Repository + optional FHIR HTTP sync
# ============================================================

st.set_page_config(
    page_title="Cek Obat — Pantau resepmu dengan ceria",
    page_icon="💊",
    layout="wide",
    initial_sidebar_state="expanded",
)

DB_FILE = os.getenv("CHECK_OBAT_DB", "obat_data_fhir_fraud.db")
FHIR_BASE_URL = os.getenv("FHIR_BASE_URL", "").rstrip("/")
FHIR_ACCESS_TOKEN = os.getenv("FHIR_ACCESS_TOKEN", "")

# ============================================================
# HELPERS
# ============================================================

def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def local_now_sql():
    return datetime.now().isoformat(timespec="seconds")


def today_key():
    return datetime.now().strftime("%Y%m%d")


def stable_fhir_id(prefix, value):
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}-{digest}"


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def parse_timestamp(value):
    if not value:
        return None
    text = str(value).strip()
    try:
        if text.endswith("Z"):
            return datetime.fromisoformat(text[:-1] + "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def looks_like_ambiguous_unit(unit):
    return bool(re.search(r"\d", str(unit or "")))


def get_conn():
    conn = sqlite3.connect(DB_FILE)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def column_exists(conn, table_name, column_name):
    cols = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return column_name in {c[1] for c in cols}


def add_column_if_missing(conn, table_name, column_name, definition):
    if not column_exists(conn, table_name, column_name):
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")

# ============================================================
# DATABASE INIT + MIGRATION
# ============================================================

def init_database():
    conn = get_conn()
    c = conn.cursor()

    # Original tables: keep them intact.
    c.execute("""
        CREATE TABLE IF NOT EXISTS patients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            doctor TEXT NOT NULL,
            hospital TEXT NOT NULL,
            clinic TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS medications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            code TEXT NOT NULL,
            form TEXT NOT NULL,
            purpose TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            unit TEXT NOT NULL,
            frequency TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_jkn BOOLEAN DEFAULT 0,
            FOREIGN KEY (patient_id) REFERENCES patients(id)
        )
    """)
    add_column_if_missing(conn, "medications", "is_jkn", "BOOLEAN DEFAULT 0")
    add_column_if_missing(conn, "medications", "drug_master_id", "INTEGER")
    add_column_if_missing(conn, "medications", "prescription_order_id", "INTEGER")
    add_column_if_missing(conn, "medications", "dispensed_quantity", "INTEGER")

    c.execute("""
        CREATE TABLE IF NOT EXISTS verifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            medication_id INTEGER NOT NULL UNIQUE,
            verified BOOLEAN DEFAULT 0,
            verified_time TIMESTAMP,
            FOREIGN KEY (medication_id) REFERENCES medications(id)
        )
    """)
    add_column_if_missing(conn, "verifications", "verified_at", "TIMESTAMP")
    add_column_if_missing(conn, "verifications", "verified_quantity", "INTEGER")
    add_column_if_missing(conn, "verifications", "verification_note", "TEXT")
    add_column_if_missing(conn, "verifications", "verifier_type", "TEXT DEFAULT 'PATIENT'")
    add_column_if_missing(conn, "verifications", "verifier_name", "TEXT")
    add_column_if_missing(conn, "verifications", "verifier_relationship", "TEXT")
    add_column_if_missing(conn, "verifications", "patient_consent_confirmed", "BOOLEAN DEFAULT 0")

    # Master data.
    c.execute("""
        CREATE TABLE IF NOT EXISTS drug_master (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            generic_name TEXT,
            strength TEXT,
            form TEXT NOT NULL,
            purpose TEXT,
            default_unit TEXT NOT NULL,
            default_frequency TEXT,
            is_jkn BOOLEAN DEFAULT 0,
            price_reference REAL DEFAULT 0,
            active BOOLEAN DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS icd_master (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            category TEXT,
            active BOOLEAN DEFAULT 1
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS doctor_master (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            specialty TEXT,
            license_no TEXT,
            active BOOLEAN DEFAULT 1
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS pharmacist_master (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            license_no TEXT,
            pharmacy_name TEXT,
            active BOOLEAN DEFAULT 1
        )
    """)

    # Doctor's prescription/order boundary.
    c.execute("""
        CREATE TABLE IF NOT EXISTS prescription_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_number TEXT UNIQUE NOT NULL,
            patient_id INTEGER NOT NULL,
            doctor_id INTEGER,
            doctor_name TEXT NOT NULL,
            icd_code TEXT,
            icd_name TEXT,
            diagnosis_note TEXT,
            hospital TEXT,
            clinic TEXT,
            order_status TEXT NOT NULL DEFAULT 'SENT_TO_PHARMACY',
            ordered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            sent_to_pharmacy_at TIMESTAMP,
            FOREIGN KEY (patient_id) REFERENCES patients(id),
            FOREIGN KEY (doctor_id) REFERENCES doctor_master(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS pharmacy_processing (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            prescription_order_id INTEGER NOT NULL UNIQUE,
            pharmacist_id INTEGER,
            pharmacist_name TEXT,
            pharmacy_name TEXT,
            received_at TIMESTAMP,
            wait_minutes INTEGER,
            estimated_ready_at TIMESTAMP,
            queue_date TEXT,
            queue_number TEXT UNIQUE,
            queue_sequence INTEGER,
            status TEXT NOT NULL DEFAULT 'WAITING_PHARMACY',
            patient_notified_at TIMESTAMP,
            dispensed_at TIMESTAMP,
            completed_at TIMESTAMP,
            notes TEXT,
            FOREIGN KEY (prescription_order_id) REFERENCES prescription_orders(id),
            FOREIGN KEY (pharmacist_id) REFERENCES pharmacist_master(id)
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS diagnoses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id INTEGER NOT NULL,
            prescription_order_id INTEGER,
            icd_code TEXT NOT NULL,
            icd_name TEXT NOT NULL,
            diagnosis_note TEXT,
            created_by TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (patient_id) REFERENCES patients(id),
            FOREIGN KEY (prescription_order_id) REFERENCES prescription_orders(id)
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS patient_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id INTEGER NOT NULL,
            medication_id INTEGER NOT NULL,
            prescription_order_id INTEGER,
            report_category TEXT NOT NULL,
            description TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'NEW',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            reviewed_at TIMESTAMP,
            reviewed_by TEXT,
            review_note TEXT,
            FOREIGN KEY (patient_id) REFERENCES patients(id),
            FOREIGN KEY (medication_id) REFERENCES medications(id),
            FOREIGN KEY (prescription_order_id) REFERENCES prescription_orders(id)
        )
    """)

    c.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipient_role TEXT NOT NULL,
            patient_id INTEGER,
            prescription_order_id INTEGER,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            notification_type TEXT DEFAULT 'INFO',
            is_read BOOLEAN DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (patient_id) REFERENCES patients(id),
            FOREIGN KEY (prescription_order_id) REFERENCES prescription_orders(id)
        )
    """)

    # Existing V2 interoperability/fraud tables.
    c.execute("""
        CREATE TABLE IF NOT EXISTS fhir_resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            local_type TEXT NOT NULL,
            local_id INTEGER NOT NULL,
            fhir_type TEXT NOT NULL,
            fhir_id TEXT NOT NULL,
            resource_json TEXT NOT NULL,
            version INTEGER DEFAULT 1,
            sync_status TEXT DEFAULT 'LOCAL',
            last_sync_at TIMESTAMP,
            sync_error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(local_type, local_id, fhir_type)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS claim_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id INTEGER NOT NULL,
            medication_id INTEGER NOT NULL,
            claim_number TEXT UNIQUE NOT NULL,
            payer_type TEXT NOT NULL,
            claimed_quantity INTEGER NOT NULL,
            claimed_unit TEXT NOT NULL,
            claim_amount REAL DEFAULT 0,
            claim_status TEXT NOT NULL DEFAULT 'SUBMITTED',
            claim_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            external_reference TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (patient_id) REFERENCES patients(id),
            FOREIGN KEY (medication_id) REFERENCES medications(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS fraud_flags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_id INTEGER NOT NULL,
            medication_id INTEGER NOT NULL,
            claim_id INTEGER,
            rule_code TEXT NOT NULL,
            description TEXT NOT NULL,
            severity TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            evidence_json TEXT,
            detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            reviewed_at TIMESTAMP,
            FOREIGN KEY (patient_id) REFERENCES patients(id),
            FOREIGN KEY (medication_id) REFERENCES medications(id),
            FOREIGN KEY (claim_id) REFERENCES claim_records(id)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_role TEXT NOT NULL,
            patient_id INTEGER,
            medication_id INTEGER,
            claim_id INTEGER,
            action TEXT NOT NULL,
            object_type TEXT NOT NULL,
            object_id TEXT,
            event_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            metadata_json TEXT,
            FOREIGN KEY (patient_id) REFERENCES patients(id),
            FOREIGN KEY (medication_id) REFERENCES medications(id),
            FOREIGN KEY (claim_id) REFERENCES claim_records(id)
        )
    """)

    # Indexes.
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_med_patient ON medications(patient_id)",
        "CREATE INDEX IF NOT EXISTS idx_med_order ON medications(prescription_order_id)",
        "CREATE INDEX IF NOT EXISTS idx_order_patient ON prescription_orders(patient_id)",
        "CREATE INDEX IF NOT EXISTS idx_order_status ON prescription_orders(order_status)",
        "CREATE INDEX IF NOT EXISTS idx_pharmacy_status ON pharmacy_processing(status, queue_date, queue_sequence)",
        "CREATE INDEX IF NOT EXISTS idx_report_status ON patient_reports(status, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_notification_patient ON notifications(patient_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_claim_patient ON claim_records(patient_id)",
        "CREATE INDEX IF NOT EXISTS idx_claim_med ON claim_records(medication_id)",
        "CREATE INDEX IF NOT EXISTS idx_flag_status ON fraud_flags(status)",
        "CREATE INDEX IF NOT EXISTS idx_fhir_lookup ON fhir_resources(local_type, local_id, fhir_type)",
    ]
    for sql in indexes:
        c.execute(sql)

    seed_master_data(conn)
    conn.commit()
    conn.close()


def seed_master_data(conn):
    drugs = [
        ("PCTM500", "Paracetamol 500 mg", "Paracetamol", "500 mg", "Tablet", "Penurun demam/analgesik", "tablet", "3 x 1 sehari", 1, 2500),
        ("IBU400", "Ibuprofen 400 mg", "Ibuprofen", "400 mg", "Tablet", "Analgesik/antiinflamasi", "tablet", "3 x 1 sehari", 0, 4500),
        ("AMOX500", "Amoxicillin 500 mg", "Amoxicillin", "500 mg", "Kapsul", "Antibiotik", "kapsul", "3 x 1 sehari", 1, 6000),
        ("MFR500", "Mefenamic Acid 500 mg", "Mefenamic acid", "500 mg", "Tablet", "Analgesik", "tablet", "3 x 1 sehari", 0, 5000),
        ("BISO5", "Bisoprolol 5 mg", "Bisoprolol", "5 mg", "Tablet", "Terapi kardiovaskular", "tablet", "1 x 1 sehari", 1, 3500),
        ("AMLO5", "Amlodipine 5 mg", "Amlodipine", "5 mg", "Tablet", "Antihipertensi", "tablet", "1 x 1 sehari", 1, 3000),
        ("METF500", "Metformin 500 mg", "Metformin", "500 mg", "Tablet", "Antidiabetik", "tablet", "2 x 1 sehari", 1, 2500),
        ("OMEP20", "Omeprazole 20 mg", "Omeprazole", "20 mg", "Kapsul", "Penekan asam lambung", "kapsul", "1 x 1 sehari", 1, 4000),
        ("CTZ10", "Cetirizine 10 mg", "Cetirizine", "10 mg", "Tablet", "Antihistamin", "tablet", "1 x 1 sehari", 0, 3500),
        ("ORS1L", "Oral Rehydration Salt", "ORS", "1 sachet", "Serbuk", "Rehidrasi", "sachet", "Sesuai kebutuhan", 1, 1500),
        ("CETO10", "Simvastatin 10 mg", "Simvastatin", "10 mg", "Tablet", "Penurun kolesterol", "tablet", "1 x 1 malam", 1, 3000),
        ("VITC", "Vitamin C 500 mg", "Ascorbic acid", "500 mg", "Tablet", "Suplemen", "tablet", "1 x 1 sehari", 0, 2000),
    ]
    for row in drugs:
        conn.execute("""
            INSERT OR IGNORE INTO drug_master
            (code,name,generic_name,strength,form,purpose,default_unit,default_frequency,is_jkn,price_reference)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, row)

    icds = [
        ("J00", "Acute nasopharyngitis [common cold]", "Respiratory"),
        ("J02.9", "Acute pharyngitis, unspecified", "Respiratory"),
        ("R50.9", "Fever, unspecified", "Symptoms"),
        ("I10", "Essential (primary) hypertension", "Cardiovascular"),
        ("E11.9", "Type 2 diabetes mellitus without complications", "Endocrine"),
        ("I20.9", "Angina pectoris, unspecified", "Cardiovascular"),
        ("K21.9", "Gastro-oesophageal reflux disease without oesophagitis", "Digestive"),
        ("A09", "Infectious gastroenteritis and colitis, unspecified", "Infectious"),
        ("M79.1", "Myalgia", "Musculoskeletal"),
        ("G43.9", "Migraine, unspecified", "Neurology"),
        ("J06.9", "Acute upper respiratory infection, unspecified", "Respiratory"),
        ("L50.9", "Urticaria, unspecified", "Dermatology"),
    ]
    for row in icds:
        conn.execute("INSERT OR IGNORE INTO icd_master(code,name,category) VALUES (?,?,?)", row)

    doctors = [
        ("dr. Wina, Sp.PD", "Penyakit Dalam", "DOC-001"),
        ("dr. Fathur, Sp.JP", "Jantung", "DOC-002"),
        ("dr. Goland, Sp.JP", "Jantung", "DOC-003"),
        ("dr. Andi Pratama", "Dokter Umum", "DOC-004"),
    ]
    for row in doctors:
        conn.execute("INSERT OR IGNORE INTO doctor_master(name,specialty,license_no) VALUES (?,?,?)", row)

    pharmacists = [
        ("Apt. Rina Wijaya, S.Farm.", "APT-001", "Apotek Check Obat"),
        ("Apt. Dimas Putra, S.Farm.", "APT-002", "Apotek Check Obat"),
        ("Apt. Sari Lestari, S.Farm.", "APT-003", "Apotek Check Obat"),
    ]
    for row in pharmacists:
        conn.execute("INSERT OR IGNORE INTO pharmacist_master(name,license_no,pharmacy_name) VALUES (?,?,?)", row)

# ============================================================
# AUDIT
# ============================================================

def write_audit(user_role, action, object_type, object_id=None, patient_id=None,
                medication_id=None, claim_id=None, metadata=None):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO audit_logs
        (user_role,patient_id,medication_id,claim_id,action,object_type,object_id,event_time,metadata_json)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (
        user_role, patient_id, medication_id, claim_id, action,
        object_type, str(object_id) if object_id is not None else None,
        utc_now_iso(), json.dumps(metadata or {}, ensure_ascii=False),
    ))
    audit_id = cur.lastrowid
    conn.commit()
    conn.close()
    try:
        upsert_fhir_resource("audit_logs", audit_id, "AuditEvent", fhir_audit_event_resource(action, object_type, object_id, patient_id, medication_id, claim_id))
    except Exception:
        pass

# ============================================================
# MASTER DATA
# ============================================================

def get_doctors():
    conn = get_conn(); rows = conn.execute("SELECT id,name,specialty,license_no FROM doctor_master WHERE active=1 ORDER BY name").fetchall(); conn.close(); return rows


def get_pharmacists():
    conn = get_conn(); rows = conn.execute("SELECT id,name,license_no,pharmacy_name FROM pharmacist_master WHERE active=1 ORDER BY name").fetchall(); conn.close(); return rows


def get_icds():
    conn = get_conn(); rows = conn.execute("SELECT id,code,name,category FROM icd_master WHERE active=1 ORDER BY code").fetchall(); conn.close(); return rows


def get_drugs():
    conn = get_conn(); rows = conn.execute("SELECT id,code,name,generic_name,strength,form,purpose,default_unit,default_frequency,is_jkn,price_reference FROM drug_master WHERE active=1 ORDER BY name").fetchall(); conn.close(); return rows

# ============================================================
# PATIENTS + MEDICATIONS (LEGACY CONCEPT PRESERVED)
# ============================================================

def generate_user_id():
    conn = get_conn()
    try:
        for _ in range(30):
            user_id = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
            if not conn.execute("SELECT 1 FROM patients WHERE user_id=?", (user_id,)).fetchone():
                return user_id
        return uuid.uuid4().hex[:6].upper()
    finally:
        conn.close()


def add_patient(name, doctor, hospital, clinic):
    user_id = generate_user_id()
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("INSERT INTO patients(user_id,name,doctor,hospital,clinic) VALUES (?,?,?,?,?)",
                    (user_id,name.strip(),doctor.strip(),hospital.strip(),clinic.strip()))
        patient_id = cur.lastrowid
        conn.commit()
    except Exception:
        conn.rollback(); conn.close(); return None
    conn.close()
    upsert_patient_fhir(patient_id)
    write_audit("doctor", "PATIENT_CREATED", "Patient", patient_id, patient_id=patient_id, metadata={"user_id":user_id})
    return user_id


def get_all_patients():
    conn = get_conn(); rows = conn.execute("SELECT id,user_id,name,doctor,hospital,clinic FROM patients ORDER BY created_at DESC,id DESC").fetchall(); conn.close(); return rows


def get_patient(patient_id):
    conn = get_conn(); row = conn.execute("SELECT id,user_id,name,doctor,hospital,clinic FROM patients WHERE id=?", (patient_id,)).fetchone(); conn.close(); return row


def get_patient_by_user_id(user_id):
    conn = get_conn(); row = conn.execute("SELECT id,user_id,name,doctor,hospital,clinic FROM patients WHERE UPPER(user_id)=?", (str(user_id).strip().upper(),)).fetchone(); conn.close(); return row


def get_medication(medication_id):
    conn = get_conn(); row = conn.execute("""
        SELECT id,patient_id,name,code,form,purpose,quantity,unit,frequency,created_at,is_jkn,drug_master_id,prescription_order_id,dispensed_quantity
        FROM medications WHERE id=?
    """, (medication_id,)).fetchone(); conn.close(); return row


def get_verification(medication_id):
    conn = get_conn(); row = conn.execute("SELECT id,medication_id,verified,verified_time,verified_at,verified_quantity,verification_note,verifier_type,verifier_name,verifier_relationship,patient_consent_confirmed FROM verifications WHERE medication_id=?", (medication_id,)).fetchone(); conn.close(); return row


def get_patient_medications(patient_id):
    conn = get_conn(); rows = conn.execute("""
        SELECT m.id,m.name,m.code,m.form,m.purpose,m.quantity,m.unit,m.frequency,m.is_jkn,
               v.verified,v.verified_time,v.verified_at,v.verified_quantity,v.verification_note,
               m.prescription_order_id, m.created_at,m.dispensed_quantity,
               v.verifier_type,v.verifier_name,v.verifier_relationship,v.patient_consent_confirmed
        FROM medications m LEFT JOIN verifications v ON m.id=v.medication_id
        WHERE m.patient_id=? ORDER BY m.created_at,m.id
    """, (patient_id,)).fetchall(); conn.close(); return rows


def add_medication(patient_id,name,code,form,purpose,quantity,unit,frequency,is_jkn=False,drug_master_id=None,prescription_order_id=None):
    conn = get_conn()
    try:
        cur = conn.cursor(); cur.execute("""
            INSERT INTO medications(patient_id,name,code,form,purpose,quantity,unit,frequency,is_jkn,drug_master_id,prescription_order_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (patient_id,name.strip(),code.strip(),form.strip(),purpose.strip(),int(quantity),unit.strip(),frequency.strip(),int(bool(is_jkn)),drug_master_id,prescription_order_id))
        med_id=cur.lastrowid
        cur.execute("INSERT INTO verifications(medication_id) VALUES (?)", (med_id,))
        conn.commit()
    except Exception:
        conn.rollback(); conn.close(); raise
    conn.close()
    upsert_medication_fhir(med_id)
    write_audit("doctor", "MEDICATION_CREATED", "Medication", med_id, patient_id=patient_id, medication_id=med_id,
                metadata={"is_jkn":bool(is_jkn),"code":code,"quantity":int(quantity),"unit":unit,"prescription_order_id":prescription_order_id})
    return med_id

# ============================================================
# DOCTOR FLOW: DIAGNOSIS + PRESCRIPTION ORDER
# ============================================================

def generate_order_number():
    return f"RX-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"


def create_prescription_order(patient_id, doctor_id, doctor_name, icd_code, icd_name, diagnosis_note, hospital, clinic, medication_rows):
    if not medication_rows:
        raise ValueError("Minimal satu obat harus dipilih.")
    conn = get_conn()
    try:
        cur = conn.cursor(); order_no=generate_order_number()
        now=utc_now_iso()
        cur.execute("""
            INSERT INTO prescription_orders(order_number,patient_id,doctor_id,doctor_name,icd_code,icd_name,diagnosis_note,hospital,clinic,order_status,ordered_at,sent_to_pharmacy_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, (order_no,patient_id,doctor_id,doctor_name.strip(),icd_code,icd_name,diagnosis_note.strip(),hospital,clinic,"SENT_TO_PHARMACY",now,now))
        order_id=cur.lastrowid
        cur.execute("INSERT INTO diagnoses(patient_id,prescription_order_id,icd_code,icd_name,diagnosis_note,created_by) VALUES (?,?,?,?,?,?)",
                    (patient_id,order_id,icd_code,icd_name,diagnosis_note.strip(),doctor_name))
        for item in medication_rows:
            drug=item["drug"]
            cur.execute("""
                INSERT INTO medications(patient_id,name,code,form,purpose,quantity,unit,frequency,is_jkn,drug_master_id,prescription_order_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (patient_id,drug[2],drug[1],drug[5],drug[6],int(item["quantity"]),drug[7],item["frequency"],int(drug[9]),drug[0],order_id))
            med_id=cur.lastrowid
            cur.execute("INSERT INTO verifications(medication_id) VALUES (?)", (med_id,))
        conn.commit()
    except Exception:
        conn.rollback(); conn.close(); raise
    conn.close()

    # FHIR representations for all local events created by this order.
    upsert_prescription_order_fhir(order_id)
    meds=get_order_medications(order_id)
    for med in meds:
        upsert_medication_fhir(med[0])
    write_audit("doctor", "PRESCRIPTION_SENT_TO_PHARMACY", "PrescriptionOrder", order_id, patient_id=patient_id,
                metadata={"order_number":order_no,"doctor":doctor_name,"icd_code":icd_code,"medication_count":len(meds)})
    create_notification(patient_id, order_id, "Pesanan obat masuk ke Farmasi", f"Resep {order_no} dari {doctor_name} sudah dikirim ke Farmasi dan menunggu diproses.", "ORDER_IN")
    return order_id


def get_prescription_orders(status=None):
    conn=get_conn(); params=[]
    sql="""
        SELECT o.id,o.order_number,o.patient_id,p.name,p.user_id,o.doctor_name,o.icd_code,o.icd_name,o.diagnosis_note,
               o.hospital,o.clinic,o.order_status,o.ordered_at,o.sent_to_pharmacy_at,
               pp.id,pp.pharmacist_name,pp.wait_minutes,pp.estimated_ready_at,pp.queue_number,pp.queue_sequence,pp.status,pp.patient_notified_at,pp.dispensed_at,pp.completed_at
        FROM prescription_orders o
        JOIN patients p ON p.id=o.patient_id
        LEFT JOIN pharmacy_processing pp ON pp.prescription_order_id=o.id
    """
    if status:
        sql += " WHERE o.order_status=?"; params.append(status)
    sql += " ORDER BY o.ordered_at DESC,o.id DESC"
    rows=conn.execute(sql,params).fetchall(); conn.close(); return rows


def get_prescription_order(order_id):
    conn=get_conn(); row=conn.execute("SELECT id,order_number,patient_id,doctor_id,doctor_name,icd_code,icd_name,diagnosis_note,hospital,clinic,order_status,ordered_at,sent_to_pharmacy_at FROM prescription_orders WHERE id=?",(order_id,)).fetchone(); conn.close(); return row


def get_order_medications(order_id):
    conn=get_conn(); rows=conn.execute("SELECT id,patient_id,name,code,form,purpose,quantity,unit,frequency,created_at,is_jkn,drug_master_id,prescription_order_id,dispensed_quantity FROM medications WHERE prescription_order_id=? ORDER BY id",(order_id,)).fetchall(); conn.close(); return rows

# ============================================================
# PHARMACY QUEUE
# ============================================================

def next_queue_sequence(queue_date):
    conn=get_conn(); row=conn.execute("SELECT COALESCE(MAX(queue_sequence),0)+1 FROM pharmacy_processing WHERE queue_date=?",(queue_date,)).fetchone(); conn.close(); return int(row[0])


def current_queue_status(order_id):
    conn=get_conn(); row=conn.execute("SELECT id,prescription_order_id,pharmacist_name,pharmacy_name,received_at,wait_minutes,estimated_ready_at,queue_date,queue_number,queue_sequence,status,patient_notified_at,dispensed_at,completed_at,notes FROM pharmacy_processing WHERE prescription_order_id=?",(order_id,)).fetchone(); conn.close(); return row


def receive_order_at_pharmacy(order_id, pharmacist_id, pharmacist_name, pharmacy_name, wait_minutes, queue_number, notes=""):
    order=get_prescription_order(order_id)
    if not order: raise ValueError("Order tidak ditemukan.")
    qdate=today_key(); wait=int(wait_minutes); seq=next_queue_sequence(qdate)
    queue_number=(queue_number or f"F-{qdate}-{seq:03d}").strip()
    conn=get_conn()
    try:
        existing=conn.execute("SELECT 1 FROM pharmacy_processing WHERE queue_number=?",(queue_number,)).fetchone()
        if existing: raise ValueError("Nomor antrian farmasi sudah digunakan.")
        now=datetime.now(); estimated=(now+timedelta(minutes=wait)).isoformat(timespec="seconds")
        conn.execute("""
            INSERT INTO pharmacy_processing(prescription_order_id,pharmacist_id,pharmacist_name,pharmacy_name,received_at,wait_minutes,estimated_ready_at,queue_date,queue_number,queue_sequence,status,notes)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,(order_id,pharmacist_id,pharmacist_name,pharmacy_name,utc_now_iso(),wait,estimated,qdate,queue_number,seq,"WAITING_TURN",notes.strip()))
        conn.execute("UPDATE prescription_orders SET order_status='PHARMACY_RECEIVED' WHERE id=?",(order_id,))
        conn.commit()
    except Exception:
        conn.rollback(); conn.close(); raise
    conn.close()
    write_audit("pharmacy", "PHARMACY_RECEIVED_ORDER", "PharmacyProcessing", order_id, patient_id=order[2], metadata={"pharmacist":pharmacist_name,"wait_minutes":wait,"queue_number":queue_number})
    upsert_prescription_order_fhir(order_id)
    notify_next_pharmacy_queue(force_order_id=order_id)


def mark_order_ready(order_id):
    order=get_prescription_order(order_id); pp=current_queue_status(order_id)
    if not order or not pp: return False
    now=utc_now_iso(); conn=get_conn(); conn.execute("UPDATE pharmacy_processing SET status='READY_FOR_PICKUP' WHERE prescription_order_id=?",(order_id,)); conn.execute("UPDATE prescription_orders SET order_status='READY_FOR_PICKUP' WHERE id=?",(order_id,)); conn.commit(); conn.close()
    write_audit("pharmacy","MEDICINE_READY_FOR_PICKUP","PharmacyProcessing",order_id,patient_id=order[2],metadata={"queue_number":pp[8]})
    create_notification(order[2],order_id,"Obat siap diambil",f"Nomor pengambilan **{pp[8]}**. Obat Anda siap/akan dipanggil oleh Farmasi.","PICKUP_READY")
    return True


def mark_order_dispensed(order_id, dispensed_quantities):
    order=get_prescription_order(order_id); pp=current_queue_status(order_id)
    if not order or not pp: raise ValueError("Order Farmasi tidak ditemukan.")
    if pp[10] not in {"CALLED","READY_FOR_PICKUP"}: raise ValueError("Order belum siap untuk dicatat penyerahannya.")
    if not isinstance(dispensed_quantities,dict): raise ValueError("Jumlah aktual harus diisi untuk semua obat pada order.")
    meds=get_order_medications(order_id)
    if not meds: raise ValueError("Order tidak memiliki item obat.")
    expected_ids={med[0] for med in meds}
    if set(dispensed_quantities) != expected_ids: raise ValueError("Jumlah aktual harus diisi untuk semua obat pada order.")
    normalized={}
    for med in meds:
        medication_id=med[0]
        raw_quantity=dispensed_quantities[medication_id]
        try:
            quantity=int(raw_quantity)
        except (TypeError,ValueError):
            raise ValueError(f"Jumlah aktual untuk {med[2]} harus berupa bilangan bulat.")
        if isinstance(raw_quantity,bool) or quantity != raw_quantity or quantity < 0 or quantity > int(med[6]):
            raise ValueError(f"Jumlah aktual untuk {med[2]} harus antara 0 dan {med[6]} {med[7]}.")
        normalized[medication_id]=quantity
    now=utc_now_iso(); conn=get_conn()
    try:
        for med in meds:
            conn.execute("UPDATE medications SET dispensed_quantity=? WHERE id=? AND prescription_order_id=?",
                         (normalized[med[0]],med[0],order_id))
        conn.execute("UPDATE pharmacy_processing SET status='DISPENSED',dispensed_at=? WHERE prescription_order_id=?",(now,order_id))
        conn.execute("UPDATE prescription_orders SET order_status='DISPENSED' WHERE id=?",(order_id,))
        conn.commit()
    except Exception:
        conn.rollback(); conn.close(); raise
    conn.close()
    write_audit("pharmacy","MEDICINE_DISPENSED","PharmacyProcessing",order_id,patient_id=order[2],metadata={
        "queue_number":pp[8],"pharmacist":pp[2],
        "items":[{"medication_id":med[0],"dispensed_quantity":normalized[med[0]],"unit":med[7]} for med in meds],
    })
    for med in get_order_medications(order_id): upsert_medication_fhir(med[0])
    return True


def is_order_fully_verified(order_id):
    meds=get_order_medications(order_id)
    if not meds: return False
    conn=get_conn(); ids=[m[0] for m in meds]; q=','.join('?' for _ in ids); count=conn.execute(f"SELECT COUNT(*) FROM verifications WHERE verified=1 AND medication_id IN ({q})",ids).fetchone()[0]; conn.close(); return count==len(ids)


def complete_order_after_patient_confirmation(order_id):
    order=get_prescription_order(order_id)
    if not order or not is_order_fully_verified(order_id): return False
    conn=get_conn(); conn.execute("UPDATE pharmacy_processing SET status='COMPLETED',completed_at=? WHERE prescription_order_id=?",(utc_now_iso(),order_id)); conn.execute("UPDATE prescription_orders SET order_status='COMPLETED' WHERE id=?",(order_id,)); conn.commit(); conn.close()
    write_audit("patient","PHARMACY_ORDER_COMPLETED_BY_PATIENT","PharmacyProcessing",order_id,patient_id=order[2],metadata={})
    notify_next_pharmacy_queue(exclude_order_id=order_id)
    return True


def notify_next_pharmacy_queue(force_order_id=None, exclude_order_id=None):
    conn=get_conn()
    rows=conn.execute("""
        SELECT pp.prescription_order_id,pp.queue_number,pp.status,o.patient_id
        FROM pharmacy_processing pp JOIN prescription_orders o ON o.id=pp.prescription_order_id
        WHERE pp.status IN ('WAITING_TURN','CALLED','READY_FOR_PICKUP')
          AND pp.queue_date=?
        ORDER BY pp.queue_sequence
    """,(today_key(),)).fetchall()
    conn.close()
    active=[r for r in rows if r[0] != exclude_order_id]
    if not active: return None
    # Only one order is CALLED at a time. Existing READY/DISPENSED is not called again.
    if any(r[2] in ('CALLED','READY_FOR_PICKUP') for r in active): return active[0][0]
    next_row=active[0]
    conn=get_conn(); conn.execute("UPDATE pharmacy_processing SET status='CALLED',patient_notified_at=? WHERE prescription_order_id=?",(utc_now_iso(),next_row[0])); conn.execute("UPDATE prescription_orders SET order_status='CALLED' WHERE id=?",(next_row[0],)); conn.commit(); conn.close()
    create_notification(next_row[3],next_row[0],"Giliran Farmasi Anda","Nomor pengambilan berikutnya dipanggil. Silakan menuju Farmasi sesuai urutan kedatangan.","QUEUE_CALL")
    return next_row[0]


def get_pharmacy_queue(statuses=None):
    conn=get_conn(); params=[today_key()]
    sql="""
        SELECT pp.id,pp.prescription_order_id,o.order_number,o.patient_id,p.name,p.user_id,o.doctor_name,o.icd_code,o.icd_name,
               pp.pharmacist_name,pp.pharmacy_name,pp.received_at,pp.wait_minutes,pp.estimated_ready_at,pp.queue_number,pp.queue_sequence,pp.status,pp.patient_notified_at,pp.dispensed_at,pp.completed_at
        FROM pharmacy_processing pp
        JOIN prescription_orders o ON o.id=pp.prescription_order_id
        JOIN patients p ON p.id=o.patient_id
        WHERE pp.queue_date=?
    """
    if statuses:
        placeholders=','.join('?' for _ in statuses); sql += f" AND pp.status IN ({placeholders})"; params.extend(statuses)
    sql += " ORDER BY pp.queue_sequence"
    rows=conn.execute(sql,params).fetchall(); conn.close(); return rows

# ============================================================
# PATIENT VERIFICATION + REPORT + NOTIFICATION
# ============================================================

def verify_medication(medication_id, note="", role="patient", verified_quantity=None,
                      verifier_type="PATIENT", verifier_name="", verifier_relationship="",
                      patient_consent_confirmed=False):
    med=get_medication(medication_id)
    if not med: return False
    verifier_type=str(verifier_type or "").strip().upper()
    if verifier_type not in {"PATIENT","PROXY"}:
        raise ValueError("Jenis pengonfirmasi tidak valid.")
    verifier_name=str(verifier_name or "").strip()
    verifier_relationship=str(verifier_relationship or "").strip()
    if verifier_type=="PROXY":
        if not verifier_name or not verifier_relationship:
            raise ValueError("Nama dan hubungan wakil wajib diisi.")
        if not patient_consent_confirmed:
            raise ValueError("Persetujuan pasien perlu dinyatakan sebelum wakil mengonfirmasi.")
    else:
        patient=get_patient(med[1])
        if not patient: return False
        verifier_name=verifier_name or patient[2]
        verifier_relationship=""
        patient_consent_confirmed=False
    if verified_quantity is None:
        verified_quantity=med[13] if med[13] is not None else med[6]
    raw_verified_quantity=verified_quantity
    try:
        verified_quantity=int(verified_quantity)
    except (TypeError,ValueError):
        raise ValueError("Jumlah yang dikonfirmasi harus berupa bilangan bulat.")
    if isinstance(raw_verified_quantity,bool) or verified_quantity != raw_verified_quantity or verified_quantity < 0 or verified_quantity > int(med[6]):
        raise ValueError(f"Jumlah yang dikonfirmasi harus antara 0 dan {med[6]} {med[7]}.")
    patient_id=med[1]; verification_at=utc_now_iso(); local_hhmm=datetime.now().strftime("%H:%M")
    conn=get_conn(); cur=conn.cursor(); cur.execute("""
        UPDATE verifications SET verified=1,verified_time=COALESCE(verified_time,?),verified_at=COALESCE(verified_at,?),verified_quantity=COALESCE(verified_quantity,?),verification_note=CASE WHEN verification_note IS NULL OR verification_note='' THEN ? ELSE verification_note END,verifier_type=?,verifier_name=?,verifier_relationship=?,patient_consent_confirmed=?
        WHERE medication_id=? AND verified=0
    """,(local_hhmm,verification_at,verified_quantity,note.strip(),verifier_type,verifier_name,verifier_relationship,int(bool(patient_consent_confirmed)),medication_id)); changed=cur.rowcount; conn.commit(); conn.close()
    if changed==1:
        write_audit(role,"MEDICATION_VERIFIED","MedicationVerification",medication_id,patient_id=patient_id,medication_id=medication_id,metadata={"verified_at":verification_at,"verified_quantity":verified_quantity,"verifier_type":verifier_type,"verifier_name":verifier_name,"verifier_relationship":verifier_relationship,"patient_consent_confirmed":bool(patient_consent_confirmed),"note":note})
        upsert_medication_fhir(medication_id); create_verification_provenance(medication_id,verification_at)
        conn=get_conn()
        claim_ids=[row[0] for row in conn.execute(
            "SELECT id FROM claim_records WHERE medication_id=? AND UPPER(claim_status) NOT IN ('CANCELLED','REJECTED')",
            (medication_id,),
        )]
        conn.close()
        for claim_id in claim_ids:
            run_fraud_checks_for_claim(claim_id)
        resolve_unverified_claim_flags(medication_id)
        order_id=med[12]
        if order_id and is_order_fully_verified(order_id): complete_order_after_patient_confirmation(order_id)
        return True
    return False


def create_notification(patient_id, order_id, title, message, notification_type="INFO"):
    conn=get_conn(); conn.execute("INSERT INTO notifications(recipient_role,patient_id,prescription_order_id,title,message,notification_type) VALUES ('patient',?,?,?,?,?)",(patient_id,order_id,title,message,notification_type)); conn.commit(); conn.close()


def get_patient_notifications(patient_id):
    conn=get_conn(); rows=conn.execute("SELECT id,title,message,notification_type,is_read,created_at FROM notifications WHERE patient_id=? ORDER BY id DESC LIMIT 20",(patient_id,)).fetchall(); conn.close(); return rows


def create_patient_report(patient_id,medication_id,category,description):
    med=get_medication(medication_id)
    if not med or med[1]!=patient_id: raise ValueError("Obat tidak valid untuk pasien.")
    conn=get_conn(); cur=conn.cursor(); cur.execute("INSERT INTO patient_reports(patient_id,medication_id,prescription_order_id,report_category,description) VALUES (?,?,?,?,?)",(patient_id,medication_id,med[12],category,description.strip())); rid=cur.lastrowid; conn.commit(); conn.close()
    write_audit("patient","PATIENT_MEDICATION_REPORT_CREATED","PatientReport",rid,patient_id=patient_id,medication_id=medication_id,metadata={"category":category})
    try:
        upsert_patient_report_fhir(rid)
    except Exception:
        pass
    flag_patient_report(rid)
    return rid


def get_patient_reports(status=None):
    conn=get_conn(); params=[]; sql="""
        SELECT r.id,r.patient_id,p.name,p.user_id,r.medication_id,m.name,r.report_category,r.description,r.status,r.created_at,r.reviewed_at,r.reviewed_by,r.review_note
        FROM patient_reports r JOIN patients p ON p.id=r.patient_id JOIN medications m ON m.id=r.medication_id
    """
    if status: sql += " WHERE r.status=?"; params.append(status)
    sql += " ORDER BY r.created_at DESC,r.id DESC"; rows=conn.execute(sql,params).fetchall(); conn.close(); return rows


def update_patient_report(report_id,status,reviewed_by,review_note=""):
    conn=get_conn(); conn.execute("UPDATE patient_reports SET status=?,reviewed_at=?,reviewed_by=?,review_note=? WHERE id=?",(status,utc_now_iso(),reviewed_by,review_note.strip(),report_id)); conn.commit(); conn.close()

# ============================================================
# CLAIM + FRAUD
# ============================================================

def add_claim(patient_id, medication_id, claim_number, payer_type, claimed_quantity, claimed_unit, claim_amount, claim_status, claim_at=None, external_reference=""):
    med=get_medication(medication_id)
    if not med or med[1]!=patient_id: raise ValueError("Obat tidak valid untuk pasien.")
    conn=get_conn()
    try:
        cur=conn.cursor(); cur.execute("""
            INSERT INTO claim_records(patient_id,medication_id,claim_number,payer_type,claimed_quantity,claimed_unit,claim_amount,claim_status,claim_at,external_reference)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """,(patient_id,medication_id,claim_number.strip(),payer_type,int(claimed_quantity),claimed_unit.strip(),float(claim_amount or 0),claim_status,claim_at or utc_now_iso(),external_reference.strip() or None)); cid=cur.lastrowid; conn.commit()
    except Exception:
        conn.rollback(); conn.close(); raise
    conn.close(); write_audit("bpjs","CLAIM_CREATED","Claim",cid,patient_id=patient_id,medication_id=medication_id,claim_id=cid,metadata={"claim_number":claim_number,"payer_type":payer_type}); upsert_claim_fhir(cid); run_fraud_checks_for_claim(cid); return cid


def get_claim(claim_id):
    conn=get_conn(); row=conn.execute("SELECT id,patient_id,medication_id,claim_number,payer_type,claimed_quantity,claimed_unit,claim_amount,claim_status,claim_at,external_reference FROM claim_records WHERE id=?",(claim_id,)).fetchone(); conn.close(); return row


def get_claims():
    conn=get_conn(); rows=conn.execute("""
        SELECT c.id,c.patient_id,p.name,p.user_id,c.medication_id,m.name,m.code,m.is_jkn,c.claim_number,c.payer_type,c.claimed_quantity,c.claimed_unit,c.claim_amount,c.claim_status,c.claim_at
        FROM claim_records c JOIN patients p ON p.id=c.patient_id JOIN medications m ON m.id=c.medication_id ORDER BY c.claim_at DESC,c.id DESC
    """).fetchall(); conn.close(); return rows


def create_flag_if_missing(patient_id,medication_id,claim_id,rule_code,description,severity,evidence):
    conn=get_conn()
    if claim_id is not None:
        # Flag yang terkait klaim tidak dibuat ulang bila pernah ada (termasuk yang sudah REVIEWED/CLOSED),
        # agar screening ulang tidak memunculkan kembali flag yang sudah ditinjau petugas.
        exists=conn.execute("SELECT id FROM fraud_flags WHERE claim_id=? AND medication_id=? AND rule_code=? ORDER BY id DESC LIMIT 1",(claim_id,medication_id,rule_code)).fetchone()
    else:
        exists=conn.execute("SELECT id FROM fraud_flags WHERE claim_id IS NULL AND medication_id=? AND rule_code=? AND status='OPEN' ORDER BY id DESC LIMIT 1",(medication_id,rule_code)).fetchone()
    if exists: conn.close(); return exists[0]
    cur=conn.cursor(); cur.execute("INSERT INTO fraud_flags(patient_id,medication_id,claim_id,rule_code,description,severity,status,evidence_json) VALUES (?,?,?,?,?,?, 'OPEN',?)",(patient_id,medication_id,claim_id,rule_code,description,severity,json.dumps(evidence,ensure_ascii=False))); fid=cur.lastrowid; conn.commit(); conn.close(); return fid


def resolve_unverified_claim_flags(medication_id):
    conn=get_conn(); claim_ids=[r[0] for r in conn.execute("SELECT DISTINCT claim_id FROM fraud_flags WHERE medication_id=? AND rule_code='UNVERIFIED_CLAIM' AND status='OPEN' AND claim_id IS NOT NULL",(medication_id,))]
    conn.execute("UPDATE fraud_flags SET status='RESOLVED_AUTO',reviewed_at=? WHERE medication_id=? AND rule_code='UNVERIFIED_CLAIM' AND status='OPEN'",(utc_now_iso(),medication_id)); conn.commit(); conn.close()
    for cid in claim_ids: refresh_claim_hold(cid)


def run_fraud_checks_for_claim(claim_id):
    claim=get_claim(claim_id)
    if not claim:return []
    cid,pid,mid,claim_number,payer_type,claimed_qty,claimed_unit,amount,claim_status,claim_at,external_ref=claim
    med=get_medication(mid); ver=get_verification(mid)
    if not med:return []
    verified=bool(ver[2]) if ver else False; verified_qty=ver[5] if ver else None; flags=[]
    active=claim_status.upper() not in {'CANCELLED','REJECTED'}
    if active and not verified:
        flags.append(create_flag_if_missing(pid,mid,cid,'UNVERIFIED_CLAIM','Klaim tercatat ketika obat belum dikonfirmasi pasien.','HIGH',{'claim_number':claim_number,'verified':False}))
    expected='JKN' if bool(med[10]) else 'NON_JKN'
    if payer_type!=expected:
        flags.append(create_flag_if_missing(pid,mid,cid,'JKN_STATUS_MISMATCH',f'Status pembiayaan obat ({expected}) berbeda dari payer klaim ({payer_type}).','HIGH',{'expected':expected,'actual':payer_type}))
    dispensed_qty=med[13]
    if dispensed_qty is not None:
        comparable=dispensed_qty
    elif verified_qty is not None:
        comparable=verified_qty
    else:
        comparable=med[6]
    if int(claimed_qty)!=int(comparable):
        flags.append(create_flag_if_missing(pid,mid,cid,'QUANTITY_MISMATCH','Jumlah pada klaim berbeda dari jumlah aktual penyerahan, konfirmasi pasien, atau resep.','MEDIUM',{'prescribed_quantity':med[6],'dispensed_quantity':dispensed_qty,'verified_quantity':verified_qty,'claim_quantity':claimed_qty}))
    if dispensed_qty is not None and verified_qty is not None and int(dispensed_qty)!=int(verified_qty):
        flags.append(create_flag_if_missing(pid,mid,cid,'DISPENSE_CONFIRMATION_MISMATCH','Jumlah yang dicatat Farmasi berbeda dari jumlah yang dikonfirmasi pasien; perlu review.','HIGH',{'dispensed_quantity':int(dispensed_qty),'verified_quantity':int(verified_qty),'unit':med[7]}))
    conn=get_conn(); dup=conn.execute("""
        SELECT id,claim_number,claim_at,claim_status FROM claim_records WHERE patient_id=? AND medication_id=? AND id<>? AND UPPER(claim_status) NOT IN ('CANCELLED','REJECTED') AND datetime(claim_at)>=datetime(?,'-30 days') AND datetime(claim_at)<=datetime(?)
    """,(pid,mid,cid,claim_at,claim_at)).fetchall(); conn.close()
    if dup:
        flags.append(create_flag_if_missing(pid,mid,cid,'DUPLICATE_CLAIM','Terdapat klaim aktif lain untuk pasien dan obat yang sama dalam 30 hari; perlu review.','HIGH',{'current_claim':claim_number,'other_claims':[{'id':r[0],'claim_number':r[1],'claim_at':r[2]} for r in dup]}))
    if looks_like_ambiguous_unit(med[7]) or looks_like_ambiguous_unit(claimed_unit):
        flags.append(create_flag_if_missing(pid,mid,cid,'DATA_QUALITY_UNIT','Format jumlah/satuan berpotensi ambigu; perlu standardisasi data.','LOW',{'medication_unit':med[7],'claim_unit':claimed_unit}))
    # Patient report open at claim time = review signal, not a fraud decision.
    conn=get_conn(); report=conn.execute("SELECT id,report_category,status FROM patient_reports WHERE patient_id=? AND medication_id=? AND status IN ('NEW','UNDER_REVIEW') ORDER BY id DESC LIMIT 1",(pid,mid)).fetchone(); conn.close()
    if report:
        flags.append(create_flag_if_missing(pid,mid,cid,'OPEN_PATIENT_REPORT','Terdapat laporan pasien yang belum selesai ditinjau untuk obat yang sama.','MEDIUM',{'report_id':report[0],'category':report[1],'status':report[2]}))

    # --- Aturan tambahan (V3.1) ---
    amount_value=float(amount or 0)
    if amount_value<=0:
        flags.append(create_flag_if_missing(pid,mid,cid,'ZERO_OR_MISSING_AMOUNT','Nilai klaim Rp 0 atau tidak diisi; data klaim tidak lengkap.','LOW',{'claim_amount':amount_value}))
    else:
        price=get_drug_reference_price(med)
        if price>0:
            reference_qty=int(comparable)
            expected_amount=price*reference_qty
            limit=expected_amount*PRICE_TOLERANCE
            if amount_value>limit:
                flags.append(create_flag_if_missing(pid,mid,cid,'PRICE_ABOVE_REFERENCE',f'Nilai klaim melebihi {PRICE_TOLERANCE:g}x harga acuan obat untuk jumlah yang diresepkan/diterima pasien.','HIGH',{'claim_amount':amount_value,'reference_price_per_unit':price,'reference_quantity':reference_qty,'expected_amount':expected_amount,'tolerance_limit':limit,'ratio':round(amount_value/expected_amount,2) if expected_amount else None}))

    if str(claimed_unit or '').strip().lower()!=str(med[7] or '').strip().lower():
        flags.append(create_flag_if_missing(pid,mid,cid,'UNIT_MISMATCH','Satuan pada klaim berbeda dari satuan obat pada resep.','LOW',{'medication_unit':med[7],'claim_unit':claimed_unit}))

    order=get_prescription_order(med[12]) if med[12] else None
    if order and order[5]:
        icd_code=order[5]; allowed=DIAGNOSIS_DRUG_MAP.get(icd_code)
        if allowed is not None and med[3] not in allowed and med[3] not in UNIVERSAL_DRUGS:
            flags.append(create_flag_if_missing(pid,mid,cid,'DIAGNOSIS_DRUG_MISMATCH',f'Obat {med[2]} tidak lazim untuk diagnosis {icd_code} ({order[6]}); perlu review klinis.','MEDIUM',{'icd_code':icd_code,'icd_name':order[6],'drug_code':med[3],'drug_name':med[2],'expected_drug_codes':sorted(allowed)}))

    refresh_claim_hold(cid)
    return flags


# Batas toleransi harga: klaim > (harga acuan x jumlah x PRICE_TOLERANCE) diberi flag.
PRICE_TOLERANCE=1.5

# Peta diagnosis (ICD-10) -> kode obat yang lazim. Ini data DEMO, bukan pedoman klinis resmi;
# sesuaikan dengan Formularium Nasional / PPK sebelum dipakai sungguhan.
DIAGNOSIS_DRUG_MAP={
    'J00':{'PCTM500','IBU400','CTZ10'},
    'J02.9':{'PCTM500','IBU400','AMOX500'},
    'J06.9':{'PCTM500','IBU400','AMOX500','CTZ10'},
    'R50.9':{'PCTM500','IBU400','ORS1L'},
    'I10':{'AMLO5','BISO5','CETO10'},
    'I20.9':{'BISO5','AMLO5','CETO10'},
    'E11.9':{'METF500','CETO10'},
    'K21.9':{'OMEP20'},
    'A09':{'ORS1L','PCTM500','AMOX500'},
    'M79.1':{'PCTM500','IBU400','MFR500'},
    'G43.9':{'PCTM500','IBU400','MFR500'},
    'L50.9':{'CTZ10'},
}
# Obat yang boleh menyertai diagnosis apa pun (suplemen).
UNIVERSAL_DRUGS={'VITC'}


def get_drug_reference_price(med):
    conn=get_conn()
    row=None
    if med[11]:
        row=conn.execute("SELECT price_reference FROM drug_master WHERE id=?",(med[11],)).fetchone()
    if not row:
        row=conn.execute("SELECT price_reference FROM drug_master WHERE code=?",(med[3],)).fetchone()
    conn.close()
    return float(row[0] or 0) if row else 0.0


def refresh_claim_hold(claim_id):
    """Klaim dengan flag HIGH yang masih OPEN ditahan (ON_HOLD); bila tidak ada lagi, dikembalikan ke SUBMITTED."""
    claim=get_claim(claim_id)
    if not claim: return None
    status=str(claim[8] or '').upper()
    conn=get_conn()
    high_open=conn.execute("SELECT COUNT(*) FROM fraud_flags WHERE claim_id=? AND severity='HIGH' AND status='OPEN'",(claim_id,)).fetchone()[0]
    new_status=None
    if high_open and status=='SUBMITTED': new_status='ON_HOLD'
    elif not high_open and status=='ON_HOLD': new_status='SUBMITTED'
    if new_status:
        conn.execute("UPDATE claim_records SET claim_status=? WHERE id=?",(new_status,claim_id)); conn.commit()
    conn.close()
    if new_status:
        write_audit('bpjs','CLAIM_PUT_ON_HOLD' if new_status=='ON_HOLD' else 'CLAIM_HOLD_RELEASED','Claim',claim_id,patient_id=claim[1],medication_id=claim[2],claim_id=claim_id,metadata={'claim_number':claim[3],'from':status,'to':new_status,'open_high_flags':high_open})
        upsert_claim_fhir(claim_id)
    return new_status


def latest_active_claim_id(patient_id,medication_id):
    conn=get_conn(); row=conn.execute("SELECT id FROM claim_records WHERE patient_id=? AND medication_id=? AND UPPER(claim_status) NOT IN ('CANCELLED','REJECTED') ORDER BY claim_at DESC,id DESC LIMIT 1",(patient_id,medication_id)).fetchone(); conn.close()
    return row[0] if row else None


def flag_patient_report(report_id):
    """Laporan pasien otomatis menjadi flag review dan dikaitkan ke klaim aktif terbaru untuk obat tersebut (bila ada)."""
    r=get_patient_report(report_id)
    if not r: return None
    rid,pid,_,_,mid,_,category,_,status,_,_,_,_=r
    cid=latest_active_claim_id(pid,mid)
    # Satu flag per laporan: cari flag yang sudah ada untuk report_id ini.
    conn=get_conn(); existing=None
    for fid_row,claim_row,evidence_row in conn.execute("SELECT id,claim_id,evidence_json FROM fraud_flags WHERE medication_id=? AND rule_code='PATIENT_REPORT_REVIEW' ORDER BY id DESC",(mid,)):
        try: ev=json.loads(evidence_row or '{}')
        except Exception: ev={}
        if ev.get('report_id')==rid: existing=(fid_row,claim_row); break
    if existing:
        if existing[1] is None and cid:
            conn.execute("UPDATE fraud_flags SET claim_id=? WHERE id=?",(cid,existing[0])); conn.commit()
        conn.close(); fid=existing[0]
    else:
        cur=conn.cursor(); cur.execute("INSERT INTO fraud_flags(patient_id,medication_id,claim_id,rule_code,description,severity,status,evidence_json) VALUES (?,?,?,?,?,?,'OPEN',?)",
            (pid,mid,cid,'PATIENT_REPORT_REVIEW','Laporan pasien perlu ditinjau sebagai sinyal administratif/klinis sebelum klaim diproses.','MEDIUM',json.dumps({'report_id':rid,'category':category,'report_status':status,'linked_claim_id':cid},ensure_ascii=False)))
        fid=cur.lastrowid; conn.commit(); conn.close()
    if cid: refresh_claim_hold(cid)
    return fid


def rescreen_all_claims():
    conn=get_conn(); ids=[r[0] for r in conn.execute("SELECT id FROM claim_records WHERE UPPER(claim_status) NOT IN ('CANCELLED','REJECTED') ORDER BY id")]
    open_reports=[r[0] for r in conn.execute("SELECT id FROM patient_reports WHERE status IN ('NEW','UNDER_REVIEW')")]; conn.close()
    before=get_metrics()['open_flags']
    for cid in ids: run_fraud_checks_for_claim(cid)
    for rid in open_reports: flag_patient_report(rid)
    after=get_metrics()['open_flags']
    write_audit('bpjs','CLAIMS_RESCREENED','Claim','ALL',metadata={'claims':len(ids),'new_open_flags':after-before})
    return len(ids), after-before


def get_fraud_flags(status='OPEN'):
    conn=get_conn(); params=[]; sql="""
        SELECT f.id,f.patient_id,p.name,f.medication_id,m.name,f.claim_id,c.claim_number,f.rule_code,f.description,f.severity,f.status,f.evidence_json,f.detected_at,f.reviewed_at
        FROM fraud_flags f JOIN patients p ON p.id=f.patient_id JOIN medications m ON m.id=f.medication_id LEFT JOIN claim_records c ON c.id=f.claim_id
    """
    if status: sql += " WHERE f.status=?"; params.append(status)
    sql += " ORDER BY CASE f.severity WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 ELSE 3 END,f.detected_at DESC"; rows=conn.execute(sql,params).fetchall(); conn.close(); return rows


def update_flag_status(flag_id,new_status):
    conn=get_conn(); conn.execute("UPDATE fraud_flags SET status=?,reviewed_at=? WHERE id=?",(new_status,utc_now_iso(),flag_id)); row=conn.execute("SELECT claim_id FROM fraud_flags WHERE id=?",(flag_id,)).fetchone(); conn.commit(); conn.close()
    if row and row[0]: refresh_claim_hold(row[0])

# ============================================================
# FHIR RESOURCE BUILDERS
# ============================================================

def fhir_patient_resource(patient):
    pid,user_id,name,doctor,hospital,clinic=patient
    return {'resourceType':'Patient','id':stable_fhir_id('patient',pid),'identifier':[{'system':'urn:check-obat:user-id','value':user_id}],'name':[{'text':name}],'managingOrganization':{'display':hospital}}


def fhir_organization_resource(hospital):
    return {'resourceType':'Organization','id':stable_fhir_id('org',hospital),'identifier':[{'system':'urn:check-obat:hospital','value':hospital}],'name':hospital}


def fhir_practitioner_resource(doctor):
    return {'resourceType':'Practitioner','id':stable_fhir_id('practitioner',doctor),'identifier':[{'system':'urn:check-obat:doctor','value':doctor}],'name':[{'text':doctor}]}


def fhir_condition_resource(order):
    return {'resourceType':'Condition','id':stable_fhir_id('condition',order[0]),'subject':{'reference':f"Patient/{stable_fhir_id('patient',order[2])}"},'code':{'coding':[{'system':'http://hl7.org/fhir/sid/icd-10','code':order[5] or 'UNKNOWN','display':order[6] or 'Unspecified'}]},'note':[{'text':order[7]}] if order[7] else []}


def fhir_encounter_resource(order):
    return {'resourceType':'Encounter','id':stable_fhir_id('encounter',order[0]),'status':'finished','class':{'code':'AMB','display':'ambulatory'},'subject':{'reference':f"Patient/{stable_fhir_id('patient',order[2])}"},'participant':[{'individual':{'reference':f"Practitioner/{stable_fhir_id('practitioner',order[4])}", 'display':order[4]}}], 'period':{'start':order[11]}}


def fhir_medication_resource(med):
    return {'resourceType':'Medication','id':stable_fhir_id('med',med[0]),'code':{'coding':[{'system':'urn:check-obat:local-medication-code','code':med[3],'display':med[2]}],'text':med[2]},'form':{'text':med[4]},'extension':[{'url':'urn:check-obat:purpose','valueString':med[5]},{'url':'urn:check-obat:is-jkn','valueBoolean':bool(med[10])}]}


def fhir_medication_request_resource(med, order):
    return {'resourceType':'MedicationRequest','id':stable_fhir_id('medrequest',med[0]),'status':'active','intent':'order','subject':{'reference':f"Patient/{stable_fhir_id('patient',med[1])}"},'encounter':{'reference':f"Encounter/{stable_fhir_id('encounter',order[0])}"},'medicationReference':{'reference':f"Medication/{stable_fhir_id('med',med[0])}",'display':med[2]},'authoredOn':order[11],'dosageInstruction':[{'text':med[8]}],'dispenseRequest':{'quantity':{'value':int(med[6]),'unit':med[7]}}}


def fhir_medication_dispense_resource(med, patient, verification, order=None, pp=None):
    verified=bool(verification[2]) if verification else False
    dispensed_quantity=med[13] if med[13] is not None else med[6]
    resource={'resourceType':'MedicationDispense','id':stable_fhir_id('dispense',med[0]),'status':'completed' if verified else 'in-progress','medicationReference':{'reference':f"Medication/{stable_fhir_id('med',med[0])}",'display':med[2]},'subject':{'reference':f"Patient/{stable_fhir_id('patient',patient[0])}",'display':patient[2]},'quantity':{'value':int(dispensed_quantity),'unit':med[7]},'dosageInstruction':[{'text':med[8]}], 'identifier':[{'system':'urn:check-obat:medication','value':f'MED-{med[0]}'}]}
    ext=[{'url':'urn:check-obat:is-jkn','valueBoolean':bool(med[10])}]
    if pp:
        if pp[8]: ext.append({'url':'urn:check-obat:pharmacy-queue-number','valueString':pp[8]})
        if pp[2]: ext.append({'url':'urn:check-obat:pharmacist-name','valueString':pp[2]})
        if pp[5] is not None: ext.append({'url':'urn:check-obat:wait-minutes','valueInteger':int(pp[5])})
    resource['extension']=ext
    if verification and verification[4]: resource['whenHandedOver']=verification[4]
    return resource


def fhir_coverage_resource(patient,payer_type):
    return {'resourceType':'Coverage','id':stable_fhir_id('coverage',f"{patient[0]}:{payer_type}"),'status':'active','beneficiary':{'reference':f"Patient/{stable_fhir_id('patient',patient[0])}",'display':patient[2]},'payor':[{'display':payer_type}]}


def fhir_claim_resource(claim):
    cid,pid,mid,num,payer,qty,unit,amount,status,claim_at,external=claim
    med=get_medication(mid)
    return {'resourceType':'Claim','id':stable_fhir_id('claim',cid),'status':'active' if status.upper() not in {'CANCELLED','REJECTED'} else 'cancelled','use':'claim','patient':{'reference':f"Patient/{stable_fhir_id('patient',pid)}"},'created':claim_at,'provider':{'display':'Check Obat'},'insurer':{'display':payer},'item':[{'sequence':1,'productOrService':{'coding':[{'system':'urn:check-obat:local-medication-code','code':med[3] if med else 'UNKNOWN','display':med[2] if med else 'Unknown'}]},'quantity':{'value':int(qty),'unit':unit}}],'total':{'value':float(amount),'currency':'IDR'}}


def fhir_provenance_resource(medication_id, verification_at):
    med=get_medication(medication_id); patient=get_patient(med[1]) if med else None
    if not med or not patient:return None
    verification=get_verification(medication_id)
    patient_reference=f"Patient/{stable_fhir_id('patient',patient[0])}"
    if verification and verification[7]=='PROXY':
        activity='Declared patient representative receipt confirmation'
        agent={'who':{'display':'Declared patient representative'},'onBehalfOf':{'reference':patient_reference,'display':patient[2]}}
    else:
        activity='Patient receipt confirmation'
        agent={'who':{'reference':patient_reference,'display':patient[2]}}
    return {'resourceType':'Provenance','id':stable_fhir_id('provenance',f"{medication_id}:{verification_at}"),'target':[{'reference':f"MedicationDispense/{stable_fhir_id('dispense',medication_id)}"}], 'recorded':verification_at,'activity':{'text':activity},'agent':[agent]}


def fhir_audit_event_resource(action,object_type,object_id,patient_id=None,medication_id=None,claim_id=None):
    r={'resourceType':'AuditEvent','id':stable_fhir_id('audit',uuid.uuid4().hex),'recorded':utc_now_iso(),'action':'C' if action.endswith(('CREATED','SENT_TO_PHARMACY')) else 'U','agent':[{'requestor':True,'type':{'text':'Check Obat'}}],'source':{'observer':{'display':'Check Obat'}}}
    if patient_id:r['entity']=[{'what':{'reference':f"Patient/{stable_fhir_id('patient',patient_id)}"},'type':{'text':'Patient'}}]
    else:r['entity']=[{'what':{'reference':f"{object_type}/{object_id}"},'type':{'text':object_type}}]
    return r


def fhir_patient_report_resource(report):
    rid,pid,pname,puser,mid,mname,category,description,status,created,reviewed,reviewed_by,review_note=report
    return {'resourceType':'Communication','id':stable_fhir_id('report',rid),'status':'completed','subject':{'reference':f"Patient/{stable_fhir_id('patient',pid)}"},'about':[{'reference':f"MedicationDispense/{stable_fhir_id('dispense',mid)}"}],'sent':created,'payload':[{'contentString':f"[{category}] {description}"}], 'extension':[{'url':'urn:check-obat:report-status','valueString':status}]}

# ============================================================
# FHIR REPOSITORY BRIDGE
# ============================================================

def upsert_fhir_resource(local_type,local_id,fhir_type,resource,sync_status='LOCAL',sync_error=None,fhir_id=None):
    fhir_id=fhir_id or resource.get('id') or stable_fhir_id(fhir_type.lower(),local_id); resource=dict(resource); resource['id']=fhir_id; serialized=json_text(resource)
    conn=get_conn(); existing=conn.execute("SELECT id,version,fhir_id,resource_json,sync_status,sync_error FROM fhir_resources WHERE local_type=? AND local_id=? AND fhir_type=?",(local_type,local_id,fhir_type)).fetchone()
    if existing:
        if existing[2]==fhir_id and existing[3]==serialized and existing[4]==sync_status and existing[5]==sync_error: conn.close(); return existing[0]
        conn.execute("UPDATE fhir_resources SET fhir_id=?,resource_json=?,version=?,sync_status=?,sync_error=?,updated_at=? WHERE id=?",(fhir_id,serialized,int(existing[1])+1,sync_status,sync_error,local_now_sql(),existing[0])); rid=existing[0]
    else:
        cur=conn.cursor(); cur.execute("INSERT INTO fhir_resources(local_type,local_id,fhir_type,fhir_id,resource_json,version,sync_status,sync_error) VALUES (?,?,?,?,?,?,?,?)",(local_type,local_id,fhir_type,fhir_id,serialized,1,sync_status,sync_error)); rid=cur.lastrowid
    conn.commit(); conn.close(); return rid


def upsert_patient_fhir(patient_id):
    p=get_patient(patient_id)
    if not p:return
    upsert_fhir_resource('patients',patient_id,'Patient',fhir_patient_resource(p)); upsert_fhir_resource('patients',patient_id,'Organization',fhir_organization_resource(p[4])); upsert_fhir_resource('patients',patient_id,'Practitioner',fhir_practitioner_resource(p[3]))


def upsert_prescription_order_fhir(order_id):
    order=get_prescription_order(order_id)
    if not order:return
    upsert_patient_fhir(order[2]); upsert_fhir_resource('prescription_orders',order_id,'Encounter',fhir_encounter_resource(order)); upsert_fhir_resource('prescription_orders',order_id,'Condition',fhir_condition_resource(order))
    for med in get_order_medications(order_id):
        upsert_fhir_resource('medications',med[0],'MedicationRequest',fhir_medication_request_resource(med,order))


def upsert_medication_fhir(medication_id):
    med=get_medication(medication_id)
    if not med:return
    patient=get_patient(med[1]); ver=get_verification(medication_id)
    upsert_patient_fhir(med[1]); upsert_fhir_resource('medications',medication_id,'Medication',fhir_medication_resource(med))
    pp=current_queue_status(med[12]) if med[12] else None
    upsert_fhir_resource('medications',medication_id,'MedicationDispense',fhir_medication_dispense_resource(med,patient,ver,get_prescription_order(med[12]) if med[12] else None,pp))
    if med[12]:
        order=get_prescription_order(med[12]); upsert_fhir_resource('medications',medication_id,'MedicationRequest',fhir_medication_request_resource(med,order))


def create_verification_provenance(medication_id,verification_at):
    r=fhir_provenance_resource(medication_id,verification_at)
    if r: upsert_fhir_resource('verifications',medication_id,'Provenance',r)


def upsert_claim_fhir(claim_id):
    claim=get_claim(claim_id)
    if not claim:return
    patient=get_patient(claim[1]);
    if patient: upsert_fhir_resource('claim_records',claim_id,'Coverage',fhir_coverage_resource(patient,claim[4]))
    upsert_fhir_resource('claim_records',claim_id,'Claim',fhir_claim_resource(claim))


def get_patient_report(report_id):
    conn=get_conn(); row=conn.execute("""
        SELECT r.id,r.patient_id,p.name,p.user_id,r.medication_id,m.name,r.report_category,r.description,r.status,r.created_at,r.reviewed_at,r.reviewed_by,r.review_note FROM patient_reports r JOIN patients p ON p.id=r.patient_id JOIN medications m ON m.id=r.medication_id WHERE r.id=?
    """,(report_id,)).fetchone(); conn.close(); return row


def upsert_patient_report_fhir(report_id):
    r=get_patient_report(report_id)
    if r: upsert_fhir_resource('patient_reports',report_id,'Communication',fhir_patient_report_resource(r))


def get_fhir_resources_for_patient(patient_id):
    conn=get_conn(); rows=conn.execute("""
        SELECT id,local_type,local_id,fhir_type,fhir_id,resource_json,version,sync_status,last_sync_at,sync_error,updated_at FROM fhir_resources
        WHERE (local_type='patients' AND local_id=?)
           OR (local_type='medications' AND local_id IN (SELECT id FROM medications WHERE patient_id=?))
           OR (local_type='prescription_orders' AND local_id IN (SELECT id FROM prescription_orders WHERE patient_id=?))
           OR (local_type='verifications' AND local_id IN (SELECT id FROM medications WHERE patient_id=?))
           OR (local_type='claim_records' AND local_id IN (SELECT id FROM claim_records WHERE patient_id=?))
           OR (local_type='patient_reports' AND local_id IN (SELECT id FROM patient_reports WHERE patient_id=?))
           OR (local_type='audit_logs' AND local_id IN (SELECT id FROM audit_logs WHERE patient_id=?))
        ORDER BY fhir_type,id
    """,(patient_id,patient_id,patient_id,patient_id,patient_id,patient_id,patient_id)).fetchall(); conn.close(); return rows


def build_patient_bundle(patient_id):
    entries=[]
    for row in get_fhir_resources_for_patient(patient_id):
        try:r=json.loads(row[5])
        except Exception:continue
        entries.append({'fullUrl':f"urn:uuid:{r.get('id',uuid.uuid4().hex)}",'resource':r})
    return {'resourceType':'Bundle','type':'collection','id':stable_fhir_id('bundle',patient_id),'timestamp':utc_now_iso(),'entry':entries}


def sync_fhir_resource_row(row_id,base_url,token,timeout=20):
    if not base_url or not token: raise RuntimeError('FHIR_BASE_URL dan FHIR_ACCESS_TOKEN belum dikonfigurasi.')
    conn=get_conn(); row=conn.execute("SELECT id,fhir_type,fhir_id,resource_json FROM fhir_resources WHERE id=?",(row_id,)).fetchone()
    if not row:conn.close();raise ValueError('FHIR resource tidak ditemukan.')
    _,fhir_type,fhir_id,raw=row; resource=json.loads(raw); headers={'Authorization':f'Bearer {token}','Content-Type':'application/fhir+json','Accept':'application/fhir+json'}
    response=requests.put(f"{base_url}/{fhir_type}/{fhir_id}",headers=headers,json=resource,timeout=timeout)
    if response.status_code not in {200,201}: response=requests.post(f"{base_url}/{fhir_type}",headers=headers,json=resource,timeout=timeout)
    if response.status_code not in {200,201}:
        err=f"HTTP {response.status_code}: {response.text[:500]}"; conn.execute("UPDATE fhir_resources SET sync_status='ERROR',sync_error=?,updated_at=? WHERE id=?",(err,local_now_sql(),row_id)); conn.commit(); conn.close(); raise RuntimeError(err)
    try: returned_id=response.json().get('id',fhir_id)
    except Exception: returned_id=fhir_id
    conn.execute("UPDATE fhir_resources SET fhir_id=?,sync_status='SYNCED',last_sync_at=?,sync_error=NULL,updated_at=? WHERE id=?",(returned_id,utc_now_iso(),local_now_sql(),row_id)); conn.commit(); conn.close(); return returned_id


def backfill_fhir_repository():
    conn=get_conn(); pids=[r[0] for r in conn.execute('SELECT id FROM patients')]; mids=[r[0] for r in conn.execute('SELECT id FROM medications')]; oids=[r[0] for r in conn.execute('SELECT id FROM prescription_orders')]; cids=[r[0] for r in conn.execute('SELECT id FROM claim_records')]; rids=[r[0] for r in conn.execute('SELECT id FROM patient_reports')]; conn.close()
    for x in pids: upsert_patient_fhir(x)
    for x in oids: upsert_prescription_order_fhir(x)
    for x in mids: upsert_medication_fhir(x)
    for x in cids: upsert_claim_fhir(x)
    for x in rids: upsert_patient_report_fhir(x)

# ============================================================
# METRICS
# ============================================================

def get_metrics():
    conn=get_conn(); m={
        'patients':conn.execute('SELECT COUNT(*) FROM patients').fetchone()[0],
        'orders':conn.execute('SELECT COUNT(*) FROM prescription_orders').fetchone()[0],
        'pharmacy_waiting':conn.execute("SELECT COUNT(*) FROM pharmacy_processing WHERE status IN ('WAITING_TURN','CALLED','READY_FOR_PICKUP')").fetchone()[0],
        'verified':conn.execute('SELECT COUNT(*) FROM verifications WHERE verified=1').fetchone()[0],
        'reports':conn.execute("SELECT COUNT(*) FROM patient_reports WHERE status IN ('NEW','UNDER_REVIEW')").fetchone()[0],
        'claims':conn.execute('SELECT COUNT(*) FROM claim_records').fetchone()[0],
        'open_flags':conn.execute("SELECT COUNT(*) FROM fraud_flags WHERE status='OPEN'").fetchone()[0],
        'high_flags':conn.execute("SELECT COUNT(*) FROM fraud_flags WHERE status='OPEN' AND severity='HIGH'").fetchone()[0],
        'fhir':conn.execute('SELECT COUNT(*) FROM fhir_resources').fetchone()[0],
    }; conn.close(); return m

# ============================================================
# UI COMPONENTS
# ============================================================

st.markdown("""
<style>
.app-header{display:flex;align-items:center;gap:12px;margin:8px 0 20px}
.header-title{font-size:28px;font-weight:750;color:#263c36}
.header-subtitle{font-size:13px;color:#777;margin-top:4px}
.card{background:white;border:1px solid #e3e8e5;border-radius:12px;padding:16px 18px;margin-bottom:12px}
.badge{display:inline-block;padding:4px 9px;border-radius:999px;font-size:12px;font-weight:700}
.badge-green{background:#e7f7ef;color:#166b50}.badge-yellow{background:#fff3dc;color:#95620d}.badge-blue{background:#e9f2ff;color:#1e4f9a}.badge-red{background:#fde8e8;color:#a11b1b}.badge-gray{background:#eef0f2;color:#5d6770}
.alert-high{border-left:5px solid #b91c1c;padding-left:12px}.alert-medium{border-left:5px solid #d97706;padding-left:12px}.alert-low{border-left:5px solid #6b7280;padding-left:12px}
.small{font-size:12px;color:#777}.queue-number{font-size:30px;font-weight:800;letter-spacing:1px}
.home-brand{display:flex;align-items:center;gap:10px;font-size:21px;font-weight:800;color:#203b34;margin:4px 0 34px}
.home-brand-mark{display:grid;place-items:center;width:42px;height:42px;border-radius:15px;background:#e8f4ec;font-size:25px}
.home-hero{padding:10px 0 22px}
.home-pill{display:inline-block;border-radius:999px;background:#fff0bf;color:#74520d;padding:8px 14px;font-size:14px;font-weight:750}
.home-title{font-size:clamp(38px,5vw,62px);line-height:1.08;letter-spacing:-1.8px;font-weight:850;color:#203b34;margin:18px 0 14px}
.home-title span{color:#16836c}
.home-description{max-width:530px;font-size:18px;line-height:1.7;color:#61716b}
.home-art{position:relative;display:grid;place-items:center;min-height:340px}
.home-art-orb{position:absolute;width:270px;height:270px;border-radius:50%;background:#e3f2e8}
.home-art-main{position:relative;z-index:1;font-size:130px;filter:drop-shadow(0 12px 8px #18352b1c)}
.home-float{position:absolute;z-index:2;display:grid;place-items:center;width:62px;height:62px;border-radius:20px;background:#fff;box-shadow:0 10px 30px #244c3c1a;font-size:31px}
.home-float-one{left:7%;top:12%}.home-float-two{right:7%;top:16%}.home-float-three{left:10%;bottom:13%}.home-float-four{right:6%;bottom:18%}
.home-section-title{text-align:center;font-size:30px;font-weight:800;color:#203b34;margin:0}
.home-section-subtitle{text-align:center;color:#718079;margin-top:8px}
.home-step-number{display:grid;place-items:center;width:32px;height:32px;border-radius:50%;background:#eff3ef;font-weight:800;color:#53645c}
.home-step-icon{font-size:36px}
.home-step-title{font-size:17px;font-weight:750;margin:12px 0 4px;color:#203b34}
.home-step-copy{font-size:13px;line-height:1.6;color:#718079}
.home-role-icon{font-size:42px;line-height:1.2}
.home-role-title{font-size:21px;font-weight:800;color:#203b34;margin-top:12px}
.home-role-copy{min-height:40px;font-size:13px;line-height:1.5;color:#718079;margin:4px 0 14px}
.home-role-card{height:100%;border-radius:22px}
.home-role-card [data-testid="stVerticalBlock"]{gap:8px}
@media(max-width:700px){.home-brand{margin-bottom:20px}.home-title{letter-spacing:-1px}.home-art{min-height:280px}.home-art-orb{width:220px;height:220px}.home-art-main{font-size:105px}.home-float{width:52px;height:52px;font-size:26px}}
</style>
""", unsafe_allow_html=True)


def header(title, subtitle=None):
    s=f"<div class='header-subtitle'>{escape(subtitle)}</div>" if subtitle else ""
    st.markdown(f"<div class='app-header'><div><div class='header-title'>{escape(title)}</div>{s}</div></div>",unsafe_allow_html=True)


def status_badge(status):
    s=str(status or '').upper(); cls='badge-gray'
    if s in {'COMPLETED','DISPENSED','READY_FOR_PICKUP'}: cls='badge-green'
    elif s in {'CALLED','PHARMACY_RECEIVED'}: cls='badge-blue'
    elif s in {'WAITING_TURN','WAITING_PHARMACY','SENT_TO_PHARMACY'}: cls='badge-yellow'
    elif s in {'NEW','OPEN','ON_HOLD'}: cls='badge-red'
    return f"<span class='badge {cls}'>{escape(str(status))}</span>"


def auto_refresh(key, interval=5000):
    st_autorefresh(interval=interval, key=key)


def select_dashboard(role):
    st.session_state["role"] = role


def home_page():
    roles = [
        ("Dokter", "🩺", "Buat diagnosis dan kirim resep ke Farmasi."),
        ("Farmasi / Apoteker", "⚗️", "Terima resep, kelola antrean, dan siapkan obat."),
        ("Pasien", "🙋", "Pantau obat, antrean, dan konfirmasi penerimaan."),
        ("BPJS", "🛡️", "Tinjau laporan, klaim, dan screening."),
    ]
    steps = [
        ("🩺", "Dokter menulis resep", "Diagnosis dan obat dikirim langsung ke Farmasi."),
        ("⚗️", "Farmasi menyiapkan", "Pasien mendapat nomor antrean dan perkiraan waktu."),
        ("🙋", "Pasien menerima obat", "Periksa obatnya, lalu konfirmasi penerimaan."),
        ("🛡️", "BPJS memeriksa", "Klaim dicocokkan untuk menemukan hal yang perlu ditinjau."),
    ]

    st.markdown(
        "<div class='home-brand'><span class='home-brand-mark'>💊</span><span>Cek Obat</span></div>",
        unsafe_allow_html=True,
    )
    hero_copy, hero_art = st.columns([1.15, 0.85], vertical_alignment="center", gap="large")
    with hero_copy:
        st.markdown(
            """
            <div class="home-hero">
              <span class="home-pill">✨ Resep jelas, hati tenang</span>
              <h1 class="home-title">Obatmu, dari dokter <span>sampai ke tangan</span> 🎉</h1>
              <p class="home-description">Pantau resep, nomor antrean Farmasi, dan konfirmasi obat diterima — dengan langkah sederhana yang siapa pun bisa pahami.</p>
            </div>
            """,
            unsafe_allow_html=True,
        )
        patient_cta, roles_cta = st.columns([1, 1], gap="small")
        with patient_cta:
            st.button(
                "Saya Pasien 🙋",
                key="home_patient",
                type="primary",
                width="stretch",
                on_click=select_dashboard,
                args=("Pasien",),
            )
        with roles_cta:
            st.markdown(
                "<a href='#peran' style='display:block;text-align:center;padding:11px 14px;border:1px solid #dce5df;border-radius:14px;color:#203b34;text-decoration:none;font-weight:700;background:#fff'>Pilih peran lain</a>",
                unsafe_allow_html=True,
            )
    with hero_art:
        st.markdown(
            """
            <div class="home-art">
              <div class="home-art-orb"></div>
              <div class="home-art-main">🧑‍⚕️</div>
              <div class="home-float home-float-one">💊</div>
              <div class="home-float home-float-two">🧴</div>
              <div class="home-float home-float-three">🎁</div>
              <div class="home-float home-float-four">📣</div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    st.space("large")
    st.markdown(
        "<h2 class='home-section-title'>Begini alurnya, gampang kan? 👇</h2>"
        "<p class='home-section-subtitle'>Setiap tahap punya informasi dan tindak lanjut yang jelas.</p>",
        unsafe_allow_html=True,
    )
    step_columns = st.columns(4, gap="medium")
    for index, (emoji, title, description) in enumerate(steps, start=1):
        with step_columns[index - 1]:
            with st.container(border=True):
                st.markdown(
                    f"<div style='display:flex;align-items:center;justify-content:space-between'><span class='home-step-icon'>{emoji}</span><span class='home-step-number'>{index}</span></div>"
                    f"<div class='home-step-title'>{title}</div>"
                    f"<div class='home-step-copy'>{description}</div>",
                    unsafe_allow_html=True,
                )

    st.space("large")
    st.markdown(
        "<div id='peran'></div><h2 class='home-section-title'>Masuk sebagai siapa hari ini?</h2>"
        "<p class='home-section-subtitle'>Pilih dashboard sesuai peran Anda.</p>",
        unsafe_allow_html=True,
    )
    role_columns = st.columns(4, gap="medium")
    for index, (role, emoji, description) in enumerate(roles):
        with role_columns[index]:
            with st.container(border=True, height="stretch"):
                st.markdown(
                    f"<div class='home-role-icon'>{emoji}</div>"
                    f"<div class='home-role-title'>{role}</div>"
                    f"<div class='home-role-copy'>{description}</div>",
                    unsafe_allow_html=True,
                )
                st.button(
                    "Masuk →",
                    key=f"home_role_{index}",
                    width="stretch",
                    on_click=select_dashboard,
                    args=(role,),
                )

# ============================================================
# DOCTOR DASHBOARD
# ============================================================

def doctor_page():
    auto_refresh('doctor_realtime', 8000)
    header('🩺 Dashboard Dokter','Diagnosis, ICD-10, dan pengiriman resep ke Farmasi')
    doctors=get_doctors(); doctor_map={f"{d[1]} — {d[2]}":d for d in doctors}
    current_label=st.selectbox('Dokter yang sedang login', list(doctor_map.keys()), key='doctor_login')
    current=doctor_map[current_label]
    tabs=st.tabs(['Pasien & Pemeriksaan','Kirim Resep ke Farmasi','Riwayat Resep'])

    with tabs[0]:
        st.subheader('Pasien')
        col1,col2=st.columns(2)
        with col1:
            st.write('**Tambah pasien baru**')
            name=st.text_input('Nama Pasien',key='doc_new_name')
            hospital=st.text_input('Rumah Sakit',value='RS Demo',key='doc_hospital')
        with col2:
            clinic=st.text_input('Poli/Klinik',value='Poli Umum',key='doc_clinic')
            if st.button('➕ Tambah Pasien',key='doc_add_patient',use_container_width=True):
                if name.strip() and hospital.strip() and clinic.strip():
                    uid=add_patient(name,current[1],hospital,clinic); st.success(f'Pasien dibuat. User ID: **{uid}**'); st.rerun()
                else: st.error('Nama, rumah sakit, dan poli wajib diisi.')
        st.markdown('---')
        patients=get_all_patients()
        if not patients: st.info('Belum ada pasien. Tambahkan pasien terlebih dahulu.')
        else:
            pmap={f"{p[2]} ({p[1]}) — {p[4]}":p for p in patients}
            sel=st.selectbox('Pilih pasien',list(pmap.keys()),key='doc_patient')
            p=pmap[sel]
            st.write(f"**Pasien:** {p[2]} · **User ID:** {p[1]}")
            st.write(f"**Rumah sakit:** {p[4]} · **Poli:** {p[5]}")
            st.caption('Dashboard dokter tidak menampilkan nomor antrean pengambilan obat atau estimasi waktu obat; kedua informasi tersebut dikelola di Farmasi.')

    with tabs[1]:
        patients=get_all_patients()
        if not patients: st.info('Tambahkan pasien dahulu.')
        else:
            pmap={f"{p[2]} ({p[1]})":p for p in patients}
            sel=st.selectbox('Pasien resep',list(pmap.keys()),key='rx_patient'); p=pmap[sel]
            icds=get_icds(); icdmap={f"{x[1]} — {x[2]}":x for x in icds}
            icd_label=st.selectbox('Diagnosis / Kode ICD-10',list(icdmap.keys()),key='rx_icd'); icd=icdmap[icd_label]
            diag_note=st.text_area('Catatan diagnosis (opsional)',key='rx_diag_note')
            st.markdown('#### Pilih obat dari Master Obat')
            st.caption('Nama generik, kekuatan, status JKN, dan harga pada master saat ini adalah data DEMO; belum diverifikasi sebagai acuan resmi Fornas/BPJS.')
            drugs=get_drugs(); drugmap={f"{d[2]} — generik: {d[3] or 'belum dipetakan'} · {d[4] or '-'} · {'JKN' if d[9] else 'NON-JKN'}":d for d in drugs}
            selected_drugs=st.multiselect('Obat',list(drugmap.keys()),key='rx_drugs')
            med_rows=[]
            for label in selected_drugs:
                d=drugmap[label]
                c1,c2,c3=st.columns([2,1,2])
                with c1:
                    st.write(f"**Nama katalog:** {d[2]}")
                    st.write(f"Generik: **{d[3] or 'belum dipetakan'}** · Kekuatan: **{d[4] or '-'}** · Bentuk: **{d[5]}**")
                    st.caption(f"Kode internal {d[1]} · harga acuan DEMO Rp {float(d[10] or 0):,.0f} · satuan master {d[7]}")
                with c2: qty=st.number_input(f'Jumlah — {d[2]}',min_value=1,value=1,step=1,key=f'rx_qty_{d[0]}')
                with c3: freq=st.text_input(f'Aturan pakai — {d[2]}',value=d[8] or '',key=f'rx_freq_{d[0]}')
                med_rows.append({'drug':d,'quantity':qty,'frequency':freq})
            if st.button('📨 Kirim Resep ke Farmasi',type='primary',use_container_width=True,key='rx_submit'):
                if not selected_drugs: st.error('Pilih minimal satu obat.')
                else:
                    order_id=create_prescription_order(p[0],current[0],current[1],icd[1],icd[2],diag_note,p[4],p[5],med_rows)
                    st.success(f'Resep **{get_prescription_order(order_id)[1]}** berhasil dikirim ke Farmasi.'); st.rerun()

    with tabs[2]:
        rows=get_prescription_orders()
        if not rows: st.info('Belum ada resep.')
        else:
            for r in rows:
                with st.expander(f"{r[1]} · {r[3]} · {r[5]}"):
                    st.write(f"ICD: **{r[6]} — {r[7]}**")
                    st.write(f"Status order: {status_badge(r[11])}",unsafe_allow_html=True)
                    meds=get_order_medications(r[0])
                    for m in meds: st.write(f"- {m[2]} ({m[3]}) — {m[6]} {m[7]} — {m[8]}")

# ============================================================
# PHARMACY DASHBOARD
# ============================================================

def pharmacy_page():
    auto_refresh('pharmacy_realtime', 4000)
    header('💊 Dashboard Farmasi / Apoteker','Menerima resep dokter, membuat antrean pengambilan, dan memproses obat')
    pharmacists=get_pharmacists(); pmap={f"{p[1]} — {p[3]}":p for p in pharmacists}
    current_label=st.selectbox('Apoteker yang sedang bertugas',list(pmap.keys()),key='pharmacist_login'); current=pmap[current_label]
    st.caption('Nomor antrean farmasi dibuat terpisah dari antrean pelayanan dokter. Urutannya mengikuti waktu order diterima Farmasi.')
    tabs=st.tabs(['Order dari Dokter','Antrian Pengambilan','Riwayat'])

    with tabs[0]:
        orders=get_prescription_orders()
        incoming=[o for o in orders if not o[14]]
        if not incoming: st.success('Tidak ada order baru dari dokter.')
        for o in incoming:
            st.markdown(f"<div class='card'><b>{escape(o[1])}</b> · {escape(o[3])}<br><span class='small'>Dokter: {escape(o[5])} · ICD: {escape(o[6] or '-') } — {escape(o[7] or '-')}</span></div>",unsafe_allow_html=True)
            meds=get_order_medications(o[0])
            for m in meds: st.write(f"• {m[2]} ({m[3]}) — {m[6]} {m[7]} — {m[8]} — {'JKN' if m[10] else 'NON-JKN'}")
            st.markdown('**Verifikasi Farmasi**')
            c1,c2,c3=st.columns(3)
            with c1: wait=st.number_input('Waktu tunggu (menit)',min_value=1,max_value=240,value=20,step=5,key=f'wait_{o[0]}')
            with c2:
                seq=next_queue_sequence(today_key()); suggested=f'F-{today_key()}-{seq:03d}'
                queue=st.text_input('Konfirmasi nomor antrian pengambilan',value=suggested,key=f'q_{o[0]}')
            with c3: pharmacy_name=st.text_input('Nama apotek/farmasi',value=current[3] or 'Apotek Check Obat',key=f'pharm_{o[0]}')
            notes=st.text_area('Catatan farmasi (opsional)',key=f'pharm_note_{o[0]}')
            if st.button(f'✅ Terima & Verifikasi Farmasi — {o[1]}',type='primary',use_container_width=True,key=f'accept_{o[0]}'):
                try:
                    receive_order_at_pharmacy(o[0],current[0],current[1],pharmacy_name,wait,queue,notes); st.success('Order diterima Farmasi dan antrean pengambilan dibuat.'); st.rerun()
                except Exception as exc: st.error(str(exc))

    with tabs[1]:
        queue=get_pharmacy_queue(['WAITING_TURN','CALLED','READY_FOR_PICKUP','DISPENSED'])
        if not queue: st.info('Belum ada antrean pengambilan obat hari ini.')
        else:
            for q in queue:
                rid,oid,orderno,pid,pname,user_id,doc,icd,icdname,phname,pharmacy,received,wait,estimated,qnum,qseq,status,notified,dispensed,completed=q
                border='alert-high' if status=='CALLED' else ''
                with st.container(border=True):
                    c1,c2,c3=st.columns([1,2,2])
                    with c1:
                        st.markdown(f"<div class='queue-number'>{escape(qnum or '-')}</div>",unsafe_allow_html=True)
                        st.write(status_badge(status),unsafe_allow_html=True)
                    with c2:
                        st.write(f"**{pname}** ({user_id})")
                        st.write(f"Dokter: {doc}")
                        st.write(f"Apoteker: {phname or '-'}")
                    with c3:
                        st.write(f"Waktu tunggu: **{wait or '-'} menit**")
                        st.write(f"Estimasi siap: **{estimated or '-'}**")
                        st.write(f"Urutan kedatangan Farmasi: **{qseq}**")
                    meds=get_order_medications(oid)
                    for m in meds:
                        if status=='DISPENSED' and m[13] is not None:
                            st.write(f"• {m[2]} — diserahkan {m[13]} dari {m[6]} {m[7]}")
                        else:
                            st.write(f"• {m[2]} — resep {m[6]} {m[7]}")
                    if status=='WAITING_TURN':
                        st.info('Menunggu giliran. Pasien akan mendapat notifikasi saat nomor ini dipanggil.')
                    elif status=='DISPENSED':
                        st.success('Obat sudah diserahkan. Menunggu konfirmasi pasien.')
                    if status in {'CALLED','READY_FOR_PICKUP'}:
                        st.caption('Catat jumlah yang benar-benar diberikan. Isi 0 jika obat tersebut tidak diserahkan.')
                        with st.form(key=f'dispense_form_{oid}'):
                            dispensed_quantities={}
                            for m in meds:
                                dispensed_quantities[m[0]]=st.number_input(
                                    f'Jumlah diserahkan — {m[2]} ({m[7]})',
                                    min_value=0,
                                    max_value=int(m[6]),
                                    value=int(m[6]),
                                    step=1,
                                    key=f'disp_qty_{oid}_{m[0]}',
                                )
                            submitted=st.form_submit_button('📦 Simpan jumlah dan tandai penyerahan',use_container_width=True)
                        if submitted:
                            try:
                                mark_order_dispensed(oid,dispensed_quantities)
                                st.success('Jumlah aktual penyerahan tersimpan.')
                                st.rerun()
                            except (TypeError,ValueError) as exc:
                                st.error(str(exc))

    with tabs[2]:
        rows=get_pharmacy_queue(['COMPLETED','DISPENSED'])
        if not rows: st.info('Belum ada riwayat.')
        for q in rows:
            st.write(f"{q[14]} · {q[4]} · {status_badge(q[16])}",unsafe_allow_html=True)

# ============================================================
# PATIENT DASHBOARD
# ============================================================

def patient_page():
    auto_refresh('patient_realtime', 5000)
    header('📱 Dashboard Pasien','Melihat obat, notifikasi antrean Farmasi, konfirmasi penerimaan, dan melaporkan kejanggalan')
    uid=st.text_input('🔑 User ID Pasien',placeholder='Contoh: ABC123',key='patient_uid')
    if not uid: st.info('Masukkan User ID yang diberikan fasilitas kesehatan.'); return
    p=get_patient_by_user_id(uid)
    if not p: st.error('User ID tidak ditemukan.'); return
    pid,_,name,doctor,hospital,clinic=p
    st.markdown(f"<div class='card'><b>{escape(name)}</b> · {escape(uid.upper())}<br><span class='small'>{escape(hospital)} · {escape(clinic)} · Dokter: {escape(doctor)}</span></div>",unsafe_allow_html=True)
    notes=get_patient_notifications(pid)
    if notes:
        st.subheader('🔔 Notifikasi')
        for n in notes[:5]:
            nid,title,message,ntype,isread,created=n
            st.info(f"**{title}**\n\n{message}\n\n_{created}_")
    meds=get_patient_medications(pid)
    if not meds: st.info('Belum ada obat.'); return
    st.subheader('💊 Obat dari Dokter')
    verified=0; pending=0
    for m in meds:
        (mid,mname,code,form,purpose,qty,unit,freq,isjkn,isver,vertime,verat,verqty,vernote,order_id,created,dispensed_qty,verifier_type,verifier_name,verifier_relationship,consent_confirmed)=m
        if isver: verified+=1
        else: pending+=1
        pp=current_queue_status(order_id) if order_id else None
        order=get_prescription_order(order_id) if order_id else None
        with st.expander(f"{mname} — {('JKN' if isjkn else 'NON-JKN')} — {'✓ Terverifikasi' if isver else '⏳ Menunggu konfirmasi'}"):
            st.write(f"Kode: **{code}** · Bentuk: **{form}** · Jumlah resep: **{qty} {unit}**")
            if dispensed_qty is not None:
                st.write(f"Jumlah yang dicatat Farmasi diserahkan: **{dispensed_qty} {unit}**")
            elif order_id:
                st.caption('Jumlah aktual belum dicatat Farmasi (misalnya pada data lama).')
            st.write(f"Kegunaan: **{purpose}** · Aturan: **{freq}**")
            if order: st.write(f"Resep: **{order[1]}** · Dokter: **{order[4]}** · ICD: **{order[5]} — {order[6]}**")
            if pp:
                st.markdown(f"Nomor Pengambilan Farmasi: **{pp[8] or '-'}**",unsafe_allow_html=True)
                st.write(f"Apoteker: **{pp[2] or '-'}** · Waktu tunggu: **{pp[5] or '-'} menit**")
                st.write(f"Status Farmasi: {status_badge(pp[10])}",unsafe_allow_html=True)
                if pp[7]: st.write(f"Estimasi siap: **{pp[7]}**")
            if isver:
                if verifier_type=='PROXY':
                    st.info(f"Jumlah {verqty} {unit} dikonfirmasi wakil {verifier_name or '-'} ({verifier_relationship or 'hubungan belum tercatat'}) pada {verat or vertime or '-'}; persetujuan pasien dinyatakan.")
                else:
                    st.success(f"Jumlah {verqty} {unit} dikonfirmasi pasien {verifier_name or name} pada {verat or vertime or '-'}")
            else:
                can_verify=not pp or pp[10]=='DISPENSED'
                if can_verify:
                    confirmer=st.radio('Yang mengonfirmasi', ['Pasien sendiri','Wakil pasien'],horizontal=True,key=f'confirm_actor_{mid}')
                    confirmer_type='PROXY' if confirmer=='Wakil pasien' else 'PATIENT'
                    confirmer_name=name
                    confirmer_relationship=''
                    consent=False
                    if confirmer_type=='PROXY':
                        st.caption('Wakil membuka dashboard menggunakan User ID pasien. Data ini hanya deklarasi, bukan verifikasi identitas/kuasa.')
                        confirmer_name=st.text_input('Nama wakil',key=f'proxy_name_{mid}')
                        confirmer_relationship=st.text_input('Hubungan dengan pasien',key=f'proxy_relationship_{mid}')
                        consent=st.checkbox('Saya menyatakan pasien menyetujui wakil mengonfirmasi penerimaan obat.',key=f'proxy_consent_{mid}')
                    note_input=st.text_input('Catatan konfirmasi (opsional)',key=f'pv_{mid}',placeholder='Contoh: nama obat dan jumlah sesuai')
                    received_quantity=st.number_input(
                        f'Jumlah yang benar-benar diterima — {mname} ({unit})',
                        min_value=0,
                        max_value=int(qty),
                        value=int(dispensed_qty if dispensed_qty is not None else qty),
                        step=1,
                        key=f'patient_received_qty_{mid}',
                    )
                    if st.button(f'✓ Konfirmasi jumlah penerimaan — {mname}',use_container_width=True,key=f'verify_{mid}'):
                        try:
                            if verify_medication(mid,note_input,'patient',received_quantity,confirmer_type,confirmer_name,confirmer_relationship,consent):
                                st.success('Konfirmasi jumlah penerimaan tersimpan.')
                                st.rerun()
                        except ValueError as exc:
                            st.error(str(exc))
                else:
                    st.info('Konfirmasi jumlah penerimaan aktif setelah Farmasi mencatat penyerahan obat.')
            st.markdown('---')
            st.write('**Laporkan bila ada masalah**')
            category=st.selectbox('Apa yang tidak sesuai?',[
                'Nama obat berbeda','Dosis/kekuatan berbeda','Jumlah berbeda','Bentuk obat berbeda','Obat tidak diterima','Obat rusak','Lainnya'
            ],key=f'cat_{mid}')
            desc=st.text_area('Detail laporan',key=f'desc_{mid}',placeholder='Jelaskan masalah yang Anda temukan...')
            if st.button('🚩 Simpan Laporan Kejanggalan',key=f'report_{mid}',use_container_width=True):
                if desc.strip(): create_patient_report(pid,mid,category,desc); st.success('Laporan berhasil disimpan dan akan muncul pada dashboard BPJS.'); st.rerun()
                else: st.error('Detail laporan harus diisi.')
    st.markdown(f"<div class='card'><b>Ringkasan</b><br>✓ {verified} obat terkonfirmasi · ⏳ {pending} obat menunggu</div>",unsafe_allow_html=True)

# ============================================================
# BPJS DASHBOARD
# ============================================================

def bpjs_page():
    auto_refresh('bpjs_realtime', 5000)
    header('🛡️ Dashboard BPJS','Fraud monitoring, screening klaim, dan laporan kejanggalan dari pasien')
    metrics=get_metrics(); c1,c2,c3,c4,c5=st.columns(5); c1.metric('Pasien',metrics['patients']); c2.metric('Order',metrics['orders']); c3.metric('Klaim',metrics['claims']); c4.metric('Flag terbuka',metrics['open_flags']); c5.metric('Laporan pasien',metrics['reports'])
    tabs=st.tabs(['Fraud Monitoring','Laporan Pasien','Claim Screening','FHIR Repository'])

    with tabs[0]:
        flags=get_fraud_flags('OPEN')
        if not flags: st.success('Tidak ada flag terbuka saat ini.')
        for f in flags:
            fid,pid,pname,mid,mname,cid,cnum,rule,desc,severity,status,evidence,detected,reviewed=f
            cls='alert-high' if severity=='HIGH' else 'alert-medium' if severity=='MEDIUM' else 'alert-low'
            with st.container(border=True):
                st.markdown(f"<div class='{cls}'><b>{escape(rule)}</b> · {escape(severity)}<br>{escape(desc)}</div>",unsafe_allow_html=True)
                st.write(f"Pasien: **{pname}** · Obat: **{mname}** · Klaim: **{cnum or '-'}**")
                st.caption(f"Terdeteksi: {detected}")
                with st.expander('Evidence'): 
                    try: st.json(json.loads(evidence or '{}'))
                    except Exception: st.code(evidence or '{}',language='json')
                a,b=st.columns(2)
                with a:
                    if st.button('✅ Tandai REVIEWED',key=f'revflag_{fid}',use_container_width=True): update_flag_status(fid,'REVIEWED'); st.rerun()
                with b:
                    if st.button('↩️ Tutup',key=f'closeflag_{fid}',use_container_width=True): update_flag_status(fid,'CLOSED'); st.rerun()

    with tabs[1]:
        reports=get_patient_reports()
        if not reports: st.success('Belum ada laporan pasien.')
        for r in reports:
            rid,pid,pname,user,mid,mname,category,desc,status,created,reviewed,by,note=r
            with st.container(border=True):
                st.write(f"**{mname}** · Pasien: **{pname} ({user})**")
                st.write(f"Kategori: **{category}** · Status: {status_badge(status)}",unsafe_allow_html=True)
                st.write(desc)
                st.caption(f"Dibuat: {created}")
                c1,c2,c3=st.columns(3)
                with c1: new_status=st.selectbox('Status', ['NEW','UNDER_REVIEW','RESOLVED'], index=['NEW','UNDER_REVIEW','RESOLVED'].index(status) if status in ['NEW','UNDER_REVIEW','RESOLVED'] else 0,key=f'rstatus_{rid}')
                with c2: reviewer=st.text_input('Petugas BPJS',value='BPJS Reviewer',key=f'reviewer_{rid}')
                with c3: review_note=st.text_input('Catatan review',key=f'rnote_{rid}')
                if st.button('💾 Simpan Review Laporan',key=f'saver_{rid}',use_container_width=True): update_patient_report(rid,new_status,reviewer,review_note); upsert_patient_report_fhir(rid); st.rerun()
                linked=latest_active_claim_id(pid,mid)
                linked_claim=get_claim(linked) if linked else None
                st.caption(f"Klaim terkait: {linked_claim[3] if linked_claim else 'belum ada klaim untuk obat ini'}")
                if status in {'NEW','UNDER_REVIEW'}:
                    if st.button('🚨 Buat flag review untuk klaim/obat ini',key=f'flag_report_{rid}',use_container_width=True):
                        flag_patient_report(rid); st.success('Flag review dibuat dan dikaitkan ke klaim terkait (bila ada).'); st.rerun()

    with tabs[2]:
        st.caption('Modul ini merupakan simulasi intake/screening internal; bukan pengganti mekanisme klaim resmi.')
        st.caption('Status JKN, harga acuan, dan pemetaan obat pada master saat ini adalah data DEMO; hasil screening harga bukan batas resmi BPJS.')
        patients=get_all_patients(); pmap={f"{p[2]} ({p[1]})":p for p in patients}
        if pmap:
            sel=st.selectbox('Pasien',list(pmap.keys()),key='bp_claim_patient'); p=pmap[sel]; meds=get_patient_medications(p[0]); mmap={f"{m[1]} ({m[2]}) — {'JKN' if m[8] else 'NON-JKN'}":m for m in meds}
            if mmap:
                msel=st.selectbox('Obat',list(mmap.keys()),key='bp_claim_med'); mrow=mmap[msel]
                c1,c2,c3=st.columns(3)
                with c1: claim_no=st.text_input('Nomor Klaim',value=f'CLM-{datetime.now().strftime("%Y%m%d")}-{uuid.uuid4().hex[:4].upper()}',key='claim_no')
                with c2: payer=st.selectbox('Payer', ['JKN','NON_JKN'], index=0 if mrow[8] else 1,key='payer')
                with c3: cqty=st.number_input('Jumlah diklaim',min_value=1,value=int(mrow[5]),step=1,key='cqty')
                cunit=st.text_input('Satuan klaim',value=mrow[6],key='cunit'); amount=st.number_input('Nilai klaim (IDR)',min_value=0.0,value=0.0,step=1000.0,key='amount')
                if st.button('🧾 Terima Klaim & Jalankan Screening',type='primary',use_container_width=True,key='claim_submit'):
                    try: add_claim(p[0],mrow[0],claim_no,payer,cqty,cunit,amount,'SUBMITTED'); st.success('Klaim disimpan dan fraud screening dijalankan.'); st.rerun()
                    except Exception as exc: st.error(str(exc))
        st.markdown('---'); st.subheader('Riwayat Klaim')
        st.caption('Klaim dengan flag HIGH yang masih terbuka otomatis berstatus ON_HOLD. Status kembali SUBMITTED setelah semua flag HIGH ditandai REVIEWED/ditutup.')
        if st.button('🔁 Screening ulang semua klaim',key='rescreen_all',use_container_width=True):
            total,new_flags=rescreen_all_claims(); st.success(f'{total} klaim diperiksa ulang · {new_flags} flag baru.'); st.rerun()
        for c in get_claims():
            st.write(f"**{escape(c[8])}** · {escape(c[2])} · {escape(c[5])} · {escape(c[9])} · {c[10]} {escape(str(c[11]))} · Rp {c[12]:,.0f} · {status_badge(c[13])}",unsafe_allow_html=True)

    with tabs[3]:
        patients=get_all_patients()
        if not patients: st.info('Belum ada pasien.')
        else:
            pmap={f"{p[2]} ({p[1]})":p for p in patients}; sel=st.selectbox('Pasien FHIR',list(pmap.keys()),key='bp_fhir_patient'); pid=pmap[sel][0]
            bundle=build_patient_bundle(pid); st.write(f"Total resource lokal: **{len(bundle['entry'])}**"); st.json(bundle)
            st.download_button('⬇️ Download FHIR Bundle JSON',json_text(bundle),file_name=f'fhir_bundle_patient_{pid}.json',mime='application/fhir+json',use_container_width=True)
            st.markdown('---')
            for row in get_fhir_resources_for_patient(pid):
                rid,lt,lid,ft,fid,raw,version,sync,last_sync,err,updated=row
                a,b,c,d=st.columns([2,2,2,1]); a.write(f'**{ft}**'); b.write(f'{lt}/{lid}'); c.write(f'{fid} · {sync}')
                with d:
                    if st.button('Sync',key=f'sync_{rid}'):
                        if FHIR_BASE_URL and FHIR_ACCESS_TOKEN:
                            try: sync_fhir_resource_row(rid,FHIR_BASE_URL,FHIR_ACCESS_TOKEN); st.success('Synced'); st.rerun()
                            except Exception as exc: st.error(str(exc))
                        else: st.warning('FHIR endpoint/token belum diatur.')

# ============================================================
# MAIN ROUTER
# ============================================================

init_database()
if not st.session_state.get('fhir_backfilled'):
    backfill_fhir_repository()
    st.session_state.fhir_backfilled = True

st.sidebar.title('💊 Cek Obat')
st.session_state.setdefault("role", "Beranda")
role=st.sidebar.radio('Pilih dashboard', ['Beranda','Dokter','Farmasi / Apoteker','Pasien','BPJS'],key='role')
st.sidebar.markdown('---')
st.sidebar.caption('Mode demo/prototipe. Pemilihan role bukan autentikasi produksi.')
st.sidebar.caption('Pembaruan berkala: 4–8 detik')
if os.getenv("CHECK_OBAT_DEMO_JARINGAN") == "1":
    st.warning("Demo bersama. Gunakan hanya nama dan data pasien fiktif.")
else:
    st.sidebar.caption(f"Database: `{DB_FILE}`")

if role=='Beranda': home_page()
elif role=='Dokter': doctor_page()
elif role=='Farmasi / Apoteker': pharmacy_page()
elif role=='Pasien': patient_page()
else: bpjs_page()

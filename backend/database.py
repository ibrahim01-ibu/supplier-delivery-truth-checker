"""Database schema and connection management for Supplier Delivery Truth Checker.
Starts with an empty database. NEVER seed fictional business data.
"""
from datetime import datetime
import logging
import os
from typing import Optional
from sqlalchemy import (
    Column,
    String,
    Integer,
    Float,
    DateTime,
    ForeignKey,
    LargeBinary,
    Text,
    create_engine,
    select
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

Base = declarative_base()

class Supplier(Base):
    __tablename__ = "suppliers"

    id = Column(String(36), primary_key=True)
    name = Column(String(200), nullable=False, unique=True, index=True)
    contact_phone = Column(String(50), nullable=True)
    gstin = Column(String(50), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    purchase_orders = relationship("PurchaseOrder", back_populates="supplier")
    invoices = relationship("SupplierInvoice", back_populates="supplier")
    grns = relationship("GoodsReceivedNote", back_populates="supplier")

class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"

    id = Column(String(36), primary_key=True)
    po_number = Column(String(100), nullable=False, unique=True, index=True)
    supplier_id = Column(String(36), ForeignKey("suppliers.id"), nullable=False)
    order_date = Column(DateTime, default=datetime.utcnow)
    total_expected_amount = Column(Float, nullable=False, default=0.0)
    status = Column(String(50), default="PENDING")  # PENDING, PARTIALLY_RECEIVED, COMPLETED, DISCREPANCY
    created_at = Column(DateTime, default=datetime.utcnow)

    supplier = relationship("Supplier", back_populates="purchase_orders")
    items = relationship("POItem", back_populates="purchase_order", cascade="all, delete-orphan")
    invoices = relationship("SupplierInvoice", back_populates="purchase_order")
    grns = relationship("GoodsReceivedNote", back_populates="purchase_order")

class POItem(Base):
    __tablename__ = "po_items"

    id = Column(String(36), primary_key=True)
    po_id = Column(String(36), ForeignKey("purchase_orders.id"), nullable=False)
    item_name = Column(String(200), nullable=False)
    expected_qty = Column(Float, nullable=False)
    unit = Column(String(50), nullable=False)  # kg, bag, box, litre, packet, piece
    unit_price = Column(Float, nullable=False)
    total_price = Column(Float, nullable=False)

    purchase_order = relationship("PurchaseOrder", back_populates="items")

class SupplierInvoice(Base):
    __tablename__ = "supplier_invoices"

    id = Column(String(36), primary_key=True)
    invoice_number = Column(String(100), nullable=False, unique=True, index=True)
    po_id = Column(String(36), ForeignKey("purchase_orders.id"), nullable=True)
    supplier_id = Column(String(36), ForeignKey("suppliers.id"), nullable=False)
    invoice_date = Column(DateTime, default=datetime.utcnow)
    billed_amount = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime, default=datetime.utcnow)

    purchase_order = relationship("PurchaseOrder", back_populates="invoices")
    supplier = relationship("Supplier", back_populates="invoices")
    items = relationship("InvoiceItem", back_populates="invoice", cascade="all, delete-orphan")
    grns = relationship("GoodsReceivedNote", back_populates="invoice")

class InvoiceItem(Base):
    __tablename__ = "invoice_items"

    id = Column(String(36), primary_key=True)
    invoice_id = Column(String(36), ForeignKey("supplier_invoices.id"), nullable=False)
    item_name = Column(String(200), nullable=False)
    invoiced_qty = Column(Float, nullable=False)
    unit = Column(String(50), nullable=False)
    unit_price = Column(Float, nullable=False)
    total_price = Column(Float, nullable=False)

    invoice = relationship("SupplierInvoice", back_populates="items")

class GoodsReceivedNote(Base):
    __tablename__ = "goods_received_notes"

    id = Column(String(36), primary_key=True)
    grn_number = Column(String(100), nullable=False, unique=True, index=True)
    po_id = Column(String(36), ForeignKey("purchase_orders.id"), nullable=True)
    invoice_id = Column(String(36), ForeignKey("supplier_invoices.id"), nullable=True)
    supplier_id = Column(String(36), ForeignKey("suppliers.id"), nullable=False)
    received_date = Column(DateTime, default=datetime.utcnow)
    receiver_name = Column(String(100), nullable=True)
    status = Column(String(50), default="ACCEPTED")  # ACCEPTED, ACCEPTED_WITH_DISCREPANCY, REJECTED
    dispute_status = Column(String(20), default="NONE")  # OPEN, RESOLVED, NONE
    total_accepted_value = Column(Float, nullable=False, default=0.0)
    total_discrepancy_value = Column(Float, nullable=False, default=0.0)
    notes = Column(Text, nullable=True)
    evidence_sha256 = Column(String(64), nullable=True)
    supplier_ack_status = Column(String(20), default="PENDING")
    supplier_ack_at = Column(DateTime, nullable=True)
    evidence_data_url = Column(Text, nullable=True)
    claim_type = Column(String(30), default="SHORTAGE")
    batch_code = Column(String(80), nullable=True)
    expiry_date = Column(String(40), nullable=True)
    reminder_count = Column(Integer, default=0)
    last_reminded_at = Column(DateTime, nullable=True)
    credit_note_ref = Column(String(100), nullable=True)
    settled_at = Column(DateTime, nullable=True)

    supplier = relationship("Supplier", back_populates="grns")
    purchase_order = relationship("PurchaseOrder", back_populates="grns")
    invoice = relationship("SupplierInvoice", back_populates="grns")
    items = relationship("GRNItem", back_populates="grn", cascade="all, delete-orphan")
    evidence_photos = relationship("EvidencePhoto", back_populates="grn", cascade="all, delete-orphan")


class EvidencePhoto(Base):
    __tablename__ = "evidence_photos"

    id = Column(String(36), primary_key=True)
    grn_id = Column(String(36), ForeignKey("goods_received_notes.id"), nullable=False, index=True)
    file_path = Column(String(500), nullable=False)
    sha256_hash = Column(String(64), nullable=False)
    recorded_by = Column(String(100), nullable=False, default="Receiving Officer")
    captured_at = Column(String(50), nullable=False)
    image_data = Column(LargeBinary, nullable=True)
    mime_type = Column(String(50), nullable=True, default="image/jpeg")

    grn = relationship("GoodsReceivedNote", back_populates="evidence_photos")

class GRNItem(Base):
    __tablename__ = "grn_items"

    id = Column(String(36), primary_key=True)
    grn_id = Column(String(36), ForeignKey("goods_received_notes.id"), nullable=False)
    item_name = Column(String(200), nullable=False)
    po_qty = Column(Float, nullable=False)
    invoiced_qty = Column(Float, nullable=False)
    received_qty = Column(Float, nullable=False)
    damaged_qty = Column(Float, nullable=False, default=0.0)
    missing_qty = Column(Float, nullable=False, default=0.0)
    accepted_qty = Column(Float, nullable=False)  # max(0.0, received_qty - damaged_qty)
    unit = Column(String(50), nullable=False)
    unit_price = Column(Float, nullable=False)
    discrepancy_type = Column(String(50), default="NONE")  # NONE, SHORTAGE, DAMAGE, EXCESS, SHORTAGE_AND_DAMAGE
    discrepancy_cost = Column(Float, nullable=False, default=0.0)
    remarks = Column(Text, nullable=True)

    grn = relationship("GoodsReceivedNote", back_populates="items")

class VoiceAuditLog(Base):
    __tablename__ = "voice_audit_logs"

    id = Column(String(36), primary_key=True)
    session_id = Column(String(100), nullable=False, index=True)
    speaker = Column(String(20), nullable=False)  # USER, SYSTEM
    transcript = Column(Text, nullable=False)
    normalized_transcript = Column(Text, nullable=True)
    language = Column(String(30), nullable=True)  # ta-IN, en-IN, unknown, etc.
    asr_engine = Column(String(50), nullable=True)  # sarvam, web_speech, text_fallback
    asr_model = Column(String(50), nullable=True)  # saaras:v4, browser
    asr_confidence = Column(Float, nullable=True)  # Only if supplied by engine
    intent = Column(String(100), nullable=True)
    raw_entities = Column(Text, nullable=True)  # JSON-encoded extracted entities
    clarification_reason = Column(String(100), nullable=True)
    latency_ms = Column(Float, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class LearnedIntentExample(Base):
    """Persists learned intent corrections in DB so ephemeral disks never lose them."""
    __tablename__ = "learned_intent_examples"

    id = Column(String(36), primary_key=True)
    text = Column(Text, nullable=False)
    intent = Column(String(64), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)


def _ensure_schema_migrations(engine):
    """Idempotently adds new columns to existing SQLite and Postgres tables if upgrading in place."""
    if engine.dialect.name.startswith("postgres"):
        with engine.connect() as conn:
            conn.exec_driver_sql("ALTER TABLE evidence_photos ADD COLUMN IF NOT EXISTS image_data BYTEA")
            conn.exec_driver_sql("ALTER TABLE evidence_photos ADD COLUMN IF NOT EXISTS mime_type VARCHAR(50) DEFAULT 'image/jpeg'")
            conn.exec_driver_sql("ALTER TABLE goods_received_notes ADD COLUMN IF NOT EXISTS claim_type VARCHAR(30) DEFAULT 'SHORTAGE'")
            conn.exec_driver_sql("ALTER TABLE goods_received_notes ADD COLUMN IF NOT EXISTS batch_code VARCHAR(80)")
            conn.exec_driver_sql("ALTER TABLE goods_received_notes ADD COLUMN IF NOT EXISTS expiry_date VARCHAR(40)")
            conn.exec_driver_sql("ALTER TABLE goods_received_notes ADD COLUMN IF NOT EXISTS reminder_count INTEGER DEFAULT 0")
            conn.exec_driver_sql("ALTER TABLE goods_received_notes ADD COLUMN IF NOT EXISTS last_reminded_at TIMESTAMP")
            conn.exec_driver_sql("ALTER TABLE goods_received_notes ADD COLUMN IF NOT EXISTS credit_note_ref VARCHAR(100)")
            conn.exec_driver_sql("ALTER TABLE goods_received_notes ADD COLUMN IF NOT EXISTS settled_at TIMESTAMP")
            conn.commit()
        return
    if engine.dialect.name != "sqlite":
        return
    audit_cols = [
        ("normalized_transcript", "TEXT"),
        ("asr_engine", "VARCHAR(50)"),
        ("asr_model", "VARCHAR(50)"),
        ("asr_confidence", "FLOAT"),
        ("clarification_reason", "VARCHAR(100)"),
        ("latency_ms", "FLOAT"),
        ("error_message", "TEXT"),
    ]
    with engine.connect() as conn:
        existing_audit = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(voice_audit_logs)").fetchall()}
        for col_name, col_type in audit_cols:
            if col_name not in existing_audit:
                conn.exec_driver_sql(f"ALTER TABLE voice_audit_logs ADD COLUMN {col_name} {col_type}")

        existing_grn_info = conn.exec_driver_sql("PRAGMA table_info(goods_received_notes)").fetchall()
        existing_grn = {row[1] for row in existing_grn_info}
        if "dispute_status" not in existing_grn:
            conn.exec_driver_sql("ALTER TABLE goods_received_notes ADD COLUMN dispute_status VARCHAR(20) DEFAULT 'NONE'")

        po_col = next((row for row in existing_grn_info if row[1] == "po_id"), None)
        if po_col and po_col[3] == 1:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.exec_driver_sql("""
                CREATE TABLE goods_received_notes__migrated (
                    id VARCHAR(36) NOT NULL PRIMARY KEY,
                    grn_number VARCHAR(100) NOT NULL,
                    po_id VARCHAR(36) REFERENCES purchase_orders(id),
                    invoice_id VARCHAR(36) REFERENCES supplier_invoices(id),
                    supplier_id VARCHAR(36) NOT NULL REFERENCES suppliers(id),
                    received_date DATETIME,
                    receiver_name VARCHAR(100),
                    status VARCHAR(50),
                    dispute_status VARCHAR(20) DEFAULT 'NONE',
                    total_accepted_value FLOAT NOT NULL,
                    total_discrepancy_value FLOAT NOT NULL,
                    notes TEXT
                )
            """)
            conn.exec_driver_sql("""
                INSERT INTO goods_received_notes__migrated
                    (id, grn_number, po_id, invoice_id, supplier_id, received_date, receiver_name, status, dispute_status, total_accepted_value, total_discrepancy_value, notes)
                SELECT id, grn_number, po_id, invoice_id, supplier_id, received_date, receiver_name, status, COALESCE(dispute_status, 'NONE'), total_accepted_value, total_discrepancy_value, notes
                FROM goods_received_notes
            """)
            conn.exec_driver_sql("DROP TABLE goods_received_notes")
            conn.exec_driver_sql("ALTER TABLE goods_received_notes__migrated RENAME TO goods_received_notes")
            conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ix_goods_received_notes_grn_number ON goods_received_notes (grn_number)")
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")

        existing_grn = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(goods_received_notes)").fetchall()}
        grn_new_cols = [
            ("evidence_sha256", "VARCHAR(64)"),
            ("supplier_ack_status", "VARCHAR(20) DEFAULT 'PENDING'"),
            ("supplier_ack_at", "DATETIME"),
            ("evidence_data_url", "TEXT"),
            ("claim_type", "VARCHAR(30) DEFAULT 'SHORTAGE'"),
            ("batch_code", "VARCHAR(80)"),
            ("expiry_date", "VARCHAR(40)"),
            ("reminder_count", "INTEGER DEFAULT 0"),
            ("last_reminded_at", "DATETIME"),
            ("credit_note_ref", "VARCHAR(100)"),
            ("settled_at", "DATETIME"),
        ]
        for col_name, col_type in grn_new_cols:
            if col_name not in existing_grn:
                conn.exec_driver_sql(f"ALTER TABLE goods_received_notes ADD COLUMN {col_name} {col_type}")

        existing_ev = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(evidence_photos)").fetchall()}
        if "image_data" not in existing_ev:
            conn.exec_driver_sql("ALTER TABLE evidence_photos ADD COLUMN image_data BLOB")
        if "mime_type" not in existing_ev:
            conn.exec_driver_sql("ALTER TABLE evidence_photos ADD COLUMN mime_type VARCHAR(50) DEFAULT 'image/jpeg'")
        conn.commit()


def seed_demo_data_if_empty(SessionLocal, db_session=None) -> bool:
    """Seed realistic Sri Murugan Traders & Kumar Electricals history when suppliers table is empty."""
    import uuid
    from datetime import timedelta

    owns_session = db_session is None
    db = SessionLocal() if owns_session else db_session
    try:
        if db.query(Supplier).count() > 0:
            return False

        now = datetime.utcnow()
        s1 = Supplier(id=str(uuid.uuid4()), name="Sri Murugan Traders", contact_phone="9840112233", gstin="33AABCS1429B1ZB")
        s2 = Supplier(id=str(uuid.uuid4()), name="Kumar Electricals", contact_phone="9840123456", gstin="33AAACK8821D1Z4")
        db.add_all([s1, s2])
        db.flush()

        # PO & standalone Invoice for live demo + 6 historical GRNs (2 OPEN discrepancies totaling ₹18,400)
        po1 = PurchaseOrder(id=str(uuid.uuid4()), po_number="PO-2026-101", supplier_id=s1.id, total_expected_amount=100000.0, status="COMPLETED")
        po1.items = [POItem(id=str(uuid.uuid4()), po_id=po1.id, item_name="Ponni Rice 25kg", expected_qty=50.0, unit="bag", unit_price=2000.0, total_price=100000.0)]
        po2 = PurchaseOrder(id=str(uuid.uuid4()), po_number="PO-2026-102", supplier_id=s2.id, total_expected_amount=14400.0, status="PENDING")
        po2.items = [POItem(id=str(uuid.uuid4()), po_id=po2.id, item_name="LED Bulb 9W", expected_qty=120.0, unit="piece", unit_price=120.0, total_price=14400.0)]
        db.add_all([po1, po2])
        db.flush()

        inv_open = SupplierInvoice(id=str(uuid.uuid4()), invoice_number="INV-KE-408", po_id=None, supplier_id=s2.id, billed_amount=12000.0)
        inv_open.items = [InvoiceItem(id=str(uuid.uuid4()), invoice_id=inv_open.id, item_name="Modular Switch 6A", invoiced_qty=100.0, unit="piece", unit_price=120.0, total_price=12000.0)]
        db.add(inv_open)
        db.flush()

        demo_grns = [
            # 2 OPEN discrepancies totaling ₹18,400 (₹12,000 + ₹6,400)
            ("GRN-20261201-A101", s1.id, po1.id, "ACCEPTED_WITH_DISCREPANCY", "OPEN", 88000.0, 12000.0, "Ponni Rice 25kg", 50.0, 50.0, 46.0, 2.0, 4.0, 44.0, "bag", 2000.0, "SHORTAGE_AND_DAMAGE", "4 missing, 2 damaged", 5),
            ("GRN-20261202-B204", s2.id, None, "ACCEPTED_WITH_DISCREPANCY", "OPEN", 53600.0, 6400.0, "Copper Wire Coil", 0.0, 60.0, 56.0, 2.0, 4.0, 54.0, "box", 1066.67, "SHORTAGE_AND_DAMAGE", "4 missing, 2 damaged (60×1066.67)", 4),
            # 4 clean / resolved historical GRNs
            ("GRN-20261125-C301", s1.id, None, "ACCEPTED", "NONE", 45000.0, 0.0, "Toor Dal 25kg", 30.0, 30.0, 30.0, 0.0, 0.0, 30.0, "bag", 1500.0, "NONE", "Clean delivery", 10),
            ("GRN-20261127-C302", s1.id, None, "ACCEPTED", "NONE", 25000.0, 0.0, "Palm Oil", 50.0, 50.0, 50.0, 0.0, 0.0, 50.0, "packet", 500.0, "NONE", "Clean delivery", 8),
            ("GRN-20261128-D401", s2.id, None, "ACCEPTED_WITH_DISCREPANCY", "RESOLVED", 18000.0, 2000.0, "MCB 16A", 20.0, 20.0, 18.0, 0.0, 2.0, 18.0, "piece", 1000.0, "SHORTAGE", "Resolved via credit adjustment", 7),
            ("GRN-20261130-D402", s2.id, None, "ACCEPTED", "NONE", 30000.0, 0.0, "Ceiling Fan", 20.0, 20.0, 20.0, 0.0, 0.0, 20.0, "piece", 1500.0, "NONE", "Clean delivery", 6),
        ]
        for gnum, sid, pid, st, dst, acc_v, disc_v, iname, pq, iq, rq, dq, mq, aq, unit, up, dtype, rem, days_ago in demo_grns:
            g = GoodsReceivedNote(
                id=str(uuid.uuid4()),
                grn_number=gnum,
                po_id=pid,
                supplier_id=sid,
                received_date=now - timedelta(days=days_ago),
                receiver_name="Ramesh (Storekeeper)",
                status=st,
                dispute_status=dst,
                total_accepted_value=acc_v,
                total_discrepancy_value=disc_v,
            )
            g.items = [GRNItem(
                id=str(uuid.uuid4()),
                grn_id=g.id,
                item_name=iname,
                po_qty=pq,
                invoiced_qty=iq,
                received_qty=rq,
                damaged_qty=dq,
                missing_qty=mq,
                accepted_qty=aq,
                unit=unit,
                unit_price=up,
                discrepancy_type=dtype,
                discrepancy_cost=disc_v,
                remarks=rem,
            )]
            db.add(g)

        db.commit()
        return True
    except Exception:
        logging.getLogger("sdtc.database").exception("seed_demo_data_if_empty failed")
        db.rollback()
        return False
    finally:
        if owns_session:
            db.close()


_SessionLocal = None
_DB_READY = False
_DB_INIT_ERROR: Optional[str] = None
_db_logger = logging.getLogger("sdtc.database")


def is_db_ready() -> bool:
    return _DB_READY


def get_db_init_error() -> Optional[str]:
    return _DB_INIT_ERROR


def get_db():
    if _SessionLocal is None:
        raise RuntimeError("Database not initialized. Call init_db() first.")
    db = _SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _pick_postgres_driver() -> str:
    """Return an installed SQLAlchemy Postgres driver name ('psycopg2' or 'psycopg')."""
    import importlib.util
    if importlib.util.find_spec("psycopg2") is not None:
        return "psycopg2"
    if importlib.util.find_spec("psycopg") is not None:
        return "psycopg"
    return "psycopg2"


def _normalize_database_url(raw_url: Optional[str]) -> str:
    """Resolve DATABASE_URL, stripping quotes/whitespace and selecting an installed Postgres driver."""
    import importlib.util
    candidate = (raw_url if raw_url is not None else os.getenv("DATABASE_URL", "")) or ""
    db_url = candidate.strip().strip('"').strip("'").strip()
    if not db_url:
        db_url = os.getenv("DATABASE_URL", "").strip().strip('"').strip("'").strip()
    if not db_url:
        db_url = "sqlite:///truth_checker.db"
    if db_url.startswith("postgres://"):
        db_url = "postgresql://" + db_url[len("postgres://"):]
    if db_url.startswith("postgresql+psycopg://") and importlib.util.find_spec("psycopg") is None:
        if importlib.util.find_spec("psycopg2") is not None:
            db_url = "postgresql+psycopg2://" + db_url[len("postgresql+psycopg://"):]
    elif db_url.startswith("postgresql://"):
        db_url = f"postgresql+{_pick_postgres_driver()}://" + db_url[len("postgresql://"):]
    return db_url


def init_db(db_path: Optional[str] = None):
    global _SessionLocal, _DB_READY, _DB_INIT_ERROR
    db_url = _normalize_database_url(db_path)
    if db_url.startswith("sqlite:///") and ":memory:" not in db_url:
        fs_path = db_url[len("sqlite:///"):]
        parent_dir = os.path.dirname(fs_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
    is_sqlite = db_url.startswith("sqlite")
    connect_args = {"check_same_thread": False} if is_sqlite else {}
    engine_kwargs = {"connect_args": connect_args}
    if not is_sqlite:
        engine_kwargs["pool_pre_ping"] = True
        engine_kwargs["pool_recycle"] = 300

    try:
        engine = create_engine(db_url, **engine_kwargs)
    except Exception as exc:
        _DB_READY = False
        _DB_INIT_ERROR = str(exc)
        _db_logger.exception("Failed to create SQLAlchemy engine for %s", db_url.split("@")[-1])
        if is_sqlite:
            raise
        # Keep app bootable so /health can report db_ready=false cleanly
        engine = create_engine("sqlite:///truth_checker_fallback.db", connect_args={"check_same_thread": False})
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        if _SessionLocal is None:
            _SessionLocal = SessionLocal
        return engine, SessionLocal

    max_attempts = 1 if is_sqlite else 3
    for attempt in range(1, max_attempts + 1):
        try:
            Base.metadata.create_all(bind=engine)
            _ensure_schema_migrations(engine)
            _DB_READY = True
            _DB_INIT_ERROR = None
            break
        except Exception as exc:
            _DB_READY = False
            _DB_INIT_ERROR = str(exc)
            _db_logger.warning(
                "Database init attempt %d/%d failed (%s): %s",
                attempt,
                max_attempts,
                engine.dialect.name,
                exc,
            )
            if attempt < max_attempts:
                import time
                time.sleep(1.5)
            elif is_sqlite:
                raise

    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    if _SessionLocal is None:
        _SessionLocal = SessionLocal
    return engine, SessionLocal

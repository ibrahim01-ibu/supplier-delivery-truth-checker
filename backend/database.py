"""Database schema and connection management for Supplier Delivery Truth Checker.
Starts with an empty database. NEVER seed fictional business data.
"""
from datetime import datetime
import os
from typing import Optional
from sqlalchemy import (
    Column,
    String,
    Float,
    DateTime,
    ForeignKey,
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
    po_id = Column(String(36), ForeignKey("purchase_orders.id"), nullable=False)
    invoice_id = Column(String(36), ForeignKey("supplier_invoices.id"), nullable=True)
    supplier_id = Column(String(36), ForeignKey("suppliers.id"), nullable=False)
    received_date = Column(DateTime, default=datetime.utcnow)
    receiver_name = Column(String(100), nullable=True)
    status = Column(String(50), default="ACCEPTED")  # ACCEPTED, ACCEPTED_WITH_DISCREPANCY, REJECTED
    total_accepted_value = Column(Float, nullable=False, default=0.0)
    total_discrepancy_value = Column(Float, nullable=False, default=0.0)
    notes = Column(Text, nullable=True)

    supplier = relationship("Supplier", back_populates="grns")
    purchase_order = relationship("PurchaseOrder", back_populates="grns")
    invoice = relationship("SupplierInvoice", back_populates="grns")
    items = relationship("GRNItem", back_populates="grn", cascade="all, delete-orphan")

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


def _ensure_audit_log_columns(engine):
    """Idempotently adds new audit columns to existing SQLite tables if upgrading in place."""
    new_cols = [
        ("normalized_transcript", "TEXT"),
        ("asr_engine", "VARCHAR(50)"),
        ("asr_model", "VARCHAR(50)"),
        ("asr_confidence", "FLOAT"),
        ("clarification_reason", "VARCHAR(100)"),
        ("latency_ms", "FLOAT"),
        ("error_message", "TEXT"),
    ]
    with engine.connect() as conn:
        existing = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(voice_audit_logs)").fetchall()}
        for col_name, col_type in new_cols:
            if col_name not in existing:
                conn.exec_driver_sql(f"ALTER TABLE voice_audit_logs ADD COLUMN {col_name} {col_type}")
        conn.commit()


def init_db(db_path: str = "sqlite:///./truth_checker.db"):
    if db_path.startswith("sqlite:///") and ":memory:" not in db_path:
        fs_path = db_path[len("sqlite:///"):]
        parent_dir = os.path.dirname(fs_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
    engine = create_engine(db_path, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    _ensure_audit_log_columns(engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionLocal

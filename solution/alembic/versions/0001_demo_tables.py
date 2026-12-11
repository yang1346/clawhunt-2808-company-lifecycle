"""demo tables: proposal / podcast / payment plan / SLA snapshot + audit tables

Revision ID: 0001_demo_tables
Revises:
Create Date: 2026-12-12

Covers every table the kit's demo application needs:

* ``sop_improvement_proposal`` + ``sop_proposal_event``            (ticket 3148)
* ``podcast_episode`` + ``episode_transitions``                    (ticket 2563)
* ``crm_payment_plan`` + ``crm_payment_plan_invoice_event``        (ticket 2825)
  + ``crm_payment_plan_status_event`` (the second machine on the same row)
* ``sop_sla_snapshot``                                             (ticket 3057)

Cross-backend note
------------------
Everything below is written with portable types so it runs unchanged on SQLite (the test
suite) and PostgreSQL 16 (production):

* ``UUIDType`` -> native ``UUID`` on PostgreSQL, ``VARCHAR(36)`` on SQLite.
  (``sa.Uuid(native_uuid=False)`` would render ``CHAR(32)`` and truncate canonical
  36-char UUID strings on PostgreSQL - see ``app/types.py``.)
* ``sa.BigInteger`` cents on both; SQLite does not enforce the range, PostgreSQL does - the
  Python layer (``money.require_cents``) guards first, so behaviour is identical.
* ``app.types.JSONBDoc`` -> ``JSONB`` on PostgreSQL, ``JSON`` on SQLite.
* ``sa.DateTime(timezone=True)`` keeps the offset on PostgreSQL; SQLite stores a naive
  string, so ``app.models.as_utc`` re-attaches UTC on read.

The one deliberate difference: PostgreSQL gets ``CREATE INDEX ... USING gin`` free-form
indexes nowhere (none needed) and identical B-tree indexes to SQLite.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.types import JSONBDoc, UUIDType

revision: str = "0001_demo_tables"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _base_columns() -> list[sa.Column]:
    """Columns every business table must carry (统一技术约定)."""
    return [
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("org_id", sa.String(36), nullable=False),
        sa.Column("site_id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def _audit_columns(fk_name: str, parent: str, note_name: str) -> list[sa.Column]:
    """Columns every audit table must carry (每条流转一条事件)."""
    return [
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column(
            fk_name,
            UUIDType,
            sa.ForeignKey(f"{parent}.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("from_status", sa.String(32), nullable=False),
        sa.Column("to_status", sa.String(32), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column(note_name, sa.Text, nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("request_fingerprint", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    """Create every demo table plus its audit table and indexes."""
    # ---- 3148: SOP improvement proposal ------------------------------------------
    op.create_table(
        "sop_improvement_proposal",
        *_base_columns(),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("template_id", sa.String(36), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text, nullable=False, server_default=""),
        sa.Column("priority", sa.String(16), nullable=False, server_default="medium"),
        sa.Column("estimate_fen", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("owner_role", sa.String(32), nullable=False, server_default="sop_owner"),
        sa.Column("reviewer_id", sa.String(64), nullable=True),
        sa.Column("decision_note", sa.Text, nullable=True),
        sa.Column("target_version_no", sa.Integer, nullable=True),
        sa.Column("submitter_id", sa.String(64), nullable=False),
        sa.Column("payload", JSONBDoc, nullable=False),
    )
    op.create_index("ix_sop_improvement_proposal_org_id", "sop_improvement_proposal", ["org_id"])
    op.create_index("ix_sop_improvement_proposal_site_id", "sop_improvement_proposal", ["site_id"])
    op.create_index("ix_sop_improvement_proposal_status", "sop_improvement_proposal", ["status"])
    op.create_index("ix_sop_improvement_proposal_template_id", "sop_improvement_proposal", ["template_id"])
    op.create_index(
        "ix_sop_proposal_org_status", "sop_improvement_proposal", ["org_id", "status"]
    )
    op.create_index("ix_sop_proposal_org_site", "sop_improvement_proposal", ["org_id", "site_id"])

    op.create_table(
        "sop_proposal_event",
        *_audit_columns("proposal_id", "sop_improvement_proposal", "note"),
        sa.UniqueConstraint("proposal_id", "seq", name="uq_sop_proposal_event_proposal_seq"),
        sa.UniqueConstraint("proposal_id", "idempotency_key", name="uq_sop_proposal_event_idem"),
    )
    op.create_index("ix_sop_proposal_event_proposal", "sop_proposal_event", ["proposal_id"])

    # ---- 2563: podcast episode ----------------------------------------------------
    op.create_table(
        "podcast_episode",
        *_base_columns(),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("summary", sa.Text, nullable=False, server_default=""),
        sa.Column("audio_url", sa.String(500), nullable=True),
        sa.Column("guest_id", sa.String(64), nullable=True),
        sa.Column("guest_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("production_stage", sa.String(32), nullable=False, server_default="script"),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("publish_gate", JSONBDoc, nullable=True),
    )
    op.create_index("ix_podcast_episode_org_id", "podcast_episode", ["org_id"])
    op.create_index("ix_podcast_episode_site_id", "podcast_episode", ["site_id"])
    op.create_index("ix_podcast_episode_status", "podcast_episode", ["status"])
    op.create_index("ix_podcast_episode_org_status", "podcast_episode", ["org_id", "status"])

    op.create_table(
        "episode_transitions",
        *_audit_columns("episode_id", "podcast_episode", "comment"),
        sa.UniqueConstraint("episode_id", "seq", name="uq_episode_transitions_episode_seq"),
        sa.UniqueConstraint("episode_id", "idempotency_key", name="uq_episode_transitions_idem"),
    )
    op.create_index("ix_episode_transitions_episode", "episode_transitions", ["episode_id"])

    # ---- 2825: payment plan -------------------------------------------------------
    op.create_table(
        "crm_payment_plan",
        *_base_columns(),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("contract_id", sa.String(36), nullable=False),
        sa.Column("contract_amount_fen", sa.BigInteger, nullable=False),
        sa.Column("period_no", sa.Integer, nullable=False),
        sa.Column("amount_due_fen", sa.BigInteger, nullable=False),
        sa.Column("received_fen", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("due_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("written_off_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("write_off_reason", sa.Text, nullable=True),
        sa.Column("invoice_status", sa.String(32), nullable=False, server_default="not_invoiced"),
        sa.Column("invoice_no", sa.String(20), nullable=True),
        sa.Column("invoice_date", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("contract_id", "period_no", name="uq_payment_plan_contract_period"),
    )
    op.create_index("ix_crm_payment_plan_org_id", "crm_payment_plan", ["org_id"])
    op.create_index("ix_crm_payment_plan_site_id", "crm_payment_plan", ["site_id"])
    op.create_index("ix_crm_payment_plan_status", "crm_payment_plan", ["status"])
    op.create_index("ix_crm_payment_plan_invoice_status", "crm_payment_plan", ["invoice_status"])
    op.create_index("ix_crm_payment_plan_contract_id", "crm_payment_plan", ["contract_id"])
    op.create_index("ix_payment_plan_org_status", "crm_payment_plan", ["org_id", "status"])

    op.create_table(
        "crm_payment_plan_invoice_event",
        *_audit_columns("plan_id", "crm_payment_plan", "note"),
        sa.UniqueConstraint("plan_id", "seq", name="uq_payment_plan_invoice_event_seq"),
        sa.UniqueConstraint("plan_id", "idempotency_key", name="uq_payment_plan_invoice_event_idem"),
    )

    # 2825 runs two independent machines over one row; each gets its own trail so that
    # seq numbering and verify_chain stay meaningful per machine.
    op.create_table(
        "crm_payment_plan_status_event",
        *_audit_columns("plan_id", "crm_payment_plan", "note"),
        sa.UniqueConstraint("plan_id", "seq", name="uq_payment_plan_status_event_seq"),
        sa.UniqueConstraint("plan_id", "idempotency_key", name="uq_payment_plan_status_event_idem"),
    )

    # ---- 3057: SLA snapshot lifecycle --------------------------------------------
    op.create_table(
        "sop_sla_snapshot",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column("org_id", sa.String(36), nullable=False),
        sa.Column("site_id", sa.String(36), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="stale"),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refreshed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_stub", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sop_sla_snapshot_org_id", "sop_sla_snapshot", ["org_id"])


def downgrade() -> None:
    """Drop everything created by :func:`upgrade`, children first.

    SQLite limitation documented in the README: ``DROP INDEX`` is supported, so the
    downgrade is a plain reverse order and works on both backends.  Because
    ``render_as_batch`` is enabled for SQLite in ``alembic/env.py``, even table rebuilds
    that would be needed for altered columns work there.
    """
    op.drop_index("ix_sop_sla_snapshot_org_id", table_name="sop_sla_snapshot")
    op.drop_table("sop_sla_snapshot")

    op.drop_table("crm_payment_plan_status_event")
    op.drop_table("crm_payment_plan_invoice_event")

    op.drop_index("ix_payment_plan_org_status", table_name="crm_payment_plan")
    op.drop_index("ix_crm_payment_plan_contract_id", table_name="crm_payment_plan")
    op.drop_index("ix_crm_payment_plan_invoice_status", table_name="crm_payment_plan")
    op.drop_index("ix_crm_payment_plan_status", table_name="crm_payment_plan")
    op.drop_index("ix_crm_payment_plan_site_id", table_name="crm_payment_plan")
    op.drop_index("ix_crm_payment_plan_org_id", table_name="crm_payment_plan")
    op.drop_table("crm_payment_plan")

    op.drop_index("ix_episode_transitions_episode", table_name="episode_transitions")
    op.drop_table("episode_transitions")

    op.drop_index("ix_podcast_episode_org_status", table_name="podcast_episode")
    op.drop_index("ix_podcast_episode_status", table_name="podcast_episode")
    op.drop_index("ix_podcast_episode_site_id", table_name="podcast_episode")
    op.drop_index("ix_podcast_episode_org_id", table_name="podcast_episode")
    op.drop_table("podcast_episode")

    op.drop_index("ix_sop_proposal_event_proposal", table_name="sop_proposal_event")
    op.drop_table("sop_proposal_event")

    op.drop_index("ix_sop_proposal_org_site", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_proposal_org_status", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_improvement_proposal_template_id", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_improvement_proposal_status", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_improvement_proposal_site_id", table_name="sop_improvement_proposal")
    op.drop_index("ix_sop_improvement_proposal_org_id", table_name="sop_improvement_proposal")
    op.drop_table("sop_improvement_proposal")

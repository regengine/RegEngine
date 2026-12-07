"""v148 -- supplier_facilities.phone for 21 CFR 1.1310 (A-2190).

Revision ID: e5cd73f8d1bb
Revises: 17fc5f9d1e69  (v147 break_glass_authorization)
Create Date: 2026-10-31

Adds an optional business phone on supplier_facilities so a Facility location
description can carry name + phone + address (or a GLN stand-in). Nullable so
existing rows stay valid; UI and API accept phone on create.

Additive. Synthetic fixtures only until SEL-590 clears.

Note: #3717's fsma.traceability_events append-only trigger landed on main as
v141 (08c7cf36ddbe); this migration does not vendor it. It first chained
after v141 as v142, then moved after v147 when main's v142-v147 landed, so
the revision DAG keeps one head.
Earlier, shipping it as a side-effect of the phone
column caused Live DB suite CheckViolation failures on intentional tamper
UPDATEs (append-only policy), which phone ADD COLUMN never touches.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "e5cd73f8d1bb"  # pragma: allowlist secret
down_revision: Union[str, Sequence[str], None] = "17fc5f9d1e69"  # pragma: allowlist secret
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # IF NOT EXISTS: the Supabase mirror
    # (supabase/migrations/20261031120000_supplier_facility_phone.sql) adds the
    # same column, so a database that already ran it must still upgrade.
    op.execute("ALTER TABLE public.supplier_facilities ADD COLUMN IF NOT EXISTS phone text")


def downgrade() -> None:
    # Destructive: deletes every stored facility phone. Back up
    # supplier_facilities.phone first if those values must be kept.
    op.execute("ALTER TABLE public.supplier_facilities DROP COLUMN IF EXISTS phone")

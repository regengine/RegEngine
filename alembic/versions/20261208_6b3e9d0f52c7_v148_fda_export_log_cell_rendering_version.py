"""v148 — record which cell rendering wrote each FDA export.

``POST /api/v1/fda/export/verify`` regenerates a previous export from its
``fsma.fda_export_log`` row and compares SHA-256 digests. The rendering of
numeric cells changed: a negative quantity or temperature is now written as
``-18`` (it was ``'-18``), and a numeric-zero KDE as ``0`` (it was an empty
cell). The verifier reproduces the earlier rendering so that exports logged
before the change still verify.

Without a record of which rendering wrote a row, that earlier rendering has
to be tried for every export. An export written by the current rendering
would then verify after an event's blank KDE became ``0``, or its text
``-18`` became the number ``-18``, because the earlier rendering of the
changed data equals the original bytes.

``cell_rendering_version`` closes that: the export writers record the
rendering they used, and the verifier tries the earlier rendering only for
a row where the column is NULL.

Nullable with no default, deliberately, as in v114: NULL means "this row
predates capture". A ``DEFAULT 2`` backfill would assert that historical
exports used the current rendering, and every one of them containing a
negative number or a zero KDE would then read as tampered.

Revision ID: 6b3e9d0f52c7
Revises: 17fc5f9d1e69
Create Date: 2026-12-08

Downgrade: drops the column, with no acknowledgement guard. Reversing an
ADD COLUMN is the normal shape (the #2827 guard convention covers DELETE and
TRUNCATE of pre-existing rows), and the round-trip suites that downgrade from
head (v092, v141, v147) must be able to pass through this revision. The cost
is stated here instead: after a downgrade and a later upgrade, every export
logged in between reads as NULL again, so /export/verify accepts the earlier
rendering for those rows.
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "6b3e9d0f52c7"  # pragma: allowlist secret
down_revision = "17fc5f9d1e69"  # pragma: allowlist secret
branch_labels = None
depends_on = None


# ADD/DROP COLUMN takes ACCESS EXCLUSIVE on the table. Bound the wait so a
# blocked attempt fails instead of queueing every export read and write
# behind it (same value as v141 and v147).
_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '10s'"


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT_SQL)
    op.execute(
        """
        ALTER TABLE fsma.fda_export_log
            ADD COLUMN IF NOT EXISTS cell_rendering_version INTEGER
        """
    )
    op.execute(
        """
        COMMENT ON COLUMN fsma.fda_export_log.cell_rendering_version IS
        'Cell rendering that wrote the exported bytes. NULL = row predates '
        'capture; /export/verify may reproduce the earlier numeric-cell '
        'rendering for it. 2 = plain numbers kept as they are.'
        """
    )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT_SQL)
    op.execute(
        """
        ALTER TABLE fsma.fda_export_log
            DROP COLUMN IF EXISTS cell_rendering_version
        """
    )

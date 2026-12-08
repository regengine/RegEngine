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

Downgrade guard (#2827 convention, as in v114): dropping the column makes
every export logged since this revision indistinguishable from one that
predates it, which reopens the verification gap above for all of them. The
downgrade requires the same two-variable acknowledgement.
"""

import os

from alembic import op

# revision identifiers, used by Alembic.
revision = "6b3e9d0f52c7"  # pragma: allowlist secret
down_revision = "17fc5f9d1e69"  # pragma: allowlist secret
branch_labels = None
depends_on = None


def upgrade() -> None:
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


def _require_destructive_downgrade_ack() -> None:
    """Refuse to run the destructive downgrade without an explicit opt-in.

    Same shape and same two variables as the v114 downgrade guard:
    ``REGENGINE_ENV`` must name a non-production environment AND
    ``REGENGINE_ALLOW_BASELINE_DOWNGRADE`` must be ``1``.

    To override (dev only)::

        REGENGINE_ENV=development \\
        REGENGINE_ALLOW_BASELINE_DOWNGRADE=1 \\
        alembic downgrade 17fc5f9d1e69
    """
    env = os.environ.get("REGENGINE_ENV", "unset").lower()
    ack = os.environ.get("REGENGINE_ALLOW_BASELINE_DOWNGRADE", "0")
    if env in {"development", "dev", "test", "ci"} and ack == "1":
        return
    raise RuntimeError(
        "v148 downgrade blocked. Dropping "
        "fsma.fda_export_log.cell_rendering_version removes the record of "
        "which cell rendering wrote each export, so /export/verify would again "
        "accept the earlier rendering for exports that never used it.\n\n"
        "To proceed in a development environment, set BOTH:\n"
        "  REGENGINE_ENV=development\n"
        "  REGENGINE_ALLOW_BASELINE_DOWNGRADE=1\n\n"
        "For production rollback, restore from a database snapshot rather than "
        "running this downgrade.\n\n"
        f"Current: REGENGINE_ENV={env!r}, "
        f"REGENGINE_ALLOW_BASELINE_DOWNGRADE={ack!r}"
    )


def downgrade() -> None:
    _require_destructive_downgrade_ack()
    op.execute(
        """
        ALTER TABLE fsma.fda_export_log
            DROP COLUMN IF EXISTS cell_rendering_version
        """
    )

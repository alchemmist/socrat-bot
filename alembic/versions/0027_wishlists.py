"""Private chat evidence, opt-in boundary and idempotent wishlist deliveries."""

import sqlalchemy as sa

from alembic import op

revision = "0027_wishlists"
down_revision = "0026_api_grants"
branch_labels = depends_on = None


def upgrade():
    op.add_column("users", sa.Column("private_start_ms", sa.BigInteger()))
    op.add_column("users", sa.Column("wishlist_since_ms", sa.BigInteger()))
    op.create_table(
        "wishlist_receipts",
        sa.Column("event_id", sa.String(32), primary_key=True),
        sa.Column("created", sa.BigInteger(), nullable=False),
        sa.Column("confirmed", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_wishlist_receipts_created", "wishlist_receipts", ["created"])


def downgrade():
    op.drop_table("wishlist_receipts")
    op.drop_column("users", "wishlist_since_ms")
    op.drop_column("users", "private_start_ms")

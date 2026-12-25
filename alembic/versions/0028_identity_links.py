"""Verified Wishlist accounts and single-use challenges."""

import sqlalchemy as sa
from alembic import op

revision = "0028_identity_links"
down_revision = "0027_wishlists"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "identity_links",
        sa.Column("subject", sa.String(64), primary_key=True),
        sa.Column(
            "telegram_id",
            sa.BigInteger(),
            sa.ForeignKey("users.telegram_id"),
            unique=True,
        ),
        sa.Column("remove_token", sa.String(32), unique=True),
        sa.Column("linked_ms", sa.BigInteger()),
        sa.Column("version", sa.String(32), unique=True, nullable=False),
        sa.Column("digest", sa.String(64), unique=True),
        sa.Column("expires", sa.BigInteger()),
        sa.Column("candidate", sa.BigInteger()),
        sa.Column("label", sa.String(256)),
    )


def downgrade():
    op.drop_table("identity_links")

"""Keep archived agents available to historical runs."""

import sqlalchemy as sa
from alembic import op

revision = "b147d451a524"
down_revision = "023faa0f1acb"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "agents", sa.Column("archived", sa.Boolean(), server_default=sa.false(), nullable=False)
    )


def downgrade():
    op.drop_column("agents", "archived")

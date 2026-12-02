"""Add external_datasources table + datatypes.external_datasource_id for dynamic allowed-value sources."""

from alembic import op
import sqlalchemy as sa

revision = "20261202_0022"
down_revision = "20261106_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "external_datasources" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "external_datasources",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(255), nullable=False, unique=True),
            sa.Column("source_type", sa.String(16), nullable=False),
            sa.Column("config_json", sa.Text(), nullable=False),
            sa.Column("cache_ttl_seconds", sa.Integer(), nullable=False, server_default=sa.text("300")),
            sa.Column("cached_values_json", sa.Text(), nullable=True),
            sa.Column("cached_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    columns = {column["name"] for column in sa.inspect(bind).get_columns("datatypes")}
    if "external_datasource_id" not in columns:
        op.add_column("datatypes", sa.Column("external_datasource_id", sa.Integer(), nullable=True))
        with op.batch_alter_table("datatypes") as batch_op:
            batch_op.create_foreign_key(
                "fk_datatypes_external_datasource_id",
                "external_datasources",
                ["external_datasource_id"],
                ["id"],
                ondelete="SET NULL",
            )


def downgrade() -> None:
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("datatypes")}
    if "external_datasource_id" in columns:
        with op.batch_alter_table("datatypes") as batch_op:
            batch_op.drop_constraint("fk_datatypes_external_datasource_id", type_="foreignkey")
            batch_op.drop_column("external_datasource_id")

    if "external_datasources" in sa.inspect(bind).get_table_names():
        op.drop_table("external_datasources")

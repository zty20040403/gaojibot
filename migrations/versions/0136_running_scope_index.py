"""Index running jobs for per-scope claim limits."""
from alembic import op

revision = '0136_running_scope_index'
down_revision = '0135_retire_grant_anchors'
branch_labels = depends_on = None


def upgrade():
    schema = op.get_context().version_table_schema
    op.execute(f"""CREATE INDEX IF NOT EXISTS idx_durable_jobs_running_scope
        ON "{schema}".durable_jobs (scope_key, kind) WHERE status = 'running'""")


def downgrade():
    op.drop_index('idx_durable_jobs_running_scope', schema=op.get_context().version_table_schema)

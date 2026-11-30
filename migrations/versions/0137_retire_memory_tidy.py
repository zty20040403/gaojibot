"""Retire the second-model memory tidy bookkeeping."""
from alembic import op
import sqlalchemy as sa

revision = '0137_retire_memory_tidy'
down_revision = '0136_running_scope_index'
branch_labels = depends_on = None


def upgrade():
    schema = op.get_context().version_table_schema
    op.drop_column('conversation_memory', 'previous_content', schema=schema)
    op.drop_column('conversation_memory', 'tidied_at', schema=schema)


def downgrade():
    schema = op.get_context().version_table_schema
    op.add_column('conversation_memory', sa.Column('previous_content', sa.Text(), nullable=True), schema=schema)
    op.add_column('conversation_memory', sa.Column('tidied_at', sa.BigInteger(), nullable=True), schema=schema)

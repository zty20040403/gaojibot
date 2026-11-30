"""Freeze chat-tail batch and snapshot boundaries on their turn."""
from alembic import op

revision = '0138_turn_tail_cuts'
down_revision = '0137_retire_memory_tidy'
branch_labels = depends_on = None


def upgrade():
    op.execute('ALTER TABLE agent_turns ADD COLUMN tail_cut_ids BIGINT[]')


def downgrade():
    op.execute('ALTER TABLE agent_turns DROP COLUMN tail_cut_ids')

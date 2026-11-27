"""Add audit_log table

Append-only audit trail of data changes, written by the ORM hook in the
same transaction as the change.

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8
Create Date: 2026-11-27 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql


# revision identifiers, used by Alembic.
revision = 'b4c5d6e7f8a9'
down_revision = 'a3b4c5d6e7f8'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'audit_log',
        sa.Column('id', sa.BigInteger().with_variant(sa.Integer(), 'sqlite'),
                  primary_key=True, autoincrement=True),
        sa.Column('created_at',
                  sa.DateTime().with_variant(mysql.DATETIME(fsp=6), 'mysql'),
                  nullable=False),
        sa.Column('request_id', sa.String(32), nullable=True),
        sa.Column('actor', sa.String(128), nullable=True),
        sa.Column('actor_type', sa.String(16), nullable=True),
        sa.Column('entity', sa.String(64), nullable=False),
        sa.Column('entity_id', sa.String(128), nullable=True),
        sa.Column('action', sa.String(16), nullable=False),
        sa.Column('snapshot', sa.JSON(), nullable=True),
        sa.Column('changes', sa.JSON(), nullable=True),
        sa.Column('related', sa.JSON(), nullable=True),
    )
    op.create_index('ix_audit_log_created_at', 'audit_log', ['created_at'])
    op.create_index('ix_audit_log_request_id', 'audit_log', ['request_id'])
    op.create_index('ix_audit_log_entity', 'audit_log', ['entity', 'entity_id'])


def downgrade():
    op.drop_index('ix_audit_log_entity', table_name='audit_log')
    op.drop_index('ix_audit_log_request_id', table_name='audit_log')
    op.drop_index('ix_audit_log_created_at', table_name='audit_log')
    op.drop_table('audit_log')

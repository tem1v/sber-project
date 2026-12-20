"""Чат сотрудника с гражданином: request_messages и тип уведомления message.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-20 17:04:51.767436
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0003'
down_revision: str | None = '0002'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIND_OLD = "kind IN ('clarification', 'registered', 'resolved', 'rejected')"
KIND_NEW = "kind IN ('clarification', 'message', 'registered', 'resolved', 'rejected')"


def upgrade() -> None:
    op.create_table('request_messages',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('direction', sa.String(length=16), nullable=False),
    sa.Column('author', sa.String(length=64), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('notification_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.CheckConstraint("direction IN ('to_citizen', 'from_citizen')", name=op.f('ck_request_messages_direction_valid')),
    sa.CheckConstraint('length(text) > 0', name=op.f('ck_request_messages_text_not_empty')),
    sa.ForeignKeyConstraint(['notification_id'], ['notifications.id'], name=op.f('fk_request_messages_notification_id_notifications'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['request_id'], ['requests.id'], name=op.f('fk_request_messages_request_id_requests'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_request_messages'))
    )
    with op.batch_alter_table('request_messages', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_request_messages_request_id'), ['request_id'], unique=False)
    with op.batch_alter_table('notifications', schema=None) as batch_op:
        batch_op.drop_constraint(op.f('ck_notifications_kind_valid'), type_='check')
        batch_op.create_check_constraint(op.f('ck_notifications_kind_valid'), sa.text(KIND_NEW))


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'message'")
    with op.batch_alter_table('notifications', schema=None) as batch_op:
        batch_op.drop_constraint(op.f('ck_notifications_kind_valid'), type_='check')
        batch_op.create_check_constraint(op.f('ck_notifications_kind_valid'), sa.text(KIND_OLD))
    with op.batch_alter_table('request_messages', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_request_messages_request_id'))

    op.drop_table('request_messages')

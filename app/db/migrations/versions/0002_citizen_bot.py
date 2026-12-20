"""Канал Telegram, статус resolved, ответы граждан и outbox уведомлений.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-20 14:54:16.617179
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = '0002'
down_revision: str | None = '0001'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUSES_OLD = (
    "'new', 'analyzing', 'needs_review', 'needs_clarification', 'urgent_escalation', "
    "'duplicate_candidate', 'ready_for_confirmation', 'registered', 'rejected', 'failed'"
)
STATUS_OLD = f"status IN ({_STATUSES_OLD})"
STATUS_NEW = (
    "status IN ('new', 'analyzing', 'needs_review', 'needs_clarification', 'urgent_escalation', "
    "'duplicate_candidate', 'ready_for_confirmation', 'registered', 'resolved', 'rejected', 'failed')"
)
CHANNEL_OLD = "source_channel IN ('web', 'email', 'phone', 'social', 'visit', 'other')"
CHANNEL_NEW = "source_channel IN ('web', 'email', 'phone', 'social', 'visit', 'telegram', 'other')"


def upgrade() -> None:
    op.create_table('citizen_replies',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.CheckConstraint('length(text) > 0', name=op.f('ck_citizen_replies_text_not_empty')),
    sa.ForeignKeyConstraint(['request_id'], ['requests.id'], name=op.f('fk_citizen_replies_request_id_requests'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_citizen_replies'))
    )
    with op.batch_alter_table('citizen_replies', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_citizen_replies_request_id'), ['request_id'], unique=False)

    op.create_table('notifications',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('request_id', sa.Integer(), nullable=False),
    sa.Column('channel', sa.String(length=32), nullable=False),
    sa.Column('recipient', sa.String(length=64), nullable=False),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('payload_json', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("channel IN ('web', 'email', 'phone', 'social', 'visit', 'telegram', 'other')", name=op.f('ck_notifications_channel_valid')),
    sa.CheckConstraint("kind IN ('clarification', 'registered', 'resolved', 'rejected')", name=op.f('ck_notifications_kind_valid')),
    sa.CheckConstraint("status IN ('pending', 'sent', 'failed')", name=op.f('ck_notifications_status_valid')),
    sa.ForeignKeyConstraint(['request_id'], ['requests.id'], name=op.f('fk_notifications_request_id_requests'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_notifications'))
    )
    with op.batch_alter_table('notifications', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_notifications_request_id'), ['request_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_notifications_status_channel'), ['status', 'channel'], unique=False)

    with op.batch_alter_table('requests', schema=None) as batch_op:
        batch_op.add_column(sa.Column('citizen_chat_id', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('resolved_by', sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column('resolution_comment', sa.Text(), nullable=True))
        batch_op.create_index(batch_op.f('ix_requests_citizen_chat_id'), ['citizen_chat_id'], unique=False)
        # Новые значения перечислений: статус resolved и канал telegram.
        batch_op.drop_constraint(op.f('ck_requests_status_valid'), type_='check')
        batch_op.create_check_constraint(op.f('ck_requests_status_valid'), sa.text(STATUS_NEW))
        batch_op.drop_constraint(op.f('ck_requests_channel_valid'), type_='check')
        batch_op.create_check_constraint(op.f('ck_requests_channel_valid'), sa.text(CHANNEL_NEW))


def downgrade() -> None:
    # Значений, которых не было в 0001, после отката быть не должно.
    op.execute("UPDATE requests SET status = 'registered' WHERE status = 'resolved'")
    op.execute("UPDATE requests SET source_channel = 'social' WHERE source_channel = 'telegram'")
    with op.batch_alter_table('requests', schema=None) as batch_op:
        batch_op.drop_constraint(op.f('ck_requests_status_valid'), type_='check')
        batch_op.create_check_constraint(op.f('ck_requests_status_valid'), sa.text(STATUS_OLD))
        batch_op.drop_constraint(op.f('ck_requests_channel_valid'), type_='check')
        batch_op.create_check_constraint(op.f('ck_requests_channel_valid'), sa.text(CHANNEL_OLD))
        batch_op.drop_index(batch_op.f('ix_requests_citizen_chat_id'))
        batch_op.drop_column('resolution_comment')
        batch_op.drop_column('resolved_by')
        batch_op.drop_column('resolved_at')
        batch_op.drop_column('citizen_chat_id')

    with op.batch_alter_table('notifications', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_notifications_status_channel'))
        batch_op.drop_index(batch_op.f('ix_notifications_request_id'))

    op.drop_table('notifications')
    with op.batch_alter_table('citizen_replies', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_citizen_replies_request_id'))

    op.drop_table('citizen_replies')

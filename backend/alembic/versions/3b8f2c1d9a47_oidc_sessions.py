"""oidc binding and server-side sessions

Revision ID: 3b8f2c1d9a47
Revises: cf05edca26d8
Create Date: 2026-12-07 13:00:00.000000

"""
import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = '3b8f2c1d9a47'
down_revision = 'cf05edca26d8'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('users', sa.Column('oidc_issuer', sa.String(255), nullable=True))
    op.add_column('users', sa.Column('oidc_sub', sa.String(255), nullable=True))
    op.create_unique_constraint('users_oidc_identity_key', 'users', ['oidc_issuer', 'oidc_sub'])
    op.add_column('users', sa.Column('oidc_community_uid', sa.String(255), nullable=True))
    op.create_unique_constraint('users_oidc_community_uid_key', 'users', ['oidc_community_uid'])
    op.create_table(
        'auth_sessions',
        sa.Column('id', sa.String(64), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'),
                  nullable=False, index=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id_token', sa.Text(), nullable=True),
    )


def downgrade():
    op.drop_table('auth_sessions')
    op.drop_constraint('users_oidc_community_uid_key', 'users', type_='unique')
    op.drop_column('users', 'oidc_community_uid')
    op.drop_constraint('users_oidc_identity_key', 'users', type_='unique')
    op.drop_column('users', 'oidc_sub')
    op.drop_column('users', 'oidc_issuer')

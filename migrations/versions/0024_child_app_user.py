"""A database user of its own for the child's app, with only the rights that app needs.

Roles belong to the whole server, not to one database, so the role may already be there, and downgrade
only takes its rights away. Making it needs a superuser or CREATEROLE, as the user of docker-compose.yml is.
A dump loaded on another server brings no roles along: go down to 0023 and up again there.

The role's password is no secret: docker/pg_hba.conf lets nobody else in from the
child app's network.

When the child's app needs another table or column, grant it in a new migration.

Revision ID: 0024
Revises: 0023
Create Date: 2027-01-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: Union[str, None] = "0023"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLE = "kls_child_app"
READ = ("kls_package", "kls_lesson", "kls_course", "kls_chapter", "kls_studio", "kls_child", "kls_pairing_code",
        "kls_device", "kls_shown", "kls_event")
ADD = ("kls_device", "kls_shown", "kls_event")
CHANGE = {"kls_child": "theme, next_code", "kls_pairing_code": "used_at"}   # also what lets it lock such a row


def _role_is_there() -> bool:
    return bool(op.get_bind().scalar(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": ROLE}))


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    if not _role_is_there():
        op.execute(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{ROLE}'")
    op.execute(f"GRANT SELECT ON {', '.join(READ)} TO {ROLE}")
    op.execute(f"GRANT INSERT ON {', '.join(ADD)} TO {ROLE}")
    op.execute(f"GRANT USAGE ON SEQUENCE {', '.join(f'{table}_id_seq' for table in ADD)} TO {ROLE}")
    for table, columns in CHANGE.items():
        op.execute(f"GRANT UPDATE ({columns}) ON {table} TO {ROLE}")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql" or not _role_is_there():
        return
    for table, columns in CHANGE.items():
        op.execute(f"REVOKE UPDATE ({columns}) ON {table} FROM {ROLE}")
    op.execute(f"REVOKE ALL ON SEQUENCE {', '.join(f'{table}_id_seq' for table in ADD)} FROM {ROLE}")
    op.execute(f"REVOKE ALL ON {', '.join(READ)} FROM {ROLE}")

"""Workout templates: versioned, rotating templates replace programs.

Every program day becomes a template with version 1 (days of the active
program stay in the rotation, days of other programs are archived), and
workouts point to the template version they were done from.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-14 12:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SLOT_COLUMNS = (
    "exercise_id, position, sets, reps_min, reps_max, rir_min, rir_max, "
    "increment_kg, start_weight_kg, notes"
)


def _slot_columns() -> list[sa.Column]:
    return [
        sa.Column("exercise_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("sets", sa.SmallInteger(), nullable=False),
        sa.Column("reps_min", sa.SmallInteger(), nullable=False),
        sa.Column("reps_max", sa.SmallInteger(), nullable=False),
        sa.Column("rir_min", sa.Float(), nullable=False),
        sa.Column("rir_max", sa.Float(), nullable=False),
        sa.Column("increment_kg", sa.Float(), nullable=True),
        sa.Column("start_weight_kg", sa.Float(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "workout_templates",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_table(
        "template_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("template_id", sa.BigInteger(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["template_id"], ["workout_templates.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("template_id", "number"),
    )
    op.create_index(
        "ix_template_versions_template_id", "template_versions", ["template_id"]
    )
    op.create_table(
        "template_exercises",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        *_slot_columns(),
        sa.ForeignKeyConstraint(
            ["version_id"], ["template_versions.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["exercise_id"], ["exercises.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_template_exercises_version_id", "template_exercises", ["version_id"]
    )
    op.create_index(
        "ix_template_exercises_exercise_id", "template_exercises", ["exercise_id"]
    )
    op.add_column(
        "workout_sessions",
        sa.Column("template_version_id", sa.BigInteger(), nullable=True),
    )
    op.create_foreign_key(
        "workout_sessions_template_version_id_fkey",
        "workout_sessions",
        "template_versions",
        ["template_version_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_workout_sessions_template_version_id",
        "workout_sessions",
        ["template_version_id"],
    )

    _programs_to_templates()

    # Dropping the column drops its foreign key to program_days too.
    op.drop_column("workout_sessions", "program_day_id")
    op.drop_table("program_exercises")
    op.drop_table("program_days")
    op.drop_table("programs")


def _programs_to_templates() -> None:
    bind = op.get_bind()
    programs = bind.execute(
        sa.text("SELECT id, name, active FROM programs ORDER BY active DESC, id")
    ).all()
    used: set[str] = set()
    position = 0
    for program in programs:
        days = bind.execute(
            sa.text(
                "SELECT id, name FROM program_days WHERE program_id = :p "
                "ORDER BY position, id"
            ),
            {"p": program.id},
        ).all()
        for day in days:
            base = (day.name if program.active else f"{program.name} – {day.name}")[
                :100
            ]
            name, n = base, 2
            while name.lower() in used:
                name = f"{base[:94]} ({n})"
                n += 1
            used.add(name.lower())
            template_id = bind.execute(
                sa.text(
                    "INSERT INTO workout_templates (name, position, archived) "
                    "VALUES (:name, :position, :archived) RETURNING id"
                ),
                {"name": name, "position": position, "archived": not program.active},
            ).scalar_one()
            position += 1
            version_id = bind.execute(
                sa.text(
                    "INSERT INTO template_versions (template_id, number, note) "
                    "VALUES (:t, 1, :note) RETURNING id"
                ),
                {"t": template_id, "note": f"From program {program.name}"},
            ).scalar_one()
            bind.execute(
                sa.text(
                    f"INSERT INTO template_exercises (version_id, {SLOT_COLUMNS}) "
                    f"SELECT :v, {SLOT_COLUMNS} FROM program_exercises "
                    "WHERE day_id = :d"
                ),
                {"v": version_id, "d": day.id},
            )
            bind.execute(
                sa.text(
                    "UPDATE workout_sessions SET template_version_id = :v "
                    "WHERE program_day_id = :d"
                ),
                {"v": version_id, "d": day.id},
            )


def downgrade() -> None:
    """Back to one active program "Templates" whose days are the latest
    versions of the templates in the rotation. Older versions are lost."""
    op.create_table(
        "programs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_table(
        "program_days",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("program_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("weekday", sa.SmallInteger(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["program_id"], ["programs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_program_days_program_id", "program_days", ["program_id"])
    op.create_table(
        "program_exercises",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("day_id", sa.BigInteger(), nullable=False),
        *_slot_columns(),
        sa.ForeignKeyConstraint(["day_id"], ["program_days.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["exercise_id"], ["exercises.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_program_exercises_day_id", "program_exercises", ["day_id"])
    op.create_index(
        "ix_program_exercises_exercise_id", "program_exercises", ["exercise_id"]
    )
    op.add_column(
        "workout_sessions",
        sa.Column("program_day_id", sa.BigInteger(), nullable=True),
    )
    op.create_foreign_key(
        "workout_sessions_program_day_id_fkey",
        "workout_sessions",
        "program_days",
        ["program_day_id"],
        ["id"],
        ondelete="SET NULL",
    )

    bind = op.get_bind()
    templates = bind.execute(
        sa.text(
            "SELECT id, name FROM workout_templates WHERE NOT archived "
            "ORDER BY position, id"
        )
    ).all()
    if templates:
        program_id = bind.execute(
            sa.text(
                "INSERT INTO programs (name, active) VALUES ('Templates', true) "
                "RETURNING id"
            )
        ).scalar_one()
        for position, template in enumerate(templates):
            day_id = bind.execute(
                sa.text(
                    "INSERT INTO program_days (program_id, name, position) "
                    "VALUES (:p, :name, :position) RETURNING id"
                ),
                {"p": program_id, "name": template.name, "position": position},
            ).scalar_one()
            version_id = bind.execute(
                sa.text(
                    "SELECT id FROM template_versions WHERE template_id = :t "
                    "ORDER BY number DESC LIMIT 1"
                ),
                {"t": template.id},
            ).scalar_one_or_none()
            if version_id is not None:
                bind.execute(
                    sa.text(
                        f"INSERT INTO program_exercises (day_id, {SLOT_COLUMNS}) "
                        f"SELECT :d, {SLOT_COLUMNS} FROM template_exercises "
                        "WHERE version_id = :v"
                    ),
                    {"d": day_id, "v": version_id},
                )
            bind.execute(
                sa.text(
                    "UPDATE workout_sessions SET program_day_id = :d "
                    "WHERE template_version_id IN "
                    "(SELECT id FROM template_versions WHERE template_id = :t)"
                ),
                {"d": day_id, "t": template.id},
            )

    op.drop_index(
        "ix_workout_sessions_template_version_id", table_name="workout_sessions"
    )
    op.drop_column("workout_sessions", "template_version_id")
    op.drop_table("template_exercises")
    op.drop_table("template_versions")
    op.drop_table("workout_templates")

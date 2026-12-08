"""Create the verification evidence table on Alembic-managed databases."""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS verification_log (
            id SERIAL PRIMARY KEY,
            finding_fingerprint VARCHAR(64),
            canonical_rule_id VARCHAR(100),
            category VARCHAR(100),
            verdict VARCHAR(30) CHECK (verdict IN ('verified-exploitable', 'verified-unexploitable', 'unverified', 'error')),
            payload TEXT,
            response_snippet TEXT,
            duration_seconds FLOAT,
            target_repo VARCHAR(255),
            error_message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_verification_log_rule ON verification_log(canonical_rule_id);
        CREATE INDEX IF NOT EXISTS idx_verification_log_verdict ON verification_log(verdict);
        CREATE INDEX IF NOT EXISTS idx_verification_log_created ON verification_log(created_at);
    """)


def downgrade() -> None:
    # The legacy schema also owns this table. Retain existing verification evidence.
    pass

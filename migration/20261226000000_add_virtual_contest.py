async def dochange(db, rs):
    await db.execute("""
        ALTER TABLE contest ADD COLUMN allow_virtual BOOLEAN NOT NULL DEFAULT FALSE;

        ALTER TABLE contest_sessions
            DROP CONSTRAINT contest_sessions_membership_fkey,
            DROP CONSTRAINT contest_sessions_unique,
            ADD COLUMN official_acct_id INTEGER GENERATED ALWAYS AS
                (CASE WHEN session_type = 0 THEN acct_id END) STORED,
            ADD CONSTRAINT contest_sessions_membership_fkey
                FOREIGN KEY (contest_id, official_acct_id)
                REFERENCES contest_users(contest_id, acct_id) ON DELETE CASCADE,
            ADD UNIQUE (session_id, contest_id, acct_id);

        CREATE UNIQUE INDEX contest_sessions_official_unique
            ON contest_sessions (contest_id, acct_id, session_type) WHERE session_type = 0;
        CREATE INDEX contest_sessions_virtual_history
            ON contest_sessions (contest_id, acct_id, session_id DESC) WHERE session_type = 1;

        ALTER TABLE challenge ADD COLUMN contest_session_id BIGINT,
            ADD FOREIGN KEY (contest_session_id, contest_id, acct_id)
                REFERENCES contest_sessions (session_id, contest_id, acct_id);
        CREATE INDEX challenge_contest_session_idx
            ON challenge (contest_session_id) WHERE contest_session_id IS NOT NULL;
    """)
    await rs.delete("contest")

async def dochange(db, rs):
    # A Virtual verdict is not rejudged against later versions of a problem.
    # Keep existing result constraints and give Virtual results their own storage.
    await db.execute("""
        CREATE TABLE virtual_subtask_result (LIKE subtask_result INCLUDING ALL);
        ALTER TABLE virtual_subtask_result
            ADD FOREIGN KEY (chal_id) REFERENCES challenge(chal_id) ON DELETE CASCADE;
        CREATE TABLE virtual_testdata_result (LIKE testdata_result INCLUDING ALL);
        ALTER TABLE virtual_testdata_result
            ADD FOREIGN KEY (chal_id) REFERENCES challenge(chal_id) ON DELETE CASCADE;

        INSERT INTO virtual_subtask_result
        SELECT r.* FROM subtask_result r JOIN challenge ch USING (chal_id)
        WHERE ch.contest_session_id IS NOT NULL;
        INSERT INTO virtual_testdata_result
        SELECT r.* FROM testdata_result r JOIN challenge ch USING (chal_id)
        WHERE ch.contest_session_id IS NOT NULL;
    """)

async def dochange(db, rs):
    # NULL distinguishes older results whose original test definitions are unavailable.
    await db.execute("""
        ALTER TABLE virtual_testdata_result
          ADD COLUMN system_test boolean,
          ADD COLUMN subtask_ids integer[];
    """)

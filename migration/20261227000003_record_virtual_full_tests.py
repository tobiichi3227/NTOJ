async def dochange(db, rs):
    # Old rounds did not record their judging mode; do not assume they ran full tests.
    await db.execute("ALTER TABLE challenge ADD COLUMN virtual_full_test boolean NOT NULL DEFAULT false")

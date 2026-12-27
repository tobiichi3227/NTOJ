async def dochange(db, rs):
    await db.execute("ALTER TABLE contest ADD COLUMN revision bigint NOT NULL DEFAULT 0")
    await rs.delete("contest")

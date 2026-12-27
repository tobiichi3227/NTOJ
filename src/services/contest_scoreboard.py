import datetime
import json
from dataclasses import dataclass

from services.chal import ChalConst
from services.contest_access import ContestAccess
from services.contest_session import ContestScoreboardContext, ContestSessionType
from services.contests import ContestTimeMode, UserStatus


def scoreboard_window(
    access: ContestAccess, display_time: datetime.datetime | None = None
) -> tuple[datetime.datetime, ContestScoreboardContext, bool]:
    """Resolve the score cutoff, session context and cache eligibility."""
    contest = access.contest
    session = access.session
    now = access.resolved_at
    if display_time is not None and display_time.tzinfo is None:
        display_time = display_time.replace(tzinfo=datetime.UTC)
    end_time = display_time if display_time is not None else contest.contest_end
    cacheable = display_time is None

    if (
        contest.contest_time_mode is ContestTimeMode.FIXED
        and contest.freeze_scoreboard_period
        and session.is_running(now)
        and not access.is_admin
    ):
        freeze_time = session.start_time + datetime.timedelta(
            minutes=contest.freeze_scoreboard_period
        )
        end_time = min(display_time if display_time is not None else now, freeze_time)
        cacheable = False

    visible_elapsed = None
    if (
        contest.contest_time_mode is ContestTimeMode.FLEXIBLE
        and access.is_participant
        and not access.is_admin
        and not contest.configured_session().is_ended(now)
    ):
        end_time = min(end_time, now)
        visible_elapsed = max(
            min(end_time, session.end_time) - session.start_time,
            datetime.timedelta(),
        )
        cacheable = False

    return end_time, ContestScoreboardContext.official(visible_elapsed), cacheable


@dataclass(frozen=True, slots=True)
class ContestScoreboardUpdate:
    contest_id: int
    chal_id: int | None = None
    elapsed: datetime.timedelta | None = None
    virtual_session_id: int | None = None
    acct_id: int | None = None
    visibility_changed: bool = False

    @classmethod
    def virtual(
        cls, contest_id: int, session_id: int, *, elapsed: datetime.timedelta | None = None,
        acct_id: int | None = None,
    ):
        return cls(contest_id, elapsed=elapsed, virtual_session_id=session_id, acct_id=acct_id)

    def dumps(self) -> str:
        return json.dumps({
            "contest_id": self.contest_id,
            "chal_id": self.chal_id,
            "virtual_session_id": self.virtual_session_id,
            "acct_id": self.acct_id,
            "visibility_changed": self.visibility_changed,
            "elapsed_seconds": (
                self.elapsed.total_seconds() if self.elapsed is not None else None
            ),
        })

    @classmethod
    def loads(cls, data: str | bytes | int) -> "ContestScoreboardUpdate":
        if isinstance(data, bytes):
            data = data.decode()

        try:
            parsed = json.loads(data) if isinstance(data, str) else data
        except (TypeError, json.JSONDecodeError):
            parsed = data

        if not isinstance(parsed, dict):
            return cls(contest_id=int(parsed))

        elapsed_seconds = parsed.get("elapsed_seconds")
        return cls(
            contest_id=int(parsed["contest_id"]),
            chal_id=(
                int(parsed["chal_id"])
                if parsed.get("chal_id") is not None
                else None
            ),
            virtual_session_id=parsed.get("virtual_session_id"),
            acct_id=parsed.get("acct_id"),
            visibility_changed=parsed.get("visibility_changed", False),
            elapsed=(
                datetime.timedelta(seconds=float(elapsed_seconds))
                if elapsed_seconds is not None
                else None
            ),
        )


class ContestScoreboardRevealService:
    """Resolve score changes on each participant's relative contest timeline."""

    def __init__(self, db):
        self.db = db

    async def build_virtual_update(self, contest_id: int, session_id: int, chal_id: int, *, acct_id: int):
        elapsed = await self.db.fetchval(
            """SELECT ch.timestamp - cs.start_time
               FROM challenge ch
               JOIN contest_sessions cs ON cs.session_id = ch.contest_session_id
               WHERE cs.contest_id = $1 AND cs.session_id = $2 AND ch.chal_id = $3
                 AND ch.timestamp >= cs.start_time AND ch.timestamp < cs.end_time""",
            contest_id, session_id, chal_id,
        )
        return ContestScoreboardUpdate.virtual(contest_id, session_id, elapsed=elapsed, acct_id=acct_id)

    async def build_update(
        self,
        contest_id: int,
        chal_id: int,
        *,
        acct_id: int | None = None,
    ) -> ContestScoreboardUpdate:
        elapsed = await self.db.fetchval(
            """
            SELECT challenge.timestamp - w.start_time
            FROM challenge
            JOIN contest c ON c.contest_id = challenge.contest_id
            LEFT JOIN contest_sessions
              ON contest_sessions.contest_id = challenge.contest_id
             AND contest_sessions.acct_id = challenge.acct_id
             AND contest_sessions.session_type = $3
            INNER JOIN contest_users
              ON contest_users.contest_id = challenge.contest_id
             AND contest_users.acct_id = challenge.acct_id
             AND (contest_users.status = $4 OR contest_users.status = $5)
            CROSS JOIN LATERAL (
                SELECT CASE WHEN c.contest_time_mode = $6 AND contest_users.status = $4
                            THEN contest_sessions.start_time ELSE c.contest_start END AS start_time,
                       CASE WHEN c.contest_time_mode = $6 AND contest_users.status = $4
                            THEN contest_sessions.end_time ELSE c.contest_end END AS end_time
            ) w
            WHERE challenge.contest_id = $1
              AND challenge.chal_id = $2
              AND challenge.contest_session_id IS NULL
              AND challenge.timestamp >= w.start_time
              AND challenge.timestamp < w.end_time
            """,
            contest_id,
            chal_id,
            int(ContestSessionType.OFFICIAL),
            int(UserStatus.APPROVED),
            int(UserStatus.ADMIN),
            int(ContestTimeMode.FLEXIBLE),
        )
        return ContestScoreboardUpdate(
            contest_id=contest_id,
            chal_id=chal_id,
            elapsed=elapsed,
            acct_id=acct_id,
        )

    async def get_next_elapsed(
        self,
        contest_id: int,
        after_elapsed: datetime.timedelta,
        max_elapsed: datetime.timedelta,
        *,
        replay: bool = False,
        virtual_acct_id: int | None = None,
        viewer_acct_id: int | None = None,
    ) -> datetime.timedelta | None:
        if replay:
            from services.contests import ContestTimeMode

            return await self.db.fetchval(
                f"""
                WITH windows AS (
                    SELECT cu.acct_id, NULL::bigint AS virtual_session_id,
                           CASE WHEN c.contest_time_mode = $4 AND cu.status = $5
                                THEN cs.start_time ELSE c.contest_start END AS start_time,
                           CASE WHEN c.contest_time_mode = $4 AND cu.status = $5
                                THEN cs.end_time ELSE c.contest_end END AS end_time
                    FROM contest c
                    JOIN contest_users cu USING (contest_id)
                    LEFT JOIN contest_sessions cs ON cs.contest_id = cu.contest_id
                         AND cs.acct_id = cu.acct_id AND cs.session_type = $6
                    WHERE c.contest_id = $1 AND ($9::int IS NULL OR cu.acct_id = $9) AND
                          (cu.status = $5 OR (NOT c.hide_admin AND cu.status = $7))
                    UNION ALL
                    SELECT cs.acct_id, cs.session_id, cs.start_time, cs.end_time
                    FROM contest_sessions cs
                    JOIN contest c ON c.contest_id = cs.contest_id
                    LEFT JOIN contest_users cu ON cu.contest_id = cs.contest_id AND cu.acct_id = cs.acct_id
                    WHERE cs.contest_id = $1 AND cs.session_type = $8
                      AND CASE WHEN $9::int IS NOT NULL THEN cs.acct_id = $9
                               ELSE cs.acct_id = $10::int OR NOT c.hide_admin OR (cs.acct_id <> c.contest_creator
                                    AND cu.status IS DISTINCT FROM $7) END
                )
                SELECT MIN(ch.timestamp - w.start_time)
                FROM windows w
                JOIN challenge ch ON ch.acct_id = w.acct_id AND ch.contest_id = $1
                JOIN contest_problem_joints p ON p.contest_id = ch.contest_id AND p.pro_id = ch.pro_id
                JOIN total_result tr ON tr.chal_id = ch.chal_id
                WHERE ch.contest_session_id IS NOT DISTINCT FROM w.virtual_session_id
                  AND (w.virtual_session_id IS NULL OR tr.state NOT IN ({ChalConst.STATE_NOTSTARTED}, {ChalConst.STATE_JUDGE}))
                  AND ch.timestamp >= w.start_time
                  AND ch.timestamp < w.end_time AND ch.timestamp - w.start_time > $2::interval
                  AND ch.timestamp - w.start_time <= $3::interval
                """,
                contest_id, after_elapsed, max_elapsed, ContestTimeMode.FLEXIBLE, UserStatus.APPROVED,
                ContestSessionType.OFFICIAL, UserStatus.ADMIN, ContestSessionType.VIRTUAL, virtual_acct_id,
                viewer_acct_id,
            )
        return await self.db.fetchval(
            """
            SELECT MIN(challenge.timestamp - contest_sessions.start_time)
            FROM challenge
            INNER JOIN contest_sessions
              ON contest_sessions.contest_id = challenge.contest_id
             AND contest_sessions.acct_id = challenge.acct_id
             AND contest_sessions.session_type = $4
            INNER JOIN contest_users
              ON contest_users.contest_id = challenge.contest_id
             AND contest_users.acct_id = challenge.acct_id
             AND contest_users.status = $5
            INNER JOIN total_result
              ON total_result.chal_id = challenge.chal_id
            WHERE challenge.contest_id = $1
              AND challenge.contest_session_id IS NULL
              AND challenge.timestamp >= contest_sessions.start_time
              AND challenge.timestamp < contest_sessions.end_time
              AND challenge.timestamp - contest_sessions.start_time > $2::interval
              AND challenge.timestamp - contest_sessions.start_time <= $3::interval
              AND total_result.state NOT IN ($6, $7)
            """,
            contest_id,
            after_elapsed,
            max_elapsed,
            int(ContestSessionType.OFFICIAL),
            int(UserStatus.APPROVED),
            ChalConst.STATE_JUDGE,
            ChalConst.STATE_NOTSTARTED,
        )

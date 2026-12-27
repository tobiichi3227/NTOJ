import asyncio
import datetime
import json
from dataclasses import dataclass
from decimal import Decimal

from handlers.base import RequestHandler, UnifiedWebSocketHandler, reqenv
from services.contest_access import ContestPermission
from services.contest_scoreboard import (
    ContestScoreboardRevealService,
    ContestScoreboardUpdate,
    scoreboard_window,
)
from services.contest_session import ContestScoreboardContext, ContestSession
from services.contests import (
    ContestService,
    ContestTimeMode,
    UserStatus,
)
from services.user import UserService
from utils.timezone import as_utc, browser_timezone, parse_datetime


@dataclass(slots=True)
class _ContestScoreboardConnectionState:
    contest_id: int | None = None
    virtual_session_id: int | None = None
    is_scoreboard: bool = False
    forward_updates: bool = True
    virtual_acct_id: int | None = None
    viewer_relative: bool = False
    session_start: datetime.datetime | None = None
    session_end: datetime.datetime | None = None
    scheduled_elapsed: datetime.timedelta | None = None
    timer_task: asyncio.Task | None = None
    generation: int = 0


class ContestScoreboardCallback:
    """Route score updates and reveal delayed Flexible results on time."""

    def __init__(self, reveal_service_factory=None, now=None):
        self.conn_state: dict[object, _ContestScoreboardConnectionState] = {}
        self._reveal_service_factory = reveal_service_factory or (
            lambda: ContestScoreboardRevealService(ContestService.inst.db)
        )
        self._now = (lambda: as_utc(now())) if now else (lambda: datetime.datetime.now(datetime.UTC))

    async def register(self, conn):
        await self.unregister(conn)
        self.conn_state[conn] = _ContestScoreboardConnectionState()

    def _cancel_timer(self, state):
        state.generation += 1
        task = state.timer_task
        state.timer_task = None
        state.scheduled_elapsed = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _viewer_elapsed(self, state):
        visible_time = min(self._now(), state.session_end)
        return max(
            visible_time - state.session_start,
            datetime.timedelta(),
        )

    async def _send_refresh(self, conn, contest_id):
        await conn.write_message(json.dumps({
            "type": "contestnewchalsub",
            "data": str(contest_id),
        }))

    def _arm_elapsed(self, conn, state, elapsed):
        if elapsed is None or elapsed > state.session_end - state.session_start:
            return
        if (
            state.scheduled_elapsed is not None
            and state.scheduled_elapsed <= elapsed
        ):
            return

        self._cancel_timer(state)
        state.scheduled_elapsed = elapsed
        generation = state.generation
        delay = max(
            (state.session_start + elapsed - self._now()).total_seconds(),
            0,
        )
        state.timer_task = asyncio.create_task(
            self._notify_at_elapsed(conn, state, elapsed, generation, delay)
        )

    async def _schedule_next(self, conn, state, after_elapsed=None):
        if not state.viewer_relative:
            return
        generation = state.generation
        after_elapsed = max(
            after_elapsed or datetime.timedelta(),
            self._viewer_elapsed(state),
        )
        next_elapsed = await self._reveal_service_factory().get_next_elapsed(
            state.contest_id,
            after_elapsed,
            state.session_end - state.session_start,
            **(
                {"replay": True, "virtual_acct_id": state.virtual_acct_id, "viewer_acct_id": conn.acct_id}
                if state.virtual_session_id is not None else {}
            ),
        )
        if self.conn_state.get(conn) is state and state.generation == generation:
            self._arm_elapsed(conn, state, next_elapsed)

    async def _notify_at_elapsed(
        self,
        conn,
        state,
        elapsed,
        generation,
        delay,
    ):
        try:
            await asyncio.sleep(delay)
            if self.conn_state.get(conn) is not state or state.generation != generation:
                return
            if state.virtual_session_id is not None:
                contest, _ = await self._virtual_view(conn, state)
                if self.conn_state.get(conn) is not state or state.generation != generation:
                    return
                if contest is None:
                    self._cancel_timer(state)
                    return
                if self._update_replay_scope(conn, state, contest):
                    # The elapsed time was selected under different visibility.
                    await self._schedule_next(conn, state)
                    return
            state.timer_task = None
            state.scheduled_elapsed = None
            await self._send_refresh(conn, state.contest_id)
            if state.generation == generation:
                await self._schedule_next(conn, state, elapsed)
        except asyncio.CancelledError:
            return
        except Exception:
            await self.unregister(conn)

    async def _virtual_view(self, conn, state):
        service = ContestService.inst
        err, contest = await service.get_contest(state.contest_id)
        if (
            err or contest is None or not contest.can_view_virtual(conn.acct_id)
            or not contest.configured_session().is_ended(self._now())
        ):
            return None, None
        session = await service.get_virtual_session(state.contest_id, conn.acct_id, state.virtual_session_id)
        return (contest, session) if session is not None else (None, None)

    def _update_replay_scope(self, conn, state, contest):
        acct_id = None if contest.is_public_scoreboard else conn.acct_id
        if state.virtual_acct_id == acct_id:
            return False
        self._cancel_timer(state)
        state.virtual_acct_id = acct_id
        return True

    async def _configure_scoreboard(self, conn, state):
        if state.virtual_session_id is not None:
            contest, session = await self._virtual_view(conn, state)
            state.forward_updates = session is not None
            if session is None:
                return
            if state.is_scoreboard:
                self._update_replay_scope(conn, state, contest)
                state.viewer_relative = session.is_running(self._now())
                state.session_start = session.start_time
                state.session_end = session.end_time
                await self._schedule_next(conn, state)
            return

        err, contest = await ContestService.inst.get_contest(state.contest_id)
        if err or contest is None:
            return
        now = self._now()
        if (
            contest.contest_time_mode is not ContestTimeMode.FLEXIBLE
            or contest.is_admin(acct_id=conn.acct_id)
            or contest.configured_session().is_ended(now)
        ):
            state.forward_updates = True
            return

        if not contest.member_is_status(conn.acct_id, UserStatus.APPROVED):
            return
        session = ContestSession.for_account(contest, conn.acct_id)
        if not session.activated:
            return

        state.forward_updates = True
        state.viewer_relative = True
        state.session_start = session.start_time
        state.session_end = session.end_time
        await self._schedule_next(conn, state)

    async def message(self, conn, data):
        try:
            state = self.conn_state.get(conn)
            if state is None or state.contest_id is None:
                return None

            update = ContestScoreboardUpdate.loads(data)
            if update.contest_id != state.contest_id:
                return None
            if update.visibility_changed:
                if state.virtual_session_id is None or not state.is_scoreboard:
                    return None
                was_allowed = state.forward_updates
                self._cancel_timer(state)
                await self._configure_scoreboard(conn, state)
                if self.conn_state.get(conn) is state and (was_allowed or state.forward_updates):
                    # A refresh carries no scores. The HTTP check also clears the board for revoked viewers.
                    return str(update.contest_id)
                return None
            if state.virtual_session_id is not None:
                if not state.forward_updates:
                    return None
                if not state.is_scoreboard and state.virtual_session_id != update.virtual_session_id:
                    return None
                contest, _ = await self._virtual_view(conn, state)
                if self.conn_state.get(conn) is not state:
                    return None
                if contest is None:
                    self._cancel_timer(state)
                    return None
                if state.is_scoreboard and self._update_replay_scope(conn, state, contest):
                    await self._schedule_next(conn, state)
                    if self.conn_state.get(conn) is not state:
                        return None
                if state.virtual_session_id == update.virtual_session_id:
                    return str(update.contest_id)
                if state.virtual_acct_id is not None and update.acct_id != state.virtual_acct_id:
                    return None
                if contest.hide_admin and update.acct_id is not None and contest.is_admin(acct_id=update.acct_id):
                    if update.virtual_session_id is None or update.acct_id != conn.acct_id:
                        return None
                if update.elapsed is None:
                    return None
                if update.elapsed <= self._viewer_elapsed(state):
                    return str(update.contest_id)
                if state.viewer_relative:
                    self._arm_elapsed(conn, state, update.elapsed)
                return None
            if update.virtual_session_id is not None:
                return None
            if not state.is_scoreboard:
                return str(update.contest_id)
            if not state.forward_updates:
                return None
            if not state.viewer_relative:
                return str(update.contest_id)
            if update.elapsed is None:
                return None

            if update.elapsed <= self._viewer_elapsed(state):
                return str(update.contest_id)
            self._arm_elapsed(conn, state, update.elapsed)
            return None
        except Exception:
            return None

    async def unregister(self, conn):
        state = self.conn_state.pop(conn, None)
        if state is not None:
            self._cancel_timer(state)

    async def handle_custom_message(self, conn, msg_type, msg_data):
        if msg_type == 'contestnewchalsub_init':
            try:
                state = self.conn_state.get(conn)
                if state is None:
                    return True

                if isinstance(msg_data, dict):
                    parsed = msg_data
                else:
                    try:
                        parsed = json.loads(msg_data)
                    except (TypeError, json.JSONDecodeError):
                        parsed = msg_data
                if isinstance(parsed, dict):
                    contest_id = int(parsed["contest_id"])
                    purpose = parsed.get("purpose")
                    virtual_session_id = parsed.get("virtual_session_id")
                    if virtual_session_id is not None:
                        virtual_session_id = int(virtual_session_id)
                else:
                    contest_id = int(parsed)
                    purpose = None
                    virtual_session_id = None
                await self.unregister(conn)
                state = self.conn_state[conn] = _ContestScoreboardConnectionState(
                    contest_id=contest_id,
                    virtual_session_id=virtual_session_id,
                    is_scoreboard=purpose == "scoreboard",
                    forward_updates=False,
                )
                if state.is_scoreboard or virtual_session_id is not None:
                    await self._configure_scoreboard(conn, state)
                    if (
                        self.conn_state.get(conn) is state and state.is_scoreboard
                        and (state.forward_updates or state.virtual_session_id is not None)
                    ):
                        # Refresh even if a Virtual board lost access while disconnected.
                        await self._send_refresh(conn, contest_id)
                else:
                    state.forward_updates = True
                return True
            except Exception:
                return True

        return False


_contest_scoreboard_callback = ContestScoreboardCallback()
UnifiedWebSocketHandler.register_channel_callback("contestnewchalsub", _contest_scoreboard_callback)


class _JsonDatetimeEncoder(json.JSONEncoder):
    def default(self, o):
        if isinstance(o, datetime.datetime):
            return as_utc(o).isoformat()

        elif isinstance(o, datetime.timedelta):
            total_seconds = int(o.total_seconds())
            minutes = total_seconds // 60
            seconds = total_seconds % 60
            return f"{minutes}:{seconds:02}"

        elif isinstance(o, Decimal):
            return float(o)

        else:
            return json.JSONEncoder.default(self, o)


class ContestScoreboardHandler(RequestHandler):
    def _layout(self):
        return f"{int(self.contest.contest_mode)}:" + ",".join(map(str, self.contest.pro_list))

    @staticmethod
    def _account_score(acct_id, name, start_time, problem_scores, *, virtual_session_id=None):
        score_id = acct_id if virtual_session_id is None else virtual_session_id
        scores = {}
        for pro_id, pro_scores in problem_scores.items():
            score = pro_scores.get(score_id)
            if score is None or start_time is None:
                continue
            scores[pro_id] = {
                'pro_id': pro_id, 'chal_id': score['chal_id'],
                'timestamp': as_utc(score['timestamp']) - as_utc(start_time),
                'score': score['score'], 'fail_cnt': score['fail_cnt'],
            }
            if 'is_ac' in score:
                scores[pro_id]['is_ac'] = score['is_ac']
        return {
            'acct_id': acct_id, 'name': name, 'scores': scores,
            'total_score': sum(p['score'] for p in scores.values()),
        }

    async def _virtual_scores(self, display_time):
        session = self.virtual_session
        end_time = min(display_time, self.contest_access.resolved_at, session.end_time)
        elapsed = max(end_time - session.start_time, datetime.timedelta())
        public = self.contest.is_public_scoreboard
        virtual_acct_id = None if public else self.acct.acct_id
        virtual_context = ContestScoreboardContext.virtual(elapsed, virtual_acct_id)
        official_accounts = (
            self.contest.user_list.items() if public
            else [(self.acct.acct_id, self.contest.user_list.get(self.acct.acct_id))]
        )
        official_sessions = [
            ContestSession.for_account(self.contest, acct_id)
            for acct_id, options in official_accounts
            if options and (options["status"] is UserStatus.APPROVED
                            or (not self.contest.hide_admin and options["status"] is UserStatus.ADMIN))
        ]
        official_sessions = [session for session in official_sessions if session.activated]
        replay_context = ContestScoreboardContext.official(elapsed, acct_id=virtual_acct_id)
        virtual_scores, replay_scores = {}, {}
        for pro_id in self.contest.pro_list:
            virtual_scores[pro_id] = await ContestService.inst.get_problem_scores(
                self.contest, pro_id, self.contest_access.resolved_at, virtual_context, False,
            )
            if official_sessions:
                replay_scores[pro_id] = await ContestService.inst.get_problem_scores(
                    self.contest, pro_id, self.contest.contest_end, replay_context, False,
                )
        scores = []
        for official in official_sessions:
            _, acct = await UserService.inst.info_acct(official.acct_id)
            row = self._account_score(acct.acct_id, acct.name, official.start_time, replay_scores)
            if self.contest.contest_time_mode is ContestTimeMode.FLEXIBLE:
                row.update(flexible_start=official.start_time, flexible_end=official.end_time)
            scores.append(row)
        names = {row['acct_id']: row['name'] for row in scores}
        names[self.acct.acct_id] = self.acct.name
        attempts = await ContestService.inst.list_virtual_sessions(self.contest.contest_id, virtual_acct_id)
        for attempt in attempts:
            own_attempt = attempt.acct_id == self.acct.acct_id
            if not own_attempt:
                if self.contest.hide_admin and self.contest.is_admin(acct_id=attempt.acct_id):
                    continue
                if not any(attempt.session_id in by_session for by_session in virtual_scores.values()):
                    continue
            if attempt.acct_id not in names:
                _, acct = await UserService.inst.info_acct(attempt.acct_id)
                names[attempt.acct_id] = acct.name
            row = self._account_score(
                attempt.acct_id, names[attempt.acct_id], attempt.start_time, virtual_scores,
                virtual_session_id=attempt.session_id,
            )
            row.update(
                is_virtual=True,
                virtual_session_id=attempt.session_id,
                is_own_attempt=own_attempt,
                is_current_attempt=attempt.session_id == session.session_id,
            )
            scores.append(row)
        return scores

    @reqenv
    async def get(self):
        await self.render(
            'contests/scoreboard', f"{self.contest.name} - Scoreboard", contest=self.contest,
            scoreboard_timezone=browser_timezone(self.display_timezone),
            scoreboard_layout=self._layout(),
        )

    @reqenv
    async def post(self):
        if not self.contest_access.has(ContestPermission.VIEW_SCOREBOARD):
            return self.error(('Eacces', 'Permission denied'))

        try:
            display_time = parse_datetime(self.get_argument('display_time', ''))
        except ValueError:
            display_time = None
        if self.virtual_session:
            end_time = display_time if display_time is not None else self.virtual_session.end_time
            self.set_header("X-Scoreboard-Layout", self._layout())
            return self.error(('S', await self._virtual_scores(end_time)), encoder=_JsonDatetimeEncoder)
        end_time, score_context, cacheable = scoreboard_window(self.contest_access, display_time)

        acct_list = []
        if self.contest.is_public_scoreboard:
            acct_list = [acct_id for acct_id, v in self.contest.user_list.items() if v['status'] == UserStatus.APPROVED]
            if not self.contest.hide_admin:
                acct_list.extend(acct_id for acct_id, v in self.contest.user_list.items() if v['status'] == UserStatus.ADMIN)
        else:
            if not self.contest_access.is_admin:
                acct_list = [self.acct.acct_id]
            else:
                acct_list = [acct_id for acct_id, v in self.contest.user_list.items() if v['status'] == UserStatus.APPROVED]
                if not self.contest.hide_admin:
                    acct_list.extend(acct_id for acct_id, v in self.contest.user_list.items() if v['status'] == UserStatus.ADMIN)

        s = {
            pro_id: await ContestService.inst.get_problem_scores(
                self.contest, pro_id, end_time, score_context, cacheable
            )
            for pro_id in self.contest.pro_list
        }

        all_scores = []
        for acct_id in acct_list:
            _, acct = await UserService.inst.info_acct(acct_id)
            account_options = self.contest.user_list[acct_id]
            if (
                self.contest.contest_time_mode is ContestTimeMode.FLEXIBLE
                and account_options["status"] is UserStatus.APPROVED
            ):
                score_start_time = account_options.get("session_start")
            else:
                score_start_time = self.contest.contest_start
            account_score = self._account_score(acct_id, acct.name, score_start_time, s)
            if self.contest.contest_time_mode is ContestTimeMode.FLEXIBLE:
                account_score.update({
                    'flexible_start': account_options.get('session_start'),
                    'flexible_end': account_options.get('session_end'),
                })
            all_scores.append(account_score)

        self.error(('S', all_scores), encoder=_JsonDatetimeEncoder)

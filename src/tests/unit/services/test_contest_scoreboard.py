import asyncio
import datetime
import json
import unittest
from unittest.mock import AsyncMock, patch

from handlers.contests.scoreboard import ContestScoreboardCallback
from services.chal import Compiler
from services.contest_session import ContestSession, ContestSessionType
from services.contest_scoreboard import (
    ContestScoreboardRevealService,
    ContestScoreboardUpdate,
)
from services.contests import (
    Contest,
    ContestMode,
    ContestService,
    ContestTimeMode,
    RegMode,
    UserStatus,
)


UTC = datetime.UTC


def make_flexible_contest(start):
    return Contest(
        contest_id=100,
        contest_creator=1,
        name="Flexible",
        contest_mode=ContestMode.IOI,
        contest_start=start - datetime.timedelta(hours=1),
        contest_end=start + datetime.timedelta(hours=6),
        contest_time_mode=ContestTimeMode.FLEXIBLE,
        contest_duration=3600,
        reg_mode=RegMode.INVITED,
        reg_end=start + datetime.timedelta(hours=6),
        allow_compilers={Compiler.GPP},
        user_list={
            1: {"status": UserStatus.ADMIN},
            2: {
                "status": UserStatus.APPROVED,
                "session_id": 20,
                "session_start": start,
                "session_end": start + datetime.timedelta(hours=1),
            },
        },
    )


class DummyConnection:
    def __init__(self, acct_id=2):
        self.acct_id = acct_id
        self.write_message = AsyncMock()


class TestContestScoreboardRevealService(unittest.IsolatedAsyncioTestCase):
    def test_update_serialization_supports_new_and_legacy_payloads(self):
        update = ContestScoreboardUpdate(
            contest_id=9,
            chal_id=12,
            elapsed=datetime.timedelta(minutes=30),
            acct_id=4,
        )

        self.assertEqual(ContestScoreboardUpdate.loads(update.dumps()), update)
        self.assertEqual(
            ContestScoreboardUpdate.loads("9"),
            ContestScoreboardUpdate(contest_id=9),
        )
        visibility = ContestScoreboardUpdate(contest_id=9, visibility_changed=True)
        self.assertEqual(ContestScoreboardUpdate.loads(visibility.dumps()), visibility)

    async def test_build_update_uses_owner_official_session(self):
        db = AsyncMock()
        db.fetchval.return_value = datetime.timedelta(minutes=30)
        service = ContestScoreboardRevealService(db)

        update = await service.build_update(9, 12)

        self.assertEqual(update.contest_id, 9)
        self.assertEqual(update.chal_id, 12)
        self.assertEqual(update.elapsed, datetime.timedelta(minutes=30))
        query = db.fetchval.await_args.args[0]
        self.assertIn("contest_sessions", query)
        self.assertIn("challenge.timestamp < w.end_time", query)

    async def test_virtual_event_keeps_elapsed_for_viewer_side_visibility(self):
        db = AsyncMock()
        elapsed = datetime.timedelta(minutes=5)
        db.fetchval.return_value = elapsed
        update = await ContestScoreboardRevealService(db).build_virtual_update(9, 20, 12, acct_id=4)
        self.assertEqual(update.elapsed, elapsed)
        self.assertEqual(update.acct_id, 4)
        self.assertNotIn("hide_admin", db.fetchval.await_args.args[0])

    async def test_next_elapsed_excludes_pending_and_out_of_window_results(self):
        db = AsyncMock()
        expected = datetime.timedelta(minutes=31)
        db.fetchval.return_value = expected
        service = ContestScoreboardRevealService(db)

        actual = await service.get_next_elapsed(
            9,
            datetime.timedelta(minutes=30),
            datetime.timedelta(hours=1),
        )

        self.assertEqual(actual, expected)
        query = db.fetchval.await_args.args[0]
        self.assertIn("MIN(challenge.timestamp - contest_sessions.start_time)", query)
        self.assertIn("total_result.state NOT IN", query)


class TestContestScoreboardCallback(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.start = datetime.datetime(2026, 8, 21, 0, tzinfo=UTC)
        self.now = self.start
        self.contest = make_flexible_contest(self.start)
        self.reveal_service = AsyncMock()
        self.reveal_service.get_next_elapsed.return_value = None
        self.contest_service = AsyncMock()
        self.contest_service.get_contest.return_value = (None, self.contest)
        self.callback = ContestScoreboardCallback(
            reveal_service_factory=lambda: self.reveal_service,
            now=lambda: self.now,
        )
        self.conn = DummyConnection()
        self.service_patch = patch.object(
            ContestService,
            "inst",
            self.contest_service,
            create=True,
        )
        self.service_patch.start()
        await self.callback.register(self.conn)

    async def asyncTearDown(self):
        await self.callback.unregister(self.conn)
        await asyncio.sleep(0)
        self.service_patch.stop()

    async def init_scoreboard(self):
        await self.callback.handle_custom_message(
            self.conn,
            "contestnewchalsub_init",
            {"contest_id": self.contest.contest_id, "purpose": "scoreboard"},
        )

    async def test_public_virtual_replays_other_attempts_at_their_elapsed_time(self):
        self.contest.contest_end = self.now
        self.contest.is_public_scoreboard = True
        session = ContestSession(
            self.contest.contest_id, self.conn.acct_id, self.now,
            self.now + datetime.timedelta(hours=1), session_id=57,
            session_type=ContestSessionType.VIRTUAL,
        )
        self.contest_service.get_virtual_session.return_value = session
        self.reveal_service.get_next_elapsed.return_value = datetime.timedelta(minutes=30)
        await self.callback.handle_custom_message(
            self.conn, "contestnewchalsub_init",
            {"contest_id": self.contest.contest_id, "purpose": "scoreboard", "virtual_session_id": 57},
        )
        self.assertEqual(self.callback.conn_state[self.conn].scheduled_elapsed, datetime.timedelta(minutes=30))
        self.assertTrue(self.reveal_service.get_next_elapsed.call_args.kwargs["replay"])
        self.assertIsNone(await self.callback.message(
            self.conn, ContestScoreboardUpdate.virtual(self.contest.contest_id, 58).dumps(),
        ))
        delayed = ContestScoreboardUpdate.virtual(
            self.contest.contest_id, 58, elapsed=datetime.timedelta(minutes=20),
        )
        self.assertIsNone(await self.callback.message(self.conn, delayed.dumps()))
        self.assertEqual(self.callback.conn_state[self.conn].scheduled_elapsed, datetime.timedelta(minutes=20))
        self.now += datetime.timedelta(minutes=21)
        self.assertEqual(await self.callback.message(self.conn, delayed.dumps()), str(self.contest.contest_id))
        self.assertEqual(await self.callback.message(
            self.conn, ContestScoreboardUpdate.virtual(self.contest.contest_id, 57).dumps(),
        ), str(self.contest.contest_id))

        await self.init_scoreboard()
        self.assertIsNone(await self.callback.message(
            self.conn, ContestScoreboardUpdate.virtual(self.contest.contest_id, 57).dumps(),
        ))

    async def test_private_virtual_only_receives_its_own_attempts(self):
        self.contest.contest_end = self.now
        self.contest.is_public_scoreboard = False
        session = ContestSession(
            self.contest.contest_id, self.conn.acct_id, self.now - datetime.timedelta(minutes=1),
            self.now + datetime.timedelta(hours=1), session_id=57,
            session_type=ContestSessionType.VIRTUAL,
        )
        self.contest_service.get_virtual_session.return_value = session
        await self.callback.handle_custom_message(
            self.conn, "contestnewchalsub_init",
            {"contest_id": session.contest_id, "purpose": "scoreboard", "virtual_session_id": 57},
        )
        self.assertEqual(self.reveal_service.get_next_elapsed.call_args.kwargs["virtual_acct_id"], self.conn.acct_id)
        elapsed = datetime.timedelta(seconds=10)
        self.assertIsNone(await self.callback.message(
            self.conn, ContestScoreboardUpdate.virtual(
                session.contest_id, 58, elapsed=elapsed, acct_id=3,
            ).dumps(),
        ))
        self.assertEqual(await self.callback.message(
            self.conn, ContestScoreboardUpdate.virtual(
                session.contest_id, 56, elapsed=elapsed, acct_id=self.conn.acct_id,
            ).dumps(),
        ), str(session.contest_id))
        self.assertEqual(await self.callback.message(
            self.conn, ContestScoreboardUpdate(session.contest_id, chal_id=11, elapsed=elapsed, acct_id=self.conn.acct_id).dumps(),
        ), str(session.contest_id))
        self.assertIsNone(await self.callback.message(
            self.conn, ContestScoreboardUpdate(session.contest_id, chal_id=12, acct_id=3).dumps(),
        ))

    async def test_virtual_rechecks_scope_for_updates_and_scheduled_reveals(self):
        self.contest.contest_end = self.now
        self.contest.is_public_scoreboard = True
        session = ContestSession(
            self.contest.contest_id, self.conn.acct_id, self.now,
            self.now + datetime.timedelta(hours=1), session_id=57,
            session_type=ContestSessionType.VIRTUAL,
        )
        self.contest_service.get_virtual_session.return_value = session
        elapsed = datetime.timedelta(minutes=2)
        self.reveal_service.get_next_elapsed.side_effect = [elapsed, None]
        await self.callback.handle_custom_message(
            self.conn, "contestnewchalsub_init",
            {"contest_id": session.contest_id, "purpose": "scoreboard", "virtual_session_id": 57},
        )
        state = self.callback.conn_state[self.conn]
        self.assertEqual(state.scheduled_elapsed, elapsed)
        self.conn.write_message.reset_mock()
        self.contest.is_public_scoreboard = False
        await self.callback._notify_at_elapsed(self.conn, state, elapsed, state.generation, 0)
        self.conn.write_message.assert_not_awaited()
        self.assertIsNone(state.scheduled_elapsed)
        self.assertEqual(self.reveal_service.get_next_elapsed.call_args.kwargs["virtual_acct_id"], self.conn.acct_id)

        other = ContestScoreboardUpdate(session.contest_id, chal_id=12, acct_id=3)
        self.assertIsNone(await self.callback.message(self.conn, other.dumps()))
        self.contest.user_list.pop(self.conn.acct_id)
        own = ContestScoreboardUpdate.virtual(session.contest_id, 57, acct_id=self.conn.acct_id)
        self.assertIsNone(await self.callback.message(self.conn, own.dumps()))

    async def test_visibility_event_clears_revoked_view_and_filters_hidden_admin(self):
        self.contest.contest_end = self.now
        self.contest.is_public_scoreboard = True
        self.contest.hide_admin = True
        self.contest.user_list.pop(self.conn.acct_id)
        session = ContestSession(
            self.contest.contest_id, self.conn.acct_id, self.now,
            self.now + datetime.timedelta(hours=1), session_id=57,
            session_type=ContestSessionType.VIRTUAL,
        )
        self.contest_service.get_virtual_session.return_value = session
        self.reveal_service.get_next_elapsed.return_value = datetime.timedelta(minutes=2)
        await self.callback.handle_custom_message(
            self.conn, "contestnewchalsub_init",
            {"contest_id": session.contest_id, "purpose": "scoreboard", "virtual_session_id": 57},
        )
        state = self.callback.conn_state[self.conn]
        self.assertIsNotNone(state.scheduled_elapsed)
        official = ContestScoreboardUpdate(session.contest_id, chal_id=12, elapsed=datetime.timedelta(), acct_id=1).dumps()
        self.assertIsNone(await self.callback.message(self.conn, official))
        self.contest.hide_admin = False
        self.assertEqual(await self.callback.message(self.conn, official), str(session.contest_id))
        future = ContestScoreboardUpdate(session.contest_id, chal_id=13, elapsed=datetime.timedelta(minutes=1), acct_id=1)
        self.assertIsNone(await self.callback.message(self.conn, future.dumps()))
        self.assertEqual(state.scheduled_elapsed, future.elapsed)

        self.contest.is_public_scoreboard = False
        visibility = ContestScoreboardUpdate(session.contest_id, visibility_changed=True).dumps()
        self.assertEqual(await self.callback.message(self.conn, visibility), str(session.contest_id))
        self.assertFalse(state.forward_updates)
        self.assertIsNone(state.scheduled_elapsed)
        self.assertIsNone(await self.callback.message(self.conn, visibility))

        self.contest.is_public_scoreboard = True
        self.assertEqual(await self.callback.message(self.conn, visibility), str(session.contest_id))
        self.assertTrue(state.forward_updates)

    async def test_promoted_owner_receives_own_virtual_results_but_not_other_admins(self):
        self.contest.contest_end = self.now
        self.contest.is_public_scoreboard = True
        self.contest.hide_admin = True
        self.contest.user_list[self.conn.acct_id]["status"] = UserStatus.ADMIN
        session = ContestSession(
            self.contest.contest_id, self.conn.acct_id, self.now,
            self.now + datetime.timedelta(hours=1), session_id=57,
            session_type=ContestSessionType.VIRTUAL,
        )
        self.contest_service.get_virtual_session.return_value = session
        init = {"contest_id": session.contest_id, "purpose": "scoreboard", "virtual_session_id": 57}
        await self.callback.handle_custom_message(self.conn, "contestnewchalsub_init", init)
        self.assertEqual(self.reveal_service.get_next_elapsed.call_args.kwargs["viewer_acct_id"], self.conn.acct_id)
        elapsed = datetime.timedelta(minutes=1)
        other = ContestScoreboardUpdate.virtual(session.contest_id, 58, elapsed=elapsed, acct_id=1)
        own = ContestScoreboardUpdate.virtual(session.contest_id, 56, elapsed=elapsed, acct_id=self.conn.acct_id)
        self.assertIsNone(await self.callback.message(self.conn, other.dumps()))
        state = self.callback.conn_state[self.conn]
        self.assertIsNone(state.scheduled_elapsed)
        self.assertIsNone(await self.callback.message(self.conn, own.dumps()))
        self.assertEqual(state.scheduled_elapsed, elapsed)

        self.conn.write_message.reset_mock()
        self.contest.is_public_scoreboard = False
        self.contest.user_list.pop(self.conn.acct_id)
        await self.callback.register(self.conn)
        await self.callback.handle_custom_message(self.conn, "contestnewchalsub_init", init)
        self.conn.write_message.assert_awaited_once()
        self.assertFalse(self.callback.conn_state[self.conn].forward_updates)

    async def test_hidden_update_rearms_earlier_and_visible_update_is_immediate(self):
        self.reveal_service.get_next_elapsed.return_value = datetime.timedelta(
            minutes=30
        )
        await self.init_scoreboard()
        state = self.callback.conn_state[self.conn]
        self.assertEqual(state.scheduled_elapsed, datetime.timedelta(minutes=30))

        hidden = ContestScoreboardUpdate(
            contest_id=self.contest.contest_id,
            elapsed=datetime.timedelta(minutes=20),
        )
        self.assertIsNone(await self.callback.message(self.conn, hidden.dumps()))
        self.assertEqual(state.scheduled_elapsed, datetime.timedelta(minutes=20))

        visible = ContestScoreboardUpdate(
            contest_id=self.contest.contest_id,
            elapsed=datetime.timedelta(),
        )
        self.assertEqual(
            await self.callback.message(self.conn, visible.dumps()),
            str(self.contest.contest_id),
        )

    async def test_timer_pushes_refresh_and_schedules_the_next_reveal(self):
        first_elapsed = datetime.timedelta(milliseconds=20)
        self.reveal_service.get_next_elapsed.side_effect = [first_elapsed, None]
        await self.init_scoreboard()
        self.conn.write_message.assert_awaited_once()
        self.conn.write_message.reset_mock()

        await asyncio.sleep(0.05)

        self.conn.write_message.assert_awaited_once()
        message = json.loads(self.conn.write_message.await_args.args[0])
        self.assertEqual(message, {
            "type": "contestnewchalsub",
            "data": str(self.contest.contest_id),
        })
        self.assertEqual(self.reveal_service.get_next_elapsed.await_count, 2)

    async def test_pending_participant_receives_no_scoreboard_events(self):
        self.contest.user_list[2].update(
            session_id=None,
            session_start=None,
            session_end=None,
        )
        await self.init_scoreboard()

        update = ContestScoreboardUpdate(
            contest_id=self.contest.contest_id,
            elapsed=datetime.timedelta(),
        )
        self.assertIsNone(await self.callback.message(self.conn, update.dumps()))
        self.assertFalse(self.callback.conn_state[self.conn].forward_updates)
        self.conn.write_message.assert_not_awaited()

    async def test_admin_and_challenge_list_keep_immediate_updates(self):
        admin_conn = DummyConnection(acct_id=1)
        await self.callback.register(admin_conn)
        await self.callback.handle_custom_message(
            admin_conn,
            "contestnewchalsub_init",
            {"contest_id": self.contest.contest_id, "purpose": "scoreboard"},
        )
        update = ContestScoreboardUpdate(
            contest_id=self.contest.contest_id,
            elapsed=datetime.timedelta(minutes=30),
        )
        self.assertEqual(
            await self.callback.message(admin_conn, update.dumps()),
            str(self.contest.contest_id),
        )

        list_conn = DummyConnection()
        await self.callback.register(list_conn)
        await self.callback.handle_custom_message(
            list_conn,
            "contestnewchalsub_init",
            str(self.contest.contest_id),
        )
        self.assertEqual(
            await self.callback.message(list_conn, update.dumps()),
            str(self.contest.contest_id),
        )
        await self.callback.unregister(admin_conn)
        await self.callback.unregister(list_conn)

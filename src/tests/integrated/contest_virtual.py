import asyncio
import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from tornado.httpclient import HTTPRequest
from tornado.websocket import websocket_connect

from services.chal import ChalConst, ChalService, Compiler
from services.contest_session import ContestSessionType
from services.contests import ChallengeResultStyle, ContestMode, ContestService, ContestTimeMode, ProblemScoreType, RegMode, UserStatus
from services.pro import ProConst, ProService, ProType
from services.rank import RankService
from services.user import UserService
from tests.integrated.util import AccountContext, AsyncTest, BaseUrlSession


class VirtualContestTest(AsyncTest):
    async def _contest(self, *, flexible=False, public=True, system_test=False, pro_id=1):
        service = ContestService.inst
        _, admin = await UserService.inst.info_acct(1)
        err, contest_id = await service.add_default_contest(admin, f"Virtual {flexible} {public} {system_test}")
        self.assertIsNone(err)
        _, contest = await service.get_contest(contest_id)
        now = datetime.datetime.now(datetime.UTC)
        contest.contest_start = now - datetime.timedelta(hours=4)
        contest.contest_end = now - datetime.timedelta(hours=1)
        contest.contest_mode = ContestMode.ACM
        contest.contest_time_mode = ContestTimeMode.FLEXIBLE if flexible else ContestTimeMode.FIXED
        contest.contest_duration = 3600 if flexible else 0
        contest.is_public_scoreboard = public
        contest.allow_virtual = True
        contest.enable_system_test = system_test
        contest.allow_compilers = {Compiler.PYTHON3}
        contest.submission_cd_time = 0
        contest.user_list[4] = {"status": UserStatus.APPROVED}
        contest.pro_list[pro_id] = {"score_type": ProblemScoreType.ICPC, "challenge_style": ChallengeResultStyle.FULL}
        err, _ = await service.update_contest(admin, contest, prolist_updated=True, userlist_updated=True)
        self.assertEqual(err, [])
        return contest

    def _start(self, user, root):
        res = user.post(root, data={"reqtype": "start"})
        self.assertAPIReturnSuccess(res.text)
        return res.json()["data"]

    def _scores(self, user, path, display_time=None):
        data = {"display_time": display_time.isoformat()} if display_time else {}
        res = user.post(path + "/scoreboard", data=data)
        self.assertAPIReturnSuccess(res.text)
        return res.json()["data"]

    def _general_settings(self, contest, **changes):
        return {
            "reqtype": "update", "name": contest.name, "contest_mode": contest.contest_mode,
            "contest_start": self.get_isoformat(contest.contest_start),
            "contest_end": self.get_isoformat(contest.contest_end),
            "reg_mode": RegMode.INVITED, "reg_end": "", "allow_compilers[]": [Compiler.PYTHON3],
            "is_public_scoreboard": "true", "allow_view_other_page": "true", "hide_admin": "true",
            "submission_cd_time": 0, "freeze_scoreboard_period": 0,
            **changes,
        }

    async def _end(self, session_id):
        await ContestService.inst.db.execute(
            """UPDATE contest_sessions SET end_time = statement_timestamp() - INTERVAL '1 second',
                      start_time = start_time - INTERVAL '1 hour'
               WHERE session_id = $1""", session_id,
        )

    async def main(self):
        with AccountContext("test1@test", "test") as outsider, AccountContext("contest1@test", "test") as member:
            await self._test_access_and_cancel(outsider, member)
            await self._test_attempts_and_scoreboard(outsider, member)
            await self._test_multiple_attempts(outsider, member)
            with AccountContext("admin@test", "testtest") as admin:
                await self._test_cannot_reopen_official_contest(member, admin)
                await self._test_announcements(outsider, member, admin)
                await self._test_system_test(outsider, admin, member)

    async def _test_cannot_reopen_official_contest(self, member, admin):
        contest = await self._contest(flexible=True)
        contest_id = contest.contest_id
        root = f"contests/{contest_id}"
        attempt = self._start(member, root + "/virtual")
        service = ContestService.inst
        original = await service.get_virtual_session(contest_id, 4, attempt)
        end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        settings = self._general_settings(contest, contest_end=self.get_isoformat(end))
        self.assertAPIReturnSuccess(admin.post(root + "/manage/general", data={
            **settings, "contest_end": self.get_isoformat(contest.contest_end), "contest_duration": 7200,
        }).text)
        self.assertEqual(await service.get_virtual_session(contest_id, 4, attempt), original)
        for ended in (False, True):
            if ended:
                await self._end(attempt)
            res = admin.post(root + "/manage/general", data=settings)
            self.assertAPIReturnValue(res.text, ("Etime", "Cannot reopen a contest with Virtual attempts"))
            _, stored = await service.get_contest(contest_id)
            self.assertEqual(stored.contest_end, contest.contest_end)

        self.assertAPIReturnSuccess(member.post(f"{root}/virtual/{attempt}", data={"reqtype": "cancel"}).text)
        self.assertAPIReturnSuccess(admin.post(root + "/manage/general", data=settings).text)

    async def _test_announcements(self, outsider, member, admin):
        service = ContestService.inst
        contest = await self._contest()
        contest_id = contest.contest_id
        root = f"contests/{contest_id}/virtual"
        attempt = self._start(member, root)
        path = f"{root}/{attempt}/announcements"
        err, _ = await service.ask_question(contest_id, 4, "Private question", "Not for Virtual.")
        self.assertIsNone(err)
        self.assertAPIReturnSuccess(admin.post(f"contests/{contest_id}/manage/announce", data={
            "reqtype": "add-announce", "subject": "An existing notice", "content": "Visible in Virtual.",
        }).text)
        unread = await service.get_unread_notification_cnt(contest_id, 4)

        page = member.get(path).text
        self.assertIn("An existing notice", page)
        self.assertNotIn("Private question", page)
        self.assertNotIn('id="ask"', page)
        self.assertEqual(await service.get_unread_notification_cnt(contest_id, 4), unread)
        self.assertAPIReturnValue(member.post(path, data={
            "reqtype": "ask", "subject": "No", "content": "No",
        }).text, ("Eacces", "Permission denied"))
        self.assertAPIReturnValue(outsider.get(path).text, ("Enoext", "Virtual attempt not found"))
        with BaseUrlSession() as guest:
            self.assertAPIReturnValue(guest.get(path).text, ("Eacces", "Permission denied"))

        async def subscribe(user):
            ws = await websocket_connect(HTTPRequest(
                "ws://localhost:5501/be/ws", headers={"Cookie": f"id={user.cookies.get('id')}"},
            ))
            self.addCleanup(ws.close)
            await ws.write_message(json.dumps({"type": "register", "data": "contestnewqasub"}))
            await ws.write_message(json.dumps({
                "type": "contestnewqasub_init",
                "data": json.dumps({"contest_id": contest_id, "virtual_session_id": attempt}),
            }))
            return ws

        ws = await subscribe(member)
        other_ws = await subscribe(outsider)
        await asyncio.sleep(0.1)
        for message in (
            {"contest_id": contest_id, "type": "reply", "ask_acct_id": 4},
            {"contest_id": contest_id + 1, "type": "add-announce"},
        ):
            await service.rs.publish("contestnewqasub", json.dumps(message))
        _, announces = await service.get_all_announce(contest_id)
        announce_url = f"contests/{contest_id}/manage/announce"
        for action, extra in (
            ("add-announce", {"subject": "Live notice", "content": "New."}),
            ("edit-announce", {"announce_id": announces[0]["announce_id"],
                               "subject": "Edited notice", "content": "Updated."}),
            ("popup-announce", {"announce_id": announces[0]["announce_id"]}),
        ):
            self.assertAPIReturnSuccess(admin.post(announce_url, data={"reqtype": action, **extra}).text)
            event = json.loads(await asyncio.wait_for(ws.read_message(), timeout=3))
            self.assertEqual(event["type"], "contestnewqasub")
            payload = json.loads(event["data"])
            self.assertEqual(payload["type"], action)
            if action == "popup-announce":
                self.assertEqual(payload["subject"], "Edited notice")
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(other_ws.read_message(), timeout=0.2)
        ws.close()
        other_ws.close()

        outsider_attempt = self._start(outsider, root)
        settings_url = f"contests/{contest_id}/manage/general"
        self.assertAPIReturnSuccess(admin.post(settings_url, data=self._general_settings(
            contest, is_public_scoreboard="false",
        )).text)
        reconnect = await websocket_connect(HTTPRequest(
            "ws://localhost:5501/be/ws", headers={"Cookie": f"id={outsider.cookies.get('id')}"},
        ))
        self.addCleanup(reconnect.close)
        await reconnect.write_message(json.dumps({"type": "register", "data": "contestnewqasub"}))
        await reconnect.write_message(json.dumps({
            "type": "contestnewqasub_init",
            "data": json.dumps({"contest_id": contest_id, "virtual_session_id": outsider_attempt}),
        }))
        await reconnect.write_message(json.dumps({"type": "ping", "data": ""}))
        self.assertEqual(json.loads(await asyncio.wait_for(reconnect.read_message(), timeout=3))["type"], "pong")
        self.assertAPIReturnSuccess(admin.post(settings_url, data=self._general_settings(contest)).text)
        self.assertAPIReturnSuccess(admin.post(announce_url, data={
            "reqtype": "popup-announce", "announce_id": announces[0]["announce_id"],
        }).text)
        announcement = json.loads(await asyncio.wait_for(reconnect.read_message(), timeout=3))
        self.assertEqual(json.loads(announcement["data"])["subject"], "Edited notice")
        reconnect.close()

        await self._end(attempt)
        self.assertIn("Edited notice", member.get(path).text)

    async def _submit_solution(self, user, path, *, params=None, pro_id=1):
        if params is None:
            params = {
                "reqtype": "submit", "pro_id": pro_id, "compiler_type": Compiler.PYTHON3,
                "code": Path("tests/static_file/code/toj3.ac.py").read_text(),
            }
        chal_id = None

        def submit():
            nonlocal chal_id
            res = user.post(path + "/submit", data=params)
            self.assertAPIReturnSuccess(res.text)
            chal_id = res.json()["data"]

        await asyncio.wait_for(self.wait_for_judge_finish(submit), timeout=15)
        err, chal = await ChalService.inst.get_chal(chal_id, with_result=True)
        self.assertIsNone(err)
        return chal

    async def _test_system_test(self, outsider, admin, member):
        service = ContestService.inst
        db = service.db
        pro_id = await db.fetchval("SELECT pg_sequence_last_value(pg_get_serial_sequence('problem', 'pro_id')) + 1")
        await self.upload_problem("toj3.tar.xz", "Virtual pretests", ProConst.STATUS_ONLINE, pro_id, admin)
        await db.execute("UPDATE problem SET tags = 'GCD' WHERE pro_id = $1", pro_id)
        await db.execute(
            "UPDATE testdata SET metadata = $2 WHERE pro_id = $1 AND id = 1",
            pro_id, json.dumps({"tags": ["system-test"]}),
        )
        contest = await self._contest(system_test=True, pro_id=pro_id)
        contest_path = f"contests/{contest.contest_id}"
        root = f"{contest_path}/virtual"
        denied = ("Eacces", "Permission denied")
        self.assertNotIn("Virtual Participation", admin.get(contest_path + "/info").text)
        self.assertNotIn('id="startVirtual"', admin.get(root).text)
        self.assertAPIReturnValue(admin.post(root, data={"reqtype": "start"}).text, denied)

        # An existing attempt stays readable after the player becomes a contest admin.
        old_attempt = f"{root}/{self._start(member, root)}"
        _, creator = await UserService.inst.info_acct(1)
        contest.user_list[4] = {"status": UserStatus.ADMIN}
        err, _ = await service.update_contest(creator, contest, userlist_updated=True)
        self.assertEqual(err, [])
        self.assertAPIReturnValue(member.post(root, data={"reqtype": "start"}).text, denied)
        self.assertAPIReturnValue(member.get(old_attempt + "/proset").text, denied)
        self._scores(member, old_attempt)

        session_id = self._start(outsider, root)
        path = f"{root}/{session_id}"
        chal = await self._submit_solution(outsider, path, pro_id=pro_id)
        self.assertEqual(chal.total_result.state, ChalConst.STATE_AC)
        self.assertEqual(chal.testdata_results[0].state, ChalConst.STATE_AC)
        self.assertEqual(chal.testdata_results[1].state, ChalConst.STATE_SKIPPED)
        tag = 'id="tags" value="GCD"'
        self.assertNotIn(tag, outsider.get(f"pro/{pro_id}").text)
        for ended in (False, True):
            if ended:
                await self._end(session_id)
            page = outsider.get(f"{path}/chal/{chal.chal_id}").text
            self.assertIn('id="testdata0"', page)
            self.assertNotIn('id="testdata1"', page)

        err, rank = await RankService.inst.get_pro_rank(pro_id, 0, 20)
        self.assertIsNone(err)
        self.assertEqual(rank, ([], 0))

        official = await self._submit_solution(admin, contest_path, pro_id=pro_id)
        self.assertIsNone(official.contest_session_id)
        self.assertEqual(official.testdata_results[1].state, ChalConst.STATE_AC)

        # Bulk rejudge must not pick up queued attempts or reset completed ones.
        pending_session = self._start(outsider, root)
        err, pending = await ChalService.inst.add_chal(
            pro_id, chal.acct_id, contest.contest_id, Compiler.PYTHON3, "pass", ProType.BATCH,
            contest_session_id=pending_session,
        )
        self.assertIsNone(err)
        await db.execute("UPDATE virtual_testdata_result SET state = $2 WHERE chal_id = $1 AND id = 0",
                         pending, ChalConst.STATE_AC)
        self.assertAPIReturnSuccess(admin.post("manage/pro", data={"reqtype": "rechal", "pro_id": pro_id}).text)
        _, pending_chal = await ChalService.inst.get_chal(pending, with_result=True)
        self.assertEqual(pending_chal.testdata_results[0].state, ChalConst.STATE_AC)

        def rejudge_all():
            res = admin.post("manage/pro", data={
                "reqtype": "rechalall", "pro_id": pro_id, "pwd": "ntoj-unittest-server-password",
            })
            self.assertAPIReturnSuccess(res.text)

        await asyncio.wait_for(self.wait_for_judge_finish(rejudge_all), timeout=15)
        res = admin.post(contest_path + "/submit", data={"reqtype": "rechal", "chal_id": chal.chal_id})
        self.assertAPIReturnValue(res.text, denied)
        _, pending_chal = await ChalService.inst.get_chal(pending, with_result=True)
        self.assertEqual(pending_chal.total_result.state, ChalConst.STATE_NOTSTARTED)
        self.assertEqual(pending_chal.testdata_results[0].state, ChalConst.STATE_AC)
        _, kept = await ChalService.inst.get_chal(chal.chal_id, with_result=True)
        self.assertEqual(kept.total_result.state, chal.total_result.state)
        self.assertEqual(kept.testdata_results[1].state, ChalConst.STATE_SKIPPED)

        await self._end(pending_session)
        self.assertAPIReturnSuccess(admin.post(contest_path + "/manage/general", data=self._general_settings(
            contest, enable_system_test="false",
        )).text)
        full_path = f"{root}/{self._start(outsider, root)}"
        full = await self._submit_solution(outsider, full_path, pro_id=pro_id)
        self.assertEqual(full.total_result.state, ChalConst.STATE_AC)
        self.assertEqual(full.testdata_results[1].state, ChalConst.STATE_AC)
        self.assertIn(tag, outsider.get(f"pro/{pro_id}").text)
        # Changing contest settings must not change the judging mode of old results.
        self.assertAPIReturnSuccess(admin.post(contest_path + "/manage/general", data=self._general_settings(
            contest, enable_system_test="true",
        )).text)
        self.assertIn(tag, outsider.get(f"pro/{pro_id}").text)

        _, pro = await ProService.inst.get_pro(pro_id, ProConst.PRO_STATUS_FULL)
        pro.config.testdatas.clear()
        for subtask in pro.config.subtask_configs.values():
            subtask.testdatas = []
        err, _ = await ProService.inst.update_pro_config(pro_id, pro.problem_type, pro.config)
        self.assertIsNone(err)
        _, after = await ChalService.inst.get_chal(chal.chal_id, with_result=True)
        self.assertEqual(after.total_result, kept.total_result)
        self.assertEqual(after.subtask_results, kept.subtask_results)
        self.assertEqual(after.testdata_results, kept.testdata_results)
        page = outsider.get(f"{path}/chal/{chal.chal_id}").text
        self.assertIn('id="testdata0"', page)
        self.assertNotIn('id="testdata1"', page)

    async def _test_access_and_cancel(self, outsider, member):
        service = ContestService.inst
        contest = await self._contest(flexible=True, public=False)
        root = f"contests/{contest.contest_id}/virtual"
        _, acct = await UserService.inst.info_acct(4)
        self.assertAPIReturnValue(
            outsider.post(root, data={"reqtype": "start"}).text,
            ("Eacces", "Permission denied"),
        )
        with BaseUrlSession() as guest:
            self.assertAPIReturnValue(guest.post(root, data={"reqtype": "start"}).text, ("Eacces", "Permission denied"))

        # Simultaneous starts of one contest select the same attempt.
        first, second = await asyncio.gather(
            service.start_virtual_session(contest.contest_id, acct),
            service.start_virtual_session(contest.contest_id, acct),
        )
        self.assertIsNone(first[0])
        self.assertEqual(first, second)
        session_id = first[1]
        path = f"{root}/{session_id}"
        session = await service.get_virtual_session(contest.contest_id, 4, session_id)
        self.assertEqual(session.duration, datetime.timedelta(hours=1))
        zone = ZoneInfo("America/New_York")
        err, _ = await UserService.inst.update_acct(acct, timezone=zone.key)
        self.assertIsNone(err)
        try:
            page = member.get(root).text
            self.assertIn("Attempt #", page)
            for timestamp in (session.start_time, session.end_time):
                self.assertIn(timestamp.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S"), page)
        finally:
            await UserService.inst.update_acct(acct, timezone=acct.timezone)
        rows = self._scores(member, path)
        self.assertEqual([(r["acct_id"], r["is_virtual"]) for r in rows], [(4, True)])
        self.assertAPIReturnSuccess(member.post(path, data={"reqtype": "cancel"}).text)
        self.assertIsNone(await service.get_virtual_session(contest.contest_id, 4, session_id))
        self.assertNotEqual(session_id, self._start(member, root))

    async def _test_attempts_and_scoreboard(self, outsider, member):
        service = ContestService.inst
        contest = await self._contest()
        contest_id = contest.contest_id
        root = f"contests/{contest_id}/virtual"
        _, admin = await UserService.inst.info_acct(1)
        original_end = contest.contest_end
        contest.contest_end = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        await service.update_contest(admin, contest)
        self.assertAPIReturnValue(
            outsider.post(root, data={"reqtype": "start"}).text,
            ("Etime", "The official contest has not ended"),
        )
        contest.contest_end = original_end
        contest.allow_virtual = False
        await service.update_contest(admin, contest)
        self.assertAPIReturnValue(outsider.post(root, data={"reqtype": "start"}).text, ("Eacces", "Permission denied"))
        contest.allow_virtual = True
        await service.update_contest(admin, contest)
        first = self._start(outsider, root)
        path = f"{root}/{first}"
        self.assertEqual(first, self._start(outsider, root))
        session = await service.get_virtual_session(contest_id, 2, first)
        self.assertEqual(session.duration, contest.contest_end - contest.contest_start)
        self.assertIs(session.session_type, ContestSessionType.VIRTUAL)
        _, stored = await service.get_contest(contest_id)
        self.assertNotIn(2, stored.user_list)

        self.assertAPIReturnValue(member.get(path + "/proset").text, ("Enoext", "Virtual attempt not found"))
        self.assertIn("Submit", outsider.get(path + "/pro/1").text)
        statement_url = f"http://localhost:5501/{path}/pro/1/cont.html"
        statement = outsider.get("", full_url=statement_url)
        self.assertEqual(statement.status_code, 200)
        self.assertEqual(statement.headers["Cache-Control"], "private, no-store")
        self.assertIn(f"/{path}/pro/1/", outsider.get(path + "/proset").text)
        self.assertIn(f"/be/{path}/submit", outsider.get(path + "/submit/1").text)

        err, historical = await ChalService.inst.add_chal(
            1, 4, contest_id, Compiler.PYTHON3, "pass", ProType.BATCH,
        )
        self.assertIsNone(err)
        await service.db.execute("UPDATE challenge SET timestamp = $2 WHERE chal_id = $1",
                                 historical, contest.contest_start + datetime.timedelta(minutes=30))
        await service.db.execute("UPDATE total_result SET state = $2 WHERE chal_id = $1", historical, ChalConst.STATE_AC)
        self.assertFalse(next(r for r in self._scores(outsider, path) if r["acct_id"] == 4)["scores"])

        # Move this attempt forward in elapsed time without waiting half an hour.
        await service.db.execute(
            """UPDATE contest_sessions SET start_time = start_time - INTERVAL '40 minutes',
                      end_time = end_time - INTERVAL '40 minutes' WHERE session_id = $1""", first,
        )
        historical_row = next(r for r in self._scores(outsider, path) if r["acct_id"] == 4)
        self.assertEqual(historical_row["scores"]["1"]["chal_id"], historical)
        before_result = self._scores(outsider, path, session.start_time - datetime.timedelta(minutes=11))
        self.assertFalse(next(r for r in before_result if r["acct_id"] == 4)["scores"])
        official_before = self._scores(outsider, f"contests/{contest_id}")

        code = Path("tests/static_file/code/toj3.ac.py").read_text()
        params = {"reqtype": "submit", "pro_id": 1, "code": code, "compiler_type": Compiler.PYTHON3}
        chal = await self._submit_solution(outsider, path, params=params)
        chal_id = chal.chal_id
        self.assertEqual(chal.contest_session_id, first)
        self.assertEqual(chal.total_result.state, ChalConst.STATE_AC)
        self.assertTrue(all(result.state == ChalConst.STATE_AC for result in chal.testdata_results.values()))
        await service.db.execute(
            """UPDATE challenge
               SET timestamp = (SELECT start_time FROM contest_sessions WHERE session_id = $2) + INTERVAL '6 seconds'
               WHERE chal_id = $1""", chal_id, first,
        )
        self.assertEqual(self._scores(outsider, f"contests/{contest_id}"), official_before)
        own_row = next(r for r in self._scores(outsider, path) if r.get("is_virtual"))
        own_score = own_row["scores"]["1"]
        self.assertEqual(own_score["chal_id"], chal_id)
        self.assertEqual(own_score["timestamp"], "0:06")
        self.assertEqual(own_row["total_score"], 0)
        self.assertIs(own_score["is_ac"], True)
        self.assertIn(f"/{path}/chal/{chal_id}/", outsider.get(path + "/chal").text)
        self.assertNotIn(f"/chal/{chal_id}/", outsider.get(f"contests/{contest_id}/chal").text)
        self.assertIn("Challenge", outsider.get(f"{path}/chal/{chal_id}").text)
        self.assertAPIReturnValue(member.post("code", data={"chal_id": chal_id}).text, ("Eacces", "Permission denied"))
        with AccountContext("admin@test", "testtest") as admin_session:
            self.assertIn("Permission denied", admin_session.get("chal/diff", params={
                "before": chal_id, "after": historical,
            }).text)
        self.assertAPIReturnValue(outsider.post(path, data={"reqtype": "cancel"}).text,
                                  ("Eacces", "An attempt with challenges cannot be cancelled"))

        await self._end(first)
        self.assertAPIReturnValue(outsider.post(path + "/submit", data=params).text, ("Eacces", "Permission denied"))
        self.assertAPIReturnValue(outsider.get(path + "/pro/1").text, ("Eacces", "Permission denied"))
        self.assertEqual(outsider.get("", full_url=statement_url).status_code, 403)
        second = self._start(outsider, root)
        self.assertNotEqual(first, second)
        second_rows = self._scores(outsider, f"{root}/{second}")
        self.assertFalse(next(r for r in second_rows if r.get("is_current_attempt"))["scores"])
        self.assertIn(first, [r.get("virtual_session_id") for r in second_rows])
        res = outsider.get(f"{root}/{second}/chal/{chal_id}")
        self.assertAPIReturnValue(res.text, ("Enoext", "Challenge not found"))
        self.assertIn(f"Attempt #{first}", outsider.get(root).text)

        await self._test_scoreboard_visibility(contest, member, outsider, first, chal_id)

    async def _test_scoreboard_visibility(self, contest, member, outsider, attempt, chal_id):
        root = f"contests/{contest.contest_id}"
        member_attempt = self._start(member, root + "/virtual")
        denied = ("Eacces", "Permission denied")
        self.assertAPIReturnSuccess(outsider.post("code", data={"chal_id": chal_id}).text)

        async def expect_refresh(ws):
            event = json.loads(await asyncio.wait_for(ws.read_message(), timeout=3))
            self.assertEqual(event, {"type": "contestnewchalsub", "data": str(contest.contest_id)})

        async def subscribe(user, session_id):
            ws = await websocket_connect(HTTPRequest(
                "ws://localhost:5501/be/ws", headers={"Cookie": f"id={user.cookies.get('id')}"},
            ))
            self.addCleanup(ws.close)
            await ws.write_message(json.dumps({"type": "register", "data": "contestnewchalsub"}))
            await ws.write_message(json.dumps({
                "type": "contestnewchalsub_init",
                "data": {"contest_id": contest.contest_id, "virtual_session_id": session_id, "purpose": "scoreboard"},
            }))
            await expect_refresh(ws)
            return ws

        outsider_ws = await subscribe(outsider, attempt)
        member_ws = await subscribe(member, member_attempt)
        with AccountContext("admin@test", "testtest") as admin:
            for public in (False, True):
                self.assertAPIReturnSuccess(admin.post(root + "/manage/general", data=self._general_settings(
                    contest, is_public_scoreboard=str(public).lower(),
                )).text)
                await expect_refresh(outsider_ws)
                await expect_refresh(member_ws)
                scores = outsider.post(f"{root}/virtual/{attempt}/scoreboard").text
                source = outsider.post("code", data={"chal_id": chal_id}).text
                diff = outsider.get("chal/diff", params={"before": chal_id, "after": chal_id}).text
                if public:
                    self.assertAPIReturnSuccess(scores)
                    self.assertAPIReturnSuccess(source)
                    self.assertNotIn("Permission denied", diff)
                else:
                    self.assertAPIReturnValue(scores, denied)
                    self.assertAPIReturnValue(source, denied)
                    self.assertIn("Permission denied", diff)
                    rows = self._scores(member, f"{root}/virtual/{member_attempt}")
                    self.assertTrue(rows)
                    self.assertTrue(all(row["acct_id"] == 4 for row in rows))
                    _, creator = await UserService.inst.info_acct(1)
                    contest.desc_after_contest = "Stale edit"
                    errors, _ = await ContestService.inst.update_contest(creator, contest)
                    self.assertEqual(errors[0][0], "Econf")

                    outsider_ws.close()
                    outsider_ws = await subscribe(outsider, attempt)
                    self.assertAPIReturnValue(outsider.post(f"{root}/virtual/{attempt}/scoreboard").text, denied)
                    self.assertAPIReturnSuccess(admin.post(root + "/manage/acct", data={
                        "reqtype": "remove", "acct_id": 4, "type": "normal",
                    }).text)
                    await expect_refresh(member_ws)
                    self.assertAPIReturnValue(member.post(f"{root}/virtual/{member_attempt}/scoreboard").text, denied)
        outsider_ws.close()
        member_ws.close()

    async def _test_multiple_attempts(self, outsider, member):
        service = ContestService.inst
        contest = await self._contest()
        contest_id = contest.contest_id
        official_path = f"contests/{contest_id}"
        root = f"{official_path}/virtual"
        _, admin = await UserService.inst.info_acct(1)
        contest.user_list[2] = {"status": UserStatus.APPROVED}
        contest.pro_list[10] = contest.pro_list[1].copy()
        errors, _ = await service.update_contest(admin, contest, prolist_updated=True, userlist_updated=True)
        self.assertEqual(errors, [])

        first = self._start(outsider, root)
        await self._end(first)
        current = self._start(outsider, root)
        peer = self._start(member, root)
        now = datetime.datetime.now(datetime.UTC)
        start = now - datetime.timedelta(minutes=4)
        await service.db.execute(
            "UPDATE contest_sessions SET start_time = $2 WHERE session_id = ANY($1::bigint[])",
            [current, peer], start,
        )

        async def result(acct_id, pro_id, state, when, session_id=None):
            chal_id = await service.db.fetchval(
                """INSERT INTO challenge (contest_id, acct_id, pro_id, compiler_type, timestamp, contest_session_id)
                   VALUES ($1, $2, $3, $4, $5, $6) RETURNING chal_id""",
                contest_id, acct_id, pro_id, Compiler.PYTHON3, when, session_id,
            )
            await service.db.execute(
                "INSERT INTO total_result (chal_id, state, rate, time, memory) VALUES ($1, $2, $3, 0, 0)",
                chal_id, state, 100 if state == ChalConst.STATE_AC else 0,
            )
            table = "virtual_subtask_result" if session_id is not None else "subtask_result"
            await service.db.execute(
                f"""INSERT INTO {table} (chal_id, pro_id, subtask_id, state, rate)
                   SELECT $1, pro_id, subtask_id, $3, CASE WHEN $4::boolean THEN rate ELSE 0 END
                   FROM subtask_config WHERE pro_id = $2""",
                chal_id, pro_id, state, state == ChalConst.STATE_AC,
            )
            return chal_id

        first_session = await service.get_virtual_session(contest_id, 2, first)
        original = await result(2, 10, ChalConst.STATE_AC, contest.contest_start + datetime.timedelta(seconds=20))
        previous = await result(2, 1, ChalConst.STATE_AC, first_session.start_time + datetime.timedelta(minutes=2), first)
        latest = await result(2, 1, ChalConst.STATE_WA, start + datetime.timedelta(seconds=6), current)
        other = await result(4, 10, ChalConst.STATE_AC, start + datetime.timedelta(minutes=3), peer)
        path = f"{root}/{current}"
        self.assertEqual(outsider.post(path + "/scoreboard").headers["X-Scoreboard-Layout"], "1:1,10")
        rows = self._scores(outsider, path)
        official = next(row for row in rows if row["acct_id"] == 2 and not row.get("is_virtual"))
        attempts = {row["virtual_session_id"]: row for row in rows if row.get("is_virtual")}
        self.assertEqual(set(attempts), {first, current, peer})
        self.assertEqual(official["scores"]["10"]["chal_id"], original)
        self.assertEqual(attempts[first]["scores"]["1"]["chal_id"], previous)
        self.assertEqual(attempts[current]["scores"]["1"]["chal_id"], latest)
        self.assertIs(attempts[current]["scores"]["1"]["is_ac"], False)
        self.assertEqual(attempts[peer]["scores"]["10"]["chal_id"], other)
        self.assertTrue(attempts[current]["is_current_attempt"])
        self.assertTrue(attempts[first]["is_own_attempt"])
        self.assertFalse(attempts[peer]["is_own_attempt"])
        self.assertAPIReturnValue(outsider.get(f"{root}/{peer}/chal/{other}").text,
                                  ("Enoext", "Virtual attempt not found"))

        before = self._scores(outsider, path, start + datetime.timedelta(minutes=1))
        self.assertFalse(next(row for row in before if row.get("virtual_session_id") == first)["scores"])
        self.assertNotIn(peer, [row.get("virtual_session_id") for row in before])
        self.assertFalse(any(row.get("is_virtual") for row in self._scores(outsider, official_path)))

        contest.is_public_scoreboard = False
        errors, _ = await service.update_contest(admin, contest)
        self.assertEqual(errors, [])
        private = self._scores(outsider, path)
        self.assertEqual({row.get("virtual_session_id") for row in private}, {None, first, current})
        self.assertTrue(all(row["acct_id"] == 2 for row in private))
        self.assertEqual(next(row for row in private if not row.get("is_virtual"))["scores"]["10"]["chal_id"], original)
        contest.contest_mode = ContestMode.IOI
        contest.pro_list[1]["score_type"] = ProblemScoreType.IOI2017
        contest.pro_list[10]["score_type"] = ProblemScoreType.IOI2013
        contest.is_public_scoreboard = True
        errors, _ = await service.update_contest(admin, contest, prolist_updated=True)
        self.assertEqual(errors, [])
        self.assertEqual(outsider.post(path + "/scoreboard").headers["X-Scoreboard-Layout"], "0:1,10")
        self.assertIn('layout !== "0:1,10"', outsider.get(path + "/scoreboard").text)
        ioi = {row["virtual_session_id"]: row for row in self._scores(outsider, path) if row.get("is_virtual")}
        self.assertEqual(ioi[first]["scores"]["1"]["chal_id"], previous)
        self.assertGreater(ioi[first]["total_score"], 0)
        self.assertEqual(ioi[current]["scores"]["1"]["chal_id"], latest)
        self.assertEqual(ioi[current]["total_score"], 0)
        self.assertEqual(ioi[peer]["scores"]["10"]["chal_id"], other)

        # A peer is not visible on either IOI ruleset until a verdict exists in the replay window.
        for pro_id in (1, 10):
            await service.db.execute("DELETE FROM total_result WHERE chal_id = $1", other)
            await service.db.execute("DELETE FROM virtual_subtask_result WHERE chal_id = $1", other)
            other = await result(4, pro_id, ChalConst.STATE_NOTSTARTED, start + datetime.timedelta(minutes=3), peer)
            for state in (ChalConst.STATE_NOTSTARTED, ChalConst.STATE_JUDGE, ChalConst.STATE_WA):
                await service.db.execute("UPDATE total_result SET state = $2 WHERE chal_id = $1", other, state)
                visible = {row.get("virtual_session_id"): row for row in self._scores(outsider, path)}
                self.assertIn(current, visible)
                if state != ChalConst.STATE_WA:
                    self.assertNotIn(peer, visible)
                else:
                    self.assertEqual(visible[peer]["total_score"], 0)
                    self.assertEqual(visible[peer]["scores"][str(pro_id)]["chal_id"], other)
                    earlier = self._scores(outsider, path, start + datetime.timedelta(minutes=2))
                    self.assertNotIn(peer, [row.get("virtual_session_id") for row in earlier])

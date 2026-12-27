import decimal
import json
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass

from services.contest_session import ContestSessionType
from services.pro import BaseConfig, CheckerType, Limit, ProblemConfig, SummaryType

logger = logging.getLogger("tornado.application")


@dataclass(slots=True)
class ProgramConfig(BaseConfig):
    chalmeta: str
    userprog_compile_args: str
    checker_type: CheckerType
    checker_compiler: int | None
    checker_compile_args: str
    summary_type: SummaryType
    summary_compiler: int | None
    summary_compile_args: str
    has_grader: bool
    allow_compilers: set[int]


def build_program_limits(
    raw_limits: dict, allow_compilers: set[int]
) -> dict[str, Limit]:
    """Validate compiler limits shared by Batch and Communication problems."""
    from services.chal import Compiler

    if not isinstance(raw_limits, dict):
        raise ValueError("Invalid limit config")
    allowed = allow_compilers.copy()
    allowed.add("default")
    limits: dict[str, Limit] = {}
    for compiler_type, raw_limit in raw_limits.items():
        limit_key = "default"
        if compiler_type != "default":
            try:
                compiler_type = Compiler(int(compiler_type))
            except (TypeError, ValueError):
                continue
            limit_key = str(int(compiler_type))
        if compiler_type not in allowed:
            continue
        try:
            limits[limit_key] = Limit(
                max(int(raw_limit["time"]), 0),
                max(int(raw_limit["memory"]), 0),
                max(int(raw_limit["output"]), 0),
            )
        except (TypeError, ValueError, KeyError):
            continue

    if "default" not in limits:
        raise ValueError("Missing default limit config")
    return limits


def get_submission_filenames(spec, spec_config, source_ext: str) -> list[str]:
    resolver = getattr(spec, "get_submission_filenames", None)
    if resolver is None:
        return [f"main.{source_ext}"]
    filenames = resolver(spec_config, source_ext)
    if not filenames or len(filenames) != len(set(filenames)):
        raise ValueError("Invalid submission filenames")
    return filenames


def get_submission_files(code, filenames: list[str]) -> list[tuple[str, str]]:
    if isinstance(code, str) and len(filenames) == 1:
        return [(filenames[0], code)]
    if not isinstance(code, dict) or set(code) != set(filenames):
        raise ValueError("Submitted source files do not match submission_format")
    if any(not isinstance(content, str) for content in code.values()):
        raise ValueError("Submitted source files must contain text")
    return [(filename, code[filename]) for filename in filenames]


def rename_submission_files(
    chal_id: int,
    old_filenames: list[str],
    new_filenames: list[str],
    *,
    dry_run: bool = False,
) -> list[tuple[str, str]]:
    """Rename existing submitted sources to match the current problem setting."""
    requested_renames = [
        (old_name, new_name)
        for old_name, new_name in zip(old_filenames, new_filenames)
        if old_name != new_name
    ]
    renames = [
        (old_name, new_name)
        for old_name, new_name in requested_renames
        if os.path.isfile(f"code/{chal_id}/{old_name}")
    ]
    if not renames:
        return []

    sources = {old_name for old_name, _ in renames}
    for _, new_name in renames:
        target = f"code/{chal_id}/{new_name}"
        if os.path.exists(target) and new_name not in sources:
            raise FileExistsError(f"Submitted source already exists: {new_name}")

    rename_plan = [
        (
            old_name,
            new_name,
            f"code/{chal_id}/.submission-{index}.rename",
        )
        for index, (old_name, new_name) in enumerate(renames)
    ]
    if any(os.path.exists(temporary) for _, _, temporary in rename_plan):
        raise FileExistsError("Submission rename temporary file already exists")
    if dry_run:
        return renames

    staged = []
    finalized = []
    try:
        for old_name, new_name, temporary in rename_plan:
            source = f"code/{chal_id}/{old_name}"
            os.rename(source, temporary)
            staged.append((old_name, new_name, temporary))

        for item in staged:
            _, new_name, temporary = item
            os.rename(temporary, f"code/{chal_id}/{new_name}")
            finalized.append(item)
    except OSError:
        for old_name, new_name, temporary in finalized:
            target = f"code/{chal_id}/{new_name}"
            if os.path.exists(target):
                os.rename(target, temporary)
        for old_name, _, temporary in staged:
            if os.path.exists(temporary):
                os.rename(temporary, f"code/{chal_id}/{old_name}")
        raise
    return renames


@asynccontextmanager
async def program_config_transaction(con, pro_id, problem_type, config):
    """Keep source renames reversible until the configuration transaction commits."""
    from services.chal import COMPILER_INFOS
    from services.pro import ProType
    from services.prospec.communication import normalize_submission_format

    completed = []
    try:
        async with con.transaction():
            plans = []
            if problem_type == ProType.COMMUNICATION:
                row = await con.fetchrow(
                    'SELECT problem_type, config FROM problem WHERE pro_id = $1 FOR UPDATE',
                    pro_id,
                )
                if row and row['problem_type'] == int(ProType.COMMUNICATION):
                    old_config = json.loads(row['config'])
                    old_format = normalize_submission_format(old_config.get('submission_format', ('main.%l',)))
                    new_format = normalize_submission_format(config.spec_config.submission_format)
                    if old_format != new_format:
                        challenges = await con.fetch(
                            'SELECT chal_id, compiler_type FROM challenge WHERE pro_id = $1',
                            pro_id,
                        )
                        for challenge in challenges:
                            ext = COMPILER_INFOS[challenge['compiler_type']].source_ext
                            pairs = rename_submission_files(
                                challenge['chal_id'],
                                [name.replace('%l', ext) for name in old_format],
                                [name.replace('%l', ext) for name in new_format],
                                dry_run=True,
                            )
                            if pairs:
                                plans.append((challenge['chal_id'], pairs))
            for chal_id, pairs in plans:
                rename_submission_files(chal_id, [a for a, _ in pairs], [b for _, b in pairs])
                completed.append((chal_id, pairs))
            yield
    except BaseException:
        for chal_id, pairs in reversed(completed):
            try:
                rename_submission_files(chal_id, [b for _, b in pairs], [a for a, _ in pairs])
            except OSError:
                logger.exception('Failed to restore source filenames for challenge %s', chal_id)
        raise


def _judge_plan(config: ProblemConfig, include_system_test: bool):
    """Select runnable subtasks and the result rows that must not be judged."""
    from services.chal import ChalConst

    subtasks = {}
    skipped_testdatas = set()
    excluded_subtasks = {}
    for subtask_id, config_item in config.subtask_configs.items():
        testdatas = []
        for testdata in config_item.testdatas:
            if include_system_test or not (config_item.is_system_test() or testdata.is_system_test()):
                testdatas.append(testdata.testdata_id)
            else:
                skipped_testdatas.add(testdata.testdata_id)

        if not include_system_test and not testdatas:
            excluded_subtasks[subtask_id] = ChalConst.STATE_SKIPPED
            continue
        subtasks[subtask_id] = {
            "id": subtask_id,
            "score": config_item.rate,
            "testdatas": testdatas,
            "dependency_subtasks": list(config_item.dependency_subtasks),
        }

    if not include_system_test:
        # Check dependencies against the complete set, not against an iteration prefix.
        while invalid := [
            key for key, subtask in subtasks.items()
            if any(dep not in subtasks for dep in subtask["dependency_subtasks"])
        ]:
            for key in invalid:
                skipped_testdatas.update(subtasks.pop(key)["testdatas"])
                excluded_subtasks[key] = ChalConst.STATE_JE

    runnable_testdatas = {td for subtask in subtasks.values() for td in subtask["testdatas"]}
    return list(subtasks.values()), runnable_testdatas, skipped_testdatas - runnable_testdatas, excluded_subtasks


async def emit_program_chal(
    spec,
    db,
    rs,
    chal_id: int,
    pro_id: int,
    acct_id: int,
    contest_id: int,
    compiler_type: int,
    config: ProblemConfig,
    priority: int,
    skip_nonac: bool = False,
    include_system_test: bool = True,
    *,
    contest_session_id: int | None = None,
) -> tuple[None, None] | tuple[tuple[str, str], None]:
    """Emit a compiled-program challenge to the judge server."""
    from services.chal import ChalConst, COMPILER_INFOS, MessageType
    from services.judge import JudgeServerClusterService

    assert ChalConst.NORMAL_PRI <= priority <= ChalConst.NORMAL_REJUDGE_PRI
    assert isinstance(config.spec_config, spec.config_type)

    chal_id = int(chal_id)
    pro_id = int(pro_id)
    spec_config = config.spec_config

    limits = config.limits
    limit = limits.get(str(compiler_type), limits['default'])
    subtasks, need_judge_testdatas, skipped_testdatas, excluded_subtasks = _judge_plan(config, include_system_test)
    virtual = contest_session_id is not None
    subtask_table = "virtual_subtask_result" if virtual else "subtask_result"
    testdata_table = "virtual_testdata_result" if virtual else "testdata_result"

    try:
        async with db.acquire() as con:
            async with con.transaction():
                if virtual and include_system_test:
                    await con.execute("UPDATE challenge SET virtual_full_test = true WHERE chal_id = $1", chal_id)
                await con.execute('UPDATE total_result SET state = $1 WHERE chal_id = $2;', ChalConst.STATE_JUDGE, chal_id)
                await con.execute(f'UPDATE {subtask_table} SET state = $1 WHERE chal_id = $2;', ChalConst.STATE_JUDGE, chal_id)

                for state in (ChalConst.STATE_SKIPPED, ChalConst.STATE_JE):
                    ids = [sid for sid, result in excluded_subtasks.items() if result == state]
                    if ids:
                        await con.execute(
                            f"""UPDATE {subtask_table} SET state = $1, time = 0, memory = 0, rate = 0
                               WHERE chal_id = $2 AND subtask_id = ANY($3)""",
                            state, chal_id, ids,
                        )
                if skipped_testdatas:
                    await con.execute(
                        f"""UPDATE {testdata_table}
                           SET state = $1, time = 0, memory = 0, message = '', message_type = $2
                           WHERE chal_id = $3 AND id = ANY($4)""",
                        ChalConst.STATE_SKIPPED, MessageType.NONE, chal_id, list(skipped_testdatas),
                    )

                await con.execute(f'UPDATE {testdata_table} SET state = $1 WHERE chal_id = $2 AND id = ANY($3);',
                                ChalConst.STATE_JUDGE, chal_id, list(need_judge_testdatas))
    except Exception as e:
        logger.error(f"Failed to update results for chal {chal_id}: {e} when emit_chal", exc_info=True)
        return ('Eunk', 'Unknown error'), None

    assert isinstance(config.spec_config, spec.config_type)
    testdatas = []
    for testdata_id in need_judge_testdatas:
        testdata = config.testdatas[testdata_id]
        testdatas.append(spec.build_judge_testdata(testdata))

    source_ext = COMPILER_INFOS[compiler_type].source_ext
    filenames = get_submission_filenames(spec, spec_config, source_ext)

    if any(not os.path.isfile(f"code/{chal_id}/{filename}") for filename in filenames):
        from services.chal import TotalResult, SubtaskResult, TestdataResult, ChalService, MessageType

        await ChalService.inst.update_total_result(
            chal_id,
            TotalResult(ChalConst.STATE_ERR, 0, 0, decimal.Decimal(), "", MessageType.NONE)
        )

        for subtask_id in config.subtask_configs:
            await ChalService.inst.update_subtask_result(
                chal_id,
                SubtaskResult(subtask_id, ChalConst.STATE_ERR, 0, 0, decimal.Decimal()), virtual=virtual,
            )

        for testdata_id in need_judge_testdatas:
            await ChalService.inst.update_testdata_result(
                chal_id,
                TestdataResult(testdata_id, ChalConst.STATE_ERR, 0, 0, "", MessageType.NONE), virtual=virtual,
            )

        return None, None

    code_paths = [
        {"path": f"{chal_id}/{filename}", "name": filename}
        for filename in filenames
    ]
    checker_config = {}
    if spec.requires_checker:
        checker_config = {
            'checker_type': spec_config.checker_type,
            'checker_compiler': spec_config.checker_compiler,
            'checker_compile_args': spec_config.checker_compile_args,
        }
    await JudgeServerClusterService.inst.send(
        {
            **spec.build_judge_type_config(spec_config),
            **checker_config,
            'acct_id': acct_id,
            'pro_id': pro_id,
            'contest_id': contest_id,
            'chal_id': chal_id,

            'res_path': f'{pro_id}/res',
            # Keep code_path for compatibility with older judge workers.
            'code_path': code_paths[0]["path"],
            'code_paths': code_paths,

            'subtasks': subtasks,
            'testdatas': testdatas,

            'limit': {
                'output': limit.output * 1024,  # kib to bytes
                'time': limit.time * 10 ** 6,  # ms to ns
                'memory': limit.memory * 1024,  # kib to bytes
            },

            'has_grader': spec_config.has_grader,
            'userprog_compiler': compiler_type,
            'userprog_compile_args': spec_config.userprog_compile_args,

            'summary_type': spec_config.summary_type,
            'summary_compiler': spec_config.summary_compiler,
            'summary_compile_args': spec_config.summary_compile_args,

            'priority': priority,
            'skip_nonac': skip_nonac,
        },
        pro_id,
        contest_id,
        **({"contest_session_id": contest_session_id} if contest_session_id is not None else {}),
    )
    await rs.hdel('rate', str(acct_id))

    return None, None


async def add_program_chal(
    spec,
    db,
    rs,
    pro_id: int,
    acct_id: int,
    contest_id: int,
    compiler_type: int,
    code: str | dict[str, str],
    config: ProblemConfig,
    *,
    contest_session_id: int | None = None,
) -> tuple[None, int] | tuple[tuple[str, str], None]:
    """Add a compiled-program challenge."""
    from services.chal import COMPILER_INFOS

    pro_id = int(pro_id)
    acct_id = int(acct_id)

    assert isinstance(config.spec_config, spec.config_type)
    source_ext = COMPILER_INFOS[compiler_type].source_ext
    try:
        filenames = get_submission_filenames(spec, config.spec_config, source_ext)
        submission_files = get_submission_files(code, filenames)
    except (TypeError, ValueError):
        return ('Eparam', 'Invalid submitted source files'), None

    try:
        async with db.acquire() as con:
            async with con.transaction():
                if contest_session_id is not None:
                    session = await con.fetchrow(
                        """SELECT start_time, end_time FROM contest_sessions
                           WHERE session_id = $1 AND contest_id = $2 AND acct_id = $3
                             AND session_type = $4 FOR UPDATE""",
                        contest_session_id, contest_id, acct_id, ContestSessionType.VIRTUAL,
                    )
                    now = await con.fetchval("SELECT statement_timestamp()")
                    if session is None or not session["start_time"] <= now < session["end_time"]:
                        return ('Etime', 'Virtual attempt is not running'), None
                    result = await con.fetch(
                        """INSERT INTO challenge (pro_id, acct_id, compiler_type, contest_id, contest_session_id, timestamp)
                           VALUES ($1, $2, $3, $4, $5, $6) RETURNING chal_id""",
                        pro_id, acct_id, compiler_type, contest_id, contest_session_id, now,
                    )
                else:
                    result = await con.fetch(
                        '''
                            INSERT INTO "challenge" ("pro_id", "acct_id", "compiler_type", "contest_id")
                            VALUES ($1, $2, $3, $4) RETURNING "chal_id";
                        ''',
                        pro_id,
                        acct_id,
                        compiler_type,
                        contest_id,
                    )
                if len(result) != 1:
                    return ('Eunk', 'Unknown error'), None
                result = result[0]
                chal_id = result['chal_id']

                need_judge_testdatas = set()
                insert_subtask_values = []
                for subtask_id, subtask in config.subtask_configs.items():
                    insert_subtask_values.append((chal_id, pro_id, subtask_id))
                    need_judge_testdatas.update(testdata.testdata_id for testdata in subtask.testdatas)

                insert_testdata_values = []
                for testdata_id in need_judge_testdatas:
                    insert_testdata_values.append((chal_id, pro_id, testdata_id))

                await con.execute('INSERT INTO total_result (chal_id) VALUES ($1)', chal_id)
                subtask_table = "virtual_subtask_result" if contest_session_id is not None else "subtask_result"
                await con.executemany(f'INSERT INTO {subtask_table} (chal_id, pro_id, subtask_id) VALUES ($1, $2, $3);', insert_subtask_values)
                if contest_session_id is not None:
                    subtask_ids = {testdata_id: [] for testdata_id in need_judge_testdatas}
                    for subtask in config.subtask_configs.values():
                        for testdata_id in {td.testdata_id for td in subtask.testdatas}:
                            subtask_ids[testdata_id].append(subtask.subtask_id)
                    await con.executemany(
                        """INSERT INTO virtual_testdata_result (chal_id, pro_id, id, system_test, subtask_ids)
                           VALUES ($1, $2, $3, $4, $5)""",
                        [(chal_id, pro_id, testdata_id, config.testdatas[testdata_id].is_system_test(),
                          subtask_ids[testdata_id]) for testdata_id in need_judge_testdatas],
                    )
                else:
                    await con.executemany(
                        'INSERT INTO testdata_result (chal_id, pro_id, id) VALUES ($1, $2, $3);',
                        insert_testdata_values,
                    )

                try:
                    os.mkdir(f'code/{chal_id}')
                except FileExistsError:
                    logger.error(f"Directory code/{chal_id} already exists when adding chal {chal_id}")
                    raise
                except OSError as e:
                    logger.error(f"Failed to create directory code/{chal_id} for chal {chal_id}: {e}", exc_info=True)
                    raise

                try:
                    for filename, content in submission_files:
                        with open(f"code/{chal_id}/{filename}", 'wb') as code_f:
                            code_f.write(content.encode('utf-8'))
                except OSError as e:
                    try:
                        for filename, _ in submission_files:
                            try:
                                os.unlink(f"code/{chal_id}/{filename}")
                            except FileNotFoundError:
                                pass
                        os.rmdir(f'code/{chal_id}')
                    except OSError:
                        pass
                    logger.error(f"Failed to write code file for chal {chal_id}: {e}", exc_info=True)
                    raise
    except Exception as e:
        logger.error(f"Failed to add chal for pro_id {pro_id}, acct_id {acct_id}, contest_id {contest_id}: {e}", exc_info=True)
        return ('Eunk', 'Unknown error'), None

    return None, chal_id

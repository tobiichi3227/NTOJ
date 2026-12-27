from handlers.chal import ChalListHandler, ChalHandler
from handlers.contests.contests import ContestInfoHandler, ContestListHandler, ContestVirtualHandler
from handlers.contests.manage.url import get_contests_manage_url
from handlers.contests.proset import ContestProsetHandler
from handlers.contests.reg import ContestRegHandler
from handlers.contests.scoreboard import ContestScoreboardHandler
from handlers.contests.qa import ContestQAHandler
from handlers.pro import ProHandler, ProStaticHandler
from handlers.submit import SubmitHandler


def get_contests_url(db, rs, pool):
    args = {
        'db': db,
        'rs': rs,
    }
    contest = r'/contests/\d+'
    virtual = contest + r'/virtual'
    attempt = virtual + r'/\d+'
    contest_or_attempt = rf'{contest}(?:/virtual/\d+)?'
    page = '/be' + contest_or_attempt

    return [
        (r'/be/contests', ContestListHandler, args),
        ('/be' + contest, ContestInfoHandler, args),
        ('/be' + contest + '/info', ContestInfoHandler, args),
        ('/be' + virtual, ContestVirtualHandler, args),
        ('/be' + attempt, ContestVirtualHandler, args),
        (contest_or_attempt + r'/pro/(\d+)/(.+)', ProStaticHandler, {**args, 'path': 'problem'}),
        (page + r'/pro/(\d+)', ProHandler, args),
        (page + '/proset', ContestProsetHandler, args),
        (page + '/chal', ChalListHandler, args),
        (page + r'/chal/(\d+)', ChalHandler, args),
        (page + r'/submit/(\d+)', SubmitHandler, args),
        (page + '/submit', SubmitHandler, args),
        (page + '/scoreboard', ContestScoreboardHandler, args),
        ('/be' + attempt + '/announcements', ContestQAHandler, args),
        ('/be' + contest + '/reg', ContestRegHandler, args),
        ('/be' + contest + '/qa', ContestQAHandler, args),
    ] + get_contests_manage_url(db, rs, pool)

// Requires Playwright with Chromium and a running public ICPC Virtual scoreboard.
// Usage: SCOREBOARD_EMAIL=... SCOREBOARD_PASSWORD=... node virtual_scoreboard.cjs <scoreboard-url>
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

async function main() {
    const url = new URL(process.argv[2]);
    const path = url.pathname.match(/^(.*)(\/contests\/\d+\/virtual\/)(\d+)\/scoreboard\/?$/);
    assert.ok(path, 'Expected a Virtual scoreboard URL');
    const [, base, virtualPath, attemptId] = path;
    const myAttempt = Number(attemptId);
    const earlierAttempt = myAttempt + 1;
    const browser = await chromium.launch();
    try {
        const context = await browser.newContext();
        await context.request.get(url.origin + base + '/sign/');
        const {cookies} = await context.storageState();
        const xsrf = cookies.find(cookie => cookie.name === '_xsrf');
        assert.ok(xsrf, 'Expected an XSRF cookie');
        const login = await context.request.post(url.origin + base + '/be/sign', {
            headers: {'X-XSRFToken': xsrf.value},
            form: {
                reqtype: 'signin',
                mail: process.env.SCOREBOARD_EMAIL,
                pw: process.env.SCOREBOARD_PASSWORD,
            },
        });
        assert.equal((await login.json()).status, 'S');
        const page = await context.newPage();
        const endpoint = '**' + base + '/be' + virtualPath + attemptId + '/scoreboard';
        let socket;
        await page.routeWebSocket('**/be/ws', route => { socket = route; });
        const version = (name) => ({
            status: 'S',
            data: [
                makeRow('Official me', me, '12:50', 1),
                makeRow('Someone else', me + 1, '12:58', 23, {id: earlierAttempt + 1}),
                makeRow(name, me, '12:10', 9, {id: myAttempt, own: true, current: true}),
                makeRow('Earlier me', me, '12:10', 40, {id: earlierAttempt, own: true}),
                makeUnsolvedRow('Three failures', me + 2, 3),
                makeUnsolvedRow('One failure', me + 3, 1),
            ],
        });
        let me;
        let started;
        const requestTimes = [];
        let releaseOld;
        let oldResponseAttempted = false;
        await page.route(endpoint, async route => {
            me ??= await page.evaluate(() => index.acct_id);
            started ??= await page.evaluate(() => contest_start.getTime());
            const snapshot = new URLSearchParams(route.request().postData()).get('display_time');
            const seconds = snapshot === null ? null : (new Date(snapshot) - started) / 1000;
            requestTimes.push(seconds);
            if (seconds === 5) {
                await new Promise(resolve => { releaseOld = resolve; });
                await route.fulfill({json: version('Stale result')}).catch(() => {});
                oldResponseAttempted = true;
            } else {
                await route.fulfill({json: version(seconds === null ? 'Latest me' : `Replay ${seconds}`)});
            }
        });

        await page.goto(url.href, {waitUntil: 'domcontentloaded'});
        const board = page.locator('#scoreboard');
        await board.getByText('Latest me').waitFor();
        const rows = board.locator('tbody tr');
        const rank = name => rows.filter({hasText: name}).getByRole('cell').first().textContent();
        assert.equal(await rank('Latest me'), '1');
        assert.equal(await rank('Earlier me'), '1');
        assert.equal(await rank('Official me'), '2');
        assert.equal(await rank('One failure'), '4');
        assert.equal(await rank('Three failures'), '5');
        assert.equal(await board.getByRole('link', {name: `Virtual #${earlierAttempt}`, exact: true}).getAttribute('href'),
            base + virtualPath + earlierAttempt + '/scoreboard/');
        assert.equal(await board.getByRole('link', {name: `Virtual #${earlierAttempt + 1}`, exact: true}).count(), 0);
        await page.getByRole('checkbox', {name: 'My Results Only'}).check();
        assert.equal(await board.locator('tbody tr:visible').count(), 3);
        assert.equal(await rank('Official me'), '2');

        const slider = page.locator('#timestampSlider');
        const move = elapsed => slider.evaluate((element, value) => {
            element.value = value;
            element.dispatchEvent(new Event('input', {bubbles: true}));
        }, elapsed);
        const older = page.waitForRequest(request => request.url().endsWith('/scoreboard') &&
            new URLSearchParams(request.postData()).get('display_time') === new Date(started + 5000).toISOString());
        await move(5);
        await older;
        await move(10);
        await board.getByText('Replay 10').waitFor();
        releaseOld();
        const deadline = Date.now() + 5000;
        while (!oldResponseAttempted && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 20));
        assert.ok(oldResponseAttempted);
        assert.equal(await slider.inputValue(), '10');
        assert.match(await page.locator('#displayTime').textContent(), /Replay · 0:00:10/);
        assert.equal(await board.getByText('Stale result').count(), 0);

        const afterUpdate = page.waitForResponse(response => response.url().endsWith('/scoreboard') &&
            response.request().method() === 'POST');
        assert.ok(socket, 'Expected scoreboard WebSocket connection');
        const contestId = virtualPath.split('/')[2];
        socket.send(JSON.stringify({type: 'contestnewchalsub', data: contestId}));
        await afterUpdate;
        assert.equal(requestTimes.at(-1), 10);
        assert.equal(await board.locator('tbody tr:visible').count(), 3);
        const manualRefresh = page.waitForResponse(response => response.url().endsWith('/scoreboard') &&
            response.request().method() === 'POST');
        await page.getByRole('button', {name: /Refresh/}).click();
        await manualRefresh;
        assert.equal(requestTimes.at(-1), 10);
        await page.getByRole('button', {name: 'Back to Latest'}).click();
        await board.getByText('Latest me').waitFor();
        assert.equal(requestTimes.at(-1), null);
        assert.doesNotMatch(await page.locator('#displayTime').textContent(), /Replay/);
        console.log('Virtual scoreboard browser regression checks passed.');
    } finally {
        await browser.close();
    }
}

function makeRow(name, id, elapsed, challengeId, attempt) {
    return {
        name, acct_id: id, total_score: 12,
        scores: {1: {pro_id: 1, chal_id: challengeId, timestamp: elapsed, score: 12, fail_cnt: 0, is_ac: true}},
        is_virtual: Boolean(attempt), virtual_session_id: attempt?.id,
        is_own_attempt: attempt?.own, is_current_attempt: attempt?.current,
    };
}

function makeUnsolvedRow(name, id, failCount) {
    const row = makeRow(name, id, '12:00', 1);
    row.total_score = 0;
    Object.assign(row.scores[1], {score: 0, fail_cnt: failCount, is_ac: false});
    return row;
}

main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});

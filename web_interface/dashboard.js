// Pool dashboard: one event decision in its season context.
// Talks only to the local typed routes. Every value is rendered with textContent
// (never as HTML markup), and private season data stays in memory: nothing is written
// to browser storage.

(() => {
    'use strict';

    const UNCONFIRMED = 'Some pool rules are our best reading, not confirmed by the commissioner.';
    const MESSAGES = {
        rules_unresolved: 'Some 2026 pool rules are not confirmed yet, so the app stops here. To go on, tick "Use our best reading of the unclear rules" under More settings.',
        deadline_passed: 'The deadline has passed. The app gives no more advice for this event and your sheet cannot change. You can still see your sheet and the standings.',
        no_provider_loader: 'No prediction model is turned on, so there can be no recommendation yet. If a model has been released, restart the app with --released-model.',
        artifact_not_promoted: 'This model is not the approved one in monitoring.json. Choose the approved one under More settings.',
        unknown_player_namespace: 'The draw names players by IDs the model has never seen. registry.json must use the model\'s player IDs.',
        prediction_refused: 'The model refused this prediction. One possible reason is that it already knows results from after the date of this information.',
        artifact_dependency_missing: 'The model needs packages that are not installed. Start the app with the ml extra.',
        invalid_artifact: 'This version of the app cannot load the model file.',
        unknown_artifact: 'Choose a prediction model from the list under More settings.',
        pool_inputs_not_configured: 'The app was started without a pool folder. Stop it, then start it again with TENNIS_POOL_ROOT set to your pool folder (see docs/pool/operations.md).',
        no_pool_events: 'No pool events are set up yet, so there is nothing to import, load or recommend. Add your events to events.json in the pool folder, then restart the app.',
        workbook_missing: 'Choose the event file first.',
        still_loading: 'The page is still loading. Try again in a moment.',
        app_not_answering: 'The app is not answering. Check that it is still running in its terminal window, then reload this page.',
        internal_error: 'The app hit an unexpected problem. Try again; if it repeats, look at the last lines in its terminal window.',
        unknown_event: 'This event is not in events.json, or its name there is not one the pool rules know. Correct events.json, then restart the app.',
        invalid_simulations: 'Enter the number of simulations as a whole number from 1 to 20000.',
        invalid_seed: 'Enter the random seed as a whole number, zero or higher.',
        invalid_pool_request: 'The draw, rankings and season do not fit together for this event. Check that they are all for the same event and were available before now.',
        invalid_draw: 'The draw cannot be used. Choose the event file again.',
        invalid_pool_input: 'registry.json or events.json in the pool folder has an error. Correct it, then restart the app.',
        file_byte_limit: 'This file is too large to be an event workbook. Choose the right file.',
        payload_too_large: 'The file is too large. Check that you chose the right one.',
        unsupported_file_type: 'This is not an Excel workbook. Choose an .xlsx or .xlsm file.',
        invalid_supplied_event_year_or_format: 'The draw size does not fit this event. Under More settings, choose Grand Slam for a Slam, 6 rounds for Monte Carlo or Paris, and 7 rounds for the other Masters. If it is already right, check the event name and dates in events.json.',
        event_format_mismatch: 'The number of rounds or sets in events.json does not fit this event. Correct events.json, then restart the app.',
        draw_slot_or_entrant_count_mismatch: 'The Draw sheet does not have the number of players this draw size needs. Check that the file is for this event.',
        draw_seed_count_mismatch: 'The Draw sheet does not have the number of seeds this draw size needs. Check that the file is for this event.',
        identity_requires_review: 'A player in this workbook is not in registry.json yet. Add every name exactly as the workbook writes it, then restart the app.',
        excel_dependency_required: 'This install cannot read Excel files. Start the app with the excel extra (see docs/pool/operations.md).',
        invalid_workbook_or_metadata: 'This file could not be read as an event workbook. Check that it opens in Excel and is the workbook for this event.',
        missing_Draw: 'The workbook has no sheet named "Draw". Choose the event workbook.',
        untrusted_file_permissions: 'Other users of this computer can change a file in the pool folder, so the app refuses it. Make the folder and its files writable by you only.',
        file_unreadable: 'A file in the pool folder cannot be read. Check its permissions.',
        artifact_digest_mismatch: 'The model file has changed since it was approved, so the app refuses it. Restore the original file.',
        job_resource_limit: 'The calculation needed too much memory or time. Lower the number of simulations.',
        season_input_missing: 'There is no season.json in the pool folder, so the app cannot show your season or give advice. Add it, then try again.',
        invalid_season_input: 'season.json has an error, or its records do not add up. Correct it, then try again.',
        invalid_news_input: 'news.json in the pool folder has an error, so the app gives no advice. Correct it, or take it out of the folder to go on without news.',
        news_input_too_large: 'news.json in the pool folder is too large. Take out old news.',
        news_unknown_player: 'news.json names a player who is not in registry.json. Correct the player ID, or add the player and restart the app.',
        news_unknown_event: 'news.json names an event that is not in events.json. Correct the event ID.',
        too_many_withdrawal_risks: 'Too many players have a chance of withdrawing, so there are too many combinations to play out. In news.json, keep the chances that matter most (about six players), or lower the number of simulations.',
        event_terms_missing: 'season.json has no deadline for this event. Add it, then try again.',
        objective_unavailable: 'That goal needs rival entries, and prize money also needs a pool of at least 40 entries. Choose another goal.',
        draw_event_mismatch: 'The draw belongs to another event. Choose the file for this event.',
        rankings_missing: 'The rankings file is missing or incomplete. Every unseeded player in the draw needs a line for the first day, because upset bonuses depend on it. For a player with no ranking, set the rank to null. Choose the rankings file.',
        invalid_rankings: 'This is not a usable rankings file. It must be a JSON list of rankings for the players in the draw.',
        busy: 'The app is still working on something else. Try again in a moment.',
        job_timeout: 'This took too long and was stopped. Lower the number of simulations.',
        history_tampered: 'The file history/snapshots.jsonl was changed or damaged, so the app refuses it. The app never repairs it. Restore the file from a backup.',
        history_conflict: 'This recommendation does not fit with the stored history (its time or its planned slot). It was not stored.',
        history_full: 'The stored history is full. Move history/snapshots.jsonl to an archive.',
        history_unwritable: 'The app cannot write to the history folder. Check its permissions.',
        history_durability_unconfirmed: 'The recommendation was written to the history, but the app could not confirm that it is safely on the disk. Update again to confirm it, and check the disk if this repeats.',
        history_unterminated_record: 'The last line of history/snapshots.jsonl is incomplete. The app never trims it. Check the file and restore it from a backup.',
        history_partial_write: 'A recommendation was only partly written to the history. Earlier ones are safe, but the app refuses the history until you remove the incomplete last line of history/snapshots.jsonl by hand.',
        invalid_monitoring_input: 'monitoring.json has an error. Correct it, then try again.',
        inputs_changed: 'You changed a file or a setting while the app was reading. Try again to use the new one.',
        refresh_no_schedule: 'No automatic update is set up for this event.',
        refresh_not_due: 'No planned update is due yet.',
        refresh_slot_already_refreshed: 'The planned update that was due is already done.',
        refresh_history_not_configured: 'Planned updates need a "history" folder in the pool folder, which records the ones already done.',
    };
    const REFRESH_REASONS = {
        deadline_passed: 'the deadline has passed',
        no_schedule: 'no automatic update is set up',
        not_due: 'the next planned update is not due yet',
        slot_already_refreshed: 'the planned update that was due is already done',
        schedule_due: 'a planned update is due now',
        history_not_configured: 'automatic updates need a "history" folder in the pool folder',
    };
    const REPLAY_REASONS = {
        ledger_no_longer_replays: 'season.json no longer adds up for it',
        ledger_history_changed_before_cutoff: 'season.json now holds different records from before its cutoff',
    };

    // The setting that fixes a refusal, so its message can lead there.
    const FIX = {
        rules_unresolved: 'dash-provisional',
        invalid_simulations: 'dash-simulations',
        job_timeout: 'dash-simulations',
        job_resource_limit: 'dash-simulations',
        invalid_seed: 'dash-seed',
        unknown_artifact: 'dash-artifact',
        artifact_not_promoted: 'dash-artifact',
        objective_unavailable: 'dash-objective',
        rankings_missing: 'dash-rankings',
        invalid_rankings: 'dash-rankings',
        workbook_missing: 'dash-workbook',
        invalid_supplied_event_year_or_format: 'dash-format',
        draw_slot_or_entrant_count_mismatch: 'dash-format',
        draw_seed_count_mismatch: 'dash-format',
    };
    // The server's limits in plain words. One that is not listed here is shown as the server wrote it.
    const LIMITS = [
        [/^No explicit withdrawal probabilities/, 'It assumes that nobody withdraws.'],
        [/^No news or injury observations/, 'It does not know about injuries or news, because there is no news.json in the pool folder.'],
        [/^News records set withdrawal chances only/, 'About injuries and news it knows only what is in your news file. News changes only the chance that a player withdraws: a hurt player who still plays counts as fully fit. It assumes that everyone else plays.'],
        [/^No appeal snapshot/, 'Unknown rival picks are guessed from average points.'],
        [/^Season planning skipped/, 'There is no plan for later events, so this looks at one event only.'],
    ];
    const NEWS_STATUS = {
        used: 'yes',
        old: 'no, out of date',
        not_yet: 'no, not in effect yet',
        conflicting: 'no, contradicts other news',
        replaced: 'no, the player is already out',
        shown_only: 'no, for information only',
    };
    const READING = 'Reading the event file…';
    const SEEDS = { '1-4': 'Seed 1–4', '5-8': 'Seed 5–8', '9-16': 'Seed 9–16', '17-32': 'Seed 17–32', NF: 'Unseeded' };
    const POLICIES = {
        greedy: 'Best team for this event only',
        rationed: 'Spread seeded picks evenly over the season',
        horizon: 'Plan the whole season',
    };
    const ADVICE = { spend: 'use now', preserve: 'save', tie: 'either', none: 'no advice' };

    const state = {
        status: null,
        draw: null,
        drawEvent: null,
        rankings: [],
        names: {},
        season: null,
        decision: null,
        previous: {},   // event_id -> last decision, for refresh impact
        locked: {},     // event_id -> locked pairs, compared on every refresh
        generation: 0,  // bumped on every event change; late responses for older ones are dropped
        deciding: false,  // one decision at a time: the refresh button stays off while one runs
        decisionToken: 0, // only the latest decision request may render
        drawToken: 0,     // only the draw of the chosen file and size may be kept
        inputs: 0,        // bumped on every settings change, so an older result can say so
    };

    // The selected event and its generation, captured before any request.
    function selectionContext() { return { event: eventId(), generation: state.generation }; }

    function current(context) {
        return context.generation === state.generation && context.event === eventId();
    }

    // --- small DOM helpers ---------------------------------------------------

    function el(tag, attrs, ...children) {
        const node = document.createElement(tag);
        for (const [key, value] of Object.entries(attrs || {})) {
            if (key === 'class') node.className = value;
            else if (key === 'onclick') node.addEventListener('click', value);
            else if (key === 'width') node.style.width = value;
            else node.setAttribute(key, value);
        }
        for (const child of children.flat()) {
            if (child === null || child === undefined || child === false) continue;
            node.append(child instanceof Node ? child : document.createTextNode(String(child)));
        }
        return node;
    }

    function $(id) { return document.getElementById(id); }

    function fill(id, ...children) {
        const node = $(id);
        node.replaceChildren(...children.flat().filter(c => c !== null && c !== undefined));
        return node;
    }

    // Shows or hides one panel. A page without any panel shows its "nothing yet" text.
    function show(id, visible = true) {
        const node = $(id);
        node.hidden = !visible;
        const view = node.closest('.view');
        if (view) {
            view.querySelector('.empty').hidden = [...view.querySelectorAll('section.panel')].some(p => !p.hidden);
        }
    }

    // A box that scrolls must be reachable with the keyboard; one that fits must not be a stop.
    function markScrollers() {
        document.querySelectorAll('.scroller').forEach(box => {
            const scrolls = box.scrollWidth > box.clientWidth + 1 || box.scrollHeight > box.clientHeight + 1;
            if (scrolls) box.tabIndex = 0;
            else box.removeAttribute('tabindex');
        });
    }

    function details(summary, ...children) {
        return el('details', {}, el('summary', {}, summary), ...children);
    }

    function facts(rows) {
        return el('dl', { class: 'facts' }, rows.map(([label, value]) =>
            el('div', {}, el('dt', {}, label), el('dd', {}, value))));
    }

    function warnings(lines) {
        return lines.length ? el('ul', { class: 'message', 'data-kind': 'warn' }, lines.map(line => el('li', {}, line))) : null;
    }

    function table(headers, rows) {
        // Short cells stay on one line; long text gets room. The box scrolls if that is too wide.
        const width = cell => {
            const length = cell instanceof Node ? 0 : String(cell).length;
            return length > 60 ? 'why' : length > 22 ? 'text' : 'short';
        };
        return el('div', { class: rows.length > 12 ? 'scroller long' : 'scroller', role: 'group', 'aria-label': `Table: ${headers.filter(Boolean).join(', ')}` },
            el('table', {},
                el('thead', {}, el('tr', {}, headers.map(h => el('th', { scope: 'col' }, h)))),
                el('tbody', {}, rows.map(row => el('tr', {}, row.map(cell =>
                    el('td', { class: width(cell) }, cell)))))));
    }

    function num(value, digits = 1) {
        return value === null || value === undefined ? 'n/a' : Number(value).toFixed(digits);
    }

    function pct(value, digits = 1) {
        return value === null || value === undefined ? 'n/a' : `${(100 * value).toFixed(digits)}%`;
    }

    function money(cents) {
        return cents === null || cents === undefined ? 'n/a' : `$${(cents / 100).toFixed(2)}`;
    }

    function pm(value, se, fmt = num) {
        if (value === null || value === undefined) return 'n/a';
        return se === null || se === undefined ? fmt(value) : `${fmt(value)} ± ${fmt(se)}`;
    }

    function when(iso) {
        return iso ? new Date(iso).toLocaleString(undefined, { weekday: 'short', year: 'numeric',
            month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : 'n/a';
    }

    function name(playerId) {
        return state.names[playerId] || playerId;
    }

    function seeds(band) { return SEEDS[band] || band; }

    function selection(sel) {
        return sel ? `${name(sel.player_id)} (${seeds(sel.band)})` : 'none';
    }

    // The one message line of the page. ``fix`` names the setting that solves the problem.
    function setStatus(text, kind = 'info', fix = null) {
        const node = $('dash-status');
        node.dataset.kind = kind;
        node.replaceChildren(text, fix ? el('button', { class: 'link', type: 'button', onclick: () => {
            const field = $(fix);
            if ($('dash-more').contains(field)) $('dash-more').open = true;
            field.focus();
            field.scrollIntoView({ block: 'center' });
        } }, 'Go to this setting') : '');
        if (text) node.scrollIntoView({ block: 'nearest' });
    }

    function fail(error) {
        const code = error.code || error.message;
        setStatus(explain(code), 'error', FIX[code]);
    }

    function explain(code) {
        return MESSAGES[code] || `The app could not do this and gave only a code: ${code}. `
            + 'Check your inputs and try again.';
    }

    function refusal(code) { return Object.assign(new Error(code), { code }); }

    // Some explanations quote player IDs; show the names the page knows instead. A dot at
    // the end belongs to the sentence, unless a known ID ends in one.
    function withNames(text) {
        return text.replace(/[A-Za-z0-9._:-]+/g, word => {
            if (Object.hasOwn(state.names, word)) return name(word);
            let end = word.length;
            while (end && '.:'.includes(word[end - 1])) end -= 1;
            const id = word.slice(0, end);
            return id.includes(':') ? name(id) + word.slice(end) : word;
        });
    }

    // The server's sentences hold full fingerprints and UTC times: shorten the first, localize the second.
    function readable(text) {
        return text.replace(/\b[0-9a-f]{64}\b/g, hash => `${hash.slice(0, 12)}…`)
            .replace(/\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:\+00:00|Z)/g, when);
    }

    // The words of a dropdown option for a value the server sent back.
    function optionText(id, value) {
        const option = [...$(id).options].find(o => o.value === value);
        return option ? option.textContent : value;
    }

    async function call(path, options) {
        let response;
        try { response = await fetch(path, options); } catch (error) { throw refusal('app_not_answering'); }
        let data = null;
        try { data = await response.json(); } catch (error) { data = { error: 'invalid_response' }; }
        if (!response.ok) throw Object.assign(new Error(data.error || 'error'), { code: data.error });
        return data;
    }

    function postJson(path, body) {
        return call(path, { method: 'POST', headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify(body) });
    }

    async function busy(button, work) {
        const context = selectionContext();
        button.disabled = true;
        try {
            // Without an event every action would be refused with a code about the event.
            if (!context.event) throw refusal(missingEvent());
            await work();
        } catch (error) {
            if (current(context)) fail(error);
        } finally {
            button.disabled = button.dataset.locked === 'true'
                || (button.id === 'dash-decide' && state.deciding);
            markScrollers();
        }
    }

    // --- sections of the page --------------------------------------------------

    function showSection(tab, focus = false) {
        document.querySelectorAll('#dash-tabs [role="tab"]').forEach(other => {
            const chosen = other === tab;
            other.setAttribute('aria-selected', String(chosen));
            other.tabIndex = chosen ? 0 : -1;
            document.getElementById(other.getAttribute('aria-controls')).hidden = !chosen;
        });
        if (focus) tab.focus();
        tab.scrollIntoView({ block: 'nearest', inline: 'nearest' });
        markScrollers();
    }

    function sectionKeys(event) {
        const tabs = [...document.querySelectorAll('#dash-tabs [role="tab"]')];
        const at = tabs.indexOf(event.target);
        const next = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: tabs.length - 1 }[event.key];
        if (at < 0 || next === undefined) return;
        event.preventDefault();
        showSection(tabs[(next + tabs.length) % tabs.length], true);
    }

    // --- setup ---------------------------------------------------------------

    async function loadStatus() {
        try {
            state.status = await call('/api/status');
        } catch (error) {
            fail(error);
            return;
        }
        const events = state.status.pool_events || [];
        fill('dash-event', events.length
            ? events.map(e => el('option', { value: e }, eventName(e)))
            : [el('option', { value: '' }, 'No pool events yet')]);
        const artifacts = state.status.artifacts || [];
        fill('dash-artifact', artifacts.length
            ? artifacts.map(a => el('option', { value: a }, a))
            : [el('option', { value: '' }, 'No model set up')]);
        prepareEvent();
        if (!events.length) setStatus(explain(missingEvent()), 'warn');
        else if (!state.status.season_configured) setStatus(explain('season_input_missing'), 'warn');
        else if (!state.status.provider_kinds.length) setStatus(explain('no_provider_loader'), 'warn');
        else setStatus('');
    }

    function eventId() { return $('dash-event').value; }

    // Why no event is selected.
    function missingEvent() {
        if (!state.status) return 'still_loading';
        return state.status.pool_configured ? 'no_pool_events' : 'pool_inputs_not_configured';
    }

    function eventName(id) {
        return id.split('_').map(w => w === 'us' ? 'US' : w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
    }

    // Every event has one draw size; the choice stays open under More settings.
    function prepareEvent() {
        const id = eventId();
        $('dash-title').textContent = id ? eventName(id) : 'Pool';
        if (['australian_open', 'roland_garros', 'wimbledon', 'us_open'].includes(id)) $('dash-format').value = 'GS128';
        else if (['monte_carlo', 'paris'].includes(id)) $('dash-format').value = 'M6';
        else if (id) $('dash-format').value = 'M7';
    }

    // A new file or draw size makes the draw that was read before useless.
    function forgetDraw() {
        state.draw = null;
        state.drawEvent = null;
        state.drawToken += 1;
        fill('dash-draw');
    }

    function provisional() { return $('dash-provisional').checked; }

    // Returns the parsed rankings; the caller stores them only if its selection is current.
    async function readRankings() {
        const file = $('dash-rankings').files[0];
        if (!file) return [];
        let parsed;
        try { parsed = JSON.parse(await file.text()); } catch (error) { parsed = null; }
        if (!Array.isArray(parsed)) throw Object.assign(new Error('invalid_rankings'), { code: 'invalid_rankings' });
        return parsed;
    }

    // Reads the event file. Returns whether its draw is ready to use.
    async function importDraw() {
        const file = $('dash-workbook').files[0];
        if (!file) throw refusal('workbook_missing');
        const context = selectionContext();
        const token = ++state.drawToken;
        const wanted = () => current(context) && token === state.drawToken;
        setStatus(READING, 'busy');
        const suffix = file.name.toLowerCase().endsWith('.xlsm') ? '.xlsm' : '.xlsx';
        const query = new URLSearchParams({ event_id: context.event, format: $('dash-format').value, suffix });
        let data;
        try {
            data = await call(`/api/workbooks/preview?${query}`, {
                method: 'POST', headers: { 'Content-Type': 'application/octet-stream' },
                body: await file.arrayBuffer() });
        } catch (error) {
            if (!wanted()) return false;
            if (MESSAGES[error.code]) throw error;
            setStatus(`This file could not be read (${error.code || error.message}). Check that it `
                + 'is the file for this event, then try again.', 'error', 'dash-workbook');
            return false;
        }
        if (!wanted()) return false;
        state.draw = data.draw;
        state.drawEvent = context.event;
        const players = data.draw.slots.filter(s => s.player_id).length;
        fill('dash-draw', el('p', { class: 'note' },
            `Draw read: ${data.draw.event.name}, ${players} players, ${data.rankings} with a ranking.`),
            data.missing_sheets.length ? el('p', { class: 'note' }, `Not in this file: ${data.missing_sheets.join(', ')}.`) : null,
            warnings(data.warnings),
            el('p', { class: 'note' }, `File ${data.upload_sha256.slice(0, 12)}…, player list ${data.registry_revision}.`));
        return true;
    }

    async function checkFile() {
        if (await importDraw()) setStatus('The event file is fine. Choose "Get recommendation" when you are ready.');
    }

    // --- season state ----------------------------------------------------------

    function renderMode(view) {
        const banner = $('dash-mode');
        const decide = $('dash-decide');
        const locked = view.mode !== 'decision';
        decide.dataset.locked = String(locked);
        decide.disabled = locked || state.deciding;
        if (locked) {
            banner.replaceChildren(el('strong', {}, 'The deadline has passed. '),
                `It was ${when(view.deadline)}. Your sheet cannot change any more, and the app gives no advice.`);
        } else {
            const hours = (new Date(view.deadline) - new Date(view.now)) / 36e5;
            banner.replaceChildren(el('strong', {}, `Send your team by ${when(view.deadline)}. `),
                `${hours.toFixed(1)} hours were left at the last update. You send it yourself: this app never sends anything.`);
        }
        show('dash-mode');
    }

    function renderSeason(view) {
        Object.assign(state.names, view.names || {});
        state.season = view;
        renderMode(view);
        const own = view.own;
        fill('dash-own',
            view.ledger.rules_confirmed ? null : warnings([UNCONFIRMED]),
            facts([['Season points', own.season_points], ['Of which bonus', own.submission_bonus],
                ['Excel sheets that count', `${own.qualifying_events} of 7`]]),
            own.in_ledger ? null : warnings(['You are not in the season records yet, so a full set of picks is assumed.']),
            el('h3', {}, `Seeded picks left (${own.bank_kind === 'slam' ? 'Grand Slams' : 'Masters'})`),
            table(['Group', 'Picks left'], own.bank.map(b => [seeds(b.band), b.remaining])),
            el('h3', {}, 'Players you have used'),
            own.usage.length
                ? table(['Player', 'Times used', 'Times left'],
                    own.usage.map(u => [name(u.player_id), u.uses, u.remaining]))
                : el('p', { class: 'note' }, 'None yet.'));
        fill('dash-standings', el('h3', {}, 'Standings'),
            table(['Rank', 'Entry', 'Season points', 'You are ahead by', 'Excel sheets that count'],
                view.standings.map(s => [s.rank, s.own ? el('b', {}, `${s.entry_id} (you)`) : s.entry_id,
                    s.season_points, s.own ? '–' : (s.gap > 0 ? `+${s.gap}` : s.gap),
                    s.qualifying_events])));
        fill('dash-calendar', el('h3', {}, 'Calendar'),
            table(['Event', 'Deadline', 'Status', 'Your sheet accepted'],
                view.calendar.map(c => [eventName(c.event_id), when(c.deadline),
                    c.status, c.accepted ? 'yes' : 'no'])));
        const event = view.event;
        fill('dash-event-state',
            el('p', {}, `Sheets sent: ${event.submitted}. Accepted: ${event.accepted ? 'yes' : 'no'}. `,
                `Points: ${event.points_recorded ? event.season_points : 'not recorded yet'}.`),
            event.accepted_picks.length
                ? table(['Place', 'Player', 'Backup'], event.accepted_picks.map(
                    (p, i) => [i + 1, selection(p.primary), selection(p.substitute)]))
                : el('p', { class: 'note' }, 'The season records hold no accepted sheet of yours for this event.'),
            view.mode !== 'decision' && event.selections.length
                ? el('p', {}, 'Players who score, after backups came in: ',
                    event.selections.map(selection).join(', '))
                : null);
        show('dash-season-panel');
        show('dash-event-panel');
    }

    async function loadSeason() {
        const context = selectionContext();
        setStatus('Loading the season…', 'busy');
        const view = await postJson('/api/pool/season',
            { event_id: context.event, allow_provisional: provisional() });
        if (!current(context)) return;
        renderSeason(view);
        setStatus(view.mode === 'decision'
            ? 'Season loaded.'
            : explain('deadline_passed'), view.mode === 'decision' ? 'info' : 'warn');
    }

    // --- decision ------------------------------------------------------------

    function playerStats(result) {
        return Object.fromEntries(result.players.map(p => [p.player_id, p]));
    }

    function ownership(result) {
        const rows = result.rivals ? result.rivals.ownership : [];
        return Object.fromEntries(rows.map(o => [o.player_id, o]));
    }

    function ownershipText(own) {
        if (!own) return 'Rivals: no estimate';
        return `Rivals: ${pct(own.expected, 0)} (${pct(own.low, 0)}–${pct(own.high, 0)}), ${own.known} known`;
    }

    function keepButton(event, pairs, label = 'Keep to compare') {
        return el('button', { class: 'btn small', type: 'button', onclick: () => {
            state.locked[event] = pairs;
            renderCompare(state.decision);
            setStatus('Team kept. The next update scores it in the same simulations as the new advice.');
        } }, label);
    }

    function exhaustiveText(rec) {
        const ties = rec.alternatives.filter(c => c.tie_with_best).length;
        // Exhaustive search finds the best policy on these scenarios only; when
        // alternatives tie it under the tie rule no single optimum is claimed.
        return ties ? `every team was tried in these simulations, but ${ties} other${ties === 1 ? ' ties' : 's tie'} with the best, so no single best team is claimed. `
            : 'every team was tried (best in these simulations, under the stated assumptions). ';
    }

    // The limits of this recommendation, always beside the team itself.
    function renderCaution(result) {
        const ties = result.recommendation.alternatives.filter(c => c.tie_with_best).length;
        const lines = result.coverage_warnings.map(line => (LIMITS.find(([test]) => test.test(line)) || [])[1] || line);
        if (ties) lines.unshift(`${ties} other ${ties === 1 ? 'team ties' : 'teams tie'} with this one.`);
        if (result.provider.uncalibrated) lines.push('The win chances are not adjusted to match real results.');
        if (result.versions.rules.decisions.some(d => d.status !== 'confirmed')) lines.push(UNCONFIRMED);
        fill('dash-caution', el('strong', {}, 'Treat this as a guide. '),
            ['No team is sure to score, place or win.', ...lines].join(' '));
        show('dash-caution');
        $('dash-dates').textContent = result.news
            ? `Uses information and news up to ${when(result.cutoff)}. Newest news: ${result.news.newest ? when(result.news.newest) : 'none for this draw'}`
            : `Uses information up to ${when(result.cutoff)}`;
    }

    // Stays with the team until the next update, whatever the message line says meanwhile.
    function markOld() {
        if ($('dash-caution').querySelector('.old')) return;
        $('dash-caution').prepend(el('p', { class: 'old', role: 'status' },
            el('strong', {}, 'You changed a setting. The team below still uses the old ones until you update.')));
    }

    function renderMetrics(rec) {
        const m = rec.best.metrics;
        const search = rec.search;
        const plusMinus = (value, se, fmt) => value === null || value === undefined ? 'not available'
            : [fmt(value), se === null || se === undefined ? null : el('small', {}, ` ± ${fmt(se)}`)];
        return [
            facts([
                ['Expected points', plusMinus(m.expected_points, m.points_se, num)],
                ['Bad week', num(m.robust_points)],
                ['Chance of top 3', plusMinus(m.p_top3, m.p_top3_se, pct)],
                ['Expected prize', plusMinus(m.expected_payout_cents, m.payout_se_cents, money)],
            ]),
            el('p', { class: 'note' }, 'All four are for this event. '
                + `"Bad week" is the average of the worst ${pct(search.limits.robust_alpha, 0)} of simulations. `
                + 'The ± is only the noise of the simulation (one standard error). It does not cover mistakes in the model.')];
    }

    function searchText(rec) {
        const search = rec.search;
        return details('How this team was chosen', el('p', { class: 'note' },
            `Goal: ${rec.assumptions.objective_definition} Search: ${search.method}, `,
            search.exhaustive ? exhaustiveText(rec)
                : `not every team was tried; gap ${search.optimality_gap === null ? 'not measured' : num(search.optimality_gap, 2)} (${search.gap_basis}). `,
            `When teams tie: ${rec.assumptions.tie_rule}`));
    }

    function renderPairs(result) {
        const rec = result.recommendation;
        const stats = playerStats(result);
        const owned = ownership(result);
        const fromNews = new Set(result.news ? result.news.withdrawals.map(w => w.player_id) : []);
        const top = Math.max(1, ...rec.best.pairs.map(p => (stats[p.primary.player_id] || {}).p90_points || 0));
        const share = value => `${Math.min(100, 100 * (value || 0) / top)}%`;
        const rows = rec.best.pairs.map(pair => {
            const p = stats[pair.primary.player_id] || {};
            const inNews = fromNews.has(pair.primary.player_id);
            const risk = p.withdrawn_share || inNews
                ? `Withdraws before playing in ${pct(p.withdrawn_share)} of simulations${inNews ? ' (from your news file)' : ''}`
                : 'Withdrawal risk: not estimated';
            return el('li', {},
                el('div', {}, el('b', {}, name(pair.primary.player_id)), el('small', {}, seeds(pair.primary.band))),
                el('div', {}, el('small', {}, `${num(p.mean_points)} points on average`),
                    el('div', { class: 'range', 'aria-hidden': 'true' }, el('i', { width: share(p.p90_points) }), el('i', { width: share(p.mean_points) })),
                    el('small', {}, `${num(p.p90_points, 0)} or less in 9 of 10 simulations`)),
                el('div', {}, pair.substitute ? `Backup: ${name(pair.substitute.player_id)}` : 'No backup',
                    el('small', {}, risk), el('small', {}, ownershipText(owned[pair.primary.player_id]))));
        });
        return [el('ol', { class: 'team' }, rows),
            keepButton(result.event_id, rec.best.pairs, 'Keep this team to compare'),
            el('p', { class: 'note' }, 'A backup plays only if the player withdraws before their first match. An unused backup costs nothing. If the player withdraws and there is no backup, that place scores zero. '
                + '"Rivals" is the share of rivals who may pick this player, with its likely range.'),
            searchText(rec)];
    }

    function newsText(record) {
        if (record.kind === 'verified_withdrawal') return record.withdrawn ? 'Out (confirmed)' : 'Not withdrawn (confirmed)';
        if (record.kind === 'injury_risk') return `${pct(record.probability)} chance of withdrawing (your assumption)`;
        if (record.kind === 'market_adjustment') return `Market change: ${record.value} ${record.unit.replace('_', ' ')}`;
        return record.text;
    }

    // What the news file said at the cutoff, and which of it changed the simulations.
    function renderNews(result) {
        const news = result.news;
        show('dash-news-panel', Boolean(news));
        if (!news) { fill('dash-news'); return; }
        const none = news.players - news.players_with_current_news;
        const outside = news.outside_draw.map(p => name(p.player_id)).join(', ');
        const old = news.records.filter(r => r.status === 'old').length;
        const conflicting = news.records.filter(r => r.status === 'conflicting').length;
        fill('dash-news',
            el('p', {}, el('b', {}, `News cutoff: ${when(news.cutoff)}. `),
                `Newest news: ${news.newest ? when(news.newest) : 'none for this draw'}. `,
                `There is no current news for ${none} of the ${news.players} players.`),
            warnings([
                old ? `${old} ${old === 1 ? 'record is' : 'records are'} out of date and not used.` : null,
                conflicting ? `${conflicting} records contradict each other and are not used. Correct them in news.json.` : null,
                news.too_late ? `${news.too_late} ${news.too_late === 1 ? 'record is' : 'records are'} from after the cutoff and not used.` : null,
                outside ? `Not in this draw, so not used: ${outside}.` : null,
            ].filter(Boolean)),
            news.records.length ? table(['Player', 'Used', 'News', 'Known since', 'Valid until', 'Source'],
                news.records.map(r => [name(r.player_id), NEWS_STATUS[r.status] || r.status, newsText(r),
                    when(r.available_at), when(r.expires_at), `${r.source}: ${r.citation}`])) : null,
            el('p', { class: 'note' }, 'No news about a player does not mean that they are fit. News changes only the chance of withdrawing before the first match, never the chance of winning a match. '
                + 'Every chance of withdrawing is a number you typed, not a tested estimate.'),
            el('p', { class: 'note' }, `Version of news.json: ${news.revision}.`));
    }

    function meanOwnership(owned, pairs) {
        if (!Object.keys(owned).length) return 'n/a';
        const shares = pairs.map(p => (owned[p.primary.player_id] || { expected: 0 }).expected);
        return pct(shares.reduce((a, b) => a + b, 0) / shares.length);
    }

    function renderAlternatives(result) {
        const rec = result.recommendation;
        const owned = ownership(result);
        if (!rec.alternatives.length) return el('p', { class: 'note' }, 'The search returned no other teams.');
        const best = rec.best.pairs.map(p => p.primary.player_id);
        // The gap is measured in the unit of the goal.
        const gap = { p_top3: pct, expected_payout: money }[rec.objective] || (v => num(v, 2));
        const unit = gap === pct ? ' chance of top 3' : gap === money ? '' : ' points';
        return [el('p', { class: 'note' }, `Teams marked "tie" count as equal under this rule: ${rec.assumptions.tie_rule} Between ties, prefer the one fewer rivals pick.`),
            el('ul', { class: 'others' }, rec.alternatives.map(c => {
                const players = c.pairs.map(p => p.primary.player_id);
                const out = best.filter(p => !players.includes(p)).map(name).join(', ');
                const into = players.filter(p => !best.includes(p)).map(name).join(', ');
                return el('li', {}, el('div', {},
                    el('b', {}, into ? `${into} instead of ${out}` : 'Same players, other backups'), ' ',
                    el('span', { class: 'tag' }, c.tie_with_best ? 'tie' : 'worse'),
                    el('p', { class: 'note' }, players.map(name).join(', ')),
                    el('p', { class: 'note' }, `Expected points ${pm(c.metrics.expected_points, c.metrics.points_se)}. `,
                        `Behind the best by ${pm(c.gap_to_best, c.gap_se, gap)}${unit}. `,
                        `Chance of top 3: ${pm(c.metrics.p_top3, c.metrics.p_top3_se, pct)}. `,
                        `Average share of rivals: ${meanOwnership(owned, c.pairs)}.`)),
                    keepButton(result.event_id, c.pairs));
            }))];
    }

    function renderCompare(result) {
        const locked = result && state.locked[result.event_id];
        if (!locked) { show('dash-compare-panel', Boolean(result && state.previous[result.event_id])); fill('dash-compare'); return; }
        const compare = result.compare;
        const sameSheet = compare && JSON.stringify(compare.pairs) === JSON.stringify(locked);
        fill('dash-compare',
            el('h3', {}, 'The team you kept'),
            el('p', {}, locked.map(p => selection(p.primary)).join(', '), ' ',
                el('button', { class: 'btn small', type: 'button', onclick: () => {
                    delete state.locked[result.event_id]; renderCompare(result);
                } }, 'Stop comparing')),
            sameSheet && !compare.scorable ? [
                el('p', {}, 'A player in this team is no longer in the draw, so it cannot be scored. Stop comparing it, or keep another team.'),
                warnings(compare.problems.map(withNames)),
            ] : sameSheet ? [
                el('p', {}, compare.legal ? 'The rules allow this team with the picks you have left.'
                    : 'The rules do not allow this team with the picks you have left.'),
                warnings(compare.problems.map(withNames)),
                table(['', 'Expected points', 'Bad week', 'Chance of top 3', 'Expected prize'], [
                    ['The team you kept', pm(compare.metrics.expected_points, compare.metrics.points_se),
                        num(compare.metrics.robust_points), pct(compare.metrics.p_top3), money(compare.metrics.expected_payout_cents)],
                    ['Difference from the recommended team', num(compare.expected_points_vs_best, 2),
                        num(compare.robust_points_vs_best, 2), '', ''],
                ]),
                el('p', { class: 'note' }, compare.same_as_best ? 'This is also the recommended team.'
                    : `Differences under about ${num(2 * compare.points_se, 1)} points are within the noise of the simulation.`),
            ] : el('p', { class: 'note' }, 'Update the recommendation to score this team.'));
        show('dash-compare-panel');
    }

    function renderImpact(result, previous) {
        const stored = result.history && result.history.change;
        const explained = stored ? [el('h3', {}, 'Since the last stored recommendation'),
            el('ul', {}, stored.summary.map(line => el('li', {}, readable(line))))] : null;
        if (!previous) {
            fill('dash-impact', explained);
            if (stored) show('dash-compare-panel');
            return;
        }
        const before = new Set(previous.recommendation.best.pairs.map(p => p.primary.player_id));
        const after = new Set(result.recommendation.best.pairs.map(p => p.primary.player_id));
        const added = [...after].filter(p => !before.has(p)).map(name);
        const removed = [...before].filter(p => !after.has(p)).map(name);
        const was = previous.recommendation.best.metrics;
        const now = result.recommendation.best.metrics;
        const changes = [
            ['Information up to', `${when(previous.cutoff)} → ${when(result.cutoff)}`],
            ['Simulated matches', previous.versions.scenario_digest === result.versions.scenario_digest ? 'unchanged' : 'changed'],
            ['Model', previous.versions.artifact_sha256 === result.versions.artifact_sha256 ? 'unchanged' : `${previous.versions.artifact} → ${result.versions.artifact}`],
            ['What matters most', [previous, result].map(d => optionText('dash-objective', d.recommendation.objective)).join(' → ')],
            ['Players in', added.length ? added.join(', ') : 'none'],
            ['Players out', removed.length ? removed.join(', ') : 'none'],
            ['Expected points', `${num(was.expected_points)} → ${num(now.expected_points)}`],
            ['Chance of top 3', `${pct(was.p_top3)} → ${pct(now.p_top3)}`],
        ];
        fill('dash-impact', el('h3', {}, 'Since your previous update'),
            table(['What', 'Change'], changes), explained);
        show('dash-compare-panel');
    }

    function renderRivals(result) {
        const report = result.rivals;
        if (!report) {
            fill('dash-rivals', el('p', { class: 'note' }, 'There are no rival entries in season.json.'));
            fill('dash-ownership');
            return;
        }
        const order = { known: 0, partial: 1, estimated: 2, no_history: 3 };
        const label = { known: 'known (all five)', partial: 'partly known', estimated: 'estimated from past picks', no_history: 'estimated, no past picks' };
        const top = [...report.ownership].sort((a, b) => b.expected - a.expected).slice(0, 20);
        fill('dash-ownership',
            el('p', {}, 'Most of this is estimated. The likely range is as important as the estimate.'),
            el('h3', {}, 'Players rivals may pick (top 20)'),
            table(['Player', 'Group', 'Rivals known to have them', 'Estimated share of rivals', `Likely range (${pct(report.parameters.interval, 0)})`],
                top.map(o => [name(o.player_id), seeds(o.band), o.known, pct(o.expected), `${pct(o.low)}–${pct(o.high)}`])));
        fill('dash-rivals', el('h3', {}, 'Each rival'),
            table(['Entry', 'Picks', 'Known pairs', 'Past events', 'How sure (0 to 1)', 'Seeded picks left (1–4 / 5–8 / 9–16 / 17–32)'],
                [...report.rivals].sort((a, b) => order[a.status] - order[b.status]).map(r => [r.entry_id, label[r.status] || r.status, r.known_pairs,
                    r.history_events, num(r.pick_certainty, 2),
                    r.ledger_state ? r.bank.join(' / ') : 'no records yet (full set assumed)'])),
            el('p', { class: 'note' }, `A pick counts as known only if it was available before ${when(report.visible_before)}. `,
                `${report.known_picks_used} known pairs were used; ${report.excluded_after_cutoff + report.excluded_at_or_after_start} came too late. `,
                `Player appeal: ${report.appeal_basis}. The settings of this estimate have not been fitted to real picks.`));
    }

    function renderPlan(result) {
        const plan = result.plan;
        if (!plan) {
            fill('dash-plan', el('p', { class: 'note' },
                'There is no season plan, because season.json has no forecast for later events. The team was chosen for this event alone.'));
            return;
        }
        const policy = value => POLICIES[value] || value;
        const chosen = plan.projections.find(p => p.policy === plan.chosen);
        fill('dash-plan',
            el('p', {}, `Chosen plan: ${policy(plan.chosen)}. Season goal: ${optionText('dash-season-objective', plan.objective)}.`),
            el('p', { class: 'note' }, 'Plans within two standard errors of each other count as a tie. A tie uses fewer seeded picks now.'),
            table(['Plan', 'Season points', 'This event', 'Later events', 'Seeded picks unused', 'Chance of a top-3 season', 'Season prize', 'Result'],
                plan.projections.map(p => [policy(p.policy), pm(p.season_expected_points, p.season_points_se),
                    num(p.event_expected_points), num(p.future_expected_points), num(p.expected_unused_tokens, 2),
                    pct(p.p_season_top3), pm(p.expected_season_payout_cents, p.season_payout_se_cents, money),
                    p.policy === plan.chosen ? 'chosen' : (p.tie_with_best ? 'tie' : `behind by ${pm(p.gap_to_best, p.gap_se)}`)])),
            chosen && chosen.rival_gaps.length ? [el('h3', {}, 'Rivals close to you'),
                table(['Entry', 'You are ahead by', 'Expected at the end', 'Chance you finish ahead'],
                    chosen.rival_gaps.map(g => [g.entry_id, g.current_gap,
                        pm(g.expected_final_gap, g.final_gap_se), pct(g.p_finish_ahead)]))] : null,
            chosen ? warnings(chosen.notes) : null,
            el('h3', {}, 'Seeded picks: use now or save'),
            table(['Events', 'Group', 'Left', 'Planned now', 'Gain now', 'Value later', 'Advice', 'Why'],
                plan.token_costs.map(c => [c.bank === 'slam' ? 'Grand Slams' : c.bank === 'masters' ? 'Masters' : c.bank, seeds(c.band), c.remaining, c.planned_spend, num(c.gain_now),
                    pm(c.value_later, c.value_later_se), ADVICE[c.advice] || c.advice, withNames(c.explanation)])),
            el('h3', {}, 'Players: use now or save'),
            table(['Player', 'Times left', 'In this team', 'Gain now', 'Value later', 'Advice', 'Why'],
                plan.use_costs.map(c => [name(c.player_id), c.uses_left, c.in_plan ? 'yes' : 'no',
                    num(c.edge_now), pm(c.value_later, c.value_later_se), ADVICE[c.advice] || c.advice, withNames(c.explanation)])));
    }

    function renderVersions(result) {
        const v = result.versions;
        const provider = result.provider;
        const provisional = v.rules.decisions.filter(d => d.status !== 'confirmed').length;
        const tally = rows => rows.length ? rows.map(r => `${r.value} (${r.count})`).join(', ') : 'none';
        fill('dash-versions',
            el('h3', {}, 'Limits'),
            el('p', {}, result.notice),
            warnings(result.coverage_warnings),
            el('h3', {}, 'Dates'),
            table(['Item', 'Value'], [
                ['Information up to', when(result.cutoff)],
                ['Latest prediction uses information up to', when(provider.latest_prediction_cutoff)],
                ['Clock of the app at the update', when(result.now)],
                ['Deadline', when(result.deadline)],
                ['Tournament start used (start date 00:00 UTC, or the deadline if later)', when(result.starts_at)],
            ]),
            el('h3', {}, 'Model and sources'),
            table(['Item', 'Value'], [
                ['Prediction model', `${v.artifact} (fingerprint ${v.artifact_sha256.slice(0, 16)}…)`],
                ['Model version (number of predictions)', tally(provider.model_versions)],
                ['Adjusted to real results (number of predictions)', tally(provider.calibration_versions)],
                ['Data the model did not have', tally(provider.missing_coverage)],
                ['Warnings from the model', tally(provider.warnings)],
                ['Simulations', `${v.scenarios.simulations} runs, seed ${v.scenarios.seed}, fingerprint ${v.scenario_digest.slice(0, 16)}…`],
                ['Withdrawals', `${v.scenarios.withdrawal_model}; ${v.scenarios.withdrawal_probabilities.length} players listed`],
                ['News', result.news ? `news.json version ${result.news.revision}, cutoff ${when(result.news.cutoff)}, fingerprint ${result.news.digest.slice(0, 16)}…` : 'no news file'],
                ['Pool rules', `${v.rules.register_version}; ${provisional} are our best reading, not confirmed`],
                ['Season records', `fingerprint ${v.ledger_history_digest.slice(0, 16)}…`],
                ['Draw', `${v.draw_provenance.source} ${v.draw_provenance.source_version}`],
                ['First-day rankings', v.ranking_snapshots],
            ]));
    }

    function renderHistory(view) {
        const refresh = view.refresh;
        fill('dash-refresh',
            el('p', {}, view.store.configured
                ? `${view.store.this_event} stored for this event. A new recommendation never changes an earlier one.`
                : 'Recommendations are not stored. To keep them, create a folder named "history" in the pool folder.'),
            refresh ? el('p', { class: 'note' }, `Planned updates: ${refresh.schedule.length ? refresh.schedule.map(when).join('; ') : 'none'}. `,
                refresh.next_scheduled ? `Next: ${when(refresh.next_scheduled)}. ` : '', `Now: ${REFRESH_REASONS[refresh.reason] || refresh.reason}.`) : null,
            view.store.configured ? el('p', { class: 'note' }, `Fingerprint of the last entry: ${view.store.head.slice(0, 16)}…`) : null,
            view.retroactive.length ? [el('h3', {}, 'Season records changed afterwards'),
                warnings(view.retroactive.map(r =>
                    `${r.snapshot_id.slice(0, 12)}… (information up to ${when(r.cutoff)}): ${REPLAY_REASONS[r.reason] || r.reason}`))] : null);
        fill('dash-snapshots', view.snapshots.length ? [el('h3', {}, 'Past recommendations'),
            table(['Made', 'Information up to', 'Started by', 'Players', 'Expected points', 'Chance of top 3', 'Model', 'Adjusted to real results', 'ID'],
                view.snapshots.map(s => [when(s.created_at), when(s.cutoff),
                    s.trigger === 'schedule' ? `plan (${when(s.scheduled_for)})` : 'you',
                    s.pairs.map(p => name(p.primary.player_id)).join(', '),
                    pm(s.expected_points, s.points_se), pct(s.p_top3),
                    `${s.versions.artifact} (${s.versions.model_versions.join(', ') || 'none'})`,
                    s.versions.calibration_versions.join(', ') || 'none',
                    `${s.snapshot_id.slice(0, 12)}…`]))] : null);
        fill('dash-changes', view.changes.length ? [el('h3', {}, 'What changed between them'),
            el('ol', {}, view.changes.map(c => el('li', {}, readable(c.summary.join(' ')),
                c.primaries_in.length ? ` In: ${c.primaries_in.map(name).join(', ')}.` : '',
                c.primaries_out.length ? ` Out: ${c.primaries_out.map(name).join(', ')}.` : '')))] : null);
        const m = view.monitoring;
        const finding = f => `${f.subject}: ${f.detail}`;
        const option = m.baseline_option;
        fill('dash-monitoring', el('h3', {}, `Were the model's chances right? (${m.model_version || 'no model'})`),
            view.monitoring_notes.map(n => el('p', { class: 'note' }, n)),
            m.warnings.length ? warnings(m.warnings.map(finding)) : el('p', {}, 'No warnings.'),
            m.cohorts.length ? [el('p', { class: 'note' }, 'Log loss, Brier and ECE measure how far the chances were from what happened. Lower is better.'),
                table(['Matches in', 'Matches', 'Events', 'Log loss', 'Brier', 'ECE', 'Average chance minus result', 'Status'],
                    m.cohorts.map(c => [c.cohort.key === 'all' ? 'all' : `${c.cohort.key} = ${c.cohort.value}`,
                        c.summary.matches, c.summary.events, num(c.summary.log_loss, 3), num(c.summary.brier, 3),
                        num(c.summary.ece, 3), num(c.summary.calibration_in_the_large, 3), c.status]))] : null,
            m.coverage && m.coverage.eligible !== undefined
                ? el('p', {}, `The model predicted ${m.coverage.scored} of ${m.coverage.eligible} checked matches (${pct(m.coverage.rate)}). ${m.coverage.unverified_outcomes} unchecked result(s) are not counted.`) : null,
            m.ownership.mae !== null ? el('p', {}, `Rival estimates were off by ${pct(m.ownership.mae)} on average over ${m.ownership.events} event(s).`) : null,
            m.cautions.length ? [el('h3', {}, 'Too few matches to judge'), el('ul', {}, m.cautions.map(f => el('li', {}, finding(f))))] : null,
            option ? el('p', { class: 'message' }, option.available
                ? `A simpler model is available: ${option.name} (${option.model_version}). ${option.note}`
                : option.note) : null);
        const models = view.models;
        fill('dash-models', el('h3', {}, 'Model versions'),
            el('p', {}, `In use: ${models.active || 'none approved'}. Approved: ${models.promoted.join(', ') || 'none'}. `,
                models.reference ? `At approval, log loss was ${num(models.reference.log_loss, 3)} on test matches from ${when(models.reference.test_start)}.` : ''),
            models.entries.length ? table(['When', 'Action', 'Version', 'By', 'Reason'],
                models.entries.map(e => [when(e.at), e.action, e.model_version, e.actor, e.reason || ''])) : null);
        show('dash-history-panel');
    }

    async function loadHistory() {
        const context = selectionContext();
        setStatus('Loading the history…', 'busy');
        const view = await postJson('/api/pool/history', { event_id: context.event, allow_provisional: provisional() });
        if (!current(context)) return;
        Object.assign(state.names, view.names || {});
        renderHistory(view);
        setStatus('History loaded.');
    }

    function renderDecision(result) {
        Object.assign(state.names, result.names || {});
        const previous = state.previous[result.event_id];
        state.decision = result;
        renderCaution(result);
        renderSeason({ ...result.season, names: result.names });
        fill('dash-metrics', renderMetrics(result.recommendation));
        fill('dash-pairs', renderPairs(result));
        renderNews(result);
        fill('dash-alternatives', renderAlternatives(result));
        renderCompare(result);
        renderImpact(result, previous);
        renderRivals(result);
        renderPlan(result);
        renderVersions(result);
        state.previous[result.event_id] = result;
        ['dash-recommendation-panel', 'dash-alternatives-panel', 'dash-rivals-panel', 'dash-plan-panel', 'dash-versions-panel']
            .forEach(id => show(id));
    }

    async function decide() {
        if (state.deciding) return;
        state.deciding = true;
        const token = ++state.decisionToken;
        const context = selectionContext();
        try {
            const ready = state.draw && state.drawEvent === context.event;
            if (!ready && !await importDraw()) return;
            if (!current(context)) return;
            await runDecision(token);
        } finally {
            state.deciding = false;
        }
    }

    async function runDecision(token) {
        const context = selectionContext();
        const latest = () => current(context) && token === state.decisionToken;
        const draw = state.draw;
        const inputs = state.inputs;
        const rankings = await readRankings();
        if (!latest()) return;
        // Never send files or settings that changed while they were read.
        if (inputs !== state.inputs || draw !== state.draw) throw refusal('inputs_changed');
        state.rankings = rankings;
        setStatus('Working out your team. This can take up to two minutes.'
            + (state.decision ? ' The team below is from the last update.' : ''), 'busy');
        const body = {
            event_id: context.event, artifact: $('dash-artifact').value, draw,
            simulations: Number($('dash-simulations').value), seed: Number($('dash-seed').value),
            objective: $('dash-objective').value, season_objective: $('dash-season-objective').value,
            allow_provisional: provisional(), rankings,
        };
        if (state.locked[context.event]) body.compare = state.locked[context.event];
        try {
            const result = await postJson('/api/pool/decision', body);
            if (!latest()) return;
            renderDecision(result);
            // Later changes are marked by the change handler itself.
            if (inputs !== state.inputs) markOld();
            $('dash-decide').textContent = 'Update recommendation';
            const kept = result.history && result.history.stored ? ' It is stored in the history.' : '';
            let history = '';
            try {
                await loadHistory();
            } catch (failure) {
                if (!latest()) return;
                // Keep the new recommendation, but never leave an older history on screen.
                show('dash-history-panel', false);
                history = ` The history could not be loaded: ${explain(failure.code || failure.message)}`;
            }
            if (!latest()) return;
            const old = inputs === state.inputs ? '' : ' You changed a setting meanwhile, so update again to use it.';
            setStatus(`Your team is ready.${kept} Check it, then send it yourself.${history}${old}`, history || old ? 'warn' : 'info');
        } catch (error) {
            if (!latest()) return;
            if (error.code === 'deadline_passed') await loadSeason().catch(() => {});
            throw error;
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        if (!$('pool-dashboard')) return;
        $('dash-preview').addEventListener('click', e => busy(e.currentTarget, checkFile));
        $('dash-season').addEventListener('click', e => busy(e.currentTarget, loadSeason));
        $('dash-history').addEventListener('click', e => busy(e.currentTarget, loadHistory));
        $('dash-setup').noValidate = true;  // refusals are explained on the page, also for hidden settings
        $('dash-setup').addEventListener('submit', e => {
            e.preventDefault();
            if (!$('dash-decide').disabled) busy($('dash-decide'), decide);
        });
        $('dash-tabs').addEventListener('click', e => {
            const tab = e.target.closest('[role="tab"]');
            if (tab) showSection(tab);
        });
        $('dash-tabs').addEventListener('keydown', sectionKeys);
        // Also runs when the page is shown again: a hidden box has no size to measure.
        new ResizeObserver(markScrollers).observe($('pool-dashboard'));
        $('dash-event').addEventListener('change', () => {
            // Results belong to one event: drop the active ones, keep per-event history and locks.
            state.generation += 1;
            state.decision = null;
            forgetDraw();
            // The files belong to the old event too: never read them for another one.
            $('dash-workbook').value = '';
            $('dash-rankings').value = '';
            ['dash-season-panel', 'dash-event-panel', 'dash-recommendation-panel', 'dash-news-panel', 'dash-alternatives-panel',
             'dash-compare-panel', 'dash-rivals-panel', 'dash-plan-panel', 'dash-versions-panel',
             'dash-history-panel', 'dash-mode', 'dash-caution']
                .forEach(id => show(id, false));
            $('dash-dates').textContent = '';
            $('dash-decide').textContent = 'Get recommendation';
            $('dash-decide').dataset.locked = 'false';
            $('dash-decide').disabled = state.deciding;
            prepareEvent();
            setStatus('Event changed. Choose the files for this event.');
        });
        ['dash-workbook', 'dash-format'].forEach(id => $(id).addEventListener('change', () => {
            forgetDraw();
            // A read that was running is dropped, so its message must not stay. A newer one must.
            if ($('dash-status').textContent === READING) setStatus(explain('inputs_changed'), 'warn');
        }));
        $('dash-setup').addEventListener('change', e => {
            if (e.target.id === 'dash-event') return;
            state.inputs += 1;
            if (state.decision) markOld();
        });
        loadStatus();
    });
})();

// Pool dashboard: one event decision in its season context.
// Talks only to the local typed routes. Every value is rendered with textContent
// (never as HTML markup), and private season data stays in memory: nothing is written
// to browser storage.

(() => {
    'use strict';

    const MESSAGES = {
        rules_unresolved: 'Strict mode: the 2026 rule interpretations are still provisional. Tick "Use provisional rule interpretations" to proceed with the recorded development assumptions.',
        deadline_passed: 'The deadline has passed: recommendations are disabled and the sheet cannot be re-selected. Monitoring only.',
        no_provider_loader: 'No prediction model is turned on, so there can be no recommendation yet. If a model has been released, restart the app with --released-model.',
        artifact_not_promoted: 'This model is not the promoted version in monitoring.json; choose the promoted one.',
        unknown_player_namespace: 'The draw names players by IDs the released model has never seen; registry.json must use its player IDs.',
        prediction_refused: 'The model refused this prediction, for example because the information cutoff is earlier than its latest results.',
        artifact_dependency_missing: 'The released model needs packages this install lacks; start the app with the ml extra.',
        invalid_artifact: 'The released model file cannot be loaded by this version of the app.',
        unknown_artifact: 'Choose a model artifact from the configured manifest.',
        pool_inputs_not_configured: 'The app was started without a pool folder. Stop it, then start it again with TENNIS_POOL_ROOT set to your pool folder (see docs/pool/operations.md).',
        no_pool_events: 'No pool events are set up yet, so there is nothing to import, load or recommend. Add your events to events.json in the pool folder, then restart the app.',
        still_loading: 'The page is still loading. Try again in a moment.',
        app_not_answering: 'The app is not answering. Check that it is still running in its terminal window, then reload this page.',
        internal_error: 'The app hit an unexpected problem. Try again; if it repeats, look at the last lines in its terminal window.',
        unknown_event: 'This event is not in events.json, or its name there is not one the pool rules know. Correct events.json, then restart the app.',
        invalid_simulations: 'Enter Simulations as a whole number from 1 to 20000.',
        invalid_seed: 'Enter Seed as a whole number, zero or higher.',
        invalid_pool_request: 'The draw, rankings and season do not fit together for this event. Check that they are all for the same event and were available before now.',
        invalid_draw: 'The imported draw cannot be used. Import it again.',
        invalid_pool_input: 'registry.json or events.json in the pool folder has an error. Correct it, then restart the app.',
        file_byte_limit: 'This file is too large to be an event workbook. Choose the right file.',
        payload_too_large: 'The file is too large. Check that you chose the right one.',
        unsupported_file_type: 'This is not an Excel workbook. Choose an .xlsx or .xlsm file.',
        invalid_supplied_event_year_or_format: 'The workbook format does not fit this event. Choose GS128 for a Slam, M6 for Monte Carlo or Paris, and M7 for the other Masters. If it is already right, check the event name and dates in events.json.',
        event_format_mismatch: 'The number of rounds or sets in events.json does not fit this event. Correct events.json, then restart the app.',
        draw_slot_or_entrant_count_mismatch: 'The Draw sheet does not have the number of players this format needs. Check that the workbook is for this event.',
        draw_seed_count_mismatch: 'The Draw sheet does not have the number of seeds this format needs. Check that the workbook is for this event.',
        identity_requires_review: 'A player in this workbook is not in registry.json yet. Add every name exactly as the workbook writes it, then restart the app.',
        excel_dependency_required: 'This install cannot read Excel files. Start the app with the excel extra (see docs/pool/operations.md).',
        invalid_workbook_or_metadata: 'This file could not be read as an event workbook. Check that it opens in Excel and is the workbook for this event.',
        missing_Draw: 'The workbook has no sheet named "Draw". Choose the event workbook.',
        untrusted_file_permissions: 'Other users of this computer can change a file in the pool folder, so the app refuses it. Make the folder and its files writable by you only.',
        file_unreadable: 'A file in the pool folder cannot be read. Check its permissions.',
        artifact_digest_mismatch: 'The model file has changed since it was approved, so the app refuses it. Restore the original file.',
        job_resource_limit: 'The calculation needed too much memory or time. Lower the simulations.',
        season_input_missing: 'No season.json in the pool directory: season state is unavailable.',
        invalid_season_input: 'season.json failed validation or its ledger does not replay.',
        event_terms_missing: 'season.json has no terms (deadline) for this event.',
        objective_unavailable: 'That objective needs rival entries (and, for payout, a printed 40/60/80 schedule).',
        draw_event_mismatch: 'The imported draw belongs to another event.',
        rankings_missing: 'Every unseeded draw player needs first-day ranking evidence (upset bonuses order them by rank). Load the rankings JSON.',
        invalid_rankings: 'The rankings file is not a list of canonical ranking snapshots for draw players.',
        busy: 'Another job is running; try again in a moment.',
        job_timeout: 'The job hit its time limit; lower the simulations.',
        history_tampered: 'history/snapshots.jsonl failed its hash-chain check. Stored snapshots are never repaired automatically; restore the file from a backup.',
        history_conflict: 'This snapshot conflicts with the stored history (creation order or schedule slot).',
        history_full: 'The snapshot history reached its size limit; archive history/snapshots.jsonl.',
        history_unwritable: 'The history folder cannot be written.',
        history_durability_unconfirmed: 'The snapshot was written but could not be confirmed on disk. It is shown in the history; refresh again to confirm it, and check the disk if this repeats.',
        history_unterminated_record: 'The last line of history/snapshots.jsonl has no line ending (an interrupted write or a damaged record). It is never trimmed automatically; check the file and restore it from a backup.',
        history_partial_write: 'A snapshot write failed part way and could not be undone. Stored snapshots are intact, but the history is refused until the incomplete last line of history/snapshots.jsonl is removed by hand.',
        invalid_monitoring_input: 'monitoring.json failed validation.',
        refresh_no_schedule: 'No refresh schedule is configured for this event.',
        refresh_not_due: 'No scheduled refresh slot is due yet.',
        refresh_slot_already_refreshed: 'The due schedule slot was already refreshed.',
        refresh_history_not_configured: 'Scheduled refreshes need a history folder in the pool directory, which records the slots already used.',
    };
    const REFRESH_REASONS = {
        deadline_passed: 'the deadline has passed',
        no_schedule: 'no automatic refresh is set up',
        not_due: 'the next slot is not due yet',
        slot_already_refreshed: 'the due slot was already refreshed',
        schedule_due: 'a slot is due now',
        history_not_configured: 'automatic refreshes need a "history" folder in the pool folder',
    };
    const REPLAY_REASONS = {
        ledger_no_longer_replays: 'season.json no longer replays for it',
        ledger_history_changed_before_cutoff: 'season.json now holds different records from before its cutoff',
    };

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

    function show(id, visible = true) { $(id).hidden = !visible; }

    function scroll(node) { return el('div', { class: 'dash-scroll' }, node); }

    function table(headers, rows) {
        return el('table', { class: 'dash-table' },
            el('thead', {}, el('tr', {}, headers.map(h => el('th', { scope: 'col' }, h)))),
            el('tbody', {}, rows.map(row => el('tr', {}, row.map(cell => el('td', {}, cell))))));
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
        return iso ? new Date(iso).toLocaleString() : 'n/a';
    }

    function name(playerId) {
        return state.names[playerId] || playerId;
    }

    function selection(sel) {
        return sel ? `${name(sel.player_id)} [${sel.band}]` : 'none';
    }

    function setStatus(text, kind = 'info') {
        const node = $('dash-status');
        node.textContent = text;
        node.dataset.kind = kind;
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
            if (current(context)) setStatus(explain(error.code || error.message), 'error');
        } finally {
            button.disabled = button.dataset.locked === 'true'
                || (button.id === 'dash-decide' && state.deciding);
        }
    }

    // --- setup ---------------------------------------------------------------

    async function loadStatus() {
        try {
            state.status = await call('/api/status');
        } catch (error) {
            setStatus(explain(error.code || error.message), 'error');
            return;
        }
        const events = state.status.pool_events || [];
        fill('dash-event', events.length
            ? events.map(e => el('option', { value: e }, eventName(e)))
            : [el('option', { value: '' }, 'No pool events yet')]);
        const artifacts = state.status.artifacts || [];
        fill('dash-artifact', artifacts.length
            ? artifacts.map(a => el('option', { value: a }, a))
            : [el('option', { value: '' }, 'No artifact configured')]);
        if (!events.length) setStatus(explain(missingEvent()), 'warn');
        else if (!state.status.season_configured) setStatus(explain('season_input_missing'), 'warn');
        else if (!state.status.provider_kinds.length) setStatus(explain('no_provider_loader'), 'warn');
        else setStatus('Choose an event, import its draw, then load the season.');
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

    async function importDraw() {
        const file = $('dash-workbook').files[0];
        if (!file) { setStatus('Choose the event workbook first.', 'warn'); return; }
        const context = selectionContext();
        const suffix = file.name.toLowerCase().endsWith('.xlsm') ? '.xlsm' : '.xlsx';
        const query = new URLSearchParams({ event_id: context.event, format: $('dash-format').value, suffix });
        let data;
        try {
            data = await call(`/api/workbooks/preview?${query}`, {
                method: 'POST', headers: { 'Content-Type': 'application/octet-stream' },
                body: await file.arrayBuffer() });
        } catch (error) {
            if (MESSAGES[error.code]) throw error;
            if (current(context)) {
                setStatus(`This workbook could not be read (${error.code || error.message}). Check that it `
                    + 'is the workbook for this event, then import it again.', 'error');
            }
            return;
        }
        if (!current(context)) return;
        state.draw = data.draw;
        state.drawEvent = context.event;
        const players = data.draw.slots.filter(s => s.player_id).length;
        fill('dash-draw', el('div', { class: 'dash-note' },
            `Draw imported: ${data.draw.event.name}, ${players} players, ${data.rankings} ranked. `,
            `Upload ${data.upload_sha256.slice(0, 12)}…, registry ${data.registry_revision}.`),
            data.warnings.length || data.missing_sheets.length ? el('ul', { class: 'dash-warnings' },
                data.missing_sheets.map(s => el('li', {}, `Missing sheet: ${s}`)),
                data.warnings.map(w => el('li', {}, w))) : null);
        setStatus('Draw ready. Load the season or refresh the recommendation.');
    }

    // --- season state ----------------------------------------------------------

    function renderMode(view) {
        const banner = $('dash-mode');
        const decide = $('dash-decide');
        const locked = view.mode !== 'decision';
        decide.dataset.locked = String(locked);
        decide.disabled = locked || state.deciding;
        banner.dataset.mode = view.mode;
        if (locked) {
            banner.replaceChildren(el('strong', {}, 'Monitoring mode. '),
                `The deadline passed at ${when(view.deadline)}. Recommendations are disabled and `,
                'no sheet can be re-selected after lock; this view shows the accepted sheet and standings.');
        } else {
            const hours = (new Date(view.deadline) - new Date(view.now)) / 36e5;
            banner.replaceChildren(el('strong', {}, 'Decision mode. '),
                `Deadline ${when(view.deadline)} (${hours.toFixed(1)} h from the server clock). `,
                'You review and send the sheet yourself; this app never submits anything.');
        }
        show('dash-mode');
    }

    function renderSeason(view) {
        Object.assign(state.names, view.names || {});
        state.season = view;
        renderMode(view);
        const own = view.own;
        fill('dash-own',
            el('p', {}, `${own.bank_kind === 'slam' ? 'Slam' : 'Masters'} bank for this event, `,
                `season points ${own.season_points} (bonus ${own.submission_bonus}), `,
                `${own.qualifying_events}/7 qualifying Excel sheets.`,
                own.in_ledger ? '' : ' Not in the ledger yet: full bank assumed.'),
            table(['Band', 'Tokens left'], own.bank.map(b => [b.band, b.remaining])),
            own.usage.length
                ? table(['Player', 'Uses', 'Uses left'],
                    own.usage.map(u => [name(u.player_id), u.uses, u.remaining]))
                : el('p', { class: 'dash-note' }, 'No player uses yet.'));
        fill('dash-standings', el('h4', {}, 'Standings and gaps'),
            scroll(table(['Rank', 'Entry', 'Season points', 'Your gap', 'Qualifying sheets'],
                view.standings.map(s => [s.rank, s.own ? `${s.entry_id} (you)` : s.entry_id,
                    s.season_points, s.own ? '–' : (s.gap > 0 ? `+${s.gap}` : s.gap),
                    s.qualifying_events]))));
        fill('dash-calendar', el('h4', {}, 'Calendar'),
            table(['Event', 'Deadline', 'Status', 'Your sheet accepted'],
                view.calendar.map(c => [eventName(c.event_id), when(c.deadline),
                    c.status, c.accepted ? 'yes' : 'no'])));
        const event = view.event;
        fill('dash-event-state',
            el('p', {}, `Submitted records: ${event.submitted}. Accepted: ${event.accepted ? 'yes' : 'no'}. `,
                `Points recorded: ${event.points_recorded ? event.season_points : 'not yet'}.`),
            event.accepted_picks.length
                ? table(['Slot', 'Primary', 'Substitute'], event.accepted_picks.map(
                    (p, i) => [i + 1, selection(p.primary), selection(p.substitute)]))
                : el('p', { class: 'dash-note' }, 'No accepted sheet for this event in the ledger.'),
            view.mode !== 'decision' && event.selections.length
                ? el('p', {}, 'Scoring selections after activations: ',
                    event.selections.map(selection).join(', '))
                : null);
        show('dash-season-panel');
        show('dash-event-panel');
    }

    async function loadSeason() {
        const context = selectionContext();
        const view = await postJson('/api/pool/season',
            { event_id: context.event, allow_provisional: provisional() });
        if (!current(context)) return;
        renderSeason(view);
        setStatus(view.mode === 'decision'
            ? 'Season loaded. Refresh the recommendation when the draw is imported.'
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
        if (!own) return 'no rival field';
        return `${own.known} known · ${pct(own.expected, 0)} (${pct(own.low, 0)}–${pct(own.high, 0)})`;
    }

    function lockButton(event, pairs, label) {
        return el('button', { class: 'dash-small', type: 'button', onclick: () => {
            state.locked[event] = pairs;
            setStatus('Sheet locked for comparison. The next refresh scores it on the same scenarios.');
            renderCompare(state.decision);
        } }, label);
    }

    function exhaustiveText(rec) {
        const ties = rec.alternatives.filter(c => c.tie_with_best).length;
        // Exhaustive search finds the best policy on these scenarios only; when
        // alternatives tie it under the tie rule no single optimum is claimed.
        return ties ? `exhaustive on these scenarios, but ${ties} alternative${ties === 1 ? ' ties' : 's tie'} the best under the tie rule, so no single optimum is claimed. `
            : 'exhaustive (best on these scenarios, under the stated assumptions). ';
    }

    function renderMetrics(rec) {
        const m = rec.best.metrics;
        const search = rec.search;
        return el('div', { class: 'dash-metrics' },
            el('div', { class: 'dash-metric' }, el('span', {}, 'Expected points'), el('b', {}, pm(m.expected_points, m.points_se))),
            el('div', { class: 'dash-metric' }, el('span', {}, `Downside (worst ${pct(search.limits.robust_alpha, 0)} mean)`), el('b', {}, num(m.robust_points))),
            el('div', { class: 'dash-metric' }, el('span', {}, 'P(top-3) this event'), el('b', {}, pm(m.p_top3, m.p_top3_se, pct))),
            el('div', { class: 'dash-metric' }, el('span', {}, 'Expected event payout'), el('b', {}, pm(m.expected_payout_cents, m.payout_se_cents, money))),
            el('p', { class: 'dash-note' },
                `Objective: ${rec.assumptions.objective_definition} Search: ${search.method}, `,
                search.exhaustive ? exhaustiveText(rec)
                    : `heuristic, gap ${search.optimality_gap === null ? 'not measured' : num(search.optimality_gap, 2)} (${search.gap_basis}). `,
                `Tie rule: ${rec.assumptions.tie_rule}`));
    }

    function renderPairs(result) {
        const rec = result.recommendation;
        const stats = playerStats(result);
        const owned = ownership(result);
        const rows = rec.best.pairs.map((pair, i) => {
            const p = stats[pair.primary.player_id] || {};
            const risk = p.withdrawn_share
                ? `withdraws before playing (${pct(p.withdrawn_share)} of scenarios)`
                : 'withdraws before playing (no withdrawal risk was modelled for him)';
            const why = pair.substitute
                ? `If ${name(pair.primary.player_id)} ${risk}, ${name(pair.substitute.player_id)} takes the slot; an unused substitute costs nothing.`
                : `No substitute: if ${name(pair.primary.player_id)} ${risk}, the slot scores zero.`;
            return [i + 1, selection(pair.primary), `${num(p.mean_points)} / ${num(p.p90_points)}`,
                ownershipText(owned[pair.primary.player_id]), selection(pair.substitute), why];
        });
        return [table(['Slot', 'Primary', 'Mean / P90 pts', 'Rival ownership (known · projected)',
                       'Substitute', 'Why this pair'], rows),
                el('div', { class: 'dash-actions' },
                    lockButton(result.event_id, rec.best.pairs, 'Lock this sheet'))];
    }

    function meanOwnership(owned, pairs) {
        if (!Object.keys(owned).length) return 'n/a';
        const shares = pairs.map(p => (owned[p.primary.player_id] || { expected: 0 }).expected);
        return pct(shares.reduce((a, b) => a + b, 0) / shares.length);
    }

    function renderAlternatives(result) {
        const rec = result.recommendation;
        const owned = ownership(result);
        if (!rec.alternatives.length) return el('p', { class: 'dash-note' }, 'No alternatives returned.');
        return [el('h4', {}, 'Alternatives and near-ties'),
            el('p', { class: 'dash-note' },
                `A near-tie meets the tie rule for this objective. ${rec.assumptions.tie_rule} Prefer the lower-ownership option between ties.`),
            table(['#', 'Primaries', 'Mean projected ownership', 'Expected pts', 'P(top-3)', 'Gap to best', 'Verdict', ''],
                rec.alternatives.map((c, i) => [i + 1,
                    c.pairs.map(p => name(p.primary.player_id)).join(', '),
                    meanOwnership(owned, c.pairs),
                    pm(c.metrics.expected_points, c.metrics.points_se),
                    pm(c.metrics.p_top3, c.metrics.p_top3_se, pct),
                    pm(c.gap_to_best, c.gap_se, v => num(v, 2)),
                    c.tie_with_best ? 'near-tie' : 'worse',
                    lockButton(result.event_id, c.pairs, 'Lock')]))];
    }

    function renderCompare(result) {
        const locked = result && state.locked[result.event_id];
        if (!locked) { show('dash-compare-panel', Boolean(result && state.previous[result.event_id])); fill('dash-compare'); return; }
        const compare = result.compare;
        const sameSheet = compare && JSON.stringify(compare.pairs) === JSON.stringify(locked);
        fill('dash-compare',
            el('p', {}, 'Locked sheet: ', locked.map(p => selection(p.primary)).join(', '), ' ',
                el('button', { class: 'dash-small', type: 'button', onclick: () => {
                    delete state.locked[result.event_id]; renderCompare(result);
                } }, 'Unlock')),
            sameSheet && !compare.scorable ? [
                el('p', {}, 'Stale: a player in the locked sheet is no longer in the draw, so it cannot be scored. Unlock it or lock a new sheet.'),
                compare.problems.length ? el('ul', { class: 'dash-warnings' }, compare.problems.map(p => el('li', {}, withNames(p)))) : null,
            ] : sameSheet ? [
                el('p', {}, compare.legal ? 'Legal against the season state before this event.'
                    : 'Not legal against the season state before this event.'),
                compare.problems.length ? el('ul', { class: 'dash-warnings' }, compare.problems.map(p => el('li', {}, withNames(p)))) : null,
                table(['', 'Expected pts', 'Downside', 'P(top-3)', 'Payout'], [
                    ['Locked', pm(compare.metrics.expected_points, compare.metrics.points_se),
                        num(compare.metrics.robust_points), pct(compare.metrics.p_top3), money(compare.metrics.expected_payout_cents)],
                    ['Difference vs recommended', num(compare.expected_points_vs_best, 2),
                        num(compare.robust_points_vs_best, 2), '', ''],
                ]),
                el('p', { class: 'dash-note' }, compare.same_as_best ? 'The locked sheet is the current recommendation.'
                    : `Differences under about ${num(2 * compare.points_se, 1)} points are within simulation noise.`),
            ] : el('p', { class: 'dash-note' }, 'Refresh to score the locked sheet on the latest scenarios.'));
        show('dash-compare-panel');
    }

    function renderImpact(result, previous) {
        const stored = result.history && result.history.change;
        const explained = stored ? [el('h4', {}, 'Versus the last stored snapshot'),
            el('ul', {}, stored.summary.map(line => el('li', {}, line)))] : null;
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
            ['Information cutoff', `${when(previous.cutoff)} → ${when(result.cutoff)}`],
            ['Scenarios', previous.versions.scenario_digest === result.versions.scenario_digest ? 'unchanged' : 'changed'],
            ['Artifact', previous.versions.artifact_sha256 === result.versions.artifact_sha256 ? 'unchanged' : `${previous.versions.artifact} → ${result.versions.artifact}`],
            ['Objective', [previous, result].map(d => optionText('dash-objective', d.recommendation.objective)).join(' → ')],
            ['Primaries in', added.length ? added.join(', ') : 'none'],
            ['Primaries out', removed.length ? removed.join(', ') : 'none'],
            ['Expected points', `${num(was.expected_points)} → ${num(now.expected_points)}`],
            ['P(top-3)', `${pct(was.p_top3)} → ${pct(now.p_top3)}`],
        ];
        fill('dash-impact', el('h4', {}, 'Refresh impact (versus the previous refresh)'),
            table(['What', 'Change'], changes), explained);
        show('dash-compare-panel');
    }

    function renderRivals(result) {
        const report = result.rivals;
        if (!report) {
            fill('dash-rivals', el('p', { class: 'dash-note' }, 'No rival entries in the season inputs.'));
            fill('dash-ownership');
            return;
        }
        const order = { known: 0, partial: 1, estimated: 2, no_history: 3 };
        const label = { known: 'exact (all five known)', partial: 'partly known', estimated: 'estimated from history', no_history: 'estimated, no history' };
        fill('dash-rivals',
            el('p', { class: 'dash-note' }, `Picks count as known only if available before ${when(report.visible_before)}. `,
                `${report.known_picks_used} known pairs used; ${report.excluded_after_cutoff + report.excluded_at_or_after_start} excluded by timing. `,
                `Appeal: ${report.appeal_basis}. Model parameters are unfitted priors.`),
            scroll(table(['Entry', 'Picks', 'Known pairs', 'History', 'Pick certainty', 'Bank before event'],
                [...report.rivals].sort((a, b) => order[a.status] - order[b.status]).map(r => [r.entry_id, label[r.status] || r.status, r.known_pairs,
                    r.history_events, num(r.pick_certainty, 2),
                    r.ledger_state ? r.bank.join('/') : 'not in ledger (full bank assumed)']))));
        const top = [...report.ownership].sort((a, b) => b.expected - a.expected).slice(0, 20);
        fill('dash-ownership', el('h4', {}, 'Projected ownership (top 20)'),
            scroll(table(['Player', 'Band', 'Known holders', `Projected (${pct(report.parameters.interval, 0)} interval)`],
                top.map(o => [name(o.player_id), o.band, o.known,
                    `${pct(o.expected)} (${pct(o.low)}–${pct(o.high)})`]))));
    }

    function renderPlan(result) {
        const plan = result.plan;
        if (!plan) {
            fill('dash-plan', el('p', { class: 'dash-note' },
                'No season plan: prospects for later events are missing in season.json, so there is no preservation advice. This event was optimized alone.'));
            return;
        }
        const chosen = plan.projections.find(p => p.policy === plan.chosen);
        fill('dash-plan',
            el('p', {}, `Chosen policy: ${plan.chosen} (season objective: ${optionText('dash-season-objective', plan.objective)}). `,
                'Policies within two paired standard errors tie; a tie spends fewer tokens now.'),
            table(['Policy', 'Season pts', 'This event', 'Later', 'Unused tokens', 'P(season top-3)', 'Season payout', 'Verdict'],
                plan.projections.map(p => [p.policy, pm(p.season_expected_points, p.season_points_se),
                    num(p.event_expected_points), num(p.future_expected_points), num(p.expected_unused_tokens, 2),
                    pct(p.p_season_top3), pm(p.expected_season_payout_cents, p.season_payout_se_cents, money),
                    p.policy === plan.chosen ? 'chosen' : (p.tie_with_best ? 'tie' : `gap ${pm(p.gap_to_best, p.gap_se)}`)])),
            chosen && chosen.rival_gaps.length ? [el('h4', {}, 'Gaps to nearby rivals'),
                table(['Entry', 'Gap now', 'Expected final gap', 'P(finish ahead)'],
                    chosen.rival_gaps.map(g => [g.entry_id, g.current_gap,
                        pm(g.expected_final_gap, g.final_gap_se), pct(g.p_finish_ahead)]))] : null,
            chosen && chosen.notes.length ? el('ul', { class: 'dash-warnings' }, chosen.notes.map(n => el('li', {}, n))) : null,
            el('h4', {}, 'Band tokens: now versus later'),
            table(['Bank', 'Band', 'Left', 'Planned', 'Gain now', 'Value later', 'Advice', 'Why'],
                plan.token_costs.map(c => [c.bank, c.band, c.remaining, c.planned_spend, num(c.gain_now),
                    pm(c.value_later, c.value_later_se), c.advice, withNames(c.explanation)])),
            el('h4', {}, 'Player uses: spend or preserve'),
            table(['Player', 'Uses left', 'In plan', 'Edge now', 'Value later', 'Advice', 'Why'],
                plan.use_costs.map(c => [name(c.player_id), c.uses_left, c.in_plan ? 'yes' : 'no',
                    num(c.edge_now), pm(c.value_later, c.value_later_se), c.advice, withNames(c.explanation)])));
    }

    function renderVersions(result) {
        const v = result.versions;
        const provider = result.provider;
        const provisional = v.rules.decisions.filter(d => d.status !== 'resolved').length;
        const tally = rows => rows.length ? rows.map(r => `${r.value} (${r.count})`).join(', ') : 'none';
        fill('dash-versions',
            el('p', { class: 'dash-notice' }, result.notice),
            table(['Item', 'Value'], [
                ['Server clock', when(result.now)],
                ['Information cutoff', when(result.cutoff)],
                ['Latest prediction cutoff', when(provider.latest_prediction_cutoff)],
                ['Deadline', when(result.deadline)],
                ['Tournament start (later of start date 00:00 UTC and deadline)', when(result.starts_at)],
                ['Model artifact', `${v.artifact} (sha256 ${v.artifact_sha256.slice(0, 16)}…)`],
                ['Model versions', tally(provider.model_versions)],
                ['Calibration (per prediction)', tally(provider.calibration_versions)],
                ['Scenarios', `${v.scenarios.simulations} runs, seed ${v.scenarios.seed}, digest ${v.scenario_digest.slice(0, 16)}…`],
                ['Withdrawal model', `${v.scenarios.withdrawal_model}; ${v.scenarios.withdrawal_probabilities.length} listed players`],
                ['Rule register', `${v.rules.register_version}; ${provisional} provisional decisions`],
                ['Ledger history', `${v.ledger_history_digest.slice(0, 16)}…`],
                ['Draw source', `${v.draw_provenance.source} ${v.draw_provenance.source_version}`],
                ['First-day ranking snapshots', v.ranking_snapshots],
                ['Missing provider coverage', tally(provider.missing_coverage)],
                ['Provider warnings', tally(provider.warnings)],
            ]),
            el('h4', {}, 'Coverage warnings'),
            el('ul', { class: 'dash-warnings' }, result.coverage_warnings.map(w => el('li', {}, w))));
    }

    function renderHistory(view) {
        const refresh = view.refresh;
        fill('dash-refresh',
            el('p', { class: 'dash-note' },
                'Refreshes happen only when you ask, or at a configured schedule slot. A refresh never rewrites an earlier snapshot. ',
                view.store.configured
                    ? `${view.store.this_event} stored snapshot(s) for this event; chain head ${view.store.head.slice(0, 16)}….`
                    : 'Snapshots are not stored: create a "history" folder in the pool directory to keep them.'),
            refresh ? el('p', {}, `Schedule: ${refresh.schedule.length ? refresh.schedule.map(when).join(', ') : 'none configured'}. `,
                `Next slot: ${when(refresh.next_scheduled)}. Status: ${REFRESH_REASONS[refresh.reason] || refresh.reason}.`) : null,
            view.retroactive.length ? [el('h4', {}, 'Snapshots whose inputs would now replay differently'),
                el('ul', { class: 'dash-warnings' }, view.retroactive.map(r =>
                    el('li', {}, `${r.snapshot_id.slice(0, 12)}… (cutoff ${when(r.cutoff)}): ${REPLAY_REASONS[r.reason] || r.reason}`)))] : null);
        fill('dash-snapshots', view.snapshots.length ? [el('h4', {}, 'Snapshots'),
            scroll(table(['Created', 'Cutoff', 'Trigger', 'Primaries', 'Expected points', 'P(top-3)', 'Model', 'Calibration', 'ID'],
                view.snapshots.map(s => [when(s.created_at), when(s.cutoff),
                    s.trigger === 'schedule' ? `schedule (${when(s.scheduled_for)})` : 'your request',
                    s.pairs.map(p => selection(p.primary)).join(', '),
                    pm(s.expected_points, s.points_se), pct(s.p_top3),
                    `${s.versions.artifact} [${s.versions.model_versions.join(', ') || 'none'}]`,
                    s.versions.calibration_versions.join(', ') || 'none',
                    `${s.snapshot_id.slice(0, 12)}…`])))] : null);
        fill('dash-changes', view.changes.length ? [el('h4', {}, 'What changed between snapshots'),
            el('ol', {}, view.changes.map(c => el('li', {}, c.summary.join(' '),
                c.primaries_in.length ? ` In: ${c.primaries_in.map(name).join(', ')}.` : '',
                c.primaries_out.length ? ` Out: ${c.primaries_out.map(name).join(', ')}.` : '')))] : null);
        const m = view.monitoring;
        const finding = f => el('li', {}, `${f.subject}: ${f.detail}`);
        const option = m.baseline_option;
        fill('dash-monitoring', el('h4', {}, `Probability diagnostics (${m.model_version || 'no model'})`),
            view.monitoring_notes.map(n => el('p', { class: 'dash-note' }, n)),
            m.cohorts.length ? scroll(table(['Cohort', 'Matches', 'Events', 'Log loss', 'Brier', 'ECE', 'Mean predicted − observed', 'Status'],
                m.cohorts.map(c => [c.cohort.key === 'all' ? 'all' : `${c.cohort.key} = ${c.cohort.value}`,
                    c.summary.matches, c.summary.events, num(c.summary.log_loss, 3), num(c.summary.brier, 3),
                    num(c.summary.ece, 3), num(c.summary.calibration_in_the_large, 3), c.status]))) : null,
            m.coverage && m.coverage.eligible !== undefined
                ? el('p', {}, `Coverage: ${m.coverage.scored} of ${m.coverage.eligible} verified matches predicted (${pct(m.coverage.rate)}); ${m.coverage.unverified_outcomes} unverified result(s) are not scored.`) : null,
            m.ownership.mae !== null ? el('p', {}, `Ownership error: mean absolute ${pct(m.ownership.mae)} over ${m.ownership.events} event(s).`) : null,
            m.warnings.length ? [el('h4', {}, 'Warnings'), el('ul', { class: 'dash-warnings' }, m.warnings.map(finding))] : el('p', {}, 'No warnings.'),
            m.cautions.length ? [el('h4', {}, 'Cautions (small samples: no alarm)'), el('ul', {}, m.cautions.map(finding))] : null,
            option ? el('p', { class: 'dash-banner' }, option.available
                ? `Named baseline available: ${option.name} (${option.model_version}). ${option.note}`
                : option.note) : null);
        const models = view.models;
        fill('dash-models', el('h4', {}, 'Model versions'),
            el('p', {}, `Active: ${models.active || 'none promoted'}. Promoted: ${models.promoted.join(', ') || 'none'}. `,
                models.reference ? `Promotion reference log loss ${num(models.reference.log_loss, 3)} on a holdout from ${when(models.reference.test_start)}.` : ''),
            models.entries.length ? scroll(table(['When', 'Action', 'Version', 'By', 'Reason'],
                models.entries.map(e => [when(e.at), e.action, e.model_version, e.actor, e.reason || '']))) : null);
        show('dash-history-panel');
    }

    async function loadHistory() {
        const context = selectionContext();
        const view = await postJson('/api/pool/history', { event_id: context.event, allow_provisional: provisional() });
        if (!current(context)) return;
        Object.assign(state.names, view.names || {});
        renderHistory(view);
    }

    function renderDecision(result) {
        Object.assign(state.names, result.names || {});
        const previous = state.previous[result.event_id];
        state.decision = result;
        renderSeason({ ...result.season, names: result.names });
        fill('dash-metrics', renderMetrics(result.recommendation));
        fill('dash-pairs', renderPairs(result));
        fill('dash-alternatives', renderAlternatives(result));
        renderCompare(result);
        renderImpact(result, previous);
        renderRivals(result);
        renderPlan(result);
        renderVersions(result);
        state.previous[result.event_id] = result;
        ['dash-recommendation-panel', 'dash-rivals-panel', 'dash-plan-panel', 'dash-versions-panel']
            .forEach(id => show(id));
    }

    async function decide() {
        if (state.deciding) return;
        if (!state.draw || state.drawEvent !== eventId()) {
            setStatus('Import this event\'s draw first.', 'warn');
            return;
        }
        state.deciding = true;
        const token = ++state.decisionToken;
        try {
            await runDecision(token);
        } finally {
            state.deciding = false;
        }
    }

    async function runDecision(token) {
        const context = selectionContext();
        const latest = () => current(context) && token === state.decisionToken;
        const draw = state.draw;
        const rankings = await readRankings();
        if (!latest()) return;
        state.rankings = rankings;
        setStatus('Simulating scenarios, rival sheets and the season plan…');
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
            const kept = result.history && result.history.stored ? ' Snapshot stored.' : '';
            setStatus(`Recommendation refreshed.${kept} Review it, then send your sheet yourself.`);
            try {
                await loadHistory();
            } catch (failure) {
                if (!latest()) return;
                // Keep the new recommendation, but never leave an older history on screen.
                show('dash-history-panel', false);
                setStatus(`Recommendation refreshed.${kept} The history view could not be `
                    + `reloaded: ${explain(failure.code || failure.message)} Review the sheet, then send it yourself.`,
                    'warn');
            }
        } catch (error) {
            if (!latest()) return;
            if (error.code === 'deadline_passed') await loadSeason().catch(() => {});
            throw error;
        }
    }

    document.addEventListener('DOMContentLoaded', () => {
        if (!$('pool-dashboard')) return;
        $('dash-preview').addEventListener('click', e => busy(e.currentTarget, importDraw));
        $('dash-season').addEventListener('click', e => busy(e.currentTarget, loadSeason));
        $('dash-decide').addEventListener('click', e => busy(e.currentTarget, decide));
        $('dash-history').addEventListener('click', e => busy(e.currentTarget, loadHistory));
        $('dash-event').addEventListener('change', () => {
            // Results belong to one event: drop the active ones, keep per-event history and locks.
            state.generation += 1;
            state.decision = null;
            state.draw = null;
            state.drawEvent = null;
            fill('dash-draw');
            ['dash-season-panel', 'dash-event-panel', 'dash-recommendation-panel',
             'dash-compare-panel', 'dash-rivals-panel', 'dash-plan-panel', 'dash-versions-panel',
             'dash-history-panel']
                .forEach(id => show(id, false));
            $('dash-decide').dataset.locked = 'false';
            $('dash-decide').disabled = state.deciding;
            show('dash-mode', false);
            setStatus('Event changed: import its draw and load the season.');
        });
        loadStatus();
    });
})();

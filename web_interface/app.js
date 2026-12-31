// The Match, Draw, Player and Budget team pages. The Pool page is in dashboard.js.

const APP_MESSAGES = {
    players_file_not_found: 'There is no player list for this tournament and division. Choose another one.',
    bracket_file_not_found: 'There is no bracket for this tournament and division. Choose another one.',
    unknown_tournament: 'This tournament no longer exists. Reload the page.',
    unknown_player: 'A chosen player is not in this tournament. Reload the page and choose again.',
    invalid_player_data: 'The player file for this tournament is damaged and cannot be used. Choose another tournament.',
    invalid_bracket_data: 'The bracket file for this tournament is damaged and cannot be used. Choose another tournament.',
    invalid_budget: 'Enter the budget as a whole number above zero, for example 100000.',
    budget_too_small: 'No full team fits this budget. Raise the budget or choose a smaller team.',
    invalid_team_size: 'This tournament has too few players for that team size. Choose a smaller team.',
    insufficient_scored_players: 'Too few players in this tournament have points for that team size. Choose a smaller team.',
    busy: 'The app is still working on something else. Try again in a moment.',
    job_timeout: 'This took too long and was stopped. Try a smaller team or fewer simulations.',
    job_resource_limit: 'This needed too much memory or time and was stopped. Try a smaller team or fewer simulations.',
    app_not_answering: 'The app is not answering. Check that it is still running in its terminal window, then reload this page.',
};

const SURFACES = { wimby: 'grass', rg: 'clay', us: 'hard', au: 'hard' };

function explainError(code) {
    return APP_MESSAGES[code]
        || `Something went wrong (${code || 'no details'}). Reload the page and try again.`;
}

// Player names come from data files: they are only ever added as text, never as markup.
function make(tag, className, ...children) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.append(...children.map(child => child instanceof Node ? child : String(child)));
    return node;
}

function fact(label, value) {
    return make('div', '', make('dt', '', label), make('dd', '', value));
}

function percent(share) {
    return `${(share * 100).toFixed(1)}%`;
}

// "C. Alcaraz", "C.ALCARAZ" and "c alcaraz" all compare equal.
function searchKey(name) {
    return name.normalize('NFD').toLowerCase().replace(/[^a-z0-9]/g, '');
}

function formatNumber(value) {
    return Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 });
}

async function fetchJson(path, options) {
    let response;
    try {
        response = await fetch(path, options);
    } catch (error) {
        throw new Error(explainError('app_not_answering'));
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(explainError(data.error));
    return data;
}

function postJson(path, body) {
    return fetchJson(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
    });
}

const QUARTERS = ['Top quarter', 'Second quarter', 'Third quarter', 'Bottom quarter'];
const MESSAGE_AREAS = ['match-message', 'bracket-message', 'player-message', 'team-message'];

class TennisPredictionApp {
    constructor() {
        this.tournaments = [];
        this.currentTournament = null;
        this.currentGender = 'female';
        this.players = [];
        this.bracket = null;
        this.quarter = 'all';
        this.selection = 0;  // bumped on every tournament or division change
        this.request = 0;    // bumped whenever a shown result stops matching the inputs
        this.init();
    }

    init() {
        this.setupEventListeners();
        this.loadTournaments();
        this.showTab('pool-dashboard');
    }

    setupEventListeners() {
        document.querySelectorAll('.nav-tab').forEach(tab => {
            tab.addEventListener('click', () => {
                this.showTab(tab.dataset.tab);
                window.scrollTo(0, 0);
            });
        });

        const onSubmit = (id, work) => document.getElementById(id).addEventListener('submit', (e) => {
            e.preventDefault();
            work();
        });
        onSubmit('match-form', () => this.simulateMatch());
        onSubmit('team-form', () => this.runOptimization());
        onSubmit('player-form', () => this.findPlayer());

        document.getElementById('player1-select').addEventListener('change', (e) => {
            this.updatePlayerStats('player1-stats', e.target.value);
        });
        document.getElementById('player2-select').addEventListener('change', (e) => {
            this.updatePlayerStats('player2-stats', e.target.value);
        });

        // Results describe the inputs they were computed from: hide them when those change.
        ['player1-select', 'player2-select', 'sets-to-win', 'simulation-count',
         'tournament-surface', 'budget', 'team-size'].forEach(id => {
            document.getElementById(id).addEventListener('input', () => this.hideResults());
        });

        // Every page with a tournament and a division shares one selection.
        document.querySelectorAll('[data-pick="tournament"]').forEach(select => {
            select.addEventListener('change', () => {
                this.selectTournament(select.value, this.currentGender);
            });
        });
        document.querySelectorAll('[data-pick="gender"]').forEach(select => {
            select.addEventListener('change', () => {
                this.selectTournament(this.currentTournament, select.value);
            });
        });

        document.querySelectorAll('#quarter-filter button').forEach(button => {
            button.addEventListener('click', () => {
                this.quarter = button.dataset.quarter;
                this.displayBracket();
            });
        });

        document.getElementById('player-search').addEventListener('input', (e) => {
            this.searchPlayers(e.target.value);
        });
    }

    showTab(tabId) {
        document.querySelectorAll('.tab-content').forEach(tab => {
            tab.classList.toggle('active', tab.id === tabId);
        });
        document.querySelectorAll('.nav-tab').forEach(tab => {
            const active = tab.dataset.tab === tabId;
            tab.classList.toggle('active', active);
            if (active) tab.setAttribute('aria-current', 'page');
            else tab.removeAttribute('aria-current');
        });

        if (tabId === 'bracket-view') this.loadBracket();
    }

    // Shows one message on a page; an empty text removes it.
    say(areaId, text, kind = 'error') {
        const area = document.getElementById(areaId);
        area.textContent = text;
        area.dataset.kind = kind;
        if (text && kind === 'error') area.scrollIntoView({ block: 'nearest' });
    }

    async loadTournaments() {
        let problem = '';
        try {
            this.tournaments = await fetchJson('/api/tournaments');
            if (!this.tournaments.length) {
                problem = 'No tournament files were found. Start the app from the project folder.';
            }
        } catch (error) {
            problem = error.message;
        }
        if (problem) {
            MESSAGE_AREAS.forEach(id => this.say(id, problem));
            return;
        }
        document.querySelectorAll('[data-pick="tournament"]').forEach(select => {
            select.replaceChildren(
                ...this.tournaments.map(tournament => new Option(tournament.name, tournament.id)));
        });
        this.selectTournament(this.tournaments[0].id, this.currentGender);
    }

    hideResults() {
        this.request += 1;
        document.getElementById('match-results').hidden = true;
        document.getElementById('match-empty').hidden = false;
        document.getElementById('optimization-results').hidden = true;
        document.getElementById('team-empty').hidden = false;
        // A failed player list still matters after an input changes; other messages do not.
        this.say('match-message', this.playersProblem || '');
        this.say('team-message', '');
    }

    // The one place that changes the tournament or division, for every page.
    selectTournament(tournamentId, gender) {
        const tournament = this.tournaments.find(t => t.id === tournamentId);
        if (!tournament) return;

        const available = { female: tournament.has_female, male: tournament.has_male };
        if (!available[gender]) gender = gender === 'male' ? 'female' : 'male';
        this.currentTournament = tournamentId;
        this.currentGender = gender;
        this.selection += 1;

        document.querySelectorAll('[data-pick="tournament"]').forEach(select => {
            select.value = tournamentId;
        });
        document.querySelectorAll('[data-pick="gender"]').forEach(select => {
            [...select.options].forEach(option => {
                option.disabled = !available[option.value];
            });
            select.value = gender;
        });

        // Start from this tournament's own conditions; both can still be changed.
        const slug = tournamentId.split('/')[1].replace(/\d+$/, '');
        if (SURFACES[slug]) document.getElementById('tournament-surface').value = SURFACES[slug];
        document.getElementById('sets-to-win').value = gender === 'male' ? '3' : '2';

        // Nothing from the previous selection may stay on screen.
        this.players = [];
        this.playersProblem = '';
        this.bracket = null;
        this.quarter = 'all';
        this.populatePlayerSelectors();
        this.hideResults();
        this.clearPlayer();
        this.say('bracket-message', '');
        this.displayBracket();

        this.loadPlayers();
        if (document.getElementById('bracket-view').classList.contains('active')) {
            this.loadBracket();
        }
    }

    async loadPlayers() {
        const selection = this.selection;
        this.say('match-message', 'Loading the player list…', 'busy');
        this.say('player-message', 'Loading the player list…', 'busy');

        try {
            const players = await fetchJson(`/api/players/${this.currentTournament}/${this.currentGender}`);
            if (selection !== this.selection) return;
            this.players = players;
            this.populatePlayerSelectors();
            this.say('match-message', '');
            this.say('player-message', '');
            this.searchPlayers(document.getElementById('player-search').value);
            this.displayBracket();
        } catch (error) {
            if (selection !== this.selection) return;
            this.playersProblem = error.message;
            this.say('match-message', error.message);
            this.say('player-message', error.message);
        }
    }

    populatePlayerSelectors() {
        ['player1-select', 'player2-select'].forEach(selectorId => {
            document.getElementById(selectorId).replaceChildren(new Option('Choose a player', ''),
                ...this.players.map(player => new Option(`${player.name} (${player.seed})`, player.name)));
        });
        document.getElementById('player1-stats').replaceChildren();
        document.getElementById('player2-stats').replaceChildren();
    }

    updatePlayerStats(statsElementId, playerName) {
        const player = this.players.find(p => p.name === playerName);
        document.getElementById(statsElementId).replaceChildren(...(player ? this.playerFacts(player) : []));
    }

    playerFacts(player) {
        return [
            fact('Place in list', player.seed),
            fact('Cost', `$${player.cost.toLocaleString()}`),
            fact('Boost', percent(player.p_factor)),
            fact('Weakness', percent(player.n_factor)),
        ];
    }

    // Runs one request for a button: no second click, and no answer to inputs that changed.
    async run(buttonId, areaId, waiting, path, body, display) {
        this.hideResults();
        const request = this.request;
        const button = document.getElementById(buttonId);
        button.disabled = true;
        this.say(areaId, waiting, 'busy');
        try {
            const results = await postJson(path, body);
            if (request !== this.request) return;
            this.say(areaId, '');
            display(results);
        } catch (error) {
            if (request === this.request) this.say(areaId, error.message);
        } finally {
            button.disabled = false;
        }
    }

    reveal(resultsId, emptyId) {
        document.getElementById(emptyId).hidden = true;
        const results = document.getElementById(resultsId);
        results.hidden = false;
        results.focus({ preventScroll: true });
        results.scrollIntoView({ block: 'nearest' });
    }

    async simulateMatch() {
        const player1Name = document.getElementById('player1-select').value;
        const player2Name = document.getElementById('player2-select').value;

        if (this.playersProblem) {
            this.say('match-message', this.playersProblem);
            return;
        }
        if (!player1Name || !player2Name) {
            this.say('match-message', 'Choose both players first.');
            return;
        }
        if (player1Name === player2Name) {
            this.say('match-message', 'Choose two different players.');
            return;
        }

        await this.run('simulate-match', 'match-message', 'Simulating the match…', '/api/simulate-match', {
            tournament_path: this.currentTournament,
            gender: this.currentGender,
            player1_name: player1Name,
            player2_name: player2Name,
            sets_to_win: parseInt(document.getElementById('sets-to-win').value),
            num_simulations: parseInt(document.getElementById('simulation-count').value),
            surface: document.getElementById('tournament-surface').value
        }, results => this.displayMatchResults(results, player1Name, player2Name));
    }

    displayMatchResults(results, player1Name, player2Name) {
        const total = results.player1_wins + results.player2_wins;
        document.getElementById('prob-fill').style.width = `${results.player1_win_percentage}%`;
        document.getElementById('player1-prob').textContent = player1Name;
        document.getElementById('player2-prob').textContent = player2Name;
        const wins = (count, share) => [`${share}%`,
            make('small', '', ` won ${count.toLocaleString()} of ${total.toLocaleString()}`)];
        document.getElementById('p1-wins')
            .replaceChildren(...wins(results.player1_wins, results.player1_win_percentage));
        document.getElementById('p2-wins')
            .replaceChildren(...wins(results.player2_wins, results.player2_win_percentage));

        // The factors are the only thing that tells two players apart in this simulation.
        const [first, second] = [player1Name, player2Name]
            .map(name => this.players.find(p => p.name === name));
        const note = document.getElementById('match-note');
        note.hidden = !(first && second && first.p_factor === second.p_factor
            && first.n_factor === second.n_factor);
        note.textContent = 'These two players have the same boost and weakness in this file, so the '
            + 'simulation cannot tell them apart. The result is a coin flip, not a prediction.';

        this.reveal('match-results', 'match-empty');
    }

    async loadBracket() {
        if (!this.currentTournament || this.bracket) return;

        const selection = this.selection;
        this.say('bracket-message', 'Loading the draw…', 'busy');
        try {
            const bracket = await fetchJson(`/api/bracket/${this.currentTournament}/${this.currentGender}`);
            if (selection !== this.selection) return;
            this.bracket = bracket;
            this.say('bracket-message', '');
            this.displayBracket();
        } catch (error) {
            if (selection === this.selection) this.say('bracket-message', error.message);
        }
    }

    displayBracket() {
        const display = document.getElementById('bracket-display');
        const summary = document.getElementById('bracket-summary');
        const filter = document.getElementById('quarter-filter');
        const matches = this.bracket ? this.bracket.matches || [] : [];
        // Only the draw files list every match in draw order; the old text files do not.
        const quarters = matches.length >= 16 && matches.length % 4 === 0 && !this.bracket.bracket_text;
        filter.hidden = !quarters;
        filter.querySelectorAll('button').forEach(button => {
            button.setAttribute('aria-pressed', String(button.dataset.quarter === this.quarter));
        });
        summary.textContent = '';
        display.replaceChildren();
        if (!this.bracket) return;

        if (!matches.length) {
            display.append(this.bracket.bracket_text
                ? make('pre', 'panel bracket-text', this.bracket.bracket_text)
                : make('div', 'panel empty', make('h2', '', 'No matches in this draw'),
                    make('p', '', 'Choose another tournament or division above.')));
            return;
        }

        const places = new Map(this.players.map(player => [searchKey(player.name), player.seed]));
        summary.textContent = `${matches.length} matches${quarters ? ' in draw order' : ''}.`
            + (places.size ? ' The number is the place in the player list. The top 32 are in bold.' : '');
        const line = name => {
            const place = places.get(searchKey(name));
            return make('div', place && place <= 32 ? 'top' : '', make('em', '', place || ''),
                make('span', '', name || 'Not known'));
        };
        const list = part => make('ul', 'matches', ...part.map(match => make('li', '',
            line(match.player1), line(match.player2),
            ...(match.status ? [make('small', '', match.status)] : []))));
        if (!quarters) {
            display.append(list(matches));
            return;
        }
        const size = matches.length / 4;
        QUARTERS.forEach((title, i) => {
            if (this.quarter !== 'all' && this.quarter !== String(i)) return;
            display.append(make('section', 'quarter', make('h2', '', title),
                list(matches.slice(i * size, (i + 1) * size))));
        });
    }

    clearPlayer() {
        document.getElementById('player-profile').hidden = true;
        document.getElementById('player-empty').hidden = false;
        document.getElementById('player-search').value = '';
        this.searchPlayers('');
    }

    matchingPlayers(query) {
        // The lists hold an initial and a surname, so "Carlos Alcaraz" also means "C. Alcaraz".
        const words = query.trim().split(/\s+/);
        const keys = [searchKey(query)];
        if (words.length > 1) keys.push(searchKey(words[0]).slice(0, 1) + searchKey(words.slice(1).join('')));
        return keys[0] ? this.players.filter(player =>
            keys.some(key => searchKey(player.name).includes(key))) : [];
    }

    searchPlayers(query) {
        const list = document.getElementById('search-results');
        const count = document.getElementById('search-count');
        list.replaceChildren();
        list.hidden = true;
        if (query.trim().length < 2) {
            count.textContent = 'Type at least two letters.';
            return;
        }
        if (!this.players.length) {
            count.textContent = 'The player list is not loaded, so there is nothing to search.';
            return;
        }

        const found = this.matchingPlayers(query);
        if (!found.length) {
            count.textContent = 'No player in this tournament matches. Try the surname only.';
            return;
        }
        count.textContent = found.length > 10
            ? `${found.length} players match. The first 10 are shown.`
            : `${found.length} ${found.length === 1 ? 'player matches' : 'players match'}. Choose one.`;
        list.replaceChildren(...found.slice(0, 10).map(player => {
            const button = make('button', '', `${player.name} (${player.seed})`);
            button.type = 'button';
            button.addEventListener('click', () => this.showPlayerProfile(player));
            return make('li', '', button);
        }));
        list.hidden = false;
    }

    // The button or the Enter key: open the only match, or show the choices.
    findPlayer() {
        const query = document.getElementById('player-search').value;
        this.searchPlayers(query);
        const found = query.trim().length < 2 ? [] : this.matchingPlayers(query);
        if (found.length === 1) this.showPlayerProfile(found[0]);
    }

    showPlayerProfile(player) {
        this.clearPlayer();
        document.getElementById('profile-name').textContent = player.name;
        document.getElementById('profile-facts').replaceChildren(...this.playerFacts(player));
        document.getElementById('player-empty').hidden = true;
        document.getElementById('player-profile').hidden = false;
        document.getElementById('profile-name').focus();
    }

    async runOptimization() {
        const budget = Number(document.getElementById('budget').value);

        if (!this.currentTournament) {
            this.say('team-message', 'No tournament is loaded. Check that the app was started from the project folder, then reload the page.');
            return;
        }
        if (!Number.isInteger(budget) || budget < 1) {
            this.say('team-message', explainError('invalid_budget'));
            return;
        }

        await this.run('run-optimization', 'team-message', 'Looking for the best team…', '/api/optimize-team', {
            tournament_path: this.currentTournament,
            gender: this.currentGender,
            budget: budget,
            team_size: parseInt(document.getElementById('team-size').value)
        }, results => this.displayOptimizationResults(results));
    }

    displayOptimizationResults(results) {
        document.getElementById('total-score').textContent = formatNumber(results.total_score);
        document.getElementById('total-cost').textContent = `$${results.total_cost.toLocaleString()}`;
        document.getElementById('budget-used').textContent = `${results.budget_used}%`;
        document.getElementById('roster-grid').replaceChildren(...results.team_roster.map(player =>
            make('tr', '', make('td', 'short', player.name),
                make('td', 'num', player.seed),
                make('td', 'num', `$${player.cost.toLocaleString()}`),
                make('td', 'num', formatNumber(player.points)),
                make('td', 'num', percent(player.p_factor)))));
        this.reveal('optimization-results', 'team-empty');
    }
}

// Initialize the app when the page loads
document.addEventListener('DOMContentLoaded', () => {
    new TennisPredictionApp();
});

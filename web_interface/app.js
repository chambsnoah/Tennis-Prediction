// Tennis Prediction System - Frontend JavaScript
// Handles all user interactions and API calls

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

// Player names come from data files: never let one act as page markup.
function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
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

class TennisPredictionApp {
    constructor() {
        this.tournaments = [];
        this.currentTournament = null;
        this.currentGender = 'female';
        this.players = [];
        this.selection = 0;  // bumped on every tournament or division change
        this.request = 0;    // bumped whenever a shown result stops matching the inputs
        this.loading = 0;    // open requests behind the loading overlay
        this.init();
    }

    init() {
        this.setupEventListeners();
        this.loadTournaments();
        this.showTab('pool-dashboard');
    }

    setupEventListeners() {
        // Tab navigation
        document.querySelectorAll('.nav-tab').forEach(tab => {
            tab.addEventListener('click', (e) => {
                const tabId = e.currentTarget.dataset.tab;
                this.showTab(tabId);
            });
        });

        // Match prediction events
        document.getElementById('simulate-match').addEventListener('click', () => {
            this.simulateMatch();
        });

        // Player selection events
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

        // Tournament selection events: both tabs share one selection
        ['tournament-select', 'opt-tournament'].forEach(id => {
            document.getElementById(id).addEventListener('change', (e) => {
                this.selectTournament(e.target.value, this.currentGender);
            });
        });

        ['gender-select', 'opt-gender'].forEach(id => {
            document.getElementById(id).addEventListener('change', (e) => {
                this.selectTournament(this.currentTournament, e.target.value);
            });
        });

        // Optimization events
        document.getElementById('run-optimization').addEventListener('click', () => {
            this.runOptimization();
        });

        // Player search
        document.getElementById('player-search').addEventListener('input', (e) => {
            this.searchPlayers(e.target.value);
        });
    }

    showTab(tabId) {
        // Hide all tabs
        document.querySelectorAll('.tab-content').forEach(tab => {
            tab.classList.remove('active');
        });

        document.querySelectorAll('.nav-tab').forEach(tab => {
            tab.classList.remove('active');
        });

        // Show selected tab
        document.getElementById(tabId).classList.add('active');
        document.querySelector(`[data-tab="${tabId}"]`).classList.add('active');

        // Load data for specific tabs
        if (tabId === 'bracket-view') {
            this.loadBracket();
        }
    }

    showLoading(show = true) {
        this.loading += show ? 1 : -1;
        document.getElementById('loading-overlay').classList.toggle('show', this.loading > 0);
    }

    async loadTournaments() {
        try {
            this.tournaments = await fetchJson('/api/tournaments');
        } catch (error) {
            this.showError(error.message);
            return;
        }
        if (!this.tournaments.length) {
            this.showError('No tournament files were found. Start the app from the project folder.');
            return;
        }
        ['tournament-select', 'opt-tournament'].forEach(selectorId => {
            document.getElementById(selectorId).replaceChildren(
                ...this.tournaments.map(tournament => new Option(tournament.name, tournament.id)));
        });
        this.selectTournament(this.tournaments[0].id, this.currentGender);
    }

    hideResults() {
        this.request += 1;
        document.getElementById('match-results').style.display = 'none';
        document.getElementById('optimization-results').style.display = 'none';
    }

    // The one place that changes the tournament or division, for every tab.
    selectTournament(tournamentId, gender) {
        const tournament = this.tournaments.find(t => t.id === tournamentId);
        if (!tournament) return;

        const available = { female: tournament.has_female, male: tournament.has_male };
        if (!available[gender]) gender = gender === 'male' ? 'female' : 'male';
        this.currentTournament = tournamentId;
        this.currentGender = gender;
        this.selection += 1;

        ['tournament-select', 'opt-tournament'].forEach(id => {
            document.getElementById(id).value = tournamentId;
        });
        ['gender-select', 'opt-gender'].forEach(id => {
            const select = document.getElementById(id);
            [...select.options].forEach(option => {
                option.disabled = !available[option.value];
            });
            select.value = gender;
        });
        const division = gender === 'male' ? "Men's Singles" : "Women's Singles";
        document.querySelectorAll('.selection-note').forEach(note => {
            note.textContent = `Players from ${tournament.name}, ${division}. `
                + 'To change this, use the Tournament Bracket tab.';
        });

        // Start from this tournament's own conditions; both can still be changed.
        const slug = tournamentId.split('/')[1].replace(/\d+$/, '');
        if (SURFACES[slug]) document.getElementById('tournament-surface').value = SURFACES[slug];
        document.getElementById('sets-to-win').value = gender === 'male' ? '3' : '2';

        // Nothing from the previous selection may stay on screen.
        this.players = [];
        this.populatePlayerSelectors();
        this.hideResults();
        document.getElementById('player-profile').style.display = 'none';
        document.getElementById('search-results').style.display = 'none';
        document.getElementById('player-search').value = '';
        document.getElementById('bracket-display').replaceChildren();

        this.loadPlayers();
        if (document.getElementById('bracket-view').classList.contains('active')) {
            this.loadBracket();
        }
    }

    async loadPlayers() {
        const selection = this.selection;
        this.showLoading(true);

        try {
            const players = await fetchJson(`/api/players/${this.currentTournament}/${this.currentGender}`);
            if (selection !== this.selection) return;
            this.players = players;
            this.populatePlayerSelectors();
        } catch (error) {
            if (selection === this.selection) this.showError(error.message);
        } finally {
            this.showLoading(false);
        }
    }

    populatePlayerSelectors() {
        const selectors = ['player1-select', 'player2-select'];
        
        selectors.forEach(selectorId => {
            const select = document.getElementById(selectorId);
            select.replaceChildren(new Option('Select Player', ''),
                ...this.players.map(player => new Option(`${player.name} (${player.seed})`, player.name)));
        });

        // Clear previous stats
        document.getElementById('player1-stats').innerHTML = '';
        document.getElementById('player2-stats').innerHTML = '';
    }

    updatePlayerStats(statsElementId, playerName) {
        const statsElement = document.getElementById(statsElementId);
        
        if (!playerName) {
            statsElement.innerHTML = '';
            return;
        }

        const player = this.players.find(p => p.name === playerName);
        if (!player) return;

        statsElement.innerHTML = `
            <div class="stat-item">
                <span class="stat-label">Rank:</span>
                <span class="stat-value">#${player.seed}</span>
            </div>
            <div class="stat-item">
                <span class="stat-label">Cost:</span>
                <span class="stat-value">$${player.cost.toLocaleString()}</span>
            </div>
            <div class="stat-item">
                <span class="stat-label">P-Factor:</span>
                <span class="stat-value">${(player.p_factor * 100).toFixed(1)}%</span>
            </div>
            <div class="stat-item">
                <span class="stat-label">N-Factor:</span>
                <span class="stat-value">${(player.n_factor * 100).toFixed(1)}%</span>
            </div>
        `;
    }

    async simulateMatch() {
        const player1Name = document.getElementById('player1-select').value;
        const player2Name = document.getElementById('player2-select').value;
        const setsToWin = parseInt(document.getElementById('sets-to-win').value);
        const numSimulations = parseInt(document.getElementById('simulation-count').value);
        const surface = document.getElementById('tournament-surface').value;

        if (!player1Name || !player2Name) {
            this.showError('Please select both players');
            return;
        }

        if (player1Name === player2Name) {
            this.showError('Please select different players');
            return;
        }

        this.hideResults();
        const request = this.request;
        this.showLoading(true);

        try {
            const results = await postJson('/api/simulate-match', {
                tournament_path: this.currentTournament,
                gender: this.currentGender,
                player1_name: player1Name,
                player2_name: player2Name,
                sets_to_win: setsToWin,
                num_simulations: numSimulations,
                surface: surface
            });
            if (request === this.request) this.displayMatchResults(results, player1Name, player2Name);
        } catch (error) {
            if (request === this.request) this.showError(error.message);
        } finally {
            this.showLoading(false);
        }
    }

    displayMatchResults(results, player1Name, player2Name) {
        // Show results section
        document.getElementById('match-results').style.display = 'block';
        document.querySelector('#match-results h3').textContent = 'Unvalidated Heuristic Results';

        // Update probability bar
        const probFill = document.getElementById('prob-fill');
        const player1Prob = document.getElementById('player1-prob');
        const player2Prob = document.getElementById('player2-prob');

        probFill.style.width = `${results.player1_win_percentage}%`;
        player1Prob.textContent = `${player1Name}: ${results.player1_win_percentage}%`;
        player2Prob.textContent = `${player2Name}: ${results.player2_win_percentage}%`;

        // The factors are the only thing that tells two players apart in this simulation.
        const [first, second] = [player1Name, player2Name]
            .map(name => this.players.find(p => p.name === name));
        const note = document.getElementById('match-note');
        note.hidden = !(first && second && first.p_factor === second.p_factor
            && first.n_factor === second.n_factor);
        note.textContent = 'These two players have the same factors in this file, so the simulation '
            + 'cannot tell them apart. The result is a coin flip, not a prediction.';

        // Update player names in results
        document.getElementById('p1-name').textContent = player1Name;
        document.getElementById('p2-name').textContent = player2Name;
        document.getElementById('detailed-p1-name').textContent = player1Name;
        document.getElementById('detailed-p2-name').textContent = player2Name;

        // Update match statistics
        document.getElementById('p1-wins').textContent = results.player1_wins;
        document.getElementById('p2-wins').textContent = results.player2_wins;

        // Update detailed statistics table
        const detailedStatsBody = document.getElementById('detailed-stats-body');
        detailedStatsBody.innerHTML = `
            <tr>
                <td colspan="3">Score, statistics and duration forecasts unavailable:
                    no validated model-to-serve mapping. Win results use synthetic
                    serve inputs, not calibrated model probabilities.</td>
            </tr>
            <tr>
                <td>Unvalidated Heuristic Win Percentage</td>
                <td>${results.player1_win_percentage}%</td>
                <td>${results.player2_win_percentage}%</td>
            </tr>
        `;

        // Scroll to results
        document.getElementById('match-results').scrollIntoView({ behavior: 'smooth' });
    }

    async loadBracket() {
        if (!this.currentTournament) return;

        const selection = this.selection;
        const bracketDisplay = document.getElementById('bracket-display');
        this.showLoading(true);

        try {
            const bracketData = await fetchJson(`/api/bracket/${this.currentTournament}/${this.currentGender}`);
            if (selection === this.selection) this.displayBracket(bracketData);
        } catch (error) {
            if (selection === this.selection) bracketDisplay.textContent = error.message;
        } finally {
            this.showLoading(false);
        }
    }

    displayBracket(bracketData) {
        const bracketDisplay = document.getElementById('bracket-display');

        if (bracketData.matches && bracketData.matches.length > 0) {
            bracketDisplay.innerHTML = bracketData.matches.map(match => `
                <div class="bracket-match">
                    <div class="match-players">
                        <div class="player-name">${escapeHtml(match.player1)}</div>
                        <div class="player-name">${escapeHtml(match.player2)}</div>
                    </div>
                    <div class="match-info">
                        <span class="match-round">${escapeHtml(match.round)}</span>
                        <span class="match-status">${escapeHtml(match.status)}</span>
                    </div>
                </div>
            `).join('');
        } else {
            // Fallback to raw text display
            bracketDisplay.innerHTML = `
                <div class="bracket-text">
                    <pre>${escapeHtml(bracketData.bracket_text || 'No bracket data available')}</pre>
                </div>
            `;
        }
    }

    searchPlayers(query) {
        const searchResults = document.getElementById('search-results');
        
        if (!query || query.length < 2) {
            searchResults.style.display = 'none';
            return;
        }

        // The lists hold an initial and a surname, so "Carlos Alcaraz" also means "C. Alcaraz".
        const words = query.trim().split(/\s+/);
        const keys = [searchKey(query)];
        if (words.length > 1) keys.push(searchKey(words[0]).slice(0, 1) + searchKey(words.slice(1).join('')));
        const filteredPlayers = keys[0] ? this.players.filter(player =>
            keys.some(key => searchKey(player.name).includes(key))) : [];

        if (filteredPlayers.length > 0) {
            searchResults.innerHTML = filteredPlayers.slice(0, 10).map(player => `
                <div class="search-result" data-player-name="${escapeHtml(player.name)}">
                    ${escapeHtml(player.name)} (Rank #${player.seed})
                </div>
            `).join('');

            // Add click handlers
            searchResults.querySelectorAll('.search-result').forEach(result => {
                result.addEventListener('click', (e) => {
                    const playerName = e.target.dataset.playerName;
                    this.showPlayerProfile(playerName);
                    searchResults.style.display = 'none';
                    document.getElementById('player-search').value = '';
                });
            });

            searchResults.style.display = 'block';
        } else {
            searchResults.innerHTML = '<div class="dash-note search-empty">No player in this tournament '
                + 'matches. Try the surname only.</div>';
            searchResults.style.display = 'block';
        }
    }

    showPlayerProfile(playerName) {
        const player = this.players.find(p => p.name === playerName);
        if (!player) return;

        const profileElement = document.getElementById('player-profile');
        
        // Update profile header
        document.getElementById('profile-name').textContent = player.name;
        document.getElementById('profile-seed').textContent = `Rank #${player.seed}`;
        document.getElementById('profile-cost').textContent = `$${player.cost.toLocaleString()}`;

        // Update performance factors
        const pFactorBar = document.getElementById('p-factor-bar');
        const nFactorBar = document.getElementById('n-factor-bar');
        const pFactorValue = document.getElementById('p-factor-value');
        const nFactorValue = document.getElementById('n-factor-value');

        const pFactorPercent = player.p_factor * 100;
        const nFactorPercent = player.n_factor * 100;

        pFactorBar.style.width = `${Math.min(pFactorPercent * 10, 100)}%`;
        nFactorBar.style.width = `${Math.min(nFactorPercent * 10, 100)}%`;
        pFactorValue.textContent = `${pFactorPercent.toFixed(1)}%`;
        nFactorValue.textContent = `${nFactorPercent.toFixed(1)}%`;

        profileElement.style.display = 'block';
    }

    async runOptimization() {
        const budget = Number(document.getElementById('budget').value);
        const teamSize = parseInt(document.getElementById('team-size').value);

        if (!this.currentTournament) {
            this.showError('Please select a tournament');
            return;
        }

        if (!Number.isInteger(budget) || budget < 1) {
            this.showError(explainError('invalid_budget'));
            return;
        }

        this.hideResults();
        const request = this.request;
        this.showLoading(true);

        try {
            const results = await postJson('/api/optimize-team', {
                tournament_path: this.currentTournament,
                gender: this.currentGender,
                budget: budget,
                team_size: teamSize
            });
            if (request === this.request) this.displayOptimizationResults(results);
        } catch (error) {
            if (request === this.request) this.showError(error.message);
        } finally {
            this.showLoading(false);
        }
    }

    displayOptimizationResults(results) {
        // Show results section
        document.getElementById('optimization-results').style.display = 'block';

        // Update summary statistics
        document.getElementById('total-score').textContent = formatNumber(results.total_score);
        document.getElementById('total-cost').textContent = `$${results.total_cost.toLocaleString()}`;
        document.getElementById('budget-used').textContent = `${results.budget_used}%`;

        // Update team roster
        const rosterGrid = document.getElementById('roster-grid');
        rosterGrid.innerHTML = results.team_roster.map(player => `
            <div class="roster-player">
                <div class="roster-player-name">${escapeHtml(player.name)}</div>
                <div class="roster-player-details">
                    <span>Rank #${player.seed}</span>
                    <span>$${player.cost.toLocaleString()}</span>
                </div>
                <div class="roster-player-details">
                    <span>${formatNumber(player.points)} pts</span>
                    <span>P: ${(player.p_factor * 100).toFixed(1)}%</span>
                </div>
            </div>
        `).join('');

        // Scroll to results
        document.getElementById('optimization-results').scrollIntoView({ behavior: 'smooth' });
    }

    showError(message) {
        // Simple error display - in a real app you'd want a proper notification system
        alert(message);
    }
}

// Initialize the app when the page loads
document.addEventListener('DOMContentLoaded', () => {
    new TennisPredictionApp();
});

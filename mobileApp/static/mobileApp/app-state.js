const appState = {
    user: null,
    authReady: false,
};
let defaultPlanButtonColor = document.documentElement.dataset.planButtonColor || '#2563eb';

const viewLogin = document.getElementById('viewLogin');
const viewMainMenu = document.getElementById('viewMainMenu');
const loginForm = document.getElementById('loginForm');
const menuItemLogout = document.getElementById('menuItemLogout');
const menuItemPlanos = document.getElementById('menuItemPlanos');
const modalSavedPlans = new bootstrap.Modal(document.getElementById('modalSavedPlans'));

function switchView(targetView) {
    if (targetView !== viewLogin && !appState.user) targetView = viewLogin;
    document.querySelectorAll('.app-view').forEach((view) => view.classList.toggle('active', view === targetView));
    document.getElementById('appScreen').scrollTop = 0;
}

function csrfToken() {
    return decodeURIComponent(document.cookie.split('; ').find((entry) => entry.startsWith('csrftoken='))?.slice(10) || '');
}


document.getElementById('togglePasswordBtn').addEventListener('click', () => {
    const password = document.getElementById('passwordInput');
    password.type = password.type === 'password' ? 'text' : 'password';
    document.getElementById('togglePasswordIcon').className = password.type === 'password' ? 'bi bi-eye' : 'bi bi-eye-slash';
});
menuItemPlanos.addEventListener('click', (event) => {
    event.preventDefault();
    if (!appState.user?.permissions.can_view) return;
    window.projectWorkspace?.showSaved();
});

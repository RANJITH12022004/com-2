
function onFactoryInstallationDateDisplayInput() {
    var disp = document.getElementById('factory-installation-date-display');
    var iso = document.getElementById('factory-installation-date');
    if (!disp || !iso) return;
    var raw = String(disp.value || '').trim();
    var m = raw.match(/^(\d{1,2})[\/\-](\d{1,2})[\/\-](\d{4})$/);
    if (!m) return;
    var dd = String(m[1]).padStart(2, '0');
    var mm = String(m[2]).padStart(2, '0');
    var yyyy = m[3];
    iso.value = yyyy + '-' + mm + '-' + dd;
}

function syncFactoryInstallationDateDisplayFromIso() {
    var disp = document.getElementById('factory-installation-date-display');
    var iso = document.getElementById('factory-installation-date');
    if (!disp || !iso) return;
    var v = String(iso.value || '').trim();
    var m = v.match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!m) return;
    disp.value = m[3] + '/' + m[2] + '/' + m[1];
}

    // Disable zoom shortcuts
document.addEventListener('wheel', function (e) { if (e.ctrlKey) e.preventDefault(); }, { passive: false });
document.addEventListener('keydown', function (e) {
    if (e.ctrlKey && (e.key === '+' || e.key === '-' || e.key === '0' || e.key === '=')) e.preventDefault();
});
// Block Chromium default context menu (Copy, etc.) on long-press / right-click
document.addEventListener('contextmenu', function (e) { e.preventDefault(); });

// ===== GLOBAL STATE =====
const QUICK_TEST_LAST_VALUES_KEY = 'quickTestLastValues';
let currentShape = 'round';
let customShapeName = '';
let otherShapeParams = [];
let currentTest = null;
let currentParamConfig = null;
let paramTolerances = {};
let previousPage = 'home'; // Track previous page
let lastTestRunRecipe = null; // Last test run data for report
let lastTestRunMeasurements = null; // Accumulated measurements during test (for report and abort save)
let currentReportId = null; // Report ID when viewing report preview (for export)
let currentReportData = null; // Full report object for serial print (A4/thermal)
let currentReportRecipe = null; // Recipe from current report (for Preview/Print Recipe)
let customUnitConversionFactor = null; // Conversion factor for user-defined unit to Newton
let pendingRecipeToLoad = null; // Recipe to load after batch number is entered
let loadRecipeRunPending = false; // True when backoff modal was shown from Load Recipe flow
let editingRecipeId = null; // Recipe ID when editing (PUT instead of POST on save)
let lastDisplayedRecipes = null; // Cached recipe list from displayRecipeList for faster Load

/** Approved-by line: name only (strip legacy "(role)" suffix). */
function formatApprovedByLine(line) {
    var s = String(line || '').trim();
    if (!s || s === '--') return '--';
    return s.replace(/\s*\([^)]*\)\s*$/g, '').trim() || '--';
}
let recipeListLoadOnly = false; // True when opened via Load Recipe (hide Create/Edit/Delete)
let hardwareEventSource = null; // SSE: ESP lines ERR,BO* / ERR,LC* → unified backoff error modal + recovery
var _espBackoffModalOpen = false; // Dedupe modal while user has not dismissed backoff error
var _navigatingAfterAbort = false; // Skip operation-running check when navigating after user chose Abort
var _navigatingAfterSave = false;   // Skip operation-running check when navigating after factory/member save
var testRunStartTime = 0; // Set at Start press for duration calculation
var _hardnessStableStartIso = null; // Frozen ISO start from Start-send (never refreshed on sync)
var _hardnessCheckpointTimer = null; // 1s heartbeat so power-cut end/elapsed stay current

// ===== OPERATION RUNNING (test / validation / calibration) =====
function isOperationRunning() {
    var testRunning = (typeof testRunActive !== 'undefined' && testRunActive);
    var valCalRunning = (typeof isValidationOrCalibrationRunning === 'function' && isValidationOrCalibrationRunning());
    if (testRunning || valCalRunning) {
        console.log('[DEBUG] isOperationRunning: testRunActive=', testRunning, ', valCalRunning=', valCalRunning);
    }
    if (testRunning) return true;
    if (valCalRunning) return true;
    return false;
}

function isNavigationLocked() {
    return !!(typeof testRunActive !== 'undefined' && testRunActive);
}

function lockNavigation() {
    if (typeof testRunActive !== 'undefined') testRunActive = true;
    var sidebar = document.querySelector('aside.sidebar');
    if (sidebar) sidebar.classList.add('sidebar-locked');
}

function unlockNavigation() {
    if (typeof testRunActive !== 'undefined') testRunActive = false;
    var sidebar = document.querySelector('aside.sidebar');
    if (sidebar) sidebar.classList.remove('sidebar-locked');
}

function doAbortAndNavigate(target) {
    if (typeof testRunActive !== 'undefined' && testRunActive) {
        testRunAborted = true;
        testRunActive = false;
        unlockNavigation();
        testRunPaused = false;
        apiRequest('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
    } else if (typeof isValidationOrCalibrationRunning === 'function' && isValidationOrCalibrationRunning()) {
        if (typeof loadValidationRunning !== 'undefined' && loadValidationRunning) {
            if (typeof stopLoadValidationSSE === 'function') stopLoadValidationSSE();
            loadValidationRunning = false;
            fetch('/api/hardware/validation/load/stop', { method: 'POST' }).catch(function () {});
        } else if ((typeof distanceValidationRunning !== 'undefined' && distanceValidationRunning) ||
            (typeof distanceCalibRunning !== 'undefined' && distanceCalibRunning)) {
            (typeof apiRequest === 'function' ? apiRequest : fetch)('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
            if (typeof clearValidationCalibrationRunning === 'function') clearValidationCalibrationRunning();
        } else if (typeof clearValidationCalibrationRunning === 'function') {
            clearValidationCalibrationRunning();
        }
    }
    _navigatingAfterAbort = true;
    if (target === 'back') {
        goBack();
    } else if (target === 'logout') {
        logout();
    } else {
        goToPage(target);
    }
}

/** After user dismisses ESP backoff modal: stop val/cal, unlock UI, open report or home. */
function completeEspBackoffDismissal(reportId, recipeForUi) {
    window._espBackoffModalOpen = false;
    if (typeof window !== 'undefined') {
        window._userAbortedOperation = false;
    }
    if (typeof unlockNavigation === 'function') {
        unlockNavigation();
    }
    if (typeof abortValidationCalibrationForHardwareError === 'function') {
        abortValidationCalibrationForHardwareError();
    }
    var r = recipeForUi;
    if (r) {
        var btnAction = document.getElementById('btn-test-start-abort');
        if (btnAction) {
            btnAction.dataset.state = 'start';
            btnAction.className = 'btn-ctrl start header-btn';
            btnAction.innerHTML = '<div class="ctrl-icon">▶</div><span>START</span>';
            var sampleSize = parseInt(r.sampleSize, 10) || 10;
            if (typeof updateTestRunSampleProgress === 'function') {
                updateTestRunSampleProgress(0, sampleSize);
            }
        }
    }
    if (reportId && typeof openReportPreview === 'function') {
        openReportPreview(reportId, { bypassRbac: true });
    } else if (typeof goToPage === 'function') {
        _navigatingAfterAbort = true;
        goToPage('home');
    }
    if (typeof currentTest !== 'undefined' && currentTest === 'quick' && typeof refreshQuickTestForm === 'function') {
        refreshQuickTestForm();
    }
}

// ===== HARDWARE STREAM (ESP error popups) =====
function initHardwareStream() {
    if (hardwareEventSource && (hardwareEventSource.readyState === EventSource.OPEN || hardwareEventSource.readyState === EventSource.CONNECTING))
        return;
    if (hardwareEventSource) {
        try { hardwareEventSource.close(); } catch (e) {}
        hardwareEventSource = null;
    }
    try {
        hardwareEventSource = new EventSource('/api/hardware/stream');
        hardwareEventSource.onmessage = function (event) {
            try {
                var data = JSON.parse(event.data);
                if (data.type !== 'data' || !data.line) return;
                var line = (String(data.line)).trim().toUpperCase();
                if (typeof applyTestRunLiveHardwareLine === 'function') {
                    applyTestRunLiveHardwareLine(line);
                }
                var isEspBackoffError =
                    line === 'ERR,BO*' ||
                    line.indexOf('ERR,BO') !== -1 ||
                    line === 'ERR,LC*' ||
                    line.indexOf('ERR,LC') !== -1;
                if (isEspBackoffError) {
                    if (window._espBackoffModalOpen) {
                        return;
                    }
                    window._espBackoffModalOpen = true;
                    var backoffModalTitle = 'Backoff error';
                    var backoffModalMessage =
                        'A hardware backoff error was reported by the instrument.\n\nPlease contact service for assistance.';
                    (typeof apiRequest === 'function' ? apiRequest : fetch)('/api/hardware/test/home', { method: 'POST' }).catch(function () {});

                    var hadActiveTest =
                        typeof testRunActive !== 'undefined' &&
                        testRunActive &&
                        typeof lastTestRunRecipe !== 'undefined' &&
                        lastTestRunRecipe;

                    function showBackoffModalWithReportId(rid, recipeSnap) {
                        showModal(
                            backoffModalTitle,
                            backoffModalMessage,
                            function () {
                                completeEspBackoffDismissal(rid, recipeSnap);
                            },
                            false,
                            false,
                            'OK'
                        );
                    }

                    if (hadActiveTest) {
                        testRunAborted = true;
                        testRunActive = false;
                        if (typeof stopHardnessCheckpointHeartbeat === 'function') {
                            stopHardnessCheckpointHeartbeat();
                        }
                        backoffAbortHandled = true;
                        var r = lastTestRunRecipe;
                        var recipeSnap = r;
                        var meas = lastTestRunMeasurements || {
                            Thickness: [],
                            Diameter: [],
                            Width: [],
                            Length: [],
                            Hardness: [],
                            Weight: []
                        };
                        var stats = {};
                        ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'].forEach(function (key) {
                            if (meas[key] && meas[key].length > 0) stats[key] = computeParamStatistics(meas[key]);
                        });
                        if (typeof saveReport === 'function' && claimTestRunReportSave()) {
                            saveReport({
                                type: 'test',
                                name: (r.productName || 'Test') + ' - ' + (r.batchNumber || r.batch || 'N/A'),
                                productName: r.productName,
                                batchNumber: r.batchNumber || r.batch,
            analysisReportNo: r.analysisReportNo || null,
                                shape: r.shape,
                                parameters: r.parameters,
                                parameterSamples: r.parameterSamples || {},
                                unit: r.unit,
                                conversionFactor: r.conversionFactor,
                                sampleSize: r.sampleSize,
                                mode: r.mode || 'auto',
                                status: 'aborted',
                                measurements: meas,
                                statistics: stats,
                                parameterTolerances: r.parameterTolerances || {},
                                distanceUnit: r.distanceUnit,
                                weightUnit: r.weightUnit,
                                isQuickTest: (typeof currentTest !== 'undefined' && currentTest === 'quick'),
                                testStartTime: testRunStartTime ? new Date(testRunStartTime).toISOString() : undefined,
                                testEndTime: new Date().toISOString(),
                                durationSeconds: testRunStartTime
                                    ? Math.floor((Date.now() - testRunStartTime) / 1000)
                                    : undefined
                            })
                                .then(function (reportId) {
                                    if (typeof clearTestRunDisplay === 'function') clearTestRunDisplay();
                                    showBackoffModalWithReportId(reportId, recipeSnap);
                                })
                                .catch(function () {
                                    resetTestRunReportSaveGate();
                                    if (typeof clearTestRunDisplay === 'function') clearTestRunDisplay();
                                    showBackoffModalWithReportId(null, recipeSnap);
                                });
                        } else {
                            if (typeof clearTestRunDisplay === 'function') clearTestRunDisplay();
                            showBackoffModalWithReportId(null, recipeSnap);
                        }
                    } else {
                        showBackoffModalWithReportId(null, null);
                    }
                }
            } catch (e) {}
        };
        hardwareEventSource.onerror = function () { /* EventSource auto-reconnects */ };
    } catch (e) {
        console.warn('Hardware stream init failed:', e);
    }
}

// ===== PAGE NAVIGATION =====
/** Send T,HOME* to ESP after any successful profile login (best-effort). */
function sendHomeOnLogin() {
    try {
        var sender = (typeof apiRequest === 'function') ? apiRequest : null;
        if (sender) {
            sender('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
        } else {
            fetch('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
        }
    } catch (e) {
        // Best-effort: never block login
    }
}

function sendTareOncePerSession(reason) {
    try {
        const key = '__tareSentThisSession';
        if (typeof sessionStorage !== 'undefined') {
            if (sessionStorage.getItem(key) === '1') return;
            sessionStorage.setItem(key, '1');
        } else {
            if (window.__tareSentThisSession) return;
            window.__tareSentThisSession = true;
        }
    } catch (e) {
        if (window.__tareSentThisSession) return;
        window.__tareSentThisSession = true;
    }

    try {
        fetch('/api/hardware/calibrate/tare', { method: 'POST' }).catch(function () { });
    } catch (e) {
        // Best-effort: never block navigation/login
    }
}

function goToPage(pageName) {
    if (typeof window.closeOSK === 'function') {
        window.closeOSK();
    }

    if (isNavigationLocked()) {
        // Allow staying on test-run; block other navigation while test is active
        const activePage = document.querySelector('.page.active');
        const currentId = activePage ? activePage.id : '';
        if (pageName !== 'test-run' && currentId === 'page-test-run') {
            kioskAlert('Test is running. Please complete or abort the test before navigating.');
            return;
        }
    }

    if (typeof guardReportPreviewNavigation === 'function' && guardReportPreviewNavigation(pageName)) {
        return;
    }
    if (window._mandatoryPasswordResetPending && pageName !== 'password-expired-reset' && pageName !== 'login') {
        if (typeof showAppModal === 'function') showAppModal('Please reset your password to continue.', 'Reset Password');
        else kioskAlert('Please reset your password to continue.');
        return;
    }
    if (pageName !== 'report-preview') {
        if (typeof resetReportPreviewNavigationUi === 'function' && typeof hasActiveReportApprovalGate === 'function' && !hasActiveReportApprovalGate()) {
            resetReportPreviewNavigationUi();
        }
    }

    // Special handling for login screen
    const loginScreen = document.getElementById('page-login');
    const appContainer = document.querySelector('.app-container');

    if (pageName === 'login') {
        if (loginScreen) {
            loginScreen.style.display = 'flex';
            loginScreen.classList.add('active');
        }
        if (appContainer) appContainer.style.display = 'none';
        var loginUid = document.getElementById('login-uid');
        var loginPwd = document.getElementById('login-pwd');
        if (loginUid) loginUid.tabIndex = 0;
        if (loginPwd) loginPwd.tabIndex = 0;
        if (typeof updateFactorySettingsDisplays === 'function') updateFactorySettingsDisplays();
        return;
    }

    if (_navigatingAfterAbort) {
        _navigatingAfterAbort = false;
    } else if (_navigatingAfterSave) {
        _navigatingAfterSave = false;
    } else if (window._navigatingAfterValidationCalibration) {
        // Bypass operation check when navigating after validation/calibration
        window._navigatingAfterValidationCalibration = false;
        console.log('[DEBUG] goToPage: bypassing operation check for post-validation navigation');
    } else if (
        typeof isValCalHubPage === 'function' &&
        isValCalHubPage(pageName) &&
        typeof isValidationOrCalibrationHardwareActive === 'function' &&
        !isValidationOrCalibrationHardwareActive()
    ) {
        if (typeof softClearValCalRunningFlags === 'function') softClearValCalRunningFlags();
    } else if (isOperationRunning()) {
        var activeForOpCheck = document.querySelector('.page.active');
        var activePageId = activeForOpCheck ? activeForOpCheck.id : '';
        var targetPageId = 'page-' + pageName;
        if (activePageId && activePageId === targetPageId) {
            console.log('[DEBUG] goToPage: already on', pageName, '- skipping duplicate navigation');
            return;
        }
        console.log('[DEBUG] goToPage blocked: operation running, target page:', pageName);
        showAbortExitConfirmModal(pageName);
        return;
    }

    if (pageName === 'validate' && typeof refreshSessionUserFromServer === 'function') {
        refreshSessionUserFromServer();
    }

    console.log('[DEBUG] goToPage: navigating to', pageName);

    {
        // Check navigation access using RBAC (TapDensity: skip gate for login + first/expired password reset —
        // those screens run before currentUser/session is established).
        if (typeof checkNavigationAccess === 'function' && pageName !== 'password-expired-reset') {
            var skipRbac =
                pageName === 'report-preview' &&
                typeof window !== 'undefined' &&
                window._bypassReportPreviewRbacOnce;
            var skipApprovalVerify =
                pageName === 'approval-verify' &&
                typeof window !== 'undefined' &&
                window._bypassApprovalVerifyNavOnce;
            if (skipApprovalVerify) {
                window._bypassApprovalVerifyNavOnce = false;
            }
            var skipNavForEditMember =
                pageName === 'add-member' &&
                typeof editingMemberId !== 'undefined' &&
                editingMemberId != null;
            if (skipRbac) {
                window._bypassReportPreviewRbacOnce = false;
            } else if (skipApprovalVerify) {
                // fall through — approval UI must open for recipe enable/disable
            } else if (skipNavForEditMember) {
                if (typeof canEditMembers === 'function' && !canEditMembers()) {
                    if (typeof showAppModal === 'function') showAppModal('You do not have permission to edit profiles.', 'Permission');
                    else kioskAlert('You do not have permission to edit profiles.');
                    return;
                }
            } else if (!checkNavigationAccess(pageName)) {
                if (typeof showAppModal === 'function') showAppModal('You do not have permission to access this page.', 'Permission');
                else kioskAlert('You do not have permission to access this page.');
                return;
            }
        }
        
        if (loginScreen) {
            loginScreen.style.display = 'none';
            loginScreen.classList.remove('active');
        }
        var loginUidOff = document.getElementById('login-uid');
        var loginPwdOff = document.getElementById('login-pwd');
        if (loginUidOff) loginUidOff.tabIndex = -1;
        if (loginPwdOff) loginPwdOff.tabIndex = -1;
        if (appContainer) appContainer.style.display = 'flex';
        initHardwareStream();
    }

    // Session-scoped auto-tare on key entry points
    if (pageName === 'validate' || pageName === 'quick-test' || (pageName === 'manage-recipes' && recipeListLoadOnly)) {
        if (typeof sendTareOncePerSession === 'function') sendTareOncePerSession(pageName);
    }

    if (pageName === 'validate' && typeof refreshValidatePageAccess === 'function') {
        refreshValidatePageAccess();
    }

    // Cleanup validation state when navigating away from active val/cal screens
    const activePage = document.querySelector('.page.active');
    if (activePage && activePage.id === 'page-distance-validation' && pageName !== 'distance-validation') {
        // Leaving distance validation: home axis (covers any navigation path, not only Back).
        (typeof apiRequest === 'function' ? apiRequest : fetch)('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
        if (typeof resetDistanceValidationSession === 'function') resetDistanceValidationSession();
        else if (typeof clearValidationCalibrationRunning === 'function') clearValidationCalibrationRunning();
    }
    if (activePage && activePage.id === 'page-distance-validation-result' && pageName !== 'distance-validation-result' && pageName !== 'distance-validation') {
        (typeof apiRequest === 'function' ? apiRequest : fetch)('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
        if (typeof resetDistanceValidationSession === 'function') resetDistanceValidationSession();
    }
    if (activePage && activePage.id === 'page-load-validation' && pageName !== 'load-validation') {
        if (typeof stopLoadValidationSSE === 'function') stopLoadValidationSSE();
        if (typeof fetch === 'function') fetch('/api/hardware/validation/load/stop', { method: 'POST' }).catch(function () {});
        (typeof apiRequest === 'function' ? apiRequest : fetch)('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
        if (typeof loadValidationRunning !== 'undefined') loadValidationRunning = false;
    }
    if (activePage && (activePage.id === 'page-load-calibration' || activePage.id === 'page-distance-zero-calibration')) {
        if (pageName !== 'load-calibration' && pageName !== 'distance-zero-calibration') {
            if (typeof resetDistanceCalibSession === 'function') resetDistanceCalibSession();
        }
    }

    // Remove active class from all pages
    document.querySelectorAll('.page').forEach(page => {
        page.classList.remove('active');
    });

    // Add active class to selected page
    const targetPage = document.getElementById(`page-${pageName}`);
    if (targetPage) {
        targetPage.classList.add('active');
    }

    // Update navigation active state
    document.querySelectorAll('.nav-item').forEach(item => {
        item.classList.remove('active');
    });

    const activeNav = document.querySelector(`[data-page="${pageName}"]`);
    if (activeNav && !activeNav.classList.contains('logout-btn')) {
        activeNav.classList.add('active');
    }

    const userProfileEl = document.querySelector('.sidebar .user-profile');
    if (userProfileEl) {
        if (pageName === 'user-profile') {
            userProfileEl.classList.add('active');
        } else {
            userProfileEl.classList.remove('active');
        }
    }

    // Update page title
    const titles = {
        'home': 'Tablet Hardness Tester',
        'validate': 'Validation & Calibration',
        'validate-type-select': 'Select Validation Type',
        'load-validation': 'Load Validation',
        'distance-validation': 'Distance Validation',
        'distance-validation-result': 'Distance Validation Result',
        'calibration-type-select': 'Select Calibration Type',
        'load-calibration': 'Load Calibration',
        'distance-zero-calibration': 'Distance Calibration',
        'reports': 'Reports',
        'view-recipes': 'View Recipe',
        'recipe-print-preview': 'Recipe Print',
        'report-preview': 'Report Preview',
        'settings': 'Settings',
        'shape-selection': 'Test Setup',
        'quick-test': 'Quick Test',
        'manage-recipes': 'Manage Recipes',
        'manage-user-groups': 'Manage Profile Powers',
    'disabled-user-groups': 'Disabled Profile Powers',
        'edit-user-group': 'User Group',
        'param-tolerance': 'Tolerance',
        'datetime': 'Date and Time',
        'user-profile': 'User Profile',
        'manage-members': 'Manage Members',
        'add-member': 'Add New Member',
        'member-biometric': 'Register Fingerprint',
        'approval-verify': 'Approval Required',
        'test-run': 'Test Run',
        'factory-settings': 'Factory Settings',
        'export': 'Export',
        'ip-configure': 'IP Configure',
        'disable-recipes': 'Disabled Recipes',
        'password-expired-reset': 'Reset Password'
    };

    const titleElement = document.querySelector('.page-title');
    if (titleElement) {
        titleElement.style.display = 'block';
        if (titles[pageName]) {
            titleElement.textContent = titles[pageName];
        }
    }

    // Toggle Logo/Back Button
    const logoEl = document.getElementById('header-logo');
    const backBtnEl = document.getElementById('header-back-btn');

    if (pageName === 'home') {
        if (logoEl) logoEl.style.display = 'block';
        if (backBtnEl) backBtnEl.style.display = 'none';
        previousPage = 'home';
    } else if (pageName === 'test-run') {
        // Hide back arrow specifically on Test Run page
        if (logoEl) logoEl.style.display = 'none';
        if (backBtnEl) backBtnEl.style.display = 'none';
    } else {
        if (logoEl) logoEl.style.display = 'none';
        if (backBtnEl) backBtnEl.style.display = 'block';
        // Set previous page logic if needed, for now mostly goes back to home or sequence
    }

    // Auto-load recipe list when navigating to manage-recipes page
    if (pageName === 'manage-recipes') {
        setTimeout(() => {
            if (typeof displayRecipeList === 'function') {
                displayRecipeList();
            }
            // Load Recipe flow: hide Create; Manage Recipe flow: show Create
            const createBtn = document.querySelector('#page-manage-recipes .btn-create-recipe');
            const titleEl = document.querySelector('.page-title');
            if (recipeListLoadOnly) {
                if (createBtn) createBtn.style.display = 'none';
                if (titleEl) titleEl.textContent = 'Load Recipe';
            } else {
                if (createBtn) createBtn.style.display = '';
                if (titleEl && titles[pageName]) titleEl.textContent = titles[pageName];
            }
        }, 50);
    }

    // Auto-load member list when navigating to manage / locked / disabled profiles
    if (pageName === 'manage-members' || pageName === 'locked-members' || pageName === 'disabled-members') {
        setTimeout(() => {
            if (typeof loadMembersAndRender === 'function') {
                loadMembersAndRender();
            } else if (typeof displayMembersList === 'function') {
                displayMembersList();
            }
        }, 50);
    }
    if (pageName === 'add-member' && typeof _refreshAddMemberPermissionsPanelVisibility === 'function') {
        setTimeout(_refreshAddMemberPermissionsPanelVisibility, 0);
    }

    // Auto-load datetime when navigating to datetime page
    if (pageName === 'datetime') {
        setTimeout(() => {
            if (typeof initializeDatetime === 'function') {
                initializeDatetime();
            }
        }, 50);
    }

    // Always show the logged-in member on Profile (never leave HTML default "Factory").
    if (pageName === 'user-profile') {
        setTimeout(function () {
            var u = (typeof window.currentUser !== 'undefined' && window.currentUser)
                ? window.currentUser
                : ((typeof currentUser !== 'undefined' && currentUser) ? currentUser : null);
            if (typeof updateProfileFromCurrentUser === 'function') updateProfileFromCurrentUser(u);
            // Refresh from server session so Profile matches the active login after reboot/resume.
            var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
            var req = (typeof apiRequest === 'function')
                ? apiRequest(base + '/api/data/auth/current-user')
                : fetch(base + '/api/data/auth/current-user').then(function (r) { return r.ok ? r.json() : null; });
            Promise.resolve(req).then(function (data) {
                var serverUser = data && (data.user || data);
                if (serverUser && (serverUser.username || serverUser.name)) {
                    window.currentUser = serverUser;
                    try { if (typeof currentUser !== 'undefined') currentUser = serverUser; } catch (eCu) {}
                    try { localStorage.setItem('currentUser', JSON.stringify(serverUser)); } catch (eLs) {}
                    if (typeof updateProfileFromCurrentUser === 'function') updateProfileFromCurrentUser(serverUser);
                }
            }).catch(function () { /* keep local session user */ });
        }, 0);
    }

    // Auto-load reports/audit when navigating to reports page
    if (pageName === 'reports') {
        setTimeout(() => {
            if (typeof refreshReportsActionButtons === 'function') refreshReportsActionButtons();
            else if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();
            if (typeof loadReports === 'function') {
                var canReports = typeof userCanViewReports === 'function' && userCanViewReports();
                var canAudit = typeof canViewAuditLog === 'function' && canViewAuditLog();
                // Audit-only: open Audit Trails. Reports-capable: keep current/default list.
                if (!canReports && canAudit) {
                    loadReports('audit', { logView: true });
                } else if (typeof currentReportFilter !== 'undefined' && currentReportFilter === 'audit' && canAudit) {
                    loadReports('audit');
                } else {
                    loadReports(canReports ? (currentReportFilter && currentReportFilter !== 'audit' ? currentReportFilter : null) : null);
                }
            }
        }, 50);
    }

    // Auto-load view recipes when navigating to view-recipes page
    if (pageName === 'view-recipes') {
        setTimeout(() => {
            if (typeof loadViewRecipes === 'function') {
                loadViewRecipes();
            }
        }, 50);
    }

    // Sync parameter samples max when entering quick-test
    if (pageName === 'quick-test') {
        setTimeout(() => {
            if (typeof syncParameterSamplesMax === 'function') {
                syncParameterSamplesMax();
            }
        }, 50);
    }

    // Initialize factory settings when navigating to factory-settings page
    
    if (pageName === 'ip-configure') {
        setTimeout(function () {
            if (typeof refreshIpConfigureAddresses === 'function') refreshIpConfigureAddresses();
        }, 50);
    }
    if (pageName === 'disable-recipes') {
        setTimeout(function () {
            if (typeof loadDisableRecipes === 'function') loadDisableRecipes();
        }, 50);
    }
    if (pageName === 'export') {
        setTimeout(function () {
            if (typeof refreshReportsActionButtons === 'function') refreshReportsActionButtons();
        }, 50);
    }
    if (pageName === 'settings') {
        setTimeout(function () {
            if (typeof updateSettingsVisibility === 'function') updateSettingsVisibility();
        }, 0);
    }
    if (pageName === 'reports') {
        setTimeout(function () {
            if (typeof refreshReportsActionButtons === 'function') refreshReportsActionButtons();
            else if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();
        }, 0);
    }

if (pageName === 'factory-settings') {
        setTimeout(() => {
            if (typeof initFactorySettings === 'function') {
                initFactorySettings();
            }
        }, 50);
    }
}

function goBack() {
    if (_navigatingAfterAbort) {
        _navigatingAfterAbort = false;
    } else if (isOperationRunning()) {
        showAbortExitConfirmModal('back');
        return;
    }

    const activePage = document.querySelector('.page.active');
    const pageId = activePage ? activePage.id : '';

    if (pageId === 'page-quick-test') {
        goToPage('shape-selection');
    } else if (pageId === 'page-shape-selection') {
        if (currentTest === 'create-recipe') {
            recipeListLoadOnly = false;
            goToPage('manage-recipes');
        } else {
            goToPage('home');
        }
    } else if (pageId === 'page-report-preview') {
        goToPage('reports');
    } else if (pageId === 'page-recipe-print-preview') {
        goToPage('view-recipes');
    } else if (pageId === 'page-view-recipes') {
        goToPage('reports');
    } else if (pageId === 'page-factory-settings') {
        goToPage('settings');
    } else if (pageId === 'page-distance-validation' || pageId === 'page-distance-validation-result') {
        if (typeof abortDistanceValidationAndGoBack === 'function') {
            abortDistanceValidationAndGoBack('validate-type-select');
        } else {
            goToPage('validate-type-select');
        }
    } else if (pageId === 'page-load-validation') {
        if (typeof stopValidationAndBack === 'function') {
            stopValidationAndBack();
        } else {
            goToPage('validate-type-select');
        }
    } else if (pageId === 'page-load-calibration' || pageId === 'page-distance-zero-calibration') {
        if (typeof abortCalibrationAndGoBack === 'function') {
            abortCalibrationAndGoBack('calibration-type-select');
        } else {
            goToPage('calibration-type-select');
        }
    } else if (pageId === 'page-calibration-type-select') {
        goToPage('validate');
    } else if (pageId === 'page-approval-verify') {
        if (typeof cancelApprovalVerifyModal === 'function') {
            cancelApprovalVerifyModal();
            return;
        }
        if (typeof cancelAdminApprovalVerifyModal === 'function') {
            cancelAdminApprovalVerifyModal();
            return;
        }
        goToPage((typeof _approvalVerifyReturnPage !== 'undefined' && _approvalVerifyReturnPage) ? _approvalVerifyReturnPage : 'home');
    } else if (pageId === 'page-password-expired-reset') {
        if (window._passwordResetScreenMode === 'profile') {
            if (typeof cancelProfilePasswordReset === 'function') {
                cancelProfilePasswordReset();
                return;
            }
            if (typeof cancelProfilePasswordChange === 'function') {
                cancelProfilePasswordChange();
                return;
            }
            window._passwordResetScreenMode = '';
            window._mandatoryPasswordResetPending = false;
            goToPage('user-profile');
        } else if (window._passwordResetScreenMode === 'admin-unlock') {
            if (typeof cancelAdminUnlockPasswordReset === 'function') {
                cancelAdminUnlockPasswordReset();
                return;
            }
            window._passwordResetScreenMode = '';
            window._adminUnlockMemberId = null;
            goToPage('manage-members');
            if (typeof loadMembersAndRender === 'function') loadMembersAndRender();
        } else {
            // mandatory / expired from login: Back must not log out
            if (typeof showAppModal === 'function') {
                showAppModal('Please reset your password before leaving this screen.', 'Reset Password');
            } else if (typeof kioskAlert === 'function') {
                kioskAlert('Please reset your password before leaving this screen.');
            }
            return;
        }
    } else if (pageId === 'page-member-biometric') {
        if (typeof discardPendingNewMemberDraft === 'function') discardPendingNewMemberDraft();
        goToPage('user-profile');
    } else if (pageId === 'page-add-member') {
        if (typeof discardPendingNewMemberDraft === 'function') discardPendingNewMemberDraft();
        if (typeof cancelAddMemberEdit === 'function') {
            // cancelAddMemberEdit already navigates; call discard then navigate manage/user-profile
        }
        editingMemberId = null;
        if (typeof window !== 'undefined') window.editingMemberId = null;
        goToPage((typeof canEditMembers === 'function' && canEditMembers()) ? 'manage-members' : 'user-profile');
    } else if (pageId === 'page-manage-user-groups' || pageId === 'page-edit-user-group') {
        if (pageId === 'page-edit-user-group') goToPage('manage-user-groups');
        else goToPage('settings');
    } else {
        goToPage('home');
    }
}

// ===== NAVIGATION CLICK HANDLERS =====
document.addEventListener('DOMContentLoaded', function () {
    if (typeof window.closeOSK === 'function') {
        window.closeOSK();
    }

    if (typeof initAppSessionOnLoad === 'function') {
        initAppSessionOnLoad().finally(function () {
            if (typeof window.closeOSK === 'function') {
                window.closeOSK();
            }
        });
    } else {
        goToPage('login');
    }

    if (typeof loadBiometricSetting === 'function') {
        loadBiometricSetting();
    }

    // Setup navigation
    document.querySelectorAll('.nav-item').forEach(item => {
        item.addEventListener('click', function () {
            const page = this.getAttribute('data-page');

            if (isNavigationLocked()) {
                kioskAlert('Test is running. Please complete or abort the test before navigating.');
                return;
            }

            if (page === 'logout') {
                if (isOperationRunning()) {
                    showAbortExitConfirmModal('logout');
                } else {
                    logout();
                }
            } else if (page) {
                if (page === 'manage-recipes') recipeListLoadOnly = false;
                goToPage(page);
            }
        });
    });

    // Quick Test per-parameter sample size listeners
    const quickTestSampleIds = ['param-samples-thickness', 'param-samples-diameter', 'param-samples-width', 'param-samples-length', 'param-samples-hardness', 'param-samples-weight'];
    quickTestSampleIds.forEach(function (id) {
        const el = document.getElementById(id);
        if (el) {
            el.addEventListener('change', function () {
                if (typeof enforceQuickTestSampleSelectionRules === 'function') {
                    enforceQuickTestSampleSelectionRules();
                }
            });
        }
    });

    // Update time and date
    updateDateTime();
    setInterval(updateDateTime, 1000);

    // Setup mode radio buttons to show/hide delay
    const modeRadios = document.querySelectorAll('input[name="mode"]');
    modeRadios.forEach(radio => {
        radio.addEventListener('change', function () {
            const delayGroup = document.getElementById('delay-group');
            if (delayGroup) {
                delayGroup.style.display = this.value === 'auto' ? 'block' : 'none';
            }
        });
    });
});

// Hidden hardcoded factory user - not in members list, cannot be modified or deleted
var FACTORY_USERNAME = 'RLERLT';
var FACTORY_PASSWORD = 'Rahul';
var FACTORY_USER = { id: 0, name: 'Factory', username: FACTORY_USERNAME, role: 'Factory' };

// ===== LOGIN & AUTHENTICATION =====
function showLoginScreen() {
    var login = document.getElementById('page-login');
    var app = document.querySelector('.app-container');
    if (app) {
        app.style.display = 'none';
        app.classList.remove('report-approval-locked');
    }
    if (login) {
        login.style.display = 'flex';
        login.classList.add('active');
    }
    if (typeof clearSidebarInteractionLock === 'function') clearSidebarInteractionLock();
    if (typeof stopAutoLogoutWatcher === 'function') stopAutoLogoutWatcher();
    resetLoginFormFields();
    var loginUid = document.getElementById('login-uid');
    var loginPwd = document.getElementById('login-pwd');
    if (loginUid) loginUid.tabIndex = 0;
    if (loginPwd) loginPwd.tabIndex = 0;
    if (typeof updateFactorySettingsDisplays === 'function') updateFactorySettingsDisplays();
}

function resetLoginFormFields() {
    var loginUid = document.getElementById('login-uid');
    var loginPwd = document.getElementById('login-pwd');
    if (loginUid) loginUid.value = '';
    if (loginPwd) loginPwd.value = '';
}

function showAppContainer() {
    var login = document.getElementById('page-login');
    var app = document.querySelector('.app-container');
    if (login) {
        login.style.display = 'none';
        login.classList.remove('active');
    }
    var loginUidOff = document.getElementById('login-uid');
    var loginPwdOff = document.getElementById('login-pwd');
    if (loginUidOff) loginUidOff.tabIndex = -1;
    if (loginPwdOff) loginPwdOff.tabIndex = -1;
    if (app) app.style.display = 'flex';
    if (typeof reapplyReportPreviewLockIfNeeded === 'function') reapplyReportPreviewLockIfNeeded();
    else if (typeof clearSidebarInteractionLock === 'function') clearSidebarInteractionLock();
    if (typeof initHardwareStream === 'function') initHardwareStream();
    if (window.currentUser && (window.currentUser.username || window.currentUser.name)) {
        if (typeof ensureAutoLogoutWatcher === 'function') ensureAutoLogoutWatcher();
    }
    setTimeout(function () {
        if (typeof refreshShellAccessVisibility === 'function') refreshShellAccessVisibility();
        if (typeof updateSettingsVisibility === 'function') updateSettingsVisibility();
        if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();
    }, 0);
}

async function login() {
    const uidEl = document.getElementById('login-uid');
    const pwdEl = document.getElementById('login-pwd');
    const username = uidEl ? uidEl.value.trim() : '';
    const password = pwdEl ? pwdEl.value : '';

    if (!username || !password) {
        kioskAlert('Please enter User ID and Password.');
        return;
    }

    var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
    try {
        var res = await fetch(base + '/api/data/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username: username, password: password })
        });
        var ct = res.headers.get('content-type') || '';
        var data = {};
        try {
            if (ct.indexOf('json') !== -1) {
                data = await res.json();
            } else {
                var textBody = await res.text();
                try {
                    data = textBody ? JSON.parse(textBody) : {};
                } catch (parseErr) {
                    data = { error: textBody || ('Login failed (HTTP ' + res.status + ').') };
                }
            }
        } catch (parseErr) {
            data = { error: 'Invalid server response during login. Please try again.' };
        }
        if (!data || typeof data !== 'object' || Array.isArray(data)) {
            data = { error: 'Invalid server response during login. Please try again.' };
        }
        if (res.ok && data.success && data.user && typeof data.user === 'object' && !Array.isArray(data.user)) {
            setLoggedInUser(data.user, uidEl, pwdEl);
            return;
        }
        var msg = data.error || '';
        var remaining = (typeof data.remainingAttempts === 'number') ? data.remainingAttempts : null;
        if (res.status === 403 && data && data.passwordChangeRequired) {
            if (typeof showMandatoryPasswordResetScreen === 'function') showMandatoryPasswordResetScreen(data.username || username);
            else kioskAlert(msg || 'Password reset required.');
            return;
        }
        if (res.status === 403 && data && data.passwordExpired) {
            if (typeof showPasswordExpiredResetScreen === 'function') showPasswordExpiredResetScreen(data.username || username, password);
            else kioskAlert(msg || 'Password expired.');
            return;
        }
        if (res.status === 401) {
            if (remaining != null && remaining > 0) {
                msg = 'Incorrect password. ' + remaining + ' tr' + (remaining === 1 ? 'y' : 'ies') + ' remaining.';
            } else {
                msg = msg || 'Invalid username or password.';
            }
        } else if (res.status === 403) {
            msg = msg || 'Account locked. Contact admin.';
        } else if (!msg) {
            msg = 'Login failed (HTTP ' + res.status + ').';
        }
        if (typeof showAppModal === 'function') showAppModal(msg, 'Login Failed');
        else kioskAlert(msg);
    } catch (e) {
        var emsg = 'Login failed: ' + (e && e.message ? e.message : 'Network error');
        if (/json|unexpected token|unexpected end/i.test(emsg)) {
            emsg = 'Login failed: invalid server response. Please try again.';
        }
        if (typeof showAppModal === 'function') showAppModal(emsg, 'Login Error');
        else kioskAlert(emsg);
    }
}
window.login = login;

function updateProfileFromCurrentUser(user) {
    if (!user) return;
    var name = user.name || user.username || '';
    var role = user.role || '';
    var username = user.username || '';
    var nameEl = document.getElementById('profile-name-display');
    if (nameEl) nameEl.textContent = name || '---';
    var userIdEl = document.getElementById('profile-username-display');
    if (userIdEl) userIdEl.textContent = username || '---';
    var roleEl = document.getElementById('profile-role-display');
    if (roleEl) {
        roleEl.textContent = (typeof displayRoleLabel === 'function')
            ? displayRoleLabel(role)
            : (role || '---');
    }
    // Legacy form fields (if present in older markup)
    var fullNameInput = document.getElementById('profile-fullname');
    if (fullNameInput) fullNameInput.value = name || '';
    var userIdInput = document.getElementById('profile-userid');
    if (userIdInput) userIdInput.value = username || '';
    var changeBtn = document.getElementById('btn-profile-change-password');
    if (changeBtn) {
        var memberId = user.id;
        var roleLc = String(role || '').toLowerCase();
        var uname = String(username || '').trim().toUpperCase();
        var isFactory = (memberId === 0 || memberId === undefined || memberId === null)
            || roleLc === 'factory'
            || (typeof isFactoryLikeRole === 'function' && isFactoryLikeRole(roleLc, user));
        changeBtn.style.display = isFactory ? 'none' : '';
        changeBtn.disabled = !!isFactory;
    }
}
function openProfilePasswordChange() {
    var user = (typeof window.currentUser !== 'undefined' && window.currentUser)
        ? window.currentUser
        : ((typeof currentUser !== 'undefined' && currentUser) ? currentUser : null);
    if (!user) {
        if (typeof showAppModal === 'function') showAppModal('No user logged in.', 'User Profile');
        else if (typeof showModalCompat === 'function') showModalCompat('No user logged in.', 'User Profile');
        return;
    }
    var memberId = user.id;
    var role = String(user.role || '').toLowerCase();
    var isFactory = (memberId === 0 || memberId === undefined || memberId === null)
        || role === 'factory'
        || (typeof isFactoryLikeRole === 'function' && isFactoryLikeRole(role, user));
    if (isFactory) {
        var msg = 'Factory password cannot be changed from Profile.';
        if (typeof showAppModal === 'function') showAppModal(msg, 'User Profile');
        else if (typeof showModalCompat === 'function') showModalCompat(msg, 'User Profile');
        return;
    }
    if (typeof showProfilePasswordChangeScreen === 'function') {
        showProfilePasswordChangeScreen(user.username || user.name || '');
        return;
    }
    if (typeof openProfilePasswordReset === 'function' && openProfilePasswordReset !== openProfilePasswordChange) {
        openProfilePasswordReset();
        return;
    }
    if (typeof openProfilePasswordResetPage === 'function' && openProfilePasswordResetPage !== openProfilePasswordChange) {
        openProfilePasswordResetPage();
        return;
    }
}



function setLoggedInUser(loggedInUser, uidEl, pwdEl) {
    currentUser = loggedInUser;
    window.currentUser = loggedInUser;
    window._mandatoryPasswordResetPending = false;
    try {
        localStorage.setItem('currentUser', JSON.stringify(loggedInUser));
    } catch (e) {
        console.warn('Failed to save currentUser to localStorage:', e);
    }
    if (uidEl) uidEl.value = '';
    if (pwdEl) pwdEl.value = '';
    showAppContainer();
    if (typeof updateProfileFromCurrentUser === 'function') {
        updateProfileFromCurrentUser(loggedInUser);
    }
    if (typeof updateUIForUser === 'function') {
        updateUIForUser();
    }
    if (typeof updateSettingsVisibility === 'function') updateSettingsVisibility();
    if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();
    if (typeof ensureAutoLogoutWatcher === 'function') ensureAutoLogoutWatcher();
    // Every profile login: home the axis (T,HOME*). Do not use C,TARE here — that is calibration-gated.
    if (typeof sendHomeOnLogin === 'function') sendHomeOnLogin();
    // Load factory settings for auto-logout minutes after real login
    try {
        var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
        fetch(base + '/api/data/factory-settings').then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
            var settings = (data && (data.settings || data)) || null;
            if (settings && typeof applyFactoryAutoLogoutSetting === 'function') applyFactoryAutoLogoutSetting(settings);
        }).catch(function () {});
    } catch (e) {}
    goToPage('home');
}

function logout() {
    // If an operation is running, do not clear RBAC/session immediately.
    // Instead, require the user to abort/exit via the existing confirmation modal.
    if (typeof isOperationRunning === 'function' && isOperationRunning()) {
        showAbortExitConfirmModal('logout');
        return;
    }
    var doLogout = function () {
        var abortP = (typeof abortPendingReportOnLogout === 'function')
            ? abortPendingReportOnLogout() : Promise.resolve();
        abortP.finally(function () {
            if (typeof clearReportApprovalGate === 'function') clearReportApprovalGate();
            var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
            var logoutReq = (typeof apiRequest === 'function')
                ? apiRequest(base + '/api/data/auth/logout', { method: 'POST', body: { reason: 'user' } })
                : fetch(base + '/api/data/auth/logout', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ reason: 'user' })
                });
            Promise.resolve(logoutReq).catch(function () { return null; }).finally(function () {
                // Clear currentUser
                currentUser = null;
                window.currentUser = null;

                try {
                    localStorage.removeItem('currentUser');
                } catch (e) {
                    console.warn('Failed to remove currentUser from localStorage:', e);
                }

                const uidEl = document.getElementById('login-uid');
                const pwdEl = document.getElementById('login-pwd');
                if (uidEl) uidEl.value = '';
                if (pwdEl) pwdEl.value = '';

                if (typeof updateUIForUser === 'function') {
                    updateUIForUser();
                }

                try {
                    const sender = (typeof apiRequest === 'function') ? apiRequest : fetch;
                    sender('/api/hardware/test/home', { method: 'POST' }).catch(function () { });
                } catch (e) { /* ignore */ }

                goToPage('login');
            });
        });
    };
    doLogout();
}

// ===== DATETIME UPDATE (RTC / backend, not system time) =====
let lastKnownDateTime = null; // { timeString, dateString } for fallback when fetch fails

async function fetchDateTimeFromBackend() {
    try {
        const r1 = await fetch('/api/get_datetime');
        if (r1.ok) {
            const data = await r1.json();
            if (data && (data.datetime || data.date)) {
                return data;
            }
        }
    } catch (e) { /* try fallback */ }
    try {
        const r2 = await fetch('/api/rtc/date');
        if (r2.ok) {
            const data = await r2.json();
            if (data && data.datetime) {
                return { datetime: data.datetime };
            }
        }
    } catch (e) { /* fall through */ }
    return null;
}

function updateDateTime() {
    fetchDateTimeFromBackend().then(function (data) {
        const format = (typeof currentTimeFormat !== 'undefined') ? currentTimeFormat : '24';
        let timeString = '--:--:--';
        let dateString = '--/--/----';

        if (data && data.datetime) {
            const dt = new Date(data.datetime.replace('Z', ''));
            if (!isNaN(dt.getTime())) {
                const d = dt.getDate();
                const m = dt.getMonth() + 1;
                const y = dt.getFullYear();
                const h = dt.getHours();
                const min = String(dt.getMinutes()).padStart(2, '0');
                const sec = String(dt.getSeconds()).padStart(2, '0');
                dateString = `${String(d).padStart(2, '0')}:${String(m).padStart(2, '0')}:${y}`;
                timeString = format === '12'
                    ? `${String((h % 12) || 12).padStart(2, '0')}:${min}:${sec} ${h >= 12 ? 'PM' : 'AM'}`
                    : `${String(h).padStart(2, '0')}:${min}:${sec}`;
            } else if (data.date) {
                const parts = (data.date || '').split('-');
                if (parts.length === 3) {
                    dateString = `${parts[2]}:${parts[1]}:${parts[0]}`;
                } else {
                    dateString = (data.date || '').replace(/-/g, ':');
                }
            }
            lastKnownDateTime = { timeString, dateString };
        } else if (data && data.date) {
            const parts = (data.date || '').split('-');
            if (parts.length === 3) {
                dateString = `${parts[2]}:${parts[1]}:${parts[0]}`;
            } else {
                dateString = (data.date || '').replace(/-/g, ':');
            }
            timeString = format === '12' ? (data.time_12h || '--:--:--') : (data.time || '--:--:--');
            lastKnownDateTime = { timeString, dateString };
        } else if (lastKnownDateTime) {
            timeString = lastKnownDateTime.timeString;
            dateString = lastKnownDateTime.dateString;
        }

        const timeElement = document.getElementById('current-time');
        const dateElement = document.getElementById('current-date');
        if (timeElement) timeElement.textContent = timeString;
        if (dateElement) dateElement.textContent = dateString;
    });
}

// ===== HOME PAGE ACTIONS =====
function startQuickTest() {
    // Quick Test should always start blank on every open (shape + form).
    currentTest = 'quick';
    if (typeof window !== 'undefined') window.currentTest = 'quick';
    editingRecipeId = null;
    if (typeof window !== 'undefined') window.editingRecipeId = null;
    customShapeName = '';
    if (typeof window !== 'undefined') window.customShapeName = '';
    otherShapeParams = {
        Thickness: true,
        Diameter: true,
        Length: false,
        Width: false,
        Hardness: true,
        Weight: true
    };
    if (typeof window !== 'undefined') window.otherShapeParams = otherShapeParams;
    if (typeof selectShape === 'function') selectShape('round');
    else currentShape = 'round';
    if (typeof updateShapeInputs === 'function') updateShapeInputs();
    if (typeof refreshQuickTestForm === 'function') refreshQuickTestForm();
    if (typeof sendTareOncePerSession === 'function') sendTareOncePerSession('quick-test');
    goToPage('shape-selection');
}

function startRecipeTest() {
    // Ensure Load Recipe runs are not treated as Quick Test.
    // Some logic (tolerance popup + report RESULT) skips when currentTest === 'quick'.
    currentTest = 'load-recipe';
    if (typeof window !== 'undefined') window.currentTest = 'load-recipe';
    if (typeof sendTareOncePerSession === 'function') sendTareOncePerSession('load-recipe');
    recipeListLoadOnly = true;
    if (typeof window !== 'undefined') window.recipeListLoadOnly = true;
    goToPage('manage-recipes');
    setTimeout(() => {
        displayRecipeList();
    }, 100);
}

function manageRecipes() {
    recipeListLoadOnly = false;
    if (typeof window !== 'undefined') window.recipeListLoadOnly = false;
    goToPage('manage-recipes');
}

function startRecipeCreation() {
    // Navigate to shape selection for creating a new recipe
    editingRecipeId = null;
    currentTest = 'create-recipe';
    if (typeof window !== 'undefined') window.currentTest = 'create-recipe';
    selectShape('round'); // Default to round which resets UI
    updateShapeInputs(); // Ensure inputs are correct
    goToPage('shape-selection');
}

// ===== SHAPE SELECTION =====
var OTHER_PARAM_IDS = {
    Thickness: 'other-param-thickness',
    Diameter: 'other-param-diameter',
    Length: 'other-param-length',
    Width: 'other-param-width',
    Hardness: 'other-param-hardness',
    Weight: 'other-param-weight'
};

function getOtherShapeSelectedParams() {
    var selected = [];
    Object.keys(OTHER_PARAM_IDS).forEach(function (label) {
        var el = document.getElementById(OTHER_PARAM_IDS[label]);
        if (el && el.checked) selected.push(label);
    });
    return selected;
}

function setOtherShapeSectionVisible(show) {
    var section = document.getElementById('other-shape-section');
    if (section) section.style.display = show ? 'block' : 'none';
    var err = document.getElementById('other-shape-error');
    if (err) {
        err.style.display = 'none';
        err.textContent = '';
    }
}

function formatShapeDisplay(shape, customName) {
    var s = String(shape || 'round').toLowerCase();
    if (s === 'other') {
        var name = String(customName || customShapeName || '').trim();
        return name ? ('Other (' + name + ')') : 'Other';
    }
    if (s === 'oblong') return 'Oblong';
    return 'Round';
}

function selectShape(shape) {
    currentShape = shape;

    // Update UI
    document.querySelectorAll('.shape-card').forEach(card => {
        card.classList.remove('active');
        card.setAttribute('aria-pressed', 'false');
    });

    var selected = document.getElementById(`shape-${shape}`);
    if (selected) {
        selected.classList.add('active');
        selected.setAttribute('aria-pressed', 'true');
    }

    setOtherShapeSectionVisible(shape === 'other');

    // Update parameter labels based on shape (if using dynamic single label, kept for compatibility)
    const paramLabel = document.getElementById('param-label-1');
    if (paramLabel) {
        if (shape === 'round') paramLabel.textContent = 'Diameter';
        else if (shape === 'oblong') paramLabel.textContent = 'Width & Diameter';
        else paramLabel.textContent = 'Selected parameters';
    }
}

function updateShapeInputs() {
    const diameterGroup = document.getElementById('param-group-diameter');
    const widthGroup = document.getElementById('param-group-width');
    const lengthGroup = document.getElementById('param-group-length');
    const thicknessGroup = document.getElementById('param-group-thickness');
    const hardnessGroup = document.getElementById('param-group-hardness');
    const weightGroup = document.getElementById('param-group-weight');
    const diaLabelSpan = document.getElementById('param-diameter-label-span');

    if (currentShape === 'other') {
        if (!otherShapeParams || !otherShapeParams.length) {
            otherShapeParams = getOtherShapeSelectedParams();
        }
        var selected = {};
        (otherShapeParams || []).forEach(function (p) { selected[p] = true; });
        if (thicknessGroup) thicknessGroup.style.display = selected.Thickness ? 'flex' : 'none';
        if (diameterGroup) {
            diameterGroup.style.display = selected.Diameter ? 'flex' : 'none';
            if (diaLabelSpan) diaLabelSpan.textContent = 'Diameter';
        }
        if (lengthGroup) lengthGroup.style.display = selected.Length ? 'flex' : 'none';
        if (widthGroup) widthGroup.style.display = selected.Width ? 'flex' : 'none';
        if (hardnessGroup) hardnessGroup.style.display = selected.Hardness ? 'flex' : 'none';
        if (weightGroup) weightGroup.style.display = selected.Weight ? 'flex' : 'none';
        // Sync form checkboxes to Other selection (hide/uncheck non-selected)
        [
            ['Thickness', 'param-thickness'],
            ['Diameter', 'param-diameter'],
            ['Length', 'param-length'],
            ['Width', 'param-width'],
            ['Hardness', 'param-hardness'],
            ['Weight', 'param-weight']
        ].forEach(function (pair) {
            var cb = document.getElementById(pair[1]);
            if (!cb) return;
            cb.checked = !!selected[pair[0]];
        });
        return;
    }

    if (thicknessGroup) thicknessGroup.style.display = 'flex';
    if (hardnessGroup) hardnessGroup.style.display = 'flex';
    if (weightGroup) weightGroup.style.display = 'flex';

    if (currentShape === 'oblong') {
        if (diameterGroup) diameterGroup.style.display = 'flex';
        if (widthGroup) widthGroup.style.display = 'flex';
        if (lengthGroup) lengthGroup.style.display = 'none';
        if (diaLabelSpan) diaLabelSpan.textContent = 'Length';
    } else {
        if (diameterGroup) diameterGroup.style.display = 'flex';
        if (widthGroup) widthGroup.style.display = 'none';
        if (lengthGroup) lengthGroup.style.display = 'none';
        if (diaLabelSpan) diaLabelSpan.textContent = 'Diameter';
    }
}

function syncParameterSamplesMax() {
    const totalEl = document.getElementById('sample-size');
    enforceMaxSampleSize100(totalEl, { showModal: false });
    const total = totalEl ? parseInt(totalEl.value, 10) : NaN;
    const cap = (!isNaN(total) && total > 0) ? Math.min(total, 100) : 100;
    const caps = { Thickness: 'param-samples-thickness', Diameter: 'param-samples-diameter', Width: 'param-samples-width', Length: 'param-samples-length', Hardness: 'param-samples-hardness', Weight: 'param-samples-weight' };
    Object.values(caps).forEach(id => {
        const el = document.getElementById(id);
        if (el) {
            el.max = cap;
            const val = parseInt(el.value, 10);
            if (!isNaN(val) && val > 0 && val > cap) el.value = String(cap);
        }
    });
}

/** Clamp sample-size inputs to 100; show modal when user enters above max. */
function enforceMaxSampleSize100(el, opts) {
    opts = opts || {};
    if (!el) return true;
    var raw = String(el.value || '').trim();
    if (!raw) return true;
    var n = parseInt(raw, 10);
    if (isNaN(n)) return true;
    if (n > 100) {
        el.value = '100';
        if (opts.showModal !== false) {
            if (typeof showAppModal === 'function') showAppModal('Max sample size is 100', 'Sample Size');
            else kioskAlert('Max sample size is 100');
        }
        return false;
    }
    if (n < 1 && opts.allowEmpty !== true) {
        return true;
    }
    return true;
}

function onSampleSizeInputChanged() {
    var el = document.getElementById('sample-size');
    enforceMaxSampleSize100(el, { showModal: true });
    syncParameterSamplesMax();
}

function refreshQuickTestForm() {
    const productEl = document.getElementById('recipe-product-name');
    const batchEl = document.getElementById('recipe-batch-number');
    const batchSizeEl = document.getElementById('recipe-batch-size');
    const arEl = document.getElementById('recipe-analysis-report-no');
    const sampleEl = document.getElementById('sample-size');
    const unitSel = document.getElementById('unit-selector');
    const customUnit = document.getElementById('custom-unit-input');

    if (productEl) productEl.value = '';
    if (batchEl) batchEl.value = '';
    if (batchSizeEl) batchSizeEl.value = '';
    if (arEl) arEl.value = '';
    if (sampleEl) sampleEl.value = '';
    if (unitSel) unitSel.value = 'Newton (N)';
    const distanceUnitSel = document.getElementById('distance-unit-selector');
    if (distanceUnitSel) distanceUnitSel.value = 'mm';
    if (customUnit) {
        customUnit.value = '';
        customUnit.style.display = 'none';
    }

    const paramIds = ['param-thickness', 'param-diameter', 'param-width', 'param-length', 'param-hardness', 'param-weight'];
    const valueIds = ['thickness-value', 'diameter-value', 'width-value', 'length-value', 'hardness-value'];
    const samplesIds = ['param-samples-thickness', 'param-samples-diameter', 'param-samples-width', 'param-samples-length', 'param-samples-hardness', 'param-samples-weight'];

    // Set all checkboxes to unchecked by default
    paramIds.forEach((id) => {
        const cb = document.getElementById(id);
        if (cb) cb.checked = false;
    });
    valueIds.forEach(id => {
        const el = document.getElementById(id);
        if (el) el.value = '';
    });
    samplesIds.forEach(id => {
        const el = document.getElementById(id);
        if (el) el.value = '';
    });

    const modeAuto = document.querySelector('input[name="mode"][value="auto"]');
    if (modeAuto) modeAuto.checked = true;
    const delayInput = document.getElementById('recipe-delay');
    if (delayInput) delayInput.value = '';

    const step1 = document.getElementById('form-step-1');
    const step2 = document.getElementById('form-step-2');
    if (step1) step1.style.display = 'grid';
    if (step2) step2.style.display = 'none';

    paramTolerances = {};
    customUnitConversionFactor = null; // Reset conversion factor
    const conversionFactorInput = document.getElementById('conversion-factor-input');
    if (conversionFactorInput) conversionFactorInput.value = '';
    // Hide conversion factor display
    const displayContainer = document.getElementById('conversion-factor-display');
    if (displayContainer) displayContainer.style.display = 'none';
    updateShapeInputs();
    syncParameterSamplesMax();
    try { localStorage.removeItem(QUICK_TEST_LAST_VALUES_KEY); } catch (e) { /* ignore */ }
}

var _quickTestRunPendingFormReset = false;

function resetQuickTestFormAfterRunIfPending() {
    if (!_quickTestRunPendingFormReset) return;
    _quickTestRunPendingFormReset = false;
    if (typeof refreshQuickTestForm === 'function') refreshQuickTestForm();
}

function enforceQuickTestSampleSelectionRules() {
    if (typeof currentTest === 'undefined' || currentTest !== 'quick') return;
    const mappings = [
        { cbId: 'param-thickness', samplesId: 'param-samples-thickness' },
        { cbId: 'param-diameter', samplesId: 'param-samples-diameter' },
        { cbId: 'param-width', samplesId: 'param-samples-width' },
        { cbId: 'param-length', samplesId: 'param-samples-length' },
        { cbId: 'param-hardness', samplesId: 'param-samples-hardness' },
        { cbId: 'param-weight', samplesId: 'param-samples-weight' }
    ];
    mappings.forEach(function (m) {
        const cb = document.getElementById(m.cbId);
        const samplesEl = document.getElementById(m.samplesId);
        if (!cb || !samplesEl) return;
        const raw = (samplesEl.value || '').trim();
        const n = parseInt(raw, 10);
        if (cb.checked && (isNaN(n) || n <= 0)) {
            cb.checked = false;
            samplesEl.value = '';
        }
    });
}

// Max sample index that still has at least one parameter to measure (capped by sampleSize).
function getEffectiveMaxSample(recipe) {
    var sampleSize = parseInt(recipe && recipe.sampleSize, 10);
    if (isNaN(sampleSize) || sampleSize < 1) sampleSize = 10;
    sampleSize = Math.min(sampleSize, 100);
    var ps = (recipe && recipe.parameterSamples) || {};
    var params = (recipe && recipe.parameters) || {};
    var maxN = 0;
    var paramKeys = Object.keys(params);
    if (paramKeys.length === 0) {
        Object.keys(ps).forEach(function (k) {
            var n = parseInt(ps[k], 10);
            if (!isNaN(n) && n > maxN) maxN = n;
        });
    } else {
        paramKeys.forEach(function (k) {
            var sampleKey = Object.keys(ps).find(function (pk) {
                return (pk || '').toLowerCase() === (k || '').toLowerCase();
            });
            var n = sampleKey != null ? parseInt(ps[sampleKey], 10) : sampleSize;
            if (isNaN(n) || n < 0) n = sampleSize;
            if (n > maxN) maxN = n;
        });
    }
    if (maxN <= 0) maxN = sampleSize;
    return Math.min(Math.max(maxN, 1), sampleSize);
}

// Returns which parameters to measure for sample index (1-based)
// Aligned with getOrderedParamsForTest; includes Weight. Params with n=0 excluded for all samples.
function getParametersForSample(sampleIndex, recipe) {
    const ps = recipe.parameterSamples || {};
    const totalSamples = parseInt(recipe.sampleSize) || 10;
    const shape = (recipe.shape || 'round').toLowerCase();
    const paramOrder = shape === 'other'
        ? ['Thickness', 'Diameter', 'Length', 'Width', 'Weight', 'Hardness']
        : (shape === 'oblong'
            ? ['Thickness', 'Width', 'Weight', 'Length', 'Hardness']
            : ['Thickness', 'Diameter', 'Weight', 'Hardness']);

    const params = recipe.parameters || {};
    const hasParam = function (p) {
        var key = Object.keys(params).find(function (k) { return (k || '').toLowerCase() === p.toLowerCase(); });
        if (key != null) return true;
        var samplesKey = Object.keys(ps).find(function (k) { return (k || '').toLowerCase() === p.toLowerCase(); });
        if (samplesKey == null) return false;
        var sampleCount = parseInt(ps[samplesKey], 10);
        return !isNaN(sampleCount) && sampleCount > 0;
    };
    return paramOrder.filter(function (p) {
        if (!hasParam(p)) return false;
        const sampleKey = Object.keys(ps).find(function (k) { return (k || '').toLowerCase() === p.toLowerCase(); });
        const n = sampleKey != null ? parseInt(ps[sampleKey], 10) : totalSamples;
        if (n <= 0) return false;
        return sampleIndex <= n;
    });
}

function proceedToTest() {
    if (currentTest === 'quick' || currentTest === 'create-recipe') {
        if (currentShape === 'other') {
            var nameEl = document.getElementById('other-shape-name');
            var errEl = document.getElementById('other-shape-error');
            var name = nameEl ? String(nameEl.value || '').trim() : '';
            var selectedParams = getOtherShapeSelectedParams();
            if (!name) {
                if (errEl) {
                    errEl.textContent = 'Please enter the shape name.';
                    errEl.style.display = 'block';
                }
                if (nameEl) nameEl.focus();
                return;
            }
            if (!selectedParams.length) {
                if (errEl) {
                    errEl.textContent = 'Please select at least one parameter.';
                    errEl.style.display = 'block';
                }
                return;
            }
            if (errEl) {
                errEl.style.display = 'none';
                errEl.textContent = '';
            }
            customShapeName = name;
            otherShapeParams = selectedParams.slice();
        } else {
            customShapeName = '';
            otherShapeParams = [];
        }

        const titleEl = document.querySelector('#page-quick-test .section-title');
        const batchEl = document.getElementById('batch-number-group');

        if (titleEl) {
            titleEl.textContent = currentTest === 'quick' ? 'Quick Test' : 'New Recipe';
        }

        if (batchEl) {
            batchEl.style.display = currentTest === 'create-recipe' ? 'none' : 'block';
        }

        // Reset form when creating a new recipe / quick test, then apply shape visibility
        if (currentTest === 'create-recipe') {
            refreshQuickTestForm();
        }
        if (currentTest === 'quick') {
            refreshQuickTestForm();
        }

        // Update Visible Inputs based on Shape (after form reset)
        updateShapeInputs();

        goToPage('quick-test');
        // Reset to step 1 when entering
        const step1 = document.getElementById('form-step-1');
        const step2 = document.getElementById('form-step-2');
        if (step1) step1.style.display = 'grid';
        if (step2) step2.style.display = 'none';
        const step1Btn = document.querySelector('#form-step-1 .btn-primary');
        if (step1Btn) step1Btn.textContent = currentTest === 'create-recipe' ? 'Save' : 'Next';
    }
}

// ===== TEST SETUP =====
function updateDelayValue(value) {
    const delayValueElement = document.getElementById('delay-value');
    if (delayValueElement) {
        delayValueElement.textContent = `${value}s`;
    }
}

function resolveAnalysisReportNo(recipe, td) {
    var fromTd = td && td.analysisReportNo != null ? String(td.analysisReportNo).trim() : '';
    if (fromTd) return fromTd;
    var fromRecipe = recipe && recipe.analysisReportNo != null ? String(recipe.analysisReportNo).trim() : '';
    if (fromRecipe) return fromRecipe;
    var list = (td && Array.isArray(td.arNumbers) && td.arNumbers.length)
        ? td.arNumbers
        : (recipe && Array.isArray(recipe.arNumbers) ? recipe.arNumbers : []);
    if (list && list.length) {
        var first = String(list[0] || '').trim();
        if (first) return first;
    }
    return '';
}

function getRecipeFromForm() {
    if (typeof enforceQuickTestSampleSelectionRules === 'function') {
        enforceQuickTestSampleSelectionRules();
    }
    const productName = document.getElementById('recipe-product-name')?.value || '';
    const batchNumber = document.getElementById('recipe-batch-number')?.value || '';
    const batchSizeRaw = document.getElementById('recipe-batch-size')?.value;
    const batchSize = (batchSizeRaw != null && String(batchSizeRaw).trim() !== '' && !isNaN(parseInt(batchSizeRaw, 10))) ? parseInt(batchSizeRaw, 10) : null;
    const analysisReportNo = (document.getElementById('recipe-analysis-report-no')?.value || '').trim();
    const sampleSize = document.getElementById('sample-size')?.value || '';
    const parameters = {};
    const parameterSamples = {};
    const labelToSamplesId = { Thickness: 'param-samples-thickness', Diameter: 'param-samples-diameter', Width: 'param-samples-width', Length: 'param-samples-length', Hardness: 'param-samples-hardness', Weight: 'param-samples-weight' };
    const paramItems = document.querySelectorAll('.parameter-item');
    paramItems.forEach((item) => {
        const checkbox = item.querySelector('input[type="checkbox"]');
        const input = item.querySelector('.param-value');
        const label = item.querySelector('.checkbox-label span')?.textContent || '';
        if (checkbox?.checked) {
            let val = input?.value ?? '';
            if (val === '' && paramTolerances[label] != null && paramTolerances[label].nominal !== undefined && paramTolerances[label].nominal !== '') {
                val = String(paramTolerances[label].nominal);
            }
            parameters[label] = val;
            const samplesId = (typeof resolveParamSamplesId === 'function') ? resolveParamSamplesId(label) : labelToSamplesId[label];
            if (samplesId) {
                const samplesEl = document.getElementById(samplesId);
                const raw = samplesEl ? normalizeSamplesFieldValue(samplesEl.value) : '';
                const totalN = (function () {
                    const n = parseInt(sampleSize, 10);
                    return isNaN(n) ? 10 : Math.min(Math.max(n, 1), 100);
                })();
                if (raw === '') {
                    // No per-parameter value: fall back to total sample size
                    parameterSamples[label] = totalN;
                } else {
                    let n = parseInt(raw, 10);
                    if (isNaN(n)) {
                        n = totalN;
                    }
                    if (n < 0) n = 0;
                    if (n > totalN) n = totalN;
                    parameterSamples[label] = n;
                }
            }
        }
    });
    let unit = document.getElementById('unit-selector')?.value || 'Newton (N)';
    let conversionFactor = null;
    if (unit === 'User Defined') {
        const custom = document.getElementById('custom-unit-input')?.value?.trim();
        if (custom) unit = custom;
        conversionFactor = customUnitConversionFactor || null;
    }
    const modeEl = document.querySelector('input[name="mode"]:checked');
    // Prioritize form value over cached variable to ensure latest data
    const mode = (modeEl?.value || (lastSelectedMode != null ? lastSelectedMode : 'auto'));
    const delayEl = document.getElementById('recipe-delay');
    let delay = 0;
    if (mode === 'auto') {
        // Prioritize form value over cached variable to ensure latest data
        if (delayEl && delayEl.value) {
            const d = parseInt(delayEl.value, 10);
            delay = (isNaN(d) || d < 2) ? 2 : (d > 30 ? 30 : d);
        } else if (lastSelectedDelay != null && !isNaN(lastSelectedDelay)) {
            delay = Math.min(30, Math.max(2, parseInt(lastSelectedDelay, 10) || 2));
        } else {
            delay = 2;
        }
    }
    const distanceUnitEl = document.getElementById('distance-unit-selector');
    const distanceUnit = distanceUnitEl ? distanceUnitEl.value : 'mm';
    const weightUnitEl = document.getElementById('weight-unit-selector');
    const weightUnit = weightUnitEl ? weightUnitEl.value : 'gm';
    return {
        id: Date.now(),
        productName: productName,
        batchNumber: batchNumber,
        batchSize: batchSize,
        analysisReportNo: analysisReportNo || '',
        sampleSize: (() => { const n = parseInt(sampleSize, 10); return isNaN(n) ? 1 : Math.min(Math.max(n, 1), 100); })(),
        parameters: parameters,
        parameterSamples: parameterSamples,
        parameterTolerances: { ...paramTolerances },
        unit: unit,
        distanceUnit: distanceUnit,
        weightUnit: weightUnit,
        shape: currentShape || 'round',
        customShapeName: currentShape === 'other' ? (customShapeName || '') : '',
        conversionFactor: conversionFactor,
        mode: mode,
        delay: delay
    };
}

function saveQuickTestLastValues() {
    // Quick Test should not persist values between sessions/opens.
    return;
    const recipe = getRecipeFromForm();
    const modeEl = document.querySelector('input[name="mode"]:checked');
    const delayEl = document.getElementById('recipe-delay');
    const data = {
        productName: recipe.productName,
        batchNumber: recipe.batchNumber,
        sampleSize: String(recipe.sampleSize),
        unit: recipe.unit,
        distanceUnit: recipe.distanceUnit,
        weightUnit: recipe.weightUnit,
        shape: recipe.shape,
        parameters: recipe.parameters,
        parameterSamples: recipe.parameterSamples,
        parameterTolerances: recipe.parameterTolerances || {},
        mode: modeEl?.value || 'auto',
        delay: (delayEl && delayEl.value) ? delayEl.value : ''
    };
    // Keep localStorage for quick test last values (client-side only)
    try {
        localStorage.setItem(QUICK_TEST_LAST_VALUES_KEY, JSON.stringify(data));
    } catch (e) { /* ignore */ }
}

function restoreQuickTestLastValues() {
    // Quick Test should not persist values between sessions/opens.
    return;
    try {
        const raw = localStorage.getItem(QUICK_TEST_LAST_VALUES_KEY);
        if (!raw) return;
        const data = JSON.parse(raw);
        const productEl = document.getElementById('recipe-product-name');
        const batchEl = document.getElementById('recipe-batch-number');
        const sampleEl = document.getElementById('sample-size');
        const unitSel = document.getElementById('unit-selector');
        const customUnit = document.getElementById('custom-unit-input');
        if (productEl && data.productName !== undefined) productEl.value = data.productName;
        if (batchEl && data.batchNumber !== undefined) batchEl.value = data.batchNumber;
        if (sampleEl && data.sampleSize !== undefined) sampleEl.value = data.sampleSize;
        if (unitSel && data.unit) {
            const opts = Array.from(unitSel.options).map(o => o.value);
            if (opts.includes(data.unit)) {
                unitSel.value = data.unit;
                if (customUnit) customUnit.style.display = 'none';
            } else {
                unitSel.value = 'User Defined';
        if (customUnit) {
            customUnit.value = data.unit;
            customUnit.style.display = 'block';
        }
            }
        }
        const distanceUnitSel = document.getElementById('distance-unit-selector');
        if (distanceUnitSel && data.distanceUnit) distanceUnitSel.value = data.distanceUnit;
        const weightUnitSel = document.getElementById('weight-unit-selector');
        if (weightUnitSel && data.weightUnit) weightUnitSel.value = data.weightUnit;
        // Don't overwrite currentShape - it comes from the user's selection on shape-selection page
        updateShapeInputs();
        var labelToIds = {
            Thickness: { cb: 'param-thickness', val: 'thickness-value', samples: 'param-samples-thickness' },
            Diameter: { cb: 'param-diameter', val: 'diameter-value', samples: 'param-samples-diameter' },
            Width: { cb: 'param-width', val: 'width-value', samples: 'param-samples-width' },
            Length: { cb: 'param-length', val: 'length-value', samples: 'param-samples-length' },
            Hardness: { cb: 'param-hardness', val: 'hardness-value', samples: 'param-samples-hardness' },
            Weight: { cb: 'param-weight', val: 'weight-value', samples: 'param-samples-weight' }
        };
        if (currentShape === 'oblong') labelToIds.Length = { cb: 'param-diameter', val: 'diameter-value', samples: 'param-samples-diameter' };
        ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'].forEach(label => {
            const ids = labelToIds[label];
            if (!ids) return;
            const cb = document.getElementById(ids.cb);
            const val = document.getElementById(ids.val);
            const samples = document.getElementById(ids.samples);
            if (data.parameters && data.parameters.hasOwnProperty(label)) {
                if (cb) cb.checked = true;
                if (val) val.value = data.parameters[label] || '';
                if (samples) {
                    if (data.parameterSamples && data.parameterSamples.hasOwnProperty(label)) {
                        samples.value = String(data.parameterSamples[label]);
                    } else {
                        samples.value = data.sampleSize ? String(data.sampleSize) : '';
                    }
                }
            } else {
                if (cb) cb.checked = false;
                if (val) val.value = '';
                if (samples) samples.value = '';
            }
        });
        const modeEl = document.querySelector(`input[name="mode"][value="${data.mode || 'auto'}"]`);
        if (modeEl) modeEl.checked = true;
        const delayEl = document.getElementById('recipe-delay');
        if (delayEl && data.delay !== undefined) delayEl.value = String(data.delay);
        const delayGroup = document.getElementById('delay-group');
        if (delayGroup) delayGroup.style.display = (data.mode || 'auto') === 'auto' ? 'block' : 'none';
        if (data.parameterTolerances) paramTolerances = { ...data.parameterTolerances };
        syncParameterSamplesMax();
    } catch (e) { /* ignore */ }
}

let pendingStartTestCallback = null;
let lastBackOffMm = 2;
var lastBackoffDistanceUnit = 'mm';  // 'mm' or 'inch' - from recipe/form when backoff modal shown
var lastSelectedMode = null;   // 'auto' | 'manual' - from backoff modal for Quick Test
var lastSelectedDelay = null;  // delay in seconds when auto - from delay modal

function handleStartTest() {
    const productName = document.getElementById('recipe-product-name')?.value || '';
    if (!productName.trim()) {
        kioskAlert('Please enter a product name');
        return;
    }
    if (currentTest === 'quick') {
        const batchNumber = document.getElementById('recipe-batch-number')?.value || '';
        if (!batchNumber.trim()) {
            kioskAlert('Please enter a batch number for the quick test.');
            return;
        }
        const sampleSizeVal = document.getElementById('sample-size')?.value?.trim();
        const sampleNum = parseInt(sampleSizeVal, 10);
        if (!sampleSizeVal || isNaN(sampleNum) || sampleNum < 1 || sampleNum > 100) {
            kioskAlert('Please enter Sample Size (1-100).');
            return;
        }
        showBackoffModal();
        return;
    }
    const modeEl = document.querySelector('input[name="mode"]:checked');
    const mode = modeEl?.value || 'auto';
    if (mode === 'auto') {
        showDelayModal(function (delaySeconds) {
            const delayEl = document.getElementById('recipe-delay');
            if (delayEl) delayEl.value = String(delaySeconds);
            startTest();
            if (lastTestRunRecipe) lastTestRunRecipe.delay = delaySeconds;
        });
    } else {
        const delayEl = document.getElementById('recipe-delay');
        if (delayEl) delayEl.value = '0';
        startTest();
    }
}

function showBackoffModal() {
    const modal = document.getElementById('backoff-modal');
    const input = document.getElementById('backoff-modal-input');
    const titleEl = document.getElementById('backoff-modal-title');
    if (!modal || !input) return;
    var unit = 'mm';
    if (lastTestRunRecipe && lastTestRunRecipe.distanceUnit === 'inch') {
        unit = 'inch';
    } else {
        var sel = document.getElementById('distance-unit-selector');
        if (sel && sel.value === 'inch') unit = 'inch';
    }
    lastBackoffDistanceUnit = unit;
    if (titleEl) titleEl.textContent = 'Back Off Distance (' + unit + ')';
    if (unit === 'inch') {
        input.min = '0.08';
        input.max = '1.57';
        input.step = '0.01';
        input.placeholder = 'max 1.57';
        input.value = '';
    } else {
        input.min = '2';
        input.max = '40';
        input.step = '0.01';
        input.placeholder = '';
        input.value = '';
    }
    modal.style.display = 'flex';
    if (typeof focusInputWithOSK === 'function') focusInputWithOSK(input);
}

function closeBackoffModal() {
    const modal = document.getElementById('backoff-modal');
    if (modal) modal.style.display = 'none';
}

async function confirmBackoffAndMode(mode) {
    const input = document.getElementById('backoff-modal-input');
    if (!input) {
        closeBackoffModal();
        return;
    }
    var rawVal = parseFloat(input.value);
    if (isNaN(rawVal)) {
        kioskAlert('Please enter a valid back off distance.');
        return;
    }
    var mm;
    if (lastBackoffDistanceUnit === 'inch') {
        if (rawVal > 1.57) {
            kioskAlert('Maximum is 1.57 inch.');
            return;
        }
        mm = rawVal * 25.4;
    } else {
        if (rawVal < 2) rawVal = 2;
        if (rawVal > 40) rawVal = 40;
        mm = rawVal;
    }
    lastBackOffMm = mm;
    closeBackoffModal();
    lastSelectedMode = mode;
    const modeAuto = document.querySelector('input[name="mode"][value="auto"]');
    const modeManual = document.querySelector('input[name="mode"][value="manual"]');
    if (modeAuto) modeAuto.checked = (mode === 'auto');
    if (modeManual) modeManual.checked = (mode === 'manual');
    const delayEl = document.getElementById('recipe-delay');
    if (delayEl) delayEl.value = (mode === 'auto') ? '' : '0';

    const runLoadedRecipe = async function () {
        if (!loadRecipeRunPending || !lastTestRunRecipe) return;
        showLoadingModal('Preparing test...');
        const recipe = lastTestRunRecipe;
        recipe.backOffMm = lastBackOffMm;
        loadRecipeRunPending = false;
        const minDelay = new Promise(function (r) { setTimeout(r, 10000); });
        const doWork = (async function () {
            try {
                await apiRequest('/api/hardware/test/backoff', { method: 'POST', body: JSON.stringify({ mm: lastBackOffMm }) });
            } catch (e) {
                console.warn('Backoff command failed:', e);
            }
            startTestRun(recipe);
        })();
        await Promise.all([minDelay, doWork]);
        hideLoadingModal();
    };

    if (loadRecipeRunPending) {
        if (lastTestRunRecipe) lastTestRunRecipe.mode = mode;
        if (mode === 'auto') {
            showDelayModal(async function (delaySeconds) {
                if (lastTestRunRecipe) lastTestRunRecipe.delay = delaySeconds;
                await runLoadedRecipe();
            });
        } else {
            if (lastTestRunRecipe) lastTestRunRecipe.delay = 0;
            runLoadedRecipe();
        }
        return;
    }
    if (mode === 'auto') {
        showDelayModal(async function (delaySeconds) {
            lastSelectedDelay = delaySeconds;
            const del = document.getElementById('recipe-delay');
            if (del) del.value = String(delaySeconds);
            showLoadingModal('Preparing test...');
            var minDelay = new Promise(function (r) { setTimeout(r, 10000); });
            try {
                await Promise.all([minDelay, startTest()]);
                if (lastTestRunRecipe) lastTestRunRecipe.delay = delaySeconds;
            } catch (e) {
                console.error('startTest failed:', e);
                kioskAlert('Failed to start test: ' + (e.message || 'Unknown error'));
            } finally {
                hideLoadingModal();
                lastSelectedMode = null;
                lastSelectedDelay = null;
            }
        });
    } else {
        lastSelectedDelay = 0;
        showLoadingModal('Preparing test...');
        var minDelay = new Promise(function (r) { setTimeout(r, 10000); });
        try {
            await Promise.all([minDelay, startTest()]);
        } finally {
            hideLoadingModal();
            lastSelectedMode = null;
            lastSelectedDelay = null;
        }
    }
}

async function handleSaveRecipeFromStep2() {
    const recipe = await saveRecipe();
    if (recipe) {
        goToPage('manage-recipes');
        setTimeout(() => displayRecipeList(), 100);
    }
}

function showDelayModal(onConfirm) {
    const modal = document.getElementById('delay-modal');
    const input = document.getElementById('delay-modal-input');
    if (!modal || !input) return;
    const saved = document.getElementById('recipe-delay');
    const prev = saved && saved.value && !isNaN(parseInt(saved.value, 10)) ? parseInt(saved.value, 10) : 5;
    input.value = Math.min(30, Math.max(2, prev));
    pendingStartTestCallback = onConfirm;
    modal.style.display = 'flex';
}

function closeDelayModal() {
    const modal = document.getElementById('delay-modal');
    if (modal) modal.style.display = 'none';
    pendingStartTestCallback = null;
}

function confirmDelayModal() {
    const input = document.getElementById('delay-modal-input');
    if (!input || !pendingStartTestCallback) {
        closeDelayModal();
        return;
    }
    let v = parseInt(input.value, 10);
    if (isNaN(v) || v < 2) v = 2;
    if (v > 30) v = 30;
    const callback = pendingStartTestCallback;
    closeDelayModal();
    if (callback) callback(v);
}

async function startTest() {
    const productName = document.getElementById('recipe-product-name')?.value || '';
    if (!productName.trim()) {
        kioskAlert('Please enter a product name');
        return;
    }
    if (currentTest === 'quick') {
        const batchNumber = document.getElementById('recipe-batch-number')?.value || '';
        if (!batchNumber.trim()) {
            kioskAlert('Please enter a batch number for the quick test.');
            return;
        }
        // Do not block navigation on backoff failure; always proceed to test screen
        try {
            await apiRequest('/api/hardware/test/backoff', {
                method: 'POST',
                body: JSON.stringify({ mm: lastBackOffMm })
            });
        } catch (e) {
            console.warn('Backoff command failed:', e);
            // Non-blocking: user can still start test from test-run screen
        }
    }
    // Ensure we read the latest form data before starting test
    // getRecipeFromForm() reads directly from DOM elements, ensuring fresh values
    const recipe = getRecipeFromForm();
    if (currentTest === 'quick' && recipe) {
        recipe.backOffMm = lastBackOffMm;
        _quickTestRunPendingFormReset = true;
    }
    lastTestRunRecipe = recipe;
    startTestRun(recipe);
}

// ===== API HELPER FUNCTIONS =====
async function apiRequest(endpoint, options = {}) {
    try {
        var url = endpoint;
        if (typeof url === 'string' && url.indexOf('undefined/') === 0) {
            url = url.slice('undefined'.length);
        }
        const opts = options || {};
        const headers = {
            'Content-Type': 'application/json',
            ...(opts.headers || {})
        };
        if (typeof window !== 'undefined' && window.currentUser) {
            let hdrRole = window.currentUser.role;
            if (!hdrRole && typeof getCurrentRole === 'function') {
                const gr = getCurrentRole();
                if (gr) hdrRole = gr;
            }
            if (hdrRole) headers['X-User-Role'] = hdrRole;
            if (window.currentUser.name) headers['X-User-Name'] = window.currentUser.name;
            if (window.currentUser.username) headers['X-User-Username'] = window.currentUser.username;
        }
        const fetchOpts = {
            method: opts.method || 'GET',
            headers
        };
        if (opts.body !== undefined) {
            fetchOpts.body = typeof opts.body === 'string' ? opts.body : JSON.stringify(opts.body);
        }
        const response = await fetch(url, fetchOpts);
        if (!response.ok) {
            var rawText = '';
            try { rawText = await response.text(); } catch (e) { rawText = ''; }
            var error = {};
            try { error = rawText ? JSON.parse(rawText) : {}; } catch (e) { error = {}; }
            var msg = error.error || error.message || '';
            if (!msg) {
                msg = rawText && rawText.length < 180 ? rawText : ('Request failed (HTTP ' + response.status + ')');
            }
            if (response.status === 403 && /permission|forbidden/i.test(msg)) {
                // Keep server text; callers may specialize.
            }
            throw new Error(msg);
        }
        const ct = response.headers.get('content-type') || '';
        if (ct.indexOf('json') !== -1) {
            return await response.json();
        }
        return await response.text();
    } catch (e) {
        console.error('API request failed:', e);
        throw e;
    }
}

// ===== REPORTS LIST (Disintegration-style) =====
const REPORTS_STORAGE_KEY = 'hardnessReports';
let currentReportFilter = 'all';

async function getReports(filterType) {
    try {
        var filter = (filterType === 'test' || filterType === 'validation' || filterType === 'calibration' || filterType === 'unapproved')
            ? filterType
            : 'all';
        var base = (typeof API_BASE !== 'undefined' && API_BASE) ? API_BASE : '';
        const result = await apiRequest(base + '/api/data/reports?filter=' + encodeURIComponent(filter));
        return result.reports || [];
    } catch (e) {
        console.error('Failed to fetch reports:', e);
        return [];
    }
}

async function saveReport(reportData) {
    try {
        const report = {
            name: reportData.name || 'Test Report - ' + (reportData.productName || 'Unknown'),
            type: reportData.type || 'test',
            createdAt: reportData.createdAt || new Date().toISOString(),
            completedAt: reportData.completedAt || new Date().toISOString(),
            testData: Object.assign({}, reportData)
        };
        if (reportData.recipe) report.recipe = reportData.recipe;
        if (reportData.statistics) report.statistics = reportData.statistics;
        if (typeof stampOperatorOnTestReportPayload === 'function') {
            stampOperatorOnTestReportPayload(report);
        }
        const result = await apiRequest('/api/data/reports', {
            method: 'POST',
            body: report
        });
        return result.id || result.report?.id;
    } catch (e) {
        console.error('Failed to save report:', e);
        throw e;
    }
}

var _auditLoadMessageTimers = [];

function showAuditTrailsLoadingOverlay() {
    if (typeof hideAuditTrailsLoadingOverlay === 'function') hideAuditTrailsLoadingOverlay();
    if (typeof showLoadingOverlay === 'function') {
        showLoadingOverlay('Audit Trails', 'Fetching audit trails...', { cancellable: false });
    }
    _auditLoadMessageTimers.push(setTimeout(function () {
        if (typeof setLoadingMessage === 'function') setLoadingMessage('Processing audit trails...', 'Please wait.');
    }, 450));
    _auditLoadMessageTimers.push(setTimeout(function () {
        if (typeof setLoadingMessage === 'function') setLoadingMessage('Loading audit trails...', 'Please wait.');
    }, 950));
}

function hideAuditTrailsLoadingOverlay() {
    _auditLoadMessageTimers.forEach(function (id) { clearTimeout(id); });
    _auditLoadMessageTimers = [];
    if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
}

function _populateAuditFilterDropdowns(userEl, actionEl, fullList) {
    var users = [];
    var actions = [];
    (fullList || []).forEach(function (e) {
        var u = e.user || '--';
        if (users.indexOf(u) === -1) users.push(u);
        var a = e.action || '';
        if (a && actions.indexOf(a) === -1) actions.push(a);
    });
    users.sort();
    actions.sort();
    if (userEl) {
        userEl.innerHTML = '<option value="">All</option>';
        users.forEach(function (u) { userEl.appendChild(new Option(u, u)); });
    }
    if (actionEl) {
        actionEl.innerHTML = '<option value="">All</option>';
        actions.forEach(function (a) { actionEl.appendChild(new Option(a, a)); });
    }
}

function _auditEntrySortMs(entry) {
    var raw = entry && (entry.dateTime || entry.date_time || '');
    var s = String(raw || '').trim();
    // dd/mm/yyyy HH:MM:SS
    var m = s.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?/);
    if (m) {
        return Date.UTC(
            parseInt(m[3], 10),
            parseInt(m[2], 10) - 1,
            parseInt(m[1], 10),
            parseInt(m[4] || '0', 10),
            parseInt(m[5] || '0', 10),
            parseInt(m[6] || '0', 10)
        );
    }
    var ts = parseInt(entry && entry.timestamp, 10);
    return isNaN(ts) ? 0 : ts;
}

function _sortAuditEntriesLatestFirst(list) {
    var rows = (list || []).slice();
    rows.sort(function (a, b) {
        var d = _auditEntrySortMs(b) - _auditEntrySortMs(a);
        if (d) return d;
        var tb = parseInt(b && b.timestamp, 10) || 0;
        var ta = parseInt(a && a.timestamp, 10) || 0;
        if (tb !== ta) return tb - ta;
        return (parseInt(b && b.id, 10) || 0) - (parseInt(a && a.id, 10) || 0);
    });
    return rows;
}

function _renderAuditLogRows(tbody, list) {
    if (!tbody) return;
    tbody.innerHTML = '';
    list = _sortAuditEntriesLatestFirst(list);
    if (!list || !list.length) {
        var emptyRow = document.createElement('tr');
        emptyRow.innerHTML = '<td colspan="5" style="text-align:center;padding:24px;color:#9ca3af;">No audit entries match the filters.</td>';
        tbody.appendChild(emptyRow);
        return;
    }
    list.forEach(function (entry) {
        var row = document.createElement('tr');
        var roleLabel = (typeof displayRoleLabel === 'function')
            ? displayRoleLabel(entry.role || '--')
            : (entry.role || '--');
        row.innerHTML =
            '<td>' + (entry.dateTime || '') + '</td>' +
            '<td>' + (entry.user || '--') + '</td>' +
            '<td>' + roleLabel + '</td>' +
            '<td>' + (entry.action || '') + '</td>' +
            '<td>' + (entry.details || '') + '</td>';
        tbody.appendChild(row);
    });
}

function isFactorySessionUser(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    var role = (u.role != null ? String(u.role) : '').toLowerCase();
    if (typeof isFactoryLikeRole === 'function') return isFactoryLikeRole(role, u);
    return role === 'factory';
}

function userCanViewReports(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    return typeof canAccess === 'function' && canAccess(u, 'reports-view');
}

/** Print A4 / thermal: factory always; others need View and print reports (reports-view). */
function userCanPrintReports(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    return userCanViewReports(u);
}

function userCanApproveReportsAccess(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    if (typeof canAccess !== 'function') return false;
    // Report-approve cards alone — do not require test/validation run access.
    return canAccess(u, 'test-report-approve')
        || canAccess(u, 'validation-report-approve')
        || canAccess(u, 'calibration-report-approve');
}

function userCanAccessReportsHub(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    if (typeof canAccess !== 'function') return false;
    return canAccess(u, 'reports-view')
        || canAccess(u, 'audit-view')
        || userCanApproveReportsAccess(u);
}

function userCanAccessUnapprovedReports(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    return (typeof userCanViewReports === 'function' && userCanViewReports(u))
        || userCanApproveReportsAccess(u);
}

function userCanOpenReportPreview(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    if (typeof canAccess !== 'function') return false;
    // Preview: view, post-run operator path, or report-approve alone (not run access).
    return canAccess(u, 'reports-view')
        || canAccess(u, 'recipe-test')
        || canAccess(u, 'validation-test')
        || canAccess(u, 'calibration-menu')
        || userCanApproveReportsAccess(u);
}

function denyPermission(actionLabel) {
    if (typeof showAppModal === 'function') {
        showAppModal(
            'You do not have permission to ' + (actionLabel || 'perform this action') + '.',
            'Permission'
        );
    } else {
        kioskAlert('You do not have permission to ' + (actionLabel || 'perform this action') + '.');
    }
}

/**
 * Dual-control USB export (leaktest/friability parity).
 * Factory bypasses; otherwise a verifier with export-approve must sign.
 * Missing this helper caused: empty token → "Export cancelled — approval is required"
 * and Audit Trails card to throw (ReferenceError) when exporting.
 */
function _ensureExportApprovalToken() {
    var role = typeof getCurrentRole === 'function' ? String(getCurrentRole() || '').toLowerCase() : '';
    if (role === 'factory') return Promise.resolve('');
    var openModal = (typeof openApprovalVerifyModal === 'function')
        ? openApprovalVerifyModal
        : (typeof openAdminApprovalVerifyModal === 'function' ? openAdminApprovalVerifyModal : null);
    if (!openModal) {
        return Promise.reject(new Error('Export approval UI is missing.'));
    }
    return openModal({
        purpose: 'export',
        titleText: 'Export approval',
        subtitleText: 'Enter credentials of a different user with export approval permission. You cannot approve your own export.',
        usernameLabelText: 'Verifier username',
        usernamePlaceholder: 'Username',
        emptyCredentialsMessage: 'Enter verifier username and password.'
    }).then(function (result) {
        // openApprovalVerifyModal resolves a token string; admin modal may resolve {token}.
        if (result == null) return '';
        if (typeof result === 'string') return result;
        if (typeof result === 'object' && result.token) return String(result.token);
        return '';
    });
}

/** Initiator permission only (leaktest/friability): export-usb. export-approve is for the verifier. */
function userCanExportToUsb(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    if (typeof userHasInternalKey === 'function' && userHasInternalKey(u, 'export-usb')) return true;
    return typeof canAccess === 'function' && canAccess(u, 'export-usb');
}

function _friendlyExportError(err) {
    var raw = '';
    if (err && err.message) raw = String(err.message);
    else if (typeof err === 'string') raw = err;
    else if (err != null) raw = String(err);
    var t = raw.toLowerCase();
    if (t.indexOf('no external pendrive') !== -1 || t.indexOf('not detected') !== -1)
        return 'No external pendrive detected. Please connect a USB pendrive and try again.';
    if (t.indexOf('multiple pendrives') !== -1)
        return 'Multiple pendrives detected. Please disconnect extras and try again.';
    if (t.indexOf('could not access') !== -1 || t.indexOf('not authorized') !== -1 || t.indexOf('mount') !== -1)
        return 'Could not access the pendrive. Reconnect it and try again.';
    if (t.indexOf('disk full') !== -1 || t.indexOf('no space') !== -1)
        return 'Pendrive is full. Free space or use a different pendrive.';
    if (t.indexOf('own export') !== -1 || t.indexOf('cannot approve your own export') !== -1)
        return 'You cannot approve your own export. Another user with export approval permission must verify.';
    if (t.indexOf('must be approved') !== -1 || t.indexOf('before print or export') !== -1)
        return 'This report must be approved before export.';
    if (t.indexOf('forbidden') !== -1 || t.indexOf('not permitted') !== -1)
        return 'You do not have permission to export to USB. Export requires the Export reports and audit (USB) permission; a different user with Export approval must verify.';
    return 'Failed to export. Please format the pendrive (FAT32 or exFAT) and try again.';
}

/** Hide sidebar / home tiles the current user cannot access (RBAC). */
function refreshShellAccessVisibility() {
    var u = window.currentUser;
    document.querySelectorAll('.nav-item[data-page]').forEach(function (btn) {
        var page = btn.getAttribute('data-page');
        var feat = btn.getAttribute('data-rbac-nav');
        if (!feat && typeof SCREEN_FEATURE_MAP !== 'undefined' && SCREEN_FEATURE_MAP[page]) {
            feat = SCREEN_FEATURE_MAP[page];
        }
        if (!feat) feat = page;
        var ok = true;
        if (page === 'home') {
            ok = true;
        } else if (page === 'reports') {
            ok = !!(u && typeof userCanAccessReportsHub === 'function' && userCanAccessReportsHub(u));
        } else if (page === 'validate' && u && typeof canAccessValidationOrCalibration === 'function') {
            ok = canAccessValidationOrCalibration(u);
        } else if (u && typeof canAccess === 'function') {
            ok = canAccess(u, feat);
        } else if (!u) {
            ok = false;
        }
        btn.style.display = ok ? '' : 'none';
    });
    document.querySelectorAll('.test-card[data-rbac-nav]').forEach(function (el) {
        var feat = el.getAttribute('data-rbac-nav');
        var ok = u && typeof canAccess === 'function' && feat ? canAccess(u, feat) : false;
        el.style.display = ok ? '' : 'none';
    });
    if (typeof refreshReportsActionButtons === 'function') refreshReportsActionButtons();
    if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();
    if (typeof updateSettingsVisibility === 'function') updateSettingsVisibility();
}

function refreshReportsActionButtons() {
    var u = window.currentUser;
    var canReports = typeof userCanViewReports === 'function' && userCanViewReports(u);
    var canUnapproved = typeof userCanAccessUnapprovedReports === 'function'
        ? userCanAccessUnapprovedReports(u)
        : canReports;
    var canAudit = typeof canViewAuditLog === 'function' && canViewAuditLog();
    var canRecipes = !!(u && typeof canAccess === 'function' && (
        canAccess(u, 'recipe-list') || canAccess(u, 'recipe-manage') || canAccess(u, 'recipe-test')
    ));
    var canExport = u && typeof userCanExportToUsb === 'function' && userCanExportToUsb(u);

    var testBtn = document.querySelector('.reports-filter-test');
    var valBtn = document.querySelector('.reports-filter-validation');
    var calBtn = document.querySelector('.reports-filter-calibration');
    var unapprBtn = document.querySelector('.reports-filter-unapproved');
    if (testBtn) testBtn.style.display = canReports ? '' : 'none';
    if (valBtn) valBtn.style.display = canReports ? '' : 'none';
    if (calBtn) calBtn.style.display = canReports ? '' : 'none';
    if (unapprBtn) unapprBtn.style.display = canUnapproved ? '' : 'none';

    var auditBtn = document.querySelector('.reports-filter-audit');
    if (auditBtn) auditBtn.style.display = canAudit ? '' : 'none';

    var expBtn = document.querySelector('.reports-filter-export');
    if (expBtn) expBtn.style.display = canExport ? '' : 'none';

    var recipeBtn = document.querySelector('.reports-filter-recipes');
    if (recipeBtn) recipeBtn.style.display = canRecipes ? '' : 'none';

    var audEx = document.querySelector('.audit-filter-export');
    if (audEx) audEx.style.display = canExport && canAudit ? '' : 'none';

    // Both export cards require export-usb (initiator). export-approve alone cannot start export.
    var exportAuditCard = document.getElementById('export-audit-trails-card');
    if (exportAuditCard) exportAuditCard.style.display = (canAudit && canExport) ? '' : 'none';

    var exportReportsBtn = document.querySelector('#page-export button[onclick*="exportFromSelection(\'reports\')"]');
    if (exportReportsBtn) exportReportsBtn.style.display = canReports && canExport ? '' : 'none';

    if (typeof updateReportPreviewPrintExportButtons === 'function') {
        updateReportPreviewPrintExportButtons(window._lastReportPreview || null);
    }
}

async function loadReports(filterType, opts) {
    opts = opts || {};
    var canReports = typeof userCanViewReports === 'function' && userCanViewReports();
    var canUnapproved = typeof userCanAccessUnapprovedReports === 'function'
        ? userCanAccessUnapprovedReports()
        : canReports;
    var canAudit = typeof canViewAuditLog === 'function' && canViewAuditLog();
    // Approve-only (report-approve, no reports-view): land on Unapproved — not the archive.
    if (!canReports && canUnapproved && filterType !== 'audit' && filterType !== 'unapproved') {
        filterType = 'unapproved';
    }
    // Audit-only users: always land on Audit Trails (do not show/block on empty reports list).
    if (!canReports && !canUnapproved && canAudit && filterType !== 'audit') {
        filterType = 'audit';
        if (!opts.logView) opts = Object.assign({}, opts, { logView: true });
    }

    if (filterType) {
        currentReportFilter = filterType;
    } else {
        currentReportFilter = 'all';
    }

    const tbody = document.getElementById('reports-table-body');
    if (!tbody) return;

    var theadRow = document.getElementById('reports-thead-row');
    var auditBar = document.getElementById('audit-filters-bar');
    if (typeof refreshReportsActionButtons === 'function') refreshReportsActionButtons();
    else if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();

    // Audit Trails button must load audit entries — never fall through to report list.
    if (filterType === 'audit') {
        if (typeof canViewAuditLog === 'function' && !canViewAuditLog()) {
            if (typeof showAppModal === 'function') {
                showAppModal("You Don't Have Access to Audit Trail", 'Audit');
            } else {
                kioskAlert("You Don't Have Access to Audit Trail");
            }
            return;
        }
        if (auditBar) auditBar.style.display = '';
        if (theadRow) {
            theadRow.innerHTML = '<th>Date & Time</th><th>User</th><th>Role</th><th>Action</th><th>Details</th>';
        }
        tbody.innerHTML = '';

        var userEl = document.getElementById('audit-filter-user');
        var roleEl = document.getElementById('audit-filter-role');
        var actionEl = document.getElementById('audit-filter-action');
        var fromDate = document.getElementById('audit-filter-from-date');
        var fromTime = document.getElementById('audit-filter-from-time');
        var toDate = document.getElementById('audit-filter-to-date');
        var toTime = document.getElementById('audit-filter-to-time');
        var fromTs = '';
        var toTs = '';
        if (fromDate && fromDate.value) {
            var parts = fromDate.value.split('-');
            var h = fromTime && fromTime.value ? parseInt(fromTime.value.slice(0, 2), 10) : 0;
            var m = fromTime && fromTime.value ? parseInt(fromTime.value.slice(3, 5), 10) : 0;
            fromTs = new Date(parseInt(parts[0], 10), parseInt(parts[1], 10) - 1, parseInt(parts[2], 10), h, m, 0, 0).getTime();
        }
        if (toDate && toDate.value) {
            var parts2 = toDate.value.split('-');
            var h2 = toTime && toTime.value ? parseInt(toTime.value.slice(0, 2), 10) : 23;
            var m2 = toTime && toTime.value ? parseInt(toTime.value.slice(3, 5), 10) : 59;
            toTs = new Date(parseInt(parts2[0], 10), parseInt(parts2[1], 10) - 1, parseInt(parts2[2], 10), h2, m2, 59, 999).getTime();
        }
        var q = [];
        if (opts.logView) q.push('log_view=1');
        if (userEl && userEl.value) q.push('user=' + encodeURIComponent(userEl.value));
        if (roleEl && roleEl.value) q.push('role=' + encodeURIComponent(roleEl.value));
        if (actionEl && actionEl.value) q.push('action=' + encodeURIComponent(actionEl.value));
        if (fromTs) q.push('from=' + fromTs);
        if (toTs) q.push('to=' + toTs);
        var base = (typeof API_BASE !== 'undefined' && API_BASE) ? API_BASE : '';
        var auditUrl = base + '/api/data/audit-log' + (q.length ? '?' + q.join('&') : '');
        showAuditTrailsLoadingOverlay();
        try {
            var data = await apiRequest(auditUrl);
            var list = (data && data.entries) ? data.entries : [];
            if (userEl && userEl.options.length <= 1) {
                try {
                    var full = await apiRequest(base + '/api/data/audit-log');
                    var fullList = (full && full.entries) ? full.entries : [];
                    _populateAuditFilterDropdowns(userEl, actionEl, fullList);
                } catch (ePop) { /* keep current dropdowns */ }
            }
            _renderAuditLogRows(tbody, list);
        } catch (eAud) {
            tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:24px;color:#9ca3af;">Unable to load audit log.</td></tr>';
        } finally {
            hideAuditTrailsLoadingOverlay();
        }
        return;
    }

    if (!canReports) {
        if (canUnapproved) {
            filterType = 'unapproved';
            currentReportFilter = 'unapproved';
        } else if (canAudit) {
            return loadReports('audit', opts);
        } else {
            if (typeof denyPermission === 'function') denyPermission('view reports');
            tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:24px;color:#9ca3af;">No access to reports.</td></tr>';
            if (auditBar) auditBar.style.display = 'none';
            return;
        }
    }

    const filter = (filterType === 'test' || filterType === 'validation' || filterType === 'calibration' || filterType === 'unapproved')
        ? filterType
        : 'all';
    // Approve-only sessions may only load the Unapproved queue.
    if (!canReports && filter !== 'unapproved') {
        tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:24px;color:#9ca3af;">No access to reports.</td></tr>';
        if (auditBar) auditBar.style.display = 'none';
        return;
    }
    // Server applies visibility: pending only for Unapproved; type tabs hide pending (leaktest parity).
    let reports = await getReports(filter);

    if (theadRow) {
        theadRow.innerHTML = '<th>SL No</th><th>Report Name</th><th>Status</th><th>Creation Time</th><th>Action</th>';
    }
    if (auditBar) auditBar.style.display = 'none';

    tbody.innerHTML = '';

    if (reports.length === 0) {
        tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:24px;color:#9ca3af;">' +
            (filter === 'unapproved' ? 'No unapproved reports.' : 'No reports found.') +
            '</td></tr>';
        return;
    }

    reports.forEach((r, i) => {
        const timeSource = r.completedAt || r.createdAt || null;
        let dateStr = '--:--';
        if (timeSource) {
            const date = new Date(timeSource);
            if (!isNaN(date.getTime())) {
                const hours = String(date.getHours()).padStart(2, '0');
                const mins = String(date.getMinutes()).padStart(2, '0');
                const datePart = date.toLocaleDateString('en-GB', { day: '2-digit', month: '2-digit', year: 'numeric' });
                dateStr = datePart + '<br>' + hours + ':' + mins;
            }
        }
        var reportName = r.name || (r.type === 'validation' ? ('Validation - ' + (r.validationSubtype || 'load')) : (r.type === 'calibration' ? ('Calibration - ' + (r.calibrationSubtype || 'load')) : 'Report'));
        var appr = String(r.reportApprovalStatus || '').trim().toLowerCase();
        var statusLabel = 'Approved';
        var statusClass = 'report-status-approved';
        if (appr === 'pending') {
            statusLabel = 'Unapproved';
            statusClass = 'report-status-pending';
        } else if (appr === 'aborted') {
            statusLabel = 'Aborted';
            statusClass = 'report-status-aborted';
        }

        const row = document.createElement('tr');
        row.innerHTML =
            '<td>' + (i + 1) + '</td>' +
            '<td>' + reportName + '</td>' +
            '<td><span class="report-status-badge ' + statusClass + '">' + statusLabel + '</span></td>' +
            '<td>' + dateStr + '</td>' +
            '<td><button class="reports-open-btn" onclick="openReportPreview(' + r.id + ')">Open</button></td>';
        tbody.appendChild(row);
    });
}

function filterReports(type) {
    if (type === 'audit' && typeof canViewAuditLog === 'function' && !canViewAuditLog()) {
        if (typeof showAppModal === 'function') {
            showAppModal("You Don't Have Access to Audit Trail", 'Audit');
        } else {
            kioskAlert("You Don't Have Access to Audit Trail");
        }
        return;
    }
    if (type !== 'audit' && typeof userCanViewReports === 'function' && !userCanViewReports()) {
        if (typeof canViewAuditLog === 'function' && canViewAuditLog()) {
            loadReports('audit', { logView: true });
            return;
        }
        if (typeof denyPermission === 'function') denyPermission('view reports');
        return;
    }
    var wasAudit = currentReportFilter === 'audit';
    var willAudit = type === 'audit';
    // log_view=1 only when intentionally opening the Audit Trails tab.
    loadReports(type, willAudit && !wasAudit ? { logView: true } : {});
}

function closeReportPreviewToReports() {
    var preview = window._lastReportPreview || {};
    var previewType = String(preview.type || '').trim().toLowerCase();
    var appr = String(preview.reportApprovalStatus || '').trim().toLowerCase();
    if (appr === 'pending') {
        currentReportFilter = 'unapproved';
    } else if (previewType === 'test' || previewType === 'validation' || previewType === 'calibration') {
        currentReportFilter = previewType;
    }
    goToPage('reports');
    if (typeof loadReports === 'function') loadReports(currentReportFilter || 'all');
}

function exportSuccessUserMessage(result, reportsPhrase) {
    var dir = (result && result.export_directory) ? String(result.export_directory) : '';
    if (!dir && result && result.exported_files && result.exported_files.length) {
        var fp = String(result.exported_files[0]);
        var slash = Math.max(fp.lastIndexOf('/'), fp.lastIndexOf('\\'));
        if (slash >= 0) dir = fp.slice(0, slash);
    }
    var msg = reportsPhrase + ' exported to USB';
    if (dir) msg += ':\n' + dir;
    return msg;
}

function _summariseExportResult(result) {
    var count = result && typeof result.count === 'number' ? result.count : 0;
    var fails = result && result.failed && result.failed.length ? result.failed.length : 0;
    if (count > 0 && !fails) {
        return count === 1
            ? 'Report export successful.'
            : count + ' reports exported successfully.';
    }
    if (count > 0 && fails) {
        return count + ' exported, ' + fails + ' failed.';
    }
    return 'Export completed with no files written.';
}

/**
 * TapDensity-parity USB report export:
 * approval page → pendrive pick → NDJSON stream with verify token.
 */

/** USB export verify/retention dialogs (LeakTest confirm contract). */
function showUsbExportVerifyModal(opts) {
    opts = opts || {};
    return new Promise(function (resolve) {
        var overlay = document.getElementById('app-modal-overlay');
        var titleEl = document.getElementById('app-modal-title');
        var msgEl = document.getElementById('app-modal-message');
        var buttonsEl = document.getElementById('app-modal-buttons');
        if (!overlay || !titleEl || !msgEl || !buttonsEl) {
            resolve(window.confirm(opts.fallbackConfirm || 'Was the export successful?'));
            return;
        }
        if (typeof appModalResolve !== 'undefined' && appModalResolve) {
            try { appModalResolve(false); } catch (e) {}
        }
        appModalResolve = resolve;
        titleEl.textContent = opts.title || 'Verify Export';
        msgEl.textContent = opts.message || 'Verify the files on the USB pendrive.\n\nWas the export successful?';
        buttonsEl.innerHTML = '';
        var noBtn = document.createElement('button');
        noBtn.type = 'button';
        noBtn.className = 'btn-role-select btn-confirm-cancel';
        noBtn.textContent = opts.noLabel || 'No — Export again';
        noBtn.onclick = function () {
            overlay.style.display = 'none';
            if (appModalResolve) {
                appModalResolve(false);
                appModalResolve = null;
            }
        };
        var yesBtn = document.createElement('button');
        yesBtn.type = 'button';
        yesBtn.className = 'btn-role-select btn-confirm-ok';
        yesBtn.textContent = opts.yesLabel || 'Yes — Verified';
        yesBtn.onclick = function () {
            overlay.style.display = 'none';
            if (appModalResolve) {
                appModalResolve(true);
                appModalResolve = null;
            }
        };
        buttonsEl.appendChild(noBtn);
        buttonsEl.appendChild(yesBtn);
        overlay.style.display = 'flex';
    });
}

function showUsbExportRetentionModal(opts) {
    opts = opts || {};
    return new Promise(function (resolve) {
        var overlay = document.getElementById('app-modal-overlay');
        var titleEl = document.getElementById('app-modal-title');
        var msgEl = document.getElementById('app-modal-message');
        var buttonsEl = document.getElementById('app-modal-buttons');
        if (!overlay || !titleEl || !msgEl || !buttonsEl) {
            window.alert(opts.message || 'Export verified.');
            resolve(true);
            return;
        }
        titleEl.textContent = opts.title || 'Export Verified';
        msgEl.textContent = opts.message || 'Export verified successfully.';
        buttonsEl.innerHTML = '';
        var okBtn = document.createElement('button');
        okBtn.type = 'button';
        okBtn.className = 'btn-role-select btn-confirm-ok';
        okBtn.textContent = 'OK';
        okBtn.onclick = function () {
            overlay.style.display = 'none';
            resolve(true);
        };
        buttonsEl.appendChild(okBtn);
        overlay.style.display = 'flex';
    });
}

function showAuditExportVerifyModal() {
    return showUsbExportVerifyModal({
        title: 'Verify Audit Export',
        message: 'Verify the PDF on the USB pendrive.\n\nWas the audit trail export successful?'
    });
}

function showAuditExportRetentionModal(entriesScheduled) {
    var n = parseInt(entriesScheduled, 10);
    if (isNaN(n) || n < 0) n = 0;
    return showUsbExportRetentionModal({
        title: 'Audit Export Verified',
        message:
            'Export verified successfully.\n\n' +
            'The ' + n + ' audit entries included in this export will be permanently removed from this device after 24 hours.\n\n' +
            'Ensure your USB copy is complete and stored safely.'
    });
}

function showReportExportVerifyModal() {
    return showUsbExportVerifyModal({
        title: 'Verify Report Export',
        message: 'Verify the report PDF(s) on the USB pendrive.\n\nWas the report export successful?'
    });
}

function showReportExportRetentionModal(reportsScheduled) {
    var n = parseInt(reportsScheduled, 10);
    if (isNaN(n) || n < 0) n = 0;
    return showUsbExportRetentionModal({
        title: 'Report Export Verified',
        message:
            'Export verified successfully.\n\n' +
            'The ' + n + ' report(s) included in this export will be permanently removed from this device after 24 hours.\n\n' +
            'Ensure your USB copy is complete and stored safely.'
    });
}

function _clientAuditExportOutcome(action, detail, outcome) {
    try {
        if (typeof logAuditEvent === 'function') {
            logAuditEvent(action, detail, {
                eventType: 'compliance',
                entityType: 'export',
                outcome: outcome || 'failed'
            });
        }
    } catch (e) { /* keep USB flow alive */ }
}

function _confirmReportExportAfterUsb(evt, titleText, retryReportIds) {
    var exportId = evt && (evt.export_id || evt.batchId || evt.batch_id) ? (evt.export_id || evt.batchId || evt.batch_id) : '';
    var retryIds = Array.isArray(retryReportIds) ? retryReportIds.slice() : (window._pendingExportRetryIds || null);
    var allowAutoRetry = window._reportExportAutoRetryAllowed !== false;
    var base = (typeof API_BASE !== 'undefined' && API_BASE) ? API_BASE : '';
    showReportExportVerifyModal().then(function (verified) {
        if (!verified) {
            var failBody = { export_id: exportId, verified: false };
            if (typeof showLoadingOverlay === 'function') {
                showLoadingOverlay(titleText || 'Export Reports', 'Recording failed export...', { cancellable: false });
            }
            apiRequest(base + '/api/reports/export/confirm', {
                method: 'POST',
                body: failBody
            }).then(function (failRes) {
                if (!failRes || failRes.success !== true) {
                    _clientAuditExportOutcome('Reports export failed', 'Operator reported USB unsuccessful', 'failed');
                }
                return failRes;
            }).catch(function () {
                _clientAuditExportOutcome('Reports export failed', 'Operator reported USB unsuccessful', 'failed');
                return null;
            }).then(function () {
                if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
                if (allowAutoRetry && retryIds && retryIds.length) {
                    window._reportExportAutoRetryAllowed = false;
                    window._pendingExportRetryIds = null;
                    if (typeof showAppModal === 'function') {
                        showAppModal(
                            'Export failed. Exporting again...',
                            titleText || 'Export Reports',
                            function () {
                                if (typeof _exportReportsWithFlow === 'function') {
                                    _exportReportsWithFlow(retryIds, {
                                        title: titleText || 'Export Reports',
                                        _isVerifyRetry: true
                                    });
                                }
                            }
                        );
                    }
                } else {
                    window._reportExportAutoRetryAllowed = true;
                    if (typeof showAppModal === 'function') {
                        showAppModal(
                            'Export failed. Check the USB pendrive and use Export Reports again when ready.\n\nNo data will be erased until you confirm a successful export.',
                            titleText || 'Export Reports'
                        );
                    }
                }
            });
            return;
        }
        window._reportExportAutoRetryAllowed = true;
        if (!exportId) {
            if (typeof showAppModal === 'function') {
                showAppModal('Could not confirm export (missing session). Please export again.', titleText);
            }
            return;
        }
        if (typeof showLoadingOverlay === 'function') {
            showLoadingOverlay(titleText, 'Confirming export...', { cancellable: false });
        }
        apiRequest(base + '/api/reports/export/confirm', {
            method: 'POST',
            body: { export_id: exportId, verified: true }
        }).then(function (confirmRes) {
            if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
            if (confirmRes && confirmRes.success && confirmRes.scheduled) {
                if (typeof showAppModal === 'function') {
                    showAppModal(
                        'Report export successful.',
                        titleText,
                        function () {
                            showReportExportRetentionModal(confirmRes.reports_scheduled).then(function () {
                                if (typeof loadReports === 'function') {
                                    loadReports(typeof currentReportFilter !== 'undefined' ? currentReportFilter : null);
                                }
                            });
                        }
                    );
                }
            } else {
                if (typeof showAppModal === 'function') {
                    showAppModal(
                        (confirmRes && confirmRes.error) || 'Could not schedule retention',
                        titleText
                    );
                }
            }
        }).catch(function (confirmErr) {
            if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
            var text = typeof _friendlyExportError === 'function' ? _friendlyExportError(confirmErr) : String(confirmErr);
            if (typeof showAppModal === 'function') showAppModal(text, titleText);
        });
    });
}


function _exportReportsWithFlow(reportIds, opts) {
    var ids = (reportIds || []).map(function (x) { return parseInt(x, 10); }).filter(function (x) { return !isNaN(x) && x > 0; });
    if (!ids.length) {
        if (typeof showAppModal === 'function') showAppModal('No reports selected to export.', 'Export');
        else kioskAlert('No reports selected to export.');
        return Promise.resolve(null);
    }
    var u = window.currentUser;
    if (typeof userCanExportToUsb === 'function' && !userCanExportToUsb(u)) {
        if (typeof showAppModal === 'function') showAppModal('You do not have permission to export reports to USB.', 'Export');
        else kioskAlert('You do not have permission to export reports to USB.');
        return Promise.resolve(null);
    }
    var role = typeof getCurrentRole === 'function' ? String(getCurrentRole() || '').toLowerCase() : '';
    var titleText = (opts && opts.title) ? opts.title : 'Export';
    var base = (typeof API_BASE !== 'undefined' && API_BASE) ? API_BASE : '';

    if (typeof beginKioskExportGuard === 'function') beginKioskExportGuard();

    function endGuard() {
        if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
    }

    function showErr(msg) {
        var text = typeof _friendlyExportError === 'function' ? _friendlyExportError(msg) : String(msg || 'Export failed.');
        if (typeof showAppModal === 'function') showAppModal(text, titleText);
        else if (typeof showModalCompat === 'function') showModalCompat(text, titleText);
        else kioskAlert(text);
    }

    var ensureToken = (typeof _ensureExportApprovalToken === 'function')
        ? _ensureExportApprovalToken()
        : Promise.resolve('');

    return ensureToken.then(function (token) {
        if (role !== 'factory' && !token) {
            endGuard();
            showErr('Export cancelled — approval is required.');
            return null;
        }
        var exportHeaders = token ? { 'X-Approval-Verify-Token': token } : {};
        if (typeof showLoadingOverlay === 'function') {
            showLoadingOverlay(titleText, 'Detecting external pendrive...', { cancellable: false });
        }
        return apiRequest(base + '/api/usb/list').then(function (data) {
            var devices = (data && data.devices) ? data.devices : [];
            if (!devices.length) {
                if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
                endGuard();
                showErr('No external pendrive detected. Please connect a USB pendrive and try again.');
                return null;
            }
            var pickPromise;
            if (devices.length === 1) {
                pickPromise = Promise.resolve(devices[0].path);
            } else if (typeof pickPendrive === 'function') {
                if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
                pickPromise = pickPendrive(devices);
            } else {
                if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
                endGuard();
                showErr('Multiple pendrives detected. Connect only one and try again.');
                return null;
            }
            return pickPromise.then(function (devicePath) {
                if (!devicePath) {
                    endGuard();
                    return null;
                }
                if (typeof showLoadingOverlay === 'function') {
                    showLoadingOverlay(titleText, 'Exporting reports...', { cancellable: false, progress: true });
                }
                if (typeof setLoadingProgress === 'function') {
                    setLoadingProgress(0, 'Starting export...', '');
                }
                // Stage batch for 24h retention tracking (optional; stream confirms on success).
                return apiRequest(base + '/api/reports/export/stage', {
                    method: 'POST',
                    body: { report_ids: ids }
                }).catch(function () {
                    return null;
                }).then(function (stageRes) {
                    var batchId = stageRes && (stageRes.batchId || stageRes.batch_id);
                    var payload = { report_ids: ids, device_path: devicePath };
                    if (batchId) payload.batch_id = batchId;
                    window._pendingExportRetryIds = ids;
                    return _streamExportReports(payload, titleText, exportHeaders);
                });
            });
        });
    }).catch(function (err) {
        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        endGuard();
        showErr(err);
        return null;
    }).then(function (result) {
        endGuard();
        return result;
    });
}

function _streamExportReports(payload, titleText, exportHeaders) {
    var base = (typeof API_BASE !== 'undefined' && API_BASE) ? API_BASE : '';
    var hdrs = { 'Content-Type': 'application/json' };
    if (exportHeaders && exportHeaders['X-Approval-Verify-Token']) {
        hdrs['X-Approval-Verify-Token'] = exportHeaders['X-Approval-Verify-Token'];
    }
    return fetch(base + '/api/reports/export/stream', {
        method: 'POST',
        headers: hdrs,
        credentials: 'same-origin',
        body: JSON.stringify(payload)
    }).then(function (resp) {
        if (!resp.ok && resp.status !== 200) {
            return resp.json().catch(function () { return {}; }).then(function (j) {
                throw new Error((j && j.error) || ('HTTP ' + resp.status));
            });
        }
        if (!resp.body || !resp.body.getReader) {
            return resp.text().then(function (txt) {
                return _consumeNdjsonText(txt, titleText);
            });
        }
        var reader = resp.body.getReader();
        var decoder = new TextDecoder('utf-8');
        var buffer = '';
        var lastEvent = null;
        function pump() {
            return reader.read().then(function (r) {
                if (r.done) {
                    if (buffer.trim()) {
                        try {
                            lastEvent = JSON.parse(buffer);
                            _handleExportEvent(lastEvent, titleText);
                        } catch (e) { /* trailing partial */ }
                    }
                    return lastEvent;
                }
                buffer += decoder.decode(r.value, { stream: true });
                var idx;
                while ((idx = buffer.indexOf('\n')) >= 0) {
                    var line = buffer.slice(0, idx).trim();
                    buffer = buffer.slice(idx + 1);
                    if (!line) continue;
                    try {
                        var evt = JSON.parse(line);
                        lastEvent = evt;
                        _handleExportEvent(evt, titleText);
                    } catch (e) { /* skip malformed line */ }
                }
                return pump();
            });
        }
        return pump();
    }).catch(function (err) {
        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        var text = typeof _friendlyExportError === 'function' ? _friendlyExportError(err) : String((err && err.message) || err || 'Export failed.');
        if (typeof showAppModal === 'function') showAppModal(text, titleText);
        else kioskAlert(text);
        return null;
    });
}

function _consumeNdjsonText(text, titleText) {
    var lines = String(text || '').split('\n');
    var last = null;
    for (var i = 0; i < lines.length; i++) {
        var s = lines[i].trim();
        if (!s) continue;
        try {
            var evt = JSON.parse(s);
            last = evt;
            _handleExportEvent(evt, titleText);
        } catch (e) {}
    }
    return last;
}

function _handleExportEvent(evt, titleText) {
    if (!evt || typeof evt !== 'object') return;
    var ev = evt.event;
    if (ev === 'start') {
        if (typeof setLoadingProgress === 'function') {
            setLoadingProgress(0, 'Starting export of ' + (evt.total || '?') + ' report(s)...', '');
        }
        return;
    }
    if (ev === 'stage') {
        if (typeof setLoadingProgress === 'function') {
            setLoadingProgress(
                typeof evt.percent === 'number' ? evt.percent : null,
                evt.message || ('Stage: ' + evt.stage),
                ''
            );
        }
        return;
    }
    if (ev === 'report') {
        var detail = 'Report ' + evt.current + ' of ' + evt.total + ' — ' + (evt.status || '');
        if (typeof setLoadingProgress === 'function') {
            setLoadingProgress(
                typeof evt.percent === 'number' ? evt.percent : null,
                evt.message || ('Exporting report ' + evt.current + ' of ' + evt.total + '...'),
                detail
            );
        }
        return;
    }
    if (ev === 'done') {
        if (typeof setLoadingProgress === 'function') setLoadingProgress(100, 'Export complete', '');
        setTimeout(function () {
            if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
            if (evt.ok && (evt.export_id || evt.batchId || evt.batch_id)) {
                window._pendingExportRetryIds = (window._pendingExportRetryIds || null);
                if (typeof _confirmReportExportAfterUsb === 'function') {
                    _confirmReportExportAfterUsb(evt, titleText, window._pendingExportRetryIds || null);
                } else {
                    var msg = _summariseExportResult(evt);
                    if (typeof showAppModal === 'function') showAppModal(msg, titleText);
                }
            } else if (evt.ok) {
                var msgOk = _summariseExportResult(evt);
                if (evt.export_directory) msgOk += '\n' + evt.export_directory;
                if (typeof showAppModal === 'function') showAppModal(msgOk, titleText);
                else kioskAlert(msgOk);
                if (typeof loadReports === 'function') {
                    loadReports(typeof currentReportFilter !== 'undefined' ? currentReportFilter : null);
                }
            } else {
                var failMsg = 'Export finished but no files were written.';
                if (typeof showAppModal === 'function') showAppModal(failMsg, titleText);
                else kioskAlert(failMsg);
            }
        }, 350);
        return;
    }
    if (ev === 'error') {
        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        var text = typeof _friendlyExportError === 'function'
            ? _friendlyExportError(evt.message || 'Export failed.')
            : String(evt.message || 'Export failed.');
        if (typeof showAppModal === 'function') showAppModal(text, titleText);
        else kioskAlert(text);
    }
}

async function exportFilteredReports() {
    if (currentReportFilter === 'audit') {
        if (typeof exportAuditTrails === 'function') {
            exportAuditTrails();
        }
        return;
    }
    // Reports export always includes every report type (test + validation + calibration).
    // Do not inherit the Reports page type filter — that previously dropped validation/calibration.
    var filter = 'all';
    if (typeof showLoadingOverlay === 'function') {
        showLoadingOverlay('Export Reports', 'Loading report list...', { cancellable: false });
    }
    try {
        var reports = await getReports(filter);
        var ids = reports.map(function (r) { return r.id; }).filter(function (id) { return id != null; });
        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        if (!ids.length) {
            if (typeof showAppModal === 'function') showAppModal('No reports to export.', 'Export Reports');
            else kioskAlert('No reports to export.');
            return;
        }
        var confirmFn = (typeof showConfirmModal === 'function')
            ? showConfirmModal
            : (typeof showConfirmModalCompat === 'function' ? showConfirmModalCompat : null);
        var proceed = true;
        if (confirmFn) {
            proceed = await confirmFn(
                'Export ' + ids.length + ' report' + (ids.length === 1 ? '' : 's') +
                ' to USB (all report types)?',
                'Export Reports'
            );
        }
        if (!proceed) return;
        await _exportReportsWithFlow(ids, { title: 'Export Reports' });
    } catch (e) {
        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        var msg = (e && e.message) ? e.message : 'Could not load reports.';
        if (typeof showAppModal === 'function') showAppModal(msg, 'Export Reports');
        else kioskAlert(msg);
    }
}

function viewRecipe() {
    goToPage('view-recipes');
}

async function loadViewRecipes() {
    const recipes = await getRecipes();
    const tbody = document.getElementById('view-recipes-table-body');
    if (!tbody) return;

    tbody.innerHTML = '';

    if (recipes.length === 0) {
        tbody.innerHTML = '<tr><td colspan="2" style="text-align:center;padding:24px;color:#9ca3af;">No recipes found.</td></tr>';
        return;
    }

    recipes.forEach((r) => {
        const row = document.createElement('tr');
        row.innerHTML =
            '<td>' + (r.productName || r.name || 'Unknown') + '</td>' +
            '<td class="view-col"><button class="reports-open-btn view-recipe-btn" onclick="openRecipePrintPreview(' + r.id + ')" title="View">' +
            '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path><circle cx="12" cy="12" r="3"></circle></svg>' +
            '</button></td>';
        tbody.appendChild(row);
    });
}

var currentRecipeForPrint = null; // Recipe on recipe-print-preview page (tablet details only)

function getRecipeParamDisplay(recipe, key) {
    var params = normalizeRecipeParameters(recipe.parameters || {});
    var val = params[key] ?? params[key.toLowerCase()];
    if (val != null && val !== '') return String(val);
    var tol = recipe.parameterTolerances || {};
    var tolKey = Object.keys(tol).find(function (k) { return (k || '').toLowerCase() === (key || '').toLowerCase(); });
    if (tolKey != null && tol[tolKey] && tol[tolKey].nominal !== undefined && tol[tolKey].nominal !== '') return String(tol[tolKey].nominal);
    return '--';
}

async function populateRecipePrintPreview(recipe) {
    if (!recipe) return;
    currentRecipeForPrint = recipe;
    const setEl = (id, text) => {
        const el = document.getElementById(id);
        if (el) el.textContent = text != null ? String(text) : '';
    };
    const shape = (recipe.shape || 'round').toLowerCase();

    // Company and device details (same as test report) from factory settings
    try {
        const fsRes = await apiRequest('/api/data/factory-settings');
        const fs = (fsRes && fsRes.settings) ? fsRes.settings : (fsRes || {});
        setEl('recipe-print-company-name', fs.companyName || 'N/A');
        setEl('recipe-print-model-no', fs.modelNo || 'N/A');
        setEl('recipe-print-serial-no', fs.serialNo || 'N/A');
        setEl('recipe-print-location', fs.companyLocation || fs.location || 'N/A');
        setEl('recipe-print-instrument-no', fs.instrumentId || 'N/A');
        setEl('recipe-print-previous-val', fs.lastValidationDate || 'N/A');
        setEl('recipe-print-next-validation', fs.nextValidationDate || 'N/A');
    } catch (e) {
        setEl('recipe-print-company-name', 'N/A');
        setEl('recipe-print-model-no', 'N/A');
        setEl('recipe-print-serial-no', 'N/A');
        setEl('recipe-print-location', 'N/A');
        setEl('recipe-print-instrument-no', 'N/A');
        setEl('recipe-print-previous-val', 'N/A');
        setEl('recipe-print-next-validation', 'N/A');
    }

    setEl('recipe-print-product', recipe.productName || recipe.name || '--');
    setEl('recipe-print-batch', recipe.batchNumber || recipe.batch || '--');
    setEl('recipe-print-shape', formatShapeDisplay(shape, recipe.customShapeName));
    setEl('recipe-print-thickness', nonNegativeDisplay(getRecipeParamDisplay(recipe, 'Thickness')));
    var diaRow = document.getElementById('recipe-print-diameter-row');
    var lenRow = document.getElementById('recipe-print-length-row');
    if (shape === 'oblong') {
        if (diaRow) diaRow.style.display = 'none';
        if (lenRow) lenRow.style.display = '';
        setEl('recipe-print-length', nonNegativeDisplay(getRecipeParamDisplay(recipe, 'Length')));
        setEl('recipe-print-diameter', '--');
    } else if (shape === 'other') {
        if (diaRow) diaRow.style.display = '';
        if (lenRow) lenRow.style.display = '';
        setEl('recipe-print-diameter', nonNegativeDisplay(getRecipeParamDisplay(recipe, 'Diameter')));
        setEl('recipe-print-length', nonNegativeDisplay(getRecipeParamDisplay(recipe, 'Length')));
    } else {
        if (diaRow) diaRow.style.display = '';
        if (lenRow) lenRow.style.display = 'none';
        setEl('recipe-print-diameter', nonNegativeDisplay(getRecipeParamDisplay(recipe, 'Diameter')));
        setEl('recipe-print-length', '--');
    }
    setEl('recipe-print-width', nonNegativeDisplay(getRecipeParamDisplay(recipe, 'Width')));
    setEl('recipe-print-hardness', nonNegativeDisplay(getRecipeParamDisplay(recipe, 'Hardness')));
    setEl('recipe-print-weight', nonNegativeDisplay(getRecipeParamDisplay(recipe, 'Weight')));
    setEl('recipe-print-unit', recipe.unit || 'Newton (N)');
    setEl('recipe-print-samples', String(recipe.sampleSize || 10));

    var params = recipe.parameters || {};
    var tolerances = recipe.parameterTolerances || {};
    var distanceUnit = recipe.distanceUnit || 'mm';
    var unit = recipe.unit || 'Newton (N)';
    var weightUnitPrint = recipe.weightUnit || 'gm';
    var order = ['Thickness', 'Width', 'Weight', 'Diameter', 'Length', 'Hardness'];
    var rows = order.filter(function (p) {
        return (params[p] != null && params[p] !== '') || (tolerances[p] != null && Object.keys(tolerances[p]).length > 0);
    }).map(function (col) {
        var t = tolerances[col] || {};
        var unitStr = col === 'Hardness' ? unit : (col === 'Weight' ? weightUnitPrint : distanceUnit);
        var nlt = (t.notLessThan != null && t.notLessThan !== '') ? t.notLessThan : '--';
        var nmt = (t.notMoreThan != null && t.notMoreThan !== '') ? t.notMoreThan : '--';
        return '<tr><th>' + col.toUpperCase() + '</th><td>' + nonNegativeDisplay(nlt) + '</td><td>' + nonNegativeDisplay(t.nominal !== undefined ? t.nominal : '--') + '</td><td>' + nonNegativeDisplay(nmt) + '</td><td>' + unitStr + '</td></tr>';
    });
    var bodyEl = document.getElementById('recipe-print-tolerance-body');
    if (bodyEl) bodyEl.innerHTML = rows.length ? rows.join('') : '<tr><td colspan="5" style="text-align:center;">No tolerance data</td></tr>';
}

async function openRecipePrintPreview(recipeId) {
    const recipes = await getRecipes();
    const recipe = recipes.find(r => r.id === recipeId);
    if (!recipe) {
        kioskAlert('Recipe not found.');
        return;
    }
    await populateRecipePrintPreview(recipe);
    goToPage('recipe-print-preview');
}


/** Build recipe object for Preview/Print Recipe from a report preview (Leak Test parity). */
function recipeFromReportPreview(preview) {
    if (!preview || typeof preview !== 'object') return null;
    var reportTypeNorm = String(preview.type || 'test').trim().toLowerCase();
    if (reportTypeNorm && reportTypeNorm !== 'test') return null;
    var td = (preview.testData && typeof preview.testData === 'object') ? preview.testData : {};
    var nested = (td.recipe && typeof td.recipe === 'object') ? td.recipe : {};
    var top = (preview.recipe && typeof preview.recipe === 'object') ? preview.recipe : {};
    var fallback = (typeof lastTestRunRecipe !== 'undefined' && lastTestRunRecipe) ? lastTestRunRecipe : {};
    var recipe = Object.assign({}, fallback, top, nested, td, {
        id: top.id != null ? top.id : (nested.id != null ? nested.id : (td.id != null ? td.id : fallback.id)),
        name: top.name || nested.name || td.name || fallback.name,
        productName: top.productName || nested.productName || td.productName || fallback.productName,
        batchNumber: top.batchNumber || nested.batchNumber || td.batchNumber || td.batch || fallback.batchNumber || fallback.batch,
        analysisReportNo: top.analysisReportNo || nested.analysisReportNo || td.analysisReportNo || fallback.analysisReportNo || '',
        unit: top.unit || nested.unit || td.unit || fallback.unit,
        shape: top.shape || nested.shape || td.shape || fallback.shape,
        customShapeName: top.customShapeName || nested.customShapeName || td.customShapeName || fallback.customShapeName,
        parameters: td.parameters || nested.parameters || top.parameters || fallback.parameters,
        parameterSamples: td.parameterSamples || nested.parameterSamples || top.parameterSamples || fallback.parameterSamples,
        parameterTolerances: td.parameterTolerances || nested.parameterTolerances || top.parameterTolerances || fallback.parameterTolerances,
        sampleSize: td.sampleSize != null ? td.sampleSize : (nested.sampleSize != null ? nested.sampleSize : (top.sampleSize != null ? top.sampleSize : fallback.sampleSize)),
        mode: td.mode || nested.mode || top.mode || fallback.mode,
        distanceUnit: td.distanceUnit || nested.distanceUnit || top.distanceUnit || fallback.distanceUnit,
        weightUnit: td.weightUnit || nested.weightUnit || top.weightUnit || fallback.weightUnit
    });
    if (preview.factorySettings) recipe.factorySettings = preview.factorySettings;
    else if (td.factorySettings) recipe.factorySettings = td.factorySettings;
    var hasIdentity = !!(recipe.productName || recipe.name || recipe.id);
    var params = recipe.parameters || {};
    var hasParams = !!(params && typeof params === 'object' && Object.keys(params).length);
    if (!hasIdentity && !hasParams && recipe.sampleSize == null) return null;
    return recipe;
}

async function handlePreviewRecipe() {
    if (typeof isReportPreviewNavigationLocked === 'function' &&
        isReportPreviewNavigationLocked(window._lastReportPreview)) {
        if (typeof showAppModal === 'function') {
            showAppModal(
                'This report is awaiting approval. Complete Pass/Fail and sign, or tap Approve later before opening the recipe.',
                'Report'
            );
        } else {
            kioskAlert('This report is awaiting approval. Complete Pass/Fail and sign, or tap Approve later before opening the recipe.');
        }
        return;
    }
    if (!currentReportRecipe && typeof recipeFromReportPreview === 'function') {
        currentReportRecipe = recipeFromReportPreview(window._lastReportPreview || currentReportData);
    }
    if (!currentReportRecipe) {
        kioskAlert('No recipe data available for this report.');
        return;
    }
    await populateRecipePrintPreview(currentReportRecipe);
    goToPage('recipe-print-preview');
}

async function handlePrintRecipe() {
    if (!currentReportRecipe && typeof recipeFromReportPreview === 'function') {
        currentReportRecipe = recipeFromReportPreview(window._lastReportPreview || currentReportData);
    }
    if (!currentReportRecipe) {
        kioskAlert('No recipe data available for this report.');
        return;
    }
    await populateRecipePrintPreview(currentReportRecipe);
    goToPage('recipe-print-preview');
    setTimeout(() => window.print(), 100);
}

async function handlePrintRecipeA4() {
    if (!currentRecipeForPrint) {
        kioskAlert('No recipe to print. Open a recipe from View Recipe first.');
        return;
    }
    try {
        var result = await apiRequest('/api/print/a4', {
            method: 'POST',
            body: { type: 'recipe', recipe_data: currentRecipeForPrint }
        });
        if (result && result.success !== false && !result.error) {
            kioskAlert('Sent to A4 printer.');
        } else {
            kioskAlert((result && result.error) || 'A4 print failed. Check printer connection.');
        }
    } catch (e) {
        console.error('Recipe A4 print error:', e);
        kioskAlert('Print failed: ' + (e.message || 'Check printer connection.'));
    }
}

async function handlePrintRecipeThermal() {
    if (!currentRecipeForPrint) {
        kioskAlert('No recipe to print. Open a recipe from View Recipe first.');
        return;
    }
    try {
        var result = await apiRequest('/api/print/thermal', {
            method: 'POST',
            body: { type: 'recipe', recipe_data: currentRecipeForPrint }
        });
        if (result && result.success !== false && !result.error) {
            kioskAlert('Sent to thermal printer.');
        } else {
            kioskAlert((result && result.error) || 'Thermal print failed. Check printer connection.');
        }
    } catch (e) {
        console.error('Recipe thermal print error:', e);
        kioskAlert('Print failed: ' + (e.message || 'Check printer connection.'));
    }
}

async function handleExportRecipe() {
    if (!currentRecipeForPrint) {
        kioskAlert('No recipe to export. Open a recipe from View Recipe first.');
        return;
    }
    var u = window.currentUser;
    if (typeof userCanExportToUsb === 'function' && !userCanExportToUsb(u)) {
        kioskAlert('You do not have permission to export to USB.');
        return;
    }
    var role = typeof getCurrentRole === 'function' ? String(getCurrentRole() || '').toLowerCase() : '';
    var titleText = 'Export Recipe';
    beginKioskExportGuard();
    try {
        var token = '';
        if (typeof _ensureExportApprovalToken === 'function') {
            token = await _ensureExportApprovalToken();
            if (role !== 'factory' && !token) {
                kioskAlert('Export cancelled — approval is required.');
                return;
            }
        }
        var exportHeaders = token ? { 'X-Approval-Verify-Token': token } : {};
        if (typeof showLoadingOverlay === 'function') {
            showLoadingOverlay(titleText, 'Detecting external pendrive...', { cancellable: false });
        }
        var usbData = await apiRequest('/api/usb/list');
        var devices = (usbData && usbData.devices) ? usbData.devices : [];
        if (!devices.length) {
            if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
            kioskAlert('No external pendrive detected. Please connect a USB pendrive and try again.');
            return;
        }
        var devicePath;
        if (devices.length === 1) {
            devicePath = devices[0].path;
        } else if (typeof pickPendrive === 'function') {
            devicePath = await pickPendrive(devices);
        } else {
            if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
            kioskAlert('Multiple pendrives detected. Connect only one and try again.');
            return;
        }
        if (!devicePath) {
            if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
            kioskAlert('Export cancelled.');
            return;
        }
        if (typeof setLoadingProgress === 'function') {
            setLoadingProgress(40, 'Exporting recipe to USB...', '');
        }
        var result = await apiRequest('/api/recipes/export', {
            method: 'POST',
            headers: exportHeaders,
            body: {
                recipe_data: currentRecipeForPrint,
                device_path: devicePath
            }
        });
        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        kioskAlert(typeof exportSuccessUserMessage === 'function'
            ? exportSuccessUserMessage(result, 'Recipe')
            : ('Recipe exported to USB' + (result && result.export_directory ? (':\n' + result.export_directory) : '')));
    } catch (e) {
        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        kioskAlert('Recipe export failed: ' + (e && e.message ? e.message : 'Unknown error'));
    } finally {
        endKioskExportGuard();
    }
}

// Ordered report columns from recipe.parameters (only selected params). Returns display labels (Diameter for round, Length for oblong).
// Also considers measurements keys so all measured params appear even if parameters was partially lost.
function getReportParamColumns(recipe, measurements) {
    var params = recipe.parameters || {};
    var shape = (recipe.shape || 'round').toLowerCase();
    var order = shape === 'other'
        ? ['Thickness', 'Diameter', 'Length', 'Width', 'Weight', 'Hardness']
        : ['Thickness', 'Width', 'Weight', 'Length', 'Hardness'];
    function hasParam(key) {
        return Object.keys(params).some(function (k) { return (k || '').toLowerCase() === (key || '').toLowerCase(); });
    }
    function hasMeasurements(key) {
        if (!measurements || typeof measurements !== 'object') return false;
        var mKey = Object.keys(measurements).find(function (k) { return (k || '').toLowerCase() === (key || '').toLowerCase(); });
        if (!mKey) return false;
        var arr = measurements[mKey];
        return Array.isArray(arr) && arr.length > 0;
    }
    return order.filter(function (label) {
        var key = label;
        if (label === 'Length' && shape === 'round') key = 'Diameter';
        return hasParam(key) || hasMeasurements(key);
    }).map(function (label) {
        if (label === 'Length' && shape === 'round') return 'Diameter';
        return label;
    });
}

// Format seconds as HH:MM:SS (always hours, minutes, seconds)
function formatDurationSeconds(sec) {
    if (sec == null || isNaN(sec) || sec < 0) return '--';
    var h = Math.floor(sec / 3600);
    var m = Math.floor((sec % 3600) / 60);
    var s = Math.floor(sec % 60);
    return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0');
}

// ===== REPORT PREVIEW =====
async function populateReportPreviewDom(stored) {
    currentReportData = stored || null;

    // Prefer A4 print text on screen (same layout as Print A4), scaled to fill width.
    if (typeof renderReportA4TextPreview === 'function' && renderReportA4TextPreview(stored)) {
        window._lastReportPreview = stored || null;
        var ridForPrint = currentReportId != null ? currentReportId : (stored && stored.id);
        if (ridForPrint != null && typeof buildReportPrintPayload === 'function') {
            currentReportData = buildReportPrintPayload(stored, ridForPrint);
        }
        // Leak Test parity: always bind recipe for Preview/Print Recipe even on A4 text path.
        var reportTypeNormA4 = String((stored && stored.type) || 'test').trim().toLowerCase();
        if (typeof recipeFromReportPreview === 'function') {
            currentReportRecipe = (reportTypeNormA4 === 'test') ? recipeFromReportPreview(stored) : null;
        }
        var previewRecipeBtnA4 = document.getElementById('btn-preview-recipe');
        if (previewRecipeBtnA4) {
            previewRecipeBtnA4.style.display = (reportTypeNormA4 === 'validation' || reportTypeNormA4 === 'calibration') ? 'none' : '';
        }
        if (typeof applyReportPreviewLockUi === 'function') {
            applyReportPreviewLockUi(stored);
        }
        if (typeof updateReportPreviewPrintExportButtons === 'function') {
            updateReportPreviewPrintExportButtons(stored);
        }
        // Refit after approval panel / action bar layout settles.
        requestAnimationFrame(function () {
            if (typeof fitA4TextPreviewToWidth === 'function') fitA4TextPreviewToWidth();
        });
        return;
    }

    if (typeof showReportHtmlPreview === 'function') {
        showReportHtmlPreview();
    }

    var reportType = (stored && stored.type) ? stored.type : 'test';
    var isValidationOrCalibration = (reportType === 'validation' || reportType === 'calibration');

    // Show/hide sections based on report type
    var valCalSection = document.getElementById('report-validation-calibration-section');
    var testSections = document.getElementById('report-test-sections');
    if (valCalSection) valCalSection.style.display = isValidationOrCalibration ? 'block' : 'none';
    if (testSections) testSections.style.display = isValidationOrCalibration ? 'none' : 'block';

    // Hide Preview Recipe button for validation/calibration; show only for test reports
    var previewRecipeBtn = document.getElementById('btn-preview-recipe');
    if (previewRecipeBtn) previewRecipeBtn.style.display = isValidationOrCalibration ? 'none' : '';

    if (isValidationOrCalibration) {
        var titleEl = document.getElementById('report-validation-calibration-title');
        var bodyEl = document.getElementById('report-validation-calibration-body');
        if (titleEl) titleEl.textContent = reportType === 'validation' ? 'VALIDATION DETAILS' : 'CALIBRATION DETAILS';
        if (bodyEl) {
            var rows = [];
            var td = stored.testData || {};
            var tsSource = (stored && (stored.completedAt || stored.createdAt)) || null;
            var dateStr = '--';
            var timeStr = '--';
            if (tsSource) {
                var now = new Date(tsSource);
                if (!isNaN(now.getTime())) {
                    dateStr = String(now.getDate()).padStart(2, '0') + '/' + String(now.getMonth() + 1).padStart(2, '0') + '/' + now.getFullYear();
                    timeStr = now.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
                }
            }
            rows.push('<tr><th>Date</th><td>' + dateStr + '</td><th>Time</th><td>' + timeStr + '</td></tr>');
            if (reportType === 'validation') {
                var subtype = stored.validationSubtype || 'load';
                var valStatus = stored.approvalPassFail || stored.status || 'Pending';
                if (subtype === 'load') {
                    var measuredWt = stored.measuredWeight != null ? stored.measuredWeight
                        : (td.measuredWeight != null ? td.measuredWeight : null);
                    if (measuredWt == null) {
                        var rd = stored.readings || td.readings || [];
                        if (rd.length) measuredWt = rd[rd.length - 1];
                    }
                    var measuredDisp = (typeof measuredWt === 'number' && !isNaN(measuredWt))
                        ? measuredWt.toFixed(2)
                        : (measuredWt != null ? measuredWt : '--');
                    var expectedWt = stored.expectedWeight != null ? stored.expectedWeight
                        : (td.expectedWeight != null ? td.expectedWeight : '--');
                    rows.push('<tr><th>Expected Weight (g)</th><td>' + expectedWt + '</td><th>Actual Weight (g)</th><td>' + measuredDisp + '</td></tr>');
                } else {
                    rows.push('<tr><th>Gauge Value (mm)</th><td>' + (stored.expectedGaugeBlock != null ? (typeof stored.expectedGaugeBlock === 'number' ? stored.expectedGaugeBlock.toFixed(2) : stored.expectedGaugeBlock) : '--') + '</td><th>Measured Value (mm)</th><td>' + (stored.distance != null ? (typeof stored.distance === 'number' ? stored.distance.toFixed(2) : stored.distance) : '--') + '</td></tr>');
                    rows.push('<tr><th>Difference (mm)</th><td>' + (stored.difference != null ? (typeof stored.difference === 'number' ? stored.difference.toFixed(2) : stored.difference) : '--') + '</td><th>Status</th><td>' + valStatus + '</td></tr>');
                }
            } else {
                rows.push('<tr><th>Status</th><td colspan="3">' + (stored.status || td.status || 'Calibrated') + '</td></tr>');
            }
            bodyEl.innerHTML = rows.join('');
        }
    }

    const recipeIdentity = (stored && stored.recipe) ? stored.recipe : {};
    const tdForRecipe = (stored && stored.testData) ? stored.testData : {};
    const recipeFallback = lastTestRunRecipe || {
        productName: 'Product ABC',
        batchNumber: 'BN123445',
        shape: 'round',
        parameters: { Thickness: '2.5', Diameter: '10', Hardness: '8.5' },
        parameterTolerances: {},
        unit: 'Newton (N)',
        sampleSize: 10
    };
    // Merge: testData holds full run payload; stripped recipe only supplies identity fields.
    const recipe = Object.assign({}, recipeFallback, tdForRecipe, {
        id: recipeIdentity.id != null ? recipeIdentity.id : (tdForRecipe.id != null ? tdForRecipe.id : recipeFallback.id),
        name: recipeIdentity.name || tdForRecipe.name || recipeFallback.name,
        productName: recipeIdentity.productName || tdForRecipe.productName || recipeFallback.productName,
        batchNumber: recipeIdentity.batchNumber || tdForRecipe.batchNumber || tdForRecipe.batch || recipeFallback.batchNumber,
        analysisReportNo: recipeIdentity.analysisReportNo || tdForRecipe.analysisReportNo || recipeFallback.analysisReportNo || '',
        unit: recipeIdentity.unit || tdForRecipe.unit || recipeFallback.unit
    });
    if (tdForRecipe.sampleSize != null) recipe.sampleSize = tdForRecipe.sampleSize;
    if (tdForRecipe.parameters) recipe.parameters = tdForRecipe.parameters;
    if (tdForRecipe.parameterSamples) recipe.parameterSamples = tdForRecipe.parameterSamples;
    if (tdForRecipe.parameterTolerances) recipe.parameterTolerances = tdForRecipe.parameterTolerances;
    if (tdForRecipe.shape) recipe.shape = tdForRecipe.shape;
    if (tdForRecipe.customShapeName) recipe.customShapeName = tdForRecipe.customShapeName;
    if (tdForRecipe.mode) recipe.mode = tdForRecipe.mode;
    if (tdForRecipe.distanceUnit) recipe.distanceUnit = tdForRecipe.distanceUnit;
    if (tdForRecipe.weightUnit) recipe.weightUnit = tdForRecipe.weightUnit;
    currentReportRecipe = recipe;

    const shape = (recipe.shape || 'round').toLowerCase();
    const params = recipe.parameters || {};
    const tolerances = recipe.parameterTolerances || {};
    const unit = recipe.unit || 'Newton (N)';
    var sampleSizeRaw = parseInt(recipe.sampleSize, 10);
    if (isNaN(sampleSizeRaw) || sampleSizeRaw < 1) sampleSizeRaw = 10;
    // Prefer longest measurement array so preview rows match recorded data
    var measForSize = (stored && stored.testData && stored.testData.measurements) ? stored.testData.measurements : null;
    if (measForSize && typeof measForSize === 'object') {
        var maxLen = 0;
        Object.keys(measForSize).forEach(function (k) {
            if (Array.isArray(measForSize[k]) && measForSize[k].length > maxLen) maxLen = measForSize[k].length;
        });
        if (maxLen > sampleSizeRaw) sampleSizeRaw = maxLen;
    }
    const sampleSize = Math.min(sampleSizeRaw, 100);

    // Factory / identification from stored report (saved with report by backend)
    const fs = (stored && (stored.factorySettings || (stored.testData && stored.testData.factorySettings))) || {};
    setEl('report-company-name', fs.companyName || 'N/A');
    setEl('report-model-no', fs.modelNo || 'N/A');
    setEl('report-serial-no', fs.serialNo || 'N/A');
    setEl('report-location', fs.companyLocation || fs.location || 'N/A');
    setEl('report-instrument-no', fs.instrumentId || 'N/A');
    setEl('report-previous-val', fs.lastValidationDate || 'N/A');
    setEl('report-next-validation', fs.nextValidationDate || 'N/A');

    // Report/Test Start: testStartTime or createdAt; Generated: testEndTime or completedAt
    var td = (stored && stored.testData) ? stored.testData : {};
    var tsStartRaw = td.testStartTime || stored.createdAt || null;
    var tsEndRaw = td.testEndTime || stored.completedAt || stored.createdAt || null;
    var fmtDt = function (raw) {
        if (!raw) return '--';
        var d = new Date(raw);
        if (isNaN(d.getTime())) return '--';
        var dd = String(d.getDate()).padStart(2, '0'), mm = String(d.getMonth() + 1).padStart(2, '0'), yy = d.getFullYear();
        var h = String(d.getHours()).padStart(2, '0'), m = String(d.getMinutes()).padStart(2, '0'), s = String(d.getSeconds()).padStart(2, '0');
        return dd + '/' + mm + '/' + yy + ' ' + h + ':' + m + ':' + s;
    };
    var startStr = fmtDt(tsStartRaw);
    var endStr = fmtDt(tsEndRaw);

    // Test Information
    setEl('report-product-name', recipe.productName || '--');
    setEl('report-batch-number', recipe.batchNumber || recipe.batch || '--');
    var reportArNo = (typeof resolveAnalysisReportNo === 'function')
        ? resolveAnalysisReportNo(recipe, td)
        : String((recipe && recipe.analysisReportNo) || (td && td.analysisReportNo) || '').trim();
    setEl('report-analysis-no', reportArNo || '--');
    var modeVal = (stored && stored.testData && stored.testData.mode) || (recipe && recipe.mode) || 'auto';
    setEl('report-mode', modeVal === 'manual' ? 'Manual' : 'Auto');
    setEl('report-shape', shape.charAt(0).toUpperCase() + shape.slice(1));
    setEl('report-hardness-unit', recipe.unit || 'Newton (N)');
    setEl('report-distance-unit', recipe.distanceUnit || 'mm');
    setEl('report-weight-unit', recipe.weightUnit || 'gm');
    setEl('report-test-start', startStr);
    setEl('report-generated', endStr);
    // Test duration from stored report
    var durationSec = (stored && stored.testData && (stored.testData.durationSeconds != null)) ? stored.testData.durationSeconds : null;
    if (durationSec == null && stored && stored.testData && stored.testData.testStartTime && stored.testData.testEndTime) {
        var startMs = new Date(stored.testData.testStartTime).getTime();
        var endMs = new Date(stored.testData.testEndTime).getTime();
        if (!isNaN(startMs) && !isNaN(endMs)) durationSec = Math.floor((endMs - startMs) / 1000);
    }
    setEl('report-test-duration', formatDurationSeconds(durationSec));
    var statusText = (stored && stored.testData && stored.testData.status === 'aborted') ? 'Aborted' : 'Completed';
    setEl('report-test-status', statusText);

    // Dynamic columns: only parameters selected in recipe; include params with measurements if parameters was partial
    var meas = (stored && stored.testData && stored.testData.measurements) ? stored.testData.measurements : null;
    var reportParamCols = getReportParamColumns(recipe, meas);
    if (reportParamCols.length === 0) reportParamCols = ['Thickness', 'Width', 'Weight', 'Length', 'Hardness'].map(function (l) { return (l === 'Length' && shape === 'round') ? 'Diameter' : l; });

    // Settings table: only selected params
    var settingsRows = reportParamCols.map(function (col) {
        var paramKey = col;
        var nominalVal = getParamNominalForTolerance(paramKey, params, tolerances);
        var nominal = isNaN(nominalVal) ? '--' : nominalVal;
        return { label: col.toUpperCase(), param: paramKey, nominal: nominal, tol: getToleranceForParam(tolerances, paramKey) || {} };
    });
    const settingsBody = document.getElementById('report-settings-body');
    if (settingsBody) {
        settingsBody.innerHTML = settingsRows.map(r => {
            const t = r.tol || {};
            var nlt = (t.notLessThan != null && t.notLessThan !== '') ? t.notLessThan : '--';
            var nmt = (t.notMoreThan != null && t.notMoreThan !== '') ? t.notMoreThan : '--';
            var unitCell = r.param === 'Hardness' ? unit : (r.param === 'Weight' ? (recipe.weightUnit || 'gm') : (recipe.distanceUnit || 'mm'));
            return `<tr>
                <th>${r.label}</th>
                <td>${nonNegativeDisplay(nlt)}</td>
                <td>${nonNegativeDisplay(r.nominal)}</td>
                <td>${nonNegativeDisplay(nmt)}</td>
                <td>${unitCell}</td>
            </tr>`;
        }).join('');
    }

    // NLT/NMT check for one value. Returns 'PASS' | 'FAIL'
    function checkT1T2One(value, nominal, tol) {
        var display = typeof getT1T2DisplayStatus === 'function' ? getT1T2DisplayStatus(value, nominal, tol || {}) : 'Fail';
        if (display === 'Pass') return 'PASS';
        return 'FAIL';
    }
    function getRowResult(sampleIdx, reportParamCols, params, tolerances, meas, shape) {
        var hasFail = false;
        shape = (shape || 'round').toLowerCase();
        reportParamCols.forEach(function (col) {
            var m = meas && meas[col] ? meas[col] : null;
            if (col === 'Length' && shape === 'oblong' && (!m || m[sampleIdx] == null) && meas && meas.Diameter) m = meas.Diameter;
            var val = m && m[sampleIdx] != null ? m[sampleIdx] : null;
            if (val === 'OL' || (typeof val === 'string' && String(val).toUpperCase() === 'OL')) { hasFail = true; return; }
            var numVal = typeof val === 'number' ? val : parseFloat(val);
            if (isNaN(numVal)) return;
            var nominal = getParamNominalForTolerance(col, params, tolerances);
            var tol = getToleranceForParam(tolerances, col) || {};
            if (isNaN(nominal)) return;
            var status = checkT1T2One(numVal, nominal, tol);
            if (status === 'FAIL') hasFail = true;
        });
        if (hasFail) return 'Fail';
        return 'Pass';
    }

    // Test Data table: dynamic header and rows
    const testDataBody = document.getElementById('report-test-data-body');
    const testDataHeader = document.getElementById('report-test-data-header');
    if (testDataBody && testDataHeader) {
        testDataHeader.innerHTML = '<th>S.NO</th>' + reportParamCols.map(function (c) { return '<th>' + c.toUpperCase() + '</th>'; }).join('') + '<th>RESULT</th>';
        let rowsHTML = '';
        var testAborted = (stored && stored.testData && stored.testData.status === 'aborted');
        for (var i = 1; i <= sampleSize; i++) {
            var cells = '<td>' + String(i).padStart(2, '0') + '</td>';
            // Check if this sample is incomplete
            // If test was aborted, sample is incomplete if not ALL parameters have measurements
            // Otherwise, sample is incomplete if NO parameters have measurements
            var sampleIncomplete = true;
            if (meas) {
                if (testAborted) {
                    // For aborted tests: check if ALL parameters have measurements
                    var allParamsHaveMeasurements = true;
                    for (var j = 0; j < reportParamCols.length; j++) {
                        var col = reportParamCols[j];
                        var hasMeasurement = false;
                        if (col === 'Weight') {
                            hasMeasurement = meas.Weight && Array.isArray(meas.Weight) && meas.Weight.length > i - 1 && meas.Weight[i - 1] != null;
                        } else {
                            hasMeasurement = meas[col] && Array.isArray(meas[col]) && meas[col].length > i - 1 && meas[col][i - 1] != null;
                        }
                        if (!hasMeasurement) {
                            allParamsHaveMeasurements = false;
                            break;
                        }
                    }
                    sampleIncomplete = !allParamsHaveMeasurements;
                } else {
                    // For completed tests: check if ANY parameter has measurements
                    for (var j = 0; j < reportParamCols.length; j++) {
                        var col = reportParamCols[j];
                        if (col === 'Weight') {
                            if (meas.Weight && Array.isArray(meas.Weight) && meas.Weight.length > i - 1 && meas.Weight[i - 1] != null) {
                                sampleIncomplete = false;
                                break;
                            }
                        } else if (meas[col] && Array.isArray(meas[col]) && meas[col].length > i - 1 && meas[col][i - 1] != null) {
                            sampleIncomplete = false;
                            break;
                        }
                    }
                }
            }
            
            reportParamCols.forEach(function (col) {
                var val = '--';
                if (sampleIncomplete) {
                    // Incomplete sample: always show '--'
                    val = '--';
                } else if (col === 'Weight') {
                    if (meas && meas.Weight && Array.isArray(meas.Weight) && meas.Weight.length > i - 1 && meas.Weight[i - 1] != null) {
                        var v = meas.Weight[i - 1];
                        val = nonNegativeDisplay(v, 2);
                    } else if (!meas && params.Weight != null) {
                        val = nonNegativeDisplay(params.Weight);
                    }
                } else if (meas && meas[col] && Array.isArray(meas[col]) && meas[col].length > i - 1 && meas[col][i - 1] != null) {
                    var v = meas[col][i - 1];
                    if (v === 'OL' || (typeof v === 'string' && v.toUpperCase() === 'OL')) val = 'OL';
                    else val = nonNegativeDisplay(v, 2);
                } else if (!meas && params[col] != null) {
                    val = nonNegativeDisplay(params[col]);
                }
                cells += '<td>' + val + '</td>';
            });
            var isQuickTest = (stored && stored.testData && stored.testData.isQuickTest) || (stored && stored.isQuickTest);
            // For incomplete samples or quick tests, show 'N/A' for result
            var rowResult = (sampleIncomplete || isQuickTest) ? 'N/A' : (meas ? getRowResult(i - 1, reportParamCols, params, tolerances, meas, shape) : '--');
            cells += '<td>' + rowResult + '</td>';
            rowsHTML += '<tr>' + cells + '</tr>';
        }
        testDataBody.innerHTML = rowsHTML;
    }

    // Statistics table: dynamic columns (same as report params)
    const statsBody = document.getElementById('report-statistics-body');
    const statsHeader = document.getElementById('report-statistics-header');
    const paramSamples = recipe.parameterSamples || {};
    const stats = (stored && stored.testData && stored.testData.statistics) ? stored.testData.statistics : null;
    if (statsBody && statsHeader) {
        statsHeader.innerHTML = '<th></th>' + reportParamCols.map(function (c) { return '<th>' + c.toUpperCase() + '</th>'; }).join('');
        const statRowKeys = ['SAMPLES', 'MEAN', 'MAX', 'MIN', 'RANGE', 'Sabs', 'Srel'];
        const statDataKeys = ['count', 'mean', 'max', 'min', 'range', 'std_dev', 'srel'];
        var statsRowsHTML = statRowKeys.map(function (rowName, rowIdx) {
            var dataKey = statDataKeys[rowIdx];
            var cells = '<th>' + rowName + '</th>';
            reportParamCols.forEach(function (col) {
                var disp = '--';
                if (rowName === 'SAMPLES') {
                    var count = (stats && stats[col] && stats[col].count != null)
                        ? stats[col].count
                        : (paramSamples[col] != null ? paramSamples[col] : (col !== 'Weight' ? sampleSize : null));
                    disp = formatStatCell(count, 0, 3);
                } else if (rowName === 'Srel') {
                    if (stats && stats[col] && stats[col][dataKey] != null) {
                        disp = formatStatRsd(stats[col][dataKey], 6);
                    } else {
                        disp = formatStatCell('--', null, 6);
                    }
                } else if (stats && stats[col] && stats[col][dataKey] != null) {
                    disp = formatStatCell(nonNegativeDisplay(stats[col][dataKey], 2), 2, 6);
                } else {
                    disp = formatStatCell('--', null, 6);
                }
                cells += '<td>' + disp + '</td>';
            });
            return '<tr>' + cells + '</tr>';
        }).join('');
        statsBody.innerHTML = statsRowsHTML;
    }

    setEl('report-remarks-box', '');
    var td = (stored && stored.testData) ? stored.testData : (stored || {});
    var operatorName = (stored && (stored.operatorName || td.operatorName)) || td.operatedBy || '';
    if (!operatorName) {
        operatorName = (typeof currentUser !== 'undefined' && currentUser && currentUser.name)
            ? currentUser.name
            : (window.currentUser && window.currentUser.name ? window.currentUser.name : '');
    }
    var employeeId = (stored && (stored.employeeId || td.employeeId || td.operatorId)) || '';
    if (!employeeId) {
        employeeId = (typeof currentUser !== 'undefined' && currentUser && currentUser.username)
            ? currentUser.username
            : (window.currentUser && window.currentUser.username ? window.currentUser.username : '');
    }
    setEl('report-operated-by', operatorName || '--');
    setEl('report-employee-id', employeeId || '--');
    setEl('report-approved-by', formatApprovedByLine((stored && stored.approvedBy) || '--'));
    var approvedEmpId = (stored && (stored.approvedByEmployeeId || stored.approvedByUsername)) || '';
    setEl('report-approved-employee-id', approvedEmpId || '--');
    var apprPfEl = document.getElementById('report-approval-pass-fail');
    if (apprPfEl) apprPfEl.textContent = (stored && stored.approvalPassFail) ? stored.approvalPassFail : '--';
    var apprRemEl = document.getElementById('report-approval-remarks');
    if (apprRemEl) {
        var apprRem = stored && stored.approvalRemarks;
        apprRemEl.textContent = (apprRem != null && String(apprRem).trim() !== '') ? apprRem : 'N/A';
    }

    window._lastReportPreview = stored || null;
    var ridForPrint = currentReportId != null ? currentReportId : (stored && stored.id);
    if (ridForPrint != null && typeof buildReportPrintPayload === 'function') {
        currentReportData = buildReportPrintPayload(stored, ridForPrint);
    }
    if (typeof applyReportPreviewLockUi === 'function') {
        applyReportPreviewLockUi(stored);
    }
    if (typeof updateReportPreviewPrintExportButtons === 'function') {
        updateReportPreviewPrintExportButtons(stored);
    }

    // If report had no factory data (e.g. old report), fill from current factory settings
    if (!fs.companyName && !fs.modelNo && !fs.serialNo) {
        try {
            const currentFs = await apiRequest('/api/data/factory-settings');
            if (currentFs && (currentFs.companyName || currentFs.modelNo || currentFs.serialNo)) {
                setEl('report-company-name', currentFs.companyName || 'N/A');
                setEl('report-model-no', currentFs.modelNo || 'N/A');
                setEl('report-serial-no', currentFs.serialNo || 'N/A');
                setEl('report-location', currentFs.companyLocation || currentFs.location || 'N/A');
                setEl('report-instrument-no', currentFs.instrumentId || 'N/A');
                setEl('report-previous-val', currentFs.lastValidationDate || 'N/A');
                setEl('report-next-validation', currentFs.nextValidationDate || 'N/A');
            }
        } catch (e) { /* ignore */ }
    }
}

function populateReportPreview(preview) {
    return populateReportPreviewDom(preview);
}

function showReportHtmlPreview() {
    var textView = document.getElementById('report-a4-text-view');
    var htmlView = document.getElementById('report-html-view');
    var pre = document.getElementById('report-a4-text');
    var container = document.getElementById('report-content');
    if (textView) textView.style.display = 'none';
    if (htmlView) htmlView.style.display = '';
    if (container) container.classList.remove('report-a4-text-mode');
    if (pre) {
        pre.textContent = '';
        pre.style.fontSize = '';
        pre.style.transform = '';
        pre.style.width = '';
    }
}

function fitA4TextPreviewToWidth() {
    var pre = document.getElementById('report-a4-text');
    var container = document.getElementById('report-content');
    var textView = document.getElementById('report-a4-text-view');
    if (!pre || !container || !container.classList.contains('report-a4-text-mode')) return;
    var text = pre.textContent || '';
    if (!String(text).trim()) return;

    // Available width = full white paper (minus tiny gutter). Approve panel shares the container.
    var panel = document.getElementById('report-approve-panel');
    var panelH = (panel && panel.style.display !== 'none' && panel.offsetParent !== null) ? (panel.offsetHeight || 0) : 0;
    var availableW = Math.max(40, (container.clientWidth || 0) - 4);
    if (textView) {
        availableW = Math.max(40, (textView.clientWidth || availableW) - 2);
    }

    // Measure at a known size using an off-layout probe so scrollWidth = longest line.
    pre.style.transform = 'none';
    pre.style.width = 'max-content';
    pre.style.fontSize = '10px';
    var natural = pre.scrollWidth || 0;
    if (natural < 10) {
        // Fallback: assume 80-col Courier (~0.6em per char)
        natural = 80 * 6;
    }
    var px = 10 * (availableW / natural);
    // Cap only to avoid absurd sizes on empty/short content; allow large fill on kiosk.
    px = Math.max(9, Math.min(28, px));
    pre.style.fontSize = px.toFixed(2) + 'px';
    pre.style.width = '100%';

    // If still slightly over (scrollbar/rounding), nudge down once.
    if (pre.scrollWidth > availableW + 1) {
        px = Math.max(9, px * (availableW / pre.scrollWidth));
        pre.style.fontSize = px.toFixed(2) + 'px';
    }
}

if (typeof window !== 'undefined' && !window._a4PreviewFitResizeBound) {
    window._a4PreviewFitResizeBound = true;
    window.addEventListener('resize', function () {
        if (typeof fitA4TextPreviewToWidth === 'function') fitA4TextPreviewToWidth();
    });
}

function renderReportA4TextPreview(preview) {
    var textView = document.getElementById('report-a4-text-view');
    var htmlView = document.getElementById('report-html-view');
    var pre = document.getElementById('report-a4-text');
    var container = document.getElementById('report-content');
    var a4Text = preview && preview.a4Text;
    if (pre && a4Text && String(a4Text).trim()) {
        // Preview must not show Printed/Export Date/Time (added only on print or USB export).
        var previewText = String(a4Text)
            .replace(/\n*Printed Date:.*$/gm, '')
            .replace(/\n*Printed Time:.*$/gm, '')
            .replace(/\n*Export Date:.*$/gm, '')
            .replace(/\n*Export Time:.*$/gm, '')
            .replace(/\n+$/g, '');
        pre.textContent = previewText;
        if (textView) textView.style.display = 'block';
        if (htmlView) htmlView.style.display = 'none';
        if (container) container.classList.add('report-a4-text-mode');
        requestAnimationFrame(function () {
            requestAnimationFrame(function () {
                if (typeof fitA4TextPreviewToWidth === 'function') fitA4TextPreviewToWidth();
            });
        });
        return true;
    }
    if (typeof showReportHtmlPreview === 'function') showReportHtmlPreview();
    return false;
}

function updateReportPreviewPrintExportButtons(preview) {
    var peGroup = document.getElementById('report-preview-print-export-group');
    if (!peGroup) return;
    var p = preview || window._lastReportPreview || {};
    var reportTypeNorm = String(p.type || 'test').trim().toLowerCase();
    var approvalSt = String(p.reportApprovalStatus || '').trim().toLowerCase();
    var blockActions = approvalSt === 'pending' &&
        (reportTypeNorm === 'test' || reportTypeNorm === 'validation' || reportTypeNorm === 'calibration');
    var canPrint = typeof userCanPrintReports === 'function' && userCanPrintReports() && !blockActions;
    var canExport = typeof userCanExportToUsb === 'function' && userCanExportToUsb() && !blockActions;
    peGroup.style.display = (canPrint || canExport) ? 'flex' : 'none';
    peGroup.querySelectorAll('.btn-print, .btn-print-thermal').forEach(function (btn) {
        btn.style.display = canPrint ? '' : 'none';
    });
    var expBtn = peGroup.querySelector('.btn-export');
    if (expBtn) expBtn.style.display = canExport ? '' : 'none';
}

function scrollReportPreviewActionsIntoView() {
    var bar = document.getElementById('report-preview-actions');
    if (!bar) return;
    bar.classList.remove('report-actions-highlight');
    void bar.offsetWidth;
    bar.classList.add('report-actions-highlight');
    try {
        bar.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (e) {
        bar.scrollIntoView(true);
    }
}

function hideReportPreviewLoadingOverlayAfterRender() {
    requestAnimationFrame(function () {
        requestAnimationFrame(function () {
            if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        });
    });
}

/** PDF is generated server-side on approval from A4 plain-text layout. */
function _saveReportPdfSilent(reportId) {
    var id = parseInt(reportId, 10);
    if (isNaN(id) || id < 1) return Promise.resolve(false);
    return apiRequest(API_BASE + '/api/reports/' + id + '/preview?silent=1').then(function (data) {
        var st = String((data && data.preview && data.preview.reportApprovalStatus) || '').trim().toLowerCase();
        if (st !== 'approved' && st !== 'aborted') return false;
        return apiRequest(API_BASE + '/api/reports/' + id + '/pdf', {
            method: 'POST',
            body: {}
        });
    }).then(function () { return true; }).catch(function () { return false; });
}

function resolveCreatedReportId(data) {
    if (!data) return null;
    if (data.id != null) return data.id;
    if (data.report && data.report.id != null) return data.report.id;
    return null;
}

function openReportPreview(reportId, options) {
    if (!reportId) return Promise.resolve();
    options = options || {};
    var myGen = (++_openReportPreviewGen);
    if (options.setGate || options.bypassRbac) {
        window._navigatingAfterValidationCalibration = true;
        window._bypassReportPreviewRbacOnce = true;
    }
    // Abort / post-test opens must never be blocked by a leftover testRunActive lock.
    if (options.setGate || options.bypassRbac) {
        if (typeof unlockNavigation === 'function') unlockNavigation();
        testRunActive = false;
    }
    var canOpen = true;
    if (!options.setGate && !options.bypassRbac) {
        if (typeof userCanOpenReportPreview === 'function') {
            canOpen = userCanOpenReportPreview();
        } else if (typeof userCanViewReports === 'function') {
            canOpen = userCanViewReports();
        }
    }
    if (!canOpen) {
        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
        if (typeof denyPermission === 'function') denyPermission('view report preview');
        else if (typeof showAppModal === 'function') showAppModal('You do not have permission to open report preview.', 'Permission');
        else kioskAlert('You do not have permission to open report preview.');
        return Promise.resolve();
    }
    if (typeof showLoadingOverlay === 'function') {
        showLoadingOverlay('Report Preview', 'Loading report preview...', { cancellable: false });
    }
    return apiRequest('/api/reports/' + reportId + '/preview?audit=1').then(async function (data) {
        if (myGen !== _openReportPreviewGen) return; // superseded by a newer open
        if (data && data.preview) {
            currentReportId = reportId;
            window.currentReportId = reportId;
            currentReportData = null;
            await populateReportPreviewDom(data.preview);
            if (myGen !== _openReportPreviewGen) return;
            if (options.setGate && typeof setReportApprovalGateFromPreview === 'function') {
                setReportApprovalGateFromPreview(data.preview, reportId);
            }
            if (typeof applyReportPreviewLockUi === 'function') {
                applyReportPreviewLockUi(data.preview);
            }
            if (typeof window !== 'undefined') {
                window._navigatingAfterValidationCalibration = true;
                window._bypassReportPreviewRbacOnce = true;
            }
            goToPage('report-preview');
            // Guard against blank main area (no .page.active).
            var active = document.querySelector('.page.active');
            if (!active || active.id !== 'page-report-preview') {
                var previewPage = document.getElementById('page-report-preview');
                if (previewPage) {
                    document.querySelectorAll('.page').forEach(function (p) { p.classList.remove('active'); });
                    previewPage.classList.add('active');
                    var app = document.querySelector('.app-container');
                    if (app) app.style.display = '';
                    var login = document.getElementById('page-login');
                    if (login) { login.style.display = 'none'; login.classList.remove('active'); }
                } else if (typeof goToPage === 'function') {
                    goToPage('reports');
                }
            }
            if (typeof clearTestRunDisplay === 'function') clearTestRunDisplay();
            if (options.setGate && typeof startReportApprovalPollIfLocked === 'function') {
                startReportApprovalPollIfLocked();
            }
            setTimeout(function () {
                if (myGen !== _openReportPreviewGen) return;
                if (typeof isReportPendingApproval === 'function' &&
                    isReportPendingApproval(data.preview) &&
                    typeof scrollReportPendingBannerIntoView === 'function') {
                    scrollReportPendingBannerIntoView();
                }
                if (typeof isReportPendingApproval === 'function' &&
                    isReportPendingApproval(data.preview) &&
                    typeof scrollReportApprovePanelIntoView === 'function') {
                    scrollReportApprovePanelIntoView();
                }
                if (typeof scrollReportPreviewActionsIntoView === 'function') {
                    scrollReportPreviewActionsIntoView();
                }
            }, 250);
        } else if (typeof showAppModal === 'function') {
            showAppModal('Report preview is not available.', 'Reports');
            if (typeof goToPage === 'function') goToPage('reports');
        }
    }).catch(function (err) {
        if (myGen !== _openReportPreviewGen) return;
        var msg = (err && err.message) ? String(err.message) : '';
        if (typeof showAppModal === 'function') {
            if (/permission|forbidden/i.test(msg)) {
                showAppModal(msg || 'You do not have permission to open this report preview.', 'Permission');
            } else if (msg) {
                showAppModal('Could not open report preview: ' + msg, 'Reports');
            } else {
                showAppModal('Could not open report preview. Check your connection and try again from Reports.', 'Reports');
            }
        }
        // Avoid leaving a cleared test-run page with no destination.
        var activeFail = document.querySelector('.page.active');
        if (!activeFail || activeFail.id === 'page-test-run') {
            if (typeof goToPage === 'function') goToPage('reports');
        }
    }).finally(function () {
        // Only the latest open owns the overlay; always clear when we are still latest.
        if (myGen === _openReportPreviewGen) {
            hideReportPreviewLoadingOverlayAfterRender();
        }
    });
}

function wrapReportInnerHtmlForPdf(innerHTML, titleText) {
    var t = titleText || 'Report';
    return '<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>' +
        t + '</title><style>' +
        '* { box-sizing: border-box; } ' +
        'body { font-family: "Times New Roman", serif; margin: 0; padding: 0; font-size: 9pt; line-height: 1.3; color: black; background: white; } ' +
        '.report-preview-container { width: 100%; max-width: 210mm; background: white; color: black; padding: 10mm; margin: 0 auto; font-family: "Times New Roman", serif; font-size: 9pt; line-height: 1.3; } ' +
        '.report-preview-container h1 { text-align: center; font-size: 12pt; font-weight: bold; margin-bottom: 6px; color: black; } ' +
        '.report-preview-container h2 { text-align: center; font-size: 10pt; font-weight: bold; margin-bottom: 8px; color: #374151; } ' +
        '.report-preview-container h3 { font-size: 10pt; font-weight: bold; margin-top: 10px; margin-bottom: 6px; } ' +
        '.report-preview-container p { margin-bottom: 6px; } ' +
        '.report-preview-container p strong { font-weight: bold; } ' +
        '.report-preview-container table { width: 100%; border-collapse: collapse; margin: 8px 0; } ' +
        '.report-preview-container table th, .report-preview-container table td { border: 1px solid #000; padding: 4px; text-align: left; } ' +
        '.report-preview-container table th { background: #f3f4f6; font-weight: bold; } ' +
        '.signature-line { border-top: 1px solid #000; margin-top: 20px; padding-top: 5px; } ' +
        '.signature-line p { margin: 0; margin-bottom: 5px; } ' +
        '.flex { display: flex; } ' +
        '.gap-4 { gap: 16px; } ' +
        '.flex-1 { flex: 1; } ' +
        '.print-export-buttons, button, .action-btn-large { display: none !important; } ' +
        '</style></head><body><div class="report-preview-container">' +
        innerHTML +
        '</div></body></html>';
}

async function buildReportPdfHtmlForStored(stored) {
    if (!stored || stored.id == null) return null;
    var pageEl = document.getElementById('page-report-preview');
    var prevActive = document.querySelector('.page.active');
    var needRestore = pageEl && !pageEl.classList.contains('active');
    if (needRestore) {
        document.querySelectorAll('.page').forEach(function (p) { p.classList.remove('active'); });
        if (pageEl) pageEl.classList.add('active');
    }
    try {
        await populateReportPreviewDom(stored);
        await new Promise(function (resolve) { setTimeout(resolve, 350); });
        var reportContentEl = document.getElementById('report-content');
        if (!reportContentEl) return null;
        var clonedElement = reportContentEl.cloneNode(true);
        var buttons = clonedElement.querySelectorAll('button, .print-export-buttons, .action-btn-large');
        for (var btnIdx = 0; btnIdx < buttons.length; btnIdx++) buttons[btnIdx].remove();
        var vesselWrappers = clonedElement.querySelectorAll('#vessel-completion-wrapper, .vessel-completion-wrapper');
        for (var vwIdx = 0; vwIdx < vesselWrappers.length; vwIdx++) {
            var vw = vesselWrappers[vwIdx];
            if (vw) { vw.style.display = 'flex'; vw.style.visibility = 'visible'; }
        }
        var vesselTables = clonedElement.querySelectorAll('#basket1-vessel-table, #basket2-vessel-table, .basket-vessel-table');
        for (var vtIdx = 0; vtIdx < vesselTables.length; vtIdx++) {
            var vt = vesselTables[vtIdx];
            if (vt) { vt.style.display = 'table'; vt.style.visibility = 'visible'; }
        }
        var vesselHeadings = clonedElement.querySelectorAll('#basket1-vessel-heading, #basket2-vessel-heading, .basket-vessel-heading');
        for (var vhIdx = 0; vhIdx < vesselHeadings.length; vhIdx++) {
            var vh = vesselHeadings[vhIdx];
            if (vh) { vh.style.display = 'block'; vh.style.visibility = 'visible'; }
        }
        var innerHTML = clonedElement.innerHTML;
        if (!innerHTML || innerHTML.trim().length === 0) return null;
        var nm = (stored.recipe && stored.recipe.productName) ? stored.recipe.productName : ('Report_' + stored.id);
        return wrapReportInnerHtmlForPdf(innerHTML, nm);
    } finally {
        if (needRestore) {
            document.querySelectorAll('.page').forEach(function (p) { p.classList.remove('active'); });
            if (prevActive) prevActive.classList.add('active');
        }
    }
}

async function fetchReportByIdForExport(id) {
    var res = await fetch('/api/data/reports/' + id);
    if (!res.ok) return null;
    var data = await res.json();
    return data.report || null;
}

/** Build full HTML per report id for server PDF conversion (sequential DOM passes). */
async function buildPdfHtmlByIdMap(ids) {
    var out = {};
    for (var i = 0; i < ids.length; i++) {
        var rid = ids[i];
        try {
            var html = await buildReportPreviewHtmlById(rid);
            if (!html || !String(html).trim()) {
                if (typeof showAppModal === 'function') {
                    showAppModal('Could not build PDF layout for report ' + rid + '.', 'Export');
                } else {
                    kioskAlert('Could not build PDF layout for report ' + rid + '.');
                }
                return null;
            }
            // USB export footer must say Export Date/Time (not Printed).
            html = String(html)
                .replace(/Printed Date:/g, 'Export Date:')
                .replace(/Printed Time:/g, 'Export Time:');
            out[String(rid)] = html;
        } catch (e) {
            if (typeof showAppModal === 'function') {
                showAppModal('Could not load report ' + rid + ' for export.', 'Export');
            } else {
                kioskAlert('Could not load report ' + rid + ' for export.');
            }
            return null;
        }
    }
    return out;
}

function setEl(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
}

function enforceTwoDecimals(val) {
    if (val == null || val === '' || val === '--' || val === 'OL') return val;
    var n = typeof val === 'number' ? val : parseFloat(val);
    if (isNaN(n)) return val;
    return parseFloat(n.toFixed(2));
}

function nonNegativeDisplay(val, decimals) {
    if (val === '--' || val === 'OL' || val == null || val === '') return val;
    var n = typeof val === 'number' ? val : parseFloat(val);
    if (isNaN(n)) return val;
    var d = decimals != null ? decimals : 2;
    return n.toFixed(d);
}

function formatStatCell(val, decimals, width) {
    var w = width != null ? width : 6;
    var d = decimals != null ? decimals : 2;
    if (val === '--' || val == null || val === '') {
        return String('--').padStart(w, ' ');
    }
    if (val === 'OL') {
        return String('OL').padStart(w, ' ');
    }
    var n = typeof val === 'number' ? val : parseFloat(val);
    if (isNaN(n)) {
        return String(val).slice(0, w).padStart(w, ' ');
    }
    if (d === 0) {
        return String(Math.round(n)).padStart(w, ' ');
    }
    return n.toFixed(d).padStart(w, ' ');
}

function formatStatRsd(val, width) {
    var w = width != null ? width : 6;
    if (val === '--' || val == null || val === '') {
        return String('--').padStart(w, ' ');
    }
    var n = typeof val === 'number' ? val : parseFloat(val);
    if (isNaN(n)) {
        return String(val).slice(0, w).padStart(w, ' ');
    }
    return (n.toFixed(2) + '%').padStart(w, ' ');
}

function buildReportPrintPayload(preview, reportId) {
    if (!preview) return null;
    var td = preview.testData || preview;
    if (!td || typeof td !== 'object') td = {};
    var recipe = preview.recipe || td.recipe || {};
    return {
        id: reportId != null ? reportId : preview.id,
        type: preview.type || 'test',
        testData: td,
        recipe: recipe,
        factorySettings: preview.factorySettings || {},
        statistics: preview.statistics || td.statistics || {},
        remarks: preview.remarks != null ? preview.remarks : td.remarks,
        reportApprovalStatus: preview.reportApprovalStatus,
        approvalPassFail: preview.approvalPassFail,
        approvalRemarks: preview.approvalRemarks,
        approvedBy: preview.approvedBy,
        approvedAt: preview.approvedAt,
        createdAt: preview.createdAt || td.createdAt,
        completedAt: preview.completedAt || td.completedAt,
        operatorName: preview.operatorName || td.operatorName,
        employeeId: preview.employeeId || td.employeeId,
        validationRuns: preview.validationRuns || td.validationRuns
    };
}

function resolveReportDataForPrint(callback) {
    var rid = currentReportId;
    if (!rid) {
        callback(null);
        return;
    }
    var fromPreview = typeof buildReportPrintPayload === 'function'
        ? buildReportPrintPayload(window._lastReportPreview, rid) : null;
    if (fromPreview && fromPreview.testData) {
        currentReportData = fromPreview;
        callback(fromPreview);
        return;
    }
    if (currentReportData && currentReportData.testData) {
        callback(currentReportData);
        return;
    }
    apiRequest(API_BASE + '/api/data/reports/' + rid).then(function (data) {
        var reportData = data.report || data;
        if (reportData) {
            reportData.id = reportData.id != null ? reportData.id : rid;
            currentReportData = reportData;
            callback(reportData);
        } else {
            callback(null);
        }
    }).catch(function () { callback(null); });
}

// ===== Report Preview HTML capture for PDF rendering =====
var _stylesCssCache = null;

function _fetchStylesCss() {
    if (_stylesCssCache != null) return Promise.resolve(_stylesCssCache);
    return fetch('styles.css', { cache: 'no-store' }).then(function (r) {
        if (!r.ok) throw new Error('styles.css HTTP ' + r.status);
        return r.text();
    }).then(function (txt) {
        _stylesCssCache = String(txt || '');
        return _stylesCssCache;
    }).catch(function () {
        _stylesCssCache = '';
        return '';
    });
}

function _wrapPreviewHtmlAsDocument(innerHtml, cssText) {
    var docCss =
        '@page { size: A4; margin: 6mm 5mm; }' +
        'html, body { margin: 0; padding: 0; background: #ffffff; color: #000; }' +
        'body { font-family: Inter, "Segoe UI", Roboto, system-ui, sans-serif; }' +
        '.modal-overlay, .sidebar, .app-header, .header-back-btn, header.app-header, ' +
        '.test-run-controls, .report-preview-actions { display: none !important; }' +
        '#page-report-preview, .page, .page.active { display: block !important; position: static !important; ' +
            'background: #ffffff !important; color: #000 !important; padding: 0 !important; margin: 0 !important; ' +
            'opacity: 1 !important; overflow: visible !important; height: auto !important; max-height: none !important; }' +
        '#page-report-preview * { color: #000 !important; background: transparent !important; }' +
        '#page-report-preview table { border-collapse: collapse; width: 100%; }' +
        '#page-report-preview th, #page-report-preview td { border: 1px solid #888; padding: 4px 6px; }' +
        '.report-preview-container.report-pdf-compact { min-height: auto !important; max-height: none !important; padding: 3mm 5mm !important; margin: 0 !important; box-shadow: none !important; font-size: 9pt !important; line-height: 1.2 !important; }' +
        '.report-preview-container.report-pdf-compact h1 { font-size: 13pt !important; margin: 2px 0 4px !important; }' +
        '.report-preview-container.report-pdf-compact h2 { font-size: 10pt !important; margin: 2px 0 4px !important; }' +
        '.report-preview-container.report-pdf-compact h3 { font-size: 9.5pt !important; margin: 5px 0 2px !important; }' +
        '.report-preview-container.report-pdf-compact table { margin: 4px 0 !important; }' +
        '.report-preview-container.report-pdf-compact th, .report-preview-container.report-pdf-compact td { padding: 2px 4px !important; font-size: 8.5pt !important; border-width: 1px !important; }' +
        '.report-preview-container.report-pdf-compact .report-remarks-box { min-height: 20px !important; padding: 3px 5px !important; margin: 4px 0 !important; }' +
        '.report-preview-container.report-pdf-compact .report-approval-table { margin-top: 6px !important; }' +
        '#report-approve-panel { display: none !important; }';
    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>Report</title>' +
        '<style>' + (cssText || '') + '</style>' +
        '<style>' + docCss + '</style>' +
        '</head><body>' + (innerHtml || '') + '</body></html>'
    );
}

function buildReportPreviewHtmlById(reportId) {
    var id = parseInt(reportId, 10);
    if (isNaN(id) || id < 1) return Promise.reject(new Error('Invalid report id'));
    return Promise.all([
        apiRequest(API_BASE + '/api/reports/' + id + '/preview'),
        _fetchStylesCss()
    ]).then(function (results) {
        var data = results[0];
        var css = results[1];
        if (!data || !data.preview) throw new Error('No preview for report ' + id);
        return populateReportPreview(data.preview).then(function () {
            var pageEl = document.getElementById('page-report-preview');
            var containerEl = pageEl ? pageEl.querySelector('.report-preview-container') : null;
            if (containerEl) containerEl.classList.add('report-pdf-compact');
            var inner = pageEl ? pageEl.outerHTML : '';
            var doc = _wrapPreviewHtmlAsDocument(inner, css);
            if (containerEl) containerEl.classList.remove('report-pdf-compact');
            return doc;
        });
    });
}

async function handlePrintReport() {
    if (typeof userCanPrintReports === 'function' && !userCanPrintReports()) {
        if (typeof showAppModal === 'function') {
            showAppModal('You do not have permission to print reports.', 'Print');
        } else {
            kioskAlert('You do not have permission to print reports.');
        }
        return;
    }
    if (typeof reportActionsBlockedForPreview === 'function' && reportActionsBlockedForPreview()) {
        if (typeof showAppModal === 'function') {
            showAppModal('This report must be approved before printing.', 'Print');
        } else {
            kioskAlert('This report must be approved before printing.');
        }
        return;
    }
    if (!currentReportId) {
        if (typeof showAppModal === 'function') {
            showAppModal('No report selected to print.', 'Print');
        } else {
            kioskAlert('No report selected to print.');
        }
        return;
    }
    resolveReportDataForPrint(function (reportData) {
        if (!reportData) {
            if (typeof showAppModal === 'function') {
                showAppModal('Could not load report data. Please try again.', 'Print');
            } else {
                kioskAlert('Could not load report data. Please try again.');
            }
            return;
        }
        apiRequest('/api/print/a4', {
            method: 'POST',
            body: { report_data: reportData }
        }).then(function (result) {
            if (result && result.success !== false && !result.error) {
                if (typeof showAppModal === 'function') {
                    showAppModal('Sent to A4 printer.', 'Print');
                } else {
                    kioskAlert('Sent to A4 printer.');
                }
            } else if (typeof showAppModal === 'function') {
                showAppModal((result && result.error) || 'A4 print failed. Check printer connection.', 'Print');
            } else {
                kioskAlert((result && result.error) || 'A4 print failed. Check printer connection.');
            }
        }).catch(function (e) {
            var msg = 'Print failed: ' + (e && e.message ? e.message : 'Check printer connection.');
            if (typeof showAppModal === 'function') {
                showAppModal(msg, 'Print');
            } else {
                kioskAlert(msg);
            }
        });
    });
}

async function handlePrintThermal() {
    if (typeof userCanPrintReports === 'function' && !userCanPrintReports()) {
        if (typeof showAppModal === 'function') {
            showAppModal('You do not have permission to print reports.', 'Print');
        } else {
            kioskAlert('You do not have permission to print reports.');
        }
        return;
    }
    if (typeof reportActionsBlockedForPreview === 'function' && reportActionsBlockedForPreview()) {
        if (typeof showAppModal === 'function') {
            showAppModal('This report must be approved before printing.', 'Print');
        } else {
            kioskAlert('This report must be approved before printing.');
        }
        return;
    }
    if (!currentReportId) {
        if (typeof showAppModal === 'function') {
            showAppModal('No report selected to print.', 'Print');
        } else {
            kioskAlert('No report selected to print.');
        }
        return;
    }
    resolveReportDataForPrint(function (reportData) {
        if (!reportData) {
            if (typeof showAppModal === 'function') {
                showAppModal('Could not load report data. Please try again.', 'Print');
            } else {
                kioskAlert('Could not load report data. Please try again.');
            }
            return;
        }
        apiRequest('/api/print/thermal', {
            method: 'POST',
            body: { report_data: reportData }
        }).then(function (result) {
            if (result && result.success !== false && !result.error) {
                if (typeof showAppModal === 'function') {
                    showAppModal('Sent to thermal printer.', 'Print');
                } else {
                    kioskAlert('Sent to thermal printer.');
                }
            } else if (typeof showAppModal === 'function') {
                showAppModal((result && result.error) || 'Thermal print failed. Check printer connection.', 'Print');
            } else {
                kioskAlert((result && result.error) || 'Thermal print failed. Check printer connection.');
            }
        }).catch(function (e) {
            var msg = 'Print failed: ' + (e && e.message ? e.message : 'Check printer connection.');
            if (typeof showAppModal === 'function') {
                showAppModal(msg, 'Print');
            } else {
                kioskAlert(msg);
            }
        });
    });
}

async function handleExportReport() {
    if (typeof reportActionsBlockedForPreview === 'function' && reportActionsBlockedForPreview()) {
        if (typeof showAppModal === 'function') showAppModal('This report must be approved before export.', 'Export');
        else kioskAlert('This report must be approved before export.');
        return;
    }
    var id = currentReportId;
    if (id == null) {
        if (typeof showAppModal === 'function') showAppModal('No report selected to export.', 'Export');
        else kioskAlert('No report selected to export.');
        return;
    }
    await _exportReportsWithFlow([id], { title: 'Export Report' });
}

// ===== UTILITY FUNCTIONS =====
function showNotification(message, type = 'info') {
    // Simple notification system
    // TODO: Implement better notification UI
    console.log(`[${type.toUpperCase()}] ${message}`);
}

// ===== KEYBOARD SHORTCUTS =====
document.addEventListener('keydown', function (e) {
    // ESC to go back to home
    if (e.key === 'Escape') {
        goToPage('home');
    }

    // Ctrl/Cmd + H for home
    if ((e.ctrlKey || e.metaKey) && e.key === 'h') {
        e.preventDefault();
        goToPage('home');
    }
});

// ===== TIME AND DATE UPDATE =====
function updateDateTime() {
    const now = new Date();

    // Topbar: 24-hour format only
    const hours = now.getHours();
    const minutes = now.getMinutes();
    const seconds = now.getSeconds();
    const timeString = `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;

    // Format date (dd/mm/yyyy)
    const day = now.getDate().toString().padStart(2, '0');
    const month = (now.getMonth() + 1).toString().padStart(2, '0');
    const year = now.getFullYear();
    const dateString = `${day}/${month}/${year}`;

    // Update DOM elements
    const timeElement = document.getElementById('current-time');
    const dateElement = document.getElementById('current-date');

    if (timeElement) {
        timeElement.textContent = timeString;
    }
    if (dateElement) {
        dateElement.textContent = dateString;
    }
}

// Update time immediately and then every second
updateDateTime();
setInterval(updateDateTime, 1000);

// ===== MODE SELECTION =====
function selectMode(mode) {
    // Remove active class from all mode buttons
    document.querySelectorAll('.mode-btn-large').forEach(btn => {
        btn.classList.remove('active');
    });

    // Add active class to the clicked button
    event.target.closest('.mode-btn-large').classList.add('active');

    console.log(`Selected mode: ${mode}`);
}


// ===== RECIPE MANAGEMENT =====
async function saveRecipe() {
    // Collect form data
    const productName = document.getElementById('recipe-product-name')?.value || '';
    const batchNumber = document.getElementById('recipe-batch-number')?.value || '';
    const sampleSize = document.getElementById('sample-size')?.value || '';

    // Validate required fields
    if (!productName.trim()) {
        kioskAlert('Please enter a Product Name before saving the recipe.');
        return false;
    }
    const sampleNum = parseInt(sampleSize, 10);
    if (!sampleSize.trim() || isNaN(sampleNum) || sampleNum < 1 || sampleNum > 100) {
        kioskAlert('Please enter Sample Size (1-100) before saving.');
        return false;
    }

    // Get parameters with values
    const parameters = {};
    const thicknessCheckbox = document.getElementById('param-thickness');
    const diameterCheckbox = document.getElementById('param-diameter');
    const hardnessCheckbox = document.getElementById('param-hardness');

    const paramItems = document.querySelectorAll('.parameter-item');
    const parameterSamples = {};
    const labelToSamplesId = { Thickness: 'param-samples-thickness', Diameter: 'param-samples-diameter', Width: 'param-samples-width', Length: 'param-samples-length', Hardness: 'param-samples-hardness', Weight: 'param-samples-weight' };

    paramItems.forEach((item) => {
        const checkbox = item.querySelector('input[type="checkbox"]');
        const input = item.querySelector('.param-value');
        const label = item.querySelector('.checkbox-label span')?.textContent || '';

        if (checkbox?.checked) {
            let val = input?.value ?? '';
            if (val === '' && paramTolerances[label] != null && paramTolerances[label].nominal !== undefined && paramTolerances[label].nominal !== '') {
                val = String(paramTolerances[label].nominal);
            }
            parameters[label] = val || '';
            const samplesId = (typeof resolveParamSamplesId === 'function') ? resolveParamSamplesId(label) : labelToSamplesId[label];
            if (samplesId) {
                const samplesEl = document.getElementById(samplesId);
                const raw = samplesEl ? normalizeSamplesFieldValue(samplesEl.value) : '';
                const totalN = Math.min(parseInt(sampleSize) || 10, 100);
                if (raw === '') {
                    parameterSamples[label] = totalN;
                } else {
                    let n = parseInt(raw, 10);
                    if (isNaN(n)) {
                        n = 0;
                    }
                    if (n < 0) n = 0;
                    if (n > totalN) n = totalN;
                    parameterSamples[label] = n;
                }
            }
        }
    });

    const totalSamples = Math.min(parseInt(sampleSize) || 10, 100);
    if (Object.keys(parameterSamples).length > 0) {
        const atLeastOneEqualsTotal = Object.values(parameterSamples).some(function (v) { return parseInt(v, 10) === totalSamples; });
        if (!atLeastOneEqualsTotal) {
            kioskAlert('At least one parameter sample should be equal to the total number of samples.');
            return null;
        }
    }

    // Validate tolerance for each selected parameter (recipe save only)
    const missingToleranceParams = [];
    Object.keys(parameters).forEach(function (label) {
        if (label === 'Weight') return;
        var tol = paramTolerances[label];
        var nom = tol && tol.nominal;
        var hasNominal = nom !== undefined && nom !== null && nom !== '' && (typeof nom !== 'string' || String(nom).trim() !== '');
        var hasLimit = tol && (
            (tol.notLessThan != null && tol.notLessThan !== '') ||
            (tol.notMoreThan != null && tol.notMoreThan !== '')
        );
        if (!tol || !hasNominal || !hasLimit) missingToleranceParams.push(label);
    });
    if (missingToleranceParams.length > 0) {
        showModal('Tolerance required', 'Please set tolerance for: ' + missingToleranceParams.join(', ') + ' before saving the recipe.');
        return null;
    }

    // Get selected unit
    const unitSelect = document.getElementById('unit-selector'); // Updated to ID
    let unit = unitSelect ? unitSelect.value : 'Newton (N)';

    let conversionFactor = null;
    if (unit === 'User Defined') {
        const customUnitInput = document.getElementById('custom-unit-input');
        if (customUnitInput && customUnitInput.value.trim() !== '') {
            unit = customUnitInput.value.trim();
        }
        conversionFactor = customUnitConversionFactor || null;
    }

    // Validate hardness nominal is in 0-500 N (after conversion) for all units (N, KGF, SC, User Defined)
    if (parameters.Hardness !== undefined && parameters.Hardness !== null && String(parameters.Hardness).trim() !== '') {
        var hN = hardnessValueToNewton(parameters.Hardness, unit, conversionFactor);
        if (!isNaN(hN) && (hN < 0 || hN > 500)) {
            showModal('Invalid hardness', 'Enter the valid range 0-500 N');
            return null;
        }
    }

    const modeEl = document.querySelector('input[name="mode"]:checked');
    const delayEl = document.getElementById('recipe-delay');
    const distanceUnitEl = document.getElementById('distance-unit-selector');
    const distanceUnit = distanceUnitEl ? distanceUnitEl.value : 'mm';
    const weightUnitEl = document.getElementById('weight-unit-selector');
    const weightUnit = weightUnitEl ? weightUnitEl.value : 'gm';

    // Create recipe object
    const recipe = {
        name: productName,
        productName: productName,
        batchNumber: batchNumber,
        sampleSize: totalSamples,
        parameters: parameters,
        parameterSamples: parameterSamples,
        parameterTolerances: { ...paramTolerances },
        hardnessRange: '500',
        unit: unit,
        distanceUnit: distanceUnit,
        weightUnit: weightUnit,
        shape: currentShape,
        customShapeName: currentShape === 'other' ? (customShapeName || '') : '',
        conversionFactor: conversionFactor,
        mode: modeEl?.value || 'auto',
        delay: (delayEl && delayEl.value) ? delayEl.value : '',
        createdAt: new Date().toISOString(),
        lastUsed: new Date().toISOString()
    };

    if (window._recipeSaveInFlight) return null;

    const editId = editingRecipeId;
    const url = editId ? `/api/data/recipes/${editId}` : '/api/data/recipes';
    const method = editId ? 'PUT' : 'POST';
    var role = (typeof getCurrentRole === 'function' ? String(getCurrentRole() || '').toLowerCase() : '');

    async function persistRecipe(approvalToken) {
        window._recipeSaveInFlight = true;
        try {
            const headers = {};
            if (approvalToken) headers['X-Approval-Verify-Token'] = approvalToken;
            const result = await apiRequest(url, { method: method, headers: headers, body: recipe });
            if (editId) editingRecipeId = null;
            const saved = result.recipe || result;
            console.log('Recipe saved:', saved);
            var apprSt = (typeof getEffectiveRecipeApprovalStatus === 'function' && saved)
                ? getEffectiveRecipeApprovalStatus(saved) : 'pending';
            if (typeof showAppModal === 'function') {
                if (role === 'factory' || apprSt === 'approved') {
                    showAppModal('Recipe saved and approved.', 'Save Recipe');
                } else {
                    showAppModal('Recipe saved. It is pending approval.', 'Save Recipe');
                }
            }
            return saved;
        } finally {
            window._recipeSaveInFlight = false;
        }
    }

    try {
        if (role === 'factory') {
            return await persistRecipe(null);
        }
        if (typeof openApprovalVerifyModal !== 'function' || typeof _approvalVerifyModalOptionsForRecipe !== 'function') {
            if (typeof showAppModal === 'function') {
                showAppModal('Recipe not saved. Recipe approval UI is missing.', 'Save Recipe');
            } else {
                kioskAlert('Recipe not saved. Recipe approval UI is missing.');
            }
            return null;
        }
        var token;
        try {
            token = await openApprovalVerifyModal(_approvalVerifyModalOptionsForRecipe());
        } catch (modalErr) {
            var modalMsg = (modalErr && modalErr.message) ? String(modalErr.message) : 'Approval verification failed.';
            if (typeof showAppModal === 'function') {
                showAppModal(modalMsg, 'Save Recipe');
            } else {
                kioskAlert(modalMsg);
            }
            return null;
        }
        if (!token) {
            if (typeof showAppModal === 'function') {
                showAppModal('Recipe not saved. Recipe approval credentials are required.', 'Save Recipe');
            } else {
                kioskAlert('Recipe not saved. Recipe approval credentials are required.');
            }
            return null;
        }
        return await persistRecipe(token);
    } catch (e) {
        console.error('Failed to save recipe:', e);
        var msg = (e && e.message) ? String(e.message) : '';
        if (msg.indexOf('valid range 0-500 N') !== -1) {
            showModal('Invalid hardness', 'Enter the valid range 0-500 N');
        } else if (typeof showAppModal === 'function') {
            showAppModal('Failed to save recipe: ' + msg, 'Save Recipe');
        } else {
            kioskAlert('Failed to save recipe: ' + msg);
        }
        return null;
    }
}

async function getRecipes() {
    try {
        const result = await apiRequest('/api/data/recipes');
        return result.recipes || [];
    } catch (e) {
        console.error('Failed to fetch recipes:', e);
        return [];
    }
}

async function disableRecipe(recipeId) {
    var id = parseInt(recipeId, 10);
    if (isNaN(id) || id < 1) return;

    var u = window.currentUser;
    var allowed = true;
    if (typeof canAccess === 'function' && u) {
        allowed = canAccess(u, 'recipe-manage') || canAccess(u, 'disable-recipes') || canAccess(u, 'recipe-delete') || canAccess(u, 'recipe-approve');
    } else if (typeof canPerformAction === 'function' && typeof getCurrentRole === 'function') {
        allowed = canPerformAction(getCurrentRole(), 'recipe-delete', 'delete') ||
            canPerformAction(getCurrentRole(), 'disable-recipes', 'delete') ||
            canPerformAction(getCurrentRole(), 'recipe-approve', 'approve');
    }
    if (!allowed) {
        if (typeof showAppModal === 'function') showAppModal('You do not have permission to disable recipes.', 'Permission');
        else kioskAlert('You do not have permission to disable recipes.');
        return;
    }

    var recipe = lastDisplayedRecipes && lastDisplayedRecipes.find(function (r) { return r.id === id; });
    var label = (recipe && (recipe.productName || recipe.name)) ? (recipe.productName || recipe.name) : ('#' + id);
    var confirmFn = (typeof showConfirmModal === 'function')
        ? showConfirmModal
        : (typeof showConfirmModalCompat === 'function' ? showConfirmModalCompat : null);
    var ok = true;
    if (confirmFn) {
        ok = await confirmFn(
            'Disable recipe "' + label + '"?\n\nIt will move to Settings → Disabled Recipes and can be enabled later.',
            'Disable Recipe'
        );
    }
    if (!ok) return;

    var role = typeof getCurrentRole === 'function' ? String(getCurrentRole() || '').toLowerCase() : '';
    var token = '';
    try {
        if (role !== 'factory') {
            if (typeof openApprovalVerifyModal !== 'function') {
                if (typeof showAppModal === 'function') showAppModal('Approval verification UI is unavailable.', 'Disable Recipe');
                else kioskAlert('Approval verification UI is unavailable.');
                return;
            }
            var opts = (typeof _approvalVerifyModalOptionsForRecipeDisable === 'function')
                ? _approvalVerifyModalOptionsForRecipeDisable()
                : {
                    purpose: 'recipe_disable',
                    titleText: 'Recipe disable approval required',
                    subtitleText: 'Enter credentials for a user with Recipe approval or Recipe management permission.',
                    usernameLabelText: 'Approver username',
                    usernamePlaceholder: 'Approver username',
                    emptyCredentialsMessage: 'Enter approver username and password.'
                };
            token = await openApprovalVerifyModal(opts);
            if (!token) {
                if (typeof showAppModal === 'function') showAppModal('Disable cancelled — approval is required.', 'Disable Recipe');
                else kioskAlert('Disable cancelled — approval is required.');
                return;
            }
        }
        var headers = token ? { 'X-Approval-Verify-Token': token } : {};
        await apiRequest('/api/data/recipes/' + id, {
            method: 'DELETE',
            headers: headers,
            body: {}
        });
        if (typeof showAppModal === 'function') showAppModal('Recipe disabled. View it under Settings → Disabled Recipes.', 'Disable Recipe');
        else kioskAlert('Recipe disabled.');
        if (typeof displayRecipeList === 'function') displayRecipeList();
        if (typeof loadDisableRecipes === 'function') loadDisableRecipes();
    } catch (e) {
        console.error('Failed to disable recipe:', e);
        var msg = (e && e.message) ? String(e.message) : 'Failed to disable recipe.';
        if (typeof showAppModal === 'function') showAppModal(msg, 'Disable Recipe');
        else kioskAlert(msg);
    }
}

/** @deprecated Use disableRecipe — DELETE soft-disables; kept for older onclick handlers. */
async function deleteRecipe(recipeId) {
    return disableRecipe(recipeId);
}

async function displayRecipeList() {
    showLoadingModal('Loading recipes...');
    try {
        var recipes = await getRecipes();
    } finally {
        hideLoadingModal();
    }
    const container = document.querySelector('.recipe-list-container');

    if (!container) return;

    // Toggle load-only class on parent for CSS (no horizontal scroll on Load Recipe)
    const manageContainer = container.closest('.manage-recipes-container');
    if (manageContainer) {
        if (recipeListLoadOnly) manageContainer.classList.add('recipe-load-only');
        else manageContainer.classList.remove('recipe-load-only');
    }

    if (recipes.length === 0) {
        container.innerHTML = '<p class="empty-state-message">No recipes saved yet. Create a recipe in Quick Test to get started.</p>';
        return;
    }

    if (recipeListLoadOnly && typeof getEffectiveRecipeApprovalStatus === 'function') {
        recipes = recipes.filter(function (r) { return getEffectiveRecipeApprovalStatus(r) === 'approved'; });
        if (!recipes.length) {
            container.innerHTML = '<p class="empty-state-message">No approved recipes available.</p>';
            return;
        }
    }

    // Sort by most recent
    recipes.sort((a, b) => new Date(b.createdAt || 0) - new Date(a.createdAt || 0));

    lastDisplayedRecipes = recipes;

    // Show nominal: from parameters (e.g. from form) or from parameterTolerances.nominal (entered in tolerance modal)
    const getParamDisplay = (recipe, key) => {
        const p = normalizeRecipeParameters(recipe.parameters || {});
        const val = (p && (p[key] ?? p[key.toLowerCase()]));
        if (val != null && val !== '') return String(val);
        const tol = recipe.parameterTolerances || {};
        const tolKey = Object.keys(tol).find(k => (k || '').toLowerCase() === key.toLowerCase());
        if (tolKey != null && tol[tolKey] && tol[tolKey].nominal !== undefined && tol[tolKey].nominal !== '') {
            return String(tol[tolKey].nominal);
        }
        return '--';
    };

    // Load Recipe: Product, 6 params, Load (no Shape). Manage Recipes: Product, 6 params, Actions only (no Shape, no Load)
    const showActions = !recipeListLoadOnly;
    const showLoad = recipeListLoadOnly;
    let html = `
        <table class="recipe-table">
            <thead>
                <tr>
                    <th>Product</th>
                    <th>Thickness</th>
                    <th>Diameter</th>
                    <th>Width</th>
                    <th>Length</th>
                    <th>Hardness</th>
                    <th>Weight</th>` +
        (showLoad ? '<th>Load</th>' : '') +
        (showActions ? '<th>Approval</th><th class="actions-col">Actions</th>' : '') + `
                </tr>
            </thead>
            <tbody>
    `;

    recipes.forEach(recipe => {
        const thickness = getParamDisplay(recipe, 'Thickness');
        const diameter = getParamDisplay(recipe, 'Diameter');
        const width = getParamDisplay(recipe, 'Width');
        const length = getParamDisplay(recipe, 'Length');
        const hardness = getParamDisplay(recipe, 'Hardness');
        const weight = getParamDisplay(recipe, 'Weight');

        const loadBtnHtml = '<button class="btn-action btn-load" onclick="loadRecipeById(' + recipe.id + ')" title="Load">Load</button>';
        const apprStatus = (typeof getEffectiveRecipeApprovalStatus === 'function')
            ? getEffectiveRecipeApprovalStatus(recipe) : 'pending';
        const apprLabel = apprStatus === 'pending' ? 'Pending' : 'Approved';
        const actionsBtnHtml = showActions ? `
                    <button class="btn-action btn-actions" onclick="openRecipeActionsModal(${recipe.id})" title="Edit / Disable">
                        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <circle cx="12" cy="12" r="1"></circle>
                            <circle cx="12" cy="5" r="1"></circle>
                            <circle cx="12" cy="19" r="1"></circle>
                        </svg>
                        Actions
                    </button>` : '';
        html += `
            <tr>
                <td>${recipe.productName}</td>
                <td>${thickness}</td>
                <td>${diameter}</td>
                <td>${width}</td>
                <td>${length}</td>
                <td>${hardness}</td>
                <td>${weight}</td>` +
        (showLoad ? '<td class="load-cell">' + loadBtnHtml + '</td>' : '') +
        (showActions ? '<td>' + apprLabel + '</td><td class="actions-cell actions-col">' + actionsBtnHtml + '</td>' : '') + `
            </tr>
        `;
    });

    html += `
            </tbody>
        </table>
    `;

    container.innerHTML = html;
}

function openRecipeActionsModal(recipeId) {
    window._recipeActionsId = recipeId;
    var recipe = lastDisplayedRecipes && lastDisplayedRecipes.find(function (r) { return r.id === recipeId; });
    var titleEl = document.getElementById('recipe-actions-modal-title');
    if (titleEl) titleEl.textContent = recipe && recipe.productName ? recipe.productName : 'Recipe';
    var apprBtn = document.getElementById('recipe-action-approve-btn');
    if (apprBtn) {
        var apprSt = (recipe && typeof getEffectiveRecipeApprovalStatus === 'function')
            ? getEffectiveRecipeApprovalStatus(recipe) : '';
        var showAppr = !!(recipe && apprSt === 'pending' && typeof userCanApproveByQaRule === 'function' && userCanApproveByQaRule());
        apprBtn.style.display = showAppr ? '' : 'none';
    }
    var editBtn = document.getElementById('recipe-action-edit-btn');
    var disableBtn = document.getElementById('recipe-action-disable-btn') ||
        document.getElementById('recipe-action-delete-btn');
    var loadBtn = document.getElementById('recipe-action-load-btn');
    if (recipeListLoadOnly) {
        if (editBtn) editBtn.style.display = 'none';
        if (disableBtn) disableBtn.style.display = 'none';
        if (loadBtn) loadBtn.style.display = '';
    } else {
        // Manage Recipe: Edit / Disable / Approve only — no Load (use Load Recipe for that).
        if (editBtn) editBtn.style.display = '';
        if (disableBtn) disableBtn.style.display = '';
        if (loadBtn) loadBtn.style.display = 'none';
    }
    var overlay = document.getElementById('recipe-actions-modal-overlay');
    if (overlay) overlay.style.display = 'flex';
}

function closeRecipeActionsModal() {
    window._recipeActionsId = null;
    var overlay = document.getElementById('recipe-actions-modal-overlay');
    if (overlay) overlay.style.display = 'none';
}

function confirmRecipeAction(action) {
    var id = window._recipeActionsId;
    closeRecipeActionsModal();
    if (id == null) return;
    if (action === 'edit') {
        editRecipe(id);
    } else if (action === 'disable' || action === 'delete') {
        disableRecipe(id);
    } else if (action === 'load') {
        loadRecipeById(id);
    } else if (action === 'approve') {
        openRecipeApproveModal(id);
    }
}

function openRecipeApproveModal(recipeId) {
    window._recipeApproveId = recipeId;
    var ta = document.getElementById('recipe-approve-remarks');
    if (ta) ta.value = '';
    var overlay = document.getElementById('recipe-approve-overlay');
    if (overlay) overlay.style.display = 'flex';
}

function closeRecipeApproveModal() {
    window._recipeApproveId = null;
    var overlay = document.getElementById('recipe-approve-overlay');
    if (overlay) overlay.style.display = 'none';
}

function submitRecipeApprove() {
    var id = window._recipeApproveId;
    if (id == null) return;
    var ta = document.getElementById('recipe-approve-remarks');
    var remarks = ta ? ta.value.trim() : '';
    var name = (window.currentUser && (window.currentUser.name || window.currentUser.username))
        ? (window.currentUser.name || window.currentUser.username) : '';
    var openModal = (typeof openApprovalVerifyModal === 'function')
        ? openApprovalVerifyModal(_approvalVerifyModalOptionsForRecipe())
        : Promise.resolve(null);
    openModal.then(function (token) {
        if (!token) return;
        return apiRequest('/api/data/recipes/' + id + '/approve', {
            method: 'POST',
            headers: { 'X-Approval-Verify-Token': token },
            body: { remarks: remarks, approverName: name }
        }).then(function (data) {
            closeRecipeApproveModal();
            if (data && data.ok) {
                if (typeof showAppModal === 'function') {
                    showAppModal('Recipe approved.', 'Recipes');
                } else {
                    kioskAlert('Recipe approved.');
                }
                displayRecipeList();
            } else if (typeof showAppModal === 'function') {
                showAppModal((data && data.error) ? String(data.error) : 'Approval failed.', 'Recipes');
            }
        });
    }).catch(function (err) {
        if (typeof showAppModal === 'function') {
            showAppModal('Approval failed: ' + (err && err.message ? err.message : 'Error'), 'Recipes');
        }
    });
}

// Load recipe by ID - show batch number popup first; keep "Loading..." visible at least 3s for feedback
var LOAD_RECIPE_MIN_LOADING_MS = 3000;

function _hideLoadingAfterMinDuration(loadStartMs, thenShowBatch) {
    var elapsed = Date.now() - loadStartMs;
    var remain = Math.max(0, LOAD_RECIPE_MIN_LOADING_MS - elapsed);
    setTimeout(function () {
        hideLoadingModal();
        if (typeof thenShowBatch === 'function') thenShowBatch();
    }, remain);
}

async function loadRecipeById(recipeId) {
    var loadStart = Date.now();
    showLoadingModal('Loading...');
    var cached = lastDisplayedRecipes && lastDisplayedRecipes.find(function (r) { return r.id === recipeId; });
    if (cached) {
        pendingRecipeToLoad = cached;
        _hideLoadingAfterMinDuration(loadStart, showBatchNumberModal);
        return;
    }
    try {
        var result = await apiRequest('/api/data/recipes/' + recipeId);
        var recipe = result.recipe;

        if (!recipe) {
            _hideLoadingAfterMinDuration(loadStart, function () { kioskAlert('Recipe not found!'); });
            return;
        }

        pendingRecipeToLoad = recipe;
        _hideLoadingAfterMinDuration(loadStart, showBatchNumberModal);
    } catch (e) {
        console.error('Failed to load recipe:', e);
        _hideLoadingAfterMinDuration(loadStart, function () {
            kioskAlert('Failed to load recipe: ' + (e.message || 'Unknown error'));
        });
    }
}

// Show batch number modal
function showBatchNumberModal() {
    const modal = document.getElementById('batch-number-modal');
    const batchInput = document.getElementById('load-recipe-batch-input');
    const batchSizeInput = document.getElementById('load-recipe-batch-size-input');
    const arInput = document.getElementById('load-recipe-analysis-no');
    
    if (modal) {
        // Always clear run-specific fields when modal appears (same as leaktest)
        if (batchInput) batchInput.value = '';
        if (batchSizeInput) batchSizeInput.value = '';
        if (arInput) arInput.value = '';
        modal.style.display = 'flex';
        // Focus on input after modal is shown
        setTimeout(() => {
            if (batchInput) {
                batchInput.focus();
                batchInput.select(); // Select any existing text for easy replacement
            }
        }, 100);
    }
}

// Close batch number modal
function closeBatchNumberModal() {
    const modal = document.getElementById('batch-number-modal');
    if (modal) modal.style.display = 'none';
    const batchInput = document.getElementById('load-recipe-batch-input');
    const batchSizeInput = document.getElementById('load-recipe-batch-size-input');
    const arInput = document.getElementById('load-recipe-analysis-no');
    if (batchInput) batchInput.value = '';
    if (batchSizeInput) batchSizeInput.value = '';
    if (arInput) arInput.value = '';
    pendingRecipeToLoad = null;
}

// Confirm batch number and load recipe
function confirmBatchNumberAndLoad() {
    const batchInput = document.getElementById('load-recipe-batch-input');
    const batchSizeInput = document.getElementById('load-recipe-batch-size-input');
    const arInput = document.getElementById('load-recipe-analysis-no');
    
    if (!batchInput || !batchInput.value.trim()) {
        kioskAlert('Please enter a batch number');
        if (batchInput) batchInput.focus();
        return;
    }
    
    if (!pendingRecipeToLoad) {
        kioskAlert('No recipe to load');
        closeBatchNumberModal();
        return;
    }
    if (typeof getEffectiveRecipeApprovalStatus === 'function' &&
        getEffectiveRecipeApprovalStatus(pendingRecipeToLoad) === 'pending') {
        if (typeof showAppModal === 'function') {
            showAppModal('This recipe is pending QA approval and cannot be loaded for testing.', 'Load Recipe');
        } else {
            kioskAlert('This recipe is pending QA approval and cannot be loaded for testing.');
        }
        return;
    }
    
    // Update recipe with batch + optional Analysis Report No. (leaktest mapping)
    const batchNumber = batchInput.value.trim();
    const batchSizeRaw = batchSizeInput ? String(batchSizeInput.value || '').trim() : '';
    let batchSize = null;
    if (batchSizeRaw !== '') {
        batchSize = parseInt(batchSizeRaw, 10);
        if (isNaN(batchSize) || batchSize < 1) {
            kioskAlert('Batch size must be a whole number of 1 or more, or leave blank.');
            if (batchSizeInput) batchSizeInput.focus();
            return;
        }
    }
    const analysisReportNo = arInput ? String(arInput.value || '').trim() : '';
    const recipeToLoad = { ...pendingRecipeToLoad };
    recipeToLoad.batchNumber = batchNumber;
    recipeToLoad.batchSize = batchSize;
    recipeToLoad.analysisReportNo = analysisReportNo;
    
    closeBatchNumberModal();
    // Safety: ensure we still mark this run as load-recipe before backoff/test begins.
    currentTest = 'load-recipe';
    lastTestRunRecipe = recipeToLoad;
    loadRecipeRunPending = true;
    showBackoffModal();
}

// Weight entry modal (manual input during test run)
var pendingWeightEntryResolve = null;
function showWeightEntryModal() {
    return new Promise(function (resolve) {
        pendingWeightEntryResolve = resolve;
        var modal = document.getElementById('weight-entry-modal');
        var input = document.getElementById('weight-entry-modal-input');
        var promptEl = document.getElementById('weight-entry-modal-prompt');
        var wu = (lastTestRunRecipe && lastTestRunRecipe.weightUnit) ? lastTestRunRecipe.weightUnit : 'gm';
        if (promptEl) promptEl.textContent = 'Enter the measured value of the tablet in the weighing scale (' + wu + '):';
        if (input) input.placeholder = 'Enter weight in ' + wu;
        if (modal && input) {
            input.value = '';
            modal.style.display = 'flex';
            setTimeout(function () { input.focus(); }, 100);
        } else {
            if (pendingWeightEntryResolve) pendingWeightEntryResolve(null);
            pendingWeightEntryResolve = null;
        }
    });
}
function closeWeightEntryModal() {
    var modal = document.getElementById('weight-entry-modal');
    if (modal) modal.style.display = 'none';
    if (pendingWeightEntryResolve) {
        pendingWeightEntryResolve(null);
        pendingWeightEntryResolve = null;
    }
}
function onWeightEntryCancelClick() {
    showModal(
        'Do you want to abort the test?',
        'If you abort, the current test run will stop and a partial report may be saved.',
        function (confirmed) {
            if (confirmed) closeWeightEntryModal();
        },
        true,
        true,
        'Abort',
        'No'
    );
}
function confirmWeightEntryModal() {
    var input = document.getElementById('weight-entry-modal-input');
    if (!input) return;
    var raw = (input.value || '').trim();
    if (!raw) {
        kioskAlert('Please enter a valid measured value (grams)');
        if (input) input.focus();
        return;
    }
    var val = parseFloat(raw);
    if (isNaN(val) || val < 0) {
        kioskAlert('Please enter a valid measured value (grams)');
        if (input) input.focus();
        return;
    }
    var modal = document.getElementById('weight-entry-modal');
    if (modal) modal.style.display = 'none';
    if (pendingWeightEntryResolve) {
        pendingWeightEntryResolve(val);
        pendingWeightEntryResolve = null;
    }
}

// Edit Recipe (Triggered by Edit button)
async function editRecipe(recipeId) {
    const recipes = await getRecipes();
    const recipe = recipes.find(r => r.id === recipeId);

    if (!recipe) {
        kioskAlert('Recipe not found!');
        return;
    }

    editingRecipeId = recipeId;
    currentTest = 'create-recipe';
    if (typeof window !== 'undefined') window.currentTest = 'create-recipe';
    currentShape = recipe.shape || currentShape;
    customShapeName = recipe.customShapeName || '';
    if (currentShape === 'other') {
        otherShapeParams = Object.keys(recipe.parameters || {});
        var nameEl = document.getElementById('other-shape-name');
        if (nameEl) nameEl.value = customShapeName;
        Object.keys(OTHER_PARAM_IDS).forEach(function (label) {
            var el = document.getElementById(OTHER_PARAM_IDS[label]);
            if (el) el.checked = !!((recipe.parameters || {})[label] != null);
        });
        setOtherShapeSectionVisible(true);
    } else {
        otherShapeParams = [];
        setOtherShapeSectionVisible(false);
    }
    goToPage('quick-test');

    // Populate fields and show step 1 (same as create: one page with Save)
    setTimeout(() => {
        const step1El = document.getElementById('form-step-1');
        const step2El = document.getElementById('form-step-2');
        if (step1El) step1El.style.display = 'grid';
        if (step2El) step2El.style.display = 'none';

        const titleEl = document.querySelector('#page-quick-test .section-title');
        if (titleEl) titleEl.textContent = 'Edit Recipe';
        const step1Btn = document.querySelector('#form-step-1 .btn-primary');
        if (step1Btn) step1Btn.textContent = 'Save';

        updateShapeInputs();

        // Populate Product Name (first input in form)
        const productNameInput = document.getElementById('recipe-product-name');
        if (productNameInput) productNameInput.value = recipe.productName || '';

        // Populate Batch, optional A.R., and Sample Size
        const batchNumberInput = document.getElementById('recipe-batch-number');
        const batchSizeInput = document.getElementById('recipe-batch-size');
        const arInput = document.getElementById('recipe-analysis-report-no');
        const sampleSizeInput = document.getElementById('sample-size');
        if (batchNumberInput) batchNumberInput.value = recipe.batchNumber || '';
        if (batchSizeInput) batchSizeInput.value = (recipe.batchSize != null && recipe.batchSize !== '') ? recipe.batchSize : '';
        if (arInput) arInput.value = recipe.analysisReportNo || '';
        if (sampleSizeInput) sampleSizeInput.value = recipe.sampleSize || 10;

        // Populate parameters and parameter samples
        const labelToSamplesId = { Thickness: 'param-samples-thickness', Diameter: 'param-samples-diameter', Width: 'param-samples-width', Length: 'param-samples-length', Hardness: 'param-samples-hardness', Weight: 'param-samples-weight' };
        const paramItems = document.querySelectorAll('.parameter-item');
        paramItems.forEach((item) => {
            const checkbox = item.querySelector('input[type="checkbox"]');
            const input = item.querySelector('.param-value');
            const label = item.querySelector('.checkbox-label span')?.textContent || '';

            if (recipe.parameters && recipe.parameters[label] !== undefined) {
                if (checkbox) checkbox.checked = true;
                if (input) input.value = recipe.parameters[label] || '';
                const samplesId = labelToSamplesId[label];
                if (samplesId) {
                    const samplesEl = document.getElementById(samplesId);
                    const ps = recipe.parameterSamples || {};
                    if (samplesEl) samplesEl.value = ps[label] !== undefined ? ps[label] : (recipe.sampleSize || 10);
                }
            } else {
                if (checkbox) checkbox.checked = false;
                if (input) input.value = '';
            }
        });

        if (recipe.parameterTolerances) paramTolerances = { ...recipe.parameterTolerances };

        // Set unit
        const unitSelect = document.getElementById('unit-selector');
        if (unitSelect && recipe.unit) {
            unitSelect.value = recipe.unit;
            // Handle custom unit if needed
            toggleUnitInput(); // if we had this helper
            if (recipe.unit !== 'Newton (N)' && recipe.unit !== 'KGF' && recipe.unit !== 'Strong Cobb (SC)') {
                unitSelect.value = 'User Defined';
                toggleUnitInput();
                const customInput = document.getElementById('custom-unit-input');
                if (customInput) customInput.value = recipe.unit;
                // Restore conversion factor if it exists
                if (recipe.conversionFactor !== undefined && recipe.conversionFactor !== null) {
                    customUnitConversionFactor = recipe.conversionFactor;
                    const conversionFactorInput = document.getElementById('conversion-factor-input');
                    if (conversionFactorInput) conversionFactorInput.value = String(recipe.conversionFactor);
                    // Update display
                    updateConversionFactorDisplay(recipe.unit, recipe.conversionFactor);
                }
            }
        }
        const distanceUnitSel = document.getElementById('distance-unit-selector');
        if (distanceUnitSel && recipe.distanceUnit) distanceUnitSel.value = recipe.distanceUnit;
        const weightUnitSel = document.getElementById('weight-unit-selector');
        if (weightUnitSel && recipe.weightUnit) weightUnitSel.value = recipe.weightUnit;
    }, 200);
}

// ===== TEST RUN LOGIC =====
var testRunActive = false;
var testRunPaused = false;
var testRunAborted = false;
var testRunCurrentSample = 0;
var testRunTotalSamples = 10;
var testRunManualWaitingForStart = false;
var testRunManualContinueResolve = null;
var backoffAbortHandled = false;
/** True when STOP / sample-failure already saved the aborted report (skip loop-end second save). */
var userAbortReportHandled = false;
/** Monotonic id so only the latest openReportPreview may navigate / hide overlay. */
var _openReportPreviewGen = 0;
/** One report save per test run (abort + loop-end must not both POST). */
var _testRunReportSaved = false;

function claimTestRunReportSave() {
    if (_testRunReportSaved) return false;
    _testRunReportSaved = true;
    return true;
}

function resetTestRunReportSaveGate() {
    _testRunReportSaved = false;
}

function clearHardnessTestRunCheckpoint() {
    stopHardnessCheckpointHeartbeat();
    _hardnessStableStartIso = null;
    var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
    var req = (typeof apiRequest === 'function')
        ? apiRequest(base + '/api/data/test-run/checkpoint', { method: 'DELETE' })
        : fetch(base + '/api/data/test-run/checkpoint', { method: 'DELETE' });
    Promise.resolve(req).catch(function () {});
}

function stopHardnessCheckpointHeartbeat() {
    if (_hardnessCheckpointTimer) {
        clearInterval(_hardnessCheckpointTimer);
        _hardnessCheckpointTimer = null;
    }
}

function startHardnessCheckpointHeartbeat() {
    stopHardnessCheckpointHeartbeat();
    _hardnessCheckpointTimer = setInterval(function () {
        if (typeof testRunActive !== 'undefined' && testRunActive && typeof putHardnessTestRunCheckpoint === 'function') {
            putHardnessTestRunCheckpoint('running');
        }
    }, 1000);
}

function _checkpointMeasurementStats(meas) {
    var stats = {};
    var keys = ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'];
    keys.forEach(function (key) {
        if (meas && meas[key] && meas[key].length > 0 && typeof computeParamStatistics === 'function') {
            stats[key] = computeParamStatistics(meas[key]);
        }
    });
    return stats;
}

function _checkpointMaxMeasurementCount(meas) {
    var maxLen = 0;
    ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'].forEach(function (key) {
        if (meas && meas[key] && meas[key].length > maxLen) maxLen = meas[key].length;
    });
    return maxLen;
}

function putHardnessTestRunCheckpoint(phase, extra) {
    try {
        var r = lastTestRunRecipe || {};
        var meas = lastTestRunMeasurements || {
            Thickness: [], Diameter: [], Width: [], Length: [], Hardness: [], Weight: []
        };
        var stats = _checkpointMeasurementStats(meas);
        var maxMeasLen = _checkpointMaxMeasurementCount(meas);
        var sampleSize = maxMeasLen > 0
            ? maxMeasLen
            : (parseInt(r.sampleSize, 10) || 0);
        // Stable start from Start-send — never refresh on heartbeat syncs.
        if (!_hardnessStableStartIso && typeof testRunStartTime !== 'undefined' && testRunStartTime) {
            _hardnessStableStartIso = new Date(testRunStartTime).toISOString();
        }
        var startIso = _hardnessStableStartIso || undefined;
        var nowIso = new Date().toISOString();
        var durationSeconds = (typeof testRunStartTime !== 'undefined' && testRunStartTime)
            ? Math.max(0, Math.floor((Date.now() - testRunStartTime) / 1000))
            : undefined;
        var payload = Object.assign({
            type: 'test',
            name: (r.productName || r.name || 'Test') + ' - ' + (r.batchNumber || r.batch || 'N/A'),
            productName: (r.productName || r.name) || '',
            recipeId: r.id,
            batchNumber: r.batchNumber || r.batch,
            analysisReportNo: r.analysisReportNo || null,
            shape: r.shape,
            parameters: r.parameters,
            parameterSamples: r.parameterSamples || {},
            parameterTolerances: r.parameterTolerances || {},
            unit: r.unit,
            conversionFactor: r.conversionFactor,
            distanceUnit: r.distanceUnit,
            weightUnit: r.weightUnit,
            mode: r.mode || 'auto',
            sampleSize: sampleSize,
            recipe: r,
            measurements: meas,
            statistics: stats,
            status: (phase === 'awaiting-approval') ? 'pending' : 'running',
            isQuickTest: (typeof currentTest !== 'undefined' && currentTest === 'quick'),
            testStartTime: startIso,
            testEndTime: nowIso,
            durationSeconds: durationSeconds,
            testData: {
                status: (phase === 'awaiting-approval') ? 'pending' : 'running',
                measurements: meas,
                statistics: stats,
                sampleSize: sampleSize,
                productName: (r.productName || r.name) || '',
                batchNumber: r.batchNumber || r.batch,
            analysisReportNo: r.analysisReportNo || null,
                shape: r.shape,
                parameters: r.parameters,
                parameterSamples: r.parameterSamples || {},
                parameterTolerances: r.parameterTolerances || {},
                unit: r.unit,
                distanceUnit: r.distanceUnit,
                weightUnit: r.weightUnit,
                mode: r.mode || 'auto',
                recipe: r,
                isQuickTest: (typeof currentTest !== 'undefined' && currentTest === 'quick'),
                testStartTime: startIso,
                testEndTime: nowIso,
                durationSeconds: durationSeconds
            },
            _checkpointAt: nowIso,
            _checkpointPhase: phase || 'running'
        }, extra || {});
        if (typeof stampOperatorOnTestReportPayload === 'function') {
            stampOperatorOnTestReportPayload(payload);
        }
        var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
        var req = (typeof apiRequest === 'function')
            ? apiRequest(base + '/api/data/test-run/checkpoint', { method: 'PUT', body: payload })
            : fetch(base + '/api/data/test-run/checkpoint', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
        return Promise.resolve(req).catch(function () { return null; });
    } catch (e) {
        return Promise.resolve(null);
    }
}

function handleTestReportSaveFailure(err) {
    console.error('Failed to save test report:', err);
    if (typeof clearTestRunDisplay === 'function') clearTestRunDisplay();
    var msg = (err && err.message) ? String(err.message) : 'Failed to save test report.';
    if (/permission|forbidden/i.test(msg)) {
        msg = 'Test report was not saved: your profile needs the Test access permission card.';
    }
    if (typeof showAppModal === 'function') showAppModal(msg, 'Test Report');
    else kioskAlert(msg);
    if (typeof userCanViewReports === 'function' && userCanViewReports() && typeof goToPage === 'function') {
        goToPage('reports');
    } else if (typeof goToPage === 'function') {
        goToPage('home');
    }
}

function handleTestReportSavedNavigation(reportId) {
    try {
        if (reportId != null) {
            putHardnessTestRunCheckpoint('awaiting-approval', { _pendingReportId: reportId });
        } else {
            clearHardnessTestRunCheckpoint();
        }
        if (typeof finishTestRunReportSaved === 'function') {
            finishTestRunReportSaved(reportId);
        } else if (reportId && typeof openReportPreview === 'function') {
            openReportPreview(reportId, { setGate: true });
        } else if (typeof goToPage === 'function') {
            goToPage('reports');
        }
    } catch (e) {
        console.error('Post-test navigation failed:', e);
        if (reportId && typeof openReportPreview === 'function') {
            openReportPreview(reportId, { setGate: true });
        }
    }
}

function startTestRun(recipe) {
    console.log("Starting test run for:", recipe);
    if (typeof userCanRunHardwareTests === 'function' && !userCanRunHardwareTests()) {
        var denyMsg = 'Your profile does not have Test access. Assign the Test access permission card, then log in again.';
        if (typeof showAppModal === 'function') showAppModal(denyMsg, 'Permission');
        else kioskAlert(denyMsg);
        return;
    }
    if (recipe && recipe.parameters) {
        recipe.parameters = normalizeRecipeParameters(recipe.parameters);
    }
    lastTestRunRecipe = recipe;
    testRunActive = false;
    unlockNavigation();
    testRunPaused = false;
    testRunAborted = false;
    userAbortReportHandled = false;
    backoffAbortHandled = false;
    resetTestRunReportSaveGate();
    testRunManualWaitingForStart = false;
    testRunManualContinueResolve = null;
    goToPage('test-run');

    // Basic helpers
    const setText = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.textContent = value;
    };

    // Use only parameters explicitly selected in recipe (do NOT merge from tolerances)
    const rawParams = recipe.parameters || {};
    const canonicalKeys = ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'];
    const params = {};
    canonicalKeys.forEach(function (key) {
        var val = rawParams[key] ?? rawParams[Object.keys(rawParams).find(function (k) { return (k || '').toLowerCase() === key.toLowerCase(); })];
        if (val != null || val === '') {
            params[key] = val;
        }
    });
    Object.keys(rawParams).forEach(function (k) {
        var c = canonicalKeys.find(function (c) { return (c || '').toLowerCase() === (k || '').toLowerCase(); });
        if (c && !(c in params)) {
            var v = rawParams[k];
            params[c] = (v != null || v === '') ? v : '';
        }
    });
    recipe.parameters = params;

    // Update Header / Product Info
    const productName = recipe.productName || 'Unknown';
    setText('run-product-name', productName);
    setText('run-batch-no', recipe.batchNumber || recipe.batch || recipe.batchNo || '--');
    // Optional Analysis Report No. (leaktest mapping) — hide when empty
    var arNo = (typeof resolveAnalysisReportNo === 'function')
        ? resolveAnalysisReportNo(recipe, null)
        : String(recipe.analysisReportNo || '').trim();
    var arEl = document.getElementById('run-analysis-no');
    var arLabel = document.getElementById('run-analysis-no-label');
    var arSep = document.getElementById('run-analysis-no-sep');
    if (arEl) {
        arEl.textContent = arNo || '--';
        arEl.style.display = arNo ? '' : 'none';
    }
    if (arLabel) arLabel.style.display = arNo ? '' : 'none';
    if (arSep) arSep.style.display = arNo ? '' : 'none';

    // Reset control buttons
    const btnAction = document.getElementById('btn-test-start-abort');

    if (btnAction) {
        btnAction.className = 'btn-ctrl start header-btn';
        btnAction.innerHTML = '<div class="ctrl-icon">▶</div><span>START</span>';
        btnAction.dataset.state = 'start';
        btnAction.classList.remove('danger');
    }

    // === Top metric cards (shape-specific layout) ===
    const shape = (recipe.shape || currentShape || 'round').toLowerCase();

    // Show/hide cards based on selected parameters in recipe
    const thicknessCard = document.querySelector('#page-test-run .metric-card.card-thickness');
    const diaCard = document.querySelector('#page-test-run .metric-card.card-lengthdia');
    const widthCard = document.querySelector('#page-test-run .run-card-oblong-only');
    const hardnessCard = document.querySelector('#page-test-run .metric-card.card-hardness');
    const weightCard = document.querySelector('#page-test-run .metric-card.card-weight');

    if (thicknessCard) thicknessCard.style.display = ('Thickness' in params) ? 'flex' : 'none';
    if (diaCard) diaCard.style.display = (('Diameter' in params) || ('Length' in params)) ? 'flex' : 'none';
    if (widthCard) widthCard.style.display = (('Width' in params) && (shape === 'oblong' || shape === 'other')) ? 'flex' : 'none';
    if (hardnessCard) hardnessCard.style.display = ('Hardness' in params) ? 'flex' : 'none';
    if (weightCard) weightCard.style.display = ('Weight' in params) ? 'flex' : 'none';

    var diaLengthLabelText = 'Diameter';
    var diaLengthVal = params.Diameter;
    if (shape === 'oblong') {
        diaLengthLabelText = 'Length';
        diaLengthVal = params.Length;
    } else if (shape === 'other') {
        if ('Diameter' in params) {
            diaLengthLabelText = 'Diameter';
            diaLengthVal = params.Diameter;
        } else if ('Length' in params) {
            diaLengthLabelText = 'Length';
            diaLengthVal = params.Length;
        }
    }
    const diaLengthLabel = document.getElementById('run-dia-length-label');
    if (diaLengthLabel) {
        diaLengthLabel.textContent = diaLengthLabelText;
    }
    setText('run-lengthdia-val', (diaLengthVal != null && diaLengthVal !== '') ? (function(){ var n = Number(diaLengthVal); return (isNaN(n) || n <= 0) ? '0.00' : n.toFixed(2); }()) : '--');
    setText('run-thickness-val', (params.Thickness != null && params.Thickness !== '') ? (function(){ var n = Number(params.Thickness); return (isNaN(n) || n <= 0) ? '0.00' : n.toFixed(2); }()) : '--');
    setText('run-width-val', (params.Width != null && params.Width !== '') ? (function(){ var n = Number(params.Width); return (isNaN(n) || n <= 0) ? '0.00' : n.toFixed(2); }()) : '--');
    setText('run-weight-val', params.Weight || '--');
    var runWeightUnitEl = document.getElementById('run-weight-unit');
    if (runWeightUnitEl) runWeightUnitEl.textContent = recipe.weightUnit || 'gm';

    // Shape text and icon
    setText('run-shape-val', formatShapeDisplay(shape, recipe.customShapeName));
    const shapeIconRound = document.getElementById('run-shape-icon-round');
    const shapeIconOblong = document.getElementById('run-shape-icon-oblong');
    if (shapeIconRound && shapeIconOblong) {
        shapeIconRound.style.display = shape === 'round' ? '' : 'none';
        shapeIconOblong.style.display = shape === 'oblong' ? '' : 'none';
    }

    // Unit for hardness card (measurement unit strip removed)
    const fullUnit = recipe.unit || 'Newton (N)';
    const unitLower = fullUnit.toLowerCase();
    let unitShort = 'N';
    if (unitLower.includes('kgf')) unitShort = 'KGF';
    else if (unitLower.includes('strong') || unitLower.includes('cobb')) unitShort = 'SC';
    else if (!unitLower.includes('newton')) unitShort = fullUnit;

    const distanceUnit = recipe.distanceUnit || 'mm';
    setText('run-thickness-unit', distanceUnit);
    setText('run-lengthdia-unit', distanceUnit);
    setText('run-width-unit', distanceUnit);

    // Hardness target card (e.g. "1 N")
    const hardnessTargetVal = params.Hardness && params.Hardness !== ''
        ? `${params.Hardness} ${unitShort}`
        : `-- ${unitShort}`;
    setText('run-hardness-target', hardnessTargetVal);

    // Sample progress in product info bar
    const sampleSize = typeof getEffectiveMaxSample === 'function'
        ? getEffectiveMaxSample(recipe)
        : (parseInt(recipe.sampleSize) || 10);
    updateTestRunSampleProgress(0, sampleSize);

    updateTestRunParamCardsState(1, recipe);
    initTestRunResultsTable(recipe);
}

function getTestRunTableColumns(recipe) {
    var shape = ((recipe && recipe.shape) || 'round').toLowerCase();
    var params = (recipe && recipe.parameters) || {};
    var order = shape === 'other'
        ? ['Thickness', 'Diameter', 'Length', 'Width', 'Weight', 'Hardness']
        : (shape === 'oblong'
            ? ['Thickness', 'Width', 'Weight', 'Length', 'Hardness']
            : ['Thickness', 'Diameter', 'Weight', 'Hardness']);
    return order.filter(function (p) {
        return Object.keys(params).some(function (k) {
            return (k || '').toLowerCase() === p.toLowerCase();
        });
    });
}

function initTestRunResultsTable(recipe) {
    var head = document.getElementById('test-run-results-head');
    var body = document.getElementById('test-run-results-body');
    if (!head || !body) return;
    var cols = getTestRunTableColumns(recipe);
    window._testRunTableCols = cols;
    head.innerHTML = '<tr><th>S.No</th>' + cols.map(function (c) {
        return '<th>' + c + '</th>';
    }).join('') + '</tr>';
    var sampleSize = typeof getEffectiveMaxSample === 'function'
        ? getEffectiveMaxSample(recipe)
        : (parseInt(recipe.sampleSize, 10) || 10);
    var rows = '';
    for (var i = 1; i <= sampleSize; i++) {
        rows += '<tr data-sample="' + i + '"><td>' + String(i).padStart(2, '0') + '</td>';
        cols.forEach(function () { rows += '<td>--</td>'; });
        rows += '</tr>';
    }
    body.innerHTML = rows;
    setTestRunResultsActiveRow(1);
}

function setTestRunResultsActiveRow(sampleIndex) {
    var body = document.getElementById('test-run-results-body');
    if (!body) return;
    body.querySelectorAll('tr[data-sample]').forEach(function (tr) {
        var idx = parseInt(tr.getAttribute('data-sample'), 10);
        tr.classList.toggle('active-row', idx === sampleIndex);
    });
}

function formatTestRunTableCell(val) {
    if (val == null || val === '') return '--';
    if (val === 'OL' || (typeof val === 'string' && val.toUpperCase() === 'OL')) return 'OL';
    var n = typeof val === 'number' ? val : parseFloat(val);
    if (isNaN(n)) return String(val);
    return n.toFixed(2);
}

function updateTestRunResultsTable(sampleIndex, paramName, value, recipe) {
    var body = document.getElementById('test-run-results-body');
    if (!body || sampleIndex == null) return;
    var cols = window._testRunTableCols || getTestRunTableColumns(recipe || lastTestRunRecipe || {});
    var row = body.querySelector('tr[data-sample="' + sampleIndex + '"]');
    if (!row) return;
    var colIdx = cols.findIndex(function (c) {
        return (c || '').toLowerCase() === (paramName || '').toLowerCase();
    });
    if (colIdx < 0) return;
    var cell = row.children[colIdx + 1];
    if (cell) cell.textContent = formatTestRunTableCell(value);
}

function applyTestRunLiveHardwareLine(line) {
    if (!testRunActive || !lastTestRunRecipe) return;
    var recipe = lastTestRunRecipe;
    var param = window._testRunLiveParam;
    var fullUnit = recipe.unit || 'Newton (N)';
    var conversionFactor = recipe.conversionFactor != null ? parseFloat(recipe.conversionFactor) : null;
    var unitShort = 'N';
    var lower = String(fullUnit).toLowerCase();
    if (lower.indexOf('kgf') !== -1) unitShort = 'KGF';
    else if (lower.indexOf('strong') !== -1 || lower.indexOf('cobb') !== -1) unitShort = 'SC';

    var hardMatch = String(line).match(/D,HARD,([\d.]+)(?:,(MAX|BROK))?\s*\*/i);
    if (hardMatch && (!param || param === 'Hardness')) {
        var rawN = parseFloat(hardMatch[1]);
        var el = document.getElementById('run-hardness-target');
        if (el) {
            if (rawN > 500) el.textContent = 'OL ' + unitShort;
            else {
                var hv = hardnessNewtonToUserUnit(rawN, fullUnit, conversionFactor);
                el.textContent = (typeof hv === 'number' ? hv.toFixed(2) : String(hv)) + ' ' + unitShort;
            }
        }
        return;
    }

    var dimMatch = String(line).match(/D,DIM,(-?[\d.]+)\*/i);
    if (dimMatch && param && param !== 'Hardness' && param !== 'Weight') {
        var rawMm = parseFloat(dimMatch[1]);
        var parsedVal = (recipe.distanceUnit === 'inch') ? mmToInch(rawMm) : rawMm;
        var valId = param === 'Thickness' ? 'run-thickness-val'
            : (param === 'Width') ? 'run-width-val'
            : 'run-lengthdia-val';
        var elDim = document.getElementById(valId);
        if (elDim) {
            elDim.textContent = (typeof parsedVal === 'number' && !isNaN(parsedVal))
                ? parsedVal.toFixed(2)
                : '--';
        }
    }
}

function updateTestRunSampleProgress(currentIndex, totalSamples) {
    const el = document.getElementById('run-sample-progress') || document.getElementById('run-sample-count');
    const labelEl = document.getElementById('run-sample-label');
    if (!el) return;
    const total = parseInt(totalSamples) || 0;
    const current = parseInt(currentIndex) || 0;
    if (labelEl) {
        labelEl.textContent = (current > 0 && current <= total) ? 'Sample:' : 'Samples:';
    }
    if (total <= 0) {
        el.textContent = '--';
    } else if (current > 0 && current <= total) {
        el.textContent = current + ' / ' + total;
    } else {
        el.textContent = String(total);
    }
}

function updateTestRunParamCardsState(sampleIndex, recipe) {
    var paramsToMeasure = getParametersForSample(sampleIndex, recipe);
    var isActive = function (paramName) { return paramsToMeasure.indexOf(paramName) !== -1; };
    var cardParamMap = [
        { card: document.querySelector('#page-test-run .metric-card.card-thickness'), params: ['Thickness'] },
        { card: document.querySelector('#page-test-run .metric-card.card-width'), params: ['Width'] },
        { card: document.querySelector('#page-test-run .metric-card.card-weight'), params: ['Weight'] },
        { card: document.querySelector('#page-test-run .metric-card.card-lengthdia'), params: ['Diameter', 'Length'] },
        { card: document.querySelector('#page-test-run .metric-card.card-hardness'), params: ['Hardness'] }
    ];
    var params = recipe.parameters || {};
    var hasParam = function (p) {
        return Object.keys(params).some(function (k) { return (k || '').toLowerCase() === (p || '').toLowerCase(); });
    };
    cardParamMap.forEach(function (entry) {
        if (!entry.card) return;
        var active = entry.params.some(function (p) { return hasParam(p) && isActive(p); });
        if (active) {
            entry.card.classList.remove('param-completed');
        } else {
            entry.card.classList.add('param-completed');
        }
    });
}

// Clear all test-run display values when test ends (before navigating away)
function clearTestRunDisplay() {
    var ids = ['run-thickness-val', 'run-lengthdia-val', 'run-width-val', 'run-hardness-val', 'run-weight-val',
        'run-thickness-status', 'run-lengthdia-status', 'run-width-status', 'run-hardness-status', 'run-weight-status'];
    ids.forEach(function (id) {
        var el = document.getElementById(id);
        if (el) el.textContent = '--';
    });
    var sampleEl = document.getElementById('run-sample-progress') || document.getElementById('run-sample-count');
    if (sampleEl) sampleEl.textContent = '--';
    var sampleLabel = document.getElementById('run-sample-label');
    if (sampleLabel) sampleLabel.textContent = 'Samples:';
    var resultsBody = document.getElementById('test-run-results-body');
    if (resultsBody) resultsBody.innerHTML = '';
    var resultsHead = document.getElementById('test-run-results-head');
    if (resultsHead) resultsHead.innerHTML = '';
}

// Normalize parameter keys to capitalized (Thickness, Diameter, etc.) for consistent use
function normalizeRecipeParameters(parameters) {
    if (!parameters || typeof parameters !== 'object') return {};
    var canonical = { Thickness: 'Thickness', Diameter: 'Diameter', Width: 'Width', Length: 'Length', Hardness: 'Hardness', Weight: 'Weight' };
    var out = {};
    Object.keys(parameters).forEach(function (k) {
        var key = k;
        for (var c in canonical) {
            if (c.toLowerCase() === (k || '').toLowerCase()) { key = c; break; }
        }
        var v = parameters[k];
        if (v != null || v === '') out[key] = v;
    });
    return out;
}

function getOrderedParamsForTest(recipe) {
    var params = recipe.parameters || {};
    var ps = recipe.parameterSamples || {};
    var shape = (recipe.shape || 'round').toLowerCase();
    var order;
    if (shape === 'other') {
        order = ['Thickness', 'Diameter', 'Length', 'Width', 'Weight', 'Hardness'];
    } else if (shape === 'oblong') {
        order = ['Thickness', 'Width', 'Weight', 'Length', 'Hardness'];
    } else {
        order = ['Thickness', 'Diameter', 'Weight', 'Hardness'];
    }
    // Case-insensitive key match; selected parameters may intentionally have blank nominal values.
    return order.filter(function (p) {
        var key = Object.keys(params).find(function (k) { return (k || '').toLowerCase() === p.toLowerCase(); });
        var sampleKey = Object.keys(ps).find(function (k) { return (k || '').toLowerCase() === p.toLowerCase(); });
        if (key == null && sampleKey == null) return false;
        if (sampleKey == null) return true;
        return (parseInt(ps[sampleKey], 10) || 0) > 0;
    });
}

// Convert mm (ESP) to inch for display and storage when user selects inch
function mmToInch(mm) {
    if (mm == null || typeof mm !== 'number' || isNaN(mm)) return mm;
    return mm / 25.4;
}

// Convert hardness from Newtons (ESP) to user-selected unit for display and storage
function hardnessNewtonToUserUnit(valueN, unit, conversionFactor) {
    if (valueN == null || typeof valueN !== 'number' || isNaN(valueN)) return valueN;
    var u = (unit || '').toString().toLowerCase();
    if (u.includes('newton') || unit === 'Newton (N)') return valueN;
    if (u.includes('kgf')) return valueN / 9.80665;
    if (u.includes('strong') || u.includes('cobb') || u.includes('(sc)')) return valueN * 0.1428;  // 1 N = 0.1428 SC
    if (conversionFactor != null && typeof conversionFactor === 'number' && conversionFactor > 0) return valueN / conversionFactor;
    return valueN;
}

// Convert hardness value (in display unit) to Newton for range validation. Mirrors backend _hardness_to_newton.
function hardnessValueToNewton(value, unit, conversionFactor) {
    var v = parseFloat(value);
    if (isNaN(v)) return NaN;
    var u = (unit || '').toString().toLowerCase();
    if (u.includes('newton') || unit === 'Newton (N)') return v;
    if (u.includes('kgf') || u.includes('kilogram')) return v * 9.80665;
    if (u.includes('strong') || u.includes('cobb')) return v * (1 / 0.1428);  // SC to N: 1 N = 0.1428 SC
    if (conversionFactor != null && typeof conversionFactor === 'number' && conversionFactor > 0) return v * conversionFactor;
    return v;
}

// Compute per-parameter statistics (mean, max, min, range, std_dev, srel) from array of numbers
function computeParamStatistics(arr) {
    var valid = (arr || []).filter(function (x) { return x != null && !isNaN(parseFloat(x)); }).map(Number);
    if (valid.length === 0) return { count: 0, mean: null, max: null, min: null, range: null, std_dev: null, srel: null };
    var n = valid.length;
    var sum = valid.reduce(function (a, b) { return a + b; }, 0);
    var mean = sum / n;
    var maxVal = Math.max.apply(null, valid);
    var minVal = Math.min.apply(null, valid);
    var rangeVal = maxVal - minVal;
    var variance = n > 1 ? valid.reduce(function (acc, x) { return acc + (x - mean) * (x - mean); }, 0) / (n - 1) : 0;
    var stdDev = Math.sqrt(variance);
    var srel = mean !== 0 ? (stdDev / Math.abs(mean)) * 100 : 0;
    return {
        count: n,
        mean: Math.round(mean * 100) / 100,
        max: Math.round(maxVal * 100) / 100,
        min: Math.round(minVal * 100) / 100,
        range: Math.round(rangeVal * 100) / 100,
        std_dev: Math.round(stdDev * 100) / 100,
        srel: Math.round(srel * 100) / 100
    };
}

async function runHardnessTestLoop() {
    var recipe = lastTestRunRecipe;
    if (!recipe) return;
    var params = recipe.parameters || {};
    if (getParametersForSample(1, recipe).length === 0) {
        kioskAlert('No parameters selected. Please select at least one parameter with sample size > 0 in the recipe.');
        return;
    }
    var sampleSize = parseInt(recipe.sampleSize) || 10;
    var effectiveMaxSample = typeof getEffectiveMaxSample === 'function' ? getEffectiveMaxSample(recipe) : sampleSize;
    if (effectiveMaxSample < 1) effectiveMaxSample = sampleSize;
    var mode = recipe.mode || 'auto';
    var delaySeconds = 2; // Default delay
    if (mode === 'auto') {
        // Priority 1: recipe.delay (set from form/modal) - this is the source of truth
        if (recipe.delay !== undefined && recipe.delay !== null && recipe.delay !== '') {
            const d = parseInt(recipe.delay, 10);
            if (!isNaN(d) && d >= 2 && d <= 30) {
                delaySeconds = d;
            }
        }
        // Priority 2: hidden input field (fallback)
        if (delaySeconds === 2) {
            const delayEl = document.getElementById('recipe-delay');
            if (delayEl && delayEl.value) {
                const d = parseInt(delayEl.value, 10);
                if (!isNaN(d) && d >= 2 && d <= 30) delaySeconds = d;
            }
        }
        // Priority 3: lastSelectedDelay (cached value, fallback)
        if (delaySeconds === 2 && lastSelectedDelay != null && !isNaN(lastSelectedDelay)) {
            delaySeconds = Math.min(30, Math.max(2, parseInt(lastSelectedDelay, 10) || 2));
        }
    }
    if (delaySeconds < 2) delaySeconds = 2;
    if (delaySeconds > 30) delaySeconds = 30;
    var delayMs = delaySeconds * 1000;
    var fullUnit = recipe.unit || 'Newton (N)';
    var unitShort = 'N';
    if (typeof fullUnit === 'string') {
        var lower = fullUnit.toLowerCase();
        if (lower.includes('kgf')) unitShort = 'KGF';
        else if (lower.includes('strong') || lower.includes('cobb')) unitShort = 'SC';
    }
    var tolerances = recipe.parameterTolerances || {};
    var conversionFactor = recipe.conversionFactor != null ? parseFloat(recipe.conversionFactor) : null;
    lastTestRunMeasurements = { Thickness: [], Diameter: [], Width: [], Length: [], Hardness: [], Weight: [] };
    var measurements = lastTestRunMeasurements;
    var btnAction = document.getElementById('btn-test-start-abort');
    var setDimEl = function (id, val) {
        var el = document.getElementById(id);
        if (!el) return;
        if (val == null) { el.textContent = '--'; return; }
        var n = typeof val === 'number' ? val : parseFloat(val);
        el.textContent = (typeof n === 'number' && !isNaN(n) && n <= 0) ? '0.00' : (typeof val === 'number' ? val.toFixed(2) : (isNaN(n) ? '--' : n.toFixed(2)));
    };
    var setHardnessEl = function (val) {
        var el = document.getElementById('run-hardness-target');
        if (!el) return;
        if (val == null) { el.textContent = '-- ' + unitShort; return; }
        if (val === 'OL' || (typeof val === 'string' && val.toUpperCase() === 'OL')) { el.textContent = 'OL ' + unitShort; return; }
        el.textContent = (typeof val === 'number' ? val.toFixed(2) : String(val)) + ' ' + unitShort;
    };

    testRunTotalSamples = effectiveMaxSample;
    // START already stamps testRunStartTime; only set here if somehow missing.
    if (!testRunStartTime) testRunStartTime = Date.now();
    var firstEspCommandDone = false;
    var samplesAttempted = 0;

    for (var s = 1; s <= effectiveMaxSample; s++) {
        if (testRunAborted) break;

        var paramsToMeasure = getParametersForSample(s, recipe);
        if (!paramsToMeasure || paramsToMeasure.length === 0) {
            break;
        }

        samplesAttempted = s;
        testRunCurrentSample = s;
        updateTestRunSampleProgress(s, effectiveMaxSample);
        updateTestRunParamCardsState(s, recipe);
        setTestRunResultsActiveRow(s);
        setDimEl('run-thickness-val', null);
        setDimEl('run-lengthdia-val', null);
        setDimEl('run-width-val', null);
        setHardnessEl(null);
        var runWeightEl = document.getElementById('run-weight-val');
        if (runWeightEl) runWeightEl.textContent = '--';
        ['run-thickness-status', 'run-lengthdia-status', 'run-width-status', 'run-hardness-status', 'run-weight-status'].forEach(function (id) {
            var el = document.getElementById(id);
            if (el) { el.textContent = '--'; el.removeAttribute('data-status'); }
        });

        for (var pi = 0; pi < paramsToMeasure.length; pi++) {
            if (testRunAborted) break;
            var paramName = paramsToMeasure[pi];
            var isHardness = paramName === 'Hardness';
            window._testRunLiveParam = paramName;
            var toleranceConfig = getToleranceForParam(tolerances, paramName);
            var nominal = getParamNominalForTolerance(paramName, params, tolerances);

            try {
                var data;
                var response;
                var parsedVal = null;
                var isOL = false;
                if (paramName === 'Weight') {
                    var weightVal = await showWeightEntryModal();
                    if (weightVal == null || (typeof weightVal !== 'number' && isNaN(parseFloat(weightVal)))) {
                        testRunAborted = true;
                        break;
                    }
                    parsedVal = typeof weightVal === 'number' ? weightVal : parseFloat(weightVal);
                    if (measurements.Weight) measurements.Weight.push(parsedVal);
                    var runWeightEl = document.getElementById('run-weight-val');
                    if (runWeightEl) runWeightEl.textContent = typeof parsedVal === 'number' && !isNaN(parsedVal) ? parsedVal.toFixed(2) : String(parsedVal);
                    updateTestRunResultsTable(s, paramName, parsedVal, recipe);
                } else if (isHardness) {
                    if (testRunAborted) break;
                    data = await apiRequest('/api/hardware/test/hardness', { method: 'POST' });
                    firstEspCommandDone = true;
                    response = (data.response || '').trim();
                    var hardMatch = response.match(/D,HARD,([\d.]+)(?:,(MAX|BROK))?\s*\*/i);
                    if (hardMatch) {
                        var rawN = parseFloat(hardMatch[1]);
                        if (rawN > 500) {
                            isOL = true;
                            setHardnessEl('OL');
                            measurements.Hardness.push('OL');
                            updateTestRunResultsTable(s, paramName, 'OL', recipe);
                        } else {
                            parsedVal = hardnessNewtonToUserUnit(rawN, fullUnit, conversionFactor);
                            setHardnessEl(parsedVal);
                            if (parsedVal != null) measurements.Hardness.push(parsedVal);
                            updateTestRunResultsTable(s, paramName, parsedVal, recipe);
                        }
                    } else {
                        setHardnessEl(null);
                    }
                } else {
                    if (testRunAborted) break;
                    data = await apiRequest('/api/hardware/test/dimension', { method: 'POST' });
                    firstEspCommandDone = true;
                    response = (data.response || '').trim();
                    var dimMatch = response.match(/D,DIM,(-?[\d.]+)\*/i);
                    if (dimMatch) {
                        var rawMm = parseFloat(dimMatch[1]);
                        parsedVal = (recipe.distanceUnit === 'inch') ? mmToInch(rawMm) : rawMm;
                        if (measurements[paramName]) measurements[paramName].push(parsedVal);
                    }
                    if (paramName === 'Thickness') setDimEl('run-thickness-val', parsedVal);
                    else if (paramName === 'Diameter' || paramName === 'Length') setDimEl('run-lengthdia-val', parsedVal);
                    else if (paramName === 'Width') setDimEl('run-width-val', parsedVal);
                    if (parsedVal != null) updateTestRunResultsTable(s, paramName, parsedVal, recipe);
                }

                var isQuickTestRun = (typeof currentTest !== 'undefined' && currentTest === 'quick');
                var shouldCheckTolerance = parsedVal != null && toleranceConfig &&
                    typeof checkMeasurementAndShowFailureModalIfNeeded === 'function' &&
                    !isQuickTestRun && !isNaN(nominal);
                
                // Ensure Weight tolerance check happens - verify toleranceConfig exists
                if (paramName === 'Weight' && parsedVal != null && !toleranceConfig) {
                    console.warn('Weight tolerance config missing for parameter:', paramName);
                }
                
                if (shouldCheckTolerance) {
                    console.log('[DEBUG] Checking tolerance for', paramName, 'value:', parsedVal, 'nominal:', nominal, 'config:', toleranceConfig);
                    var tolResult = await new Promise(function (resolve) {
                        checkMeasurementAndShowFailureModalIfNeeded(
                            parsedVal,
                            nominal,
                            toleranceConfig,
                            function () { resolve('continue'); },
                            function () { resolve('end'); }
                        );
                    });
                    console.log('[DEBUG] Tolerance check result:', tolResult);
                    if (tolResult === 'end') {
                        testRunAborted = true;
                        break;
                    }
                }

                var statusId = (paramName === 'Thickness') ? 'run-thickness-status' : (paramName === 'Diameter' || paramName === 'Length') ? 'run-lengthdia-status' : (paramName === 'Width') ? 'run-width-status' : (paramName === 'Hardness') ? 'run-hardness-status' : (paramName === 'Weight') ? 'run-weight-status' : null;
                if (statusId) {
                    var statusEl = document.getElementById(statusId);
                    if (statusEl) {
                        var statusText = '--';
                        var dataStatus = '';
                        if (isOL) {
                            statusText = 'Fail';
                            dataStatus = 'fail';
                        } else if (parsedVal != null && typeof parsedVal === 'number' && !isNaN(parsedVal) && toleranceConfig) {
                            statusText = typeof getT1T2DisplayStatus === 'function' ? getT1T2DisplayStatus(parsedVal, nominal, toleranceConfig) : '--';
                            dataStatus = statusText === 'Pass' ? 'pass' : statusText === 'Fail' ? 'fail' : '';
                        }
                        statusEl.textContent = statusText;
                        if (dataStatus) statusEl.setAttribute('data-status', dataStatus); else statusEl.removeAttribute('data-status');
                    }
                }
            } catch (e) {
                console.error('Test failed for ' + paramName + ':', e);
                var msg = (e.message || 'Unknown error') + '';
                var friendlyMsg;
                if (/permission|forbidden/i.test(msg)) {
                    friendlyMsg = 'Cannot run this test: your profile needs the Test access permission card (Quick test / Load recipe).';
                } else if (msg.toLowerCase().indexOf('timeout') !== -1) {
                    friendlyMsg = 'Equipment did not respond within 45 seconds. Please check the device and try again.';
                } else {
                    friendlyMsg = 'Test failed: ' + msg;
                }
                if (typeof showAppModal === 'function') showAppModal(friendlyMsg, 'Test');
                else kioskAlert(friendlyMsg);
                testRunAborted = true;
                break;
            }

            if (testRunAborted) break;

            window._testRunLiveParam = null;

            // Skip wait when last parameter of last sample is done - navigate immediately
            var isLastParamOfLastSample = (s === effectiveMaxSample && pi === paramsToMeasure.length - 1);
            if (!isLastParamOfLastSample) {
                if (mode === 'manual') {
                    testRunManualWaitingForStart = true;
                    if (btnAction) {
                        btnAction.dataset.state = 'start';
                        btnAction.className = 'btn-ctrl start header-btn';
                        btnAction.innerHTML = '<div class="ctrl-icon">▶</div><span>START</span>';
                    }
                    await new Promise(function (r) { testRunManualContinueResolve = r; });
                    testRunManualWaitingForStart = false;
                    testRunManualContinueResolve = null;
                } else {
                    await new Promise(function (r) { setTimeout(r, delayMs); });
                }
            }
        }
        // Persist collected samples after each tablet so power-loss recovery keeps partial data.
        if (typeof putHardnessTestRunCheckpoint === 'function') {
            putHardnessTestRunCheckpoint('running');
        }
    }

    testRunActive = false;
    if (typeof stopHardnessCheckpointHeartbeat === 'function') {
        stopHardnessCheckpointHeartbeat();
    }

    // Abort / backoff already HOMEd + saved — exit before a second HOME or second report.
    if (typeof backoffAbortHandled !== 'undefined' && backoffAbortHandled) {
        backoffAbortHandled = false;
        return;
    }
    if (typeof userAbortReportHandled !== 'undefined' && userAbortReportHandled) {
        userAbortReportHandled = false;
        return;
    }
    if (typeof _testRunReportSaved !== 'undefined' && _testRunReportSaved) {
        return;
    }

    try {
        await apiRequest('/api/hardware/test/home', { method: 'POST' });
    } catch (e) {
        console.warn('Home command failed:', e);
    }

    if (btnAction) {
        btnAction.dataset.state = 'start';
        btnAction.className = 'btn-ctrl start header-btn';
        btnAction.innerHTML = '<div class="ctrl-icon">▶</div><span>START</span>';
    }
    var total = effectiveMaxSample || (lastTestRunRecipe ? (parseInt(lastTestRunRecipe.sampleSize) || 10) : 10);
    updateTestRunSampleProgress(0, total);

    var statistics = {};
    ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'].forEach(function (key) {
        if (measurements[key] && measurements[key].length > 0) {
            statistics[key] = computeParamStatistics(measurements[key]);
        }
    });

    // Re-check after HOME await — STOP may have claimed the save while we waited.
    if ((typeof userAbortReportHandled !== 'undefined' && userAbortReportHandled) ||
        (typeof backoffAbortHandled !== 'undefined' && backoffAbortHandled) ||
        (typeof _testRunReportSaved !== 'undefined' && _testRunReportSaved)) {
        userAbortReportHandled = false;
        backoffAbortHandled = false;
        return;
    }

    var reportSampleSize = samplesAttempted > 0 ? samplesAttempted : effectiveMaxSample;
    var maxMeasLen = 0;
    ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'].forEach(function (key) {
        if (measurements[key] && measurements[key].length > maxMeasLen) maxMeasLen = measurements[key].length;
    });
    if (maxMeasLen > reportSampleSize) reportSampleSize = maxMeasLen;

    if (lastTestRunRecipe && typeof saveReport === 'function' && claimTestRunReportSave()) {
        var r = lastTestRunRecipe;
        saveReport({
            type: 'test',
            name: (r.productName || 'Test') + ' - ' + (r.batchNumber || r.batch || 'N/A'),
            productName: r.productName,
            batchNumber: r.batchNumber || r.batch,
            analysisReportNo: r.analysisReportNo || null,
            shape: r.shape,
            parameters: r.parameters,
            parameterSamples: r.parameterSamples || {},
            unit: r.unit,
            conversionFactor: r.conversionFactor,
            sampleSize: reportSampleSize,
            mode: r.mode || 'auto',
            status: testRunAborted ? 'aborted' : 'Completed',
            measurements: measurements,
            statistics: statistics,
            parameterTolerances: r.parameterTolerances || {},
            distanceUnit: r.distanceUnit,
            weightUnit: r.weightUnit,
            isQuickTest: (typeof currentTest !== 'undefined' && currentTest === 'quick'),
            testStartTime: testRunStartTime ? new Date(testRunStartTime).toISOString() : undefined,
            testEndTime: new Date().toISOString(),
            durationSeconds: testRunStartTime ? Math.floor((Date.now() - testRunStartTime) / 1000) : undefined,
            recipe: Object.assign({}, r, { sampleSize: reportSampleSize })
        }).then(function (reportId) {
            if (typeof clearTestRunDisplay === 'function') clearTestRunDisplay();
            handleTestReportSavedNavigation(reportId);
        }).catch(function (err) {
            resetTestRunReportSaveGate();
            handleTestReportSaveFailure(err);
        });
    } else if (!_testRunReportSaved) {
        if (typeof clearTestRunDisplay === 'function') clearTestRunDisplay();
        if (typeof goToPage === 'function') goToPage('reports');
    }
}

function toggleTestRunState() {
    const btnAction = document.getElementById('btn-test-start-abort');

    if (!btnAction) return;

    if (btnAction.dataset.state === 'start') {
        if (testRunManualWaitingForStart && testRunManualContinueResolve) {
            testRunManualContinueResolve();
            testRunManualContinueResolve = null;
            testRunManualWaitingForStart = false;
            btnAction.dataset.state = 'abort';
            btnAction.className = 'btn-ctrl danger header-btn';
            btnAction.innerHTML = '<div class="ctrl-icon">🛑</div><span>STOP</span>';
            return;
        }
        if (!lastTestRunRecipe) {
            kioskAlert('No recipe loaded. Please load or create a recipe first.');
            return;
        }
        // Switch to Running/Stop state
        btnAction.dataset.state = 'abort';
        btnAction.className = 'btn-ctrl danger header-btn';
        btnAction.innerHTML = '<div class="ctrl-icon">🛑</div><span>STOP</span>';

        testRunActive = true;
        // Commit start time immediately — any power cut after START is a power failure.
        testRunStartTime = Date.now();
        _hardnessStableStartIso = new Date(testRunStartTime).toISOString();
        lockNavigation();
        testRunPaused = false;
        testRunAborted = false;
        userAbortReportHandled = false;
        backoffAbortHandled = false;
        resetTestRunReportSaveGate();

        // Persist checkpoint first (server writes durable Test started audit), then run ESP loop.
        // 1s heartbeat keeps end/elapsed current for power-cut recovery mid-sample.
        var startCheckpoint = (typeof putHardnessTestRunCheckpoint === 'function')
            ? putHardnessTestRunCheckpoint('running')
            : Promise.resolve(null);
        if (typeof startHardnessCheckpointHeartbeat === 'function') {
            startHardnessCheckpointHeartbeat();
        }
        Promise.resolve(startCheckpoint).then(function () {
            runHardnessTestLoop();
        }).catch(function () {
            runHardnessTestLoop();
        });
        console.log("Test Started");
    } else {
        // Abort requested - Show Custom UI Modal
        showAbortConfirmation(function () {
            testRunAborted = true;
            testRunActive = false;
            if (typeof stopHardnessCheckpointHeartbeat === 'function') {
                stopHardnessCheckpointHeartbeat();
            }
            unlockNavigation();
            userAbortReportHandled = true;
            // Home axis immediately (backend → ESP T,HOME*).
            apiRequest('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
            // Save report once here; runHardnessTestLoop will skip a second save via claim + flag.
            if (lastTestRunRecipe && typeof saveReport === 'function' && claimTestRunReportSave()) {
                var r = lastTestRunRecipe;
                var meas = lastTestRunMeasurements || { Thickness: [], Diameter: [], Width: [], Length: [], Hardness: [], Weight: [] };
                var stats = {};
                ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'].forEach(function (key) {
                    if (meas[key] && meas[key].length > 0) stats[key] = computeParamStatistics(meas[key]);
                });
                var maxMeasLen = 0;
                ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'].forEach(function (key) {
                    if (meas[key] && meas[key].length > maxMeasLen) maxMeasLen = meas[key].length;
                });
                var reportSampleSize = maxMeasLen > 0 ? maxMeasLen : (parseInt(r.sampleSize, 10) || 0);
                saveReport({
                    type: 'test',
                    name: (r.productName || 'Test') + ' - ' + (r.batchNumber || r.batch || 'N/A'),
                    productName: r.productName,
                    batchNumber: r.batchNumber || r.batch,
            analysisReportNo: r.analysisReportNo || null,
                    shape: r.shape,
                    parameters: r.parameters,
                    parameterSamples: r.parameterSamples || {},
                    unit: r.unit,
                    conversionFactor: r.conversionFactor,
                    sampleSize: reportSampleSize,
                    mode: r.mode || 'auto',
                    status: 'aborted',
                    measurements: meas,
                    statistics: stats,
                    parameterTolerances: r.parameterTolerances || {},
                    distanceUnit: r.distanceUnit,
                    weightUnit: r.weightUnit,
                    isQuickTest: (typeof currentTest !== 'undefined' && currentTest === 'quick'),
                    testStartTime: testRunStartTime ? new Date(testRunStartTime).toISOString() : undefined,
                    testEndTime: new Date().toISOString(),
                    durationSeconds: testRunStartTime ? Math.floor((Date.now() - testRunStartTime) / 1000) : undefined,
                    recipe: Object.assign({}, r, { sampleSize: reportSampleSize })
                }).then(function (reportId) {
                    handleTestReportSavedNavigation(reportId);
                }).catch(function (err) {
                    userAbortReportHandled = false;
                    resetTestRunReportSaveGate();
                    handleTestReportSaveFailure(err);
                });
            } else if (!_testRunReportSaved) {
                userAbortReportHandled = false;
                if (typeof goToPage === 'function') goToPage('reports');
            }
            // Reset to Start state
            btnAction.dataset.state = 'start';
            btnAction.className = 'btn-ctrl start header-btn';
            btnAction.innerHTML = '<div class="ctrl-icon">▶</div><span>START</span>';
            var sampleSize = lastTestRunRecipe ? (parseInt(lastTestRunRecipe.sampleSize) || 10) : 10;
            updateTestRunSampleProgress(0, sampleSize);
            console.log("Test Aborted");
        });
    }
}

// Helper for Abort Modal
function showAbortConfirmation(onConfirm) {
    const modal = document.getElementById('generic-modal-overlay');
    const titleEl = document.getElementById('generic-modal-title');
    const messageEl = document.getElementById('generic-modal-message');
    const iconContainer = document.querySelector('#generic-modal-overlay .modal-icon');
    const cancelBtn = document.querySelector('#generic-modal-overlay .btn-modal-cancel');
    const okBtn = document.querySelector('#generic-modal-overlay .btn-modal-ok');

    if (!modal) return;

    // Set Text
    if (titleEl) titleEl.textContent = 'Abort Test';
    if (messageEl) messageEl.textContent = 'Are you sure you want to stop the test?';

    // Set Icon to Alert (Red Triangle)
    if (iconContainer) {
        iconContainer.style.color = '#ef4444'; // Red color
        iconContainer.innerHTML = `
            <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path>
                <line x1="12" y1="9" x2="12" y2="13"></line>
                <line x1="12" y1="17" x2="12.01" y2="17"></line>
            </svg>
        `;
    }

    // Configure Cancel Button
    if (cancelBtn) {
        cancelBtn.style.display = 'inline-block';
        cancelBtn.textContent = 'No';
        cancelBtn.onclick = closeGenericModal;
    }

    // Configure Confirm/Abort Button
    if (okBtn) {
        okBtn.textContent = 'Yes, Abort';
        okBtn.style.backgroundColor = '#ef4444'; // Red button
        okBtn.style.borderColor = '#ef4444';
        okBtn.onclick = function () {
            if (onConfirm) onConfirm();
            closeGenericModal();
        };
    }

    // Show Modal
    modal.style.display = 'flex';
}

function showAbortExitConfirmModal(plannedTarget) {
    var modal = document.getElementById('generic-modal-overlay');
    var titleEl = document.getElementById('generic-modal-title');
    var messageEl = document.getElementById('generic-modal-message');
    var iconContainer = document.querySelector('#generic-modal-overlay .modal-icon');
    var cancelBtn = document.querySelector('#generic-modal-overlay .btn-modal-cancel');
    var okBtn = document.querySelector('#generic-modal-overlay .btn-modal-ok');

    if (!modal) return;

    if (titleEl) titleEl.textContent = 'Operation in progress';
    if (messageEl) messageEl.textContent = 'Test/Validation/Calibration is running. Do you want to abort and exit?';

    if (iconContainer) {
        iconContainer.style.color = '#ef4444';
        iconContainer.innerHTML = '<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>';
    }

    if (cancelBtn) {
        cancelBtn.style.display = 'inline-block';
        cancelBtn.textContent = 'Cancel';
        cancelBtn.onclick = closeGenericModal;
    }

    if (okBtn) {
        okBtn.textContent = 'Abort';
        okBtn.style.backgroundColor = '#ef4444';
        okBtn.style.borderColor = '#ef4444';
        okBtn.onclick = function () {
            closeGenericModal();
            doAbortAndNavigate(plannedTarget);
        };
    }

    modal.style.display = 'flex';
}

function closeGenericModal() {
    const modal = document.getElementById('generic-modal-overlay');
    if (modal) modal.style.display = 'none';
}

function showLoadingModal(message) {
    var modal = document.getElementById('loading-modal');
    var msgEl = document.getElementById('loading-modal-message');
    if (modal) {
        if (msgEl) msgEl.textContent = message || 'Loading...';
        modal.style.display = 'flex';
    }
}

function hideLoadingModal() {
    var modal = document.getElementById('loading-modal');
    if (modal) modal.style.display = 'none';
}

// Sample failure CONTINUE/END modal
var sampleFailureOnContinue = null;
var sampleFailureOnEnd = null;

function showSampleFailureModal(onContinue, onEnd) {
    sampleFailureOnContinue = onContinue;
    sampleFailureOnEnd = onEnd;
    var modal = document.getElementById('sample-failure-modal');
    if (modal) modal.style.display = 'flex';
}

function closeSampleFailureModal() {
    sampleFailureOnContinue = null;
    sampleFailureOnEnd = null;
    var modal = document.getElementById('sample-failure-modal');
    if (modal) modal.style.display = 'none';
}

function confirmSampleFailureContinue() {
    if (typeof sampleFailureOnContinue === 'function') sampleFailureOnContinue();
    closeSampleFailureModal();
}

function confirmSampleFailureEnd() {
    if (typeof sampleFailureOnEnd === 'function') sampleFailureOnEnd();
    closeSampleFailureModal();
}

function handleSampleFailureEndTest() {
    // Set abort flag to break out of test loop
    testRunAborted = true;
    testRunActive = false;
    unlockNavigation();
    userAbortReportHandled = true;
    // Home axis immediately (backend → ESP T,HOME*).
    apiRequest('/api/hardware/test/home', { method: 'POST' }).catch(function () {});
    if (lastTestRunRecipe && typeof saveReport === 'function' && claimTestRunReportSave()) {
        var r = lastTestRunRecipe;
        var meas = lastTestRunMeasurements || {};
        var maxMeasLen = 0;
        ['Thickness', 'Diameter', 'Width', 'Length', 'Hardness', 'Weight'].forEach(function (key) {
            if (meas[key] && meas[key].length > maxMeasLen) maxMeasLen = meas[key].length;
        });
        var reportSampleSize = maxMeasLen > 0 ? maxMeasLen : (parseInt(r.sampleSize, 10) || 0);
        saveReport({
            type: 'test',
            name: (r.productName || 'Test') + ' - ' + (r.batchNumber || r.batch || 'N/A'),
            productName: r.productName,
            batchNumber: r.batchNumber || r.batch,
            analysisReportNo: r.analysisReportNo || null,
            shape: r.shape,
            parameters: r.parameters,
            parameterSamples: r.parameterSamples || {},
            unit: r.unit,
            distanceUnit: r.distanceUnit,
            weightUnit: r.weightUnit,
            sampleSize: reportSampleSize,
            status: 'aborted',
            measurements: meas,
            testStartTime: testRunStartTime ? new Date(testRunStartTime).toISOString() : undefined,
            testEndTime: new Date().toISOString(),
            durationSeconds: testRunStartTime ? Math.floor((Date.now() - testRunStartTime) / 1000) : undefined,
            recipe: Object.assign({}, r, { sampleSize: reportSampleSize })
        }).then(function (reportId) {
            handleTestReportSavedNavigation(reportId);
        }).catch(function (err) {
            userAbortReportHandled = false;
            resetTestRunReportSaveGate();
            handleTestReportSaveFailure(err);
        });
    } else if (!_testRunReportSaved) {
        userAbortReportHandled = false;
        if (typeof goToPage === 'function') goToPage('reports');
    }
    var btnAction = document.getElementById('btn-test-start-abort');
    if (btnAction) {
        btnAction.dataset.state = 'start';
        btnAction.className = 'btn-ctrl start header-btn';
        btnAction.innerHTML = '<div class="ctrl-icon">▶</div><span>START</span>';
    }
}

/**
 * Case-insensitive tolerance lookup for a parameter name.
 */
function getToleranceForParam(tolerances, paramName) {
    if (!tolerances || !paramName) return null;
    if (tolerances[paramName]) return tolerances[paramName];
    var key = Object.keys(tolerances).find(function (k) {
        return (k || '').toLowerCase() === String(paramName || '').toLowerCase();
    });
    return key ? tolerances[key] : null;
}

/**
 * Nominal for T1/T2 checks: parameters first, then tolerance modal nominal from recipe creation.
 */
function getParamNominalForTolerance(paramName, params, tolerances) {
    params = params || {};
    tolerances = tolerances || {};
    var raw = params[paramName];
    if (raw == null || raw === '') {
        var pKey = Object.keys(params).find(function (k) {
            return (k || '').toLowerCase() === String(paramName || '').toLowerCase();
        });
        raw = pKey != null ? params[pKey] : null;
    }
    if (raw != null && raw !== '') {
        var n = parseFloat(raw);
        if (!isNaN(n)) return n;
    }
    if (paramName === 'Diameter' && params.Length != null && params.Length !== '') {
        var nLen = parseFloat(params.Length);
        if (!isNaN(nLen)) return nLen;
    }
    if (paramName === 'Length' && params.Diameter != null && params.Diameter !== '') {
        var nDia = parseFloat(params.Diameter);
        if (!isNaN(nDia)) return nDia;
    }
    var tol = getToleranceForParam(tolerances, paramName);
    if (tol && tol.nominal != null && tol.nominal !== '') {
        var tn = parseFloat(tol.nominal);
        if (!isNaN(tn)) return tn;
    }
    return NaN;
}

/**
 * Parse optional absolute limit from NLT/NMT tolerance fields.
 * Empty / null / undefined / blank string → null (limit ignored).
 */
function parseOptionalToleranceLimit(raw) {
    if (raw == null || raw === '') return null;
    var n = parseFloat(raw);
    return isNaN(n) ? null : n;
}

/**
 * Returns display status for a single value against Not less than / Not more than limits.
 * Empty sides are ignored. User may set only NLT, only NMT, or both.
 * @returns {'Pass'|'Fail'}
 */
function getT1T2DisplayStatus(value, nominal, toleranceConfig) {
    if (value == null || (typeof value !== 'number' && isNaN(parseFloat(value)))) return 'Fail';
    var v = typeof value === 'number' ? value : parseFloat(value);
    if (isNaN(v)) return 'Fail';
    if (!toleranceConfig || typeof toleranceConfig !== 'object') return 'Fail';
    var nlt = parseOptionalToleranceLimit(toleranceConfig.notLessThan);
    var nmt = parseOptionalToleranceLimit(toleranceConfig.notMoreThan);
    if (nlt == null && nmt == null) return 'Fail';
    if (nlt != null && v < nlt) return 'Fail';
    if (nmt != null && v > nmt) return 'Fail';
    return 'Pass';
}

function checkMeasurementAndShowFailureModalIfNeeded(value, nominal, toleranceConfig, onContinue, onEnd) {
    if (!toleranceConfig || (value == null && value !== 0)) {
        console.log('[DEBUG] Tolerance check skipped - config:', toleranceConfig, 'value:', value);
        if (typeof onContinue === 'function') onContinue();
        return;
    }
    // Use client-side check for immediate feedback (no API delay)
    var clientResult = typeof getT1T2DisplayStatus === 'function' ? getT1T2DisplayStatus(value, nominal, toleranceConfig) : 'Pass';
    console.log('[DEBUG] Tolerance check result:', clientResult, 'for value:', value, 'nominal:', nominal, 'config:', toleranceConfig);
    if (clientResult === 'Fail') {
        if (testRunAborted) {
            if (typeof onContinue === 'function') onContinue();
            return;
        }
        // Ensure modal element exists before showing
        var modal = document.getElementById('sample-failure-modal');
        console.log('[DEBUG] Failure modal element:', modal);
        if (!modal) {
            console.error('[DEBUG] Sample failure modal not found');
            var ask = (typeof showConfirmModal === 'function')
                ? showConfirmModal('Sample failed tolerance. Do you want to continue?', 'Sample Failed')
                : (typeof showConfirmModalCompat === 'function')
                    ? showConfirmModalCompat('Sample failed tolerance. Do you want to continue?', 'Sample Failed')
                    : Promise.resolve(false);
            Promise.resolve(ask).then(function (ok) {
                if (ok) {
                    if (typeof onContinue === 'function') onContinue();
                } else if (typeof onEnd === 'function') {
                    onEnd();
                }
            });
            return;
        }
        console.log('[DEBUG] Showing sample failure modal');
        showSampleFailureModal(
            typeof onContinue === 'function' ? onContinue : function () {},
            typeof onEnd === 'function' ? onEnd : handleSampleFailureEndTest
        );
        return;
    }
    if (typeof onContinue === 'function') onContinue();
}

async function nextFormStep() {
    if (currentTest === 'quick' || currentTest === 'create-recipe') {
        const productName = document.getElementById('recipe-product-name')?.value || '';
        if (!productName.trim()) {
            kioskAlert('Please enter a Product Name.');
            return;
        }
        const parameters = {};
        document.querySelectorAll('.parameter-item').forEach((item) => {
            const checkbox = item.querySelector('input[type="checkbox"]');
            const label = item.querySelector('.checkbox-label span')?.textContent || '';
            if (checkbox?.checked && label) parameters[label] = true;
        });
        if (Object.keys(parameters).length === 0) {
            kioskAlert('Please select at least one parameter to measure.');
            return;
        }
        const sampleSizeVal = document.getElementById('sample-size')?.value?.trim();
        const sampleNum = parseInt(sampleSizeVal, 10);
        if (!sampleSizeVal || isNaN(sampleNum) || sampleNum < 1 || sampleNum > 100) {
            kioskAlert('Please enter Sample Size (1-100).');
            return;
        }
        let paramSampleExceedsTotal = false;
        document.querySelectorAll('.parameter-item').forEach((item) => {
            const checkbox = item.querySelector('input[type="checkbox"]');
            const label = item.querySelector('.checkbox-label span')?.textContent || '';
            const samplesId = (typeof resolveParamSamplesId === 'function') ? resolveParamSamplesId(label) : null;
            if (checkbox?.checked && label && samplesId) {
                const samplesEl = document.getElementById(samplesId);
                const paramSamples = samplesEl ? parseInt(samplesEl.value, 10) : 0;
                if (!isNaN(paramSamples) && paramSamples > sampleNum) {
                    paramSampleExceedsTotal = true;
                }
            }
        });
        if (paramSampleExceedsTotal) {
            kioskAlert('The parameter sample cannot be more than the total sample size (' + sampleNum + '). Please adjust the samples per parameter.');
            return;
        }
        let atLeastOneEqualsTotal = false;
        document.querySelectorAll('.parameter-item').forEach((item) => {
            const checkbox = item.querySelector('input[type="checkbox"]');
            const label = item.querySelector('.checkbox-label span')?.textContent || '';
            const samplesId = (typeof resolveParamSamplesId === 'function') ? resolveParamSamplesId(label) : null;
            if (checkbox?.checked && label && samplesId) {
                const samplesEl = document.getElementById(samplesId);
                const paramSamples = samplesEl ? parseInt(samplesEl.value, 10) : 0;
                if (!isNaN(paramSamples) && paramSamples === sampleNum) atLeastOneEqualsTotal = true;
            }
        });
        if (!atLeastOneEqualsTotal) {
            kioskAlert('At least one parameter sample should be equal to the total number of samples.');
            return;
        }
        // Create-recipe: Save directly from step 1 and go to manage-recipes (no step 2 page)
        if (currentTest === 'create-recipe') {
            await handleSaveRecipeFromStep2();
            return;
        }
        // Quick test: skip step 2 page; go straight to backoff modal then test
        if (currentTest === 'quick') {
            const recipe = getRecipeFromForm();
            lastTestRunRecipe = recipe;
            showBackoffModal();
            return;
        }
        document.getElementById('form-step-1').style.display = 'none';
        document.getElementById('form-step-2').style.display = 'grid';
        const saveBtn = document.getElementById('form-step-2-save-btn');
        const startBtn = document.getElementById('form-step-2-start-btn');
        if (saveBtn && startBtn) {
            saveBtn.style.display = 'none';
            startBtn.style.display = '';
        }
    }
}

function prevFormStep() {
    document.getElementById('form-step-2').style.display = 'none';
    document.getElementById('form-step-1').style.display = 'grid';
}



// ===== USER MANAGEMENT =====
async function getMembers() {
    try {
        const result = await apiRequest('/api/data/members');
        return result.members || [];
    } catch (e) {
        console.error('Failed to fetch members:', e);
        return [];
    }
}

function saveMembersList(members) {
    // This function is kept for compatibility but should use API
    console.warn('saveMembersList called - use saveNewMember API instead');
}

async function displayMembersList() {
    const members = await getMembers();
    const tableBody = document.getElementById('members-list-body'); // Updated ID

    if (!tableBody) return;

    tableBody.innerHTML = '';

    if (members.length === 0) {
        tableBody.innerHTML = '<tr><td colspan="4" style="text-align:center; padding: 20px;">No members found.</td></tr>';
        return;
    }

    // Sort by name
    members.sort((a, b) => a.name.localeCompare(b.name));

    members.forEach(member => {
        const row = document.createElement('tr');
        // Use specific class for role color
        const roleClass = `badge-role-${member.role}`;

        row.innerHTML = `
            <td style="color: var(--text-primary); font-weight: 600;">${member.name}</td>
            <td>${member.username || '-'}</td>
            <td><span class="badge ${roleClass}">${member.role}</span></td>
            <td class="actions-cell">
                <button class="btn-yellow" onclick="openRoleModal(${member.id})">Change Role</button>
                <button class="btn-red" onclick="deleteMember(${member.id})">Delete</button>
            </td>
        `;
        tableBody.appendChild(row);
    });
}

// Global variable to track which user is being edited
let currentMemberIdForRoleEdit = null;

async function openRoleModal(id) {
    const members = await getMembers();
    const member = members.find(m => m.id === id);
    if (!member) return;

    currentMemberIdForRoleEdit = id;

    // Update Modal Content
    document.getElementById('role-modal-title').textContent = `Change Role for ${member.name}`;
    document.getElementById('role-modal-current').textContent = `Current Role: ${member.role}`;

    // Show Modal
    document.getElementById('role-modal-overlay').style.display = 'flex';
}

function closeRoleModal() {
    document.getElementById('role-modal-overlay').style.display = 'none';
    currentMemberIdForRoleEdit = null;
}

async function confirmRoleChange(newRole) {
    if (!currentMemberIdForRoleEdit) return;

    // Check RBAC permission
    if (typeof canPerformAction === 'function' && typeof getCurrentRole === 'function') {
        const role = getCurrentRole();
        if (!canPerformAction(role, 'user-change-role', 'change')) {
            kioskAlert('You do not have permission to change user roles.');
            closeRoleModal();
            return;
        }
    }
    
    // Check if protected factory user
    const members = await getMembers();
    const member = members.find(m => m.id === currentMemberIdForRoleEdit);
    if (member && typeof isProtectedFactoryUser === 'function' && isProtectedFactoryUser(member)) {
        kioskAlert('This factory user cannot be modified.');
        closeRoleModal();
        return;
    }

    try {
        // Update member role via API
        const updatedMember = { ...member, role: newRole };
        await apiRequest(`/api/data/members/${currentMemberIdForRoleEdit}`, {
            method: 'PUT',
            body: JSON.stringify(updatedMember)
        });
        displayMembersList();
        closeRoleModal();
    } catch (e) {
        console.error('Failed to update member role:', e);
        kioskAlert('Failed to update role: ' + e.message);
    }
}

// Role Selection in Add Member Form
function selectRole(roleName) {
    var hidden = document.getElementById('selected-role');
    if (hidden) {
        hidden.value = roleName;
    }
    var container = document.querySelector('.role-selection-container .role-options');
    if (container) {
        var buttons = container.querySelectorAll('.role-btn');
        var roleNorm = String(roleName || '').trim();
        buttons.forEach(function (btn) {
            btn.classList.remove('active');
            var btnRole = (btn.getAttribute('data-role') || '').trim();
            if (btnRole && btnRole === roleNorm) {
                btn.classList.add('active');
            }
        });
    }
    var permPanel = document.getElementById('add-member-permissions-panel');
    if (typeof _refreshAddMemberPermissionsPanelVisibility === 'function') {
        _refreshAddMemberPermissionsPanelVisibility();
    } else if (permPanel && !permPanel.classList.contains('is-hidden') && typeof renderAddMemberPermissionCards === 'function') {
        renderAddMemberPermissionCards();
    }
    if (typeof ensureAddMemberPageScroll === 'function') {
        ensureAddMemberPageScroll();
    }
}

async function saveUserProfile() {
    if (typeof openProfilePasswordReset === 'function') {
        openProfilePasswordReset();
        return;
    }
    kioskAlert('Use Edit Password to change your password.');
}



async function deleteMember(id) {
    // Check RBAC permission
    if (typeof canPerformAction === 'function' && typeof getCurrentRole === 'function') {
        const role = getCurrentRole();
        if (!canPerformAction(role, 'user-delete', 'delete')) {
            kioskAlert('You do not have permission to delete members.');
            return;
        }
    }
    
    // Check if protected factory user
    const members = await getMembers();
    const member = members.find(m => m.id === id);
    if (member && typeof isProtectedFactoryUser === 'function' && isProtectedFactoryUser(member)) {
        kioskAlert('This factory user cannot be deleted.');
        return;
    }

    showModal(
        'Delete Member',
        'Are you sure you want to delete this member? This action cannot be undone.',
        async function (confirmed) {
            if (!confirmed) return;
            try {
                await apiRequest(`/api/data/members/${id}`, { method: 'DELETE' });
                if (typeof displayMembersList === 'function') displayMembersList();
            } catch (e) {
                console.error('Failed to delete member:', e);
                kioskAlert('Failed to delete member: ' + e.message);
            }
        },
        true
    );
}

// ===== NUMERIC INPUT VALIDATION =====
function validateNumericInput(input) {
    const value = input.value;

    // Allow only numbers and decimal point
    const isValid = /^[0-9]*\.?[0-9]*$/.test(value);

    if (!isValid && value !== '') {
        // Remove invalid characters
        input.value = value.replace(/[^0-9.]/g, '');

        // Show warning styling
        input.style.borderColor = '#ef4444';
        input.style.boxShadow = '0 0 0 3px rgba(239, 68, 68, 0.1)';

        // Show error message briefly
        const errorId = input.id.replace('-value', '-error');
        const errorSpan = document.getElementById(errorId);
        if (errorSpan) {
            errorSpan.textContent = '⚠ Only numbers allowed';
            errorSpan.style.display = 'block';

            // Hide error after 2 seconds
            setTimeout(() => {
                errorSpan.style.display = 'none';
            }, 2000);
        }

        // Show alert for first time
        if (!input._warningShown) {
            kioskAlert('⚠ Warning: Only numbers are allowed in parameter fields!');
            input._warningShown = true;

            // Reset warning flag after 5 seconds
            setTimeout(() => {
                input._warningShown = false;
            }, 5000);
        }
    } else {
        // Reset styling when valid
        input.style.borderColor = '';
        input.style.boxShadow = '';
    }
}

// ===== DATETIME SETUP =====
let currentTimeFormat = '24'; // '12' or '24'
let currentAmPm = 'PM';

function initializeDatetime() {
    const dateInput = document.getElementById('edit-date');
    const timeInput = document.getElementById('edit-time');

    if (!dateInput || !timeInput) return;

    function applyDatetimeToInputs(now) {
        if (!dateInput.value) {
            const day = String(now.getDate()).padStart(2, '0');
            const month = String(now.getMonth() + 1).padStart(2, '0');
            const year = now.getFullYear();
            dateInput.value = `${day}-${month}-${year}`;
        }
        if (!timeInput.value) {
            const hours = String(now.getHours()).padStart(2, '0');
            const minutes = String(now.getMinutes()).padStart(2, '0');
            timeInput.value = `${hours}:${minutes}`;
        }
    }

    fetchDateTimeFromBackend().then(function (data) {
        let now;
        if (data && data.datetime) {
            now = new Date(data.datetime.replace('Z', ''));
        }
        if (!now || isNaN(now.getTime())) {
            if (data && data.date && (data.time || data.time_12h)) {
                const parts = (data.date || '').split('-');
                const tparts = (data.time || data.time_12h || '').split(':');
                if (parts.length >= 3 && tparts.length >= 2) {
                    const d = parseInt(parts[0], 10);
                    const m = parseInt(parts[1], 10) - 1;
                    const y = parseInt(parts[2], 10);
                    let h = parseInt(tparts[0], 10);
                    const min = parseInt(tparts[1], 10) || 0;
                    if (data.time_12h && (data.time_12h.indexOf('PM') >= 0) && h < 12) h += 12;
                    if (data.time_12h && (data.time_12h.indexOf('AM') >= 0) && h === 12) h = 0;
                    now = new Date(y, m, d, h, min, 0);
                }
            }
        }
        if (!now || isNaN(now.getTime())) now = new Date();
        applyDatetimeToInputs(now);
    }).catch(function () {
        applyDatetimeToInputs(new Date());
    });
}

function toggleAmPm(ampm) {
    currentAmPm = ampm;
    // Update UI: Target the first toggle group (AM/PM) specifically within the datetime page
    const toggles = document.querySelectorAll('#page-datetime .time-format-toggle');
    if (toggles.length > 0) {
        const buttons = toggles[0].querySelectorAll('.format-btn');
        buttons.forEach(btn => {
            if (btn.textContent.trim() === ampm) btn.classList.add('active');
            else btn.classList.remove('active');
        });
    }
}

function toggleTimeFormat(format) {
    currentTimeFormat = format;
    // Update UI: Target the second toggle group (12/24H)
    const toggles = document.querySelectorAll('#page-datetime .time-format-toggle');
    if (toggles.length > 1) {
        const buttons = toggles[1].querySelectorAll('.format-btn');
        buttons.forEach(btn => {
            if (btn.textContent.includes(format)) btn.classList.add('active');
            else btn.classList.remove('active');
        });
    }

    // Show/hide AM/PM toggle based on format
    const ampmContainer = document.getElementById('ampm-toggle-container');
    if (ampmContainer) {
        if (format === '12') {
            ampmContainer.style.display = 'flex';
        } else {
            ampmContainer.style.display = 'none';
        }
    }

    // Logic to update the time input value if present
    const timeInput = document.getElementById('edit-time');
    if (timeInput && timeInput.value) {
        let parts = timeInput.value.split(':');
        if (parts.length === 2) {
            let h = parseInt(parts[0]);
            let m = parts[1];

            if (format === '12') {
                if (h > 12) { h -= 12; toggleAmPm('PM'); }
                else if (h === 0) { h = 12; toggleAmPm('AM'); }
                else if (h === 12) { toggleAmPm('PM'); }
                else { toggleAmPm('AM'); }
            } else {
                if (currentAmPm === 'PM' && h < 12) h += 12;
                if (currentAmPm === 'AM' && h === 12) h = 0;
            }
            timeInput.value = `${String(h).padStart(2, '0')}:${m}`;
        }
    }
}

// ===== Generic Loading Overlay (export progress, long ops) =====
var _appLoadingCancelHandler = null;

function showLoadingOverlay(title, message, options) {
    var overlay = document.getElementById('app-loading-overlay');
    var titleEl = document.getElementById('app-loading-title');
    var msgEl = document.getElementById('app-loading-message');
    var detailEl = document.getElementById('app-loading-detail');
    var cancelBtn = document.getElementById('app-loading-cancel-btn');
    if (titleEl) titleEl.textContent = title || 'Working...';
    if (msgEl) msgEl.textContent = message || 'Please wait.';
    if (detailEl) detailEl.textContent = '';
    var opts = options || {};
    _appLoadingCancelHandler = typeof opts.onCancel === 'function' ? opts.onCancel : null;
    if (cancelBtn) {
        if (opts.cancellable === false) {
            cancelBtn.style.display = 'none';
        } else {
            cancelBtn.style.display = '';
            cancelBtn.disabled = false;
        }
    }
    var spinner = document.getElementById('app-loading-spinner');
    var pwrap = document.getElementById('app-loading-progress-wrap');
    var pbar = document.getElementById('app-loading-progress-bar');
    var ppct = document.getElementById('app-loading-progress-pct');
    if (opts.progress === true) {
        if (spinner) spinner.style.display = 'none';
        if (pwrap) pwrap.style.display = '';
        if (pbar) pbar.style.width = '0%';
        if (ppct) ppct.textContent = '0%';
    } else {
        if (spinner) spinner.style.display = '';
        if (pwrap) pwrap.style.display = 'none';
    }
    if (overlay) overlay.style.display = 'flex';
}

function setLoadingMessage(message, detail) {
    var msgEl = document.getElementById('app-loading-message');
    var detailEl = document.getElementById('app-loading-detail');
    if (msgEl && message != null) msgEl.textContent = String(message);
    if (detailEl && detail != null) detailEl.textContent = String(detail);
}

function setLoadingProgress(percent, message, detail) {
    var spinner = document.getElementById('app-loading-spinner');
    var pwrap = document.getElementById('app-loading-progress-wrap');
    var pbar = document.getElementById('app-loading-progress-bar');
    var ppct = document.getElementById('app-loading-progress-pct');
    if (spinner) spinner.style.display = 'none';
    if (pwrap) pwrap.style.display = '';
    var pct = parseFloat(percent);
    if (!isFinite(pct)) pct = 0;
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    if (pbar) pbar.style.width = pct.toFixed(1) + '%';
    if (ppct) ppct.textContent = Math.round(pct) + '%';
    if (message != null) setLoadingMessage(message, detail != null ? detail : undefined);
    else if (detail != null) setLoadingMessage(null, detail);
}

function hideLoadingOverlay() {
    var overlay = document.getElementById('app-loading-overlay');
    if (overlay) overlay.style.display = 'none';
    _appLoadingCancelHandler = null;
}

function cancelLoadingOverlay() {
    var fn = _appLoadingCancelHandler;
    _appLoadingCancelHandler = null;
    hideLoadingOverlay();
    if (typeof fn === 'function') {
        try { fn(); } catch (e) { /* ignore */ }
    }
}

// ===== MODAL UTILITIES =====
function showModal(title, message, callback, isConfirm = false, showCancelButton = true, okLabel, cancelLabel) {
    const overlay = document.getElementById('generic-modal-overlay');
    const titleEl = document.getElementById('generic-modal-title');
    const msgEl = document.getElementById('generic-modal-message');

    if (overlay && titleEl && msgEl) {
        titleEl.textContent = title;
        // Handle newlines
        msgEl.innerHTML = message ? message.replace(/\n/g, '<br>') : '';
        overlay.style.display = 'flex';

        // Update icon: red (no tick) for error/alert; orange for confirm; neutral for Message; green tick only for success
        const iconDiv = overlay.querySelector('.modal-icon');
        if (iconDiv) {
            var titleLower = title.toLowerCase();
            var msgLower = (message && typeof message === 'string') ? message.toLowerCase() : '';
            var isErrorOrAlert = titleLower.includes('error') || titleLower.includes('warning') || titleLower.includes('alert') ||
                msgLower.includes('error') || msgLower.includes('failed') || msgLower.includes('invalid') || msgLower.includes('permission') || msgLower.includes('denied') || msgLower.includes('wrong') || msgLower.includes('incorrect');
            if (isErrorOrAlert) {
                iconDiv.style.color = '#F56565'; // Red, no tick
                iconDiv.innerHTML = '<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>';
            } else if (isConfirm) {
                iconDiv.style.color = '#ED8936'; // Orange
                iconDiv.innerHTML = '<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>';
            } else if (titleLower.includes('message')) {
                iconDiv.style.color = '#718096'; // Neutral grey, no tick (info circle)
                iconDiv.innerHTML = '<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="16" x2="12" y2="12"></line><line x1="12" y1="8" x2="12.01" y2="8"></line></svg>';
            } else {
                iconDiv.style.color = '#718096'; // Neutral grey, no tick (success - no green tick)
                iconDiv.innerHTML = '<svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="16" x2="12" y2="12"></line><line x1="12" y1="8" x2="12.01" y2="8"></line></svg>';
            }
        }

        const okBtn = overlay.querySelector('.btn-modal-ok');
        const cancelBtn = overlay.querySelector('.btn-modal-cancel');

        if (cancelBtn) {
            const showCancel = isConfirm && showCancelButton;
            cancelBtn.style.display = showCancel ? 'block' : 'none';
            // Clone to remove old listeners
            const newCancel = cancelBtn.cloneNode(true);
            cancelBtn.parentNode.replaceChild(newCancel, cancelBtn);

            newCancel.onclick = function () {
                closeGenericModal();
                if (typeof callback === 'function') callback(false);
            };
            if (cancelLabel != null && cancelLabel !== '') newCancel.textContent = cancelLabel;
        }

        if (okBtn) {
            const newOk = okBtn.cloneNode(true);
            okBtn.parentNode.replaceChild(newOk, okBtn);

            newOk.onclick = function () {
                closeGenericModal();
                if (typeof callback === 'function') callback(true);
            };

            newOk.textContent = (okLabel != null && okLabel !== '') ? okLabel : 'OK';
            newOk.focus();
        }
    } else if (isConfirm && typeof showConfirmModal === 'function') {
        showConfirmModal(message, title, okLabel, cancelLabel).then(function (ok) {
            if (typeof callback === 'function') callback(!!ok);
        });
    } else if (typeof showAppModal === 'function') {
        showAppModal(message, title).then(function () {
            if (typeof callback === 'function') callback(true);
        });
    } else {
        console.warn('[kiosk] showModal:', title, message);
        if (typeof callback === 'function') callback(!isConfirm);
    }
}

function closeGenericModal() {
    const overlay = document.getElementById('generic-modal-overlay');
    if (overlay) {
        overlay.style.display = 'none';
    }
}

function showFactoryResetConfirm() {
    showModal(
        'Factory Reset',
        'Are you sure you want to factory reset? This will permanently delete all reports, recipes, users, audit trails, and fingerprint enrollments from this machine (sensor, SD, and internal pen drive). Factory settings (company/model/serial) are kept. This cannot be undone.',
        function (confirmed) {
            if (!confirmed) return;
            apiRequest('/api/data/factory-reset', { method: 'POST', body: '{}' })
                .then(function (result) {
                    currentUser = null;
                    window.currentUser = null;
                    try { localStorage.removeItem('currentUser'); } catch (e) {}
                    var msg = 'Factory reset completed. All reports, recipes, users, audit trails, and fingerprint enrollments have been deleted from sensor, SD, and internal storage.';
                    if (result && result.biometricClearError) {
                        msg += ' Fingerprint sensor warning: ' + result.biometricClearError;
                    }
                    if (result && result.reportsRemaining) {
                        msg += ' Warning: ' + result.reportsRemaining + ' report(s) could not be cleared — retry factory reset.';
                    }
                    if (result && result.membersRemaining) {
                        msg += ' Warning: ' + result.membersRemaining + ' user(s) could not be cleared — retry factory reset.';
                    }
                    showModal('Factory Reset', msg);
                    if (typeof showLoginScreen === 'function') showLoginScreen();
                })
                .catch(function (e) {
                    showModal('Error', 'Factory reset failed: ' + (e.message || 'Unknown error'));
                });
        },
        true
    );
}

// Override native alert to use custom modal
window.alert = function (message) {
    // Determine title based on message content
    let title = 'Message';
    if (message && (message.toLowerCase().includes('error') || message.toLowerCase().includes('warning') || message.toLowerCase().includes('failed'))) {
        title = 'Alert';
    }
    showModal(title, message);
};
// Note: We cannot easily override window.confirm because it is synchronous/blocking.
// Logout logic updated manually.

// Open native date picker for type="date" inputs (e.g. factory-installation-date)
function openDatePicker(inputId) {
    const el = document.getElementById(inputId);
    if (!el) return;
    el.focus();
    if (typeof el.showPicker === 'function') {
        try { el.showPicker(); } catch (e) { el.click(); }
    } else {
        el.click();
    }
}

// Open date picker for edit-date text field (Date & Time page); uses hidden type="date"
function openDatePickerForEditDate() {
    const textInput = document.getElementById('edit-date');
    const hiddenInput = document.getElementById('edit-date-picker-hidden');
    if (!textInput || !hiddenInput) return;
    // Parse DD-MM-YYYY to YYYY-MM-DD
    const val = (textInput.value || '').trim();
    if (val) {
        const parts = val.split('-');
        if (parts.length === 3) {
            const d = parseInt(parts[0], 10);
            const m = parseInt(parts[1], 10);
            const y = parseInt(parts[2], 10);
            if (!isNaN(d) && !isNaN(m) && !isNaN(y) && d >= 1 && d <= 31 && m >= 1 && m <= 12 && y >= 2000 && y <= 2100) {
                hiddenInput.value = `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
            }
        }
    }
    if (!hiddenInput.value) {
        const now = new Date();
        hiddenInput.value = now.getFullYear() + '-' + String(now.getMonth() + 1).padStart(2, '0') + '-' + String(now.getDate()).padStart(2, '0');
    }
    function onDateChange() {
        const v = hiddenInput.value;
        if (!v) return;
        const [y, m, d] = v.split('-');
        if (y && m && d) {
            textInput.value = String(parseInt(d, 10)).padStart(2, '0') + '-' + String(parseInt(m, 10)).padStart(2, '0') + '-' + y;
        }
        hiddenInput.removeEventListener('change', onDateChange);
    }
    hiddenInput.addEventListener('change', onDateChange);
    hiddenInput.focus();
    if (typeof hiddenInput.showPicker === 'function') {
        try { hiddenInput.showPicker(); } catch (e) { hiddenInput.click(); }
    } else {
        hiddenInput.click();
    }
}

async function applyDateTime() {
    const dateVal = (document.getElementById('edit-date').value || '').trim();
    const timeVal = (document.getElementById('edit-time').value || '').trim();

    if (!dateVal || !timeVal) {
        showModal('Error', 'Please enter both date and time.');
        return;
    }

    const [day, month, year] = dateVal.split('-').map(Number);
    const timeParts = timeVal.split(':');
    let hours = parseInt(timeParts[0], 10);
    let minutes = timeParts.length >= 2 ? parseInt(timeParts[1], 10) : 0;
    if (isNaN(hours)) hours = 0;
    if (isNaN(minutes)) minutes = 0;
    hours = Math.max(0, Math.min(23, hours));
    minutes = Math.max(0, Math.min(59, minutes));

    // Literal IST wall time as entered — no CST/+6 offset (that TapDensity hack
    // overwrote the DS1307 after a correct set and made the clock jump).
    const pad = function (n) { return String(n).padStart(2, '0'); };
    const dtStr = year + '-' + pad(month) + '-' + pad(day) + 'T' + pad(hours) + ':' + pad(minutes) + ':00';

    const roleHeader = (typeof window.currentUser !== 'undefined' && window.currentUser && window.currentUser.role)
        ? window.currentUser.role : ((typeof currentUser !== 'undefined' && currentUser && currentUser.role) ? currentUser.role : '');
    const headers = roleHeader ? { 'X-User-Role': roleHeader } : {};

    try {
        const r = await fetch('/api/set_datetime', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...headers },
            body: JSON.stringify({ datetime: dtStr })
        });
        if (!r.ok) {
            const err = await r.json().catch(function () { return {}; });
            throw new Error(err.error || 'Failed to set datetime');
        }
        updateDateTime();
        showModal('Success', 'Applied successfully.', function () {
            goBack();
        });
    } catch (e) {
        showModal('Error', 'Failed to update date and time: ' + (e.message || 'Unknown error'));
    }
}

// ===== ON-SCREEN KEYBOARD INTEGRATION =====
// Add click event listeners to all input fields to open keyboard
document.addEventListener('DOMContentLoaded', function () {
    // Function to attach keyboard to all text inputs
    function attachKeyboardToInputs() {
        // Updated selector to exclude select elements
        const inputs = document.querySelectorAll('input[type="text"], input[type="number"], .input-field:not(select), .param-value:not(select), #param-samples-modal-input, #backoff-modal-input, #delay-modal-input');
        inputs.forEach(input => {
            // Remove existing listeners to avoid duplicates
            input.removeEventListener('focus', input._keyboardFocusHandler);

            // Add focus handler
            input._keyboardFocusHandler = function () {
                if (input.disabled || input.readOnly) return;
                if (typeof window.openOSKForInput === 'function') {
                    window.openOSKForInput(input);
                }
            };

            input.addEventListener('focus', input._keyboardFocusHandler);
        });
    }

    // Make it global so we can call it if needed
    window.attachKeyboardToInputs = attachKeyboardToInputs;

    // Enforce 2 decimal places on blur for numeric inputs
    window.attachTwoDecimalEnforcement = function () {
        var selectors = '.param-value, .tolerance-input-field, #backoff-modal-input, #weight-entry-modal-input, #load-validation-expected-weight';
        document.querySelectorAll(selectors).forEach(function (inp) {
            if (inp._twoDecimalsBound) return;
            inp._twoDecimalsBound = true;
            inp.addEventListener('blur', function () {
                var v = this.value;
                if (v === '' || v === null) return;
                var n = parseFloat(v);
                if (!isNaN(n)) this.value = n.toFixed(2);
            });
        });
    };

    // Attach on initial load
    attachKeyboardToInputs();
    window.attachTwoDecimalEnforcement();

    // Re-attach when navigating between pages
    const originalGoToPageKb = goToPage;
    goToPage = function (pageName) {
        if (originalGoToPageKb) originalGoToPageKb(pageName);

        // Re-attach keyboard handlers after page change
        setTimeout(function () {
            attachKeyboardToInputs();
            if (typeof window.attachTwoDecimalEnforcement === 'function') window.attachTwoDecimalEnforcement();
        }, 200);
    };
});

// ===== PARAMETER SAMPLES & TOLERANCE MODAL =====
const labelToSamplesId = { Thickness: 'param-samples-thickness', Diameter: 'param-samples-diameter', Width: 'param-samples-width', Length: 'param-samples-length', Hardness: 'param-samples-hardness', Weight: 'param-samples-weight' };

function resolveParamSamplesId(paramLabel) {
    var label = String(paramLabel || '').trim();
    if (!label) return null;
    if (typeof currentShape !== 'undefined' && currentShape === 'oblong' && (label === 'Length' || label === 'Diameter')) {
        return 'param-samples-diameter';
    }
    return labelToSamplesId[label] || null;
}

function normalizeSamplesFieldValue(raw) {
    var s = String(raw == null ? '' : raw).trim();
    return s === '0' ? '' : s;
}

function focusInputWithOSK(inputEl) {
    if (!inputEl) return;
    setTimeout(function () {
        try {
            inputEl.focus();
            if (typeof window.openOSKForInput === 'function') {
                window.openOSKForInput(inputEl);
            }
        } catch (e) {
            console.warn('[OSK] focus failed:', e);
        }
    }, 80);
}

// Handle checkbox change event - trigger popup flow when checkbox is checked
function handleParameterCheckboxChange(paramLabel, checkboxElement) {
    if (checkboxElement.checked === true) {
        openParamConfigModal(paramLabel);
    } else {
        var samplesId = resolveParamSamplesId(paramLabel);
        if (samplesId) {
            const samplesEl = document.getElementById(samplesId);
            if (samplesEl) samplesEl.value = '';
        }
    }
}

function openParamConfigModal(paramLabel) {
    currentParamConfig = paramLabel;
    var samplesId = resolveParamSamplesId(paramLabel);
    const samplesEl = samplesId ? document.getElementById(samplesId) : null;
    const modalInput = document.getElementById('param-samples-modal-input');
    const modalTitle = document.getElementById('param-samples-modal-title');
    const modal = document.getElementById('param-samples-modal');
    if (modalTitle) modalTitle.textContent = 'Samples for ' + paramLabel;
    if (modalInput) {
        modalInput.value = samplesEl ? normalizeSamplesFieldValue(samplesEl.value) : '';
    }
    if (modal) modal.style.display = 'flex';
    focusInputWithOSK(modalInput);
}

function closeParamSamplesModal() {
    const modal = document.getElementById('param-samples-modal');
    if (modal) modal.style.display = 'none';
    // Don't clear currentParamConfig here - it's needed for the tolerance modal
}

function confirmParamSamples() {
    const modalInput = document.getElementById('param-samples-modal-input');
    const sampleSizeEl = document.getElementById('sample-size');
    const totalSampleSize = sampleSizeEl ? parseInt(sampleSizeEl.value, 10) : 0;
    const maxSamples = (totalSampleSize > 0 && totalSampleSize <= 100) ? totalSampleSize : 100;
    const rawVal = modalInput?.value?.trim();
    if (!rawVal) {
        kioskAlert('Please enter the number of samples for this parameter.');
        return;
    }
    let val = parseInt(modalInput.value, 10);
    if (isNaN(val) || val < 1) {
        kioskAlert('Please enter a valid sample count (1 or more).');
        return;
    }
    if (val > 100) {
        if (modalInput) modalInput.value = '100';
        if (typeof showAppModal === 'function') showAppModal('Max sample size is 100', 'Sample Size');
        else kioskAlert('Max sample size is 100');
        return;
    }
    if (val > maxSamples) {
        kioskAlert('The parameter sample cannot be more than the total sample size (' + maxSamples + ').');
        return;
    }
    const samplesId = resolveParamSamplesId(currentParamConfig);
    const samplesEl = samplesId ? document.getElementById(samplesId) : null;
    if (samplesEl) samplesEl.value = val;
    closeParamSamplesModal();
    if (currentTest === 'quick') {
        currentParamConfig = null;
        return;
    }
    const tolTitle = document.getElementById('param-tolerance-page-title');
    const nltEl = document.getElementById('param-tolerance-not-less-than');
    const nmtEl = document.getElementById('param-tolerance-not-more-than');
    const nominal = document.getElementById('param-tolerance-nominal');
    
    if (tolTitle && currentParamConfig) {
        tolTitle.textContent = 'Tolerance for ' + currentParamConfig;
    } else if (tolTitle) {
        tolTitle.textContent = 'Tolerance';
    }
    
    // Update nominal label based on parameter
    const nominalLabel = document.getElementById('nominal-label-text');
    if (nominalLabel) {
        const labelMap = {
            'Thickness': 'Nominal Thickness',
            'Diameter': 'Nominal Diameter',
            'Width': 'Nominal Width',
            'Length': 'Nominal Length',
            'Hardness': 'Nominal Hardness',
            'Weight': 'Nominal Weight'
        };
        nominalLabel.textContent = labelMap[currentParamConfig] || 'Nominal Value';
    }
    
    const tol = paramTolerances[currentParamConfig] || {};
    
    // Get parameter value from the form to pre-fill nominal
    const paramValueMap = {
        'Thickness': 'thickness-value',
        'Diameter': 'diameter-value',
        'Width': 'width-value',
        'Length': 'length-value',
        'Hardness': 'hardness-value',
        'Weight': 'weight-value'
    };
    const paramValueId = paramValueMap[currentParamConfig];
    const paramValueEl = paramValueId ? document.getElementById(paramValueId) : null;
    const paramValue = paramValueEl ? paramValueEl.value : '';
    
    if (nltEl) nltEl.value = (tol.notLessThan != null && tol.notLessThan !== '') ? String(tol.notLessThan) : '';
    if (nmtEl) nmtEl.value = (tol.notMoreThan != null && tol.notMoreThan !== '') ? String(tol.notMoreThan) : '';
    // Pre-fill nominal with parameter value if available, otherwise use saved value
    if (nominal) {
        nominal.value = paramValue || (tol.nominal !== undefined ? String(tol.nominal) : '');
    }
    
    // Set plausibility selection
    if (tol.plausibility) {
        selectPlausibility(tol.plausibility);
    } else {
        selectPlausibility('absolute'); // Default to absolute
    }
    
    if (typeof goToPage === 'function') goToPage('param-tolerance');
}

function closeParamToleranceModal() {
    currentParamConfig = null;
    if (typeof goToPage === 'function') goToPage('quick-test');
}

function cancelParamTolerance() {
    currentParamConfig = null;
    if (typeof goToPage === 'function') goToPage('quick-test');
}

function validateToleranceInput(value) {
    const trimmed = String(value || '').trim();
    if (!trimmed) return { valid: true };
    const numericRegex = /^-?\d*\.?\d*$/;
    if (!numericRegex.test(trimmed)) return { valid: false, message: 'Please enter numeric values only' };
    return { valid: true };
}

function validateToleranceInputField(inputEl) {
    if (!inputEl) return;
    const val = inputEl.value;
    const result = validateToleranceInput(val);
    const errEl = document.getElementById('param-tolerance-error');
    if (!result.valid) {
        inputEl.classList.add('tolerance-input-error');
        if (errEl) {
            errEl.textContent = result.message || 'Please enter numeric values only';
            errEl.style.display = 'block';
        }
        inputEl.value = val.replace(/[^0-9.\-]/g, '');
    } else {
        inputEl.classList.remove('tolerance-input-error');
        if (errEl) errEl.style.display = 'none';
        inputEl.value = val.replace(/[^0-9.\-]/g, '');
    }
}

function confirmParamTolerance() {
    const ids = ['param-tolerance-not-less-than', 'param-tolerance-not-more-than', 'param-tolerance-nominal'];
    const errEl = document.getElementById('param-tolerance-error');
    for (const id of ids) {
        const el = document.getElementById(id);
        const val = el?.value?.trim() || '';
        if (val) {
            const r = validateToleranceInput(val);
            if (!r.valid) {
                if (errEl) {
                    errEl.textContent = r.message || 'Please enter numeric values only';
                    errEl.style.display = 'block';
                }
                el?.classList.add('tolerance-input-error');
                el?.focus();
                return;
            }
        }
        el?.classList.remove('tolerance-input-error');
    }
    if (errEl) errEl.style.display = 'none';

    const nltRaw = document.getElementById('param-tolerance-not-less-than')?.value?.trim() || '';
    const nmtRaw = document.getElementById('param-tolerance-not-more-than')?.value?.trim() || '';
    const nominalRaw = document.getElementById('param-tolerance-nominal')?.value?.trim() || '';
    const notLessThan = nltRaw === '' ? null : parseFloat(nltRaw);
    const notMoreThan = nmtRaw === '' ? null : parseFloat(nmtRaw);
    const nominal = parseFloat(nominalRaw);
    const plausibility = document.getElementById('plausibility-absolute')?.classList.contains('active') ? 'absolute' : 'percentage';

    if (!nominalRaw || isNaN(nominal)) {
        if (errEl) {
            errEl.textContent = 'Please enter a nominal value.';
            errEl.style.display = 'block';
        }
        document.getElementById('param-tolerance-nominal')?.focus();
        return;
    }
    if (notLessThan == null && notMoreThan == null) {
        if (errEl) {
            errEl.textContent = 'Enter Not less than, Not more than, or both.';
            errEl.style.display = 'block';
        }
        return;
    }
    if (nltRaw !== '' && isNaN(notLessThan)) {
        if (errEl) {
            errEl.textContent = 'Not less than must be a number.';
            errEl.style.display = 'block';
        }
        return;
    }
    if (nmtRaw !== '' && isNaN(notMoreThan)) {
        if (errEl) {
            errEl.textContent = 'Not more than must be a number.';
            errEl.style.display = 'block';
        }
        return;
    }
    if (notLessThan != null && notMoreThan != null && notLessThan > notMoreThan) {
        if (errEl) {
            errEl.textContent = 'Not less than must be less than or equal to Not more than.';
            errEl.style.display = 'block';
        }
        return;
    }
    if (notLessThan != null && notLessThan > nominal) {
        if (errEl) {
            errEl.textContent = 'Not less than must be at or below nominal.';
            errEl.style.display = 'block';
        }
        return;
    }
    if (notMoreThan != null && notMoreThan < nominal) {
        if (errEl) {
            errEl.textContent = 'Not more than must be at or above nominal.';
            errEl.style.display = 'block';
        }
        return;
    }

    if (currentParamConfig) {
        paramTolerances[currentParamConfig] = {
            notLessThan: notLessThan,
            notMoreThan: notMoreThan,
            nominal: nominal,
            plausibility: plausibility
        };
        // Keep parameter nominal field in sync with tolerance page (used on test run cards)
        var paramValueMap = {
            'Thickness': 'thickness-value',
            'Diameter': 'diameter-value',
            'Width': 'width-value',
            'Length': 'length-value',
            'Hardness': 'hardness-value',
            'Weight': 'weight-value'
        };
        var paramValueId = paramValueMap[currentParamConfig];
        var paramValueEl = paramValueId ? document.getElementById(paramValueId) : null;
        if (paramValueEl) paramValueEl.value = String(nominal);
    }
    closeParamToleranceModal();
}

// Handle plausibility selection
function selectPlausibility(type) {
    const absoluteBtn = document.getElementById('plausibility-absolute');
    const percentageBtn = document.getElementById('plausibility-percentage');
    
    if (absoluteBtn && percentageBtn) {
        if (type === 'absolute') {
            absoluteBtn.classList.add('active');
            percentageBtn.classList.remove('active');
        } else {
            percentageBtn.classList.add('active');
            absoluteBtn.classList.remove('active');
        }
    }
}

// Toggle Custom Unit Input
function toggleUnitInput() {
    const select = document.getElementById('unit-selector');
    const input = document.getElementById('custom-unit-input');
    const displayContainer = document.getElementById('conversion-factor-display');

    if (select && input) {
        if (select.value === 'User Defined') {
            // Show the conversion factor popup immediately if no values are set
            // Otherwise, just show the display
            if (!input.value.trim() || customUnitConversionFactor === null) {
                showConversionFactorModal();
            } else {
                // Show display if values already exist
                updateConversionFactorDisplay(input.value.trim(), customUnitConversionFactor);
            }
        } else {
            input.style.display = 'none';
            input.value = ''; // Clear value
            // Hide conversion factor display
            if (displayContainer) displayContainer.style.display = 'none';
            // Clear conversion factor when switching away from User Defined
            const conversionFactorInput = document.getElementById('conversion-factor-input');
            const customUnitNameInput = document.getElementById('custom-unit-name-input');
            if (conversionFactorInput) conversionFactorInput.value = '';
            if (customUnitNameInput) customUnitNameInput.value = '';
            customUnitConversionFactor = null;
        }
    }
}

// Show conversion factor modal
function showConversionFactorModal() {
    const modal = document.getElementById('conversion-factor-modal');
    const customUnitInput = document.getElementById('custom-unit-input');
    const customUnitNameInput = document.getElementById('custom-unit-name-input');
    const conversionFactorInput = document.getElementById('conversion-factor-input');
    
    if (modal) {
        // Pre-fill unit name if it exists in the hidden input field
        if (customUnitNameInput && customUnitInput && customUnitInput.value.trim()) {
            customUnitNameInput.value = customUnitInput.value.trim();
        } else if (customUnitNameInput) {
            customUnitNameInput.value = '';
        }
        
        // Pre-fill conversion factor if it exists
        if (conversionFactorInput && typeof customUnitConversionFactor !== 'undefined' && customUnitConversionFactor !== null) {
            conversionFactorInput.value = String(customUnitConversionFactor);
        } else {
            if (conversionFactorInput) conversionFactorInput.value = '';
        }
        
        modal.style.display = 'flex';
        // Focus on unit name input after modal is shown (or conversion factor if unit name exists)
        setTimeout(() => {
            if (customUnitNameInput && customUnitNameInput.value.trim()) {
                if (conversionFactorInput) conversionFactorInput.focus();
            } else {
                if (customUnitNameInput) customUnitNameInput.focus();
            }
        }, 100);
    }
}

// Close conversion factor modal
function closeConversionFactorModal() {
    const modal = document.getElementById('conversion-factor-modal');
    const select = document.getElementById('unit-selector');
    
    if (modal) {
        modal.style.display = 'none';
        // Check if this was a new entry (no existing values) - if so, reset to default unit
        const customUnitInput = document.getElementById('custom-unit-input');
        const hadExistingValues = customUnitInput && customUnitInput.value.trim() && 
                                  customUnitConversionFactor !== null;
        
        if (!hadExistingValues && select) {
            // Reset to default unit only if there were no existing values
            const customUnitNameInput = document.getElementById('custom-unit-name-input');
            const conversionFactorInput = document.getElementById('conversion-factor-input');
            
            if (!customUnitNameInput || !customUnitNameInput.value.trim() || 
                !conversionFactorInput || !conversionFactorInput.value.trim()) {
                select.value = 'Newton (N)';
                if (customUnitInput) {
                    customUnitInput.style.display = 'none';
                    customUnitInput.value = '';
                }
                customUnitConversionFactor = null;
            }
        }
    }
}

// Confirm conversion factor
function confirmConversionFactor() {
    const conversionFactorInput = document.getElementById('conversion-factor-input');
    const customUnitNameInput = document.getElementById('custom-unit-name-input');
    const customUnitInput = document.getElementById('custom-unit-input');
    
    // Validate unit name
    if (!customUnitNameInput || !customUnitNameInput.value.trim()) {
        kioskAlert('Please enter a unit name');
        if (customUnitNameInput) customUnitNameInput.focus();
        return;
    }
    
    // Validate conversion factor
    if (!conversionFactorInput || !conversionFactorInput.value.trim()) {
        kioskAlert('Please enter a conversion factor');
        if (conversionFactorInput) conversionFactorInput.focus();
        return;
    }
    
    const factor = parseFloat(conversionFactorInput.value);
    if (isNaN(factor) || factor <= 0) {
        kioskAlert('Please enter a valid positive number for conversion factor');
        if (conversionFactorInput) conversionFactorInput.focus();
        return;
    }
    
    // Store unit name in the hidden input field
    const unitName = customUnitNameInput.value.trim();
    if (customUnitInput) {
        customUnitInput.value = unitName;
        customUnitInput.style.display = 'block';
    }
    
    // Store conversion factor globally
    customUnitConversionFactor = factor;
    
    // Update the display
    updateConversionFactorDisplay(unitName, factor);
    
    closeConversionFactorModal();
}

// Update conversion factor display
function updateConversionFactorDisplay(unitName, conversionFactor) {
    const displayContainer = document.getElementById('conversion-factor-display');
    const displayUnitName = document.getElementById('display-unit-name');
    const displayConversionFactor = document.getElementById('display-conversion-factor');
    
    if (displayContainer && displayUnitName && displayConversionFactor) {
        if (unitName && conversionFactor) {
            displayUnitName.textContent = unitName;
            displayConversionFactor.textContent = conversionFactor.toFixed(6);
            displayContainer.style.display = 'block';
        } else {
            displayContainer.style.display = 'none';
        }
    }
}

// ===== FACTORY SETTINGS FUNCTIONS =====
async function initFactorySettings() {
    try {
        const screen = document.getElementById('page-factory-settings');
        if (!screen) return;

        // Wait a bit to ensure screen is visible
        await new Promise(resolve => setTimeout(resolve, 50));

        // Load saved factory settings from API
        let settings = {};
        try {
            const result = await apiRequest('/api/data/factory-settings');
            settings = result.settings || {};
        } catch (e) {
            console.warn('Failed to load factory settings from API:', e);
            // Fallback to localStorage
            const stored = localStorage.getItem('factorySettings');
            settings = stored ? JSON.parse(stored) : {};
        }

        // Populate all fields with saved data (or leave empty if first launch)
        const companyNameEl = document.getElementById('factory-company-name');
        const companyLocationEl = document.getElementById('factory-company-location');
        const serialNoEl = document.getElementById('factory-serial-no');
        const modelNoEl = document.getElementById('factory-model-no');
        const instrumentIdEl = document.getElementById('factory-instrument-id');
        const installationDateEl = document.getElementById('factory-installation-date');
        const firmwareEl = document.getElementById('factory-firmware');
        const installedByEl = document.getElementById('factory-installed-by');
        const loadCellRangeEl = document.getElementById('factory-load-cell-range');
        const maxRecipesEl = document.getElementById('factory-max-recipes');
        const maxUsersEl = document.getElementById('factory-max-users');
        const maxAdminsEl = document.getElementById('factory-max-admins');
        const maxSupervisorsEl = document.getElementById('factory-max-supervisors');
        const maxQaEl = document.getElementById('factory-max-qa');

        if (companyNameEl) companyNameEl.value = settings.companyName || '';
        if (companyLocationEl) companyLocationEl.value = settings.companyLocation || '';
        if (serialNoEl) serialNoEl.value = settings.serialNo || '';
        if (modelNoEl) modelNoEl.value = settings.modelNo || '';
        if (instrumentIdEl) instrumentIdEl.value = settings.instrumentId || '';
        if (installationDateEl) installationDateEl.value = settings.installationDate || '';
        if (firmwareEl) firmwareEl.value = 'RD-THT v1.0.0';
        if (installedByEl) installedByEl.value = settings.installedBy || '';
        if (loadCellRangeEl) loadCellRangeEl.value = String(settings.loadCellRange || 500);
        var pwdDaysEl = document.getElementById('factory-password-reset-days');
        if (pwdDaysEl) pwdDaysEl.value = String(settings.passwordResetPeriodDays != null ? settings.passwordResetPeriodDays : 30);
        var autoEl = document.getElementById('factory-auto-logout-minutes');
        if (autoEl) autoEl.value = String(settings.autoLogoutMinutes != null ? settings.autoLogoutMinutes : 0);
        var bioEl = document.getElementById('factory-biometric-enabled');
        if (bioEl) bioEl.value = (settings.biometricEnabled === false || settings.biometricEnabled === 'disabled') ? 'disabled' : 'enabled';
        if (typeof applyFactoryAutoLogoutSetting === 'function') applyFactoryAutoLogoutSetting(settings);

        if (maxRecipesEl) maxRecipesEl.value = String(settings.maxRecipes || 150);
        if (maxUsersEl) maxUsersEl.value = String(settings.maxUsers || 10);
        if (maxAdminsEl) maxAdminsEl.value = String(settings.maxAdmins || 2);
        if (maxSupervisorsEl) maxSupervisorsEl.value = String(settings.maxSupervisors || 3);
        if (maxQaEl) maxQaEl.value = String(settings.maxQa != null ? settings.maxQa : 3);

        console.log('[Factory Settings] Initialized with settings:', settings);
    } catch (e) {
        console.error('Error initializing factory settings:', e);
    }
}

async function saveFactorySettings() {
    console.log('[Factory Settings] Save button clicked');
    
    // Check RBAC permission (prefer full user object so Factory username is recognized)
    if (typeof canPerformAction === 'function') {
        const roleOrUser = (typeof window !== 'undefined' && window.currentUser)
            ? window.currentUser
            : (typeof getCurrentRole === 'function' ? getCurrentRole() : null);
        if (!canPerformAction(roleOrUser, 'factory-settings', 'save')) {
            kioskAlert('You do not have permission to save factory settings.');
            return;
        }
    }
    
    try {
        // Collect all form field values
        const companyNameEl = document.getElementById('factory-company-name');
        const companyLocationEl = document.getElementById('factory-company-location');
        const serialNoEl = document.getElementById('factory-serial-no');
        const modelNoEl = document.getElementById('factory-model-no');
        const instrumentIdEl = document.getElementById('factory-instrument-id');
        const installationDateEl = document.getElementById('factory-installation-date');
        const firmwareEl = document.getElementById('factory-firmware');
        const installedByEl = document.getElementById('factory-installed-by');
        const loadCellRangeEl = document.getElementById('factory-load-cell-range');
        const maxRecipesEl = document.getElementById('factory-max-recipes');
        const maxUsersEl = document.getElementById('factory-max-users');
        const maxAdminsEl = document.getElementById('factory-max-admins');
        const maxSupervisorsEl = document.getElementById('factory-max-supervisors');
        const maxQaEl = document.getElementById('factory-max-qa');

        const companyName = companyNameEl && companyNameEl.value ? companyNameEl.value.trim() : '';
        const companyLocation = companyLocationEl && companyLocationEl.value ? companyLocationEl.value.trim() : '';
        const serialNo = serialNoEl && serialNoEl.value ? serialNoEl.value.trim() : '';
        const modelNo = modelNoEl && modelNoEl.value ? modelNoEl.value.trim() : '';
        const instrumentId = instrumentIdEl && instrumentIdEl.value ? instrumentIdEl.value.trim() : '';
        const installationDate = installationDateEl && installationDateEl.value ? installationDateEl.value : '';
        const firmware = 'RD-THT v1.0.0';
        const installedBy = installedByEl && installedByEl.value ? installedByEl.value.trim() : '';
        const loadCellRange = parseInt(loadCellRangeEl?.value || 500, 10);
        const maxRecipes = Math.max(1, Math.min(999, parseInt(maxRecipesEl?.value || 150, 10)));
        const maxUsers = Math.max(1, Math.min(999, parseInt(maxUsersEl?.value || 10, 10)));
        const maxAdmins = Math.max(1, Math.min(99, parseInt(maxAdminsEl?.value || 2, 10)));
        const maxSupervisors = Math.max(1, Math.min(99, parseInt(maxSupervisorsEl?.value || 3, 10)));
        const maxQa = Math.max(1, Math.min(99, parseInt(maxQaEl?.value || 3, 10)));
        const passwordResetPeriodDays = Math.max(1, Math.min(3650, parseInt((document.getElementById('factory-password-reset-days') || {}).value || 30, 10) || 30));
        const autoLogoutMinutes = Math.max(0, Math.min(10080, parseInt((document.getElementById('factory-auto-logout-minutes') || {}).value || '0', 10) || 0));
        const biometricEnabled = ((document.getElementById('factory-biometric-enabled') || {}).value || 'enabled') !== 'disabled';

        // Validate required fields
        if (!companyName || !companyLocation) {
            kioskAlert('Company Name and Location are required');
            return;
        }

        if (![300, 500, 800].includes(loadCellRange)) {
            kioskAlert('Load Cell Range must be 300, 500, or 800 N');
            return;
        }

        // Confirm save with app UX modal (no Cancel button)
        showModal(
            'Save Factory Settings',
            'Are you sure you want to save these factory settings?',
            async function (confirmed) {
                if (!confirmed) return;
                try {
                    const data = {
                        companyName,
                        companyLocation,
                        serialNo,
                        modelNo,
                        instrumentId,
                        installationDate,
                        firmware,
                        installedBy,
                        loadCellRange,
                        maxRecipes,
                        maxUsers,
                        maxAdmins,
                        maxSupervisors,
                        maxQa,
                        passwordResetPeriodDays,
                        autoLogoutMinutes,
                        biometricEnabled
                    };  

                    var saveResult = await apiRequest('/api/data/factory-settings', {
                        method: 'POST',
                        body: JSON.stringify(data)
                    });
                    if (saveResult && saveResult.settings) {
                        data.maxQa = saveResult.settings.maxQa != null ? saveResult.settings.maxQa : data.maxQa;
                    }

                    try {
                        localStorage.setItem('factorySettings', JSON.stringify(saveResult && saveResult.settings ? saveResult.settings : data));
                    } catch (e) {
                        console.warn('Failed to save factory settings to localStorage:', e);
                    }

                    await updateFactorySettingsDisplays();
                    if (typeof initFactorySettings === 'function') {
                        try { await initFactorySettings(); } catch (e) { /* ignore */ }
                    }

                    kioskAlert('Factory settings saved successfully');
                    _navigatingAfterSave = true;
                    setTimeout(() => {
                        goToPage('settings');
                    }, 500);

                } catch (e) {
                    console.error('[Factory Settings] Error saving factory settings:', e);
                    kioskAlert('Failed to save factory settings: ' + (e && e.message ? e.message : 'Unknown error'));
                }
            },
            true,   
            false
        );
    } catch (e) {
        console.error('[Factory Settings] Error saving factory settings:', e);
        kioskAlert('Failed to save factory settings: ' + (e && e.message ? e.message : 'Unknown error'));
    }
}

async function updateFactorySettingsDisplays() {
    try {
        let factorySettings = {};
        try {
            const result = await apiRequest('/api/data/factory-settings');
            factorySettings = result.settings || {};
        } catch (e) {
            console.warn('Failed to load factory settings from API:', e);
            // Fallback to localStorage
            const stored = localStorage.getItem('factorySettings');
            factorySettings = stored ? JSON.parse(stored) : {};
        }

        // Update login page: Model No and Serial No
        const modelNo = (factorySettings.modelNo || '').trim();
        const serialNo = (factorySettings.serialNo || '').trim();
        const hasDeviceInfo = modelNo || serialNo;

        const loginFooterInfo = document.getElementById('login-footer-info');
        const loginFooterModelNo = document.getElementById('login-footer-model-no');
        const loginFooterSerialNo = document.getElementById('login-footer-serial-no');

        if (loginFooterInfo && loginFooterModelNo && loginFooterSerialNo) {
            loginFooterModelNo.textContent = modelNo || '--';
            loginFooterSerialNo.textContent = serialNo || '--';
            loginFooterInfo.style.display = hasDeviceInfo ? 'block' : 'none';
        }

        console.log('[Factory Settings] Updated displays with settings:', factorySettings);
    } catch (e) {
        console.error('Error updating factory settings displays:', e);
    }
}


/* ===== CFR compliance (ported from Friability/TapDensity shell) ===== */
var factoryAutoLogoutMinutes = 0;
var _autoLogoutLastActivityMs = 0;
var _autoLogoutIntervalId = null;
var _autoLogoutListenersAttached = false;
var _autoLogoutActivityThrottleMs = 0;
var biometricEnabledSetting = true;

function normalizeBiometricEnabled(v) {
    if (v === false || v === 0 || v === '0' || v === 'disabled' || v === 'off' || v === 'no') return false;
    return true;
}

function applyBiometricSetting(enabled) {
    biometricEnabledSetting = normalizeBiometricEnabled(enabled);
    var loginDivider = document.getElementById('login-divider');
    var loginBtn = document.getElementById('login-biometric-btn');
    if (loginDivider) loginDivider.style.display = biometricEnabledSetting ? '' : 'none';
    if (loginBtn) {
        loginBtn.style.display = biometricEnabledSetting ? '' : 'none';
        loginBtn.disabled = !biometricEnabledSetting;
    }
}

function applyFactoryAutoLogoutSetting(settings) {
    var raw = settings && settings.autoLogoutMinutes != null ? settings.autoLogoutMinutes : 0;
    var n = parseInt(raw, 10);
    if (isNaN(n) || n < 0) n = 0;
    factoryAutoLogoutMinutes = Math.min(10080, n);
    if (settings) applyBiometricSetting(settings.biometricEnabled);
    if (factoryAutoLogoutMinutes < 1) {
        stopAutoLogoutWatcher();
        return;
    }
    markAutoLogoutActivity();
    ensureAutoLogoutWatcher();
}

function isKioskExportInProgress() {
    if (window._kioskExportInProgress === true) return true;
    try {
        var overlay = document.getElementById('loading-modal');
        if (overlay && overlay.style.display && overlay.style.display !== 'none') {
            var titleEl = document.getElementById('loading-modal-title');
            var title = titleEl ? String(titleEl.textContent || '').toLowerCase() : '';
            if (title.indexOf('export') !== -1) return true;
        }
    } catch (e) {}
    return false;
}

function beginKioskExportGuard() {
    window._kioskExportInProgress = true;
    markAutoLogoutActivity();
}

function endKioskExportGuard() {
    window._kioskExportInProgress = false;
    markAutoLogoutActivity();
}

function isOnTestValidationOrCalibrationPage() {
    try {
        var active = document.querySelector('.page.active');
        var id = active && active.id ? String(active.id) : '';
        if (!id) return false;
        // Test run / setup screens
        if (
            id === 'page-test-run' ||
            id === 'page-quick-test' ||
            id === 'page-shape-selection'
        ) {
            return true;
        }
        // Validation & calibration screens (including hubs / result)
        if (
            id === 'page-validate' ||
            id === 'page-validate-type-select' ||
            id === 'page-calibration-type-select' ||
            id === 'page-load-validation' ||
            id === 'page-distance-validation' ||
            id === 'page-distance-validation-result' ||
            id === 'page-load-calibration' ||
            id === 'page-distance-zero-calibration'
        ) {
            return true;
        }
        // Pending approval after a run — already gated, but keep session while locked on preview
        if (id === 'page-report-preview' && typeof hasActiveReportApprovalGate === 'function' && hasActiveReportApprovalGate()) {
            return true;
        }
    } catch (e) {}
    return false;
}

function isAutoLogoutRunBlocked() {
    // Never auto-logout on test / validation / calibration pages (even if waiting idle).
    if (isOnTestValidationOrCalibrationPage()) return true;
    // Hardness: use isOperationRunning (testRunActive + val/cal flags).
    try {
        if (typeof isOperationRunning === 'function' && isOperationRunning()) return true;
    } catch (e) {}
    try {
        if (typeof testRunActive !== 'undefined' && testRunActive) return true;
    } catch (e) {}
    try {
        if (typeof isValidationOrCalibrationRunning === 'function' && isValidationOrCalibrationRunning()) return true;
    } catch (e) {}
    if (typeof hasActiveReportApprovalGate === 'function' && hasActiveReportApprovalGate()) return true;
    // Do not auto-logout while USB/report/audit export is running.
    if (isKioskExportInProgress()) return true;
    return false;
}

function markAutoLogoutActivity() {
    _autoLogoutLastActivityMs = Date.now();
}

/** High-frequency activity (scroll/touchmove) — still resets idle timer like phone screen-off. */
function markAutoLogoutActivityThrottled() {
    var now = Date.now();
    if (now - _autoLogoutActivityThrottleMs < 400) return;
    _autoLogoutActivityThrottleMs = now;
    markAutoLogoutActivity();
}

function ensureAutoLogoutListeners() {
    if (_autoLogoutListenersAttached) return;
    _autoLogoutListenersAttached = true;
    var opts = { capture: true, passive: true };
    // Discrete interactions (tap / click / key) — same as phone wake.
    ['pointerdown', 'touchstart', 'click', 'keydown'].forEach(function (ev) {
        document.addEventListener(ev, markAutoLogoutActivity, opts);
    });
    // Continuous interaction while finger is down / scrolling.
    ['touchmove', 'pointermove', 'wheel', 'scroll'].forEach(function (ev) {
        document.addEventListener(ev, markAutoLogoutActivityThrottled, opts);
    });
}

function stopAutoLogoutWatcher() {
    if (_autoLogoutIntervalId != null) {
        clearInterval(_autoLogoutIntervalId);
        _autoLogoutIntervalId = null;
    }
}

function ensureAutoLogoutWatcher() {
    ensureAutoLogoutListeners();
    if (!window.currentUser || !(window.currentUser.username || window.currentUser.name)) {
        stopAutoLogoutWatcher();
        return;
    }
    if (factoryAutoLogoutMinutes < 1) {
        stopAutoLogoutWatcher();
        return;
    }
    markAutoLogoutActivity();
    if (_autoLogoutIntervalId != null) return;
    _autoLogoutIntervalId = setInterval(autoLogoutTick, 10000);
}

function autoLogoutTick() {
    if (!window.currentUser || !(window.currentUser.username || window.currentUser.name)) {
        stopAutoLogoutWatcher();
        return;
    }
    // Never auto-logout while test / validation / calibration / export is active.
    if (isAutoLogoutRunBlocked()) { markAutoLogoutActivity(); return; }
    if (factoryAutoLogoutMinutes < 1) return;
    if (Date.now() - _autoLogoutLastActivityMs >= factoryAutoLogoutMinutes * 60000) {
        // Re-check immediately before firing (race with Start / export).
        if (isAutoLogoutRunBlocked()) { markAutoLogoutActivity(); return; }
        stopAutoLogoutWatcher();
        performAutoLogoutDueToInactivity();
    }
}

function performAutoLogoutDueToInactivity() {
    if (isAutoLogoutRunBlocked()) { markAutoLogoutActivity(); ensureAutoLogoutWatcher(); return; }
    var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
    var req = (typeof apiRequest === 'function')
        ? apiRequest(base + '/api/data/auth/logout', { method: 'POST', body: { reason: 'inactivity' } })
        : fetch(base + '/api/data/auth/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reason: 'inactivity' }) });
    Promise.resolve(req).catch(function () {});
    window.currentUser = null;
    try { localStorage.removeItem('currentUser'); } catch (e) {}
    if (typeof showLoginScreen === 'function') showLoginScreen();
    else if (typeof goToPage === 'function') goToPage('login');
    setTimeout(function () {
        if (typeof showAppModal === 'function') showAppModal('You were logged out due to inactivity.', 'Session');
        else kioskAlert('You were logged out due to inactivity.');
    }, 200);
}


function updateSettingsVisibility() {
    var u = window.currentUser;
    var role = typeof getCurrentRole === 'function' ? getCurrentRole() : '';
    var rl = String(role || '').toLowerCase();
    function showIf(sel, featureKey) {
        var el = document.querySelector(sel);
        if (!el) return;
        var ok = u && typeof canAccess === 'function' ? canAccess(u, featureKey) : false;
        el.style.display = ok ? '' : 'none';
    }
    showIf('.settings-datetime', 'edit-datetime');
    showIf('.settings-user-groups', 'user-manage');
    document.querySelectorAll('.settings-card.settings-recipes').forEach(function (recipesCard) {
        if (recipesCard.id === 'export-audit-trails-card') return;
        var showRecipes = u && typeof canAccess === 'function' && (
            canAccess(u, 'recipe-list') ||
            canAccess(u, 'recipe-manage') ||
            canAccess(u, 'recipe-approve')
        );
        recipesCard.style.display = showRecipes ? '' : 'none';
    });
    var disableCard = document.querySelector('.settings-disable');
    if (disableCard) {
        var showDisable =
            rl === 'factory' ||
            (u && typeof canAccess === 'function' && (
                canAccess(u, 'disable-recipes') ||
                canAccess(u, 'recipe-manage') ||
                canAccess(u, 'recipe-enable') ||
                canAccess(u, 'recipe-approve')
            ));
        disableCard.style.display = showDisable ? '' : 'none';
    }
    var valCard = document.querySelector('.settings-validation');
    if (valCard) {
        var showVal = u && typeof canAccessValidationOrCalibration === 'function'
            ? canAccessValidationOrCalibration(u)
            : (u && typeof canAccess === 'function' && canAccess(u, 'validation-test'));
        valCard.style.display = showVal ? '' : 'none';
    }
    var factoryCard = document.querySelector('.settings-factory');
    if (factoryCard) factoryCard.style.display = rl === 'factory' ? '' : 'none';
    var resetCard = document.querySelector('.settings-reset');
    if (resetCard) resetCard.style.display = rl === 'factory' ? '' : 'none';
    var ipCard = document.querySelector('.settings-ip-configure');
    if (ipCard) ipCard.style.display = '';
}

function exportFromSelection(type) {
    if (type === 'audit') {
        if (typeof exportAuditTrails === 'function') exportAuditTrails();
        return;
    }
    // Reports card = every approved/aborted report (test + validation + calibration).
    if (typeof currentReportFilter !== 'undefined') currentReportFilter = 'all';
    if (typeof exportFilteredReports === 'function') {
        exportFilteredReports();
        return;
    }
    goToPage('reports');
}

function _escapeIpConfigureText(value) {
    return String(value == null ? '' : value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
}

function _renderIpConfigureList(payload) {
    var listEl = document.getElementById('ip-configure-list');
    if (!listEl) return;
    if (!payload || payload.ok === false) {
        var errMsg = (payload && (payload.error || payload.message)) ? (payload.error || payload.message) : 'Could not load network information.';
        listEl.innerHTML = '<div class="ip-configure-error">' + _escapeIpConfigureText(errMsg) + '</div>';
        return;
    }
    var wlan = payload.wlan != null && payload.wlan !== '' ? String(payload.wlan) : null;
    var lan = payload.lan != null && payload.lan !== '' ? String(payload.lan) : null;
    if (!wlan && !lan) {
        listEl.innerHTML = '<div class="ip-configure-empty">No IP address found. Check that this device is connected to the LAN or WLAN.</div>';
        return;
    }
    var rows = [
        { label: 'WLAN', address: wlan || '—' },
        { label: 'LAN', address: lan || '—' }
    ];
    var html = '';
    rows.forEach(function (row) {
        html += '<div class="ip-configure-row">' +
            '<span class="ip-configure-iface">' + _escapeIpConfigureText(row.label) + '</span>' +
            '<span class="ip-configure-address">' + _escapeIpConfigureText(row.address) + '</span>' +
            '</div>';
    });
    listEl.innerHTML = html;
}

function refreshIpConfigureAddresses() {
    var listEl = document.getElementById('ip-configure-list');
    var refreshBtn = document.querySelector('.btn-refresh-ip-configure');
    if (listEl) {
        listEl.innerHTML = '<div class="ip-configure-loading">Loading addresses…</div>';
    }
    if (refreshBtn) refreshBtn.disabled = true;
    var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
    fetch(base + '/api/system/network-addresses')
        .then(function (res) {
            return res.json().catch(function () { return { ok: false, error: 'Invalid response from server.' }; })
                .then(function (data) {
                    if (!res.ok && data && !data.error) {
                        data.ok = false;
                        data.error = data.error || ('Request failed (' + res.status + ').');
                    }
                    return data;
                });
        })
        .then(function (data) {
            _renderIpConfigureList(data);
        })
        .catch(function () {
            _renderIpConfigureList({ ok: false, error: 'Could not reach the device network service.' });
        })
        .finally(function () {
            if (refreshBtn) refreshBtn.disabled = false;
        });
}

function formatDisabledRecipeTimestamp(iso) {
    if (!iso) return '--';
    try {
        var d = new Date(iso);
        if (isNaN(d.getTime())) return String(iso);
        var dd = String(d.getDate()).padStart(2, '0');
        var mm = String(d.getMonth() + 1).padStart(2, '0');
        var yyyy = d.getFullYear();
        var hh = String(d.getHours()).padStart(2, '0');
        var mi = String(d.getMinutes()).padStart(2, '0');
        return dd + '/' + mm + '/' + yyyy + ' ' + hh + ':' + mi;
    } catch (e) {
        return String(iso);
    }
}

function loadDisableRecipes() {
    var msgEl = document.getElementById('disable-recipes-message');
    var tableEl = document.querySelector('#page-disable-recipes .manage-recipes-table');
    var tbody = document.getElementById('disable-recipes-table-body');
    if (!tbody) return;
    tbody.innerHTML = '';
    var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
    var req = (typeof apiRequest === 'function')
        ? apiRequest(base + '/api/data/recipes/disabled')
        : fetch(base + '/api/data/recipes/disabled').then(function (r) { return r.json(); });
    Promise.resolve(req).then(function (data) {
        var disabled = (data && data.recipes) ? data.recipes : [];
        if (!disabled.length) {
            if (msgEl) {
                msgEl.textContent = 'No disabled recipes.';
                msgEl.style.display = '';
            }
            if (tableEl) tableEl.style.display = 'none';
            return;
        }
        if (msgEl) msgEl.style.display = 'none';
        if (tableEl) tableEl.style.display = '';
        disabled.forEach(function (r) {
            var tr = document.createElement('tr');
            var name = r.productName || r.name || '--';
            var shape = r.shape || r.tabletShape || '--';
            var disabledBy = r.disabledBy || r.disabledByUsername || '--';
            var disabledAt = formatDisabledRecipeTimestamp(r.disabledAt);
            var id = r.id;
            var canEnable = window.currentUser && typeof canAccess === 'function' &&
                (canAccess(window.currentUser, 'recipe-enable') || canAccess(window.currentUser, 'disable-recipes') || canAccess(window.currentUser, 'recipe-manage') || canAccess(window.currentUser, 'recipe-approve'));
            var actions = canEnable
                ? ('<button type="button" class="btn btn-primary btn-sm" onclick="enableDisabledRecipe(' + id + ')">Enable</button>')
                : '--';
            tr.innerHTML =
                '<td>' + name + '</td>' +
                '<td>' + shape + '</td>' +
                '<td>' + disabledBy + '</td>' +
                '<td>' + disabledAt + '</td>' +
                '<td class="actions-cell">' + actions + '</td>';
            tbody.appendChild(tr);
        });
    }).catch(function (err) {
        if (msgEl) {
            msgEl.textContent = 'Unable to load disabled recipes.';
            msgEl.style.display = '';
        }
        if (tableEl) tableEl.style.display = 'none';
    });
}

async function enableDisabledRecipe(recipeId) {
    if (recipeId == null) return;
    var id = parseInt(recipeId, 10);
    if (isNaN(id) || id < 1) return;
    var role = typeof getCurrentRole === 'function' ? String(getCurrentRole() || '').toLowerCase() : '';
    var token = '';
    try {
        if (role !== 'factory') {
            if (typeof openApprovalVerifyModal !== 'function') {
                if (typeof showAppModal === 'function') showAppModal('Approval verification UI is unavailable.', 'Enable Recipe');
                else kioskAlert('Approval verification UI is unavailable.');
                return;
            }
            var opts = (typeof _approvalVerifyModalOptionsForRecipeEnable === 'function')
                ? _approvalVerifyModalOptionsForRecipeEnable()
                : {
                    purpose: 'recipe_enable',
                    titleText: 'Recipe enable approval required',
                    subtitleText: 'Enter credentials for a user with Recipe approval or Create Recipe / management permission.',
                    usernameLabelText: 'Approver username',
                    usernamePlaceholder: 'Approver username',
                    emptyCredentialsMessage: 'Enter approver username and password.'
                };
            token = await openApprovalVerifyModal(opts);
            if (!token) {
                if (typeof showAppModal === 'function') showAppModal('Enable cancelled — approval is required.', 'Enable Recipe');
                else kioskAlert('Enable cancelled — approval is required.');
                return;
            }
        }
        var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
        var headers = token ? { 'X-Approval-Verify-Token': token } : {};
        await apiRequest(base + '/api/data/recipes/' + id + '/enable', {
            method: 'POST',
            headers: headers,
            body: {}
        });
        if (typeof showAppModal === 'function') showAppModal('Recipe re-enabled. It is available again under Manage Recipe.', 'Disabled Recipes');
        else kioskAlert('Recipe re-enabled.');
        loadDisableRecipes();
        if (typeof displayRecipeList === 'function') displayRecipeList();
    } catch (e) {
        var msg = (e && e.message) ? e.message : 'Enable failed';
        if (typeof showAppModal === 'function') showAppModal(msg, 'Disabled Recipes');
        else kioskAlert(msg);
    }
}


function canViewAuditLog() {
    var u = window.currentUser;
    if (!u) return false;
    if (String(u.role || '').toLowerCase() === 'factory') return true;
    if (typeof userHasInternalKey === 'function') return userHasInternalKey(u, 'audit-view');
    if (typeof canAccess === 'function') return canAccess(u, 'audit-view');
    return false;
}

function initAuditReportsVisibility() {
    // Prefer full hub visibility (reports icons vs audit icon) when available.
    if (typeof refreshReportsActionButtons === 'function') {
        refreshReportsActionButtons();
        return;
    }
    var auditBtn = document.querySelector('.reports-filter-audit');
    if (auditBtn) auditBtn.style.display = canViewAuditLog() ? '' : 'none';
}

function _clearLoginPasswordField() {
    var loginPwd = document.getElementById('login-pwd');
    if (loginPwd) loginPwd.value = '';
}

function _ensureCurrentPasswordFieldVisible() {
    // Admin unlock/enable hides this wrap; user mandatory/expired/profile reset must show all 3 fields.
    if (window._passwordResetScreenMode === 'admin-unlock') return;
    var oldWrap = document.getElementById('expired-reset-old-password-wrap');
    if (oldWrap) oldWrap.style.display = '';
}

function _preparePasswordResetFields(username, focusId) {
    // Clear login password so Chromium does not autofill reset fields from it.
    _clearLoginPasswordField();
    _ensureCurrentPasswordFieldVisible();
    var userEl = document.getElementById('expired-reset-username');
    var oldEl = document.getElementById('expired-reset-old-password');
    var newEl = document.getElementById('expired-reset-new-password');
    var confEl = document.getElementById('expired-reset-confirm-password');
    if (userEl) userEl.value = username || '';
    // Never pre-fill password fields (default/expired/mandatory). Autofill from login
    // or leftover DOM values made Current/New/Confirm appear filled after first login.
    if (oldEl) oldEl.value = '';
    if (newEl) newEl.value = '';
    if (confEl) confEl.value = '';
    var focusEl = focusId ? document.getElementById(focusId) : oldEl;
    if (focusEl && typeof focusEl.focus === 'function') focusEl.focus();
}

function showPasswordExpiredResetScreen(username, oldPassword) {
    window._passwordExpiredUsername = username || '';
    window._mandatoryPasswordResetPending = false;
    window._passwordResetScreenMode = 'expired';
    var titleEl = document.getElementById('password-reset-page-title');
    var subEl = document.getElementById('password-reset-page-subtitle');
    if (titleEl) titleEl.textContent = 'Reset Expired Password';
    if (subEl) subEl.textContent = 'Your password has expired. Enter current, new, and confirm password to continue.';
    if (typeof _ensureCurrentPasswordFieldVisible === 'function') _ensureCurrentPasswordFieldVisible();
    var login = document.getElementById('page-login');
    var app = document.querySelector('.app-container');
    if (login) login.style.display = 'none';
    if (app) app.style.display = 'flex';
    if (typeof goToPage === 'function') goToPage('password-expired-reset');
    // oldPassword arg kept for call-site compat; do not inject into the form.
    void oldPassword;
    setTimeout(function () {
        _preparePasswordResetFields(username, 'expired-reset-old-password');
    }, 60);
    // Chromium may autofill after first paint; clear again once.
    setTimeout(function () {
        _preparePasswordResetFields(username, null);
    }, 350);
}

function showMandatoryPasswordResetScreen(username) {
    window._passwordExpiredUsername = username || '';
    window._mandatoryPasswordResetPending = true;
    window._passwordResetScreenMode = 'mandatory';
    var titleEl = document.getElementById('password-reset-page-title');
    var subEl = document.getElementById('password-reset-page-subtitle');
    if (titleEl) titleEl.textContent = 'Reset your password';
    if (subEl) subEl.textContent = 'Enter your current (temporary) password, then create and confirm a new password before you can use the app.';
    if (typeof _ensureCurrentPasswordFieldVisible === 'function') _ensureCurrentPasswordFieldVisible();
    var login = document.getElementById('page-login');
    var app = document.querySelector('.app-container');
    if (login) login.style.display = 'none';
    if (app) app.style.display = 'flex';
    if (typeof goToPage === 'function') goToPage('password-expired-reset');
    setTimeout(function () {
        _preparePasswordResetFields(username, 'expired-reset-old-password');
    }, 60);
    setTimeout(function () {
        _preparePasswordResetFields(username, null);
    }, 350);
}

function showProfilePasswordResetScreen(username) {
    window._passwordExpiredUsername = username || '';
    window._mandatoryPasswordResetPending = false;
    window._passwordResetScreenMode = 'profile';
    var titleEl = document.getElementById('password-reset-page-title');
    var subEl = document.getElementById('password-reset-page-subtitle');
    var oldWrap = document.getElementById('expired-reset-old-password-wrap');
    if (titleEl) titleEl.textContent = 'Change Password';
    if (subEl) subEl.textContent = 'Enter current password and choose a new one.';
    if (oldWrap) oldWrap.style.display = '';
    if (typeof goToPage === 'function') goToPage('password-expired-reset');
    setTimeout(function () {
        _preparePasswordResetFields(username, 'expired-reset-old-password');
    }, 60);
    setTimeout(function () {
        _preparePasswordResetFields(username, null);
    }, 350);
}

function showAdminUnlockPasswordResetScreen(memberId, username, opts) {
    opts = opts || {};
    window._adminUnlockMemberId = memberId;
    window._passwordExpiredUsername = username || '';
    window._passwordResetScreenMode = 'admin-unlock';
    window._adminTempPasswordRestoreStatus = opts.restoreStatus || 'locked';
    window._adminTempPasswordContext = opts.context || 'unlock';
    window._mandatoryPasswordResetPending = false;
    var titleEl = document.getElementById('password-reset-page-title');
    var subEl = document.getElementById('password-reset-page-subtitle');
    var oldWrap = document.getElementById('expired-reset-old-password-wrap');
    var cancelBtn = document.getElementById('password-reset-cancel-btn');
    if (titleEl) titleEl.textContent = 'Set Temporary Password';
    if (subEl) {
        subEl.textContent = (opts.context === 'enable')
            ? 'Account enabled. Set a temporary password for this profile. The user must change it on next login.'
            : 'Account unlocked. Set a temporary password for this profile. The user must change it on next login.';
    }
    if (oldWrap) oldWrap.style.display = 'none';
    if (cancelBtn) {
        cancelBtn.style.display = '';
        cancelBtn.setAttribute('onclick', 'cancelAdminUnlockPasswordReset()');
    }
    if (typeof goToPage === 'function') goToPage('password-expired-reset');
    setTimeout(function () {
        if (typeof _preparePasswordResetFields === 'function') _preparePasswordResetFields(username, null);
        var userEl = document.getElementById('expired-reset-username');
        var oldEl = document.getElementById('expired-reset-old-password');
        var newEl = document.getElementById('expired-reset-new-password');
        var confEl = document.getElementById('expired-reset-confirm-password');
        if (userEl) userEl.value = username || '';
        if (oldEl) oldEl.value = '';
        if (newEl) newEl.value = '';
        if (confEl) confEl.value = '';
        if (newEl && typeof newEl.focus === 'function') newEl.focus();
    }, 60);
}

function cancelAdminUnlockPasswordReset() {
    var mid = window._adminUnlockMemberId;
    var restoreStatus = window._adminTempPasswordRestoreStatus || 'locked';
    var oldWrap = document.getElementById('expired-reset-old-password-wrap');
    if (oldWrap) oldWrap.style.display = '';
    var cancelBtn = document.getElementById('password-reset-cancel-btn');
    if (cancelBtn) cancelBtn.style.display = 'none';
    window._passwordResetScreenMode = '';
    window._adminUnlockMemberId = null;
    window._adminTempPasswordRestoreStatus = null;
    window._adminTempPasswordContext = null;
    if (mid && typeof apiRequest === 'function' && typeof API_BASE !== 'undefined') {
        apiRequest(API_BASE + '/api/data/members/' + mid, {
            method: 'PUT',
            body: { id: mid, status: restoreStatus }
        }).catch(function () { /* best effort */ }).then(function () {
            if (typeof loadMembersAndRender === 'function') loadMembersAndRender();
        });
    } else if (typeof loadMembersAndRender === 'function') {
        loadMembersAndRender();
    }
    if (typeof goToPage === 'function') goToPage('manage-members');
}

function submitPasswordResetFromLoginPage() {
    if (typeof submitExpiredPasswordReset === 'function') return submitExpiredPasswordReset();
}

function submitExpiredPasswordReset() {
    var mode = window._passwordResetScreenMode || '';
    var user = window._passwordExpiredUsername ||
        ((document.getElementById('expired-reset-username') || {}).value || '');
    if (mode !== 'admin-unlock' && typeof _ensureCurrentPasswordFieldVisible === 'function') {
        _ensureCurrentPasswordFieldVisible();
    }
    var oldPwd = (document.getElementById('expired-reset-old-password') || {}).value || '';
    var p1 = (document.getElementById('expired-reset-new-password') ||
        document.getElementById('password-expired-new') || document.getElementById('pwd-reset-new') || {}).value || '';
    var p2 = (document.getElementById('expired-reset-confirm-password') ||
        document.getElementById('password-expired-confirm') || document.getElementById('pwd-reset-confirm') || {}).value || '';
    if (mode === 'admin-unlock') {
        if (!p1 || !p2) { kioskAlert('Please fill all fields.'); return; }
    } else if (!oldPwd || !p1 || !p2) {
        // Current, new, and confirm are required together on one screen.
        kioskAlert('Please fill all fields (current, new, and confirm password).');
        return;
    }
    if (p1 !== p2) { kioskAlert('Passwords do not match.'); return; }
    if (mode !== 'admin-unlock' && oldPwd === p1) {
        kioskAlert('New password must be different from current password.');
        return;
    }
    if (typeof getStrongPasswordError === 'function') {
        var strengthErr = getStrongPasswordError(p1);
        if (strengthErr) { kioskAlert(strengthErr); return; }
    }
    var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');

    if (mode === 'admin-unlock') {
        var mid = window._adminUnlockMemberId;
        if (!mid) {
            kioskAlert('No unlocked member selected.');
            return;
        }
        var headersUnlock = { 'Content-Type': 'application/json' };
        try {
            var cuU = window.currentUser || null;
            if (cuU) {
                if (cuU.role) headersUnlock['X-User-Role'] = cuU.role;
                if (cuU.name) headersUnlock['X-User-Name'] = cuU.name;
                if (cuU.username) headersUnlock['X-User-Username'] = cuU.username;
            }
        } catch (eU) { /* ignore */ }
        fetch(base + '/api/data/members/' + mid + '/reset-password', {
            method: 'POST',
            headers: headersUnlock,
            body: JSON.stringify({ password: p1, confirmPassword: p2 })
        }).then(function (r) { return r.json().then(function (b) { return { ok: r.ok, body: b }; }); })
          .then(function (res) {
            if (res.ok) {
                var oldWrapOk = document.getElementById('expired-reset-old-password-wrap');
                if (oldWrapOk) oldWrapOk.style.display = '';
                var cancelBtnOk = document.getElementById('password-reset-cancel-btn');
                if (cancelBtnOk) cancelBtnOk.style.display = 'none';
                window._passwordResetScreenMode = '';
                window._adminUnlockMemberId = null;
                window._adminTempPasswordRestoreStatus = null;
                window._adminTempPasswordContext = null;
                kioskAlert('Temporary password set. The user must change it on next login.');
                if (typeof loadMembersAndRender === 'function') loadMembersAndRender();
                if (typeof goToPage === 'function') goToPage('manage-members');
            } else {
                kioskAlert((res.body && (res.body.error || res.body.message)) || 'Password reset failed');
            }
          }).catch(function (e) { kioskAlert(e.message || 'Password reset failed'); });
        return;
    }

    if (mode === 'profile') {
        var headers = { 'Content-Type': 'application/json' };
        try {
            var cu = window.currentUser || (typeof currentUser !== 'undefined' ? currentUser : null);
            if (cu) {
                if (cu.role) headers['X-User-Role'] = cu.role;
                if (cu.name) headers['X-User-Name'] = cu.name;
                if (cu.username) headers['X-User-Username'] = cu.username;
            }
        } catch (eHdr) { /* ignore */ }
        fetch(base + '/api/data/auth/profile', {
            method: 'PUT',
            headers: headers,
            body: JSON.stringify({ oldPassword: oldPwd, password: p1 })
        }).then(function (r) { return r.json().then(function (b) { return { ok: r.ok, body: b }; }); })
          .then(function (res) {
            if (res.ok && res.body && (res.body.ok || res.body.member || res.body.success)) {
                window._passwordResetScreenMode = '';
                kioskAlert('Password updated.');
                if (typeof goToPage === 'function') goToPage('user-profile');
            } else {
                kioskAlert((res.body && (res.body.error || res.body.message)) || 'Password update failed');
            }
          }).catch(function (e) { kioskAlert(e.message || 'Password update failed'); });
        return;
    }

    var endpoint = window._mandatoryPasswordResetPending
        ? '/api/data/auth/mandatory-password-reset'
        : '/api/data/auth/password-expired-reset';
    var payload = { username: user, newPassword: p1, confirmPassword: p2 };
    if (oldPwd) payload.oldPassword = oldPwd;
    fetch(base + endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    }).then(function (r) { return r.json().then(function (b) { return { ok: r.ok, body: b }; }); })
      .then(function (res) {
        if (res.ok && res.body && (res.body.success || res.body.ok)) {
            var wasMandatory = !!window._mandatoryPasswordResetPending;
            var resetUser = String(user || window._passwordExpiredUsername || '').trim();
            window._mandatoryPasswordResetPending = false;
            window._passwordResetScreenMode = '';
            window._passwordExpiredUsername = '';
            // Mandatory / expired reset must end the session so the user logs in with the new password.
            try { currentUser = null; } catch (eClr) {}
            window.currentUser = null;
            try { localStorage.removeItem('currentUser'); } catch (eLs) {}
            if (typeof _restoreSidebarAndHeaderAfterExpiredReset === 'function') {
                _restoreSidebarAndHeaderAfterExpiredReset();
            }
            var loginUid = document.getElementById('login-uid');
            var loginPwd = document.getElementById('login-pwd');
            if (typeof showLoginScreen === 'function') {
                showLoginScreen();
            } else if (typeof goToPage === 'function') {
                goToPage('login');
            }
            if (loginUid) loginUid.value = resetUser;
            if (loginPwd) loginPwd.value = '';
            kioskAlert(
                wasMandatory
                    ? 'Password updated. Please log in with your new password.'
                    : 'Password updated. Please log in with your new password.'
            );
        } else {
            kioskAlert((res.body && (res.body.error || res.body.message)) || 'Password reset failed');
        }
      }).catch(function (e) { kioskAlert(e.message || 'Password reset failed'); });
}

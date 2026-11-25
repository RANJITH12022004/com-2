/**
 * profile_compliance.js - RBAC profiles, manage profiles, audit trails (from DUMMY)
 */
var API_BASE = (typeof API_BASE !== 'undefined' && API_BASE) ? API_BASE : '';

function _activeAddMemberPage() {
    var pages = document.querySelectorAll('#page-add-member');
    for (var i = 0; i < pages.length; i++) {
        if (pages[i].classList.contains('active')) return pages[i];
    }
    return pages.length ? pages[0] : null;
}

function _addMemberEl(id) {
    var page = _activeAddMemberPage();
    if (page) {
        var scoped = page.querySelector('#' + id);
        if (scoped) return scoped;
    }
    return document.getElementById(id);
}
var membersCache = membersCache || [];
var _addMemberFeatureOverrides = _addMemberFeatureOverrides || { allow: [], deny: [] };
var _editingMemberPermissionsActive = false;
var _addMemberLastSavedId = _addMemberLastSavedId || null;
var editingMemberId = editingMemberId || null;
var _pendingNewMemberDraft = null;
var _auditLoadMessageTimers = _auditLoadMessageTimers || [];

function discardPendingNewMemberDraft() {
    _pendingNewMemberDraft = null;
    window._pendingNewMemberDraft = null;
    _addMemberLastSavedId = null;
    window._addMemberLastSavedId = null;
}

function commitPendingNewMemberDraft() {
    var draft = _pendingNewMemberDraft || window._pendingNewMemberDraft;
    if (!draft) return Promise.resolve(null);
    return apiRequest(API_BASE + '/api/data/members', {
        method: 'POST',
        body: draft
    }).then(function (data) {
        if (!data || !data.id) {
            throw new Error((data && data.error) || 'Failed to save member.');
        }
        _addMemberLastSavedId = data.id;
        window._addMemberLastSavedId = data.id;
        var savedMember = (data && data.member) ? data.member : {
            id: data.id,
            name: draft.name,
            username: draft.username,
            role: draft.role
        };
        discardPendingNewMemberDraft();
        _pendingNewMemberDraft = null;
        // Keep last saved id for biometric enroll association after commit.
        _addMemberLastSavedId = data.id;
        window._addMemberLastSavedId = data.id;
        return { data: data, member: savedMember };
    });
}

function showModalCompat(msg, title) {
  if (typeof showAppModal === 'function') return showAppModal(msg, title || 'Notice');
  if (typeof showModal === 'function') {
    return new Promise(function (resolve) {
      if (showModal.length >= 3) showModal(title || 'Notice', msg, function () { resolve(true); }, false, false);
      else { showModal(msg); resolve(true); }
    });
  }
  console.warn('[kiosk] showModalCompat:', title || 'Notice', msg);
  return Promise.resolve(true);
}
function showConfirmModalCompat(msg, title) {
  if (typeof showConfirmModal === 'function') return showConfirmModal(msg, title || 'Confirm');
  if (typeof showModal === 'function' && document.getElementById('generic-modal-overlay')) {
    return new Promise(function (resolve) {
      showModal(title || 'Confirm', msg, function (ok) { resolve(!!ok); }, true, true);
    });
  }
  if (typeof showAppModal === 'function') {
    // No cancel path available — treat as notice and cancel the destructive action.
    return showAppModal(msg, title || 'Confirm').then(function () { return false; });
  }
  console.warn('[kiosk] showConfirmModalCompat (cancelled — no UI):', title || 'Confirm', msg);
  return Promise.resolve(false);
}
function formatAuditDetailsText(details) {
  return (details == null || details === '') ? '' : String(details);
}
function displayRoleLabel(role) {
    var r = String(role || '').trim();
    if (String(r).toLowerCase() === 'supervisor') return 'Reviewer';
    return r || '--';
}

function getStrongPasswordError(password) {
    var pwd = String(password || '');
    if (
        pwd.length >= 8 &&
        /[A-Z]/.test(pwd) &&
        /[a-z]/.test(pwd) &&
        /[0-9]/.test(pwd) &&
        /[^A-Za-z0-9]/.test(pwd)
    ) {
        return '';
    }
    return (
        'Password must meet all of the following:\n\n' +
        '• At least 8 characters long.\n' +
        '• At least one uppercase letter (A–Z).\n' +
        '• At least one lowercase letter (a–z).\n' +
        '• At least one number (0–9).\n' +
        '• At least one symbol (not only letters and digits).\n\n' +
        'Update your password to satisfy every item, then try again.'
    );
}

function sessionCanAssignFeatureOverrides() {
    var u = window.currentUser;
    var role = (typeof getCurrentRole === 'function') ? String(getCurrentRole() || '').toLowerCase() : '';
    if (role === 'factory' || (typeof isFactoryLikeRole === 'function' && isFactoryLikeRole(role, u))) {
        return true;
    }
    if (u && typeof canPerformAction === 'function') {
        return canPerformAction(u, 'user-add', 'create');
    }
    return false;
}

function canEditMembers() {
    var u = (typeof window !== 'undefined' && window.currentUser) ? window.currentUser : null;
    var role = (typeof getCurrentRole === 'function') ? getCurrentRole() : null;
    if (role === 'factory' || (typeof isFactoryLikeRole === 'function' && isFactoryLikeRole(role, u))) {
        return true;
    }
    if (u && typeof canPerformAction === 'function') {
        return canPerformAction(u, 'user-manage', 'edit');
    }
    return false;
}

function _isEditingOwnMemberProfile(memberId) {
    if (memberId == null) return false;
    var u = window.currentUser;
    if (!u) return false;
    if (u.id != null && Number(u.id) === Number(memberId)) return true;
    var members = Array.isArray(membersCache) ? membersCache : [];
    var target = members.find(function (m) { return Number(m.id) === Number(memberId); });
    if (!target) return false;
    var curUn = String(u.username || '').trim().toLowerCase();
    var tgtUn = String(target.username || '').trim().toLowerCase();
    return !!(curUn && tgtUn && curUn === tgtUn);
}

function _setAddMemberPageMode(isEdit, isSelfEdit) {
    var titleEl = document.getElementById('add-member-page-title');
    var saveBtn = document.getElementById('add-member-save-btn');
    var userIdEl = _addMemberEl('add-userid');
    var pwdLabel = document.getElementById('add-password-label');
    var confirmPwdLabel = document.getElementById('add-confirm-password-label');
    var roleContainer = document.querySelector('#page-add-member .role-selection-container');
    var headerTitle = document.getElementById('header-title');
    if (titleEl) titleEl.textContent = isEdit ? 'Edit Profile' : 'Add New Member';
    if (saveBtn) saveBtn.textContent = isEdit ? 'Update Profile' : 'Save Profile';
    if (headerTitle) headerTitle.textContent = isEdit ? 'Edit Profile' : (PAGE_TITLES['add-member'] || 'Add New Member');
    if (userIdEl) {
        userIdEl.readOnly = !!isEdit;
        userIdEl.disabled = !!isEdit;
        if (isEdit) userIdEl.classList.add('input-readonly');
        else userIdEl.classList.remove('input-readonly');
    }
    if (pwdLabel) pwdLabel.textContent = isEdit ? 'New Password (optional)' : 'Password';
    if (confirmPwdLabel) confirmPwdLabel.textContent = isEdit ? 'Confirm New Password (optional)' : 'Confirm Password';
    if (roleContainer) roleContainer.style.display = isSelfEdit ? 'none' : '';
    // Self-edit may change permission cards; keep the panel visible when assignable.
    if (typeof _refreshAddMemberPermissionsPanelVisibility === 'function') {
        _refreshAddMemberPermissionsPanelVisibility();
    } else if (isSelfEdit) {
        var panel = document.getElementById('add-member-permissions-panel');
        if (panel) {
            panel.classList.remove('is-hidden');
            panel.setAttribute('aria-hidden', 'false');
        }
    }
}

function _loadMemberOverridesIntoPanel(overrides) {
    var norm = (typeof normalizeFeatureOverrides === 'function')
        ? normalizeFeatureOverrides(overrides)
        : { allow: [], deny: [] };
    _addMemberFeatureOverrides = {
        allow: (norm.allow || []).slice(),
        deny: []
    };
}

function openEditMember(id) {
    if (!id) return;
    if (typeof canEditMembers === 'function' && !canEditMembers()) {
        showModalCompat('You do not have permission to edit profiles.', 'Permission');
        return;
    }
    apiRequest(API_BASE + '/api/data/members/' + id, { method: 'GET' })
        .then(function (data) {
            var member = (data && data.member) ? data.member : null;
            if (!member || member.id == null) throw new Error('Member not found');
            var uname = String(member.username || '').trim().toUpperCase();
            if (uname === FACTORY_USERNAME) {
                showModalCompat('The factory account cannot be edited here.', 'Edit Profile');
                return;
            }
            editingMemberId = member.id;
            var isSelf = _isEditingOwnMemberProfile(member.id);
            _editingMemberPermissionsActive = true;
            ['add-password', 'add-confirm-password'].forEach(function (id) {
                var el = _addMemberEl(id);
                if (el) el.value = '';
            });
            var fullNameEl = _addMemberEl('add-fullname');
            var userIdEl = _addMemberEl('add-userid');
            if (fullNameEl) fullNameEl.value = member.name || '';
            if (userIdEl) userIdEl.value = member.username || '';
            if (!isSelf && typeof selectRole === 'function') {
                selectRole(member.role || 'User');
            }
            _loadMemberOverridesIntoPanel(member.featureOverrides);
            _setAddMemberPageMode(true, isSelf);
            if (typeof renderAddMemberPermissionCards === 'function') {
                renderAddMemberPermissionCards();
            }
            if (typeof _loadUserGroupsIntoMemberForm === 'function') {
                _loadUserGroupsIntoMemberForm();
            }
            goToPage('add-member');
            setTimeout(function () {
                if (typeof ensureAddMemberPageScroll === 'function') ensureAddMemberPageScroll();
            }, 60);
        })
        .catch(function (err) {
            showModalCompat('Failed to load profile: ' + (err && err.message ? err.message : 'Unknown error'), 'Edit Profile');
        });
}

function saveMemberForm() {
    if (editingMemberId != null) {
        saveEditedMember();
        return;
    }
    saveNewMember();
}

function saveEditedMember() {
    var memberId = editingMemberId;
    if (memberId == null) return;
    var modalTitle = 'Edit Profile';
    var fullNameEl = _addMemberEl('add-fullname');
    var userIdEl = _addMemberEl('add-userid');
    var pwdEl = _addMemberEl('add-password');
    var confirmPwdEl = _addMemberEl('add-confirm-password');
    var roleHidden = _addMemberEl('selected-role');

    var fullName = fullNameEl && fullNameEl.value ? fullNameEl.value.trim() : '';
    var username = userIdEl && userIdEl.value ? userIdEl.value.trim() : '';
    var password = pwdEl && pwdEl.value ? pwdEl.value : '';
    var confirmPassword = confirmPwdEl && confirmPwdEl.value ? confirmPwdEl.value : '';
    var role = roleHidden && roleHidden.value ? roleHidden.value : 'User';
    var isSelf = _isEditingOwnMemberProfile(memberId);

    if (!fullName || !username) {
        showModalCompat('Full name and User ID are required.', modalTitle);
        return;
    }
    if (username.toUpperCase() === FACTORY_USERNAME) {
        showModalCompat('This User ID is reserved for the factory account.', modalTitle);
        return;
    }
    if (password || confirmPassword) {
        if (password !== confirmPassword) {
            showModalCompat('Password and Confirm Password do not match.', modalTitle);
            return;
        }
        var pwdErr = getStrongPasswordError(password);
        if (pwdErr) {
            showModalCompat(pwdErr, modalTitle);
            return;
        }
    }

    apiRequest(API_BASE + '/api/data/members/' + memberId, { method: 'GET' })
        .then(function (data) {
            var member = (data && data.member) ? data.member : null;
            if (!member) throw new Error('Member not found');
            member.name = fullName;
            member.username = username;
            if (!isSelf) {
                member.role = role;
            }
            if (password) {
                member.password = password;
            }
            var savedAllowList = null;
            if (_editingMemberPermissionsActive && (isSelf || sessionCanAssignFeatureOverrides())) {
                var overrides = _addMemberFeatureOverrides || { allow: [], deny: [] };
                savedAllowList = (overrides.allow || []).slice();
                if (savedAllowList.length < 1) {
                    showModalCompat('Select at least one user functionality to continue.', modalTitle);
                    return Promise.reject(new Error('permissions'));
                }
                member.featureOverrides = { allow: savedAllowList, deny: [] };
            }
            return apiRequest(API_BASE + '/api/data/members/' + memberId, {
                method: 'PUT',
                body: member
            }).then(function (res) {
                return { res: res, savedAllowList: savedAllowList };
            });
        })
        .then(function (payload) {
            var res = payload && payload.res ? payload.res : null;
            var savedAllowList = payload && payload.savedAllowList ? payload.savedAllowList : null;
            if (savedAllowList && savedAllowList.indexOf('perm_calibration_test') !== -1) {
                var savedMember = res && res.member ? res.member : null;
                var persisted = savedMember && savedMember.featureOverrides && savedMember.featureOverrides.allow;
                if (!persisted || persisted.indexOf('perm_calibration_test') === -1) {
                    showModalCompat(
                        'Calibration access was not saved. Restart the server (run_dev.bat), hard-refresh the browser, then edit the member and save again.',
                        modalTitle
                    );
                    return Promise.reject(new Error('calibration not persisted'));
                }
            }
            var savedId = memberId;
            editingMemberId = null;
            _editingMemberPermissionsActive = false;
            _clearAddMemberForm();
            loadMembersAndRender();
            var refreshP = Promise.resolve();
            var cur = (typeof window !== 'undefined' && window.currentUser) ? window.currentUser : null;
            if (cur && savedId != null && Number(cur.id) === Number(savedId) && typeof refreshSessionUserFromServer === 'function') {
                refreshP = refreshSessionUserFromServer();
            }
            return refreshP.then(function () {
                var msg = 'Profile updated successfully.';
                if (savedAllowList && cur && savedId != null && Number(cur.id) !== Number(savedId)) {
                    msg += ' The member must log out and log in again for permission changes to apply.';
                }
                showModalCompat(msg, modalTitle);
                goToPage('manage-members');
            });
        })
        .catch(function (err) {
            if (err && err.message === 'permissions') return;
            if (err && err.message === 'calibration not persisted') return;
            showModalCompat('Failed to update profile: ' + (err && err.message ? err.message : 'Unknown error'), modalTitle);
        });
}

function saveNewMember() {
    var fullNameEl = _addMemberEl('add-fullname');
    var userIdEl = _addMemberEl('add-userid');
    var pwdEl = _addMemberEl('add-password');
    var confirmPwdEl = _addMemberEl('add-confirm-password');
    var roleHidden = _addMemberEl('selected-role');

    var fullName = fullNameEl && fullNameEl.value ? fullNameEl.value.trim() : '';
    var username = userIdEl && userIdEl.value ? userIdEl.value.trim() : '';
    var password = pwdEl && pwdEl.value ? pwdEl.value : '';
    var confirmPassword = confirmPwdEl && confirmPwdEl.value ? confirmPwdEl.value : '';
    var role = roleHidden && roleHidden.value ? roleHidden.value : '';
    var groupSel = document.getElementById('add-member-user-group');
    if (!groupSel || !groupSel.value) {
        showModalCompat('Select a profile power before saving.', 'Add Member');
        return;
    }
    if (!role) {
        var g = (_userGroupsCache || []).find(function (x) { return String(x.id) === String(groupSel.value); });
        role = g && g.name ? g.name : '';
    }

    if (!fullName || !username || !password || !confirmPassword) {
        showModalCompat('Please fill all fields.', 'Add Member');
        return;
    }
    if (!role) {
        showModalCompat('Select a profile power before saving.', 'Add Member');
        return;
    }
    if (username.toUpperCase() === FACTORY_USERNAME) {
        showModalCompat('This User ID is reserved for the factory account and cannot be used.', 'Add Member');
        return;
    }
    if (password !== confirmPassword) {
        showModalCompat('Password and Confirm Password do not match.', 'Add Member');
        return;
    }
    var passwordError = getStrongPasswordError(password);
    if (passwordError) {
        showModalCompat(passwordError, 'Add Member');
        return;
    }

    var overrides = _addMemberFeatureOverrides || { allow: [], deny: [] };
    var hasOverrides = (overrides.allow && overrides.allow.length) || (overrides.deny && overrides.deny.length);
    if (hasOverrides && !sessionCanAssignFeatureOverrides()) {
        showModalCompat('You do not have permission to assign permission cards when creating a member.', 'Add Member');
        return;
    }
    if (typeof _addMemberPermissionsPanelShouldShow === 'function' && _addMemberPermissionsPanelShouldShow()) {
        var allowList = (overrides.allow && overrides.allow.length) ? overrides.allow : [];
        if (allowList.length < 1) {
            showModalCompat('Select at least one user functionality to continue.', 'Add Member');
            return;
        }
    }

    var payload = {
        name: fullName,
        username: username,
        password: password,
        role: role,
        featureOverrides: {
            allow: (overrides.allow || []).slice(),
            deny: []
        }
    };

    // Defer persist until Skip / biometric success so Back does not create the member.
    _pendingNewMemberDraft = payload;
    window._pendingNewMemberDraft = payload;
    _clearAddMemberForm();

    if (typeof biometricEnabledSetting !== 'undefined' && biometricEnabledSetting) {
        _populateMemberBiometricSummary({
            name: fullName,
            username: username,
            role: role
        });
        goToPage('member-biometric');
        return;
    }

    commitPendingNewMemberDraft().then(function () {
        showModalCompat('Member saved successfully.', 'Add Member');
        goToPage('user-profile');
    }).catch(function (err) {
        showModalCompat('Failed to save member: ' + (err && err.message ? err.message : 'Network error'), 'Add Member');
    });
}
function closeRoleModal() {
    var overlay = document.getElementById('role-modal-overlay');
    if (overlay) overlay.style.display = 'none';
    currentMemberIdForRoleEdit = null;
}

function openRoleModal(id) {
    if (!id) return;
    var members = Array.isArray(membersCache) ? membersCache : [];
    var member = members.find(function (m) { return m.id === id; });
    if (!member) return;
    currentMemberIdForRoleEdit = id;
    var titleEl = document.getElementById('role-modal-title');
    var currentEl = document.getElementById('role-modal-current');
    if (titleEl) titleEl.textContent = 'Change Role for ' + (member.name || member.username || '');
    if (currentEl) currentEl.textContent = 'Current Role: ' + displayRoleLabel(member.role);
    var overlay = document.getElementById('role-modal-overlay');
    if (overlay) overlay.style.display = 'flex';
}

function confirmRoleChange(newRole) {
    if (!currentMemberIdForRoleEdit) return;
    if (typeof canPerformAction === 'function' && typeof getCurrentRole === 'function') {
        var role = getCurrentRole();
        if (!canPerformAction(role, 'user-change-role', 'change')) {
            showModalCompat('You do not have permission to change user roles.', 'Permission');
            closeRoleModal();
            return;
        }
    }
    var id = currentMemberIdForRoleEdit;
    apiRequest(API_BASE + '/api/data/members/' + id, {
        method: 'GET'
    }).then(function (data) {
        var member = data && data.member ? data.member : null;
        if (!member) throw new Error('Member not found');
        member.role = newRole;
        return apiRequest(API_BASE + '/api/data/members/' + id, {
            method: 'PUT',
            body: JSON.stringify(member)
        });
    }).then(function () {
        closeRoleModal();
        loadMembersAndRender();
    }).catch(function (err) {
        console.error('Failed to update member role', err);
        showModalCompat('Failed to update role: ' + (err && err.message ? err.message : 'Unknown error'), 'Members');
    });
}

function disableMember(id) {
    if (!id) return;
    var actor = window.currentUser || null;
    if (typeof canPerformAction === 'function') {
        var who = actor || (typeof getCurrentRole === 'function' ? getCurrentRole() : null);
        if (!canPerformAction(who, 'user-delete', 'delete')) {
            showModalCompat('You do not have permission to disable members.', 'Permission');
            return;
        }
    }
    var target = null;
    if (Array.isArray(membersCache)) {
        for (var i = 0; i < membersCache.length; i++) {
            if (membersCache[i] && Number(membersCache[i].id) === Number(id)) {
                target = membersCache[i];
                break;
            }
        }
    }
    if (target && typeof isProtectedFactoryUser === 'function' && isProtectedFactoryUser(target)) {
        showModalCompat('The factory profile cannot be disabled.', 'Disable Member');
        return;
    }
    var targetLabel = target
        ? ((target.name || target.username || ('#' + id)) + (target.username ? ' (' + target.username + ')' : ''))
        : ('member #' + id);
    showConfirmModalCompat(
        'Disable ' + targetLabel + '?',
        'Disable Member'
    ).then(function (ok) {
        if (!ok) return;
        return apiRequest(API_BASE + '/api/data/members/' + id, {
            method: 'DELETE'
        }).then(function () {
            showModalCompat('Member disabled successfully.', 'Disable Member');
            loadMembersAndRender();
        });
    }).catch(function (err) {
        console.error('Failed to disable member', err);
        showModalCompat('Failed to disable member: ' + (err && err.message ? err.message : 'Unknown error'), 'Members');
    });
}

// ----- Add Member: form, permission overrides -----

function _isProtectedFeatureKey(key) {
    return key === 'dashboard' || key === 'factory-settings' || key === 'factory-reset';
}

function _addMemberPermissionsPanelShouldShow() {
    if (editingMemberId != null && _editingMemberPermissionsActive) {
        // Self-edit and manage-edit both show cards when editing a profile.
        return true;
    }
    return typeof sessionCanAssignFeatureOverrides === 'function' && sessionCanAssignFeatureOverrides();
}

function _refreshAddMemberPermissionsPanelVisibility() {
    var panel = document.getElementById('add-member-permissions-panel');
    if (!panel) return;
    var show = _addMemberPermissionsPanelShouldShow();
    panel.classList.toggle('is-hidden', !show);
    panel.setAttribute('aria-hidden', show ? 'false' : 'true');
    if (show) renderAddMemberPermissionCards();
    if (show && typeof ensureAddMemberPageScroll === 'function') {
        setTimeout(ensureAddMemberPageScroll, 0);
    }
}

function renderAddMemberPermissionCards(opts) {
    opts = opts || {};
    var locked = !!opts.locked;
    var grid = document.getElementById('permission-cards-grid');
    if (!grid) return;
    grid.innerHTML = '';
    var catalog = (typeof getPermissionCardCatalog === 'function')
        ? getPermissionCardCatalog()
        : ((typeof getFeatureCatalog === 'function') ? getFeatureCatalog() : []);
    if (!_addMemberFeatureOverrides) _addMemberFeatureOverrides = { allow: [], deny: [] };
    _addMemberFeatureOverrides.deny = [];
    catalog.forEach(function (feature) {
        var key = feature.key;
        if (_isProtectedFeatureKey(key)) return;
        var selected = _addMemberFeatureOverrides.allow.indexOf(key) !== -1;
        var accent = feature.accent != null ? feature.accent : 0;
        var card = document.createElement('div');
        card.className = 'permission-card' + (selected ? ' is-selected permission-card--accent-' + accent : '');
        card.setAttribute('data-feature-key', key);
        card.setAttribute('title', 'Select or clear this functionality');
        card.innerHTML =
            '<div class="permission-card-title">' + feature.label + '</div>' +
            '<div class="permission-card-desc">' + (feature.description || '') + '</div>';
        if (locked) {
            card.classList.add('is-locked');
            card.style.pointerEvents = 'none';
            card.style.opacity = selected ? '1' : '0.45';
            card.setAttribute('title', selected ? 'Granted by profile power' : 'Not in selected profile power');
        } else {
            card.addEventListener('click', function () { togglePermissionCardAllow(key); });
        }
        grid.appendChild(card);
    });
}

function togglePermissionCardAllow(featureKey) {
    if (!featureKey || _isProtectedFeatureKey(featureKey)) return;
    if (!_addMemberFeatureOverrides) _addMemberFeatureOverrides = { allow: [], deny: [] };
    var i = _addMemberFeatureOverrides.allow.indexOf(featureKey);
    if (i === -1) _addMemberFeatureOverrides.allow.push(featureKey);
    else _addMemberFeatureOverrides.allow.splice(i, 1);
    _addMemberFeatureOverrides.deny = [];
    renderAddMemberPermissionCards();
}

function cyclePermissionCardState(featureKey) {
    togglePermissionCardAllow(featureKey);
}

function resetPermissionOverrides() {
    _addMemberFeatureOverrides = { allow: [], deny: [] };
    renderAddMemberPermissionCards();
}

function setAllPermissionOverrides() {
    renderAddMemberPermissionCards();
}

function _clearAddMemberForm() {
    editingMemberId = null;
    _editingMemberPermissionsActive = false;
    ['add-fullname', 'add-userid', 'add-password', 'add-confirm-password'].forEach(function (id) {
        var el = _addMemberEl(id);
        if (el) el.value = '';
    });
    var userIdEl = _addMemberEl('add-userid');
    if (userIdEl) {
        userIdEl.readOnly = false;
        userIdEl.disabled = false;
        userIdEl.classList.remove('input-readonly');
    }
    var roleHidden = _addMemberEl('selected-role');
    if (roleHidden) roleHidden.value = '';
    var gsel = document.getElementById('add-member-user-group');
    if (gsel) gsel.value = '';
    _addMemberFeatureOverrides = { allow: [], deny: [] };
    if (typeof renderAddMemberPermissionCards === 'function') renderAddMemberPermissionCards({ locked: true });
    _setAddMemberPageMode(false, false);
}

function openAddMember() {
    if (typeof canPerformAction === 'function' && typeof getCurrentRole === 'function') {
        var role = getCurrentRole();
        var who = (typeof window !== 'undefined' && window.currentUser) ? window.currentUser : role;
        if (!canPerformAction(who, 'user-add', 'create')) {
            showModalCompat('You do not have permission to add new members.', 'Permission');
            return;
        }
    }
    _editingMemberPermissionsActive = true;
    editingMemberId = null;
    _clearAddMemberForm();
    _refreshAddMemberPermissionsPanelVisibility();
    if (typeof _loadUserGroupsIntoMemberForm === 'function') _loadUserGroupsIntoMemberForm();
    goToPage('add-member');
    setTimeout(function () {
        if (typeof ensureAddMemberPageScroll === 'function') ensureAddMemberPageScroll();
    }, 60);
}

function cancelAddMemberEdit() {
    var returnToManage = editingMemberId != null || !!_pendingNewMemberDraft;
    discardPendingNewMemberDraft();
    _clearAddMemberForm();
    goToPage(returnToManage ? 'manage-members' : 'user-profile');
}

function loadMembersAndRender() {
    apiRequest(API_BASE + '/api/data/members', {
        method: 'GET'
    }).then(function (data) {
        var members = (data && data.members && Array.isArray(data.members)) ? data.members : [];
        membersCache = members;
        renderMembersView();
    }).catch(function (err) {
        console.error('Failed to load members', err);
        renderMembersView(); // still clear tables / empty state
    });
}

function renderMembersView() {
    var members = Array.isArray(membersCache) ? membersCache : [];
    var active = [];
    var locked = [];
    var disabled = [];
    members.forEach(function (m) {
        var status = (m && m.status ? String(m.status) : 'active').toLowerCase();
        if (status === 'locked') locked.push(m);
        else if (status === 'disabled') disabled.push(m);
        else active.push(m);
    });

    function renderTable(bodyId, emptyId, rows, options) {
        options = options || {};
        var tbody = document.getElementById(bodyId);
        var emptyEl = document.getElementById(emptyId);
        if (!tbody) return;
        tbody.innerHTML = '';
        if (!rows || rows.length === 0) {
            if (emptyEl) emptyEl.style.display = '';
            return;
        }
        if (emptyEl) emptyEl.style.display = 'none';
        var currentRole = (typeof getCurrentRole === 'function') ? getCurrentRole() : ((window.currentUser && window.currentUser.role) ? String(window.currentUser.role).toLowerCase() : null);
        var canUnlock = !(typeof canPerformAction === 'function') || canPerformAction(currentRole, 'user-unlock', 'change');
        var canEnable = !(typeof canPerformAction === 'function') || canPerformAction(currentRole, 'user-enable', 'change');
        var canEdit = typeof canEditMembers === 'function' && canEditMembers();
        // Sort by name for a consistent list
        rows.slice().sort(function (a, b) {
            var an = (a && a.name ? String(a.name) : '').toLowerCase();
            var bn = (b && b.name ? String(b.name) : '').toLowerCase();
            if (an < bn) return -1;
            if (an > bn) return 1;
            return 0;
        }).forEach(function (m) {
            var tr = document.createElement('tr');
            var name = m.name || '';
            var username = m.username || '';
            var role = m.role || '';
            if (options.style === 'active') {
                var roleKey = String(role || '').toLowerCase();
                var roleClass = 'member-role-badge ';
                if (roleKey === 'admin') roleClass += 'member-role-admin';
                else if (roleKey === 'supervisor') roleClass += 'member-role-supervisor';
                else if (roleKey === 'qa') roleClass += 'member-role-qa';
                else roleClass += 'member-role-user';
                var editBtn = canEdit
                    ? '<button class="btn-member-action btn-edit" onclick="openEditMember(' + (m.id || 0) + ')">Edit Profile</button>'
                    : '';
                tr.innerHTML =
                    '<td>' + name + '</td>' +
                    '<td>' + (username || '-') + '</td>' +
                    '<td><span class="' + roleClass + '">' + displayRoleLabel(role) + '</span></td>' +
                    '<td class="member-actions-cell">' +
                    editBtn +
                    '<button class="btn-member-action btn-role" onclick="openRoleModal(' + (m.id || 0) + ')">Change Role</button>' +
                    '<button class="btn-member-action btn-disable" onclick="disableMember(' + (m.id || 0) + ')">Disable</button>' +
                    '</td>';
            } else {
                var actionBtn = '';
                if (options.style === 'locked') {
                    actionBtn = '<button class="btn-member-action btn-unlock" ' + (canUnlock ? '' : 'disabled') + ' onclick="unlockMember(' + (m.id || 0) + ')">Unlock</button>';
                } else if (options.style === 'disabled') {
                    actionBtn = '<button class="btn-member-action btn-enable" ' + (canEnable ? '' : 'disabled') + ' onclick="enableMember(' + (m.id || 0) + ')">Enable</button>';
                }
                tr.innerHTML =
                    '<td>' + name + '</td>' +
                    '<td>' + (username || '-') + '</td>' +
                    '<td>' + displayRoleLabel(role) + '</td>' +
                    '<td class="member-actions-cell member-actions-cell-single">' + actionBtn + '</td>';
            }
            tbody.appendChild(tr);
        });
    }

    renderTable('members-list-body', 'members-empty-state', active, { style: 'active' });
    renderTable('locked-members-table-body', 'locked-members-empty-state', locked, { style: 'locked' });
    renderTable('disabled-members-table-body', 'disabled-members-empty-state', disabled, { style: 'disabled' });
}

function unlockMember(id) {
    if (!id) return;
    var actor = window.currentUser || null;
    if (typeof canPerformAction === 'function') {
        var who = actor || (typeof getCurrentRole === 'function' ? getCurrentRole() : null);
        if (!canPerformAction(who, 'user-unlock', 'change')) {
            showModalCompat('You do not have permission to unlock accounts.', 'Permission');
            return;
        }
    }
    showConfirmModalCompat(
        'Unlock this account? You will set a new password for this profile next.',
        'Unlock Account'
    ).then(function (ok) {
        if (!ok) return;
        return apiRequest(API_BASE + '/api/data/members/' + id + '/unlock', { method: 'POST', body: {} })
            .then(function (res) {
                loadMembersAndRender();
                var member = (res && res.member) ? res.member : null;
                var username = member && member.username
                    ? member.username
                    : (function () {
                        var rows = Array.isArray(membersCache) ? membersCache : [];
                        var found = rows.find(function (m) { return Number(m.id) === Number(id); });
                        return found ? found.username : '';
                    })();
                if (typeof showAdminUnlockPasswordResetScreen === 'function') {
                    showAdminUnlockPasswordResetScreen(id, username);
                } else if (typeof openEditMember === 'function') {
                    openEditMember(id);
                } else {
                    showModalCompat('Account unlocked. Set a new password for this profile.', 'Unlock');
                }
            });
    }).catch(function (err) {
        showModalCompat('Failed to unlock: ' + (err && err.message ? err.message : 'Unknown error'), 'Unlock');
    });
}


var _pendingEnableMemberDraft = null;

function discardPendingEnableMemberDraft() {
    _pendingEnableMemberDraft = null;
    window._pendingEnableMemberDraft = null;
}

function commitPendingEnableMemberDraft() {
    var draft = _pendingEnableMemberDraft || window._pendingEnableMemberDraft;
    if (!draft || draft.memberId == null) return Promise.resolve(null);
    var id = draft.memberId;
    return apiRequest(API_BASE + '/api/data/members/' + id + '/enable', { method: 'POST' }).then(function (data) {
        discardPendingEnableMemberDraft();
        return data;
    });
}

function enableMember(id) {
    if (!id) return;
    var show = (typeof showModalCompat === 'function') ? showModalCompat : (typeof showAppModal === 'function' ? showAppModal : function () {});
    var confirmFn = (typeof showConfirmModalCompat === 'function') ? showConfirmModalCompat : (typeof showConfirmModal === 'function' ? showConfirmModal : null);
    if (typeof canPerformAction === 'function') {
        var who = (window.currentUser || null) || (typeof getCurrentRole === 'function' ? getCurrentRole() : null);
        if (!canPerformAction(who, 'user-enable', 'change')) {
            show('You do not have permission to enable accounts.', 'Permission');
            return;
        }
    }
    function proceed(ok) {
        if (!ok) return;
        var member = null;
        var rows = Array.isArray(membersCache) ? membersCache : [];
        for (var i = 0; i < rows.length; i++) {
            if (rows[i] && Number(rows[i].id) === Number(id)) { member = rows[i]; break; }
        }
        var username = member ? String(member.username || member.name || '').trim() : '';
        var name = member ? (member.name || username) : username;
        var role = member ? (member.role || '') : '';
        var bioOn = (typeof biometricEnabledSetting === 'undefined') ? true : !!biometricEnabledSetting;
        if (!bioOn) {
            return apiRequest(API_BASE + '/api/data/members/' + id + '/enable', { method: 'POST', body: {} }).then(function () {
                if (typeof loadMembersAndRender === 'function') loadMembersAndRender();
                show('Account enabled.', 'Enable');
            }).catch(function (err) {
                show('Failed to enable: ' + (err && err.message ? err.message : 'Unknown error'), 'Enable');
            });
        }
        _pendingEnableMemberDraft = { memberId: id, username: username, name: name, role: role };
        window._pendingEnableMemberDraft = _pendingEnableMemberDraft;
        window._biometricEnrollReturnPage = 'manage-members';
        window._biometricEnrollSuccessTitle = 'Enable';
        window._biometricEnrollSuccessMessage = 'Account enabled.';
        if (typeof _addMemberLastSavedId !== 'undefined') _addMemberLastSavedId = id;
        window._addMemberLastSavedId = id;
        if (typeof _populateMemberBiometricSummary === 'function') {
            _populateMemberBiometricSummary({ id: id, username: username, name: name, role: role });
        }
        goToPage('member-biometric');
    }
    if (confirmFn) {
        confirmFn('Enable this account? You will Add or Skip biometric before the account becomes active.', 'Enable Account').then(proceed);
    } else {
        proceed(true);
    }
}

function denyPermission(actionLabel) {
    showModalCompat(
        'You do not have permission to ' + (actionLabel || 'perform this action') + '.',
        'Permission'
    );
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

/** Open a report preview (post-test/validation or Reports list). Matches server preview gate. */
function userCanOpenReportPreview(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    if (typeof canAccess !== 'function') return false;
    if (canAccess(u, 'reports-view')) return true;
    if (canAccess(u, 'quick-test') || canAccess(u, 'recipe-test')) return true;
    if (canAccess(u, 'validation-test') || canAccess(u, 'calibration-menu')) return true;
    if (canAccess(u, 'test-report-approve') || canAccess(u, 'validation-report-approve')) return true;
    if (canAccess(u, 'calibration-report-approve')) return true;
    return false;
}

/** True when the session may run hardness/dimension hardware tests. */
function userCanRunHardwareTests(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    if (typeof canAccess !== 'function') return false;
    return canAccess(u, 'quick-test') || canAccess(u, 'recipe-test');
}

function userCanPrintReports(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    return userCanViewReports(u);
}

function userCanExportToUsb(userObj) {
    var u = userObj || window.currentUser;
    if (!u) return false;
    if (isFactorySessionUser(u)) return true;
    if (typeof userHasInternalKey === 'function' && userHasInternalKey(u, 'export-usb')) return true;
    return false;
}

function canViewAuditLog() {
    var role = (typeof getCurrentRole === 'function' ? getCurrentRole() : '') || '';
    role = String(role).toLowerCase();
    if (role === 'factory') return true;
    var u = window.currentUser;
    if (u && typeof userHasInternalKey === 'function') {
        return userHasInternalKey(u, 'audit-view');
    }
    return false;
}

function initAuditReportsVisibility() {
    document.querySelectorAll('.reports-filter-audit').forEach(function (auditBtn) {
        if (!canViewAuditLog()) {
            auditBtn.style.display = 'none';
        } else {
            auditBtn.style.display = '';
        }
    });
}

function refreshReportsActionButtons() {
    var u = window.currentUser;
    var canExport = u && typeof userCanExportToUsb === 'function' && userCanExportToUsb(u);
    document.querySelectorAll('.reports-filter-export').forEach(function (expBtn) {
        expBtn.style.display = canExport ? '' : 'none';
    });
    document.querySelectorAll('.audit-filter-export').forEach(function (audEx) {
        audEx.style.display = canExport ? '' : 'none';
    });
    if (typeof updateReportPreviewPrintExportButtons === 'function') {
        updateReportPreviewPrintExportButtons(window._lastReportPreview || null);
    }
}

function _friendlyExportError(err) {
    var raw = '';
    if (err && err.message) raw = String(err.message);
    else if (typeof err === 'string') raw = err;
    var t = raw.toLowerCase();
    // Do not mask approval / permission failures as pendrive format errors.
    if (
        t.indexOf('approval') !== -1 ||
        t.indexOf('verification') !== -1 ||
        t.indexOf('verifier') !== -1 ||
        t.indexOf('forbidden') !== -1 ||
        t.indexOf('permission') !== -1 ||
        t.indexOf('unauthorized') !== -1
    ) {
        return raw || 'Export approval is required.';
    }
    if (t.indexOf('no external pendrive') !== -1 || t.indexOf('not detected') !== -1) {
        return 'No external pendrive detected. Please connect a USB pendrive and try again.';
    }
    if (t.indexOf('multiple pendrives') !== -1) {
        return 'Multiple pendrives detected. Please disconnect extras and try again.';
    }
    if (t.indexOf('could not access') !== -1 || t.indexOf('not authorized') !== -1 || t.indexOf('mount') !== -1) {
        return 'Could not access the pendrive. Reconnect it and try again.';
    }
    if (t.indexOf('disk full') !== -1 || t.indexOf('no space') !== -1) {
        return 'Pendrive is full. Free space or use a different pendrive.';
    }
    if (t.indexOf('pending') !== -1 && t.indexOf('approv') !== -1) {
        return raw;
    }
    return 'Failed to export. Please format the pendrive (FAT32 or exFAT) and try again.';
}

var _usbPickerResolve = null;

function pickPendrive(devices) {
    return new Promise(function (resolve) {
        var overlay = document.getElementById('usb-picker-overlay');
        var list = document.getElementById('usb-picker-list');
        if (!overlay || !list) {
            resolve(null);
            return;
        }
        list.innerHTML = '';
        (devices || []).forEach(function (d) {
            var card = document.createElement('div');
            card.className = 'usb-picker-card';
            var label = d.label || '(no label)';
            var size = d.size_human || '';
            var fs = (d.fs_type || '').toUpperCase();
            var path = d.path || '';
            card.innerHTML =
                '<div class="usb-picker-card-meta">' +
                    '<span class="usb-picker-card-label">' + label + '</span>' +
                    '<span class="usb-picker-card-sub">' + path + ' \u2014 ' + size + (fs ? ' \u2014 ' + fs : '') + '</span>' +
                '</div>' +
                '<button type="button" class="btn btn-primary">Choose</button>';
            card.addEventListener('click', function () {
                hideUsbPicker();
                if (_usbPickerResolve) { _usbPickerResolve(d.path); _usbPickerResolve = null; }
            });
            list.appendChild(card);
        });
        _usbPickerResolve = resolve;
        overlay.style.display = 'flex';
    });
}

function hideUsbPicker() {
    var overlay = document.getElementById('usb-picker-overlay');
    if (overlay) overlay.style.display = 'none';
}

function cancelUsbPicker() {
    hideUsbPicker();
    if (_usbPickerResolve) {
        _usbPickerResolve(null);
        _usbPickerResolve = null;
    }
}

function _ensureExportApprovalToken() {
    var role = typeof getCurrentRole === 'function' ? String(getCurrentRole() || '').toLowerCase() : '';
    if (role === 'factory') return Promise.resolve('');
    if (typeof openApprovalVerifyModal !== 'function') return Promise.resolve('');
    return openApprovalVerifyModal({
        purpose: 'export',
        titleText: 'Export approval',
        subtitleText: 'Enter credentials of a user with export approval permission.',
        usernameLabelText: 'Verifier username',
        usernamePlaceholder: 'Username',
        emptyCredentialsMessage: 'Enter verifier username and password.'
    }).then(function (token) {
        return token || '';
    });
}

function exportAuditTrails() {
    if (typeof canViewAuditLog === 'function' && !canViewAuditLog()) {
        showModalCompat("You Don't Have Access to Audit Trail", 'Audit');
        return;
    }
    var u = window.currentUser;
    if (!userCanExportToUsb(u)) {
        showModalCompat('You do not have permission to export audit trails to USB.', 'Export');
        return;
    }
    var role = typeof getCurrentRole === 'function' ? String(getCurrentRole() || '').toLowerCase() : '';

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

    var filters = {};
    if (userEl && userEl.value) filters.user = userEl.value;
    if (roleEl && roleEl.value) filters.role = roleEl.value;
    if (actionEl && actionEl.value) filters.action = actionEl.value;
    if (fromTs) filters.from = fromTs;
    if (toTs) filters.to = toTs;

    var titleText = 'Export Audit';
    if (typeof beginKioskExportGuard === 'function') beginKioskExportGuard();
    _ensureExportApprovalToken().then(function (token) {
        if (role !== 'factory' && !token) {
            if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
            showModalCompat('Export cancelled — approval is required.', titleText);
            return;
        }
        var exportHeaders = token ? { 'X-Approval-Verify-Token': token } : {};
        showLoadingOverlay(titleText, 'Detecting external pendrive...', { cancellable: false, progress: true });
        setLoadingProgress(5, 'Detecting external pendrive...', '');
        apiRequest(API_BASE + '/api/usb/list').then(function (data) {
            var devices = (data && data.devices) ? data.devices : [];
            if (!devices.length) {
                hideLoadingOverlay();
                if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
                showModalCompat('No external pendrive detected. Please connect a USB pendrive and try again.', titleText);
                return;
            }
            var pickPromise;
            if (devices.length === 1) {
                pickPromise = Promise.resolve(devices[0].path);
            } else {
                hideLoadingOverlay();
                pickPromise = pickPendrive(devices);
            }
            pickPromise.then(function (devicePath) {
                if (!devicePath) {
                    if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
                    return;
                }
                showLoadingOverlay(titleText, 'Generating audit-trail PDF...', { cancellable: false, progress: true });
                setLoadingProgress(25, 'Mounting pendrive...', devicePath);
                setTimeout(function () { setLoadingProgress(60, 'Rendering audit-trail PDF...', ''); }, 600);
                apiRequest(API_BASE + '/api/audit/export', {
                    method: 'POST',
                    headers: exportHeaders,
                    body: { filters: filters, device_path: devicePath }
                }).then(function (res) {
                    if (res && res.success) {
                        setLoadingProgress(95, 'Writing to pendrive...', '');
                        setTimeout(function () {
                            setLoadingProgress(100, 'Export complete', '');
                            setTimeout(function () {
                                hideLoadingOverlay();
                                if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
                                showModalCompat('Audit trail export successful.', titleText);
                            }, 350);
                        }, 250);
                    } else {
                        hideLoadingOverlay();
                        if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
                        showModalCompat(_friendlyExportError((res && res.error) || 'audit export failed'), titleText);
                    }
                }).catch(function (err) {
                    hideLoadingOverlay();
                    if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
                    showModalCompat(_friendlyExportError(err), titleText);
                });
            }).catch(function () {
                if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
            });
        }).catch(function (err) {
            hideLoadingOverlay();
            if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
            showModalCompat(_friendlyExportError(err), titleText);
        });
    }).catch(function () {
        if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
    });
}

function applyAuditFiltersAndRefresh() {
    loadReports('audit');
}


function openProfilePasswordReset() {
    var user = (typeof window.currentUser !== 'undefined' && window.currentUser)
        ? window.currentUser
        : (typeof currentUser !== 'undefined' ? currentUser : null);
    var username = (user && (user.username || user.name)) ? String(user.username || user.name) : '';
    if (!username) {
        if (typeof showModalCompat === 'function') showModalCompat('No user logged in.', 'User Profile');
        else if (typeof kioskAlert === 'function') kioskAlert('No user logged in.');
        return;
    }
    if (typeof showProfilePasswordResetScreen === 'function') {
        showProfilePasswordResetScreen(username);
    } else if (typeof goToPage === 'function') {
        goToPage('password-expired-reset');
    }
}

/** Profile page no longer edits identity or password inline — password goes through reset page. */
function saveUserProfile() {
    if (typeof openProfilePasswordReset === 'function') {
        openProfilePasswordReset();
        return;
    }
    if (typeof showModalCompat === 'function') {
        showModalCompat('Use Edit Password to change your password.', 'User Profile');
    }
}

function logAuditEvent(action, details, options) {
    options = options || {};
    if (!window.currentUser) return Promise.resolve();
    var body = {
        action: action,
        details: details || '',
        outcome: options.outcome || 'success',
        eventType: options.eventType || 'lifecycle',
        entityType: options.entityType || '',
        entityName: options.entityName || '',
        entityId: options.entityId,
        reason: options.reason || '',
        extra: options.extra || {}
    };
    return apiRequest(API_BASE + '/api/data/audit-log/event', {
        method: 'POST',
        body: body
    }).catch(function () {});
}

function showAuditTrailsLoadingOverlay() {
    hideAuditTrailsLoadingOverlay();
    showLoadingOverlay('Audit Trails', 'Fetching audit trails...', { cancellable: false });
    _auditLoadMessageTimers.push(setTimeout(function () {
        setLoadingMessage('Processing audit trails...', 'Please wait.');
    }, 450));
    _auditLoadMessageTimers.push(setTimeout(function () {
        setLoadingMessage('Loading audit trails...', 'Please wait.');
    }, 950));
}

function hideAuditTrailsLoadingOverlay() {
    _auditLoadMessageTimers.forEach(function (id) { clearTimeout(id); });
    _auditLoadMessageTimers = [];
    hideLoadingOverlay();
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
    var coreActions = [
        'Login', 'Logout', 'Logout (inactivity timeout)', 'User logged in',
        'Entered screen', 'Exited screen',
        'Opened Quick Test', 'Opened Load Recipe', 'Opened Manage Recipe', 'Loaded recipe',
        'Opened disabled recipes',
        'Test started', 'Quick test started', 'Test finished', 'Test aborted', 'Test auto-aborted',
        'Test performed', 'Quick test performed',
        'Entered distance validation', 'Entered load validation',
        'Entered USP 1 validation', 'Entered USP 2 validation',
        'Validation started', 'Validation finished', 'Validation aborted',
        'holder error', 'check adaptor and holder', 'Holder check error',
        'Validation performed', 'Report saved', 'Report generated', 'Report approved',
        'Report aborted', 'Report aborted (power loss)', 'Report PDF generated',
        'Recipe created', 'Recipe edited', 'Recipe approved', 'Power interruption',
        'Power interruption logout',
        'Approval verification', 'Disable Recipe', 'Recipe disabled',
        'Export approved', 'Reports exported', 'Audit trail exported', 'Recipes exported',
        'Validation due date set', 'Calibration due date set',
        'Added new user', 'Password changed', 'User create', 'User update',
        'User enabled', 'User unlocked', 'User disabled', 'User disable', 'User disable approved'
    ];
    coreActions.forEach(function (a) {
        if (actions.indexOf(a) === -1) actions.push(a);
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

function _renderAuditLogRows(tbody, list) {
    if (!tbody) return;
    tbody.innerHTML = '';
    if (!list || !list.length) {
        var emptyRow = document.createElement('tr');
        emptyRow.innerHTML = '<td colspan="5">No audit entries match the filters.</td>';
        tbody.appendChild(emptyRow);
        return;
    }
    list.forEach(function (entry) {
        var row = document.createElement('tr');
        row.innerHTML = '<td>' + (entry.dateTime || '') + '</td><td>' + (entry.user || '--') + '</td><td>' + displayRoleLabel(entry.role || '--') + '</td><td>' + (entry.action || '') + '</td><td>' + formatAuditDetailsText(entry.details || '') + '</td>';
        tbody.appendChild(row);
    });
}

/** Reload session user from server (picks up permission changes without full re-login). */
function refreshSessionUserFromServer() {
    return apiRequest(API_BASE + '/api/data/auth/current-user', { method: 'GET' })
        .then(function (data) {
            var user = data && data.user ? data.user : null;
            // [] is truthy in JS but is not a session (legacy API bug).
            if (!user || typeof user !== 'object' || Array.isArray(user) || !(user.username || user.name)) {
                return null;
            }
            if (typeof window !== 'undefined') window.currentUser = user;
            if (typeof currentUser !== 'undefined') currentUser = user;
            try {
                localStorage.setItem('currentUser', JSON.stringify(user));
            } catch (e) { /* ignore */ }
            if (typeof updateUIForUser === 'function') updateUIForUser();
            if (typeof refreshValidatePageAccess === 'function') refreshValidatePageAccess();
            return user;
        })
        .catch(function () {
            return null;
        });
}

/**
 * On page load / refresh: always require a fresh login (TapDensity/Friability CFR).
 * Never restore server or localStorage session into the UI.
 */
function initAppSessionOnLoad() {
    try { localStorage.removeItem('currentUser'); } catch (e) { /* ignore */ }
    if (typeof currentUser !== 'undefined') currentUser = null;
    if (typeof window !== 'undefined') window.currentUser = null;
    if (typeof clearReportApprovalGate === 'function') clearReportApprovalGate();
    window._lastReportPreview = null;
    window._mandatoryPasswordResetPending = false;
    var base = (typeof API_BASE !== 'undefined' ? API_BASE : '');
    var resetUrl = base + '/api/data/auth/session-ui-reset';
    return fetch(resetUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}'
    }).catch(function () {
        return null;
    }).finally(function () {
        if (typeof showLoginScreen === 'function') showLoginScreen();
        else if (typeof goToPage === 'function') goToPage('login');
    }).then(function () {
        return null;
    });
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
    var mp = document.querySelector('.profile-actions button[onclick*="manage-members"]');
    var am = document.querySelector('.profile-actions button[onclick*="openAddMember"]');
    if (mp) mp.style.display = u && typeof canAccess === 'function' && canAccess(u, 'user-manage') ? '' : 'none';
    if (am) am.style.display = u && typeof canAccess === 'function' && canAccess(u, 'user-add') ? '' : 'none';
    if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();
    if (typeof refreshReportsActionButtons === 'function') refreshReportsActionButtons();
    if (typeof updateSettingsVisibility === 'function') updateSettingsVisibility();
}

function updateUIForUser() {
    refreshShellAccessVisibility();
    if (typeof refreshReportsActionButtons === 'function') refreshReportsActionButtons();
    if (typeof updateSettingsVisibility === 'function') updateSettingsVisibility();
    if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();
    var user = window.currentUser || (typeof currentUser !== 'undefined' ? currentUser : null);
    if (!user) return;
    var profileNameEl = document.getElementById('profile-name-display');
    var profileRoleEl = document.getElementById('profile-role-display');
    var profileEditNameEl = document.getElementById('profile-fullname');
    var profileUserIdEl = document.getElementById('profile-userid');
    if (profileNameEl) profileNameEl.textContent = user.name || '';
    if (profileRoleEl) profileRoleEl.textContent = displayRoleLabel(user.role || '');
    if (profileEditNameEl) {
        profileEditNameEl.value = user.name || '';
        profileEditNameEl.readOnly = true;
    }
    if (profileUserIdEl) {
        profileUserIdEl.value = user.username || '';
        profileUserIdEl.readOnly = true;
    }
}

(function () {
    var _baseLoadReports = typeof loadReports === 'function' ? loadReports : null;
    window.loadReports = function loadReports(filterType) {
        if (filterType === 'audit') {
            if (typeof currentReportFilter !== 'undefined') {
                currentReportFilter = 'audit';
            }
            var tbody = document.getElementById('reports-table-body');
            var theadRow = document.getElementById('reports-thead-row');
            var bar = document.getElementById('audit-filters-bar');
            if (!tbody) return;
            if (typeof initAuditReportsVisibility === 'function') initAuditReportsVisibility();
            tbody.innerHTML = '';
            if (typeof canViewAuditLog === 'function' && !canViewAuditLog()) {
                denyPermission('view audit trails');
                return;
            }
            if (bar) bar.style.display = '';
            if (theadRow) theadRow.innerHTML = '<th>Date & Time</th><th>User</th><th>Role</th><th>Action</th><th>Details</th>';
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
            if (userEl && userEl.value) q.push('user=' + encodeURIComponent(userEl.value));
            if (roleEl && roleEl.value) q.push('role=' + encodeURIComponent(roleEl.value));
            if (actionEl && actionEl.value) q.push('action=' + encodeURIComponent(actionEl.value));
            if (fromTs) q.push('from=' + fromTs);
            if (toTs) q.push('to=' + toTs);
            var auditUrl = API_BASE + '/api/data/audit-log' + (q.length ? '?' + q.join('&') : '');
            showAuditTrailsLoadingOverlay();
            apiRequest(auditUrl).then(function (data) {
                var list = (data && data.entries) ? data.entries : [];
                var filterTask = Promise.resolve();
                if (userEl && userEl.options.length <= 1) {
                    filterTask = apiRequest(API_BASE + '/api/data/audit-log').then(function (full) {
                        var fullList = (full && full.entries) ? full.entries : [];
                        _populateAuditFilterDropdowns(userEl, actionEl, fullList);
                    }).catch(function () {});
                }
                return filterTask.then(function () {
                    _renderAuditLogRows(tbody, list);
                });
            }).catch(function () {
                tbody.innerHTML = '';
                var emptyRow = document.createElement('tr');
                emptyRow.innerHTML = '<td colspan="5">Unable to load audit log.</td>';
                tbody.appendChild(emptyRow);
            }).finally(function () {
                hideAuditTrailsLoadingOverlay();
            });
            return;
        }
        var bar = document.getElementById('audit-filters-bar');
        if (bar) bar.style.display = 'none';
        if (_baseLoadReports) return _baseLoadReports(filterType);
    };
})();

(function () {
    var _origGoToPage = typeof goToPage === 'function' ? goToPage : null;
    if (_origGoToPage && !_origGoToPage._complianceWrapped) {
        function goToPageWrapped(pageName) {
            var result = _origGoToPage.apply(this, arguments);
            if (pageName === 'add-member' && typeof _refreshAddMemberPermissionsPanelVisibility === 'function') {
                setTimeout(_refreshAddMemberPermissionsPanelVisibility, 0);
            }
            if (typeof refreshReportsActionButtons === 'function') {
                if (pageName === 'reports') {
                    refreshReportsActionButtons();
                } else if (pageName === 'report-preview') {
                    setTimeout(refreshReportsActionButtons, 50);
                }
            }
            return result;
        }
        goToPageWrapped._complianceWrapped = true;
        window.goToPage = goToPageWrapped;
    }
})();

// ----- User power groups (Settings blueprints) -----
var _userGroupsCache = [];
var _editingUserGroupId = null;
var _userGroupFeatureOverrides = { allow: [], deny: [] };

function manageUserGroups() {
    if (typeof canEditMembers === 'function' && !canEditMembers() &&
        typeof sessionCanAssignFeatureOverrides === 'function' && !sessionCanAssignFeatureOverrides()) {
        showModalCompat('You do not have permission to manage profile powers.', 'Permission');
        return;
    }
    goToPage('manage-user-groups');
    displayUserGroupsList({ status: 'active' });
}

function displayUserGroupsList(opts) {
    opts = opts || {};
    var status = String(opts.status || 'active').toLowerCase();
    if (status !== 'disabled') status = 'active';
    var isDisabledView = status === 'disabled';
    var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : function () {});
    apiRequest(API_BASE + '/api/data/user-groups?status=' + encodeURIComponent(status), { method: 'GET' })
        .then(function (data) {
            var groups = (data && data.groups && Array.isArray(data.groups)) ? data.groups : [];
            if (!isDisabledView) _userGroupsCache = groups;
            var tbody = document.getElementById(isDisabledView ? 'disabled-user-groups-table-body' : 'user-groups-table-body');
            var table = document.getElementById(isDisabledView ? 'disabled-user-groups-table' : 'user-groups-table');
            var emptyEl = document.getElementById(isDisabledView ? 'disabled-user-groups-empty-state' : 'user-groups-empty-state');
            if (!tbody) return;
            tbody.innerHTML = '';
            if (!groups.length) {
                if (table) table.style.display = 'none';
                if (emptyEl) emptyEl.style.display = '';
                return;
            }
            if (table) table.style.display = '';
            if (emptyEl) emptyEl.style.display = 'none';
            var catalog = (typeof getPermissionCardCatalog === 'function') ? getPermissionCardCatalog() : [];
            var labelMap = {};
            catalog.forEach(function (c) { labelMap[c.key] = c.label; });
            groups.forEach(function (g) {
                var tr = document.createElement('tr');
                var allow = (g.allow || []).map(function (k) { return labelMap[k] || k; }).join(', ');
                var actions = isDisabledView
                    ? ('<button class="btn-member-action btn-enable" onclick="enableUserGroup(' + (g.id || 0) + ')">Enable</button>')
                    : ('<button class="btn-member-action btn-edit" onclick="openEditUserGroup(' + (g.id || 0) + ')">Edit</button>' +
                       '<button class="btn-member-action btn-disable" onclick="disableUserGroup(' + (g.id || 0) + ')">Disable</button>');
                tr.innerHTML =
                    '<td>' + (g.name || '') + '</td>' +
                    '<td>' + (allow || '—') + '</td>' +
                    '<td class="member-actions-cell">' + actions + '</td>';
                tbody.appendChild(tr);
            });
        })
        .catch(function (err) {
            show('Failed to load user groups: ' + (err && err.message ? err.message : 'Unknown error'), 'User Groups');
        });
}

function enableUserGroup(id) {
    if (!id) return;
    var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : function () {});
    (typeof showConfirmModal === "function" ? showConfirmModal : showConfirmModalCompat)('Enable this profile power group?', 'Enable Group').then(function (ok) {
        if (!ok) return;
        return apiRequest(API_BASE + '/api/data/user-groups/' + id + '/enable', { method: 'POST' }).then(function () {
            show('Profile power enabled.', 'User Groups');
            displayUserGroupsList({ status: 'disabled' });
        });
    }).catch(function (err) {
        show('Failed to enable group: ' + (err && err.message ? err.message : 'Unknown error'), 'User Groups');
    });
}


function startUserGroupCreation() {
    _editingUserGroupId = null;
    _userGroupFeatureOverrides = { allow: [], deny: [] };
    var nameEl = document.getElementById('user-group-name');
    var titleEl = document.getElementById('user-group-page-title');
    if (nameEl) nameEl.value = '';
    if (titleEl) titleEl.textContent = 'Create Profile Power';
    renderUserGroupPermissionCards();
    goToPage('edit-user-group');
}

function openEditUserGroup(id) {
    apiRequest(API_BASE + '/api/data/user-groups?status=all', { method: 'GET' })
        .then(function (data) {
            var groups = (data && data.groups) ? data.groups : [];
            var g = groups.find(function (x) { return Number(x.id) === Number(id); });
            if (!g) throw new Error('Group not found');
            _editingUserGroupId = g.id;
            _userGroupFeatureOverrides = { allow: (g.allow || []).slice(), deny: [] };
            var nameEl = document.getElementById('user-group-name');
            var titleEl = document.getElementById('user-group-page-title');
            if (nameEl) nameEl.value = g.name || '';
            if (titleEl) titleEl.textContent = 'Edit Profile Power';
            renderUserGroupPermissionCards();
            goToPage('edit-user-group');
        })
        .catch(function (err) {
            showModalCompat('Failed to load group: ' + (err && err.message ? err.message : 'Unknown error'), 'User Groups');
        });
}

function renderUserGroupPermissionCards() {
    var grid = document.getElementById('user-group-permission-cards-grid');
    if (!grid) return;
    grid.innerHTML = '';
    var catalog = (typeof getPermissionCardCatalog === 'function')
        ? getPermissionCardCatalog()
        : ((typeof getFeatureCatalog === 'function') ? getFeatureCatalog() : []);
    if (!_userGroupFeatureOverrides) _userGroupFeatureOverrides = { allow: [], deny: [] };
    catalog.forEach(function (feature) {
        var key = feature.key;
        if (_isProtectedFeatureKey(key)) return;
        var selected = _userGroupFeatureOverrides.allow.indexOf(key) !== -1;
        var accent = feature.accent != null ? feature.accent : 0;
        var card = document.createElement('div');
        card.className = 'permission-card' + (selected ? ' is-selected permission-card--accent-' + accent : '');
        card.setAttribute('data-feature-key', key);
        card.innerHTML =
            '<div class="permission-card-title">' + feature.label + '</div>' +
            '<div class="permission-card-desc">' + (feature.description || '') + '</div>';
        card.addEventListener('click', function () {
            var i = _userGroupFeatureOverrides.allow.indexOf(key);
            if (i === -1) _userGroupFeatureOverrides.allow.push(key);
            else _userGroupFeatureOverrides.allow.splice(i, 1);
            renderUserGroupPermissionCards();
        });
        grid.appendChild(card);
    });
}

function saveUserGroupForm() {
    var nameEl = document.getElementById('user-group-name');
    var name = nameEl && nameEl.value ? nameEl.value.trim() : '';
    var allow = (_userGroupFeatureOverrides && _userGroupFeatureOverrides.allow) ? _userGroupFeatureOverrides.allow.slice() : [];
    if (!name) {
        showModalCompat('Group name is required.', 'User Groups');
        return;
    }
    if (!allow.length) {
        showModalCompat('Select at least one permission for the group.', 'User Groups');
        return;
    }
    var payload = { name: name, allow: allow };
    var req;
    if (_editingUserGroupId != null) {
        payload.id = _editingUserGroupId;
        req = apiRequest(API_BASE + '/api/data/user-groups/' + _editingUserGroupId, { method: 'PUT', body: payload });
    } else {
        req = apiRequest(API_BASE + '/api/data/user-groups', { method: 'POST', body: payload });
    }
    req.then(function () {
        _editingUserGroupId = null;
        showModalCompat('Profile power saved.', 'Profile Powers');
        goToPage('manage-user-groups');
        displayUserGroupsList();
    }).catch(function (err) {
        showModalCompat('Failed to save group: ' + (err && err.message ? err.message : 'Unknown error'), 'User Groups');
    });
}

function disableUserGroup(id) {
    if (!id) return;
    showConfirmModalCompat('Disable this profile power group?', 'Disable Group').then(function (ok) {
        if (!ok) return;
        return apiRequest(API_BASE + '/api/data/user-groups/' + id, { method: 'DELETE' }).then(function () {
            showModalCompat('Profile power disabled.', 'Profile Powers');
            displayUserGroupsList();
        });
    }).catch(function (err) {
        showModalCompat('Failed to disable group: ' + (err && err.message ? err.message : 'Unknown error'), 'User Groups');
    });
}

function _loadUserGroupsIntoMemberForm() {
    var sel = document.getElementById('add-member-user-group');
    if (!sel) return;
    apiRequest(API_BASE + '/api/data/user-groups?status=active', { method: 'GET' })
        .then(function (data) {
            _userGroupsCache = (data && data.groups && Array.isArray(data.groups)) ? data.groups : [];
            var current = sel.value;
            sel.innerHTML = '<option value="">— Select profile power —</option>';
            _userGroupsCache.forEach(function (g) {
                var opt = document.createElement('option');
                opt.value = String(g.id);
                opt.textContent = g.name || ('Group ' + g.id);
                sel.appendChild(opt);
            });
            if (current) sel.value = current;
        })
        .catch(function () { /* non-fatal */ });
}

function applySelectedUserGroupToMemberForm() {
    var sel = document.getElementById('add-member-user-group');
    var panel = document.getElementById('add-member-permissions-panel');
    if (!sel || !sel.value) {
        if (typeof _addMemberFeatureOverrides !== 'undefined') {
            _addMemberFeatureOverrides = { allow: [], deny: [] };
        }
        if (panel) {
            panel.classList.add('is-hidden');
            panel.setAttribute('aria-hidden', 'true');
        }
        if (typeof renderAddMemberPermissionCards === 'function') renderAddMemberPermissionCards({ locked: true });
        var roleHidden = document.getElementById('selected-role');
        if (roleHidden) roleHidden.value = '';
        return;
    }
    var g = (_userGroupsCache || []).find(function (x) { return String(x.id) === String(sel.value); });
    if (!g) return;
    var roleHidden = document.getElementById('selected-role');
    if (roleHidden) roleHidden.value = g.name || '';
    if (typeof _addMemberFeatureOverrides !== 'undefined') {
        _addMemberFeatureOverrides = { allow: (g.allow || []).slice(), deny: [] };
    }
    if (typeof renderAddMemberPermissionCards === 'function') renderAddMemberPermissionCards({ locked: true });
    if (panel) {
        panel.classList.remove('is-hidden');
        panel.setAttribute('aria-hidden', 'false');
    }
}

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
var _pendingEditMemberDraft = null;
var _auditLoadMessageTimers = _auditLoadMessageTimers || [];

function discardPendingNewMemberDraft() {
    if (typeof discardPendingEnableMemberDraft === 'function') discardPendingEnableMemberDraft();
    _pendingNewMemberDraft = null;
    window._pendingNewMemberDraft = null;
    _pendingEditMemberDraft = null;
    window._pendingEditMemberDraft = null;
    _addMemberLastSavedId = null;
    window._addMemberLastSavedId = null;
}

function discardPendingMemberDrafts() {
    if (typeof discardPendingEnableMemberDraft === 'function') discardPendingEnableMemberDraft();
    discardPendingNewMemberDraft();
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
        // Clear create draft only; keep last saved id.
        _pendingNewMemberDraft = null;
        window._pendingNewMemberDraft = null;
        _addMemberLastSavedId = data.id;
        window._addMemberLastSavedId = data.id;
        return { data: data, member: savedMember };
    });
}

function commitPendingEditMemberDraft() {
    var draft = _pendingEditMemberDraft || window._pendingEditMemberDraft;
    if (!draft || draft.memberId == null || !draft.member) return Promise.resolve(null);
    return apiRequest(API_BASE + '/api/data/members/' + draft.memberId, {
        method: 'PUT',
        body: draft.member
    }).then(function (data) {
        _pendingEditMemberDraft = null;
        window._pendingEditMemberDraft = null;
        return data;
    });
}

function commitAllPendingMemberDrafts(bioMeta) {
    bioMeta = bioMeta || null;
    var createDraft = _pendingNewMemberDraft || window._pendingNewMemberDraft || null;
    if (createDraft && bioMeta && bioMeta.templateId != null) {
        createDraft.fingerprintTemplateId = bioMeta.templateId;
        createDraft.biometricEnrollmentStatus = 'enrolled';
        createDraft.biometricEnrolledAt = Math.floor(Date.now() / 1000);
        createDraft.biometricEnabled = true;
        _pendingNewMemberDraft = createDraft;
        window._pendingNewMemberDraft = createDraft;
    }
    var editDraft = _pendingEditMemberDraft || window._pendingEditMemberDraft || null;
    if (editDraft && editDraft.member && bioMeta && bioMeta.templateId != null) {
        editDraft.member.fingerprintTemplateId = bioMeta.templateId;
        editDraft.member.biometricEnrollmentStatus = 'enrolled';
        editDraft.member.biometricEnrolledAt = Math.floor(Date.now() / 1000);
        editDraft.member.biometricEnabled = true;
        _pendingEditMemberDraft = editDraft;
        window._pendingEditMemberDraft = editDraft;
    }
    if (createDraft) return commitPendingNewMemberDraft();
    if (editDraft) return commitPendingEditMemberDraft();
    return Promise.resolve(null);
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
    if (!r) return '--';
    var key = r.toLowerCase();
    if (key === 'supervisor' || key === 'reviewer') return 'Reviewer';
    if (key === 'admin') return 'Admin';
    if (key === 'qa') return 'QA';
    if (key === 'factory') return 'Factory';
    if (key === 'user') return 'User';
    if (key === 'operator') return 'Operator';
    // Normalize ALL-CAPS custom profile-power names (e.g. ADMIN → Admin, REV → Rev)
    if (r === r.toUpperCase() && /[A-Z]/.test(r) && r.length > 1) {
        return r.charAt(0).toUpperCase() + r.slice(1).toLowerCase();
    }
    return r;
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
    if (roleContainer) roleContainer.style.display = 'none';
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
                var pref = member.userGroupId != null ? member.userGroupId : null;
                _loadUserGroupsIntoMemberForm(pref).then(function () {
                    var gsel = document.getElementById('add-member-user-group');
                    if (!gsel) return;
                    if (pref != null) {
                        gsel.value = String(pref);
                    } else if (member.role) {
                        var match = (_userGroupsCache || []).find(function (g) {
                            return String(g.name || '') === String(member.role || '');
                        });
                        if (match) gsel.value = String(match.id);
                    }
                    if (typeof applySelectedUserGroupToMemberForm === 'function') applySelectedUserGroupToMemberForm();
                });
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
            if (typeof applySelectedUserGroupToMemberForm === 'function') applySelectedUserGroupToMemberForm();
            var groupMeta = (typeof _selectedUserGroupMeta === 'function') ? _selectedUserGroupMeta() : null;
            if (!groupMeta && !isSelf) {
                showAppModal('Select a profile power for this member.', modalTitle);
                return Promise.reject(new Error('permissions'));
            }
            if (groupMeta) {
                member.role = groupMeta.name;
                member.userGroupId = groupMeta.id;
                member.userGroupName = groupMeta.name;
                role = groupMeta.name;
            }
            if (password) {
                member.password = password;
            }
            var savedAllowList = null;
            if (_editingMemberPermissionsActive && (isSelf || sessionCanAssignFeatureOverrides())) {
                var overrides = _addMemberFeatureOverrides || { allow: [], deny: [] };
                if ((!overrides.allow || !overrides.allow.length) && groupMeta && groupMeta.allow && groupMeta.allow.length) {
                    overrides = { allow: groupMeta.allow.slice(), deny: [] };
                    _addMemberFeatureOverrides = overrides;
                }
                savedAllowList = (overrides.allow || []).slice();
                if (savedAllowList.length < 1) {
                    showModalCompat(
                        'This profile power has no permission cards. Edit it in Settings → Profile Powers (include Recipes if needed), then select it again.',
                        modalTitle
                    );
                    return Promise.reject(new Error('permissions'));
                }
                member.featureOverrides = { allow: savedAllowList, deny: [] };
            }
            var canManage = typeof canEditMembers === 'function' && canEditMembers();
            var deferBio = !!(typeof biometricEnabledSetting !== 'undefined' && biometricEnabledSetting && canManage && !isSelf);
            if (deferBio) {
                _pendingEditMemberDraft = { memberId: memberId, member: member, isSelf: false };
                window._pendingEditMemberDraft = _pendingEditMemberDraft;
                editingMemberId = null;
                _editingMemberPermissionsActive = false;
                _clearAddMemberForm();
                window._biometricEnrollReturnPage = 'manage-members';
                if (typeof _populateMemberBiometricSummary === 'function') {
                    _populateMemberBiometricSummary({
                        id: memberId,
                        username: username,
                        name: fullName,
                        role: role
                    });
                }
                goToPage('member-biometric');
                return Promise.reject(new Error('deferred-biometric'));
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
            if (err && err.message === 'deferred-biometric') return;
            showModalCompat('Failed to update profile: ' + (err && err.message ? err.message : 'Unknown error'), modalTitle);
        });
}

// ----- User power groups (Settings blueprints) -----
var _userGroupsCache = _userGroupsCache || [];
var _editingUserGroupId = null;
var _userGroupFeatureOverrides = { allow: [], deny: [] };

function manageUserGroups() {
    if (typeof canEditMembers === 'function' && !canEditMembers()) {
        var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : null);
        if (show) show('You do not have permission to manage profile powers.', 'Permission');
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
    showConfirmModal('Enable this profile power group?', 'Enable Group').then(function (ok) {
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
    if (typeof renderUserGroupPermissionCards === 'function') renderUserGroupPermissionCards();
    goToPage('edit-user-group');
}

function openEditUserGroup(id) {
    if (!id) return;
    var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : function () {});
    apiRequest(API_BASE + '/api/data/user-groups?status=all', { method: 'GET' })
        .then(function (data) {
            var groups = (data && data.groups && Array.isArray(data.groups)) ? data.groups : [];
            var g = groups.find(function (x) { return Number(x.id) === Number(id); });
            if (!g) throw new Error('Group not found');
            _editingUserGroupId = g.id;
            _userGroupFeatureOverrides = { allow: (g.allow || []).slice(), deny: [] };
            var nameEl = document.getElementById('user-group-name');
            var titleEl = document.getElementById('user-group-page-title');
            if (nameEl) nameEl.value = g.name || '';
            if (titleEl) titleEl.textContent = 'Edit Profile Power';
            if (typeof renderUserGroupPermissionCards === 'function') renderUserGroupPermissionCards();
            goToPage('edit-user-group');
        })
        .catch(function (err) {
            show('Failed to load group: ' + (err && err.message ? err.message : 'Unknown error'), 'User Groups');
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
    _userGroupFeatureOverrides.deny = [];
    catalog.forEach(function (feature) {
        var key = feature.key;
        if (key === 'dashboard' || key === 'factory-settings' || key === 'factory-reset') return;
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
    var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : function () {});
    var nameEl = document.getElementById('user-group-name');
    var name = nameEl && nameEl.value ? nameEl.value.trim() : '';
    var allow = (_userGroupFeatureOverrides && _userGroupFeatureOverrides.allow) ? _userGroupFeatureOverrides.allow.slice() : [];
    if (!name) {
        show('Group name is required.', 'User Groups');
        return;
    }
    if (!allow.length) {
        show('Select at least one permission for the group.', 'User Groups');
        return;
    }
    if (_editingUserGroupId == null) {
        var activeCount = (_userGroupsCache || []).filter(function (g) {
            return g && String(g.status || 'active').toLowerCase() !== 'disabled';
        }).length;
        if (activeCount >= 10) {
            show('Maximum of 10 profile power groups allowed.', 'User Groups');
            return;
        }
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
        show('User group saved.', 'User Groups');
        goToPage('manage-user-groups');
        displayUserGroupsList({ status: 'active' });
    }).catch(function (err) {
        show('Failed to save group: ' + (err && err.message ? err.message : 'Unknown error'), 'User Groups');
    });
}

function disableUserGroup(id) {
    if (!id) return;
    var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : function () {});
    showConfirmModal('Disable this user group?', 'Disable Group').then(function (ok) {
        if (!ok) return;
        return apiRequest(API_BASE + '/api/data/user-groups/' + id, { method: 'DELETE' }).then(function () {
            show('User group disabled.', 'User Groups');
            displayUserGroupsList({ status: 'active' });
        });
    }).catch(function (err) {
        show('Failed to disable group: ' + (err && err.message ? err.message : 'Unknown error'), 'User Groups');
    });
}



function _selectedUserGroupMeta() {
    var sel = document.getElementById('add-member-user-group');
    if (!sel || !String(sel.value || '').trim()) return null;
    var g = (_userGroupsCache || []).find(function (x) { return String(x.id) === String(sel.value); });
    if (!g) return null;
    return {
        id: g.id,
        name: g.name || ('Group ' + g.id),
        allow: (g.allow || []).slice(),
        deny: (g.deny || []).slice()
    };
}

function selectMemberUserGroup(groupId) {
    var sel = document.getElementById('add-member-user-group');
    if (sel) sel.value = String(groupId == null ? '' : groupId);
    if (typeof _syncUserGroupPowerButtonSelection === 'function') _syncUserGroupPowerButtonSelection();
    if (typeof applySelectedUserGroupToMemberForm === 'function') applySelectedUserGroupToMemberForm();
}

function _syncUserGroupPowerButtonSelection() {
    var sel = document.getElementById('add-member-user-group');
    var grid = document.getElementById('add-member-user-group-buttons');
    if (!grid) return;
    var cur = sel ? String(sel.value || '') : '';
    var buttons = grid.querySelectorAll('.profile-power-btn');
    for (var i = 0; i < buttons.length; i++) {
        var btn = buttons[i];
        btn.classList.toggle('is-selected', String(btn.getAttribute('data-group-id') || '') === cur);
    }
}

function _renderUserGroupPowerButtons(preferredId) {
    var sel = document.getElementById('add-member-user-group');
    var grid = document.getElementById('add-member-user-group-buttons');
    if (!grid) return;
    grid.innerHTML = '';
    var groups = _userGroupsCache || [];
    if (!groups.length) {
        grid.innerHTML = '<div class="profile-power-empty">No active profile powers yet. Create one in Settings → Profile Powers.</div>';
        if (sel) sel.value = '';
        return;
    }
    groups.forEach(function (g) {
        if (!g) return;
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'profile-power-btn';
        btn.setAttribute('data-group-id', String(g.id));
        btn.textContent = g.name || ('Group ' + g.id);
        btn.addEventListener('click', function () {
            if (typeof selectMemberUserGroup === 'function') selectMemberUserGroup(g.id);
        });
        grid.appendChild(btn);
    });
    var pick = (preferredId != null && preferredId !== '') ? String(preferredId) : (sel ? String(sel.value || '') : '');
    if (sel) sel.value = pick;
    _syncUserGroupPowerButtonSelection();
}

function _loadUserGroupsIntoMemberForm(preferredId) {
    var sel = document.getElementById('add-member-user-group');
    if (!sel) return Promise.resolve();
    return apiRequest(API_BASE + '/api/data/user-groups?status=active', { method: 'GET' })
        .then(function (data) {
            _userGroupsCache = (data && data.groups && Array.isArray(data.groups)) ? data.groups : [];
            var pick = '';
            if (preferredId != null && preferredId !== '') {
                pick = String(preferredId);
            } else if (typeof editingMemberId !== 'undefined' && editingMemberId != null) {
                pick = '';
            } else {
                pick = '';
            }
            var grid = document.getElementById('add-member-user-group-buttons');
            if (grid) {
                if (sel.tagName === 'SELECT') {
                    // replaced by hidden input in HTML; keep defensive path
                }
                sel.value = pick;
                if (typeof _renderUserGroupPowerButtons === 'function') {
                    _renderUserGroupPowerButtons(pick);
                }
            } else if (sel.tagName === 'SELECT') {
                sel.innerHTML = '<option value="">— Select profile power —</option>';
                _userGroupsCache.forEach(function (g) {
                    var opt = document.createElement('option');
                    opt.value = String(g.id);
                    opt.textContent = g.name || ('Group ' + g.id);
                    sel.appendChild(opt);
                });
                sel.value = pick;
            } else {
                sel.value = pick;
            }
            if (typeof applySelectedUserGroupToMemberForm === 'function') {
                applySelectedUserGroupToMemberForm();
            }
        })
        .catch(function () { /* non-fatal */ });
}

function openAddMember() {
    var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : function () {});
    if (typeof canPerformAction === 'function') {
        var who = (typeof window !== 'undefined' && window.currentUser) ? window.currentUser : (typeof getCurrentRole === 'function' ? getCurrentRole() : null);
        if (who && !canPerformAction(who, 'user-add', 'create') &&
            !(typeof isFactoryLikeRole === 'function' && isFactoryLikeRole(who.role || who, who))) {
            show('You do not have permission to add new members.', 'Permission');
            return;
        }
    }
    if (typeof _editingMemberPermissionsActive !== 'undefined') _editingMemberPermissionsActive = true;
    editingMemberId = null;
    if (typeof discardPendingMemberDrafts === 'function') discardPendingMemberDrafts();
    else if (typeof discardPendingNewMemberDraft === 'function') discardPendingNewMemberDraft();
    if (typeof _clearAddMemberForm === 'function') _clearAddMemberForm();
    if (typeof _refreshAddMemberPermissionsPanelVisibility === 'function') _refreshAddMemberPermissionsPanelVisibility();
    if (typeof _loadUserGroupsIntoMemberForm === 'function') _loadUserGroupsIntoMemberForm();
    goToPage('add-member');
    setTimeout(function () {
        if (typeof ensureAddMemberPageScroll === 'function') ensureAddMemberPageScroll();
        var f = document.getElementById('add-fullname');
        if (f) f.focus();
    }, 60);
}

function cancelAddMemberEdit() {
    var returnToManage = (typeof editingMemberId !== 'undefined' && editingMemberId != null)
        || !!(window._pendingNewMemberDraft)
        || !!(typeof _pendingNewMemberDraft !== 'undefined' && _pendingNewMemberDraft);
    if (typeof discardPendingMemberDrafts === 'function') discardPendingMemberDrafts();
    else if (typeof discardPendingNewMemberDraft === 'function') discardPendingNewMemberDraft();
    if (typeof _clearAddMemberForm === 'function') _clearAddMemberForm();
    goToPage(returnToManage ? 'manage-members' : 'user-profile');
}


function applySelectedUserGroupToMemberForm() {
    if (typeof _syncUserGroupPowerButtonSelection === 'function') _syncUserGroupPowerButtonSelection();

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
    var role = roleHidden && roleHidden.value ? roleHidden.value : 'User';

    if (!fullName || !username || !password || !confirmPassword) {
        showModalCompat('Please fill all fields.', 'Add Member');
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

    // Selecting a Profile Power must apply its cards before validation (recipes/powers live on the group).
    if (typeof applySelectedUserGroupToMemberForm === 'function') applySelectedUserGroupToMemberForm();

    var groupMeta = (typeof _selectedUserGroupMeta === 'function') ? _selectedUserGroupMeta() : null;
    if (!groupMeta) {
        showAppModal('Select a profile power for this member.', 'Add Member');
        return;
    }
    var overrides = _addMemberFeatureOverrides || { allow: [], deny: [] };
    if ((!overrides.allow || !overrides.allow.length) && groupMeta.allow && groupMeta.allow.length) {
        overrides = { allow: groupMeta.allow.slice(), deny: [] };
        _addMemberFeatureOverrides = overrides;
    }
    var hasOverrides = (overrides.allow && overrides.allow.length) || (overrides.deny && overrides.deny.length);
    if (hasOverrides && !sessionCanAssignFeatureOverrides()) {
        showModalCompat('You do not have permission to assign permission cards when creating a member.', 'Add Member');
        return;
    }
    var allowList = (overrides.allow && overrides.allow.length) ? overrides.allow : [];
    if (allowList.length < 1) {
        showModalCompat(
            'This profile power has no permission cards. Edit it in Settings → Profile Powers (include Recipes if needed), then select it again.',
            'Add Member'
        );
        return;
    }
    role = groupMeta.name;
    var roleHiddenEl = document.getElementById('selected-role');
    if (roleHiddenEl) roleHiddenEl.value = role;
    var payload = {
        name: fullName,
        username: username,
        password: password,
        role: role,
        userGroupId: groupMeta.id,
        userGroupName: groupMeta.name,
        featureOverrides: {
            allow: (overrides.allow || []).slice(),
            deny: []
        }
    };

    // Defer persist until Skip / biometric success so Back does not create the member.
    _pendingNewMemberDraft = payload;
    window._pendingNewMemberDraft = payload;
    _clearAddMemberForm();

    // Match enable-flow default: undefined factory flag means biometric is on.
    var bioOn = (typeof biometricEnabledSetting === 'undefined') ? true : !!biometricEnabledSetting;
    if (typeof normalizeBiometricEnabled === 'function') {
        bioOn = normalizeBiometricEnabled(biometricEnabledSetting);
    }
    if (bioOn) {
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
    if (titleEl) titleEl.textContent = 'Change Profile Power for ' + (member.name || member.username || '');
    if (currentEl) currentEl.textContent = 'Current: ' + displayRoleLabel(member.role);
    var sel = document.getElementById('role-modal-user-group');
    function fillRoleModalGroups(groups) {
        if (!sel) return;
        var curId = member.userGroupId != null ? String(member.userGroupId) : '';
        sel.innerHTML = '<option value="">— Select profile power —</option>';
        (groups || []).forEach(function (g) {
            if (!g || String(g.status || 'active').toLowerCase() === 'disabled') return;
            var opt = document.createElement('option');
            opt.value = String(g.id);
            opt.textContent = g.name || ('Group ' + g.id);
            sel.appendChild(opt);
        });
        if (curId) sel.value = curId;
        else if (member.role) {
            var match = (groups || []).find(function (g) { return String(g.name || '') === String(member.role || ''); });
            if (match) sel.value = String(match.id);
        }
    }
    if (_userGroupsCache && _userGroupsCache.length) {
        fillRoleModalGroups(_userGroupsCache);
    } else {
        apiRequest(API_BASE + '/api/data/user-groups?status=active', { method: 'GET' })
            .then(function (data) {
                _userGroupsCache = (data && data.groups && Array.isArray(data.groups)) ? data.groups : [];
                fillRoleModalGroups(_userGroupsCache);
            })
            .catch(function () { fillRoleModalGroups([]); });
    }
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


function loadMembersAndRender() {
    apiRequest(API_BASE + '/api/data/members', {
        method: 'GET'
    }).then(function (data) {
        var members = (data && data.members && Array.isArray(data.members)) ? data.members : [];
        membersCache = members;
        renderMembersView();
    }).catch(function (err) {
        console.error('Failed to load members', err);
        renderMembersView();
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
        var u = window.currentUser;
        var canUnlock = typeof canPerformAction === 'function' ? canPerformAction(u, 'user-unlock', 'change') : true;
        var canEnable = typeof canPerformAction === 'function' ? canPerformAction(u, 'user-enable', 'change') : true;
        var canEdit = typeof canEditMembers === 'function' && canEditMembers();
        var canChangeRole = typeof canPerformAction === 'function' ? canPerformAction(u, 'user-change-role', 'change') : true;
        var canDisable = typeof canPerformAction === 'function' ? canPerformAction(u, 'user-delete', 'delete') : true;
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
                var editBtn = canEdit
                    ? '<button class="btn-member-action btn-edit" onclick="openEditMember(' + (m.id || 0) + ')">Edit Profile</button>'
                    : '';
                tr.innerHTML =
                    '<td>' + name + '</td>' +
                    '<td>' + (username || '-') + '</td>' +
                    '<td><span class="member-role-badge">' + (typeof displayRoleLabel === 'function' ? displayRoleLabel(role) : role) + '</span></td>' +
                    '<td class="member-actions-cell">' +
                    editBtn +
                    (canChangeRole ? '<button class="btn-member-action btn-role" onclick="openRoleModal(' + (m.id || 0) + ')">Change Role</button>' : '') +
                    (canDisable ? '<button class="btn-member-action btn-disable" onclick="disableMember(' + (m.id || 0) + ')">Disable</button>' : '') +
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
                    '<td>' + (typeof displayRoleLabel === 'function' ? displayRoleLabel(role) : role) + '</td>' +
                    '<td class="member-actions-cell">' + actionBtn + '</td>';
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
    var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : function () {});
    if (typeof canPerformAction === 'function') {
        var who = (typeof getCurrentRole === 'function' ? getCurrentRole() : null) || window.currentUser;
        if (!canPerformAction(who, 'user-unlock', 'change')) {
            show('You do not have permission to unlock accounts.', 'Permission');
            return;
        }
    }
    var confirmFn = (typeof showConfirmModal === 'function') ? showConfirmModal : (typeof showConfirmModalCompat === 'function' ? showConfirmModalCompat : null);
    function proceed(ok) {
        if (!ok) return;
        var member = null;
        var rows = Array.isArray(membersCache) ? membersCache : [];
        for (var ui = 0; ui < rows.length; ui++) {
            if (rows[ui] && Number(rows[ui].id) === Number(id)) { member = rows[ui]; break; }
        }
        var username = member ? String(member.username || member.name || '').trim() : '';
        apiRequest(API_BASE + '/api/data/members/' + id + '/unlock', { method: 'POST' })
            .then(function () {
                loadMembersAndRender();
                if (typeof showAdminUnlockPasswordResetScreen === 'function') {
                    showAdminUnlockPasswordResetScreen(id, username, { restoreStatus: 'locked', context: 'unlock' });
                } else {
                    show('Account unlocked. Set a temporary password for this user.', 'Unlock');
                }
            })
            .catch(function (err) {
                show('Failed to unlock: ' + (err && err.message ? err.message : 'Unknown error'), 'Unlock');
            });
    }
    if (confirmFn) confirmFn('Unlock this account?', 'Unlock Account').then(proceed);
    else proceed(true);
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
    var show = (typeof showAppModal === 'function') ? showAppModal : (typeof showModalCompat === 'function' ? showModalCompat : function () {});
    var confirmFn = (typeof showConfirmModal === 'function') ? showConfirmModal : (typeof showConfirmModalCompat === 'function' ? showConfirmModalCompat : null);
    if (typeof canPerformAction === 'function') {
        var who = (typeof getCurrentRole === 'function' ? getCurrentRole() : null) || window.currentUser;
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
            return apiRequest(API_BASE + '/api/data/members/' + id + '/enable', { method: 'POST' }).then(function () {
                if (typeof loadMembersAndRender === 'function') loadMembersAndRender();
                show('Account enabled.', 'Enable');
                if (typeof goToPage === 'function') goToPage('manage-members');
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




// ----- Add Member: form, permission overrides -----

function _isProtectedFeatureKey(key) {
    return key === 'dashboard' || key === 'factory-settings' || key === 'factory-reset';
}

function _addMemberPermissionsPanelShouldShow() {
    if (typeof editingMemberId !== 'undefined' && editingMemberId != null
        && typeof _isEditingOwnMemberProfile === 'function'
        && _isEditingOwnMemberProfile(editingMemberId)) {
        return true;
    }
    if (typeof _editingMemberPermissionsActive !== 'undefined' && _editingMemberPermissionsActive) {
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
    if (show) {
        var gsel = document.getElementById('add-member-user-group');
        var lock = !!(gsel && gsel.value);
        renderAddMemberPermissionCards({ locked: lock });
    }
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
    if (typeof selectRole === 'function') selectRole('User');
    _addMemberFeatureOverrides = { allow: [], deny: [] };
    _setAddMemberPageMode(false, false);
    var gsel = document.getElementById('add-member-user-group');
    if (gsel) gsel.value = '';
    if (typeof _syncUserGroupPowerButtonSelection === 'function') _syncUserGroupPowerButtonSelection();
    if (typeof applySelectedUserGroupToMemberForm === 'function') applySelectedUserGroupToMemberForm();
    _addMemberFeatureOverrides = { allow: [], deny: [] };
}

// --- restored audit / USB / password-reset handlers ---
// --- USB picker helpers ---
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
    var ensureTok = (typeof _ensureExportApprovalToken === 'function')
        ? _ensureExportApprovalToken()
        : Promise.reject(new Error('Export approval is not available on this build.'));
    ensureTok.then(function (token) {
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
                                var exportId = res.export_id || res.batchId || res.batch_id || '';
                                var allowAuditRetry = window._auditExportAutoRetryAllowed !== false;
                                var verifyFn = (typeof showAuditExportVerifyModal === 'function')
                                    ? showAuditExportVerifyModal
                                    : function () { return Promise.resolve(window.confirm('Was the audit trail export successful?')); };
                                verifyFn().then(function (verified) {
                                    if (!verified) {
                                        if (typeof showLoadingOverlay === 'function') {
                                            showLoadingOverlay(titleText, 'Recording failed export...', { cancellable: false });
                                        }
                                        apiRequest(API_BASE + '/api/audit/export/confirm', {
                                            method: 'POST',
                                            body: { export_id: exportId, verified: false }
                                        }).catch(function () { return null; }).then(function () {
                                            if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
                                            if (allowAuditRetry) {
                                                window._auditExportAutoRetryAllowed = false;
                                                showModalCompat('Export failed. Exporting audit trails again...', titleText);
                                                setTimeout(function () {
                                                    if (typeof exportAuditTrails === 'function') exportAuditTrails();
                                                }, 400);
                                            } else {
                                                window._auditExportAutoRetryAllowed = true;
                                                showModalCompat(
                                                    'Export failed. Check the USB pendrive and use Export Audit again when ready.\n\nNo data will be erased until you confirm a successful export.',
                                                    titleText
                                                );
                                            }
                                        });
                                        return;
                                    }
                                    window._auditExportAutoRetryAllowed = true;
                                    if (!exportId) {
                                        showModalCompat('Could not confirm export (missing session). Please export again.', titleText);
                                        return;
                                    }
                                    if (typeof showLoadingOverlay === 'function') {
                                        showLoadingOverlay(titleText, 'Confirming export...', { cancellable: false });
                                    }
                                    apiRequest(API_BASE + '/api/audit/export/confirm', {
                                        method: 'POST',
                                        body: { export_id: exportId, verified: true }
                                    }).then(function (confirmRes) {
                                        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
                                        if (confirmRes && confirmRes.success && confirmRes.scheduled) {
                                            showModalCompat('Audit trail export successful.', titleText);
                                            if (typeof showAuditExportRetentionModal === 'function') {
                                                showAuditExportRetentionModal(confirmRes.entries_scheduled);
                                            }
                                            if (typeof applyAuditFiltersAndRefresh === 'function') {
                                                applyAuditFiltersAndRefresh();
                                            }
                                        } else {
                                            showModalCompat(
                                                (confirmRes && confirmRes.error) || 'Could not confirm audit trail export. Please try again.',
                                                titleText
                                            );
                                        }
                                    }).catch(function (confirmErr) {
                                        if (typeof hideLoadingOverlay === 'function') hideLoadingOverlay();
                                        showModalCompat(_friendlyExportError(confirmErr), titleText);
                                    });
                                });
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
    }).catch(function (err) {
        if (typeof endKioskExportGuard === 'function') endKioskExportGuard();
        if (err) {
            var msg = (err && err.message) ? String(err.message) : 'Export approval failed.';
            showModalCompat(msg, titleText);
        }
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


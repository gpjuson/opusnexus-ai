import re

with open('/Users/gpjuson/opusnexus-ai/static/index.html', 'r', encoding='utf-8') as f:
    content = f.read()

# 1. Update the sidebar
sidebar_old = """                    <div style="width: 200px; display: flex; flex-direction: column; gap: 8px;">
                        <div class="nav-item admin-tab active" onclick="loadAdminTab('formats', this)"
                            style="align-items: flex-start; padding: 12px 16px; background: white; border-radius: 8px; border: 1px solid #e0e2ec; width: 100%; box-sizing: border-box;">
                            Input/Target Types</div>"""

sidebar_new = """                    <div style="width: 200px; display: flex; flex-direction: column; gap: 8px;">
                        <div class="nav-item admin-tab active" onclick="loadAdminTab('users', this)"
                            style="align-items: flex-start; padding: 12px 16px; background: white; border-radius: 8px; border: 1px solid #e0e2ec; width: 100%; box-sizing: border-box;">
                            User Management</div>
                        <div class="nav-item admin-tab" onclick="loadAdminTab('roles', this)"
                            style="align-items: flex-start; padding: 12px 16px; background: white; border-radius: 8px; border: 1px solid #e0e2ec; width: 100%; box-sizing: border-box;">
                            Role Management</div>
                        <div class="nav-item admin-tab" onclick="loadAdminTab('formats', this)"
                            style="align-items: flex-start; padding: 12px 16px; background: white; border-radius: 8px; border: 1px solid #e0e2ec; width: 100%; box-sizing: border-box;">
                            Input/Target Types</div>"""

content = content.replace(sidebar_old, sidebar_new)

# 2. Add modals (User and Role)
modals_html = """
    <div class="modal-overlay" id="userEditorModal">
        <div class="modal" style="width: 450px;">
            <h3 style="margin: 0; border-bottom: 1px solid #e0e2ec; padding-bottom: 10px;" id="userModalTitle">Add/Edit User</h3>
            <input type="hidden" id="editUserId">
            <div style="display: flex; flex-direction: column; gap: 12px; margin-top: 14px;">
                <div style="display: flex; flex-direction: column; gap: 4px;">
                    <label style="font-size: 12px; font-weight: bold;">Username</label>
                    <input type="text" id="userUsername" class="text-input" placeholder="Enter username...">
                </div>
                <div style="display: flex; flex-direction: column; gap: 4px;">
                    <label style="font-size: 12px; font-weight: bold;">Password</label>
                    <input type="password" id="userPassword" class="text-input" placeholder="Leave blank to keep current (min 8 chars, 1 upper, 1 lower, 1 symbol)">
                </div>
                <div style="display: flex; flex-direction: column; gap: 4px;">
                    <label style="font-size: 12px; font-weight: bold;">Roles</label>
                    <div id="userRolesContainer" style="display: flex; flex-direction: column; gap: 8px;"></div>
                </div>
            </div>
            <div style="display: flex; justify-content: flex-end; gap: 10px; margin-top: 20px;">
                <button class="btn-secondary" onclick="document.getElementById('userEditorModal').style.display='none'">Cancel</button>
                <button class="btn-primary" onclick="saveUser()">Save</button>
            </div>
        </div>
    </div>

    <div class="modal-overlay" id="roleEditorModal">
        <div class="modal" style="width: 450px;">
            <h3 style="margin: 0; border-bottom: 1px solid #e0e2ec; padding-bottom: 10px;" id="roleModalTitle">Add/Edit Role</h3>
            <input type="hidden" id="editRoleId">
            <div style="display: flex; flex-direction: column; gap: 12px; margin-top: 14px;">
                <div style="display: flex; flex-direction: column; gap: 4px;">
                    <label style="font-size: 12px; font-weight: bold;">Role Name</label>
                    <input type="text" id="roleName" class="text-input" placeholder="Enter role name...">
                </div>
                <div style="display: flex; flex-direction: column; gap: 4px;">
                    <label style="font-size: 12px; font-weight: bold;">Features</label>
                    <div id="roleFeaturesContainer" style="display: flex; flex-direction: column; gap: 8px;"></div>
                </div>
            </div>
            <div style="display: flex; justify-content: flex-end; gap: 10px; margin-top: 20px;">
                <button class="btn-secondary" onclick="document.getElementById('roleEditorModal').style.display='none'">Cancel</button>
                <button class="btn-primary" onclick="saveRole()">Save</button>
            </div>
        </div>
    </div>
"""

# Inject before the first modal
first_modal = '<div class="modal-overlay" id="aiNotesModal">'
content = content.replace(first_modal, modals_html + first_modal)


# 3. Add global vars
vars_old = """        let currentAdminContext = 'formats';
        let formatsList = [];
        let modelsList = [];
        let personasList = [];
        let dlpPatternsList = [];"""
        
vars_new = """        let currentAdminContext = 'formats';
        let formatsList = [];
        let modelsList = [];
        let personasList = [];
        let dlpPatternsList = [];
        let rolesList = [];
        let featuresList = [];"""
content = content.replace(vars_old, vars_new)


# 4. loadAdminTab routing
loadtab_old = """            if (context === 'audit') { return renderAuditLogs(container); }
            if (context === 'settings') { return renderSettings(container); }

            container.innerHTML = `<div style="color: #666; font-size: 13px; padding: 16px;">Loading data...</div>`;

            try {
                if (context === 'formats') {"""
                
loadtab_new = """            if (context === 'audit') { return renderAuditLogs(container); }
            if (context === 'settings') { return renderSettings(container); }
            if (context === 'users') { return loadAndRenderUsers(container); }
            if (context === 'roles') { return renderRoles(container); }

            container.innerHTML = `<div style="color: #666; font-size: 13px; padding: 16px;">Loading data...</div>`;

            try {
                if (context === 'formats') {"""
content = content.replace(loadtab_old, loadtab_new)


# 5. Admin initial fetch
init_app_old = """        // --- SINGLE EXECUTION FLOW ---
        window.onload = initApp;

        async function initApp() {
            await checkAuth();
            if (!currentUsername) return; // checkAuth redirects
            await loadConfig();
            loadRolesConfig();
            switchModule('dashboard');
        }"""
        
init_app_new = """        // --- SINGLE EXECUTION FLOW ---
        window.onload = initApp;

        async function initApp() {
            await checkAuth();
            if (!currentUsername) return; // checkAuth redirects
            await loadConfig();
            await loadRolesConfig();
            switchModule('dashboard');
        }"""
content = content.replace(init_app_old, init_app_new)


# 6. Add loadRolesConfig and Users/Roles functions
functions_to_add = """
        async function loadRolesConfig() {
            try {
                const [rolesRes, featuresRes] = await Promise.all([
                    fetch('/api/roles'), fetch('/api/features')
                ]);
                if(rolesRes.ok) rolesList = await rolesRes.json();
                if(featuresRes.ok) featuresList = await featuresRes.json();
            } catch(e) { console.error("Error loading roles/features", e); }
        }

        async function loadAndRenderUsers(container) {
            container.innerHTML = `<h3>User Management</h3><div style="color: #666; font-size: 13px; margin-top: 8px;">Loading users...</div>`;
            try {
                const res = await fetch('/api/users');
                const users = await res.json();
                
                let html = `
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                        <h3 style="margin: 0;">User Access & RBAC</h3>
                        <button class="btn-sm" style="background:var(--md-sys-color-primary); color:white;" onclick="openUserModal()">+ Add User</button>
                    </div>
                    <table style="width: 100%; text-align: left;">
                        <thead><tr><th>Username</th><th>Created</th><th>Last Login</th><th>Password Changed</th><th>Roles</th><th>Actions</th></tr></thead>
                        <tbody>
                `;
                
                users.forEach(u => {
                    const roleNames = u.roles.map(rid => {
                        const r = rolesList.find(x => x.id === rid);
                        return r ? `<span class="badge badge-queued">${r.name}</span>` : '';
                    }).join(' ');
                    
                    html += `
                        <tr>
                            <td><b>${escapeHtml(u.username)}</b></td>
                            <td>${new Date(u.created_at).toLocaleString()}</td>
                            <td>${u.last_login_at ? new Date(u.last_login_at).toLocaleString() : 'Never'}</td>
                            <td>${new Date(u.password_changed_at).toLocaleString()}</td>
                            <td>${roleNames}</td>
                            <td>
                                <button class="btn-sm" style="background:#eef1f6;" onclick='openUserModal(${JSON.stringify(u)})'>Edit</button>
                                ${u.username !== 'admin' ? `<button class="btn-sm" style="background:#fff0f0; color:#ba1a1a;" onclick="deleteUser(${u.id})">Delete</button>` : ''}
                            </td>
                        </tr>`;
                });
                container.innerHTML = html + `</tbody></table>`;
            } catch (e) {
                container.innerHTML = `<h3>User Management</h3><div class="badge badge-error">Failed to load users.</div>`;
            }
        }

        function renderRoles(container) {
            let html = `
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                    <h3 style="margin: 0;">Role Management</h3>
                    <button class="btn-sm" style="background:var(--md-sys-color-primary); color:white;" onclick="openRoleModal()">+ Add Role</button>
                </div>
                <table>
                    <thead><tr><th>Role Name</th><th>Features</th><th>Actions</th></tr></thead>
                    <tbody>
            `;
            
            rolesList.forEach(r => {
                const featNames = r.features.map(fid => {
                    const f = featuresList.find(x => x.id === fid);
                    return f ? `<span class="badge badge-queued">${f.name}</span>` : '';
                }).join(' ');
                
                html += `
                    <tr>
                        <td><b>${escapeHtml(r.name)}</b></td>
                        <td>${featNames}</td>
                        <td>
                            <button class="btn-sm" style="background:#eef1f6;" onclick='openRoleModal(${JSON.stringify(r)})'>Edit</button>
                            ${['Admin','Developer','Analyst'].includes(r.name) ? '' : `<button class="btn-sm" style="background:#fff0f0; color:#ba1a1a;" onclick="deleteRole(${r.id})">Delete</button>`}
                        </td>
                    </tr>`;
            });
            container.innerHTML = html + `</tbody></table>`;
        }

        function openUserModal(user = null) {
            document.getElementById('userModalTitle').innerText = user ? "Edit User" : "Add User";
            document.getElementById('editUserId').value = user ? user.id : "";
            document.getElementById('userUsername').value = user ? user.username : "";
            document.getElementById('userUsername').disabled = user ? true : false;
            document.getElementById('userPassword').value = "";
            
            let rolesHtml = "";
            rolesList.forEach(r => {
                const isChecked = user && user.roles.includes(r.id) ? "checked" : "";
                rolesHtml += `<label><input type="checkbox" class="user-role-cb" value="${r.id}" ${isChecked}> ${escapeHtml(r.name)}</label>`;
            });
            document.getElementById('userRolesContainer').innerHTML = rolesHtml;
            document.getElementById('userEditorModal').style.display = 'flex';
        }

        async function saveUser() {
            const id = document.getElementById('editUserId').value;
            const payload = {
                username: document.getElementById('userUsername').value.trim(),
                password: document.getElementById('userPassword').value,
                roles: Array.from(document.querySelectorAll('.user-role-cb:checked')).map(cb => parseInt(cb.value))
            };
            if(id) payload.id = parseInt(id);
            
            try {
                const res = await fetch('/api/users', {
                    method: id ? 'PUT' : 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(payload)
                });
                const data = await res.json();
                if(res.ok) {
                    document.getElementById('userEditorModal').style.display = 'none';
                    loadAndRenderUsers(document.getElementById('adminContentArea'));
                } else {
                    alert("Error: " + data.error);
                }
            } catch(e) { alert("Network error."); }
        }

        async function deleteUser(id) {
            if(confirm("Delete this user?")) {
                await fetch(`/api/users?id=${id}`, { method: 'DELETE' });
                loadAndRenderUsers(document.getElementById('adminContentArea'));
            }
        }

        function openRoleModal(role = null) {
            document.getElementById('roleModalTitle').innerText = role ? "Edit Role" : "Add Role";
            document.getElementById('editRoleId').value = role ? role.id : "";
            document.getElementById('roleName').value = role ? role.name : "";
            
            let featsHtml = "";
            featuresList.forEach(f => {
                const isChecked = role && role.features.includes(f.id) ? "checked" : "";
                featsHtml += `<label><input type="checkbox" class="role-feat-cb" value="${f.id}" ${isChecked}> ${escapeHtml(f.name)} - <small style="color:#666;">${escapeHtml(f.description)}</small></label>`;
            });
            document.getElementById('roleFeaturesContainer').innerHTML = featsHtml;
            document.getElementById('roleEditorModal').style.display = 'flex';
        }

        async function saveRole() {
            const id = document.getElementById('editRoleId').value;
            const payload = {
                name: document.getElementById('roleName').value.trim(),
                features: Array.from(document.querySelectorAll('.role-feat-cb:checked')).map(cb => parseInt(cb.value))
            };
            if(id) payload.id = parseInt(id);
            
            try {
                const res = await fetch('/api/roles', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(payload)
                });
                const data = await res.json();
                if(res.ok) {
                    document.getElementById('roleEditorModal').style.display = 'none';
                    await loadRolesConfig();
                    renderRoles(document.getElementById('adminContentArea'));
                } else {
                    alert("Error: " + data.error);
                }
            } catch(e) { alert("Network error."); }
        }

        async function deleteRole(id) {
            if(confirm("Delete this role?")) {
                await fetch(`/api/roles?id=${id}`, { method: 'DELETE' });
                await loadRolesConfig();
                renderRoles(document.getElementById('adminContentArea'));
            }
        }
"""

# Insert functions before loadAdminTab
content = content.replace("async function loadAdminTab", functions_to_add + "\n        async function loadAdminTab")


# 7. Update renderSettings and renderAuditLogs to use real APIs
settings_old = """        function renderSettings(container) {
            container.innerHTML = `
                <h3 style="margin: 0 0 16px 0;">App-Level Global Settings</h3>
                
                <div class="settings-card">
                    <h4 style="margin: 0 0 8px 0;">File System & Quotas</h4>
                    <label style="display: flex; align-items: center; gap: 8px; font-size: 13px; margin-bottom: 12px;">
                        <input type="checkbox" checked> Allow user access to Server Folders (Input/Output/Bulk)
                    </label>
                    <div style="display: flex; flex-direction: column; gap: 4px; max-width: 250px;">
                        <label style="font-size: 12px; font-weight: bold;">User Disk Storage Limit (GB)</label>
                        <input type="number" class="text-input" value="5">
                    </div>
                </div>

                <div class="settings-card">
                    <h4 style="margin: 0 0 8px 0;">Security Policies</h4>
                    <div style="display: flex; flex-direction: column; gap: 4px; max-width: 250px;">
                        <label style="font-size: 12px; font-weight: bold;">Max Failed Login Attempts</label>
                        <input type="number" class="text-input" value="3">
                    </div>
                </div>
                
                <button class="btn-primary" onclick="alert('Global Settings Applied.')">Save Settings</button>
            `;
        }"""
        
settings_new = """        async function renderSettings(container) {
            try {
                const res = await fetch('/api/settings');
                const data = await res.json();
                container.innerHTML = `
                    <h3 style="margin: 0 0 16px 0;">App-Level Global Settings</h3>
                    <div class="settings-card" style="border: 1px solid #e0e2ec; padding: 16px; border-radius: 8px; margin-bottom: 16px;">
                        <h4 style="margin: 0 0 8px 0;">Security Policies</h4>
                        <div style="display: flex; flex-direction: column; gap: 4px; max-width: 250px;">
                            <label style="font-size: 12px; font-weight: bold;">Password Expiration (Months)</label>
                            <input type="number" id="settingPwdExp" class="text-input" value="${data.password_expiration_months}">
                        </div>
                    </div>
                    <button class="btn-primary" style="width: auto;" onclick="saveSettings()">Save Settings</button>
                `;
            } catch(e) {
                container.innerHTML = "Failed to load settings.";
            }
        }
        
        async function saveSettings() {
            const months = document.getElementById('settingPwdExp').value;
            await fetch('/api/settings', {
                method: 'POST',
                headers: {'Content-Type':'application/json'},
                body: JSON.stringify({password_expiration_months: months})
            });
            alert("Global Settings Applied.");
        }"""
content = content.replace(settings_old, settings_new)


audit_old = """        function renderAuditLogs(container) {
            container.innerHTML = `
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                    <h3 style="margin: 0;">Audit Logs</h3>
                    <button class="btn-sm" style="background:#fff0f0; color:#ba1a1a;" onclick="clearAuditLogs()">Purge Logs</button>
                </div>
                <table>
                    <thead><tr><th>Timestamp</th><th>User</th><th>Action</th><th>Details</th></tr></thead>
                    <tbody>
                        <tr><td>2024-05-15 10:24</td><td>admin</td><td><span class="badge badge-queued">LOGIN</span></td><td>Successful login via local auth</td></tr>
                        <tr><td>2024-05-15 10:28</td><td>admin</td><td><span class="badge badge-issues">DLP_INTERCEPT</span></td><td>Detected 2 PII violations in code converter</td></tr>
                        <tr><td>2024-05-15 10:30</td><td>developer1</td><td><span class="badge badge-error">LOGIN_FAIL</span></td><td>Invalid password</td></tr>
                    </tbody>
                </table>
            `;
        }

        function clearAuditLogs() {
            if (confirm('Purge all audit logs? Cannot be undone.')) {
                renderAuditLogs(document.getElementById('adminContentArea'));
            }
        }"""
        
audit_new = """        async function renderAuditLogs(container) {
            container.innerHTML = `<h3>Audit Logs</h3><div style="color: #666; font-size: 13px; margin-top: 8px;">Loading logs...</div>`;
            try {
                const res = await fetch('/api/audit');
                const logs = await res.json();
                let html = `<h3>Audit Logs</h3><table><thead><tr><th>Timestamp</th><th>User</th><th>Action</th><th>Details</th></tr></thead><tbody>`;
                logs.forEach(l => {
                    html += `<tr><td>${new Date(l.timestamp).toLocaleString()}</td><td><b>${escapeHtml(l.username)}</b></td><td><span class="badge badge-queued">${escapeHtml(l.action)}</span></td><td><span style="font-size:12px;">${escapeHtml(l.details || '')}</span></td></tr>`;
                });
                container.innerHTML = html + `</tbody></table>`;
            } catch(e) {
                container.innerHTML = `<h3>Audit Logs</h3><div class="badge badge-error">Failed to load logs.</div>`;
            }
        }"""
content = content.replace(audit_old, audit_new)


# Change default loaded admin tab to users instead of formats
load_admin_default_old = """if (mod === 'admin') { title.innerText = "System Administration"; loadAdminTab('formats', document.querySelector('.admin-tab')); }"""
load_admin_default_new = """if (mod === 'admin') { title.innerText = "System Administration"; loadAdminTab('users', document.querySelector('.admin-tab')); }"""
content = content.replace(load_admin_default_old, load_admin_default_new)

with open('/Users/gpjuson/opusnexus-ai/static/index.html', 'w', encoding='utf-8') as f:
    f.write(content)

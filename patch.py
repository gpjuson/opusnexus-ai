import re

with open('/Users/gpjuson/opusnexus-ai/static/admin.html', 'r', encoding='utf-8') as f:
    content = f.read()

# Replace sidebar and old RBAC modal with new modals
sidebar_old = """                <div class="admin-sidebar">
                    <div class="admin-tab active" onclick="switchAdminView('users', this)">User Management</div>
                    <div class="admin-tab" onclick="switchAdminView('formats', this)">Input & Target Formats</div>
                    <div class="admin-tab" onclick="switchAdminView('models', this)">AI Models</div>
                    <div class="admin-tab" onclick="switchAdminView('personas', this)">Personas</div>
                    <div class="admin-tab" onclick="switchAdminView('settings', this)">Global Settings</div>
                    <div class="admin-tab" onclick="switchAdminView('audit', this)">Audit Logs</div>
                </div>

                <div class="pane" style="flex: 1; padding: 24px; overflow-y: auto;" id="adminContent">
                </div>
            </div>
        </div>
    </div>

    <div class="modal-overlay" id="rbacModal">
        <div class="modal">
            <h3 style="margin: 0; border-bottom: 1px solid #e0e2ec; padding-bottom: 10px;">Edit User Permissions</h3>
            <p style="font-size: 13px; font-weight: bold; margin: 0;" id="rbacUserName"></p>

            <div style="display: flex; flex-direction: column; gap: 10px; margin-top: 10px;">
                <label><input type="checkbox" id="permCode"> Access to Code Converter</label>
                <label><input type="checkbox" id="permDoc"> Access to Doc Drafter</label>
                <label><input type="checkbox" id="permBulk"> Access to Bulk Upload</label>
                <label><input type="checkbox" id="permExplorer"> Access to File Explorer</label>
                <label><input type="checkbox" id="permAdmin"> System Administrator (Admin Panel)</label>
            </div>

            <div style="display: flex; justify-content: flex-end; gap: 10px; margin-top: 16px;">
                <button class="btn-secondary"
                    onclick="document.getElementById('rbacModal').style.display='none'">Cancel</button>
                <button class="btn-primary" onclick="savePermissions()">Save Changes</button>
            </div>
        </div>
    </div>"""

sidebar_new = """                <div class="admin-sidebar">
                    <div class="admin-tab active" onclick="switchAdminView('users', this)">User Management</div>
                    <div class="admin-tab" onclick="switchAdminView('roles', this)">Role Management</div>
                    <div class="admin-tab" onclick="switchAdminView('formats', this)">Input & Target Formats</div>
                    <div class="admin-tab" onclick="switchAdminView('models', this)">AI Models</div>
                    <div class="admin-tab" onclick="switchAdminView('personas', this)">Personas</div>
                    <div class="admin-tab" onclick="switchAdminView('settings', this)">Global Settings</div>
                    <div class="admin-tab" onclick="switchAdminView('audit', this)">Audit Logs</div>
                </div>

                <div class="pane" style="flex: 1; padding: 24px; overflow-y: auto;" id="adminContent">
                </div>
            </div>
        </div>
    </div>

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
    </div>"""

content = content.replace(sidebar_old, sidebar_new)

# Now extract the <script> block
script_start = content.find('<script>')
script_end = content.find('</script>')
original_script = content[script_start:script_end+9]

new_script = """<script>
        let formatsList = [];
        let modelsList = [];
        let personasList = [];
        let rolesList = [];
        let featuresList = [];

        async function initAdmin() {
            try {
                const [rolesRes, featuresRes] = await Promise.all([
                    fetch('/api/roles'), fetch('/api/features')
                ]);
                if(rolesRes.ok) rolesList = await rolesRes.json();
                if(featuresRes.ok) featuresList = await featuresRes.json();
                
                switchAdminView('users', document.querySelector('.admin-tab.active'));
            } catch(e) {
                console.error("Failed to initialize admin data.");
            }
        }

        function switchAdminView(view, tabElement) {
            document.querySelectorAll('.admin-tab').forEach(e => e.classList.remove('active'));
            tabElement.classList.add('active');

            const content = document.getElementById('adminContent');
            if (view === 'users') loadAndRenderUsers(content);
            if (view === 'roles') renderRoles(content);
            if (view === 'formats') loadAndRenderFormats(content);
            if (view === 'models') loadAndRenderModels(content);
            if (view === 'personas') loadAndRenderPersonas(content);
            if (view === 'settings') loadAndRenderSettings(content);
            if (view === 'audit') loadAndRenderAudit(content);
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
                    loadAndRenderUsers(document.getElementById('adminContent'));
                } else {
                    alert("Error: " + data.error);
                }
            } catch(e) { alert("Network error."); }
        }

        async function deleteUser(id) {
            if(confirm("Delete this user?")) {
                await fetch(`/api/users?id=${id}`, { method: 'DELETE' });
                loadAndRenderUsers(document.getElementById('adminContent'));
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
                    // reload roles
                    const rRes = await fetch('/api/roles');
                    rolesList = await rRes.json();
                    renderRoles(document.getElementById('adminContent'));
                } else {
                    alert("Error: " + data.error);
                }
            } catch(e) { alert("Network error."); }
        }

        async function deleteRole(id) {
            if(confirm("Delete this role?")) {
                await fetch(`/api/roles?id=${id}`, { method: 'DELETE' });
                const rRes = await fetch('/api/roles');
                rolesList = await rRes.json();
                renderRoles(document.getElementById('adminContent'));
            }
        }

        async function loadAndRenderFormats(container) {
            container.innerHTML = `<h3>Formats</h3><div style="color: #666; font-size: 13px; margin-top: 8px;">Loading formats...</div>`;
            try {
                const res = await fetch('/api/formats');
                formatsList = await res.json();
                renderFormatsTable(container);
            } catch (e) {
                container.innerHTML = `<h3>Formats</h3><div class="badge badge-error">Failed to load formats.</div>`;
            }
        }

        function renderFormatsTable(container) {
            let html = `
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                    <h3 style="margin: 0;">Input & Target Formats</h3>
                    <button class="btn-sm" style="background:var(--md-sys-color-primary); color:white;" onclick="openFormatModal()">+ Add Format</button>
                </div>
                <div style="overflow-x: auto;">
                    <table>
                        <thead>
                            <tr>
                                <th>Name</th>
                                <th>Type</th>
                                <th>Usage</th>
                                <th>Enabled</th>
                                <th>Filename Regex</th>
                                <th>Content Regex</th>
                                <th>Description</th>
                                <th>Actions</th>
                            </tr>
                        </thead>
                        <tbody>
            `;
            if (formatsList.length === 0) {
                html += `<tr><td colspan="8" style="text-align:center; color:#74777f;">No formats found.</td></tr>`;
            } else {
                formatsList.forEach(f => {
                    const badgeType = f.enabled ? 'badge-done' : 'badge-paused';
                    const enabledText = f.enabled ? 'Yes' : 'No';
                    html += `
                        <tr>
                            <td><b>${escapeHtml(f.name)}</b></td>
                            <td><span class="badge badge-queued">${escapeHtml(f.type)}</span></td>
                            <td><span class="badge badge-queued">${escapeHtml(f.usage)}</span></td>
                            <td><span class="badge ${badgeType}">${enabledText}</span></td>
                            <td><code style="background:#eef1f6; padding:2px 6px; border-radius:4px; font-size:11px;">${escapeHtml(f.filename_regex || '-')}</code></td>
                            <td><code style="background:#eef1f6; padding:2px 6px; border-radius:4px; font-size:11px;">${escapeHtml(f.content_regex || '-')}</code></td>
                            <td><span style="font-size:12px; color:#555;">${escapeHtml(f.description || '-')}</span></td>
                            <td style="white-space: nowrap;">
                                <button class="btn-sm" style="background:#eef1f6;" onclick="openFormatModal(${f.id})">Edit</button>
                                <button class="btn-sm" style="background:#fff0f0; color:#ba1a1a;" onclick="deleteFormat(${f.id})">Delete</button>
                            </td>
                        </tr>`;
                });
            }
            container.innerHTML = html + `</tbody></table></div>`;
        }

        async function deleteFormat(id) {
            if (confirm("Are you sure you want to delete this format?")) {
                try {
                    const res = await fetch(`/api/formats?id=${id}`, { method: 'DELETE' });
                    if (res.status === 200) {
                        formatsList = formatsList.filter(f => f.id !== id);
                        renderFormatsTable(document.getElementById('adminContent'));
                    } else {
                        const data = await res.json();
                        alert("Error: " + data.error);
                    }
                } catch (e) { alert("Network error."); }
            }
        }

        function openFormatModal(id = null) {
            const modal = document.getElementById('formatEditorModal');
            document.getElementById('formatModalTitle').innerText = id ? "Edit Format" : "Add Format";
            document.getElementById('editFormatId').value = id || "";

            if (id) {
                const f = formatsList.find(x => x.id === id);
                document.getElementById('formatName').value = f.name;
                document.getElementById('formatUsage').value = f.usage;
                document.getElementById('formatType').value = f.type;
                document.getElementById('formatFilenameRegex').value = f.filename_regex;
                document.getElementById('formatContentRegex').value = f.content_regex;
                document.getElementById('formatDescription').value = f.description;
                document.getElementById('formatEnabled').checked = f.enabled;
            } else {
                document.getElementById('formatName').value = "";
                document.getElementById('formatUsage').value = "both";
                document.getElementById('formatType').value = "code";
                document.getElementById('formatFilenameRegex').value = "";
                document.getElementById('formatContentRegex').value = "";
                document.getElementById('formatDescription').value = "";
                document.getElementById('formatEnabled').checked = true;
            }
            modal.style.display = 'flex';
        }

        async function saveFormat() {
            const id = document.getElementById('editFormatId').value;
            const payload = {
                name: document.getElementById('formatName').value.trim(),
                usage: document.getElementById('formatUsage').value,
                type: document.getElementById('formatType').value,
                filename_regex: document.getElementById('formatFilenameRegex').value.trim(),
                content_regex: document.getElementById('formatContentRegex').value.trim(),
                description: document.getElementById('formatDescription').value.trim(),
                enabled: document.getElementById('formatEnabled').checked
            };
            if (id) payload.id = parseInt(id);

            if (!payload.name) return alert("Name is required.");

            try {
                const res = await fetch('/api/formats', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const result = await res.json();
                if (res.status === 200) {
                    document.getElementById('formatEditorModal').style.display = 'none';
                    loadAndRenderFormats(document.getElementById('adminContent'));
                } else {
                    alert("Error: " + result.error);
                }
            } catch (e) { alert("Network error."); }
        }

        async function loadAndRenderModels(container) {
            container.innerHTML = `<h3>AI Models</h3><div style="color: #666; font-size: 13px; margin-top: 8px;">Loading models...</div>`;
            try {
                const res = await fetch('/api/models');
                modelsList = await res.json();
                renderGenericTable(container, 'model', modelsList);
            } catch (e) {
                container.innerHTML = `<h3>AI Models</h3><div class="badge badge-error">Failed to load models.</div>`;
            }
        }

        async function loadAndRenderPersonas(container) {
            container.innerHTML = `<h3>Personas</h3><div style="color: #666; font-size: 13px; margin-top: 8px;">Loading personas...</div>`;
            try {
                const res = await fetch('/api/personas');
                personasList = await res.json();
                renderGenericTable(container, 'persona', personasList);
            } catch (e) {
                container.innerHTML = `<h3>Personas</h3><div class="badge badge-error">Failed to load personas.</div>`;
            }
        }

        function renderGenericTable(container, type, list) {
            const title = type === 'model' ? 'AI Models' : 'Personas';
            const btnText = type === 'model' ? '+ Add AI Model' : '+ Add Persona';

            let html = `
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                    <h3 style="margin: 0;">${title}</h3>
                    <button class="btn-sm" style="background:var(--md-sys-color-primary); color:white;" onclick="openGenericModal('${type}')">${btnText}</button>
                </div>
                <table>
                    <thead>
                        <tr>
                            <th>ID</th>
                            <th>Name</th>
                            <th>Enabled</th>
                            <th>Actions</th>
                        </tr>
                    </thead>
                    <tbody>
            `;
            if (list.length === 0) {
                html += `<tr><td colspan="4" style="text-align:center; color:#74777f;">No ${title.toLowerCase()} found.</td></tr>`;
            } else {
                list.forEach(item => {
                    const badgeType = item.enabled ? 'badge-done' : 'badge-paused';
                    const enabledText = item.enabled ? 'Yes' : 'No';
                    html += `
                        <tr>
                            <td>${item.id}</td>
                            <td><b>${escapeHtml(item.name)}</b></td>
                            <td><span class="badge ${badgeType}">${enabledText}</span></td>
                            <td>
                                <button class="btn-sm" style="background:#eef1f6;" onclick="openGenericModal('${type}', ${item.id})">Edit</button>
                                <button class="btn-sm" style="background:#fff0f0; color:#ba1a1a;" onclick="deleteGeneric('${type}', ${item.id})">Delete</button>
                            </td>
                        </tr>`;
                });
            }
            container.innerHTML = html + `</tbody></table>`;
        }

        function openGenericModal(type, id = null) {
            const modal = document.getElementById('genericEditorModal');
            const titleStr = type === 'model' ? 'AI Model' : 'Persona';
            document.getElementById('genericModalTitle').innerText = id ? `Edit ${titleStr}` : `Add ${titleStr}`;
            document.getElementById('editGenericId').value = id || "";
            document.getElementById('editGenericType').value = type;

            const list = type === 'model' ? modelsList : personasList;
            if (id) {
                const item = list.find(x => x.id === id);
                document.getElementById('genericName').value = item.name;
                document.getElementById('genericEnabled').checked = item.enabled;
            } else {
                document.getElementById('genericName').value = "";
                document.getElementById('genericEnabled').checked = true;
            }
            modal.style.display = 'flex';
        }

        async function saveGeneric() {
            const id = document.getElementById('editGenericId').value;
            const type = document.getElementById('editGenericType').value;
            const payload = {
                name: document.getElementById('genericName').value.trim(),
                enabled: document.getElementById('genericEnabled').checked
            };
            if (id) payload.id = parseInt(id);

            if (!payload.name) return alert("Name is required.");

            const endpoint = type === 'model' ? '/api/models' : '/api/personas';
            try {
                const res = await fetch(endpoint, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const result = await res.json();
                if (res.status === 200) {
                    document.getElementById('genericEditorModal').style.display = 'none';
                    const container = document.getElementById('adminContent');
                    if (type === 'model') loadAndRenderModels(container);
                    else loadAndRenderPersonas(container);
                } else {
                    alert("Error: " + result.error);
                }
            } catch (e) { alert("Network error."); }
        }

        async function deleteGeneric(type, id) {
            const titleStr = type === 'model' ? 'AI model' : 'persona';
            if (confirm(`Are you sure you want to delete this ${titleStr}?`)) {
                const endpoint = type === 'model' ? `/api/models?id=${id}` : `/api/personas?id=${id}`;
                try {
                    const res = await fetch(endpoint, { method: 'DELETE' });
                    if (res.status === 200) {
                        const container = document.getElementById('adminContent');
                        if (type === 'model') {
                            modelsList = modelsList.filter(x => x.id !== id);
                            renderGenericTable(container, 'model', modelsList);
                        } else {
                            personasList = personasList.filter(x => x.id !== id);
                            renderGenericTable(container, 'persona', personasList);
                        }
                    } else {
                        const data = await res.json();
                        alert("Error: " + data.error);
                    }
                } catch (e) { alert("Network error."); }
            }
        }

        function escapeHtml(text) {
            if (!text) return '';
            const map = {
                '&': '&amp;',
                '<': '&lt;',
                '>': '&gt;',
                '"': '&quot;',
                "'": '&#039;'
            };
            return text.replace(/[&<>"']/g, function (m) { return map[m]; });
        }

        async function loadAndRenderSettings(container) {
            try {
                const res = await fetch('/api/settings');
                const data = await res.json();
                container.innerHTML = `
                    <h3 style="margin: 0 0 16px 0;">App-Level Global Settings</h3>
                    <div class="settings-card">
                        <h4 style="margin: 0 0 8px 0;">Security Policies</h4>
                        <div style="display: flex; flex-direction: column; gap: 4px; max-width: 250px;">
                            <label style="font-size: 12px; font-weight: bold;">Password Expiration (Months)</label>
                            <input type="number" id="settingPwdExp" class="text-input" value="${data.password_expiration_months}">
                        </div>
                    </div>
                    <button class="btn-primary" onclick="saveSettings()">Save Settings</button>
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
        }

        async function loadAndRenderAudit(container) {
            container.innerHTML = `<h3>Audit Logs</h3><div style="color: #666; font-size: 13px; margin-top: 8px;">Loading logs...</div>`;
            try {
                const res = await fetch('/api/audit');
                const logs = await res.json();
                let html = `<h3>Audit Logs</h3><table><thead><tr><th>Timestamp</th><th>User</th><th>Action</th><th>Details</th></tr></thead><tbody>`;
                logs.forEach(l => {
                    html += `<tr><td>${new Date(l.timestamp).toLocaleString()}</td><td><b>${escapeHtml(l.username)}</b></td><td><span class="badge badge-queued">${escapeHtml(l.action)}</span></td><td><span style="font-size:12px;">${escapeHtml(l.details)}</span></td></tr>`;
                });
                container.innerHTML = html + `</tbody></table>`;
            } catch(e) {
                container.innerHTML = `<h3>Audit Logs</h3><div class="badge badge-error">Failed to load logs.</div>`;
            }
        }

        // Initialize default view
        initAdmin();
    </script>"""

content = content.replace(original_script, new_script)

with open('/Users/gpjuson/opusnexus-ai/static/admin.html', 'w', encoding='utf-8') as f:
    f.write(content)

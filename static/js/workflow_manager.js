/**
 * OpusNexus AI - Native Workflow Manager & Interactive Flowchart UI
 * Supports Chat-to-Workflow meta-prompt generation, visual IF/Loop flowchart rendering,
 * node property editing, live workflow execution, human document review links,
 * and CLI / REST API command generation.
 */

const WorkflowManager = (() => {
    let workflows = [];
    let currentWorkflow = null;
    let selectedNodeId = null;
    let workflowRuns = [];
    let activeRun = null;
    let zoomLevel = 1.0;
    let runPollTimer = null;
    let inspectedLogNodeId = null;
    let fullLogFilter = 'all';
    let runsScope = 'all';
    let saveBannerTimer = null;
    let isDraggingNode = false;
    let lastLayoutCache = null;
    let workflowSearchQuery = '';
    let tagEditWorkflowId = null;
    let tagEditColor = '#006494';
    let tagEditIcon = 'account_tree';

    const TAG_COLORS = ['#006494', '#1b7e3c', '#7c3aed', '#c62828', '#ef6c00', '#ad1457', '#00695c', '#283593', '#0284c7', '#455a64'];
    const TAG_ICONS = ['account_tree', 'code', 'description', 'rocket_launch', 'bug_report', 'mail', 'rate_review', 'cloud_upload', 'bolt', 'folder_open', 'security', 'auto_awesome'];

    const NODE_TYPE_META = {
        start:         { icon: 'play_circle',      color: '#006494', bg: '#e8f4fa', label: 'Start' },
        upload:        { icon: 'cloud_upload',     color: '#0277bd', bg: '#e1f5fe', label: 'Upload to Server' },
        convert:       { icon: 'auto_awesome',     color: '#6a1b9a', bg: '#f3e5f5', label: 'Nexus Studio / Bulk' },
        download:      { icon: 'download',         color: '#00695c', bg: '#e0f2f1', label: 'Download / Export' },
        condition:     { icon: 'call_split',       color: '#b26a00', bg: '#fff8e1', label: 'IF Condition' },
        compile:       { icon: 'terminal',         color: '#283593', bg: '#e8eaf6', label: 'Compile Script' },
        ai_fix:        { icon: 'Sync_Problem',     color: '#c62828', bg: '#ffebee', label: 'AI Fix Loop' },
        move_file:     { icon: 'drive_file_move',  color: '#2e7d32', bg: '#e8f5e9', label: 'Move / Store File' },
        git_push:      { icon: 'commit',           color: '#37474f', bg: '#eceff1', label: 'GitHub / Repo Script' },
        email:         { icon: 'mail',             color: '#ad1457', bg: '#fce4ec', label: 'Send Email' },
        human_review:  { icon: 'rate_review',      color: '#ef6c00', bg: '#fff3e0', label: 'Human Review' },
        ai_revise_doc: { icon: 'autorenew',        color: '#4527a0', bg: '#ede7f6', label: 'AI Doc Revision Loop' },
        end:           { icon: 'check_circle',     color: '#1b7e3c', bg: '#e6f4ea', label: 'End' }
    };

    function esc(s) {
        return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function canWriteWorkflow() {
        return typeof canEditFeature === 'function' ? canEditFeature('Workflow Manager') : true;
    }

    async function init() {
        setupLeftPanelResizer();
        initMetaDockResizer();
        await loadWorkflows();
        await loadRuns();
        setupDialogCloseHandlers();
    }

    function initMetaDockResizer() {
        const resizer = document.getElementById('wfMetaDockResizer');
        const dock = document.getElementById('wfMetaPromptDock');
        const ta = document.getElementById('wfMetaPromptInput');
        if (!resizer || !dock || resizer.dataset.bound) return;
        resizer.dataset.bound = '1';
        let startY = 0;
        let startH = 0;
        const onMove = (e) => {
            const dy = startY - e.clientY;
            const newH = Math.max(110, Math.min(window.innerHeight * 0.6, startH + dy));
            dock.style.height = newH + 'px';
            if (ta) ta.style.height = Math.max(68, newH - 58) + 'px';
        };
        const onUp = () => {
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
            document.body.style.userSelect = '';
        };
        resizer.addEventListener('mousedown', (e) => {
            e.preventDefault();
            startY = e.clientY;
            startH = dock.getBoundingClientRect().height;
            document.body.style.userSelect = 'none';
            document.addEventListener('mousemove', onMove);
            document.addEventListener('mouseup', onUp);
        });
    }

    function setupLeftPanelResizer() {
        const leftCol = document.getElementById('wfLeftCol');
        const resizer = document.getElementById('wfLeftColResizer');
        if (!leftCol || !resizer) return;

        const savedW = parseInt(localStorage.getItem('wf_left_col_width') || '', 10);
        if (!isNaN(savedW) && savedW >= 230 && savedW <= 680) {
            leftCol.style.width = `${savedW}px`;
        }

        if (resizer._boundResize) return;
        resizer._boundResize = true;

        resizer.addEventListener('mousedown', (e) => {
            e.preventDefault();
            const startX = e.clientX;
            const startW = leftCol.getBoundingClientRect().width;
            resizer.classList.add('active');
            document.body.style.cursor = 'col-resize';
            document.body.style.userSelect = 'none';

            function onMouseMove(ev) {
                const newW = Math.min(680, Math.max(230, Math.round(startW + (ev.clientX - startX))));
                leftCol.style.width = `${newW}px`;
            }

            function onMouseUp() {
                resizer.classList.remove('active');
                document.body.style.cursor = '';
                document.body.style.userSelect = '';
                const finalW = Math.round(leftCol.getBoundingClientRect().width);
                localStorage.setItem('wf_left_col_width', String(finalW));
                window.removeEventListener('mousemove', onMouseMove);
                window.removeEventListener('mouseup', onMouseUp);
            }

            window.addEventListener('mousemove', onMouseMove);
            window.addEventListener('mouseup', onMouseUp);
        });
    }

    function setupDialogCloseHandlers() {
        ['wfNodeDialog', 'wfRunDialog', 'wfRunsModal', 'wfTagDialog', 'wfOutboxDialog', 'wfNodeLogDialog'].forEach(id => {
            const dlg = document.getElementById(id);
            if (dlg && !dlg._boundCloseReset) {
                dlg.addEventListener('close', () => {
                    const action = dlg.returnValue;
                    dlg.returnValue = '';
                    if (id === 'wfNodeDialog' && action === 'save') {
                        saveNodeInspectorChanges();
                    }
                    if (id === 'wfNodeLogDialog') {
                        inspectedLogNodeId = null;
                    }
                });
                // Fallback for browsers without native <dialog closedby="any"> support
                if (!('closedBy' in HTMLDialogElement.prototype) && dlg.getAttribute('closedby') === 'any') {
                    dlg.addEventListener('click', (event) => {
                        if (event.target !== dlg) return;
                        const rect = dlg.getBoundingClientRect();
                        const inside = (
                            rect.top <= event.clientY &&
                            event.clientY <= rect.top + rect.height &&
                            rect.left <= event.clientX &&
                            event.clientX <= rect.left + rect.width
                        );
                        if (!inside) dlg.close();
                    });
                }
                dlg._boundCloseReset = true;
            }
        });
    }

    async function loadWorkflows(selectId = null) {
        try {
            const res = await fetch('/api/workflows');
            if (!res.ok) return;
            workflows = await res.json();
            renderWorkflowList();
            if (selectId) {
                const found = workflows.find(w => w.id === selectId);
                if (found) selectWorkflow(found.id);
            } else if (!currentWorkflow && workflows.length > 0) {
                selectWorkflow(workflows[0].id);
            } else if (currentWorkflow) {
                const updated = workflows.find(w => w.id === currentWorkflow.id);
                if (updated) {
                    currentWorkflow = JSON.parse(JSON.stringify(updated));
                    syncWorkflowEditorFields();
                    renderFlowchart();
                }
            }
        } catch (e) {
            console.error('Failed to load workflows:', e);
        }
    }

    function filterWorkflows(query) {
        workflowSearchQuery = String(query || '').trim().toLowerCase();
        renderWorkflowList();
    }

    function renderWorkflowList() {
        const listEl = document.getElementById('wfSavedList');
        if (!listEl) return;
        const filtered = workflowSearchQuery
            ? workflows.filter(wf =>
                (wf.name || '').toLowerCase().includes(workflowSearchQuery) ||
                (wf.description || '').toLowerCase().includes(workflowSearchQuery) ||
                (wf.meta_prompt || '').toLowerCase().includes(workflowSearchQuery)
              )
            : workflows;

        if (!workflows.length) {
            listEl.innerHTML = `<div style="font-size:12px; color:#74777f; padding:12px; text-align:center;">No workflows yet. Create one using the Meta-Prompt builder below.</div>`;
            return;
        }
        if (!filtered.length) {
            listEl.innerHTML = `<div style="font-size:12px; color:#74777f; padding:12px; text-align:center;">No workflows match "${esc(workflowSearchQuery)}".</div>`;
            return;
        }
        const canWrite = canWriteWorkflow();
        const sorted = [...filtered].sort((a, b) => (b.is_pinned ? 1 : 0) - (a.is_pinned ? 1 : 0));
        listEl.innerHTML = sorted.map(wf => {
            const active = currentWorkflow && currentWorkflow.id === wf.id;
            const nodeCount = (wf.config && wf.config.nodes) ? wf.config.nodes.length : 0;
            const tagColor = wf.tag_color || '#006494';
            const tagIcon = wf.tag_icon || 'account_tree';
            const isPinned = !!wf.is_pinned;
            return `
                <div class="wf-list-item ${active ? 'active' : ''}" onclick="WorkflowManager.selectWorkflow(${wf.id})" style="${isPinned ? 'border-color:#93c5fd; background:#f8fbff;' : ''}">
                    <div style="display:flex; align-items:flex-start; gap:8px;">
                        <span title="Customize tag &amp; icon" onclick="event.stopPropagation(); WorkflowManager.openTagDialog(${wf.id})" style="width:28px; height:28px; border-radius:7px; background:${esc(tagColor)}; color:#ffffff; display:inline-flex; align-items:center; justify-content:center; flex-shrink:0; cursor:pointer; box-shadow:0 1px 3px rgba(0,0,0,0.16);">
                            <span class="material-symbols-outlined" style="font-size:16px;">${esc(tagIcon)}</span>
                        </span>
                        <div style="flex:1; min-width:0;">
                            <div style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
                                <div style="display:flex; align-items:center; gap:4px; min-width:0; flex:1;">
                                    ${isPinned ? '<span class="material-symbols-outlined" title="Pinned on top" style="font-size:14px; color:#006494; flex-shrink:0;">push_pin</span>' : ''}
                                    <div style="font-weight:600; font-size:13px; color:#1a1c1e; line-height:1.3; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${esc(wf.name)}">${esc(wf.name)}</div>
                                </div>
                                <span class="badge" style="background:#e8f0fe; color:#006494; font-size:10px; flex-shrink:0;">${nodeCount} steps</span>
                            </div>
                            <div style="font-size:11px; color:#5f6368; margin-top:3px; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden;">
                                ${esc(wf.description || wf.meta_prompt || 'No description')}
                            </div>
                            ${canWrite ? `
                            <div style="display:flex; align-items:center; justify-content:flex-end; gap:4px; margin-top:6px; padding-top:5px; border-top:1px solid #eef1f6;">
                                <button type="button" class="btn-secondary btn-sm" onclick="event.stopPropagation(); WorkflowManager.togglePinWorkflow(${wf.id})" title="${isPinned ? 'Unpin from top' : 'Pin to top'}" style="padding:2px 6px; font-size:10.5px; display:inline-flex; align-items:center; gap:3px; ${isPinned ? 'background:#e8f0fe; color:#006494; border-color:#93c5fd;' : ''}">
                                    <span class="material-symbols-outlined" style="font-size:13px;">push_pin</span> ${isPinned ? 'Pinned' : 'Pin'}
                                </button>
                                <button type="button" class="btn-secondary btn-sm" onclick="event.stopPropagation(); WorkflowManager.openTagDialog(${wf.id})" title="Change Colourful Tag / Icon" style="padding:2px 6px; font-size:10.5px; display:inline-flex; align-items:center; gap:3px;">
                                    <span class="material-symbols-outlined" style="font-size:13px;">palette</span> Tag
                                </button>
                                <button type="button" class="btn-secondary btn-sm" onclick="event.stopPropagation(); WorkflowManager.renameWorkflowById(${wf.id})" title="Edit Workflow Title" style="padding:2px 6px; font-size:10.5px; display:inline-flex; align-items:center; gap:3px;">
                                    <span class="material-symbols-outlined" style="font-size:13px;">edit</span> Rename
                                </button>
                                <button type="button" class="btn-secondary btn-sm" onclick="event.stopPropagation(); WorkflowManager.deleteWorkflowById(${wf.id})" title="Delete Workflow" style="padding:2px 6px; font-size:10.5px; color:#ba1a1a; display:inline-flex; align-items:center; gap:3px;">
                                    <span class="material-symbols-outlined" style="font-size:13px;">delete</span>
                                </button>
                            </div>
                            ` : ''}
                        </div>
                    </div>
                </div>
            `;
        }).join('');
    }

    async function togglePinWorkflow(wfId) {
        if (!canWriteWorkflow()) return;
        const wf = workflows.find(w => w.id === wfId);
        if (!wf) return;
        try {
            const res = await fetch(`/api/workflows/${wf.id}/pin`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ is_pinned: !wf.is_pinned })
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                alert(data.error || 'Failed to update pin state.');
                return;
            }
            await loadWorkflows(currentWorkflow ? currentWorkflow.id : null);
        } catch (e) {
            alert('Network error: ' + e.message);
        }
    }

    function openTagDialog(wfId) {
        if (!canWriteWorkflow()) return;
        const wf = workflows.find(w => w.id === wfId);
        if (!wf) return;
        tagEditWorkflowId = wf.id;
        tagEditColor = wf.tag_color || '#006494';
        tagEditIcon = wf.tag_icon || 'account_tree';
        const nameEl = document.getElementById('wfTagTargetName');
        if (nameEl) nameEl.textContent = wf.name;
        renderTagPickers();
        const dlg = document.getElementById('wfTagDialog');
        if (dlg) dlg.showModal();
    }

    function renderTagPickers() {
        const colorEl = document.getElementById('wfTagColorPicker');
        const iconEl = document.getElementById('wfTagIconPicker');
        if (colorEl) {
            colorEl.innerHTML = TAG_COLORS.map(c => `
                <button type="button" onclick="WorkflowManager.selectTagColor('${c}')" style="width:28px; height:28px; border-radius:50%; background:${c}; border:${tagEditColor === c ? '3px solid #1a1c1e' : '2px solid #ffffff'}; box-shadow:0 0 0 1px #cbd5e1; cursor:pointer;" title="${c}"></button>
            `).join('');
        }
        if (iconEl) {
            iconEl.innerHTML = TAG_ICONS.map(ic => {
                const selected = tagEditIcon === ic;
                return `
                    <button type="button" onclick="WorkflowManager.selectTagIcon('${ic}')" style="height:38px; border-radius:8px; border:1.5px solid ${selected ? tagEditColor : '#d8e2ef'}; background:${selected ? tagEditColor : '#f8fafd'}; color:${selected ? '#ffffff' : '#334155'}; display:inline-flex; align-items:center; justify-content:center; cursor:pointer;" title="${ic}">
                        <span class="material-symbols-outlined" style="font-size:19px;">${ic}</span>
                    </button>
                `;
            }).join('');
        }
    }

    function selectTagColor(color) {
        tagEditColor = color;
        renderTagPickers();
    }

    function selectTagIcon(icon) {
        tagEditIcon = icon;
        renderTagPickers();
    }

    async function saveWorkflowTag() {
        if (!canWriteWorkflow() || !tagEditWorkflowId) return;
        const wf = workflows.find(w => w.id === tagEditWorkflowId);
        if (!wf) return;
        try {
            const res = await fetch('/api/workflows', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    id: wf.id,
                    name: wf.name,
                    tag_color: tagEditColor,
                    tag_icon: tagEditIcon
                })
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                alert(data.error || 'Failed to update workflow tag.');
                return;
            }
            const dlg = document.getElementById('wfTagDialog');
            if (dlg && dlg.open) dlg.close();
            await loadWorkflows(currentWorkflow ? currentWorkflow.id : wf.id);
        } catch (e) {
            alert('Error updating workflow tag: ' + e.message);
        }
    }

    async function renameWorkflowById(wfId) {
        if (!canWriteWorkflow()) return;
        const wf = workflows.find(w => w.id === wfId);
        if (!wf) return;
        const newName = prompt('Enter new workflow title:', wf.name);
        if (newName === null) return;
        const trimmed = newName.trim();
        if (!trimmed) { alert('Workflow title cannot be empty.'); return; }
        if (trimmed === wf.name) return;
        try {
            const res = await fetch('/api/workflows', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ id: wf.id, name: trimmed })
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                alert(data.error || 'Failed to rename workflow.');
                return;
            }
            if (currentWorkflow && currentWorkflow.id === wf.id) {
                currentWorkflow.name = trimmed;
                const nameEl = document.getElementById('wfNameInput');
                if (nameEl) nameEl.value = trimmed;
            }
            await loadWorkflows(currentWorkflow ? currentWorkflow.id : wf.id);
        } catch (e) {
            alert('Error renaming workflow: ' + e.message);
        }
    }

    async function deleteWorkflowById(wfId) {
        if (!canWriteWorkflow() || !wfId) return;
        const wf = workflows.find(w => w.id === wfId);
        const label = wf ? wf.name : `ID ${wfId}`;
        if (!confirm(`Delete workflow "${label}"?`)) return;
        try {
            const res = await fetch(`/api/workflows/${wfId}`, { method: 'DELETE' });
            if (res.ok) {
                if (currentWorkflow && currentWorkflow.id === wfId) {
                    currentWorkflow = null;
                }
                await loadWorkflows();
            } else {
                const d = await res.json();
                alert(d.error || 'Failed to delete workflow.');
            }
        } catch (e) {
            alert('Error deleting workflow: ' + e.message);
        }
    }

    function toggleMetaPromptDock() {
        const dock = document.getElementById('wfMetaPromptDock');
        const resizer = document.getElementById('wfMetaDockResizer');
        const body = document.getElementById('wfMetaPromptBody');
        const btn = document.getElementById('wfMetaPromptToggleBtn');
        if (!body || !btn) return;
        const isHidden = body.style.display === 'none';
        if (isHidden) {
            body.style.display = 'flex';
            if (dock) {
                dock.style.minHeight = '110px';
                dock.style.height = dock.dataset.prevHeight || '';
                dock.style.padding = '10px 16px';
            }
            if (resizer) resizer.style.display = 'flex';
            btn.innerHTML = '<span class="material-symbols-outlined" style="font-size: 15px;">expand_more</span> Hide';
        } else {
            if (dock) {
                dock.dataset.prevHeight = dock.style.height || '';
                dock.style.minHeight = '0';
                dock.style.height = 'auto';
                dock.style.padding = '6px 16px';
            }
            if (resizer) resizer.style.display = 'none';
            body.style.display = 'none';
            btn.innerHTML = '<span class="material-symbols-outlined" style="font-size: 15px;">expand_less</span> Show';
        }
    }

    function selectWorkflow(wfId) {
        const found = workflows.find(w => w.id === wfId);
        if (!found) return;
        currentWorkflow = JSON.parse(JSON.stringify(found));
        selectedNodeId = null;
        activeRun = null;
        renderWorkflowList();
        syncWorkflowEditorFields();
        renderFlowchart();
        loadRuns(wfId);
    }

    function createNewWorkflow() {
        if (!canWriteWorkflow()) {
            alert('Read-Only access: cannot create workflows.');
            return;
        }
        currentWorkflow = {
            id: null,
            name: 'New Custom Workflow',
            description: 'Generated via Chat-to-Workflow Meta-Prompt',
            meta_prompt: (
                "Upload source code or document to 'workflow_inputs'. "
                + "Trigger Nexus Studio conversion to produce the desired artefact. "
                + "Download the artefact. "
                + "IF source code: execute compile script 'javac \"{file}\"'. "
                + "If compile succeeds, move to 'compiled_builds', push to GitHub via script, and email developer@opusnexus.ai. "
                + "If compile fails, trigger an AI loop (up to 3 retries) to analyze and fix the error and re-compile. "
                + "IF document: email reviewer@opusnexus.ai with the document review URL. "
                + "If reviewer approves, store in 'approved_documents' and download. "
                + "If reviewer is unhappy, use their comments and attached documents for AI to improve the document and loop back."
            ),
            config: {
                version: '1.0',
                nodes: [
                    { id: 'node_start', type: 'start', label: 'Start', description: 'Entry point', config: {} },
                    { id: 'node_upload', type: 'upload', label: 'Upload Input', description: 'Upload to workflow_inputs/', config: { server_folder: 'workflow_inputs' } },
                    { id: 'node_convert', type: 'convert', label: 'Nexus Studio Convert', description: 'Convert source or generate document', config: { engine: 'studio', artefact: 'L3 Java', model: 'Auto', output_type: 'auto', instructions: '' } },
                    { id: 'node_download', type: 'download', label: 'Download Artefact', description: 'Export output file', config: { export_folder: 'exports', auto_download: true } },
                    { id: 'node_end', type: 'end', label: 'Complete', description: 'Done', config: {} }
                ],
                edges: [
                    { from: 'node_start', to: 'node_upload', label: '' },
                    { from: 'node_upload', to: 'node_convert', label: '' },
                    { from: 'node_convert', to: 'node_download', label: '' },
                    { from: 'node_download', to: 'node_end', label: '' }
                ]
            }
        };
        selectedNodeId = null;
        activeRun = null;
        renderWorkflowList();
        syncWorkflowEditorFields();
        renderFlowchart();
    }

    function syncWorkflowEditorFields() {
        if (!currentWorkflow) return;
        const nameEl = document.getElementById('wfNameInput');
        const descEl = document.getElementById('wfDescInput');
        const promptEl = document.getElementById('wfMetaPromptInput');
        if (nameEl) nameEl.value = currentWorkflow.name || '';
        if (descEl) descEl.value = currentWorkflow.description || '';
        if (promptEl) promptEl.value = currentWorkflow.meta_prompt || '';

        const canW = canWriteWorkflow();
        ['wfSaveBtn', 'wfGenerateBtn', 'wfDeleteBtn', 'wfAddNodeBtn'].forEach(btnId => {
            const b = document.getElementById(btnId);
            if (b) b.style.display = canW ? 'inline-flex' : 'none';
        });
    }

    function applyPresetPrompt(presetKey) {
        const promptEl = document.getElementById('wfMetaPromptInput');
        if (!promptEl) return;
        if (presetKey === 'master') {
            promptEl.value = (
                "Upload document(s) or source code(s) to a server folder 'workflow_inputs'. "
                + "Trigger Nexus Studio or Bulk Processor conversion to produce the desired artefact. "
                + "Download the document(s) or source code(s). "
                + "IF source code: execute a script to compile the program. "
                + "If compile is successful (no error), move the file to 'compiled_builds', move/push to GitHub repository via script, and send email to developer@opusnexus.ai. "
                + "If compile is unsuccessful, trigger a loop (max 3 retries) for AI to analyze and fix the issue and repeat compilation. "
                + "IF document: email reviewer@opusnexus.ai with the URL of the document. "
                + "User reviews the document: if happy, approves the document and stores it in 'approved_documents' or downloads it. "
                + "If unhappy, user adds comments and attaches additional documents for AI to review and improve the document."
            );
        } else if (presetKey === 'code_compile') {
            promptEl.value = (
                "Upload source code to 'source_uploads'. Convert program to L3 Python using Nexus Studio. "
                + "Download the source code. Execute compile script 'python3 -m py_compile \"{file}\"'. "
                + "If compile is successful, move the file to 'verified_code', push to GitHub via script, and email developer@opusnexus.ai. "
                + "If compile fails, trigger an AI loop (max 3 retries) to analyze and fix the compiler error and re-compile."
            );
        } else if (presetKey === 'doc_review') {
            promptEl.value = (
                "Upload source files to 'doc_inputs'. Trigger Nexus Studio conversion to produce a BRD document. "
                + "Email the document URL to analyst@opusnexus.ai for review. "
                + "If reviewer approves, store the document in 'approved_documents' and download it. "
                + "If reviewer is unhappy, use their comments and attached reference documents for AI to improve the document and repeat review."
            );
        }
        if (currentWorkflow) {
            currentWorkflow.meta_prompt = promptEl.value;
        }
    }

    async function generateFromMetaPrompt() {
        if (!canWriteWorkflow()) return;
        const promptEl = document.getElementById('wfMetaPromptInput');
        const nameEl = document.getElementById('wfNameInput');
        const btn = document.getElementById('wfGenerateBtn');
        const metaPrompt = promptEl ? promptEl.value.trim() : '';
        if (!metaPrompt) {
            alert('Please enter a Meta-Prompt describing the workflow steps, IF conditions, and loops.');
            return;
        }

        if (btn) {
            btn.disabled = true;
            btn.innerHTML = `<span class="material-symbols-outlined" style="font-size:16px;">hourglass_top</span> Parsing Intent &amp; Building Flowchart...`;
        }
        try {
            const res = await fetch('/api/workflows/generate_from_prompt', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    meta_prompt: metaPrompt,
                    name: nameEl ? nameEl.value.trim() : '',
                    current_config: currentWorkflow ? currentWorkflow.config : null
                })
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                alert(data.error || 'Failed to generate workflow from meta-prompt.');
                return;
            }
            if (!currentWorkflow) {
                currentWorkflow = { id: null, name: data.name, description: data.description, meta_prompt: metaPrompt, config: data.config };
            } else {
                currentWorkflow.meta_prompt = metaPrompt;
                currentWorkflow.config = data.config;
                if (!currentWorkflow.name || currentWorkflow.name === 'New Custom Workflow') {
                    currentWorkflow.name = data.name || currentWorkflow.name;
                }
                if (data.description) {
                    currentWorkflow.description = data.description;
                }
            }
            syncWorkflowEditorFields();
            renderFlowchart();
            await saveCurrentWorkflow({ bannerText: 'Flowchart & prompt auto-saved!' });
        } catch (e) {
            alert('Error generating workflow: ' + e.message);
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.innerHTML = `<span class="material-symbols-outlined" style="font-size:16px;">auto_fix_high</span> Build Flowchart from Meta-Prompt`;
            }
        }
    }

    async function saveCurrentWorkflow(opts = {}) {
        if (!canWriteWorkflow() || !currentWorkflow) return false;
        const silent = Boolean(opts && opts.silent);
        const bannerText = (opts && opts.bannerText) || 'Auto-saved!';
        const nameEl = document.getElementById('wfNameInput');
        const descEl = document.getElementById('wfDescInput');
        const promptEl = document.getElementById('wfMetaPromptInput');

        currentWorkflow.name = (nameEl ? nameEl.value.trim() : currentWorkflow.name) || 'Untitled Workflow';
        currentWorkflow.description = descEl ? descEl.value.trim() : (currentWorkflow.description || '');
        currentWorkflow.meta_prompt = promptEl ? promptEl.value.trim() : (currentWorkflow.meta_prompt || '');
        const isCreatingNew = !currentWorkflow.id;

        try {
            const res = await fetch('/api/workflows', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    id: currentWorkflow.id,
                    create_new: isCreatingNew,
                    name: currentWorkflow.name,
                    description: currentWorkflow.description,
                    meta_prompt: currentWorkflow.meta_prompt,
                    config: currentWorkflow.config
                })
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                if (!silent) alert(data.error || 'Failed to save workflow.');
                return false;
            }
            currentWorkflow = data.workflow;
            const listRes = await fetch('/api/workflows');
            if (listRes.ok) {
                workflows = await listRes.json();
                renderWorkflowList();
            }
            syncWorkflowEditorFields();
            const statusBanner = document.getElementById('wfSaveBanner');
            if (statusBanner && (!silent || opts.bannerText)) {
                statusBanner.style.display = 'inline-flex';
                statusBanner.innerText = bannerText;
                if (saveBannerTimer) clearTimeout(saveBannerTimer);
                saveBannerTimer = setTimeout(() => { statusBanner.style.display = 'none'; }, 2600);
            }
            return true;
        } catch (e) {
            if (!silent) alert('Error saving workflow: ' + e.message);
            return false;
        }
    }

    async function deleteCurrentWorkflow() {
        if (!canWriteWorkflow() || !currentWorkflow || !currentWorkflow.id) return;
        if (!confirm(`Delete workflow "${currentWorkflow.name}"?`)) return;
        try {
            const res = await fetch(`/api/workflows/${currentWorkflow.id}`, { method: 'DELETE' });
            if (res.ok) {
                currentWorkflow = null;
                await loadWorkflows();
            } else {
                const d = await res.json();
                alert(d.error || 'Failed to delete workflow.');
            }
        } catch (e) {
            alert('Error deleting workflow: ' + e.message);
        }
    }

    // -----------------------------------------------------------------------
    // Visual Flowchart Layout & SVG + HTML Renderer
    // -----------------------------------------------------------------------

    function computeFlowchartLayout(config) {
        const nodes = (config && config.nodes) ? config.nodes : [];
        const edges = (config && config.edges) ? config.edges : [];
        if (!nodes.length) return { positionedNodes: [], forwardEdges: [], loopEdges: [], width: 800, height: 500 };

        const nodeMap = {};
        nodes.forEach(n => { nodeMap[n.id] = n; });

        // Separate loop back-edges from forward DAG edges
        const forwardEdges = [];
        const loopEdges = [];
        const visitedPairs = new Set();

        // BFS from start node to assign levels and detect back-edges
        const startNode = nodes.find(n => n.type === 'start') || nodes[0];
        const levelMap = {};
        const colHintMap = {};
        levelMap[startNode.id] = 0;
        colHintMap[startNode.id] = 0;

        const queue = [startNode.id];
        const inQueueVisited = new Set([startNode.id]);

        edges.forEach(e => {
            if (e.is_loop || e.branch === 'loop') {
                loopEdges.push(e);
            } else {
                forwardEdges.push(e);
            }
        });

        while (queue.length > 0) {
            const currId = queue.shift();
            const currLvl = levelMap[currId] || 0;
            const currCol = colHintMap[currId] || 0;
            const outs = forwardEdges.filter(e => e.from === currId);

            outs.forEach((edge, idx) => {
                const nextId = edge.to;
                if (!nodeMap[nextId]) return;
                // Detect cycle in forwardEdges if not explicitly marked is_loop
                if (inQueueVisited.has(nextId) && (levelMap[nextId] !== undefined && levelMap[nextId] <= currLvl)) {
                    loopEdges.push(edge);
                    return;
                }
                const proposedLvl = currLvl + 1;
                if (levelMap[nextId] === undefined || proposedLvl > levelMap[nextId]) {
                    levelMap[nextId] = proposedLvl;
                }
                if (colHintMap[nextId] === undefined) {
                    if (outs.length === 2) {
                        colHintMap[nextId] = currCol + (idx === 0 ? -1 : 1);
                    } else {
                        colHintMap[nextId] = currCol + idx;
                    }
                }
                if (!inQueueVisited.has(nextId)) {
                    inQueueVisited.add(nextId);
                    queue.push(nextId);
                }
            });
        }

        // Any disconnected nodes get placed at bottom
        let maxLvl = Math.max(0, ...Object.values(levelMap));
        nodes.forEach(n => {
            if (levelMap[n.id] === undefined) {
                maxLvl += 1;
                levelMap[n.id] = maxLvl;
                colHintMap[n.id] = 0;
            }
        });

        // Group nodes by level
        const levels = {};
        nodes.forEach(n => {
            const lv = levelMap[n.id] || 0;
            if (!levels[lv]) levels[lv] = [];
            levels[lv].push(n);
        });

        const NODE_W = 240;
        const NODE_H = 88;
        const LEVEL_GAP_Y = 132;
        const COL_GAP_X = 290;

        let maxColsInAnyLevel = 1;
        Object.values(levels).forEach(arr => {
            if (arr.length > maxColsInAnyLevel) maxColsInAnyLevel = arr.length;
        });

        let canvasW = Math.max(880, (maxColsInAnyLevel + 1) * COL_GAP_X + 180);
        const centerX = Math.floor(canvasW / 2);

        const positionedNodes = [];
        const posMap = {};

        Object.keys(levels).map(Number).sort((a, b) => a - b).forEach(lv => {
            const rowNodes = levels[lv];
            rowNodes.sort((a, b) => (colHintMap[a.id] || 0) - (colHintMap[b.id] || 0));
            const count = rowNodes.length;
            rowNodes.forEach((n, idx) => {
                let x;
                let y;
                if (typeof n.x === 'number' && typeof n.y === 'number' && !isNaN(n.x) && !isNaN(n.y)) {
                    x = Math.max(16, Math.round(n.x));
                    y = Math.max(16, Math.round(n.y));
                } else {
                    if (count === 1) {
                        const hint = colHintMap[n.id] || 0;
                        x = centerX + hint * (COL_GAP_X * 0.65) - NODE_W / 2;
                    } else {
                        const totalSpan = (count - 1) * COL_GAP_X;
                        x = centerX - totalSpan / 2 + idx * COL_GAP_X - NODE_W / 2;
                    }
                    x = Math.max(40, Math.min(canvasW - NODE_W - 40, x));
                    y = 36 + lv * LEVEL_GAP_Y;
                }
                const pNode = { ...n, x, y, w: NODE_W, h: NODE_H, level: lv };
                positionedNodes.push(pNode);
                posMap[n.id] = pNode;
            });
        });

        const totalLevels = Math.max(1, ...Object.keys(levels).map(Number)) + 1;
        let canvasH = Math.max(520, totalLevels * LEVEL_GAP_Y + 90);
        positionedNodes.forEach(pn => {
            if (pn.x + pn.w + 80 > canvasW) canvasW = pn.x + pn.w + 80;
            if (pn.y + pn.h + 80 > canvasH) canvasH = pn.y + pn.h + 80;
        });

        return {
            positionedNodes,
            posMap,
            forwardEdges: forwardEdges.filter(e => !loopEdges.includes(e)),
            loopEdges,
            width: canvasW,
            height: canvasH
        };
    }

    function buildEdgesSvgHtml(posMap, forwardEdges, loopEdges, width) {
        let svgPaths = '';
        forwardEdges.forEach(e => {
            const src = posMap[e.from];
            const dst = posMap[e.to];
            if (!src || !dst) return;
            const x1 = src.x + src.w / 2;
            const y1 = src.y + src.h;
            const x2 = dst.x + dst.w / 2;
            const y2 = dst.y;
            const dy = Math.max(40, Math.abs(y2 - y1) * 0.5);
            const pathD = `M ${x1} ${y1} C ${x1} ${y1 + dy}, ${x2} ${y2 - dy}, ${x2} ${y2}`;

            const isBranchTrue = (e.branch === 'true');
            const isBranchFalse = (e.branch === 'false');
            const strokeColor = isBranchTrue ? '#1b7e3c' : (isBranchFalse ? '#c62828' : '#64748b');

            svgPaths += `<path d="${pathD}" fill="none" stroke="${strokeColor}" stroke-width="2.2" marker-end="url(#wfArrow_${isBranchTrue ? 'green' : (isBranchFalse ? 'red' : 'slate')})" />`;

            if (e.label) {
                const mx = (x1 + x2) / 2;
                const my = (y1 + y2) / 2 - 4;
                const lblBg = isBranchTrue ? '#e6f4ea' : (isBranchFalse ? '#fce8e6' : '#f1f5f9');
                const lblFg = isBranchTrue ? '#137333' : (isBranchFalse ? '#c5221f' : '#334155');
                const pillW = Math.max(64, e.label.length * 6.5 + 16);
                svgPaths += `
                    <g transform="translate(${mx - pillW / 2}, ${my - 11})">
                        <rect width="${pillW}" height="20" rx="10" fill="${lblBg}" stroke="${strokeColor}" stroke-width="1"/>
                        <text x="${pillW / 2}" y="14" text-anchor="middle" font-size="10.5" font-weight="600" fill="${lblFg}" font-family="Roboto, sans-serif">${esc(e.label)}</text>
                    </g>
                `;
            }
        });

        loopEdges.forEach((e, idx) => {
            const src = posMap[e.from];
            const dst = posMap[e.to];
            if (!src || !dst) return;
            const goRight = (src.x >= width / 2);
            const x1 = goRight ? (src.x + src.w) : src.x;
            const y1 = src.y + src.h / 2;
            const x2 = goRight ? (dst.x + dst.w) : dst.x;
            const y2 = dst.y + dst.h / 2;
            const curveOffset = (goRight ? 95 : -95) + (idx * (goRight ? 20 : -20));
            const cx = (goRight ? Math.max(x1, x2) : Math.min(x1, x2)) + curveOffset;
            const pathD = `M ${x1} ${y1} C ${cx} ${y1}, ${cx} ${y2}, ${x2} ${y2}`;

            svgPaths += `<path d="${pathD}" fill="none" stroke="#7c3aed" stroke-width="2.4" stroke-dasharray="6,4" marker-end="url(#wfArrow_loop)" />`;

            const lbl = e.label || 'Loop Retry';
            const my = (y1 + y2) / 2;
            const pillW = Math.max(90, lbl.length * 6.5 + 20);
            svgPaths += `
                <g transform="translate(${cx - pillW / 2}, ${my - 11})">
                    <rect width="${pillW}" height="22" rx="11" fill="#f3e8ff" stroke="#7c3aed" stroke-width="1.2"/>
                    <text x="${pillW / 2}" y="15" text-anchor="middle" font-size="10.5" font-weight="700" fill="#5b21b6" font-family="Roboto, sans-serif">↻ ${esc(lbl)}</text>
                </g>
            `;
        });
        return svgPaths;
    }

    function renderFlowchart() {
        if (isDraggingNode) return;
        const container = document.getElementById('wfFlowchartCanvas');
        if (!container) return;
        if (!currentWorkflow || !currentWorkflow.config || !currentWorkflow.config.nodes) {
            container.innerHTML = `<div style="padding:40px; text-align:center; color:#74777f;">Select a workflow or enter a Meta-Prompt to render its interactive flowchart.</div>`;
            return;
        }

        const layout = computeFlowchartLayout(currentWorkflow.config);
        lastLayoutCache = layout;
        const { positionedNodes, posMap, forwardEdges, loopEdges, width, height } = layout;

        // Build map of node execution statuses if an activeRun is selected
        const nodeRunState = {};
        const nodeAllLogs = {};
        if (activeRun && Array.isArray(activeRun.logs)) {
            activeRun.logs.forEach(lg => {
                nodeRunState[lg.node_id] = lg;
                if (!nodeAllLogs[lg.node_id]) nodeAllLogs[lg.node_id] = [];
                nodeAllLogs[lg.node_id].push(lg);
            });
        }

        const svgPaths = buildEdgesSvgHtml(posMap, forwardEdges, loopEdges, width);

        // Build HTML Node Cards
        const nodesHtml = positionedNodes.map(n => {
            const meta = NODE_TYPE_META[n.type] || { icon: 'adjust', color: '#006494', bg: '#e8f0fe', label: n.type };
            const isSelected = (selectedNodeId === n.id);
            const isCondition = (n.type === 'condition');
            const isLoopNode = (n.type === 'ai_fix' || n.type === 'ai_revise_doc');
            const runLog = nodeRunState[n.id];
            const allLogsForNode = nodeAllLogs[n.id] || [];
            const isNodeRunning = Boolean(
                (activeRun && activeRun.status === 'Running' && activeRun.current_node_id === n.id) ||
                (runLog && runLog.status === 'Running')
            );
            const hasNodeError = allLogsForNode.some(lg => lg.status === 'Failed' || lg.status === 'Warning' || lg.stderr);

            let statusBadge = '';
            let runBorder = '';
            let stepTimingHtml = '';
            if (isNodeRunning) {
                statusBadge = `<span class="wf-node-run-pill" style="background:#e0f2fe; color:#0369a1; border:1px solid #7dd3fc;"><span class="wf-spinner"></span> Running...</span>`;
                runBorder = 'box-shadow: 0 0 0 3px rgba(2, 132, 199, 0.35), 0 6px 18px rgba(2, 132, 199, 0.22);';
                if (runLog && runLog.start_time) {
                    stepTimingHtml = `<div style="font-size:10px; color:#0284c7; font-weight:700; margin-top:3px; font-family:monospace;">⟳ Started at ${esc(runLog.start_time)} (Executing...)</div>`;
                }
            } else if (runLog) {
                const elTxt = runLog.elapsed_display ? ` · ${runLog.elapsed_display}` : '';
                if (runLog.status === 'Completed') {
                    statusBadge = `<span class="wf-node-run-pill" style="background:#d4edda; color:#155724;">✓ Done${runLog.iteration ? ' (#' + runLog.iteration + ')' : ''}${esc(elTxt)}</span>`;
                    runBorder = 'box-shadow: 0 0 0 2px #1b7e3c;';
                } else if (runLog.status === 'WaitingApproval') {
                    statusBadge = `<span class="wf-node-run-pill" style="background:#fff3cd; color:#856404;">⏳ Review${esc(elTxt)}</span>`;
                    runBorder = 'box-shadow: 0 0 0 3px #d97706;';
                } else if (runLog.status === 'Warning') {
                    statusBadge = `<span class="wf-node-run-pill" style="background:#ffe8cc; color:#b45309;">⚠ Error${runLog.iteration ? ' (#' + runLog.iteration + ')' : ''}${esc(elTxt)}</span>`;
                    runBorder = 'box-shadow: 0 0 0 2px #d97706;';
                } else if (runLog.status === 'Failed') {
                    statusBadge = `<span class="wf-node-run-pill" style="background:#f8d7da; color:#721c24;">✗ Failed${esc(elTxt)}</span>`;
                    runBorder = 'box-shadow: 0 0 0 2px #ba1a1a;';
                }
                if (runLog.start_time || runLog.elapsed_display) {
                    stepTimingHtml = `<div style="font-size:10px; color:#475569; margin-top:3px; font-family:monospace; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;" title="Start: ${esc(runLog.started_at || runLog.start_time || '')} | End: ${esc(runLog.ended_at || runLog.end_time || '')} | Elapsed: ${esc(runLog.elapsed_display || '')}">⏱ ${esc(runLog.start_time || '')} → ${esc(runLog.end_time || '')} (${esc(runLog.elapsed_display || '0 ms')})</div>`;
                }
            }

            // Summarize key config on the card
            const cfg = n.config || {};
            let cfgHint = '';
            if (n.type === 'upload') {
                const destFolder = cfg.server_folder || 'workflow_inputs';
                const filterTag = cfg.file_filter ? ` (${cfg.file_filter})` : '';
                if (Array.isArray(cfg.source_files) && cfg.source_files.length > 0) {
                    cfgHint = `From: ${cfg.source_files.map(f => f.name).join(', ')} → ${destFolder}/`;
                } else if (cfg.source_path) {
                    cfgHint = `From: ${cfg.source_path}${filterTag} → ${destFolder}/`;
                } else {
                    cfgHint = `Pick up: ${destFolder}/${filterTag} → ${destFolder}/`;
                }
            }
            else if (n.type === 'convert') cfgHint = `${cfg.engine === 'bulk' ? 'Bulk' : 'Studio'} → ${cfg.artefact || 'Auto'}`;
            else if (n.type === 'compile' && cfg.script_command) cfgHint = cfg.script_command;
            else if (isLoopNode) cfgHint = `Loop Max Retries: ${cfg.max_retries || 3}`;
            else if (n.type === 'move_file' && cfg.target_folder) cfgHint = `To: ${cfg.target_folder}/`;
            else if (n.type === 'git_push') cfgHint = cfg.repo_url || cfg.script_command || 'Repo push script';
            else if (n.type === 'email' && cfg.recipient) cfgHint = `To: ${cfg.recipient}`;
            else if (n.type === 'human_review') cfgHint = `${cfg.auto_review ? 'Auto-Review' : 'Manual Review'} → ${cfg.approved_folder || 'approved_documents'}/`;
            else if (isCondition) cfgHint = `Check: ${cfg.condition_type || 'condition'}`;

            const reviewBtnHtml = (n.type === 'human_review' && activeRun && activeRun.review_url)
                ? `<a href="#" onclick="event.preventDefault(); event.stopPropagation(); WorkflowManager.openReviewModal('${esc(activeRun.review_url)}');" style="margin-top:4px; display:inline-flex; align-items:center; gap:4px; background:#ef6c00; color:#fff; font-size:10px; font-weight:700; padding:2px 8px; border-radius:99px; text-decoration:none;">
                       <span class="material-symbols-outlined" style="font-size:12px;">rate_review</span> Open Review Page
                   </a>`
                : '';

            const logBtnIcon = hasNodeError ? 'error' : 'info';
            const logBtnLabel = hasNodeError ? 'Error / Log' : 'Log';
            const nodeActionBar = `
                <div style="display:flex; align-items:center; gap:3px; flex-shrink:0;">
                    ${statusBadge}
                    <button type="button" class="wf-node-log-btn ${hasNodeError ? 'has-error' : ''}"
                            onclick="event.stopPropagation(); WorkflowManager.openNodeLogModal('${esc(n.id)}')"
                            title="${hasNodeError ? 'Error occurred in this step — click to view diagnostic log' : 'View step execution log & details'}">
                        <span class="material-symbols-outlined" style="font-size:12px;">${logBtnIcon}</span>
                        ${logBtnLabel}
                    </button>
                    <button type="button" class="wf-node-log-btn"
                            onclick="event.stopPropagation(); WorkflowManager.openNodeInspector('${esc(n.id)}')"
                            title="Configure step settings">
                        <span class="material-symbols-outlined" style="font-size:12px;">settings</span>
                    </button>
                </div>
            `;

            return `
                <div class="wf-flow-node ${isCondition ? 'wf-node-condition' : ''} ${isLoopNode ? 'wf-node-loop' : ''} ${isSelected ? 'selected' : ''} ${isNodeRunning ? 'wf-node-running' : ''}"
                     data-node-id="${esc(n.id)}"
                     style="left:${n.x}px; top:${n.y}px; width:${n.w}px; min-height:${n.h}px; border-color:${isNodeRunning ? '#0284c7' : (isSelected ? 'var(--md-sys-color-primary)' : meta.color)}; ${runBorder}"
                     onmousedown="WorkflowManager.startNodeDrag(event, '${esc(n.id)}')"
                     title="Drag to move node · Click to ${runLog || isNodeRunning ? 'view live step log' : 'configure step settings'}">
                    <div class="wf-node-header" style="background:${meta.bg}; color:${meta.color};">
                        <span style="display:inline-flex; align-items:center; gap:4px; font-weight:700; font-size:10.5px; text-transform:uppercase; letter-spacing:0.02em; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">
                            <span class="material-symbols-outlined" style="font-size:14px;">${meta.icon.toLowerCase()}</span>
                            ${esc(meta.label)}
                        </span>
                        ${nodeActionBar}
                    </div>
                    <div class="wf-node-body">
                        <div style="font-weight:700; font-size:12.5px; color:#1a1c1e; line-height:1.25;">${esc(n.label)}</div>
                        ${cfgHint ? `<div style="font-size:11px; color:#006494; font-family:monospace; margin-top:3px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;" title="${esc(cfgHint)}">${esc(cfgHint)}</div>` : `<div style="font-size:11px; color:#5f6368; margin-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${esc(n.description || '')}</div>`}
                        ${stepTimingHtml}
                        ${reviewBtnHtml}
                    </div>
                </div>
            `;
        }).join('');

        container.innerHTML = `
            <div id="wfCanvasInner" class="wf-canvas-inner" style="width:${width}px; height:${height}px; transform:scale(${zoomLevel}); transform-origin: top center;">
                <svg id="wfFlowchartSvg" width="${width}" height="${height}" style="position:absolute; top:0; left:0; pointer-events:none; z-index:1;">
                    <defs>
                        <marker id="wfArrow_slate" markerWidth="10" markerHeight="8" refX="8" refY="4" orient="auto">
                            <polygon points="0 0, 10 4, 0 8" fill="#64748b" />
                        </marker>
                        <marker id="wfArrow_green" markerWidth="10" markerHeight="8" refX="8" refY="4" orient="auto">
                            <polygon points="0 0, 10 4, 0 8" fill="#1b7e3c" />
                        </marker>
                        <marker id="wfArrow_red" markerWidth="10" markerHeight="8" refX="8" refY="4" orient="auto">
                            <polygon points="0 0, 10 4, 0 8" fill="#c62828" />
                        </marker>
                        <marker id="wfArrow_loop" markerWidth="10" markerHeight="8" refX="8" refY="4" orient="auto">
                            <polygon points="0 0, 10 4, 0 8" fill="#7c3aed" />
                        </marker>
                    </defs>
                    <g id="wfEdgesSvgGroup">${svgPaths}</g>
                </svg>
                ${nodesHtml}
            </div>
        `;
    }

    function startNodeDrag(event, nodeId) {
        if (event.button !== 0) return;
        // Ignore clicks on buttons or links inside the node card
        if (event.target && event.target.closest('button, a, input, select')) return;
        if (!currentWorkflow || !currentWorkflow.config || !Array.isArray(currentWorkflow.config.nodes)) return;

        const nodeEl = event.currentTarget;
        const cfgNode = currentWorkflow.config.nodes.find(n => n.id === nodeId);
        if (!nodeEl || !cfgNode) return;

        // Ensure all nodes have explicit x, y initialized from current layout so other nodes stay anchored
        if (lastLayoutCache && lastLayoutCache.posMap) {
            currentWorkflow.config.nodes.forEach(n => {
                const p = lastLayoutCache.posMap[n.id];
                if (p && (typeof n.x !== 'number' || typeof n.y !== 'number')) {
                    n.x = p.x;
                    n.y = p.y;
                }
            });
        }

        const startClientX = event.clientX;
        const startClientY = event.clientY;
        const origX = (typeof cfgNode.x === 'number') ? cfgNode.x : parseFloat(nodeEl.style.left) || 0;
        const origY = (typeof cfgNode.y === 'number') ? cfgNode.y : parseFloat(nodeEl.style.top) || 0;
        let hasMoved = false;

        function onMove(ev) {
            const dx = (ev.clientX - startClientX) / (zoomLevel || 1);
            const dy = (ev.clientY - startClientY) / (zoomLevel || 1);
            if (!hasMoved && Math.hypot(ev.clientX - startClientX, ev.clientY - startClientY) < 4) {
                return;
            }
            if (!hasMoved) {
                hasMoved = true;
                isDraggingNode = true;
                nodeEl.classList.add('wf-dragging');
            }
            const nextX = Math.max(16, Math.round(origX + dx));
            const nextY = Math.max(16, Math.round(origY + dy));
            cfgNode.x = nextX;
            cfgNode.y = nextY;
            nodeEl.style.left = `${nextX}px`;
            nodeEl.style.top = `${nextY}px`;

            if (lastLayoutCache && lastLayoutCache.posMap && lastLayoutCache.posMap[nodeId]) {
                lastLayoutCache.posMap[nodeId].x = nextX;
                lastLayoutCache.posMap[nodeId].y = nextY;

                const innerEl = document.getElementById('wfCanvasInner');
                const svgEl = document.getElementById('wfFlowchartSvg');
                if (nextX + 320 > lastLayoutCache.width) {
                    lastLayoutCache.width = nextX + 320;
                    if (innerEl) innerEl.style.width = `${lastLayoutCache.width}px`;
                    if (svgEl) svgEl.setAttribute('width', String(lastLayoutCache.width));
                }
                if (nextY + 180 > lastLayoutCache.height) {
                    lastLayoutCache.height = nextY + 180;
                    if (innerEl) innerEl.style.height = `${lastLayoutCache.height}px`;
                    if (svgEl) svgEl.setAttribute('height', String(lastLayoutCache.height));
                }

                const edgesGroup = document.getElementById('wfEdgesSvgGroup');
                if (edgesGroup) {
                    edgesGroup.innerHTML = buildEdgesSvgHtml(
                        lastLayoutCache.posMap,
                        lastLayoutCache.forwardEdges,
                        lastLayoutCache.loopEdges,
                        lastLayoutCache.width
                    );
                }
            }
        }

        function onUp() {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
            nodeEl.classList.remove('wf-dragging');
            if (hasMoved) {
                isDraggingNode = false;
                renderFlowchart();
                saveCurrentWorkflow({ silent: true, bannerText: 'Diagram layout auto-saved!' });
            } else {
                isDraggingNode = false;
                handleNodeClick(nodeId);
            }
        }

        window.addEventListener('mousemove', onMove);
        window.addEventListener('mouseup', onUp);
    }

    function resetNodePositions() {
        if (!currentWorkflow || !currentWorkflow.config || !Array.isArray(currentWorkflow.config.nodes)) return;
        currentWorkflow.config.nodes.forEach(n => {
            delete n.x;
            delete n.y;
        });
        renderFlowchart();
        saveCurrentWorkflow({ silent: true, bannerText: 'Auto-layout saved!' });
    }

    function adjustZoom(delta) {
        if (delta === 0) zoomLevel = 1.0;
        else zoomLevel = Math.min(1.4, Math.max(0.6, +(zoomLevel + delta).toFixed(2)));
        renderFlowchart();
    }

    // -----------------------------------------------------------------------
    // Node Inspector & Step Configuration Editor (Modal Dialog)
    // -----------------------------------------------------------------------

    function handleNodeClick(nodeId) {
        if (!currentWorkflow || !currentWorkflow.config) return;
        selectedNodeId = nodeId;
        // If there is an active run with logs for this node (or the workflow is currently running),
        // clicking the node opens its live/completed execution log modal directly.
        if (activeRun && (
            activeRun.status === 'Running' ||
            (Array.isArray(activeRun.logs) && activeRun.logs.some(lg => lg.node_id === nodeId))
        )) {
            openNodeLogModal(nodeId);
            return;
        }
        openNodeInspector(nodeId);
    }

    function openNodeLogModal(nodeId) {
        if (!currentWorkflow || !currentWorkflow.config) return;
        const node = (currentWorkflow.config.nodes || []).find(n => n.id === nodeId);
        if (!node) return;
        selectedNodeId = nodeId;
        inspectedLogNodeId = nodeId;
        renderFlowchart();

        const dlg = document.getElementById('wfNodeLogDialog');
        if (!dlg) return;

        const cfgBtn = document.getElementById('wfNodeLogToConfigBtn');
        if (cfgBtn) {
            cfgBtn.onclick = () => {
                dlg.close();
                openNodeInspector(nodeId);
            };
        }

        renderNodeLogModalContent(nodeId);
        if (!dlg.open) dlg.showModal();
    }

    function renderNodeLogModalContent(nodeId) {
        if (!currentWorkflow || !currentWorkflow.config) return;
        const node = (currentWorkflow.config.nodes || []).find(n => n.id === nodeId);
        if (!node) return;

        const titleEl = document.getElementById('wfNodeLogDialogTitle');
        const bodyEl = document.getElementById('wfNodeLogBody');
        if (!bodyEl) return;

        const meta = NODE_TYPE_META[node.type] || { icon: 'adjust', color: '#006494', bg: '#e8f0fe', label: node.type };
        const nodeLogs = (activeRun && Array.isArray(activeRun.logs))
            ? activeRun.logs.filter(lg => lg.node_id === nodeId)
            : [];
        const isCurrentlyRunning = Boolean(
            (activeRun && activeRun.status === 'Running' && activeRun.current_node_id === nodeId) ||
            nodeLogs.some(lg => lg.status === 'Running')
        );

        if (titleEl) {
            titleEl.innerHTML = `
                <span class="material-symbols-outlined" style="color:${meta.color}; font-size:20px;">${meta.icon.toLowerCase()}</span>
                <span>Step Log: ${esc(node.label)}</span>
                ${isCurrentlyRunning ? `<span class="wf-node-run-pill" style="background:#e0f2fe; color:#0369a1; font-size:11px;"><span class="wf-spinner"></span> Executing Live...</span>` : ''}
            `;
        }

        const emailReviewAction = (node.type === 'email' || node.type === 'human_review') ? `
            <div style="margin-bottom:10px; display:flex; justify-content:flex-end;">
                <button type="button" class="btn-secondary btn-sm" onclick="WorkflowManager.openOutboxModal('${esc(node.id)}')" style="display:inline-flex; align-items:center; gap:5px; font-size:11.5px; padding:5px 10px;">
                    <span class="material-symbols-outlined" style="font-size:15px;">mail</span> View Email &amp; Review Link
                </button>
            </div>
        ` : '';

        if (!activeRun) {
            bodyEl.innerHTML = `
                ${emailReviewAction}
                <div style="padding:18px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; color:#475569; font-size:13px;">
                    No workflow execution is currently selected. Click <strong>Run Workflow</strong> to execute and watch live logs for <strong>${esc(node.label)}</strong>, or click <strong>Configure Step Settings</strong> above to edit its parameters.
                </div>
            `;
            return;
        }

        if (!nodeLogs.length) {
            const runStateNote = activeRun.status === 'Running'
                ? `<div style="display:flex; align-items:center; gap:8px; color:#0369a1; font-weight:600;"><span class="wf-spinner"></span> Workflow is currently running — waiting to reach this step...</div>`
                : `<div>This step was not reached or executed in run <code>${esc(activeRun.run_uid)}</code> (Status: <strong>${esc(activeRun.status)}</strong>).</div>`;
            bodyEl.innerHTML = `
                ${emailReviewAction}
                <div style="padding:18px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; color:#475569; font-size:13px;">
                    ${runStateNote}
                </div>
            `;
            return;
        }

        bodyEl.innerHTML = emailReviewAction + nodeLogs.map((lg, idx) => {
            const isErr = (lg.status === 'Failed' || lg.status === 'Warning');
            const isRun = (lg.status === 'Running');
            const borderCol = isRun ? '#0284c7' : (lg.status === 'Completed' ? '#1b7e3c' : (lg.status === 'WaitingApproval' ? '#d97706' : (lg.status === 'Warning' ? '#e65100' : '#ba1a1a')));
            const bgBadge = isRun ? '#e0f2fe' : (lg.status === 'Completed' ? '#d4edda' : (lg.status === 'WaitingApproval' ? '#fff3cd' : (lg.status === 'Warning' ? '#ffe8cc' : '#f8d7da')));
            const fgBadge = isRun ? '#0369a1' : (lg.status === 'Completed' ? '#155724' : (lg.status === 'WaitingApproval' ? '#856404' : (lg.status === 'Warning' ? '#b45309' : '#721c24')));
            const startStr = lg.started_at || lg.start_time || lg.timestamp || 'N/A';
            const endStr = isRun ? 'Running...' : (lg.ended_at || lg.end_time || lg.timestamp || 'N/A');
            const elapsedStr = isRun ? 'In progress...' : (lg.elapsed_display || (lg.elapsed_ms !== undefined ? `${lg.elapsed_ms} ms` : '0 ms'));

            return `
                <div style="border:1px solid #dfe5ef; border-left:4px solid ${borderCol}; border-radius:8px; padding:12px 14px; background:#ffffff; box-shadow:0 2px 6px rgba(0,0,0,0.03);">
                    <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:8px;">
                        <div style="font-weight:700; font-size:13px; color:#1a1c1e; display:flex; align-items:center; gap:6px;">
                            <span>Execution ${nodeLogs.length > 1 ? `#${idx + 1}` : 'Record'}</span>
                            ${lg.iteration ? `<span class="badge" style="background:#ede7f6; color:#4527a0; font-size:10.5px;">Loop Attempt #${lg.iteration}</span>` : ''}
                        </div>
                        <span class="badge" style="background:${bgBadge}; color:${fgBadge}; font-size:11px; display:inline-flex; align-items:center; gap:5px;">
                            ${isRun ? '<span class="wf-spinner"></span>' : ''}
                            ${esc(lg.status)}
                        </span>
                    </div>

                    <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap:6px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:6px; padding:7px 10px; font-size:11px; font-family:monospace; color:#334155; margin-bottom:10px;">
                        <div><strong>Start:</strong> ${esc(startStr)}</div>
                        <div><strong>End:</strong> ${esc(endStr)}</div>
                        <div><strong>Elapsed:</strong> <span style="color:#006494; font-weight:700;">${esc(elapsedStr)}</span></div>
                    </div>

                    <div style="font-size:12.5px; color:#1e293b; line-height:1.5; white-space:pre-wrap; word-break:break-word; background:${isErr ? '#fff5f5' : '#f8fafc'}; border:1px solid ${isErr ? '#fecaca' : '#e2e8f0'}; padding:10px 12px; border-radius:6px;">${esc(lg.details || '')}</div>

                    ${lg.command ? `
                        <div style="margin-top:8px;">
                            <div style="font-size:11px; font-weight:700; color:#475569; margin-bottom:3px;">Executed Command:</div>
                            <pre style="margin:0; background:#0f172a; color:#38bdf8; padding:8px 10px; border-radius:6px; font-size:11.5px; overflow-x:auto;">${esc(lg.command)}</pre>
                        </div>
                    ` : ''}

                    ${lg.stderr ? `
                        <div style="margin-top:8px;">
                            <div style="font-size:11px; font-weight:700; color:#b91c1c; margin-bottom:3px; display:flex; align-items:center; gap:4px;">
                                <span class="material-symbols-outlined" style="font-size:14px;">error</span> Error / Diagnostics Output (STDERR):
                            </div>
                            <pre style="margin:0; background:#2a0a0a; color:#fecaca; padding:10px 12px; border-radius:6px; font-size:11.5px; overflow-x:auto; white-space:pre-wrap; word-break:break-word;">${esc(lg.stderr)}</pre>
                        </div>
                    ` : ''}

                    ${lg.stdout ? `
                        <div style="margin-top:8px;">
                            <div style="font-size:11px; font-weight:700; color:#334155; margin-bottom:3px;">Standard Output (STDOUT):</div>
                            <pre style="margin:0; background:#0f172a; color:#e2e8f0; padding:10px 12px; border-radius:6px; font-size:11.5px; overflow-x:auto; white-space:pre-wrap; word-break:break-word;">${esc(lg.stdout)}</pre>
                        </div>
                    ` : ''}

                    ${lg.output_preview ? `
                        <div style="margin-top:8px;">
                            <div style="font-size:11px; font-weight:700; color:#006494; margin-bottom:3px;">Generated Artefact Preview:</div>
                            <pre style="margin:0; background:#f1f5f9; color:#1e293b; border:1px solid #cbd5e1; padding:8px 10px; border-radius:6px; font-size:11px; max-height:180px; overflow:auto; white-space:pre-wrap; word-break:break-word;">${esc(lg.output_preview)}</pre>
                        </div>
                    ` : ''}
                </div>
            `;
        }).join('');
    }

    async function openFullLogModal() {
        const nodeLogDlg = document.getElementById('wfNodeLogDialog');
        if (nodeLogDlg && nodeLogDlg.open) nodeLogDlg.close();
        await openRunsModal();
    }

    function setFullLogFilter(mode) {
        fullLogFilter = mode || 'all';
        renderActiveRunDetails();
    }

    async function setRunsScope(scope) {
        runsScope = scope === 'current' ? 'current' : 'all';
        await loadRuns(runsScope === 'current' && currentWorkflow ? currentWorkflow.id : null);
        renderRunsList();
        renderActiveRunDetails();
    }

    function formatPlainTextFullLog() {
        if (!activeRun) return 'No active workflow run.';
        const ctx = activeRun.context || {};
        const lines = [
            `================================================================================`,
            `OPUSNEXUS WORKFLOW EXECUTION LOG`,
            `Run UID       : ${activeRun.run_uid}`,
            `Workflow      : ${activeRun.workflow_name || ''} (ID: ${activeRun.workflow_id})`,
            `Status        : ${activeRun.status}`,
            `Started At    : ${activeRun.started_at || 'N/A'}`,
            `Completed At  : ${activeRun.completed_at || 'N/A'}`,
            `Total Elapsed : ${activeRun.total_elapsed_display || ctx.total_elapsed_display || 'N/A'}`,
            `================================================================================`,
            ``
        ];
        (activeRun.logs || []).forEach((lg, idx) => {
            lines.push(`[Step ${idx + 1}] ${lg.node_label} (${lg.node_id})${lg.iteration ? ' [Loop #' + lg.iteration + ']' : ''}`);
            lines.push(`  Status  : ${lg.status}`);
            lines.push(`  Timing  : ${lg.started_at || lg.start_time || ''} -> ${lg.ended_at || lg.end_time || ''} (Elapsed: ${lg.elapsed_display || '0 ms'})`);
            lines.push(`  Details : ${lg.details || ''}`);
            if (lg.command) lines.push(`  Command : ${lg.command}`);
            if (lg.stdout) lines.push(`  STDOUT  :\n${lg.stdout}`);
            if (lg.stderr) lines.push(`  STDERR  :\n${lg.stderr}`);
            lines.push(`--------------------------------------------------------------------------------`);
        });
        return lines.join('\n');
    }

    async function copyFullLog() {
        const txt = formatPlainTextFullLog();
        try {
            await navigator.clipboard.writeText(txt);
            alert('Full workflow log copied to clipboard.');
        } catch (_) {
            alert('Could not copy automatically.');
        }
    }

    function downloadFullLog() {
        if (!activeRun) return;
        const txt = formatPlainTextFullLog();
        const blob = new Blob([txt], { type: 'text/plain;charset=utf-8' });
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = `workflow_${activeRun.run_uid}.log`;
        document.body.appendChild(a);
        a.click();
        a.remove();
    }

    function openNodeInspector(nodeId) {
        if (!currentWorkflow || !currentWorkflow.config) return;
        const node = (currentWorkflow.config.nodes || []).find(n => n.id === nodeId);
        if (!node) return;
        selectedNodeId = nodeId;
        renderFlowchart();

        const dlg = document.getElementById('wfNodeDialog');
        if (!dlg) return;

        const cfg = node.config || {};
        const formats = (window.appData && Array.isArray(window.appData.formats))
            ? window.appData.formats.map(f => f.name)
            : ['L3 Java', 'L3 Python', 'InfoBasic', 'BRD', 'FSD', 'Review only'];

        let dynamicFields = '';
        if (node.type === 'upload') {
            const attachedFiles = Array.isArray(cfg.source_files) ? cfg.source_files : [];
            const attachedBanner = attachedFiles.length
                ? `<div id="wfNodeAttachedFilesBox" style="background:#e8f4fa; border:1px solid #b3d7ea; border-radius:6px; padding:8px 10px; font-size:12px; color:#004d73; display:flex; justify-content:space-between; align-items:center; gap:8px;">
                       <span><strong>Attached to Step (${attachedFiles.length}):</strong> ${esc(attachedFiles.map(f => f.name).join(', '))}</span>
                       <button type="button" class="btn-secondary btn-sm" style="padding:2px 8px; font-size:11px;" onclick="WorkflowManager.clearStepAttachedFiles()">Clear</button>
                   </div>`
                : `<div id="wfNodeAttachedFilesBox" style="display:none;"></div>`;

            dynamicFields = `
                <div style="background:#f0f7ff; border-left:3px solid #0277bd; padding:8px 10px; border-radius:4px; font-size:12px; color:#1e3a5f; line-height:1.45;">
                    <strong>Where does this step pick up the file(s)?</strong>
                    <ol style="margin:4px 0 0 18px; padding:0;">
                        <li><strong>At Run Time:</strong> Any file(s), server path, or inline code supplied in the <em>Run Workflow</em> dialog, CLI (<code>-i</code>), or REST API.</li>
                        <li><strong>Configured Below (Step Default):</strong> Local file(s) attached here or a <em>Source Server File / Folder Path</em> configured below.</li>
                        <li><strong>Existing Folder Fallback:</strong> Any files already placed inside the <em>Target Server Upload Folder</em> via File Explorer.</li>
                    </ol>
                </div>
                <div class="config-group">
                    <label>1. Pick Up Local File(s) from Your Computer (Optional Step Default)</label>
                    <input type="file" id="wfNodeCfg_local_files" class="text-input" multiple>
                    ${attachedBanner}
                </div>
                <div class="config-group">
                    <label>2. Or Pick Up From Server File / Folder Path (Optional)</label>
                    <div style="display:flex; gap:8px;">
                        <input type="text" id="wfNodeCfg_source_path" class="text-input" style="flex:1;" value="${esc(cfg.source_path || '')}" placeholder="e.g. sources/CUST.VIP.EXTRACT.b or workflow_inputs/">
                        <select id="wfNodeServerQuickPick" class="dropdown" style="max-width:210px;" onchange="if(this.value){document.getElementById('wfNodeCfg_source_path').value=this.value;}">
                            <option value="">Browse Server Workspace...</option>
                        </select>
                    </div>
                </div>
                <div class="config-group">
                    <label>3. Destination — Target Server Upload Folder</label>
                    <input type="text" id="wfNodeCfg_server_folder" class="text-input" value="${esc(cfg.server_folder || 'workflow_inputs')}" placeholder="e.g. workflow_inputs">
                </div>
                <div class="config-group">
                    <label>4. File Filter (Optional — e.g. <code>*.b</code> or <code>*.b, *.txt</code>)</label>
                    <input type="text" id="wfNodeCfg_file_filter" class="text-input" value="${esc(cfg.file_filter || '')}" placeholder="Leave blank for all files, or enter e.g. *.b">
                </div>
            `;
        } else if (node.type === 'convert') {
            dynamicFields = `
                <div class="config-group">
                    <label>Conversion Engine</label>
                    <select id="wfNodeCfg_engine" class="dropdown">
                        <option value="studio" ${cfg.engine !== 'bulk' ? 'selected' : ''}>Nexus Studio (Single / Combined)</option>
                        <option value="bulk" ${cfg.engine === 'bulk' ? 'selected' : ''}>Bulk Processor (Batch Multi-File)</option>
                    </select>
                </div>
                <div class="config-group">
                    <label>Target Artefact Type</label>
                    <select id="wfNodeCfg_artefact" class="dropdown">
                        ${formats.map(fn => `<option value="${esc(fn)}" ${cfg.artefact === fn ? 'selected' : ''}>${esc(fn)}</option>`).join('')}
                    </select>
                </div>
                <div class="config-group">
                    <label>Output File Type / Extension</label>
                    <input type="text" id="wfNodeCfg_output_type" class="text-input" value="${esc(cfg.output_type || 'auto')}" placeholder="auto, java, py, docx, html, md, xlsx">
                </div>
                <div class="config-group">
                    <label>Input Source (Chaining)</label>
                    <input type="text" id="wfNodeCfg_input_from" class="text-input" value="${esc(cfg.input_from || '')}" placeholder="Auto (previous convert step), 'upload', or node ID (e.g. node_brd)">
                </div>
                <div class="config-group">
                    <label>RAG Knowledge Base Collections (comma-separated slugs)</label>
                    <input type="text" id="wfNodeCfg_rag_collections" class="text-input" value="${esc(Array.isArray(cfg.rag_collections) ? cfg.rag_collections.join(', ') : (cfg.rag_collections || ''))}" placeholder="e.g. global:tafj_documentation, user:admin:dev_standards">
                </div>
                <div class="config-group">
                    <label>Additional Conversion Instructions</label>
                    <textarea id="wfNodeCfg_instructions" class="instruction-area">${esc(cfg.instructions || '')}</textarea>
                </div>
            `;
        } else if (node.type === 'download') {
            dynamicFields = `
                <div class="config-group">
                    <label>Export Server Folder</label>
                    <input type="text" id="wfNodeCfg_export_folder" class="text-input" value="${esc(cfg.export_folder || 'exports')}">
                </div>
                <label style="display:flex; align-items:center; gap:8px; font-size:13px; margin-top:6px;">
                    <input type="checkbox" id="wfNodeCfg_auto_download" ${cfg.auto_download !== false ? 'checked' : ''}>
                    Automatically trigger browser download when step completes
                </label>
            `;
        } else if (node.type === 'condition') {
            dynamicFields = `
                <div class="config-group">
                    <label>IF Condition Check</label>
                    <select id="wfNodeCfg_condition_type" class="dropdown">
                        <option value="artefact_kind" ${cfg.condition_type === 'artefact_kind' ? 'selected' : ''}>Artefact Kind (Source Code vs Document)</option>
                        <option value="compile_success" ${cfg.condition_type === 'compile_success' ? 'selected' : ''}>Compilation Status (Success vs Error)</option>
                        <option value="review_approved" ${cfg.condition_type === 'review_approved' ? 'selected' : ''}>Human Document Review (Approved vs Unhappy)</option>
                        <option value="criticality_high" ${cfg.condition_type === 'criticality_high' ? 'selected' : ''}>Criticality / Complexity Triage (Human Review Gate)</option>
                    </select>
                </div>
                <div class="config-group">
                    <label>Expected Value for TRUE Branch</label>
                    <input type="text" id="wfNodeCfg_expected" class="text-input" value="${esc(cfg.expected || 'true')}">
                </div>
                <div class="config-group">
                    <label>Triage Criteria (for Criticality Triage)</label>
                    <input type="text" id="wfNodeCfg_criteria" class="text-input" value="${esc(cfg.criteria || '')}" placeholder="e.g. security, core banking fee logic, high complexity">
                </div>
            `;
        } else if (node.type === 'compile') {
            dynamicFields = `
                <div class="config-group">
                    <label>OS / Shell Environment</label>
                    <select id="wfNodeCfg_os_type" class="dropdown">
                        <option value="auto" ${(!cfg.os_type || cfg.os_type === 'auto') ? 'selected' : ''}>Auto-Detect OS (Unix Shell / Windows CMD)</option>
                        <option value="unix" ${cfg.os_type === 'unix' ? 'selected' : ''}>Unix / Linux / macOS Shell (sh/bash/zsh)</option>
                        <option value="windows" ${cfg.os_type === 'windows' ? 'selected' : ''}>Windows Command / PowerShell</option>
                    </select>
                </div>
                <div class="config-group">
                    <label>Compile Script / Command (supports <code>{file}</code>, <code>{filename}</code>, <code>{dir}</code>)</label>
                    <input type="text" id="wfNodeCfg_script_command" class="text-input" value="${esc(cfg.script_command || 'javac "{file}"')}">
                </div>
            `;
        } else if (node.type === 'ai_fix' || node.type === 'ai_revise_doc') {
            dynamicFields = `
                <div class="config-group">
                    <label>Max Loop Retries before Fallback</label>
                    <input type="number" min="1" max="10" id="wfNodeCfg_max_retries" class="text-input" value="${esc(cfg.max_retries || 3)}">
                </div>
                <div class="config-group">
                    <label>AI Loop Instructions</label>
                    <textarea id="wfNodeCfg_instructions" class="instruction-area">${esc(cfg.instructions || '')}</textarea>
                </div>
            `;
        } else if (node.type === 'move_file') {
            dynamicFields = `
                <div class="config-group">
                    <label>Destination Server Folder</label>
                    <input type="text" id="wfNodeCfg_target_folder" class="text-input" value="${esc(cfg.target_folder || 'compiled_builds')}">
                </div>
                <div class="config-group">
                    <label>File Operation</label>
                    <select id="wfNodeCfg_operation" class="dropdown">
                        <option value="copy" ${cfg.operation !== 'move' ? 'selected' : ''}>Copy to Folder</option>
                        <option value="move" ${cfg.operation === 'move' ? 'selected' : ''}>Move to Folder</option>
                    </select>
                </div>
            `;
        } else if (node.type === 'git_push') {
            dynamicFields = `
                <div class="config-group">
                    <label>GitHub / Repository URL</label>
                    <input type="text" id="wfNodeCfg_repo_url" class="text-input" value="${esc(cfg.repo_url || 'https://github.com/org/repo.git')}">
                </div>
                <div class="config-group">
                    <label>Target Branch</label>
                    <input type="text" id="wfNodeCfg_branch" class="text-input" value="${esc(cfg.branch || 'main')}">
                </div>
                <div class="config-group">
                    <label>Base Branch (for Pull Request)</label>
                    <input type="text" id="wfNodeCfg_base_branch" class="text-input" value="${esc(cfg.base_branch || 'main')}">
                </div>
                <label style="display:flex; align-items:center; gap:8px; font-size:13px; margin:6px 0;">
                    <input type="checkbox" id="wfNodeCfg_create_pr" ${cfg.create_pr ? 'checked' : ''}>
                    Automatically raise GitHub Pull Request (uses <code>gh</code> CLI or <code>GITHUB_TOKEN</code>)
                </label>
                <div class="config-group">
                    <label>Shell / Batch / PowerShell Script Command (supports <code>{file}</code>, <code>{filename}</code>, <code>{repo_url}</code>, <code>{branch}</code>)</label>
                    <textarea id="wfNodeCfg_script_command" class="instruction-area">${esc(cfg.script_command || 'git add "{file}" && git commit -m "Add {filename}" && git push origin {branch}')}</textarea>
                </div>
            `;
        } else if (node.type === 'email') {
            dynamicFields = `
                <div class="config-group">
                    <label>Recipient Email Address</label>
                    <input type="text" id="wfNodeCfg_recipient" class="text-input" value="${esc(cfg.recipient || 'developer@opusnexus.ai')}">
                </div>
                <div class="config-group">
                    <label>Email Subject (supports <code>{filename}</code>, <code>{workflow_name}</code>)</label>
                    <input type="text" id="wfNodeCfg_subject" class="text-input" value="${esc(cfg.subject || '[OpusNexus] Workflow Notification: {filename}')}">
                </div>
                <div class="config-group">
                    <label>Email Body (supports <code>{review_url}</code>, <code>{compile_status}</code>, <code>{saved_path}</code>)</label>
                    <textarea id="wfNodeCfg_body" class="instruction-area">${esc(cfg.body || '')}</textarea>
                </div>
                <label style="display:flex; align-items:center; gap:8px; font-size:13px; margin-top:6px;">
                    <input type="checkbox" id="wfNodeCfg_include_review_url" ${cfg.include_review_url ? 'checked' : ''}>
                    Include interactive Document Review &amp; Approval URL
                </label>
                <div style="margin-top:8px; padding-top:8px; border-top:1px solid #e6e9f2; display:flex; justify-content:flex-start;">
                    <button type="button" class="btn-secondary btn-sm" onclick="WorkflowManager.openOutboxModal('${esc(node.id)}')" style="display:inline-flex; align-items:center; gap:5px; font-size:12px;">
                        <span class="material-symbols-outlined" style="font-size:15px;">mail</span> View Email &amp; Review Link
                    </button>
                </div>
            `;
        } else if (node.type === 'human_review') {
            dynamicFields = `
                <div class="config-group">
                    <label style="display:flex; align-items:center; gap:8px; font-size:13px; cursor:pointer;">
                        <input type="checkbox" id="wfNodeCfg_auto_review" ${cfg.auto_review ? 'checked' : ''}>
                        <strong>Enable Auto-Review</strong> (AI automatically reviews &amp; approves/revises without waiting for user input)
                    </label>
                </div>
                <div class="config-group">
                    <label>Auto-Review Criteria / Instructions (Optional)</label>
                    <textarea id="wfNodeCfg_auto_review_instructions" class="instruction-area" placeholder="e.g. Verify all required sections, field mappings, and formatting are complete.">${esc(cfg.auto_review_instructions || '')}</textarea>
                </div>
                <div class="config-group">
                    <label>Reviewer Email Address (for Manual Review)</label>
                    <input type="text" id="wfNodeCfg_reviewer_email" class="text-input" value="${esc(cfg.reviewer_email || 'reviewer@opusnexus.ai')}">
                </div>
                <div class="config-group">
                    <label>Default Approved Server Folder</label>
                    <input type="text" id="wfNodeCfg_approved_folder" class="text-input" value="${esc(cfg.approved_folder || 'approved_documents')}">
                </div>
                <div style="margin-top:8px; padding-top:8px; border-top:1px solid #e6e9f2; display:flex; justify-content:flex-start;">
                    <button type="button" class="btn-secondary btn-sm" onclick="WorkflowManager.openOutboxModal('${esc(node.id)}')" style="display:inline-flex; align-items:center; gap:5px; font-size:12px;">
                        <span class="material-symbols-outlined" style="font-size:15px;">rate_review</span> View Email &amp; Review Link
                    </button>
                </div>
            `;
        }

        document.getElementById('wfNodeDialogTitle').innerText = `Configure Step: ${node.label}`;
        document.getElementById('wfNodeEditLabel').value = node.label || '';
        document.getElementById('wfNodeEditDesc').value = node.description || '';
        document.getElementById('wfNodeDynamicFields').innerHTML = dynamicFields;

        if (node.type === 'upload') {
            populateServerQuickPick('wfNodeServerQuickPick');
        }

        dlg.showModal();
    }

    async function populateServerQuickPick(selectId) {
        const sel = document.getElementById(selectId);
        if (!sel) return;
        let user = (typeof currentUsername !== 'undefined' && currentUsername && currentUsername !== 'undefined') ? currentUsername : '';
        if (!user) {
            try {
                const meRes = await fetch('/api/auth/me');
                if (meRes.ok) {
                    const meData = await meRes.json();
                    if (meData && meData.username) user = meData.username;
                }
            } catch (_) {}
        }
        if (!user) return;
        try {
            const res = await fetch(`/api/explorer?path=/${encodeURIComponent(user)}/`);
            if (!res.ok) return;
            const data = await res.json();
            const items = data.items || [];
            let opts = `<option value="">Browse Server Workspace (/${esc(user)}/)...</option>`;
            for (const it of items) {
                if (it.is_dir) {
                    opts += `<option value="${esc(it.name)}/">📁 ${esc(it.name)}/ (Folder)</option>`;
                    try {
                        const subRes = await fetch(`/api/explorer?path=/${encodeURIComponent(user)}/${encodeURIComponent(it.name)}`);
                        if (subRes.ok) {
                            const subData = await subRes.json();
                            (subData.items || []).filter(x => !x.is_dir).slice(0, 20).forEach(subFile => {
                                opts += `<option value="${esc(it.name)}/${esc(subFile.name)}">   📄 ${esc(it.name)}/${esc(subFile.name)}</option>`;
                            });
                        }
                    } catch (_) {}
                } else {
                    opts += `<option value="${esc(it.name)}">📄 ${esc(it.name)}</option>`;
                }
            }
            sel.innerHTML = opts;
        } catch (e) {
            console.error('Failed to populate server quick pick:', e);
        }
    }

    function clearStepAttachedFiles() {
        if (!currentWorkflow || !selectedNodeId) return;
        const node = (currentWorkflow.config.nodes || []).find(n => n.id === selectedNodeId);
        if (node && node.config) {
            delete node.config.source_files;
        }
        const box = document.getElementById('wfNodeAttachedFilesBox');
        if (box) box.style.display = 'none';
        const fileInp = document.getElementById('wfNodeCfg_local_files');
        if (fileInp) fileInp.value = '';
        renderFlowchart();
    }

    async function saveNodeInspectorChanges() {
        if (!currentWorkflow || !selectedNodeId) return;
        const node = (currentWorkflow.config.nodes || []).find(n => n.id === selectedNodeId);
        if (!node) return;

        node.label = document.getElementById('wfNodeEditLabel').value.trim() || node.label;
        node.description = document.getElementById('wfNodeEditDesc').value.trim();
        node.config = node.config || {};

        const readVal = (id) => {
            const el = document.getElementById(id);
            if (!el) return undefined;
            if (el.type === 'checkbox') return el.checked;
            if (el.type === 'number') return Number(el.value || 3);
            return el.value.trim();
        };

        ['server_folder', 'source_path', 'file_filter', 'engine', 'artefact', 'output_type', 'input_from', 'rag_collections', 'instructions',
         'export_folder', 'auto_download', 'condition_type', 'expected', 'criteria',
         'os_type', 'script_command', 'max_retries', 'target_folder', 'operation',
         'repo_url', 'branch', 'base_branch', 'create_pr', 'recipient', 'subject', 'body', 'include_review_url',
         'reviewer_email', 'approved_folder', 'auto_review', 'auto_review_instructions'].forEach(k => {
            const v = readVal(`wfNodeCfg_${k}`);
            if (v !== undefined) node.config[k] = v;
        });

        const localFilesInput = document.getElementById('wfNodeCfg_local_files');
        if (localFilesInput && localFilesInput.files && localFilesInput.files.length > 0) {
            const attached = [];
            for (let i = 0; i < localFilesInput.files.length; i++) {
                const f = localFilesInput.files[i];
                const txt = await f.text();
                attached.push({ name: f.name, content: txt });
            }
            node.config.source_files = attached;
        }

        renderFlowchart();
        await saveCurrentWorkflow({ bannerText: 'Step settings auto-saved!' });
    }

    // -----------------------------------------------------------------------
    // Execute Workflow Modal & Live Run Trace
    // -----------------------------------------------------------------------

    async function runWorkflowImmediately() {
        if (!currentWorkflow) {
            alert('Please select or create a workflow first.');
            return;
        }
        if (canWriteWorkflow()) {
            const saved = await saveCurrentWorkflow({ silent: true, bannerText: 'Auto-saved before run!' });
            if (!saved && !currentWorkflow.id) return;
        }
        if (!currentWorkflow.id) {
            alert('Unable to save workflow before running.');
            return;
        }
        try {
            const res = await fetch(`/api/workflows/${currentWorkflow.id}/run`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ async_run: true })
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                alert(data.error || 'Workflow execution failed.');
                return;
            }
            activeRun = data.run;
            await loadRuns(runsScope === 'current' ? currentWorkflow.id : null);
            renderFlowchart();
            renderActiveRunDetails();

            if (activeRun && activeRun.status === 'Running') {
                startRunPolling(activeRun.run_uid);
            } else if (activeRun && activeRun.status === 'Completed' && activeRun.context && activeRun.context.auto_download) {
                window.location.href = activeRun.download_url;
            }
        } catch (e) {
            alert('Workflow execution error: ' + e.message);
        }
    }

    async function openRunModal() {
        if (!currentWorkflow) {
            alert('Please select or create a workflow first.');
            return;
        }
        if (canWriteWorkflow()) {
            const saved = await saveCurrentWorkflow({ silent: true, bannerText: 'Auto-saved!' });
            if (!saved && !currentWorkflow.id) return;
        }
        if (!currentWorkflow.id) {
            alert('Unable to save workflow before running.');
            return;
        }
        const dlg = document.getElementById('wfRunDialog');
        if (!dlg) return;

        document.getElementById('wfRunDialogTitle').innerText = `Run Workflow: ${currentWorkflow.name}`;
        const formats = (window.appData && Array.isArray(window.appData.formats))
            ? window.appData.formats.map(f => f.name)
            : ['L3 Java', 'L3 Python', 'InfoBasic', 'BRD', 'FSD', 'Review only'];

        const convertNode = (currentWorkflow.config.nodes || []).find(n => n.type === 'convert');
        const defaultArt = (convertNode && convertNode.config && convertNode.config.artefact) || '';

        const artSelect = document.getElementById('wfRunArtefactOverride');
        if (artSelect) {
            artSelect.innerHTML = `<option value="">Use Workflow Step Default (${esc(defaultArt || 'Auto')})</option>`
                + formats.map(fn => `<option value="${esc(fn)}">${esc(fn)}</option>`).join('');
        }
        dlg.showModal();
    }

    function stopRunPolling() {
        if (runPollTimer) {
            clearInterval(runPollTimer);
            runPollTimer = null;
        }
    }

    function startRunPolling(runUid) {
        stopRunPolling();
        runPollTimer = setInterval(async () => {
            try {
                const res = await fetch(`/api/workflows/runs/${encodeURIComponent(runUid)}`);
                if (!res.ok) return;
                const updated = await res.json();
                activeRun = updated;
                renderFlowchart();
                renderActiveRunDetails();

                const nodeLogDlg = document.getElementById('wfNodeLogDialog');
                if (nodeLogDlg && nodeLogDlg.open && inspectedLogNodeId) {
                    renderNodeLogModalContent(inspectedLogNodeId);
                }

                if (updated.status !== 'Running') {
                    stopRunPolling();
                    await loadRuns(runsScope === 'current' && currentWorkflow ? currentWorkflow.id : null);
                    renderFlowchart();
                    renderActiveRunDetails();
                    if (updated.status === 'Completed' && updated.context && updated.context.auto_download) {
                        window.location.href = updated.download_url;
                    }
                }
            } catch (e) {
                console.error('Live run poll error:', e);
            }
        }, 350);
    }

    async function executeCurrentWorkflow() {
        if (!currentWorkflow) return;
        if (canWriteWorkflow()) {
            const saved = await saveCurrentWorkflow({ silent: true });
            if (!saved && !currentWorkflow.id) return;
        }
        if (!currentWorkflow.id) return;
        const runBtn = document.getElementById('wfConfirmRunBtn');
        const fileInput = document.getElementById('wfRunFileInput');
        const serverPathInput = document.getElementById('wfRunServerPath');
        const inlineCodeInput = document.getElementById('wfRunInlineCode');
        const artOverride = document.getElementById('wfRunArtefactOverride');
        const emailOverride = document.getElementById('wfRunEmailOverride');

        if (runBtn) {
            runBtn.disabled = true;
            runBtn.innerText = 'Starting...';
        }

        try {
            const uploadedFiles = [];
            if (fileInput && fileInput.files && fileInput.files.length > 0) {
                for (let i = 0; i < fileInput.files.length; i++) {
                    const f = fileInput.files[i];
                    const text = await f.text();
                    uploadedFiles.push({ name: f.name, content: text });
                }
            }

            const payload = {
                async_run: true,
                input_files: uploadedFiles,
                input_file_path: serverPathInput ? serverPathInput.value.trim() : '',
                code: inlineCodeInput ? inlineCodeInput.value : '',
                source_name: uploadedFiles.length ? uploadedFiles[0].name : (serverPathInput && serverPathInput.value ? serverPathInput.value.split('/').pop() : 'workflow_input.txt'),
                artefact: artOverride ? artOverride.value : '',
                recipient: emailOverride ? emailOverride.value.trim() : ''
            };

            // Close the popup dialog immediately so the user can watch the flowchart execute live
            const dlg = document.getElementById('wfRunDialog');
            if (dlg && dlg.open) dlg.close();

            const res = await fetch(`/api/workflows/${currentWorkflow.id}/run`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                alert(data.error || 'Workflow execution failed.');
                return;
            }

            activeRun = data.run;
            await loadRuns(currentWorkflow.id);
            renderFlowchart();
            renderActiveRunDetails();

            if (activeRun && activeRun.status === 'Running') {
                startRunPolling(activeRun.run_uid);
            } else if (activeRun && activeRun.status === 'Completed' && activeRun.context && activeRun.context.auto_download) {
                window.location.href = activeRun.download_url;
            }
        } catch (e) {
            alert('Error running workflow: ' + e.message);
        } finally {
            if (runBtn) {
                runBtn.disabled = false;
                runBtn.innerText = 'Start Workflow Execution';
            }
        }
    }

    async function loadRuns(wfId = null) {
        try {
            const url = wfId ? `/api/workflows/runs?workflow_id=${wfId}` : '/api/workflows/runs';
            const res = await fetch(url);
            if (!res.ok) return;
            workflowRuns = await res.json();
            renderRunsList();
            if (!activeRun && workflowRuns.length > 0) {
                activeRun = workflowRuns[0];
                renderFlowchart();
                renderActiveRunDetails();
            }
        } catch (e) {
            console.error('Failed to load workflow runs:', e);
        }
    }

    async function selectRun(runUid) {
        try {
            const res = await fetch(`/api/workflows/runs/${encodeURIComponent(runUid)}`);
            if (!res.ok) return;
            activeRun = await res.json();
            renderRunsList();
            renderFlowchart();
            renderActiveRunDetails();
        } catch (e) {
            console.error('Error loading run detail:', e);
        }
    }

    function renderRunsList() {
        const el = document.getElementById('wfRunsHistoryList');
        if (!el) return;
        if (!workflowRuns.length) {
            el.innerHTML = `<div style="font-size:12px; color:#74777f; padding:10px;">No executions recorded yet. Click "Run Workflow" to start.</div>`;
            return;
        }
        el.innerHTML = workflowRuns.slice(0, 50).map(r => {
            const isSel = activeRun && activeRun.run_uid === r.run_uid;
            const badgeBg = r.status === 'Completed' ? '#d4edda' : (r.status === 'WaitingApproval' ? '#fff3cd' : (r.status === 'Failed' ? '#f8d7da' : '#cce5ff'));
            const badgeFg = r.status === 'Completed' ? '#155724' : (r.status === 'WaitingApproval' ? '#856404' : (r.status === 'Failed' ? '#721c24' : '#004085'));
            const elapsedStr = r.total_elapsed_display || (r.context && r.context.total_elapsed_display) || '';
            const titleLabel = (r.context && r.context.filename) ? r.context.filename : r.run_uid;
            return `
                <div class="wf-run-item ${isSel ? 'active' : ''}" onclick="WorkflowManager.selectRun('${esc(r.run_uid)}')">
                    <div style="display:flex; justify-content:space-between; align-items:center; gap:6px;">
                        <span style="font-weight:700; font-size:12px; color:#1a1c1e; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${esc(titleLabel)}">${esc(titleLabel)}</span>
                        <span style="display:inline-flex; align-items:center; gap:4px; flex-shrink:0;">
                            ${elapsedStr ? `<span class="badge" style="background:#e8f0fe; color:#006494; font-size:9.5px;">⏱ ${esc(elapsedStr)}</span>` : ''}
                            <span class="badge" style="background:${badgeBg}; color:${badgeFg}; font-size:10px;">${esc(r.status)}</span>
                        </span>
                    </div>
                    <div style="font-size:10.5px; color:#006494; font-weight:600; margin-top:2px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${esc(r.workflow_name || '')}</div>
                    <div style="font-size:11px; color:#5f6368; margin-top:2px; display:flex; justify-content:space-between;">
                        <span>Via ${esc(r.trigger_source)}</span>
                        <span>${esc(r.started_at)}</span>
                    </div>
                </div>
            `;
        }).join('');
    }

    function renderActiveRunDetails() {
        const container = document.getElementById('wfActiveRunTrace');
        const btnAll = document.getElementById('wfFullLogFilterAll');
        const btnErr = document.getElementById('wfFullLogFilterErr');
        if (btnAll) {
            btnAll.style.background = fullLogFilter === 'all' ? '#e8f0fe' : '';
            btnAll.style.borderColor = fullLogFilter === 'all' ? '#006494' : '';
        }
        if (btnErr) {
            btnErr.style.background = fullLogFilter === 'errors' ? '#fff3cd' : '';
            btnErr.style.borderColor = fullLogFilter === 'errors' ? '#d97706' : '';
        }
        if (!container) return;
        if (!activeRun) {
            container.innerHTML = `<div style="font-size:12px; color:#64748b; padding:24px; text-align:center; background:#f8fafc; border-radius:8px; border:1px solid #e2e8f0;">No workflow execution selected. Run a workflow or select a recorded run on the left to inspect its step trace, artefacts, and full logs.</div>`;
            return;
        }
        const ctx = activeRun.context || {};
        const allLogs = Array.isArray(activeRun.logs) ? activeRun.logs : [];
        const filteredLogs = fullLogFilter === 'errors'
            ? allLogs.filter(lg => lg.status === 'Failed' || lg.status === 'Warning' || lg.stderr)
            : allLogs;

        let actionsBar = `
            <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
                <a href="${esc(activeRun.download_url)}" class="btn-secondary btn-sm" style="text-decoration:none; display:inline-flex; align-items:center; gap:4px; font-size:11.5px; padding:5px 10px;">
                    <span class="material-symbols-outlined" style="font-size:15px;">download</span> Download Artefact
                </a>
        `;
        if (activeRun.review_url && (activeRun.status === 'WaitingApproval' || ctx.artefact_kind === 'document')) {
            actionsBar += `
                <a href="#" onclick="event.preventDefault(); WorkflowManager.openReviewModal('${esc(activeRun.review_url)}');" class="btn-primary btn-sm" style="text-decoration:none; display:inline-flex; align-items:center; gap:4px; font-size:11.5px; padding:5px 10px; background:#ef6c00;">
                    <span class="material-symbols-outlined" style="font-size:15px;">rate_review</span> Open Document Review Page
                </a>
            `;
        }
        actionsBar += `</div>`;

        const totalElapsed = activeRun.total_elapsed_display || ctx.total_elapsed_display || 'In progress';
        const headerSummary = `
            <div style="background:#0f172a; color:#e2e8f0; border-radius:8px; padding:12px 16px; font-family:monospace; font-size:12px; display:flex; flex-direction:column; gap:5px;">
                <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                    <span style="font-weight:700; color:#38bdf8; font-size:13px;">WORKFLOW RUN: ${esc(activeRun.run_uid)} (${esc(activeRun.workflow_name || '')})</span>
                    <span class="badge" style="background:${activeRun.status === 'Completed' ? '#166534' : (activeRun.status === 'Running' ? '#0284c7' : (activeRun.status === 'Failed' ? '#991b1b' : '#b45309'))}; color:#fff; font-size:11px;">
                        ${activeRun.status === 'Running' ? '⟳ RUNNING LIVE' : esc(activeRun.status)}
                    </span>
                </div>
                <div style="display:flex; flex-wrap:wrap; gap:16px; color:#94a3b8; font-size:11.5px;">
                    <span><strong>Started:</strong> ${esc(activeRun.started_at || 'N/A')}</span>
                    <span><strong>Ended:</strong> ${esc(activeRun.completed_at || (activeRun.status === 'WaitingApproval' ? 'Paused (Awaiting Review)' : (activeRun.status === 'Running' ? 'Running...' : 'N/A')))}</span>
                    <span><strong>Total Elapsed:</strong> <span style="color:#4ade80;">${esc(totalElapsed)}</span></span>
                    <span><strong>Steps Logged:</strong> ${allLogs.length}</span>
                </div>
                <div style="display:flex; flex-wrap:wrap; gap:16px; color:#cbd5e1; font-size:11.5px;">
                    <span><strong>Saved Server Path:</strong> <code>${esc(ctx.saved_path || ctx.current_file_rel || 'N/A')}</code></span>
                    ${ctx.compile_status ? `<span><strong>Compile:</strong> <code>${esc(ctx.compile_status)}</code></span>` : ''}
                </div>
            </div>
        `;

        if (!filteredLogs.length) {
            container.innerHTML = `
                ${actionsBar}
                ${headerSummary}
                <div style="padding:20px; text-align:center; color:#64748b; background:#f8fafc; border-radius:8px; border:1px solid #e2e8f0;">
                    ${fullLogFilter === 'errors' ? 'No errors or warnings recorded in this workflow execution.' : 'Waiting for step logs...'}
                </div>
            `;
            return;
        }

        const stepsHtml = filteredLogs.map((lg, idx) => {
            const isRun = (lg.status === 'Running');
            const isErr = (lg.status === 'Failed' || lg.status === 'Warning');
            const borderCol = isRun ? '#0284c7' : (lg.status === 'Completed' ? '#1b7e3c' : (lg.status === 'WaitingApproval' ? '#d97706' : (lg.status === 'Warning' ? '#e65100' : '#ba1a1a')));
            const startStr = lg.start_time || lg.started_at || lg.timestamp || 'N/A';
            const endStr = isRun ? 'Running...' : (lg.end_time || lg.ended_at || lg.timestamp || 'N/A');
            const elapsedStr = isRun ? 'Running...' : (lg.elapsed_display || (lg.elapsed_ms !== undefined ? `${lg.elapsed_ms} ms` : '0 ms'));
            return `
                <div style="border:1px solid #e2e8f0; border-left:4px solid ${borderCol}; border-radius:6px; padding:10px 14px; background:${isErr ? '#fffafa' : '#ffffff'};">
                    <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
                        <div onclick="WorkflowManager.openNodeLogModal('${esc(lg.node_id)}')" title="Click to inspect step details & settings" style="cursor:pointer; font-weight:700; font-size:12.5px; color:#0f172a; display:flex; align-items:center; gap:6px;">
                            <span style="color:#64748b; font-family:monospace;">[${idx + 1}]</span>
                            <span>${esc(lg.node_label)}</span>
                            <code style="font-size:10.5px; color:#64748b; background:#f1f5f9; padding:1px 5px; border-radius:4px;">${esc(lg.node_id)}</code>
                            ${lg.iteration ? `<span class="badge" style="background:#ede7f6; color:#4527a0; font-size:10px;">Loop #${lg.iteration}</span>` : ''}
                        </div>
                        <div style="display:flex; align-items:center; gap:8px; font-family:monospace; font-size:11px;">
                            <span style="color:#475569;">${esc(startStr)} → ${esc(endStr)}</span>
                            <span class="badge" style="background:#e8f4fa; color:#006494; font-size:10.5px;">${isRun ? '<span class="wf-spinner"></span> ' : '⏱ '}${esc(elapsedStr)}</span>
                            <span class="badge" style="background:${isErr ? '#fee2e2' : (isRun ? '#e0f2fe' : '#dcfce7')}; color:${isErr ? '#991b1b' : (isRun ? '#0369a1' : '#166534')}; font-size:10.5px;">
                                ${isRun ? '<span class="wf-spinner"></span> ' : ''}${esc(lg.status)}
                            </span>
                        </div>
                    </div>
                    <div style="font-size:12px; color:#1e293b; margin-top:6px; white-space:pre-wrap; word-break:break-word;">${esc(lg.details || '')}</div>
                    ${lg.command ? `<pre style="margin:6px 0 0 0; background:#0f172a; color:#38bdf8; padding:6px 10px; border-radius:4px; font-size:11px; overflow-x:auto;">$ ${esc(lg.command)}</pre>` : ''}
                    ${lg.stderr ? `<pre style="margin:6px 0 0 0; background:#2a0a0a; color:#fecaca; padding:8px 10px; border-radius:4px; font-size:11px; overflow-x:auto; white-space:pre-wrap;">STDERR:\n${esc(lg.stderr)}</pre>` : ''}
                    ${lg.stdout ? `<pre style="margin:6px 0 0 0; background:#0f172a; color:#e2e8f0; padding:8px 10px; border-radius:4px; font-size:11px; overflow-x:auto; white-space:pre-wrap;">STDOUT:\n${esc(lg.stdout)}</pre>` : ''}
                    ${lg.output_preview ? `<details style="margin-top:6px;"><summary style="cursor:pointer; font-size:11px; color:#006494; font-weight:600;">Generated Output Preview</summary><pre style="margin:6px 0 0 0; background:#f8fafc; border:1px solid #e2e8f0; color:#1e293b; padding:8px 10px; border-radius:4px; font-size:11px; max-height:220px; overflow:auto; white-space:pre-wrap;">${esc(lg.output_preview)}</pre></details>` : ''}
                </div>
            `;
        }).join('');

        container.innerHTML = `
            ${actionsBar}
            ${headerSummary}
            <div style="display:flex; flex-direction:column; gap:8px;">${stepsHtml}</div>
        `;
    }

    // -----------------------------------------------------------------------
    // Unified Runs & Execution Logs Modal + Clear All Logs & Runs
    // -----------------------------------------------------------------------

    async function openRunsModal() {
        const dlg = document.getElementById('wfRunsModal');
        if (!dlg) return;
        const scopeSel = document.getElementById('wfRunsScopeSelect');
        if (scopeSel) scopeSel.value = runsScope;
        await loadRuns(runsScope === 'current' && currentWorkflow ? currentWorkflow.id : null);
        if (activeRun && !workflowRuns.some(r => r.run_uid === activeRun.run_uid)) {
            activeRun = workflowRuns[0] || null;
        }
        if (activeRun && activeRun.run_uid && !Array.isArray(activeRun.logs)) {
            await selectRun(activeRun.run_uid);
        } else {
            renderRunsList();
            renderActiveRunDetails();
        }
        if (!dlg.open) dlg.showModal();
    }

    async function refreshRunsModal() {
        await loadRuns(runsScope === 'current' && currentWorkflow ? currentWorkflow.id : null);
        if (activeRun && activeRun.run_uid) {
            await selectRun(activeRun.run_uid);
        } else {
            renderRunsList();
            renderActiveRunDetails();
        }
    }

    async function openOutboxModal(nodeId = null) {
        const dlg = document.getElementById('wfOutboxDialog');
        if (!dlg) return;
        const listEl = document.getElementById('wfOutboxList');
        listEl.innerHTML = 'Loading workflow email notifications &amp; review links...';
        if (!dlg.open) dlg.showModal();

        let nodeSummaryHtml = '';
        if (nodeId && currentWorkflow && currentWorkflow.config) {
            const node = (currentWorkflow.config.nodes || []).find(n => n.id === nodeId);
            if (node) {
                const cfg = node.config || {};
                const targetEmail = node.type === 'human_review'
                    ? (cfg.reviewer_email || 'reviewer@opusnexus.ai')
                    : (cfg.recipient || 'developer@opusnexus.ai');
                const reviewUrl = activeRun && activeRun.review_url ? activeRun.review_url : '';
                nodeSummaryHtml = `
                    <div style="border:1px solid #cde0f5; background:#f0f7ff; border-radius:8px; padding:12px; margin-bottom:14px; font-size:12.5px;">
                        <div style="font-weight:700; color:#004b70; margin-bottom:4px;">Step: ${esc(node.label)}</div>
                        <div><strong>Configured Email:</strong> <code>${esc(targetEmail)}</code></div>
                        ${node.type === 'email' && cfg.subject ? `<div style="margin-top:3px;"><strong>Subject Template:</strong> <code>${esc(cfg.subject)}</code></div>` : ''}
                        ${reviewUrl ? `<div style="margin-top:8px;"><a href="${esc(reviewUrl)}" target="_blank" class="btn-primary btn-sm" style="display:inline-flex; align-items:center; gap:4px; text-decoration:none; font-size:11.5px; padding:5px 10px;"><span class="material-symbols-outlined" style="font-size:15px;">open_in_new</span> Open Active Run Review Link</a></div>` : `<div style="margin-top:4px; color:#5f6368; font-size:11.5px;">Run this workflow to generate a live Document Review Link and dispatched email record.</div>`}
                    </div>
                `;
            }
        }

        try {
            const res = await fetch('/api/workflows/outbox');
            const msgs = await res.json();
            if (!Array.isArray(msgs) || !msgs.length) {
                listEl.innerHTML = nodeSummaryHtml + `<div style="padding:16px; color:#666; text-align:center;">No workflow emails have been dispatched yet.</div>`;
                return;
            }
            const wfName = currentWorkflow && currentWorkflow.name ? currentWorkflow.name.toLowerCase() : '';
            const matching = wfName ? msgs.filter(m => (m.subject || '').toLowerCase().includes(wfName) || (m.body || '').toLowerCase().includes(wfName)) : msgs;
            const displayMsgs = matching.length ? matching : msgs;
            listEl.innerHTML = nodeSummaryHtml + displayMsgs.map(m => `
                <div style="border:1px solid #d8dce6; border-radius:8px; padding:12px; margin-bottom:10px; background:#fafbfd;">
                    <div style="display:flex; justify-content:space-between; font-size:12px; color:#555; margin-bottom:4px;">
                        <span><strong>To:</strong> ${esc(m.to)}</span>
                        <span>${esc(m.timestamp)} (${esc(m.delivery)})</span>
                    </div>
                    <div style="font-weight:700; font-size:13px; color:#006494; margin-bottom:6px;">${esc(m.subject)}</div>
                    <pre style="margin:0; font-family:inherit; font-size:12px; white-space:pre-wrap; color:#333;">${esc(m.body)}</pre>
                    ${m.review_url ? `<div style="margin-top:8px;"><a href="#" onclick="event.preventDefault(); WorkflowManager.openReviewModal('${esc(m.review_url)}');" class="btn-primary btn-sm" style="display:inline-flex; align-items:center; gap:4px; text-decoration:none; font-size:11.5px; padding:5px 10px;"><span class="material-symbols-outlined" style="font-size:15px;">rate_review</span> Open Document Review</a></div>` : ''}
                </div>
            `).join('');
        } catch (e) {
            listEl.innerHTML = nodeSummaryHtml + `<div style="color:#ba1a1a;">Error loading emails: ${esc(e.message)}</div>`;
        }
    }

    function openSamplePromptsWindow() {
        window.open('/workflow_prompts.html', 'wfSamplePrompts', 'width=980,height=760,scrollbars=yes,resizable=yes');
    }

    if (!window._wfSamplePromptListenerBound) {
        window._wfSamplePromptListenerBound = true;
        window.addEventListener('message', (evt) => {
            if (evt.origin !== window.location.origin) return;
            if (!evt.data || evt.data.type !== 'opusnexus_use_prompt') return;
            const inp = document.getElementById('wfMetaPromptInput');
            if (inp) {
                inp.value = evt.data.prompt || '';
                const body = document.getElementById('wfMetaPromptBody');
                if (body && body.style.display === 'none') {
                    toggleMetaPromptDock();
                }
                inp.focus();
            }
        });
    }

    async function clearAllWorkflowRunsAndLogs() {
        if (!canWriteWorkflow()) return alert('Permission Denied: You do not have permission to clear workflow runs.');
        if (!confirm('Clear ALL workflow execution logs, timers, and previous recorded runs?')) return;
        stopRunPolling();
        try {
            const res = await fetch('/api/workflows/runs/clear', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({})
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                alert(data.error || 'Failed to clear workflow logs and runs.');
                return;
            }
            activeRun = null;
            workflowRuns = [];
            renderRunsList();
            renderFlowchart();
            renderActiveRunDetails();
            if (typeof updateDiskSpace === 'function') updateDiskSpace();
        } catch (e) {
            alert('Network error: ' + e.message);
        }
    }

    async function resetWorkflowLogsAndTimers() {
        return clearAllWorkflowRunsAndLogs();
    }

    function openReviewModal(reviewUrl) {
        if (!reviewUrl) return;
        const outboxDlg = document.getElementById('wfOutboxDialog');
        if (outboxDlg && outboxDlg.open) outboxDlg.close();
        const dlg = document.getElementById('wfReviewModal');
        const iframe = document.getElementById('wfReviewIframe');
        if (!dlg || !iframe) {
            window.open(reviewUrl, '_blank');
            return;
        }
        iframe.src = reviewUrl;
        if (!dlg.dataset.closeHooked) {
            dlg.dataset.closeHooked = '1';
            dlg.addEventListener('close', async () => {
                iframe.src = 'about:blank';
                if (currentWorkflow && currentWorkflow.id) {
                    await loadRuns(currentWorkflow.id);
                    renderFlowchart();
                    renderActiveRunDetails();
                }
            });
            window.addEventListener('message', async (evt) => {
                if (evt.origin !== window.location.origin) return;
                if (!evt.data || evt.data.type !== 'opusnexus_review_resumed') return;
                if (dlg.open) dlg.close();
                if (evt.data.run) {
                    activeRun = evt.data.run;
                    renderFlowchart();
                    renderActiveRunDetails();
                    if (activeRun.status === 'Running' && activeRun.run_uid) {
                        startRunPolling(activeRun.run_uid);
                    } else if (activeRun.status === 'Completed' && activeRun.context && activeRun.context.auto_download) {
                        window.location.href = activeRun.download_url;
                    }
                }
            });
        }
        dlg.showModal();
    }

    return {
        init,
        loadWorkflows,
        filterWorkflows,
        selectWorkflow,
        createNewWorkflow,
        applyPresetPrompt,
        generateFromMetaPrompt,
        saveCurrentWorkflow,
        deleteCurrentWorkflow,
        deleteWorkflowById,
        renameWorkflowById,
        togglePinWorkflow,
        openTagDialog,
        selectTagColor,
        selectTagIcon,
        saveWorkflowTag,
        toggleMetaPromptDock,
        startNodeDrag,
        resetNodePositions,
        handleNodeClick,
        openNodeLogModal,
        openFullLogModal,
        setFullLogFilter,
        setRunsScope,
        copyFullLog,
        downloadFullLog,
        openNodeInspector,
        clearStepAttachedFiles,
        openRunModal,
        runWorkflowImmediately,
        executeCurrentWorkflow,
        openRunsModal,
        refreshRunsModal,
        selectRun,
        adjustZoom,
        openOutboxModal,
        openReviewModal,
        clearAllWorkflowRunsAndLogs,
        resetWorkflowLogsAndTimers,
        openSamplePromptsWindow
    };
})();

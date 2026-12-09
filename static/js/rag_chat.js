/**
 * OpusNexus AI - Dashboard RAG Chat & Chat History Manager
 * Supports text + clipboard image paste, resizable history sidebar,
 * multi-select RAG collections, RAG-only vs RAG+Web switch,
 * export, copy request/response, like feedback, and per-user history.
 */
window.RagChat = (() => {
    const MODULE_NAME = 'rag_chat';

    const TAG_COLORS = [
        '#006494', '#1a73e8', '#0d9488', '#16a34a', '#ca8a04',
        '#ea580c', '#dc2626', '#db2777', '#9333ea', '#4f46e5', '#475569'
    ];

    const TAG_ICONS = [
        'forum', 'auto_awesome', 'bolt', 'code', 'description',
        'database', 'lightbulb', 'bug_report', 'security', 'travel_explore',
        'star', 'bookmark', 'rocket_launch', 'psychology', 'account_balance', 'terminal'
    ];

    let initialized = false;
    let chats = [];
    let currentChatId = null;
    let currentMessages = [];
    let pendingImages = []; // [{ mime_type, data_b64, name }]
    let includeWeb = false;
    let webSearchAllowedByAdmin = true;
    let searchQuery = '';
    let isSending = false;
    let availableCollections = [];
    let selectedCollections = []; // empty = all collections
    let availableModels = [];

    // Tag & Description edit dialog state
    let editingChatId = null;
    let editTagColor = '#006494';
    let editTagIcon = 'forum';

    function esc(str) {
        return String(str || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function renderMarkdownLite(text) {
        if (!text) return '';
        const codeBlocks = [];
        let processed = String(text).replace(/```(\w*)\n([\s\S]*?)```/g, (_, lang, code) => {
            const idx = codeBlocks.length;
            codeBlocks.push(
                `<pre style="background:#0f172a; color:#e2e8f0; padding:10px 12px; border-radius:8px; overflow-x:auto; font-size:12px; margin:8px 0;"><code>${esc(code)}</code></pre>`
            );
            return `@@CODEBLOCK_${idx}@@`;
        });

        processed = esc(processed);
        processed = processed.replace(/`([^`]+)`/g, '<code style="background:#eef2f7; padding:1px 5px; border-radius:4px; font-size:12px;">$1</code>');
        processed = processed.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
        processed = processed.replace(/\*([^*]+)\*/g, '<em>$1</em>');
        processed = processed.replace(/^### (.+)$/gm, '<h4 style="margin:10px 0 4px; font-size:13.5px; color:#0f172a;">$1</h4>');
        processed = processed.replace(/^## (.+)$/gm, '<h3 style="margin:12px 0 6px; font-size:14.5px; color:#0f172a;">$1</h3>');
        processed = processed.replace(/^# (.+)$/gm, '<h3 style="margin:12px 0 6px; font-size:15.5px; color:#0f172a;">$1</h3>');
        processed = processed.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer" style="color:#006494; text-decoration:underline;">$1</a>');
        processed = processed.replace(/\n/g, '<br>');

        codeBlocks.forEach((html, idx) => {
            processed = processed.replace(`@@CODEBLOCK_${idx}@@`, html);
        });
        return processed;
    }

    async function init() {
        setupLeftPanelResizer();
        if (!initialized) {
            initialized = true;
            bindComposerEvents();
            document.addEventListener('click', (e) => {
                const dd = document.getElementById('ragChatCollectionDropdown');
                const menu = document.getElementById('ragChatCollectionMenu');
                if (dd && menu && !dd.contains(e.target)) {
                    menu.style.display = 'none';
                }
            });
        }
        await Promise.all([
            loadChatSettings(),
            loadCollectionsAndModels(),
            loadHistory()
        ]);
        renderCurrentChat();
    }

    function setupLeftPanelResizer() {
        const leftCol = document.getElementById('ragChatLeftCol');
        const resizer = document.getElementById('ragChatLeftColResizer');
        if (!leftCol || !resizer) return;

        const savedW = parseInt(localStorage.getItem('rag_chat_left_col_width') || '', 10);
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
                localStorage.setItem('rag_chat_left_col_width', String(finalW));
                window.removeEventListener('mousemove', onMouseMove);
                window.removeEventListener('mouseup', onMouseUp);
            }

            window.addEventListener('mousemove', onMouseMove);
            window.addEventListener('mouseup', onMouseUp);
        });
    }

    async function loadChatSettings() {
        try {
            const res = await fetch('/api/chat_settings');
            if (!res.ok) return;
            const cfg = await res.json();
            webSearchAllowedByAdmin = cfg.chat_allow_web_search !== false;
            if (!webSearchAllowedByAdmin) {
                includeWeb = false;
            }
            updateSourceToggleUI();
        } catch (e) {
            console.warn('Failed to load chat settings', e);
        }
    }

    async function loadCollectionsAndModels() {
        try {
            const [colRes, cfgRes] = await Promise.all([
                fetch('/api/rag/collections').catch(() => null),
                fetch('/api/config').catch(() => null)
            ]);
            if (colRes && colRes.ok) {
                const colData = await colRes.json();
                availableCollections = Array.isArray(colData) ? colData : (colData.collections || []);
                // Keep only still-existing slugs in selectedCollections
                selectedCollections = selectedCollections.filter(s => availableCollections.some(c => c.slug === s));
                renderCollectionMenu();
            }
            if (cfgRes && cfgRes.ok) {
                const cfg = await cfgRes.json();
                availableModels = (cfg.models || []).filter(m => m.enabled !== false);
                const modSel = document.getElementById('ragChatModelSelect');
                if (modSel) {
                    const prev = modSel.value;
                    modSel.innerHTML = availableModels.map(m =>
                        `<option value="${esc(m.name)}" ${m.is_default ? 'selected' : ''}>${esc(m.name)}</option>`
                    ).join('');
                    if (prev) modSel.value = prev;
                }
            }
        } catch (e) {
            console.warn('Failed to load collections/models', e);
        }
    }

    function toggleCollectionMenu(e) {
        if (e) e.stopPropagation();
        const menu = document.getElementById('ragChatCollectionMenu');
        if (!menu) return;
        const isOpen = menu.style.display === 'block';
        menu.style.display = isOpen ? 'none' : 'block';
        if (!isOpen) renderCollectionMenu();
    }

    function toggleCollectionSlug(slug) {
        const idx = selectedCollections.indexOf(slug);
        if (idx === -1) {
            selectedCollections.push(slug);
        } else {
            selectedCollections.splice(idx, 1);
        }
        renderCollectionMenu();
    }

    function selectAllCollections() {
        selectedCollections = [];
        renderCollectionMenu();
    }

    function renderCollectionMenu() {
        const labelEl = document.getElementById('ragChatCollectionBtnLabel');
        const menuEl = document.getElementById('ragChatCollectionMenu');
        if (labelEl) {
            if (!selectedCollections.length) {
                labelEl.textContent = `All RAG Collections (${availableCollections.length})`;
            } else if (selectedCollections.length === 1) {
                const found = availableCollections.find(c => c.slug === selectedCollections[0]);
                labelEl.textContent = found ? found.name : '1 Collection';
            } else {
                labelEl.textContent = `${selectedCollections.length} Collections Selected`;
            }
        }
        if (!menuEl) return;

        const allSelected = selectedCollections.length === 0;
        let html = `
            <div style="display:flex; justify-content:space-between; align-items:center; padding:4px 6px 8px; border-bottom:1px solid #e2e8f0; margin-bottom:6px;">
                <span style="font-size:11.5px; font-weight:700; color:#334155;">Select RAG Collections</span>
                <button type="button" onclick="RagChat.selectAllCollections()" style="border:none; background:none; color:#006494; font-size:11.5px; font-weight:600; cursor:pointer; padding:2px 4px;">
                    ${allSelected ? 'All Active' : 'Use All'}
                </button>
            </div>
        `;
        if (!availableCollections.length) {
            html += `<div style="font-size:12px; color:#64748b; padding:8px;">No RAG collections indexed yet.</div>`;
        } else {
            html += availableCollections.map(c => {
                const checked = selectedCollections.includes(c.slug);
                return `
                    <label style="display:flex; align-items:center; gap:8px; padding:6px; border-radius:6px; cursor:pointer; font-size:12px; color:#1e293b;" onmouseover="this.style.background='#f1f5f9'" onmouseout="this.style.background='transparent'">
                        <input type="checkbox" ${checked ? 'checked' : ''} onchange="RagChat.toggleCollectionSlug('${esc(c.slug)}')" style="cursor:pointer;">
                        <span style="flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${esc(c.name)}">${esc(c.name)}</span>
                        <span style="font-size:10.5px; color:#64748b; flex-shrink:0;">${c.doc_count || 0} docs</span>
                    </label>
                `;
            }).join('');
        }
        menuEl.innerHTML = html;
    }

    function bindComposerEvents() {
        const inputEl = document.getElementById('ragChatInput');
        if (inputEl) {
            inputEl.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' && !e.shiftKey) {
                    e.preventDefault();
                    sendMessage();
                }
            });

            inputEl.addEventListener('paste', (e) => {
                const items = (e.clipboardData || window.clipboardData)?.items;
                if (!items) return;
                for (let i = 0; i < items.length; i++) {
                    const item = items[i];
                    if (item.type && item.type.startsWith('image/')) {
                        e.preventDefault();
                        const file = item.getAsFile();
                        if (file) addImageFile(file);
                    }
                }
            });
        }

        const fileInput = document.getElementById('ragChatImageFile');
        if (fileInput) {
            fileInput.addEventListener('change', (e) => {
                const files = Array.from(e.target.files || []);
                files.forEach(f => {
                    if (f.type.startsWith('image/')) addImageFile(f);
                });
                fileInput.value = '';
            });
        }
    }

    function addImageFile(file) {
        if (pendingImages.length >= 6) {
            alert('Maximum 6 images per message.');
            return;
        }
        const reader = new FileReader();
        reader.onload = () => {
            const dataUrl = String(reader.result || '');
            const commaIdx = dataUrl.indexOf(',');
            if (commaIdx === -1) return;
            const b64 = dataUrl.slice(commaIdx + 1);
            pendingImages.push({
                mime_type: file.type || 'image/png',
                data_b64: b64,
                name: file.name || `pasted-image-${pendingImages.length + 1}.png`
            });
            renderPendingImages();
        };
        reader.readAsDataURL(file);
    }

    function removePendingImage(idx) {
        pendingImages.splice(idx, 1);
        renderPendingImages();
    }

    function renderPendingImages() {
        const strip = document.getElementById('ragChatImagePreviewStrip');
        if (!strip) return;
        if (!pendingImages.length) {
            strip.style.display = 'none';
            strip.innerHTML = '';
            return;
        }
        strip.style.display = 'flex';
        strip.innerHTML = pendingImages.map((img, idx) => `
            <div style="position:relative; width:64px; height:64px; border-radius:8px; overflow:hidden; border:1px solid #cbd5e1; background:#f8fafc; flex-shrink:0;">
                <img src="data:${esc(img.mime_type)};base64,${img.data_b64}" alt="${esc(img.name)}" style="width:100%; height:100%; object-fit:cover;">
                <button type="button" onclick="RagChat.removePendingImage(${idx})" title="Remove image" style="position:absolute; top:2px; right:2px; width:18px; height:18px; border-radius:50%; border:none; background:rgba(15,23,42,0.75); color:#fff; font-size:12px; line-height:1; cursor:pointer; display:flex; align-items:center; justify-content:center;">&times;</button>
            </div>
        `).join('');
    }

    function toggleWebSource() {
        if (!webSearchAllowedByAdmin) {
            alert('Web search is currently disabled by System Administration in Chat Settings.');
            return;
        }
        includeWeb = !includeWeb;
        updateSourceToggleUI();
    }

    function updateSourceToggleUI() {
        const btn = document.getElementById('ragChatSourceToggleBtn');
        const track = document.getElementById('ragChatSwitchTrack');
        const thumb = document.getElementById('ragChatSwitchThumb');
        const lblLeft = document.getElementById('ragChatSwitchLabelLeft');
        const lblRight = document.getElementById('ragChatSwitchLabelRight');
        if (!btn || !track || !thumb) return;

        if (!webSearchAllowedByAdmin) {
            btn.disabled = true;
            btn.setAttribute('aria-checked', 'false');
            btn.style.opacity = '0.6';
            btn.title = 'Web search disabled by System Administration';
            track.style.background = '#cbd5e1';
            thumb.style.transform = 'translateX(0)';
            if (lblLeft) lblLeft.style.color = '#006494';
            if (lblRight) lblRight.style.color = '#94a3b8';
            return;
        }

        btn.disabled = false;
        btn.style.opacity = '1';
        btn.setAttribute('aria-checked', includeWeb ? 'true' : 'false');
        if (includeWeb) {
            btn.title = 'Switch ON: Sourcing from RAG Index + Live Web Data';
            btn.style.borderColor = '#6ee7b7';
            btn.style.background = '#ecfdf5';
            track.style.background = '#059669';
            thumb.style.transform = 'translateX(16px)';
            if (lblLeft) lblLeft.style.color = '#64748b';
            if (lblRight) lblRight.style.color = '#047857';
        } else {
            btn.title = 'Switch OFF: Sourcing from RAG Index Only';
            btn.style.borderColor = '#cbd5e1';
            btn.style.background = '#ffffff';
            track.style.background = '#cbd5e1';
            thumb.style.transform = 'translateX(0)';
            if (lblLeft) lblLeft.style.color = '#006494';
            if (lblRight) lblRight.style.color = '#64748b';
        }
    }

    async function loadHistory(selectId = null) {
        try {
            const url = `/api/saved_chats?module=${encodeURIComponent(MODULE_NAME)}`;
            const res = await fetch(url);
            if (!res.ok) return;
            const data = await res.json();
            chats = Array.isArray(data) ? data : [];
            if (selectId) {
                const found = chats.find(c => c.id === selectId);
                if (found) {
                    currentChatId = found.id;
                    currentMessages = Array.isArray(found.messages) ? found.messages : [];
                }
            }
            renderHistoryList();
            updateActiveChatHeader();
        } catch (e) {
            console.warn('Failed to load chat history', e);
        }
    }

    function filterHistory(q) {
        searchQuery = (q || '').trim().toLowerCase();
        renderHistoryList();
    }

    function renderHistoryList() {
        const listEl = document.getElementById('ragChatHistoryList');
        if (!listEl) return;

        const filtered = chats.filter(c => {
            if (!searchQuery) return true;
            const desc = (c.description || '').toLowerCase();
            const msgText = (c.messages || []).map(m => m.content || '').join(' ').toLowerCase();
            return desc.includes(searchQuery) || msgText.includes(searchQuery);
        });

        if (!filtered.length) {
            listEl.innerHTML = `<div style="font-size:12px; color:#74777f; padding:16px; text-align:center;">${
                searchQuery ? `No chats match "${esc(searchQuery)}".` : 'No saved chats yet. Ask a question to start!'
            }</div>`;
            return;
        }

        const sorted = [...filtered].sort((a, b) => (b.is_pinned ? 1 : 0) - (a.is_pinned ? 1 : 0));

        listEl.innerHTML = sorted.map(chat => {
            const active = chat.id === currentChatId;
            const isPinned = !!chat.is_pinned;
            const tagColor = chat.tag_color || '#006494';
            const tagIcon = chat.tag_icon || 'forum';
            const msgCount = (chat.messages || []).length;
            return `
                <div onclick="RagChat.selectChat('${esc(chat.id)}')" style="padding:10px; border-radius:10px; border:1px solid ${active ? '#006494' : (isPinned ? '#93c5fd' : '#e2e8f0')}; background:${active ? '#e8f0fe' : (isPinned ? '#f8fbff' : '#ffffff')}; cursor:pointer; transition:all 0.15s ease;">
                    <div style="display:flex; align-items:flex-start; gap:8px;">
                        <span title="Change tag &amp; colour" onclick="event.stopPropagation(); RagChat.openTagDialog('${esc(chat.id)}')" style="width:28px; height:28px; border-radius:7px; background:${esc(tagColor)}; color:#ffffff; display:inline-flex; align-items:center; justify-content:center; flex-shrink:0; cursor:pointer; box-shadow:0 1px 3px rgba(0,0,0,0.16);">
                            <span class="material-symbols-outlined" style="font-size:16px;">${esc(tagIcon)}</span>
                        </span>
                        <div style="flex:1; min-width:0;">
                            <div style="display:flex; align-items:center; justify-content:space-between; gap:4px;">
                                <div style="display:flex; align-items:center; gap:4px; min-width:0; flex:1;">
                                    ${isPinned ? '<span class="material-symbols-outlined" title="Pinned at top" style="font-size:14px; color:#006494; flex-shrink:0;">push_pin</span>' : ''}
                                    <div style="font-weight:600; font-size:12.5px; color:#1a1c1e; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="${esc(chat.description)}">${esc(chat.description || 'Untitled Chat')}</div>
                                </div>
                                <span style="font-size:10px; color:#64748b; flex-shrink:0;">${msgCount} msg</span>
                            </div>
                            <div style="display:flex; align-items:center; justify-content:flex-end; gap:4px; margin-top:7px; padding-top:5px; border-top:1px solid #eef1f6;">
                                <button type="button" class="btn-secondary btn-sm" onclick="event.stopPropagation(); RagChat.togglePin('${esc(chat.id)}')" title="${isPinned ? 'Unpin from top' : 'Pin at top'}" style="padding:2px 6px; font-size:10.5px; display:inline-flex; align-items:center; gap:2px; ${isPinned ? 'background:#dbeafe; color:#006494; border-color:#93c5fd;' : ''}">
                                    <span class="material-symbols-outlined" style="font-size:13px;">push_pin</span>
                                </button>
                                <button type="button" class="btn-secondary btn-sm" onclick="event.stopPropagation(); RagChat.openTagDialog('${esc(chat.id)}')" title="Tag with colourful icon" style="padding:2px 6px; font-size:10.5px; display:inline-flex; align-items:center;">
                                    <span class="material-symbols-outlined" style="font-size:13px;">palette</span>
                                </button>
                                <button type="button" class="btn-secondary btn-sm" onclick="event.stopPropagation(); RagChat.openEditDescription('${esc(chat.id)}')" title="Amend brief description" style="padding:2px 6px; font-size:10.5px; display:inline-flex; align-items:center;">
                                    <span class="material-symbols-outlined" style="font-size:13px;">edit</span>
                                </button>
                                <button type="button" class="btn-secondary btn-sm" onclick="event.stopPropagation(); RagChat.deleteChat('${esc(chat.id)}')" title="Delete chat" style="padding:2px 6px; font-size:10.5px; color:#ba1a1a; display:inline-flex; align-items:center;">
                                    <span class="material-symbols-outlined" style="font-size:13px;">delete</span>
                                </button>
                            </div>
                        </div>
                    </div>
                </div>
            `;
        }).join('');
    }

    function updateActiveChatHeader() {
        const titleEl = document.getElementById('ragChatActiveTitle');
        const active = chats.find(c => c.id === currentChatId);
        if (titleEl) {
            titleEl.textContent = active ? active.description : 'New RAG Chat';
        }
    }

    function newChat() {
        currentChatId = null;
        currentMessages = [];
        pendingImages = [];
        renderPendingImages();
        renderHistoryList();
        updateActiveChatHeader();
        renderCurrentChat();
        const inputEl = document.getElementById('ragChatInput');
        if (inputEl) inputEl.focus();
    }

    function selectChat(chatId) {
        const chat = chats.find(c => c.id === chatId);
        if (!chat) return;
        currentChatId = chat.id;
        currentMessages = Array.isArray(chat.messages) ? [...chat.messages] : [];
        pendingImages = [];
        renderPendingImages();
        renderHistoryList();
        updateActiveChatHeader();
        renderCurrentChat();
    }

    async function persistCurrentChat(firstUserMsgText = '') {
        const existing = chats.find(c => c.id === currentChatId);
        const description = existing
            ? existing.description
            : ((firstUserMsgText || 'Image Analysis Chat').replace(/\s+/g, ' ').trim().slice(0, 60) || 'New RAG Chat');

        const payload = {
            id: currentChatId || undefined,
            description,
            module: MODULE_NAME,
            messages: currentMessages
        };
        if (existing) {
            payload.is_pinned = !!existing.is_pinned;
            payload.tag_icon = existing.tag_icon || 'forum';
            payload.tag_color = existing.tag_color || '#006494';
        }

        const res = await fetch('/api/saved_chats', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if (res.ok) {
            const saved = await res.json();
            currentChatId = saved.id;
            await loadHistory(saved.id);
        }
    }

    async function togglePin(chatId) {
        const chat = chats.find(c => c.id === chatId);
        if (!chat) return;
        const res = await fetch('/api/saved_chats', {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: chat.id, is_pinned: !chat.is_pinned })
        });
        if (res.ok) {
            await loadHistory(currentChatId);
        }
    }

    function openEditDescription(chatId) {
        const chat = chats.find(c => c.id === chatId);
        if (!chat) return;
        editingChatId = chat.id;
        const inp = document.getElementById('ragChatDescInput');
        if (inp) inp.value = chat.description || '';
        const dlg = document.getElementById('ragChatDescDialog');
        if (dlg) dlg.showModal();
    }

    async function saveDescription() {
        if (!editingChatId) return;
        const inp = document.getElementById('ragChatDescInput');
        const newDesc = (inp ? inp.value : '').trim();
        if (!newDesc) {
            alert('Description cannot be empty.');
            return;
        }
        const res = await fetch('/api/saved_chats', {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: editingChatId, description: newDesc })
        });
        if (res.ok) {
            const dlg = document.getElementById('ragChatDescDialog');
            if (dlg && dlg.open) dlg.close();
            await loadHistory(currentChatId);
        } else {
            alert('Failed to update chat description.');
        }
    }

    function openTagDialog(chatId) {
        const chat = chats.find(c => c.id === chatId);
        if (!chat) return;
        editingChatId = chat.id;
        editTagColor = chat.tag_color || '#006494';
        editTagIcon = chat.tag_icon || 'forum';
        const nameEl = document.getElementById('ragChatTagTargetName');
        if (nameEl) nameEl.textContent = chat.description || 'Chat';
        renderTagPickers();
        const dlg = document.getElementById('ragChatTagDialog');
        if (dlg) dlg.showModal();
    }

    function renderTagPickers() {
        const colorEl = document.getElementById('ragChatTagColorPicker');
        const iconEl = document.getElementById('ragChatTagIconPicker');
        if (colorEl) {
            colorEl.innerHTML = TAG_COLORS.map(c => `
                <button type="button" onclick="RagChat.selectTagColor('${c}')" style="width:28px; height:28px; border-radius:50%; background:${c}; border:${editTagColor === c ? '3px solid #1a1c1e' : '2px solid #ffffff'}; box-shadow:0 0 0 1px #cbd5e1; cursor:pointer;" title="${c}"></button>
            `).join('');
        }
        if (iconEl) {
            iconEl.innerHTML = TAG_ICONS.map(ic => {
                const selected = editTagIcon === ic;
                return `
                    <button type="button" onclick="RagChat.selectTagIcon('${ic}')" style="height:38px; border-radius:8px; border:1.5px solid ${selected ? editTagColor : '#d8e2ef'}; background:${selected ? editTagColor : '#f8fafd'}; color:${selected ? '#ffffff' : '#334155'}; display:inline-flex; align-items:center; justify-content:center; cursor:pointer;" title="${ic}">
                        <span class="material-symbols-outlined" style="font-size:19px;">${ic}</span>
                    </button>
                `;
            }).join('');
        }
    }

    function selectTagColor(color) {
        editTagColor = color;
        renderTagPickers();
    }

    function selectTagIcon(icon) {
        editTagIcon = icon;
        renderTagPickers();
    }

    async function saveTag() {
        if (!editingChatId) return;
        const res = await fetch('/api/saved_chats', {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                id: editingChatId,
                tag_color: editTagColor,
                tag_icon: editTagIcon
            })
        });
        if (res.ok) {
            const dlg = document.getElementById('ragChatTagDialog');
            if (dlg && dlg.open) dlg.close();
            await loadHistory(currentChatId);
        } else {
            alert('Failed to update chat tag.');
        }
    }

    async function deleteChat(chatId) {
        if (!confirm('Delete this chat from history?')) return;
        const res = await fetch(`/api/saved_chats?id=${encodeURIComponent(chatId)}`, { method: 'DELETE' });
        if (res.ok) {
            if (currentChatId === chatId) {
                currentChatId = null;
                currentMessages = [];
            }
            await loadHistory();
            renderCurrentChat();
        }
    }

    async function copyMessage(idx, btnEl) {
        const msg = currentMessages[idx];
        if (!msg) return;
        try {
            await navigator.clipboard.writeText(msg.content || '');
            if (btnEl) {
                const orig = btnEl.innerHTML;
                btnEl.innerHTML = `<span class="material-symbols-outlined" style="font-size:14px;">check</span><span>Copied</span>`;
                setTimeout(() => { btnEl.innerHTML = orig; }, 1400);
            }
        } catch (e) {
            alert('Failed to copy to clipboard.');
        }
    }

    async function toggleLikeMessage(idx) {
        const msg = currentMessages[idx];
        if (!msg || msg.role !== 'assistant') return;
        msg.liked = !msg.liked;
        renderCurrentChat();
        if (currentChatId) {
            await persistCurrentChat();
        }
    }

    function exportChat() {
        if (!currentMessages.length) {
            alert('Nothing to export yet.');
            return;
        }
        const active = chats.find(c => c.id === currentChatId);
        const title = active ? active.description : 'OpusNexus RAG Chat';
        const lines = [`# ${title}`, `Exported: ${new Date().toISOString()}`, ''];
        currentMessages.forEach((m, i) => {
            const roleLabel = m.role === 'user' ? 'User' : `Assistant${m.liked ? ' (Liked)' : ''}`;
            lines.push(`## ${i + 1}. ${roleLabel}`);
            lines.push(m.content || '');
            if (m.rag_sources && m.rag_sources.length) {
                lines.push('');
                lines.push('**RAG Sources:** ' + m.rag_sources.map(s => `${s.filename}${s.section_title ? ' (' + s.section_title + ')' : ''}`).join(', '));
            }
            if (m.web_sources && m.web_sources.length) {
                lines.push('');
                lines.push('**Web Sources:** ' + m.web_sources.map(w => `[${w.title || w.url}](${w.url})`).join(', '));
            }
            lines.push('');
        });
        const blob = new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        const safeName = title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'rag-chat';
        a.download = `${safeName}.md`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
    }

    function renderCurrentChat() {
        const container = document.getElementById('ragChatMessages');
        if (!container) return;

        if (!currentMessages.length) {
            container.innerHTML = `
                <div style="margin:auto; max-width:520px; text-align:center; padding:32px 16px; color:#64748b;">
                    <span class="material-symbols-outlined" style="font-size:48px; color:#006494; opacity:0.85;">forum</span>
                    <h3 style="margin:10px 0 6px; color:#1e293b; font-size:17px;">OpusNexus AI Knowledge Chat</h3>
                    <p style="margin:0; font-size:13px; line-height:1.5;">
                        Ask any question grounded in your indexed <strong>RAG Knowledge Base</strong>, paste screenshots or diagrams directly (<kbd>Ctrl/Cmd+V</kbd>), or flip the switch to <strong>+ Web</strong> to include live web results.
                    </p>
                </div>
            `;
            return;
        }

        container.innerHTML = currentMessages.map((m, idx) => {
            const isUser = m.role === 'user';
            const imgsHtml = (m.images && m.images.length) ? `
                <div style="display:flex; flex-wrap:wrap; gap:6px; margin-bottom:8px;">
                    ${m.images.map(img => `<img src="data:${esc(img.mime_type || 'image/png')};base64,${img.data_b64}" style="max-width:220px; max-height:180px; border-radius:8px; border:1px solid rgba(0,0,0,0.12);">`).join('')}
                </div>
            ` : '';

            let sourcesHtml = '';
            if (!isUser && ((m.rag_sources && m.rag_sources.length) || (m.web_sources && m.web_sources.length))) {
                const ragPills = (m.rag_sources || []).map(s =>
                    `<span title="${esc(s.collection_name || '')}${s.section_title ? ' — ' + esc(s.section_title) : ''}" style="display:inline-flex; align-items:center; gap:3px; background:#e8f0fe; color:#006494; padding:2px 8px; border-radius:999px; font-size:11px;">
                        <span class="material-symbols-outlined" style="font-size:12px;">description</span> ${esc(s.filename || 'Doc')}
                    </span>`
                ).join('');
                const webPills = (m.web_sources || []).map(w =>
                    `<a href="${esc(w.url)}" target="_blank" rel="noopener noreferrer" style="display:inline-flex; align-items:center; gap:3px; background:#ecfdf5; color:#047857; padding:2px 8px; border-radius:999px; font-size:11px; text-decoration:none;">
                        <span class="material-symbols-outlined" style="font-size:12px;">public</span> ${esc(w.title || w.url)}
                    </a>`
                ).join('');
                sourcesHtml = `<div style="display:flex; flex-wrap:wrap; gap:5px; margin-top:8px; padding-top:8px; border-top:1px solid #e2e8f0;">${ragPills}${webPills}</div>`;
            }

            const isLiked = !!m.liked;
            const actionsHtml = isUser
                ? `<div style="display:flex; justify-content:flex-end; margin-top:4px;">
                        <button type="button" onclick="RagChat.copyMessage(${idx}, this)" title="Copy your request" style="border:none; background:transparent; color:#64748b; font-size:11px; cursor:pointer; display:inline-flex; align-items:center; gap:3px; padding:2px 4px;">
                            <span class="material-symbols-outlined" style="font-size:14px;">content_copy</span><span>Copy</span>
                        </button>
                   </div>`
                : `<div style="display:flex; align-items:center; gap:8px; margin-top:4px;">
                        <button type="button" onclick="RagChat.copyMessage(${idx}, this)" title="Copy response" style="border:none; background:transparent; color:#64748b; font-size:11px; cursor:pointer; display:inline-flex; align-items:center; gap:3px; padding:2px 4px;">
                            <span class="material-symbols-outlined" style="font-size:14px;">content_copy</span><span>Copy</span>
                        </button>
                        <button type="button" onclick="RagChat.toggleLikeMessage(${idx})" title="${isLiked ? 'Liked (AI will reference this in future answers)' : 'Like this answer so the AI can refer to it later'}" style="border:none; background:${isLiked ? '#e8f0fe' : 'transparent'}; color:${isLiked ? '#006494' : '#64748b'}; border-radius:6px; font-size:11px; font-weight:${isLiked ? '600' : '400'}; cursor:pointer; display:inline-flex; align-items:center; gap:3px; padding:2px 6px;">
                            <span class="material-symbols-outlined" style="font-size:14px;">thumb_up</span><span>${isLiked ? 'Liked' : 'Like'}</span>
                        </button>
                   </div>`;

            return `
                <div style="display:flex; flex-direction:column; align-items:${isUser ? 'flex-end' : 'flex-start'};">
                    <div style="max-width:82%; padding:10px 14px; border-radius:12px; font-size:13.5px; line-height:1.5; ${
                        isUser
                            ? 'background:#006494; color:#ffffff; border-bottom-right-radius:3px;'
                            : 'background:#ffffff; color:#1e293b; border:1px solid #e2e8f0; border-bottom-left-radius:3px; box-shadow:0 1px 2px rgba(0,0,0,0.04);'
                    }">
                        ${imgsHtml}
                        <div>${isUser ? esc(m.content).replace(/\n/g, '<br>') : renderMarkdownLite(m.content)}</div>
                        ${sourcesHtml}
                    </div>
                    ${actionsHtml}
                </div>
            `;
        }).join('');

        container.scrollTop = container.scrollHeight;
    }

    async function sendMessage() {
        if (isSending) return;
        const inputEl = document.getElementById('ragChatInput');
        const sendBtn = document.getElementById('ragChatSendBtn');
        const text = (inputEl ? inputEl.value : '').trim();
        if (!text && !pendingImages.length) return;

        const imagesToSend = [...pendingImages];
        const userMsg = {
            role: 'user',
            content: text || '(Attached image)',
            images: imagesToSend
        };
        currentMessages.push(userMsg);
        if (inputEl) inputEl.value = '';
        pendingImages = [];
        renderPendingImages();
        renderCurrentChat();

        isSending = true;
        if (sendBtn) {
            sendBtn.disabled = true;
            sendBtn.innerHTML = `<span class="material-symbols-outlined" style="font-size:19px;">hourglass_top</span>`;
        }
        const container = document.getElementById('ragChatMessages');
        if (container) {
            container.insertAdjacentHTML('beforeend', `
                <div id="ragChatTypingIndicator" style="display:flex; justify-content:flex-start;">
                    <div style="padding:10px 14px; border-radius:12px; background:#f8fafc; border:1px solid #e2e8f0; color:#64748b; font-size:12.5px;">
                        Searching ${includeWeb ? 'RAG index &amp; Web' : 'RAG index'} and generating answer...
                    </div>
                </div>
            `);
            container.scrollTop = container.scrollHeight;
        }

        try {
            const modSel = document.getElementById('ragChatModelSelect');
            const selectedModel = modSel ? modSel.value : '';

            const historyPayload = currentMessages.slice(0, -1).map(m => ({
                role: m.role,
                content: m.content,
                liked: !!m.liked
            }));

            const res = await fetch('/api/chat', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    message: text,
                    images: imagesToSend,
                    history: historyPayload,
                    include_web: includeWeb,
                    collections: selectedCollections,
                    model: selectedModel
                })
            });
            const data = await res.json();
            if (!res.ok || data.error) {
                currentMessages.push({
                    role: 'assistant',
                    content: `Error: ${data.error || 'Failed to get response from AI.'}`
                });
            } else {
                currentMessages.push({
                    role: 'assistant',
                    content: data.reply || '',
                    rag_sources: data.rag_sources || [],
                    web_sources: data.web_sources || [],
                    model: data.model,
                    liked: false
                });
            }
            await persistCurrentChat(text);
        } catch (e) {
            currentMessages.push({
                role: 'assistant',
                content: `Network error: ${e.message}`
            });
        } finally {
            isSending = false;
            if (sendBtn) {
                sendBtn.disabled = false;
                sendBtn.innerHTML = `<span class="material-symbols-outlined" style="font-size:19px;">send</span>`;
            }
            const typing = document.getElementById('ragChatTypingIndicator');
            if (typing) typing.remove();
            renderCurrentChat();
        }
    }

    return {
        init,
        newChat,
        selectChat,
        filterHistory,
        togglePin,
        openTagDialog,
        selectTagColor,
        selectTagIcon,
        saveTag,
        openEditDescription,
        saveDescription,
        deleteChat,
        toggleWebSource,
        toggleCollectionMenu,
        toggleCollectionSlug,
        selectAllCollections,
        removePendingImage,
        copyMessage,
        toggleLikeMessage,
        exportChat,
        sendMessage
    };
})();

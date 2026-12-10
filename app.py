import os
import shutil
import zipfile
import io
import xml.etree.ElementTree as ET
from flask import Flask, request, jsonify, send_file, session, g, has_request_context
from werkzeug.security import check_password_hash
from flask_sqlalchemy import SQLAlchemy
import vertexai
from vertexai.generative_models import GenerativeModel
import google.cloud.dlp_v2
from werkzeug.utils import safe_join, secure_filename
from datetime import datetime, timedelta, timezone
import re
import json
import uuid
import glob
import smtplib
from email.message import EmailMessage
from itsdangerous import URLSafeTimedSerializer
from itsdangerous.exc import BadSignature, SignatureExpired

import base64
import threading
import csv
import xml.sax.saxutils

from docx_template import extract_docx_template_outline, build_docx_from_template, normalize_ai_html

IMAGE_EXTENSIONS = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.bmp': 'image/bmp',
    '.gif': 'image/gif',
    '.webp': 'image/webp',
    '.svg': 'image/svg+xml'
}

def extract_text_from_docx_xml(document_xml_bytes):
    try:
        root = ET.fromstring(document_xml_bytes)
    except Exception:
        return ""
    WNS = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    paragraphs = []
    for p in root.iter(f'{WNS}p'):
        p_parts = []
        for r in p.iter(f'{WNS}r'):
            rPr = r.find(f'{WNS}rPr')
            is_strikethrough = False
            if rPr is not None:
                strike = rPr.find(f'{WNS}strike')
                dstrike = rPr.find(f'{WNS}dstrike')
                if strike is not None:
                    val = strike.attrib.get(f'{WNS}val', 'true').lower()
                    if val in ['true', '1', 'on', '']:
                        is_strikethrough = True
                if dstrike is not None:
                    val = dstrike.attrib.get(f'{WNS}val', 'true').lower()
                    if val in ['true', '1', 'on', '']:
                        is_strikethrough = True
            if is_strikethrough:
                continue
            for t in r.iter(f'{WNS}t'):
                if t.text:
                    p_parts.append(t.text)
        p_text = "".join(p_parts).strip()
        if p_text:
            paragraphs.append(p_text)
    return "\n".join(paragraphs)

def extract_comments_from_docx(z):
    WNS = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    comments = []
    if 'word/comments.xml' in z.namelist():
        try:
            root = ET.fromstring(z.read('word/comments.xml'))
            for c in root.iter(f'{WNS}comment'):
                author = c.attrib.get(f'{WNS}author', 'Unknown')
                c_parts = []
                for t in c.iter(f'{WNS}t'):
                    if t.text:
                        c_parts.append(t.text)
                c_text = "".join(c_parts).strip()
                if c_text:
                    comments.append(f"Comment by {author}: {c_text}")
        except Exception as e:
            print("Error reading docx comments:", e)
    return comments

def process_file_bytes(data, filename, depth=0, extracted_images=None):
    if extracted_images is None:
        extracted_images = []
    ext = os.path.splitext(filename)[1].lower()
    
    # 1. Image Files
    if ext in IMAGE_EXTENSIONS:
        mime_type = IMAGE_EXTENSIONS[ext]
        b64_data = base64.b64encode(data).decode('utf-8')
        extracted_images.append({
            "filename": filename,
            "mime_type": mime_type,
            "data_b64": b64_data
        })
        size_kb = round(len(data) / 1024, 1)
        return f"--- Embedded Image ({filename}) ---\n[Image File: {filename} ({mime_type}, {size_kb} KB) attached as visual source context]\n"

    # 2. DOCX Files
    if ext == '.docx':
        return process_docx_bytes(data, filename, depth=depth, extracted_images=extracted_images)

    # 3. CSV Files
    if ext == '.csv':
        return process_csv_bytes(data, filename)

    # 4. XLSX Files
    if ext in ['.xlsx', '.xls']:
        return process_xlsx_bytes(data, filename)

    # 5. PDF Files
    if ext == '.pdf':
        return process_pdf_bytes(data, filename)

    # 6. ZIP Archives
    if ext == '.zip':
        return process_zip_bytes(data, filename, depth=depth, extracted_images=extracted_images)

    # 7. Fallback Text
    try:
        txt = data.decode('utf-8', errors='ignore').strip()
        clean_txt = "".join([c for c in txt if c.isprintable() or c in '\n\r\t'])
        if clean_txt:
            return f"--- Embedded File ({filename}) ---\n{clean_txt}\n"
    except Exception:
        pass
    return ""

def process_csv_bytes(data, filename="embedded.csv"):
    try:
        txt = data.decode('utf-8', errors='ignore')
    except Exception:
        txt = data.decode('latin-1', errors='ignore')
    lines = [l.strip() for l in txt.splitlines() if l.strip()]
    if not lines:
        return ""
    return f"--- Embedded CSV ({filename}) ---\n" + "\n".join(lines[:200]) + "\n"

def process_xlsx_bytes(data, filename="embedded.xlsx"):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return ""
    shared_strings = []
    if 'xl/sharedStrings.xml' in z.namelist():
        try:
            root = ET.fromstring(z.read('xl/sharedStrings.xml'))
            for si in root.iter():
                if si.tag.endswith('t') and si.text:
                    shared_strings.append(si.text)
        except Exception:
            pass
    sheet_texts = []
    for name in z.namelist():
        if name.startswith('xl/worksheets/sheet') and name.endswith('.xml'):
            sheet_name = os.path.basename(name).replace('.xml', '')
            try:
                root = ET.fromstring(z.read(name))
                row_strings = []
                for row in root.iter('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row'):
                    cell_vals = []
                    for c in row.iter('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}c'):
                        t_type = c.attrib.get('t', '')
                        v_elem = c.find('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}v')
                        if v_elem is not None and v_elem.text:
                            v_val = v_elem.text
                            if t_type == 's':
                                try:
                                    idx = int(v_val)
                                    if 0 <= idx < len(shared_strings):
                                        cell_vals.append(shared_strings[idx])
                                    else:
                                        cell_vals.append(v_val)
                                except ValueError:
                                    cell_vals.append(v_val)
                            else:
                                cell_vals.append(v_val)
                    if cell_vals:
                        row_strings.append(" | ".join(cell_vals))
                if row_strings:
                    sheet_texts.append(f"Sheet ({sheet_name}):\n" + "\n".join(row_strings[:100]))
            except Exception:
                pass
    if sheet_texts:
        return f"--- Embedded Excel Spreadsheet ({filename}) ---\n" + "\n\n".join(sheet_texts) + "\n"
    elif shared_strings:
        return f"--- Embedded Excel Spreadsheet ({filename}) ---\n" + "\n".join(shared_strings[:200]) + "\n"
    return ""

def process_pdf_bytes(data, filename="embedded.pdf"):
    text_chunks = []
    tj_matches = re.findall(r'\((.*?)\)\s*(?:Tj|TJ)', data.decode('latin-1', errors='ignore'))
    if tj_matches:
        for m in tj_matches:
            clean = "".join([c for c in m if c.isprintable() or c in '\n\t'])
            if len(clean.strip()) > 1:
                text_chunks.append(clean.strip())
    if len(text_chunks) < 5:
        ascii_blocks = re.findall(r'[\x20-\x7E\s]{5,}', data.decode('latin-1', errors='ignore'))
        for b in ascii_blocks:
            b_strip = b.strip()
            if len(b_strip) > 8 and not b_strip.startswith(('%PDF', 'endobj', 'stream', 'xref', 'Trailer')):
                text_chunks.append(b_strip)
    if text_chunks:
        seen = set()
        dedup = []
        for c in text_chunks:
            if c not in seen:
                seen.add(c)
                dedup.append(c)
        return f"--- Embedded PDF Document ({filename}) ---\n" + "\n".join(dedup[:300]) + "\n"
    return f"--- Embedded PDF Document ({filename}) ---\n[PDF Document Attached]\n"

def process_zip_bytes(data, filename="archive.zip", depth=0, extracted_images=None):
    if depth > 3: return ""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return ""
    extracted_contents = []
    for member_name in z.namelist():
        if member_name.endswith('/'): continue
        base = os.path.basename(member_name)
        if not base or base.startswith('.'): continue
        try:
            m_data = z.read(member_name)
            sub_res = process_file_bytes(m_data, base, depth=depth+1, extracted_images=extracted_images)
            if sub_res and sub_res.strip():
                extracted_contents.append(sub_res.strip())
        except Exception as e:
            print(f"Error reading zip member {member_name}: {e}")
    if extracted_contents:
        return f"--- Embedded ZIP Archive ({filename}) ---\n" + "\n\n".join(extracted_contents) + "\n"
    return ""

def process_docx_bytes(data, filename="embedded.docx", depth=0, extracted_images=None):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return ""
    main_text = ""
    if 'word/document.xml' in z.namelist():
        main_text = extract_text_from_docx_xml(z.read('word/document.xml'))
    comments = extract_comments_from_docx(z)
    
    embedded_texts = []
    for name in z.namelist():
        if name.startswith(('word/embeddings/', 'word/media/')):
            base = os.path.basename(name)
            if not base or base.startswith('.'): continue
            try:
                emb_data = z.read(name)
                emb_res = process_file_bytes(emb_data, base, depth=depth+1, extracted_images=extracted_images)
                if emb_res and emb_res.strip():
                    embedded_texts.append(emb_res.strip())
            except Exception as e:
                print(f"Error reading docx embedding {name}: {e}")
                
    result_parts = []
    if main_text:
        result_parts.append(main_text)
    if comments:
        result_parts.append("--- Document Comments ---\n" + "\n".join(comments))
    if embedded_texts:
        result_parts.append("\n\n".join(embedded_texts))
    return "\n\n".join(result_parts)

def read_any_file_with_images(file_path, extracted_images=None):
    if extracted_images is None:
        extracted_images = []
    filename = os.path.basename(file_path)
    try:
        with open(file_path, 'rb') as f:
            data = f.read()
        res = process_file_bytes(data, filename, depth=0, extracted_images=extracted_images)
        if res:
            return res, extracted_images
    except Exception as e:
        print(f"Error reading file {file_path}: {e}")
    try:
        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
            return f.read(), extracted_images
    except Exception:
        return "", extracted_images

def read_docx_file(file_input):
    extracted_images = []
    if isinstance(file_input, (str, os.PathLike)):
        res, _ = read_any_file_with_images(file_input, extracted_images=extracted_images)
        return res
    elif hasattr(file_input, 'read'):
        data = file_input.read()
        return process_docx_bytes(data, "document.docx", extracted_images=extracted_images)
    return ""

def read_any_file(file_path):
    res, _ = read_any_file_with_images(file_path)
    return res

def _load_or_create_secret_key():
    env_key = os.environ.get('SECRET_KEY')
    if env_key and env_key != 'super_secret_key_change_in_prod':
        return env_key
    secret_file = os.path.join(os.path.abspath("instance"), ".secret_key")
    try:
        os.makedirs(os.path.dirname(secret_file), exist_ok=True)
        if os.path.isfile(secret_file):
            with open(secret_file, 'r', encoding='utf-8') as f:
                val = f.read().strip()
                if len(val) >= 32:
                    return val
        import secrets
        new_key = secrets.token_hex(32)
        fd = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(new_key)
        return new_key
    except Exception:
        import secrets
        return secrets.token_hex(32)

app = Flask(__name__, static_folder='static', static_url_path='')
app.secret_key = _load_or_create_secret_key()
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
if os.environ.get('SESSION_COOKIE_SECURE', '').lower() == 'true':
    app.config['SESSION_COOKIE_SECURE'] = True

@app.after_request
def _add_security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    response.headers.setdefault('Permissions-Policy', 'geolocation=(), microphone=(), camera=()')
    return response

# --- DATABASE SETUP ---
_db_uri = os.environ.get('DATABASE_URL', 'sqlite:///opusnexus.db')
app.config['SQLALCHEMY_DATABASE_URI'] = _db_uri
if _db_uri.startswith('sqlite'):
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'connect_args': {'timeout': 30}}
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
db = SQLAlchemy(app)

if _db_uri.startswith('sqlite'):
    from sqlalchemy import event as _sa_event
    with app.app_context():
        @_sa_event.listens_for(db.engine, 'connect')
        def _set_sqlite_pragma(dbapi_conn, _conn_record):
            try:
                cur = dbapi_conn.cursor()
                cur.execute('PRAGMA journal_mode=WAL')
                cur.execute('PRAGMA busy_timeout=30000')
                cur.close()
            except Exception:
                pass

class Feature(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=True)

class Role(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=True, default='')
    features = db.relationship('Feature', secondary='role_features', backref=db.backref('roles', lazy='dynamic'))

class RoleFeatures(db.Model):
    __tablename__ = 'role_features'
    id = db.Column(db.Integer, primary_key=True)
    role_id = db.Column(db.Integer, db.ForeignKey('role.id', ondelete='CASCADE'))
    feature_id = db.Column(db.Integer, db.ForeignKey('feature.id', ondelete='CASCADE'))
    access_level = db.Column(db.String(20), nullable=False, default='write')  # 'read' or 'write'

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    email = db.Column(db.String(255), nullable=False, default='')
    fullname = db.Column(db.String(255), nullable=False, default='')
    is_enabled = db.Column(db.Boolean, nullable=False, default=True)
    control_panel_position = db.Column(db.String(10), nullable=False, default='right')
    preferred_currency = db.Column(db.String(10), nullable=False, default='USD')
    meter_reset_at = db.Column(db.DateTime, nullable=True)
    default_model = db.Column(db.String(100), nullable=True)
    default_persona = db.Column(db.String(100), nullable=True)
    advisor_mode = db.Column(db.Boolean, nullable=False, default=False)
    show_dashboard_token_meter = db.Column(db.Boolean, nullable=False, default=True)
    show_studio_token_meter = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_login_at = db.Column(db.DateTime, nullable=True)
    password_changed_at = db.Column(db.DateTime, default=datetime.utcnow)
    failed_login_attempts = db.Column(db.Integer, default=0)
    roles = db.relationship('Role', secondary='user_roles', backref=db.backref('users', lazy='dynamic'))

class UserRoles(db.Model):
    __tablename__ = 'user_roles'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'))
    role_id = db.Column(db.Integer, db.ForeignKey('role.id', ondelete='CASCADE'))

class GlobalSettings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    password_expiration_months = db.Column(db.Integer, default=6)
    inactivity_timeout_minutes = db.Column(db.Integer, default=30)
    max_failed_login_attempts = db.Column(db.Integer, default=5)
    # Chat settings & guardrails
    chat_guardrails = db.Column(db.Text, nullable=True)
    chat_system_prompt = db.Column(db.Text, nullable=True)
    chat_allow_web_search = db.Column(db.Boolean, default=True)
    chat_rag_top_k = db.Column(db.Integer, default=8)
    # The following fields are deprecated in favor of AiProvider model
    gemini_api_key = db.Column(db.String(255), nullable=True)
    copilot_api_key = db.Column(db.String(255), nullable=True)
    chatgpt_api_key = db.Column(db.String(255), nullable=True)
    chatgpt_org_id = db.Column(db.String(255), nullable=True)
    claude_api_key = db.Column(db.String(255), nullable=True)
    active_ai_provider = db.Column(db.String(50), default='gemini')

class AiProvider(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    provider_type = db.Column(db.String(50), nullable=False)
    api_key = db.Column(db.String(255), nullable=True)
    org_id = db.Column(db.String(255), nullable=True)
    base_url = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, default=False)
    # Optional administrator-defined usage limits (tokens). When NULL, the
    # provider's published/default limits (PROVIDER_DEFAULT_LIMITS) apply.
    hourly_token_limit = db.Column(db.BigInteger, nullable=True)
    weekly_token_limit = db.Column(db.BigInteger, nullable=True)

class AuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    username = db.Column(db.String(100), nullable=False)
    action = db.Column(db.String(255), nullable=False)
    details = db.Column(db.Text, nullable=True)

class ModelConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    description = db.Column(db.String(500), nullable=True)
    thinking_level = db.Column(db.String(10), nullable=True, default='Medium')  # 'Low', 'Medium', 'High'
    enabled = db.Column(db.Boolean, default=True)
    is_default = db.Column(db.Boolean, default=False)
    provider_id = db.Column(db.Integer, db.ForeignKey('ai_provider.id', ondelete='SET NULL'), nullable=True)
    provider = db.relationship('AiProvider', backref=db.backref('models', lazy='dynamic'))

class FormatConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    usage = db.Column(db.String(20), default='both')  # 'input', 'target', 'both'
    type = db.Column(db.String(20), default='code')    # 'code', 'doc', 'both'
    filename_regex = db.Column(db.String(255), nullable=True)
    content_regex = db.Column(db.Text, nullable=True)
    description = db.Column(db.String(255), nullable=True)
    template_path = db.Column(db.String(500), nullable=True)
    enable_dlp = db.Column(db.Boolean, default=False)
    default_ai_model = db.Column(db.String(100), nullable=True)
    guardrails = db.Column(db.Text, nullable=True)
    default_output_filename = db.Column(db.String(255), nullable=True)
    default_references = db.Column(db.JSON, nullable=True)
    default_rag_collections = db.Column(db.JSON, nullable=True)
    target_language = db.Column(db.String(50), nullable=True, default='')
    default_output_type = db.Column(db.String(20), nullable=True, default='html')

class DlpPatternConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    regex_pattern = db.Column(db.String(255), nullable=False)
    description = db.Column(db.String(255), nullable=True)
    enabled = db.Column(db.Boolean, default=True)
    replacement_string = db.Column(db.String(100), nullable=True)

class LanguageConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)
    code = db.Column(db.String(20), nullable=True, default='')
    is_high_token = db.Column(db.Boolean, default=False)
    enabled = db.Column(db.Boolean, default=True)
    description = db.Column(db.String(255), nullable=True, default='')

class UserPrompt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=False)
    config_json = db.Column(db.Text, nullable=False) 

class SavedChat(db.Model):
    __tablename__ = 'saved_chat'
    id = db.Column(db.Integer, primary_key=True)
    chat_id = db.Column(db.String(100), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=False)
    module = db.Column(db.String(50), nullable=False)
    messages = db.Column(db.Text, nullable=False)
    username = db.Column(db.String(100), nullable=True)
    is_pinned = db.Column(db.Boolean, default=False)
    tag_icon = db.Column(db.String(50), nullable=True, default='forum')
    tag_color = db.Column(db.String(30), nullable=True, default='#006494')
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())
    updated_at = db.Column(db.DateTime, default=db.func.current_timestamp())

class AiUsageLog(db.Model):
    __tablename__ = 'ai_usage_log'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', ondelete='CASCADE'), nullable=True)
    username = db.Column(db.String(100), nullable=False, index=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    module = db.Column(db.String(50), default='Nexus Studio')
    conversion_type = db.Column(db.String(20), default='code')  # 'document' or 'code'
    target_format = db.Column(db.String(100), nullable=True)
    model_name = db.Column(db.String(100), nullable=False)
    thinking_level = db.Column(db.String(10), nullable=True)
    provider_type = db.Column(db.String(50), nullable=True)
    input_tokens = db.Column(db.Integer, default=0)
    output_tokens = db.Column(db.Integer, default=0)
    total_tokens = db.Column(db.Integer, default=0)
    cost_usd = db.Column(db.Float, default=0.0)
    projected_tokens = db.Column(db.Integer, nullable=True)
    projected_cost_usd = db.Column(db.Float, nullable=True)
    details = db.Column(db.String(255), nullable=True)

class WorkflowDefinition(db.Model):
    __tablename__ = 'workflow_definition'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), unique=True, nullable=False, index=True)
    description = db.Column(db.String(500), nullable=True, default='')
    meta_prompt = db.Column(db.Text, nullable=True, default='')
    config_json = db.Column(db.Text, nullable=False, default='{}')
    created_by = db.Column(db.String(100), nullable=True, default='admin')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    is_enabled = db.Column(db.Boolean, default=True)
    tag_icon = db.Column(db.String(50), nullable=True, default='account_tree')
    tag_color = db.Column(db.String(30), nullable=True, default='#006494')
    is_pinned = db.Column(db.Boolean, default=False)

class WorkflowRun(db.Model):
    __tablename__ = 'workflow_run'
    id = db.Column(db.Integer, primary_key=True)
    run_uid = db.Column(db.String(64), unique=True, nullable=False, index=True)
    workflow_id = db.Column(db.Integer, db.ForeignKey('workflow_definition.id', ondelete='SET NULL'), nullable=True)
    workflow_name = db.Column(db.String(150), nullable=False)
    status = db.Column(db.String(40), default='Running', index=True)  # Running, WaitingApproval, Completed, Failed
    triggered_by = db.Column(db.String(100), nullable=False, default='admin')
    trigger_source = db.Column(db.String(30), default='UI')  # UI, CLI, REST_API
    current_node_id = db.Column(db.String(100), nullable=True)
    context_json = db.Column(db.Text, default='{}')
    logs_json = db.Column(db.Text, default='[]')
    review_token = db.Column(db.String(100), unique=True, nullable=True, index=True)
    started_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)

class BulkRunnerState(db.Model):
    __tablename__ = 'bulk_runner_state'
    username = db.Column(db.String(100), primary_key=True)
    is_running = db.Column(db.Boolean, default=False)
    is_paused = db.Column(db.Boolean, default=False)
    stop_requested = db.Column(db.Boolean, default=False)
    worker_heartbeat = db.Column(db.Float, default=0.0)
    settings_json = db.Column(db.Text, default='{}')
    session_json = db.Column(db.Text, default='{}')
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class BulkQueueItem(db.Model):
    __tablename__ = 'bulk_queue_item'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), nullable=False, index=True)
    task_id = db.Column(db.String(64), nullable=False, index=True)
    sort_order = db.Column(db.Integer, default=0)
    status = db.Column(db.String(30), default='Ready', index=True)
    task_json = db.Column(db.Text, nullable=False, default='{}')
    code_content = db.Column(db.Text, nullable=True)
    output_text = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

# Currency exchange rates relative to USD
CURRENCY_RATES = {
    'USD': {'symbol': '$', 'rate': 1.0, 'name': 'US Dollar'},
    'EUR': {'symbol': '€', 'rate': 0.92, 'name': 'Euro'},
    'GBP': {'symbol': '£', 'rate': 0.79, 'name': 'British Pound'},
    'JPY': {'symbol': '¥', 'rate': 152.0, 'name': 'Japanese Yen'},
    'SGD': {'symbol': 'S$', 'rate': 1.34, 'name': 'Singapore Dollar'},
    'PHP': {'symbol': '₱', 'rate': 58.0, 'name': 'Philippine Peso'},
    'AUD': {'symbol': 'A$', 'rate': 1.52, 'name': 'Australian Dollar'},
    'CAD': {'symbol': 'C$', 'rate': 1.38, 'name': 'Canadian Dollar'},
    'INR': {'symbol': '₹', 'rate': 84.0, 'name': 'Indian Rupee'},
    'CNY': {'symbol': '¥', 'rate': 7.25, 'name': 'Chinese Yuan'},
    'CHF': {'symbol': 'CHF', 'rate': 0.88, 'name': 'Swiss Franc'}
}

def get_model_token_rates(model_name):
    m = (model_name or '').lower()
    if 'nova-micro' in m:
        return 0.035, 0.14
    elif 'nova-lite' in m:
        return 0.06, 0.24
    elif 'nova-pro' in m:
        return 0.80, 3.20
    elif 'flash' in m:
        return 0.075, 0.30
    elif 'pro' in m or 'opus' in m:
        return 1.25, 5.00
    elif 'gpt-4o-mini' in m:
        return 0.15, 0.60
    elif 'gpt-4o' in m or 'chatgpt-4' in m:
        return 2.50, 10.00
    elif 'claude-3-5-sonnet' in m or 'sonnet' in m:
        return 3.00, 15.00
    elif 'haiku' in m:
        return 0.25, 1.25
    else:
        return 0.10, 0.40

def calc_cost_usd(model_name, input_tokens, output_tokens, provider_type=None):
    if provider_type in ('ollama', 'vllm'):
        return 0.0
    in_rate, out_rate = get_model_token_rates(model_name)
    cost = (input_tokens * in_rate / 1_000_000.0) + (output_tokens * out_rate / 1_000_000.0)
    return round(cost, 6)

def format_currency_cost(cost_usd, currency_code='USD'):
    cur = (currency_code or 'USD').upper()
    c_info = CURRENCY_RATES.get(cur, CURRENCY_RATES['USD'])
    val = cost_usd * c_info['rate']
    return {
        'currency': cur,
        'symbol': c_info['symbol'],
        'amount': round(val, 6),
        'formatted': f"{c_info['symbol']}{val:.4f} {cur}" if val < 1 else f"{c_info['symbol']}{val:.2f} {cur}"
    }

# ---------------------------------------------------------------------------
# Output languages (single source of truth for all language dropdowns)
# ---------------------------------------------------------------------------
OUTPUT_LANGUAGES = [
    'English', 'Spanish', 'French', 'German', 'Italian', 'Portuguese', 'Dutch',
    'Swedish', 'Norwegian', 'Danish', 'Finnish', 'Polish', 'Czech', 'Hungarian',
    'Romanian', 'Greek', 'Turkish', 'Russian', 'Ukrainian', 'Arabic', 'Hebrew',
    'Hindi', 'Bengali', 'Tamil', 'Urdu', 'Japanese', 'Korean',
    'Chinese (Simplified)', 'Chinese (Traditional)', 'Thai', 'Vietnamese',
    'Indonesian', 'Malay', 'Filipino (Tagalog)'
]
# Scripts that typically need noticeably more tokens per word than Latin text
HIGH_TOKEN_LANGUAGES = {
    'Japanese', 'Korean', 'Chinese (Simplified)', 'Chinese (Traditional)', 'Thai',
    'Arabic', 'Hebrew', 'Hindi', 'Bengali', 'Tamil', 'Urdu', 'Greek', 'Russian', 'Ukrainian'
}

DEFAULT_LANGUAGE_CODES = {
    'English': 'en', 'Spanish': 'es', 'French': 'fr', 'German': 'de', 'Italian': 'it',
    'Portuguese': 'pt', 'Dutch': 'nl', 'Swedish': 'sv', 'Norwegian': 'no', 'Danish': 'da',
    'Finnish': 'fi', 'Polish': 'pl', 'Czech': 'cs', 'Hungarian': 'hu', 'Romanian': 'ro',
    'Greek': 'el', 'Turkish': 'tr', 'Russian': 'ru', 'Ukrainian': 'uk', 'Arabic': 'ar',
    'Hebrew': 'he', 'Hindi': 'hi', 'Bengali': 'bn', 'Tamil': 'ta', 'Urdu': 'ur',
    'Japanese': 'ja', 'Korean': 'ko', 'Chinese (Simplified)': 'zh-Hans',
    'Chinese (Traditional)': 'zh-Hant', 'Thai': 'th', 'Vietnamese': 'vi',
    'Indonesian': 'id', 'Malay': 'ms', 'Filipino (Tagalog)': 'fil'
}

def is_high_token_language(lang_name):
    if not lang_name:
        return False
    try:
        lang_obj = LanguageConfig.query.filter_by(name=lang_name).first()
        if lang_obj:
            return bool(lang_obj.is_high_token)
    except Exception:
        pass
    return lang_name in HIGH_TOKEN_LANGUAGES

# ---------------------------------------------------------------------------
# AI model thinking levels
# ---------------------------------------------------------------------------
THINKING_LEVELS = ['Low', 'Medium', 'High']
# Extra (billed-as-output) reasoning tokens, as a fraction of the visible output
THINKING_OUTPUT_MULTIPLIER = {'Low': 0.2, 'Medium': 0.6, 'High': 1.5}
GEMINI_25_THINKING_BUDGET = {'Low': 1024, 'Medium': 8192, 'High': 24576}
CLAUDE_THINKING_BUDGET = {'Low': 2048, 'Medium': 6000, 'High': 16000}

def normalize_thinking_level(level):
    lvl = (level or '').strip().capitalize()
    return lvl if lvl in THINKING_LEVELS else 'Medium'

def model_display_label(name, thinking_level):
    return f"{name} ({normalize_thinking_level(thinking_level)})"

def resolve_model_selection(model_choice, model_id=None, fmt=None):
    """Return (model_name, thinking_level, model_config_or_None) for a request."""
    m = None
    if model_id not in (None, '', 'Auto', 'auto'):
        try:
            m = db.session.get(ModelConfig, int(model_id))
        except (TypeError, ValueError):
            m = None
    if m:
        return m.name, normalize_thinking_level(m.thinking_level), m

    active_provider = AiProvider.query.filter_by(is_active=True).first()
    name = (model_choice or '').strip()

    if not name or name.lower() == 'auto':
        # 1. Try FormatConfig.default_ai_model if it matches the active provider (or no active provider restriction)
        fmt_model_name = (fmt.default_ai_model.strip() if (fmt and fmt.default_ai_model and fmt.default_ai_model.strip()) else '')
        if fmt_model_name:
            fmt_m = ModelConfig.query.filter_by(name=fmt_model_name, enabled=True).first()
            if not active_provider or (fmt_m and fmt_m.provider_id == active_provider.id):
                return fmt_model_name, normalize_thinking_level(fmt_m.thinking_level if fmt_m else None), fmt_m

        # 2. Try active provider's default enabled model, then first enabled model for active provider
        if active_provider:
            m = (
                ModelConfig.query.filter_by(provider_id=active_provider.id, enabled=True, is_default=True).first()
                or ModelConfig.query.filter_by(provider_id=active_provider.id, enabled=True).order_by(ModelConfig.id.asc()).first()
                or ModelConfig.query.filter_by(provider_id=active_provider.id).order_by(ModelConfig.id.asc()).first()
            )
            if m:
                return m.name, normalize_thinking_level(m.thinking_level), m

        # 3. Fallback to any enabled default model, then DEFAULT_AI_MODEL
        m = ModelConfig.query.filter_by(enabled=True, is_default=True).first()
        if m:
            return m.name, normalize_thinking_level(m.thinking_level), m
        name = DEFAULT_AI_MODEL

    m = ModelConfig.query.filter_by(name=name, provider_id=active_provider.id).first() if active_provider else None
    if not m:
        m = ModelConfig.query.filter_by(name=name).first()
    return name, normalize_thinking_level(m.thinking_level if m else None), m

# ---------------------------------------------------------------------------
# Artefact-aware token / cost projection
# ---------------------------------------------------------------------------
PROMPT_OVERHEAD_TOKENS = 1200   # guardrails, authorship rules, output-format instructions
IMAGE_TOKENS = 258
ARTEFACT_PROFILES = {
    'spec_document': {'label': 'Specification document (template-driven)', 'base': 4000, 'ratio': 0.6, 'min': 3000, 'max': 16000},
    'document':      {'label': 'General document',                         'base': 1500, 'ratio': 0.4, 'min': 1200, 'max': 12000},
    'review':        {'label': 'Review / analysis',                        'base': 800,  'ratio': 0.25, 'min': 800, 'max': 6000},
    'code':          {'label': 'Code conversion',                          'base': 300,  'ratio': 1.1, 'min': 600,  'max': 16000},
    'unit_test':     {'label': 'Unit test generation',                     'base': 500,  'ratio': 1.5, 'min': 1000, 'max': 16000},
    'script':        {'label': 'Shell script',                             'base': 200,  'ratio': 0.9, 'min': 400,  'max': 8000},
}

def classify_artefact(fmt, action):
    a = (action or '').lower()
    ftype = (fmt.type if fmt else '') or ''
    if a == 'review only' or a.startswith('review'):
        return 'review'
    if 'unit test' in a or '(tut)' in a or ' tut' in a or 'test framework' in a:
        return 'unit_test'
    if ftype == 'doc' or any(k in a for k in ['brd', 'fsd', 'tsd', 'specification', 'document', 'summary', 'report']):
        if (fmt and fmt.template_path) or any(k in a for k in ['brd', 'fsd', 'tsd', 'specification']):
            return 'spec_document'
        return 'document'
    if 'shell' in a or a.endswith('script') and 'python' not in a and 'java' not in a:
        return 'script'
    return 'code'

def is_document_artefact(fmt, action):
    return classify_artefact(fmt, action) in ('spec_document', 'document', 'review')

# --- DEFAULT OUTPUT FILENAME ---
# Supported placeholders in an Artefact Type's "Default Output Filename":
#   {TargetOutputFormat}, {SourceFileName}, {ext}, {Date} (YYYY-MM-DD), {DateTime} (YYYYMMDD_HHMMSS)
_EXT_PLACEHOLDER_RE = re.compile(r'\.?\{ext\}', re.IGNORECASE)
_LITERAL_EXT_RE = re.compile(r'\.([A-Za-z0-9]{1,10})$')
_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')

def _source_stem(source_name):
    """Return the bare file name (no folder, no extension) of a source reference."""
    s = (source_name or '').strip()
    m = re.match(r'^---\s*Source:\s*(.+?)\s*---', s)
    if m:
        s = m.group(1)
    s = s.replace('[Server path:', '').replace('[SERVER_FILE:', '').rstrip(']').strip()
    s = s.replace('\\', '/').rstrip('/').split('/')[-1]
    return re.sub(r'\.[^.]+$', '', s).strip()

def _source_ref_label(ref):
    """Short label for a source reference (inline sources carry their full content)."""
    s = str(ref or '').strip()
    first = s.split('\n', 1)[0].strip()
    m = re.match(r'^---\s*Source:\s*(.+?)\s*---', first)
    return m.group(1) if m else first[:200]

def output_filename_pattern(fmt, action, has_source=True):
    """The Default Output Filename configured for the Artefact Type, or the system default."""
    pattern = (fmt.default_output_filename or '').strip() if fmt else ''
    if pattern:
        return pattern
    return '{TargetOutputFormat} - {SourceFileName}' if has_source else '{TargetOutputFormat}'

def output_filename_fixed_ext(pattern):
    """Literal extension mandated by the pattern (e.g. 'tut' for '{SourceFileName}.tut'), else None."""
    if not pattern or _EXT_PLACEHOLDER_RE.search(pattern):
        return None
    m = _LITERAL_EXT_RE.search(pattern.strip())
    return m.group(1) if m else None

def build_output_filename(fmt, action, source_name='', ext=None):
    """Resolve the Artefact Type's Default Output Filename.

    - ext=None returns the name without the dynamic extension (a literal extension
      mandated by the pattern is kept).
    - A literal extension in the pattern always wins over the requested ext.
    Returns (filename, fixed_ext).
    """
    stem = _source_stem(source_name)
    pattern = output_filename_pattern(fmt, action, has_source=bool(stem))
    fixed_ext = output_filename_fixed_ext(pattern)
    now = datetime.now()
    name = pattern
    if fixed_ext:
        name = name[: -(len(fixed_ext) + 1)]
    else:
        name = _EXT_PLACEHOLDER_RE.sub('', name)
    name = re.sub(r'\{TargetOutputFormat\}', lambda _: action or '', name, flags=re.IGNORECASE)
    name = re.sub(r'\{SourceFileName\}', lambda _: stem, name, flags=re.IGNORECASE)
    name = re.sub(r'\{DateTime\}', lambda _: now.strftime('%Y%m%d_%H%M%S'), name, flags=re.IGNORECASE)
    name = re.sub(r'\{Date\}', lambda _: now.strftime('%Y-%m-%d'), name, flags=re.IGNORECASE)
    name = _UNSAFE_FILENAME_CHARS_RE.sub('_', name)
    name = re.sub(r'\s+-\s*$|^\s*-\s+', '', name).strip(' ._') or (action or 'output')
    final_ext = fixed_ext or (ext.lstrip('.') if ext else None)
    return (f"{name}.{final_ext}" if final_ext else name), fixed_ext

_template_text_cache = {}

def resolve_template_file(template_path):
    if not template_path:
        return None
    for opt in [
        os.path.join(app.root_path, 'static', 'templates', template_path),
        os.path.join(app.root_path, 'static', 'templates', template_path.lstrip('/')),
        os.path.join(app.root_path, template_path.lstrip('/')),
        template_path,
    ]:
        if os.path.isfile(opt):
            return opt
    return None

def read_template_for_prompt(path):
    """Template content as given to the AI. For .docx templates a structure-preserving
    outline (heading levels + numbering, tables with their columns, lists, placeholders)
    is used, because plain text extraction loses the layout the output must follow."""
    if path and path.lower().endswith('.docx'):
        try:
            outline = extract_docx_template_outline(path)
            if outline:
                return outline
        except Exception as e:
            print(f"Template outline extraction failed for {path}: {e}; falling back to plain text.")
    return read_any_file(path)

def get_template_token_count(fmt):
    path = resolve_template_file(fmt.template_path) if fmt else None
    if not path:
        return 0
    try:
        key = (path, os.path.getmtime(path))
        if key not in _template_text_cache:
            _template_text_cache[key] = len(read_template_for_prompt(path) or '') // 4
        return _template_text_cache[key]
    except Exception:
        return 0

def estimate_artefact_usage(model_name, thinking_level, fmt, action, source_chars, images_count=0, language=''):
    """General, artefact-type-aware projection. Actual usage is recorded after generation."""
    category = classify_artefact(fmt, action)
    prof = ARTEFACT_PROFILES[category]
    source_tokens = max(0, int(source_chars) // 4)
    template_tokens = get_template_token_count(fmt)
    input_tokens = source_tokens + template_tokens + PROMPT_OVERHEAD_TOKENS + int(images_count) * IMAGE_TOKENS

    output_tokens = int(prof['base'] + prof['ratio'] * source_tokens)
    output_tokens = max(prof['min'], min(prof['max'], output_tokens))
    lang = (language or (fmt.target_language if fmt else '') or '').strip()
    if is_high_token_language(lang):
        output_tokens = int(output_tokens * (1.4 if category in ('spec_document', 'document', 'review') else 1.05))

    level = normalize_thinking_level(thinking_level)
    thinking_tokens = int(output_tokens * THINKING_OUTPUT_MULTIPLIER[level])
    billed_output = output_tokens + thinking_tokens
    total = input_tokens + billed_output
    cost_usd = calc_cost_usd(model_name, input_tokens, billed_output)
    return {
        'category': category,
        'category_label': prof['label'],
        'model': model_name,
        'thinking_level': level,
        'input_tokens': input_tokens,
        'template_tokens': template_tokens,
        'output_tokens': output_tokens,
        'thinking_tokens': thinking_tokens,
        'total_tokens': total,
        'total_tokens_low': int(total * 0.6),
        'total_tokens_high': int(total * 1.6),
        'cost_usd': cost_usd,
        'cost_usd_low': round(cost_usd * 0.6, 6),
        'cost_usd_high': round(cost_usd * 1.6, 6),
    }

# ---------------------------------------------------------------------------
# Template-driven preview styling (Nexus Studio Output Preview)
# ---------------------------------------------------------------------------
_template_style_cache = {}

def _docx_rpr_props(xml_fragment):
    props = {}
    if not xml_fragment:
        return props
    m = re.search(r'<w:rFonts[^>]*w:ascii="([^"]+)"', xml_fragment)
    if m: props['font'] = m.group(1)
    m = re.search(r'<w:sz w:val="(\d+)"', xml_fragment)
    if m: props['size_pt'] = int(m.group(1)) / 2.0
    m = re.search(r'<w:color w:val="([0-9A-Fa-f]{6})"', xml_fragment)
    if m: props['color'] = '#' + m.group(1)
    if re.search(r'<w:b/>|<w:b w:val="(?:1|true)"', xml_fragment): props['bold'] = True
    if re.search(r'<w:i/>|<w:i w:val="(?:1|true)"', xml_fragment): props['italic'] = True
    return props

def _docx_style(styles_xml, style_id):
    m = re.search(r'<w:style [^>]*w:styleId="%s".*?</w:style>' % re.escape(style_id), styles_xml, re.S)
    return m.group(0) if m else ''

def _docx_part_text(xml):
    tokens = [t.strip() for t in re.findall(r'<w:t[^>]*>([^<]*)</w:t>', xml or '')]
    # Drop empty runs and bare page-number field results (e.g. "13")
    text = ' '.join(t for t in tokens if t and not t.isdigit())
    return re.sub(r'\s+', ' ', text).strip()

def _css_block(selector, props, extra=''):
    rules = []
    if props.get('font'): rules.append(f"font-family: '{props['font']}', 'Segoe UI', Arial, sans-serif")
    if props.get('size_pt'): rules.append(f"font-size: {props['size_pt']}pt")
    if props.get('color'): rules.append(f"color: {props['color']}")
    if props.get('bold'): rules.append('font-weight: 700')
    if props.get('italic'): rules.append('font-style: italic')
    return f"{selector} {{ {'; '.join(rules)}{'; ' if rules and extra else ''}{extra} }}\n"

def extract_docx_preview_style(path):
    import base64
    z = zipfile.ZipFile(path)
    names = z.namelist()
    styles = z.read('word/styles.xml').decode('utf-8', errors='ignore') if 'word/styles.xml' in names else ''
    document = z.read('word/document.xml').decode('utf-8', errors='ignore') if 'word/document.xml' in names else ''
    theme = z.read('word/theme/theme1.xml').decode('utf-8', errors='ignore') if 'word/theme/theme1.xml' in names else ''

    theme_font = None
    m = re.search(r'<a:minorFont>\s*<a:latin typeface="([^"]+)"', theme)
    if m: theme_font = m.group(1)
    defaults = _docx_rpr_props((re.search(r'<w:docDefaults>.*?</w:docDefaults>', styles, re.S) or [''])[0] if styles else '')
    normal = _docx_rpr_props(_docx_style(styles, 'Normal'))
    body = {'font': normal.get('font') or defaults.get('font') or theme_font or 'Calibri',
            'size_pt': normal.get('size_pt') or defaults.get('size_pt') or 10,
            'color': normal.get('color') or defaults.get('color') or '#1a1a1a'}

    css = ''
    for tag, sid, fallback_size in [('h1', 'Heading1', 16), ('h2', 'Heading2', 14), ('h3', 'Heading3', 12), ('h4', 'Heading4', 11)]:
        p = _docx_rpr_props(_docx_style(styles, sid))
        p.setdefault('font', body['font']); p.setdefault('size_pt', fallback_size); p.setdefault('color', body['color']); p.setdefault('bold', True)
        css += _css_block(tag, p, 'margin: 1.1em 0 0.35em 0; line-height: 1.25')
    title = _docx_rpr_props(_docx_style(styles, 'Title'))
    if title:
        title.setdefault('font', body['font']); title.setdefault('color', body['color'])
        css += _css_block('.doc-title, h1.title', title, 'margin: 0 0 0.6em 0')

    border = '#c0c0c0'
    m = re.search(r'<w:insideH [^>]*w:color="([0-9A-Fa-f]{6})"', _docx_style(styles, 'TableGrid'))
    if m: border = '#' + m.group(1)
    accent = None
    m = re.search(r'<a:accent1>\s*<a:srgbClr val="([0-9A-Fa-f]{6})"', theme)
    if m: accent = '#' + m.group(1)

    # Page geometry: the body's main section is the LAST sectPr in document.xml
    page_w_mm, margins = 210.0, [25.4, 25.4, 25.4, 25.4]
    sizes = re.findall(r'<w:pgSz [^>]*w:w="(\d+)"', document)
    if sizes: page_w_mm = round(int(sizes[-1]) / 56.7, 1)
    mars = re.findall(r'<w:pgMar ([^>]*)/>', document)
    if mars:
        attrs = dict(re.findall(r'w:(\w+)="(\d+)"', mars[-1]))
        margins = [round(int(attrs.get(k, 1440)) / 56.7, 1) for k in ('top', 'right', 'bottom', 'left')]

    # Header (logo + text) / footer text from the main section's default references
    header_html = footer_html = ''
    rels = z.read('word/_rels/document.xml.rels').decode('utf-8', errors='ignore') if 'word/_rels/document.xml.rels' in names else ''
    rel_map = dict(re.findall(r'Id="([^"]+)"[^>]*Target="([^"]+)"', rels))
    rel_map.update({k: v for v, k in re.findall(r'Target="([^"]+)"[^>]*Id="([^"]+)"', rels)})
    sects = re.findall(r'<w:sectPr.*?</w:sectPr>', document, re.S)

    def ref_part(kind):
        # Sections inherit headers/footers from previous sections, so search from the
        # last section backwards, preferring 'default', then 'first', then 'even'.
        refs = []
        for sect in reversed(sects):
            for tag in re.findall(r'<w:%sReference [^>]*/>' % kind, sect):
                t = re.search(r'w:type="([^"]+)"', tag)
                rid = re.search(r'r:id="([^"]+)"', tag)
                if rid:
                    refs.append((t.group(1) if t else 'default', rid.group(1)))
        for wanted in ('default', 'first', 'even'):
            for t, rid in refs:
                target = rel_map.get(rid)
                if t == wanted and target:
                    return 'word/' + target.lstrip('/')
        return None

    hdr_part = ref_part('header')
    if hdr_part and hdr_part in names:
        hxml = z.read(hdr_part).decode('utf-8', errors='ignore')
        logo = ''
        hrels_name = hdr_part.replace('word/', 'word/_rels/') + '.rels'
        if hrels_name in names:
            hrels = z.read(hrels_name).decode('utf-8', errors='ignore')
            hmap = dict(re.findall(r'Id="([^"]+)"[^>]*Target="([^"]+)"', hrels))
            hmap.update({k: v for v, k in re.findall(r'Target="([^"]+)"[^>]*Id="([^"]+)"', hrels)})
            for rid in re.findall(r'r:embed="([^"]+)"', hxml):
                tgt = hmap.get(rid, '')
                media = 'word/' + tgt.lstrip('/') if tgt and not tgt.startswith('word/') else tgt
                ext = media.lower().rsplit('.', 1)[-1] if media else ''
                if media in names and ext in ('png', 'jpg', 'jpeg', 'gif'):
                    mime = 'image/png' if ext == 'png' else ('image/gif' if ext == 'gif' else 'image/jpeg')
                    logo = f'<img src="data:{mime};base64,{base64.b64encode(z.read(media)).decode()}" alt="logo">'
                    break
        htext = html_lib_escape(_docx_part_text(hxml))
        if logo or htext:
            header_html = f'<div class="tpl-header">{logo}<span>{htext}</span></div>'
    ftr_part = ref_part('footer')
    if ftr_part and ftr_part in names:
        ftext = html_lib_escape(_docx_part_text(z.read(ftr_part).decode('utf-8', errors='ignore')))
        if ftext:
            footer_html = f'<div class="tpl-footer">{ftext}</div>'

    page_css = (
        f".page {{ width: {page_w_mm}mm; padding: {margins[0]}mm {margins[1]}mm {margins[2]}mm {margins[3]}mm; }}\n"
        + _css_block('.page', body, 'line-height: 1.45')
        + f"table {{ border-collapse: collapse; width: 100%; margin: 10px 0; }}\n"
        + f"th, td {{ border: 1px solid {border}; padding: 4px 7px; vertical-align: top; text-align: left; }}\n"
        + f"th {{ background: {accent or '#f2f2f2'}; color: {'#ffffff' if accent else 'inherit'}; font-weight: 700; }}\n"
        + (f"a {{ color: {accent}; }}\n" if accent else '')
    )
    return {'kind': 'docx', 'css': page_css + css, 'header_html': header_html, 'footer_html': footer_html}

def html_lib_escape(text):
    import html as _h
    return _h.escape(text or '')

def get_template_preview_style(fmt):
    """Return the styling the Output Preview should use for this artefact type."""
    path = resolve_template_file(fmt.template_path) if fmt else None
    is_doc = is_document_artefact(fmt, fmt.name if fmt else '')
    result = {'kind': 'none', 'is_document': is_doc, 'css': '', 'header_html': '', 'footer_html': '',
              'template_name': os.path.basename(path) if path else ''}
    if not path:
        return result
    try:
        key = (path, os.path.getmtime(path))
        if key in _template_style_cache:
            return {**result, **_template_style_cache[key]}
        ext = path.lower().rsplit('.', 1)[-1]
        style = {}
        if ext == 'docx':
            style = extract_docx_preview_style(path)
        elif ext in ('html', 'htm'):
            with open(path, 'r', encoding='utf-8', errors='ignore') as fh:
                raw = fh.read()
            style = {'kind': 'html', 'css': '\n'.join(re.findall(r'<style[^>]*>([\s\S]*?)</style>', raw, re.I))}
        else:
            style = {'kind': 'text'}
        _template_style_cache[key] = style
        return {**result, **style}
    except Exception as e:
        print(f"Failed to extract template preview style from {path}: {e}")
        return result

# ---------------------------------------------------------------------------
# AI provider usage limits (hourly / weekly, tokens)
# ---------------------------------------------------------------------------
# Defaults used until real plan limits are configured. Override per provider type
# in config.properties (e.g. LIMIT_GEMINI_HOURLY_TOKENS=2000000) or, in future,
# per provider record (AiProvider.hourly_token_limit / weekly_token_limit).
PROVIDER_DEFAULT_LIMITS = {
    'gemini':  {'hourly': 1_000_000, 'weekly': 50_000_000},
    'chatgpt': {'hourly': 1_000_000, 'weekly': 50_000_000},
    'claude':  {'hourly': 1_000_000, 'weekly': 50_000_000},
    'bedrock': {'hourly': 2_000_000, 'weekly': 100_000_000},
    'ollama':  {'hourly': 10_000_000, 'weekly': 500_000_000},
    'vllm':    {'hourly': 10_000_000, 'weekly': 500_000_000},
}
USAGE_ALERT_REMAINING_PCT = 10

def _normalize_local_provider_url(provider_type, base_url):
    """Build the chat completion endpoint URL for local providers (Ollama / vLLM)."""
    raw = (base_url or '').strip().rstrip('/')
    if provider_type == 'vllm':
        if not raw:
            return 'http://localhost:8000/v1/chat/completions'
        if raw.endswith('/chat/completions'):
            return raw
        if raw.endswith('/v1'):
            return f"{raw}/chat/completions"
        return f"{raw}/v1/chat/completions"
    # ollama
    if not raw:
        return 'http://localhost:11434/api/chat'
    if raw.endswith('/v1/chat/completions') or raw.endswith('/api/chat'):
        return raw
    if raw.endswith('/v1'):
        return f"{raw}/chat/completions"
    return f"{raw}/api/chat"

def get_provider_limits(provider):
    ptype = (provider.provider_type if provider else 'gemini') or 'gemini'
    base = dict(PROVIDER_DEFAULT_LIMITS.get(ptype, PROVIDER_DEFAULT_LIMITS['gemini']))
    source = 'provider'
    props = globals().get('_config_props') or {}
    for window in ('hourly', 'weekly'):
        key = f"LIMIT_{ptype.upper()}_{window.upper()}_TOKENS"
        val = os.environ.get(key, props.get(key))
        if val:
            try: base[window] = int(val)
            except ValueError: pass
    if provider is not None:
        if provider.hourly_token_limit:
            base['hourly'] = int(provider.hourly_token_limit); source = 'admin'
        if provider.weekly_token_limit:
            base['weekly'] = int(provider.weekly_token_limit); source = 'admin'
    return base, source

def post_json_with_thinking_fallback(url, headers, payload_with_thinking, payload_plain):
    """POST JSON with thinking parameters; on HTTP 400 (parameter unsupported by the
    model) retry once without them. Returns (result_json, thinking_applied)."""
    import urllib.request
    import urllib.error
    import json as _json

    def _post(payload):
        req = urllib.request.Request(url, data=_json.dumps(payload).encode('utf-8'), headers=headers)
        with urllib.request.urlopen(req) as resp:
            return _json.loads(resp.read().decode('utf-8'))

    try:
        return _post(payload_with_thinking), True
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise
        print(f"Thinking parameters rejected by provider (HTTP 400); retrying without them.")
    return _post(payload_plain), False

def invoke_aws_bedrock_converse(model_id, prompt, extracted_images=None, thinking_level='Medium', api_key='', org_id='', base_url=''):
    """Invoke AWS Bedrock using the unified Converse API via boto3.
    - Uses EC2 IAM Role automatically when api_key is blank.
    - Supports optional ACCESS_KEY_ID:SECRET_ACCESS_KEY[:SESSION_TOKEN] in api_key.
    - Uses org_id (if set) as the AWS region (defaults to AWS_REGION or ap-south-1).
    """
    import boto3
    from botocore.config import Config as BotoConfig

    region = (org_id or '').strip()
    if not region and base_url and not base_url.startswith(('http://', 'https://')):
        region = base_url.strip()
    if not region:
        region = os.environ.get('AWS_REGION', os.environ.get('AWS_DEFAULT_REGION', 'ap-south-1'))

    client_kwargs = {
        'service_name': 'bedrock-runtime',
        'region_name': region,
        'config': BotoConfig(read_timeout=600, connect_timeout=30, retries={'max_attempts': 2})
    }
    if base_url and base_url.startswith(('http://', 'https://')):
        client_kwargs['endpoint_url'] = base_url.strip()

    raw_key = (api_key or '').strip()
    if raw_key and ':' in raw_key:
        parts = raw_key.split(':', 2)
        client_kwargs['aws_access_key_id'] = parts[0].strip()
        client_kwargs['aws_secret_access_key'] = parts[1].strip()
        if len(parts) == 3 and parts[2].strip():
            client_kwargs['aws_session_token'] = parts[2].strip()

    client = boto3.client(**client_kwargs)

    content_blocks = [{"text": prompt}]
    if extracted_images:
        mime_to_fmt = {
            'image/png': 'png',
            'image/jpeg': 'jpeg',
            'image/gif': 'gif',
            'image/webp': 'webp',
        }
        for img in extracted_images[:10]:
            fmt = mime_to_fmt.get(img.get('mime_type'))
            if fmt and img.get('data_b64'):
                content_blocks.append({
                    "image": {
                        "format": fmt,
                        "source": {"bytes": base64.b64decode(img['data_b64'])}
                    }
                })

    messages = [{"role": "user", "content": content_blocks}]
    thinking_applied = False
    m_low = (model_id or '').lower()
    budget = CLAUDE_THINKING_BUDGET.get(normalize_thinking_level(thinking_level), 6000)

    if any(k in m_low for k in ('claude-3-7', 'claude-4', 'sonnet-4', 'opus-4')):
        try:
            resp = client.converse(
                modelId=model_id,
                messages=messages,
                inferenceConfig={"maxTokens": budget + 8192},
                additionalModelRequestFields={
                    "thinking": {"type": "enabled", "budget_tokens": budget}
                }
            )
            thinking_applied = True
        except Exception as e:
            print(f"Bedrock thinking params not supported by {model_id} ({e}); retrying standard converse.")
            resp = client.converse(
                modelId=model_id,
                messages=messages,
                inferenceConfig={"maxTokens": 8192}
            )
    else:
        resp = client.converse(
            modelId=model_id,
            messages=messages,
            inferenceConfig={"maxTokens": 8192}
        )

    out_blocks = resp.get('output', {}).get('message', {}).get('content', [])
    output_text = "".join(b.get('text', '') for b in out_blocks if 'text' in b)
    usage = resp.get('usage', {})
    in_tok = int(usage.get('inputTokens', 0))
    out_tok = int(usage.get('outputTokens', 0))
    tot_tok = int(usage.get('totalTokens', in_tok + out_tok))
    return output_text, in_tok, out_tok, tot_tok, thinking_applied

def _prepare_text_output_for_save(content, file_path):
    """Wrap plain-text/code saved as .html in <pre> so browsers preserve newlines, and normalize text outputs to CRLF for Windows."""
    if content is None:
        return ""
    text = str(content)
    lower_path = (file_path or "").lower()

    if lower_path.endswith(('.html', '.htm')):
        import re
        import html as html_lib
        if not re.search(r'<(?:!doctype|html|head|body|div|p|h[1-6]|table|pre|br|ul|ol|section|article|main)\b', text, re.IGNORECASE):
            escaped = html_lib.escape(text)
            text = (
                "<!DOCTYPE html>\n<html>\n<head><meta charset=\"utf-8\"></head>\n"
                "<body><pre style=\"white-space: pre-wrap; word-wrap: break-word; "
                "font-family: Consolas, 'Courier New', monospace; font-size: 13px; line-height: 1.5; margin: 16px;\">"
                f"{escaped}</pre></body>\n</html>\n"
            )

    # Normalize to CR/LF for Windows compatibility (skip Unix shell scripts)
    if not lower_path.endswith(('.sh', '.bash', '.zsh')):
        text = text.replace('\r\n', '\n').replace('\r', '\n').replace('\n', '\r\n')
    return text

def html_or_text_to_markdown(content):
    if not content:
        return ""
    text = content.strip()
    if not (text.startswith('<') and ('</' in text or '/>' in text or '<!doctype' in text.lower())):
        return text
    
    import re
    import html as html_lib
    text = re.sub(r'<style[^>]*>[\s\S]*?</style>', '', text, flags=re.I)
    text = re.sub(r'<script[^>]*>[\s\S]*?</script>', '', text, flags=re.I)
    text = re.sub(r'<h1[^>]*>(.*?)</h1>', r'\n# \1\n\n', text, flags=re.I | re.S)
    text = re.sub(r'<h2[^>]*>(.*?)</h2>', r'\n## \1\n\n', text, flags=re.I | re.S)
    text = re.sub(r'<h3[^>]*>(.*?)</h3>', r'\n### \1\n\n', text, flags=re.I | re.S)
    text = re.sub(r'<h4[^>]*>(.*?)</h4>', r'\n#### \1\n\n', text, flags=re.I | re.S)
    text = re.sub(r'<h5[^>]*>(.*?)</h5>', r'\n##### \1\n\n', text, flags=re.I | re.S)
    text = re.sub(r'<h6[^>]*>(.*?)</h6>', r'\n###### \1\n\n', text, flags=re.I | re.S)
    text = re.sub(r'<(?:strong|b)[^>]*>(.*?)</(?:strong|b)>', r'**\1**', text, flags=re.I | re.S)
    text = re.sub(r'<(?:em|i)[^>]*>(.*?)</(?:em|i)>', r'*\1*', text, flags=re.I | re.S)
    text = re.sub(r'<pre[^>]*><code[^>]*>(.*?)</code></pre>', r'\n```\n\1\n```\n', text, flags=re.I | re.S)
    text = re.sub(r'<pre[^>]*>(.*?)</pre>', r'\n```\n\1\n```\n', text, flags=re.I | re.S)
    text = re.sub(r'<code[^>]*>(.*?)</code>', r'`\1`', text, flags=re.I | re.S)
    text = re.sub(r'<li[^>]*>(.*?)</li>', r'\n- \1', text, flags=re.I | re.S)
    text = re.sub(r'</?(?:ul|ol)[^>]*>', '\n', text, flags=re.I)
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'<p[^>]*>(.*?)</p>', r'\n\1\n', text, flags=re.I | re.S)
    text = re.sub(r'<hr\s*/?>', '\n---\n', text, flags=re.I)

    def replace_table(match):
        table_html = match.group(0)
        rows = re.findall(r'<tr[^>]*>([\s\S]*?)</tr>', table_html, re.I)
        if not rows: return ''
        md_table_rows = []
        for r_idx, r in enumerate(rows):
            cells = re.findall(r'<(?:td|th)[^>]*>([\s\S]*?)</(?:td|th)>', r, re.I)
            clean_cells = [re.sub(r'<[^>]+>', '', c).strip() for c in cells]
            if clean_cells:
                md_table_rows.append('| ' + ' | '.join(clean_cells) + ' |')
                if r_idx == 0:
                    md_table_rows.append('| ' + ' | '.join(['---'] * len(clean_cells)) + ' |')
        return '\n\n' + '\n'.join(md_table_rows) + '\n\n' if md_table_rows else ''

    text = re.sub(r'<table[^>]*>[\s\S]*?</table>', replace_table, text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = html_lib.unescape(text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

with app.app_context():
    db.create_all()

    for _ddl in [
        "ALTER TABLE format_config ADD COLUMN default_output_filename VARCHAR(255)",
        "ALTER TABLE format_config ADD COLUMN default_references JSON",
        "ALTER TABLE format_config ADD COLUMN default_rag_collections JSON",
        "ALTER TABLE format_config ADD COLUMN target_language VARCHAR(50)",
        "ALTER TABLE format_config ADD COLUMN default_output_type VARCHAR(20) DEFAULT 'html'",
        "ALTER TABLE \"user\" ADD COLUMN preferred_currency VARCHAR(10) DEFAULT 'USD'",
        "ALTER TABLE \"user\" ADD COLUMN meter_reset_at TIMESTAMP",
        "ALTER TABLE model_config ADD COLUMN description VARCHAR(500)",
        "ALTER TABLE model_config ADD COLUMN thinking_level VARCHAR(10) DEFAULT 'Medium'",
        "ALTER TABLE ai_provider ADD COLUMN hourly_token_limit BIGINT",
        "ALTER TABLE ai_provider ADD COLUMN weekly_token_limit BIGINT",
        "ALTER TABLE ai_usage_log ADD COLUMN thinking_level VARCHAR(10)",
        "ALTER TABLE ai_usage_log ADD COLUMN provider_type VARCHAR(50)",
        "ALTER TABLE ai_usage_log ADD COLUMN projected_tokens INTEGER",
        "ALTER TABLE ai_usage_log ADD COLUMN projected_cost_usd FLOAT",
        "ALTER TABLE \"user\" ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
        "ALTER TABLE \"user\" ADD COLUMN last_login_at TIMESTAMP",
        "ALTER TABLE \"user\" ADD COLUMN password_changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
        "ALTER TABLE \"user\" ADD COLUMN email VARCHAR(255) DEFAULT ''",
        "ALTER TABLE \"user\" ADD COLUMN fullname VARCHAR(255) DEFAULT ''",
        "ALTER TABLE \"user\" ADD COLUMN control_panel_position VARCHAR(10) DEFAULT 'right'",
        "ALTER TABLE \"user\" ADD COLUMN default_model VARCHAR(100)",
        "ALTER TABLE \"user\" ADD COLUMN default_persona VARCHAR(100)",
        "ALTER TABLE \"user\" ADD COLUMN advisor_mode BOOLEAN DEFAULT FALSE",
        "ALTER TABLE \"user\" ADD COLUMN show_dashboard_token_meter BOOLEAN DEFAULT TRUE",
        "ALTER TABLE workflow_definition ADD COLUMN is_pinned BOOLEAN DEFAULT FALSE",
        "ALTER TABLE \"user\" ADD COLUMN show_studio_token_meter BOOLEAN DEFAULT TRUE",
        "ALTER TABLE \"user\" ADD COLUMN failed_login_attempts INTEGER DEFAULT 0",
        "ALTER TABLE \"user\" ADD COLUMN is_enabled BOOLEAN DEFAULT TRUE",
        "ALTER TABLE global_settings ADD COLUMN max_failed_login_attempts INTEGER DEFAULT 5",
        "ALTER TABLE global_settings ADD COLUMN gemini_api_key VARCHAR(255)",
        "ALTER TABLE global_settings ADD COLUMN copilot_api_key VARCHAR(255)",
        "ALTER TABLE global_settings ADD COLUMN chatgpt_api_key VARCHAR(255)",
        "ALTER TABLE global_settings ADD COLUMN chatgpt_org_id VARCHAR(255)",
        "ALTER TABLE global_settings ADD COLUMN claude_api_key VARCHAR(255)",
        "ALTER TABLE global_settings ADD COLUMN active_ai_provider VARCHAR(50) DEFAULT 'gemini'",
        "ALTER TABLE global_settings ADD COLUMN inactivity_timeout_minutes INTEGER DEFAULT 30",
        "ALTER TABLE model_config ADD COLUMN enabled BOOLEAN DEFAULT TRUE",
        "ALTER TABLE model_config ADD COLUMN provider_id INTEGER REFERENCES ai_provider(id)",
        "ALTER TABLE persona_config ADD COLUMN enabled BOOLEAN DEFAULT TRUE",
        "ALTER TABLE persona_config ADD COLUMN system_prompt TEXT",
        "ALTER TABLE dlp_pattern_config ADD COLUMN replacement_string VARCHAR(100)",
        "ALTER TABLE format_config ADD COLUMN template_path VARCHAR(500)",
        "ALTER TABLE format_config ADD COLUMN enable_dlp BOOLEAN DEFAULT FALSE",
        "ALTER TABLE format_config ADD COLUMN default_ai_model VARCHAR(100)",
        "ALTER TABLE format_config ADD COLUMN guardrails TEXT",
        "ALTER TABLE role ADD COLUMN description VARCHAR(255) DEFAULT ''",
        "ALTER TABLE role_features ADD COLUMN access_level VARCHAR(20) DEFAULT 'write'",
        "ALTER TABLE workflow_definition ADD COLUMN tag_icon VARCHAR(50) DEFAULT 'account_tree'",
        "ALTER TABLE workflow_definition ADD COLUMN tag_color VARCHAR(30) DEFAULT '#006494'",
        "ALTER TABLE global_settings ADD COLUMN chat_guardrails TEXT",
        "ALTER TABLE global_settings ADD COLUMN chat_system_prompt TEXT",
        "ALTER TABLE global_settings ADD COLUMN chat_allow_web_search BOOLEAN DEFAULT TRUE",
        "ALTER TABLE global_settings ADD COLUMN chat_rag_top_k INTEGER DEFAULT 8",
        "ALTER TABLE saved_chat ADD COLUMN is_pinned BOOLEAN DEFAULT FALSE",
        "ALTER TABLE saved_chat ADD COLUMN tag_icon VARCHAR(50) DEFAULT 'forum'",
        "ALTER TABLE saved_chat ADD COLUMN tag_color VARCHAR(30) DEFAULT '#006494'",
        "ALTER TABLE saved_chat ADD COLUMN updated_at TIMESTAMP",
    ]:
        try:
            db.session.execute(db.text(_ddl))
            db.session.commit()
        except Exception:
            db.session.rollback()

    # Seed default system languages if table is empty
    try:
        if LanguageConfig.query.count() == 0:
            for lang_name in OUTPUT_LANGUAGES:
                is_high = lang_name in HIGH_TOKEN_LANGUAGES
                code = DEFAULT_LANGUAGE_CODES.get(lang_name, '')
                db.session.add(LanguageConfig(
                    name=lang_name,
                    code=code,
                    is_high_token=is_high,
                    enabled=True,
                    description=f"{'High token script; ' if is_high else ''}Standard system language"
                ))
            db.session.commit()
    except Exception:
        db.session.rollback()

    # Clean up removed features
    try:
        db.session.execute(db.text("DROP TABLE IF EXISTS saved_profile"))
        db.session.execute(db.text("DELETE FROM role_features WHERE feature_id IN (SELECT id FROM feature WHERE name = 'Code Converter')"))
        db.session.execute(db.text("DELETE FROM feature WHERE name = 'Code Converter'"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Populate default models if empty
    if not ModelConfig.query.first():
        db.session.add(ModelConfig(name="gemini-2.5-flash", enabled=True, is_default=True))
        db.session.add(ModelConfig(name="gemini-1.5-pro", enabled=True))
        db.session.commit()

    # Populate default formats if empty
    if not FormatConfig.query.first():
        initial_formats = [
            FormatConfig(name="InfoBasic", enabled=True, usage="both", type="code", filename_regex=r"\.(b|bp|h)$", content_regex=r"\b(PROGRAM|SUBROUTINE|GOSUB|RETURN)\b", description="Temenos InfoBasic source code"),
            FormatConfig(name="L3 Java", enabled=True, usage="both", type="code", filename_regex=r"\.java$", content_regex=r"\b(public\s+class|import\s+java)\b", description="L3 Java target platform code"),
            FormatConfig(name="L3 Python", enabled=True, usage="both", type="code", filename_regex=r"\.py$", content_regex=r"\b(def\s+\w+\(|import\s+os|import\s+sys)\b", description="L3 Python scripts"),
            FormatConfig(name="sh shell script", enabled=True, usage="both", type="code", filename_regex=r"\.sh$", content_regex=r"^#!/bin/sh", description="Bourne Shell scripting"),
            FormatConfig(name="k-shell script", enabled=True, usage="both", type="code", filename_regex=r"\.ksh$", content_regex=r"^#!/bin/ksh", description="Korn Shell scripting"),
            FormatConfig(name="bash shell script", enabled=True, usage="both", type="code", filename_regex=r"\.sh$", content_regex=r"^#!/bin/bash", description="Bash Shell scripting"),
            FormatConfig(name="BRD", enabled=True, usage="both", type="doc", filename_regex=r"brd", content_regex=r"(business\s+requirement|business\s+requirements)", description="Business Requirements Document"),
            FormatConfig(name="FSD", enabled=True, usage="both", type="doc", filename_regex=r"fsd", content_regex=r"(functional\s+specification|functional\s+spec)", description="Functional Specification Document"),
            FormatConfig(name="Review only", enabled=True, usage="target", type="both", filename_regex="", content_regex="", description="Generates a structured review rather than code")
        ]
        db.session.bulk_save_objects(initial_formats)
        db.session.commit()

    # Populate default DLP patterns if empty
    if not DlpPatternConfig.query.first():
        db.session.add(DlpPatternConfig(name="Custom ID", regex_pattern=r"\b[A-Z]{3}-\d{4}\b", description="Example custom ID pattern", enabled=True))
        db.session.commit()

    if not GlobalSettings.query.first():
        db.session.add(GlobalSettings(password_expiration_months=6, inactivity_timeout_minutes=30))
        db.session.commit()

    if not AiProvider.query.first():
        settings = GlobalSettings.query.first()
        if settings:
            if settings.gemini_api_key:
                db.session.add(AiProvider(name="Default Gemini", provider_type="gemini", api_key=settings.gemini_api_key, is_active=(settings.active_ai_provider == 'gemini')))
            if settings.chatgpt_api_key:
                db.session.add(AiProvider(name="Default ChatGPT", provider_type="chatgpt", api_key=settings.chatgpt_api_key, org_id=settings.chatgpt_org_id, is_active=(settings.active_ai_provider == 'chatgpt')))
            if settings.claude_api_key:
                db.session.add(AiProvider(name="Default Claude", provider_type="claude", api_key=settings.claude_api_key, is_active=(settings.active_ai_provider == 'claude')))
            if settings.copilot_api_key:
                db.session.add(AiProvider(name="Default Copilot", provider_type="copilot", api_key=settings.copilot_api_key, is_active=False))
            db.session.commit()
        
        if not AiProvider.query.first():
            db.session.add(AiProvider(name="Default Gemini", provider_type="gemini", is_active=True))
            db.session.commit()

    # Dynamic seeding to ensure all Dashboard, File Explorer, and System Administration features exist
    features_to_seed = [
        # Dashboard & Workspace Features
        ('Nexus Studio', 'Access to Nexus Studio (Document & Code Analysis)'),
        ('AI Chat', 'Access to AI RAG Chat on the Dashboard'),
        ('Bulk Upload', 'Access to Bulk Processor Operations'),
        ('Workflow Manager', 'Access to Workflow Manager & Automation Engine'),
        ('File Explorer', 'Access to Server File Explorer'),
        ('Admin Panel', 'Access to System Administration'),
        ('AI Usage & Meter', 'Access to AI Token and Cost Usage Meter'),
        # File Explorer Granular Permissions
        ('File Explorer: Create Folder', 'Permission to create folders in File Explorer'),
        ('File Explorer: Rename Folder', 'Permission to rename folders in File Explorer'),
        ('File Explorer: Delete Folder', 'Permission to delete folders in File Explorer'),
        ('File Explorer: Upload File', 'Permission to upload files in File Explorer'),
        ('File Explorer: Rename File', 'Permission to rename files in File Explorer'),
        ('File Explorer: Delete File', 'Permission to delete files in File Explorer'),
        # System Administration Options
        ('My Preferences', 'Access to My Preferences in System Administration'),
        ('User Management', 'Access to User Access & RBAC'),
        ('Role Management', 'Access to Role Management'),
        ('Artefact Types', 'Access to Artefact Types'),
        ('AI Models', 'Access to AI Models'),
        ('AI Providers', 'Access to AI Providers'),
        ('DLP Patterns', 'Access to DLP Patterns'),
        ('Languages', 'Access to Languages'),
        ('Policies & Quotas', 'Access to Policies & Quotas'),
        ('Chat Settings', 'Access to Chat Settings & Guardrails in System Administration'),
        ('RAG Indexing', 'Monitor and manage SQLite RAG indexing, threads, repair, and backups'),
        ('Audit Logs', 'Access to Audit Logs')
    ]
    newly_seeded_features = set()
    for fname, fdesc in features_to_seed:
        feat = Feature.query.filter_by(name=fname).first()
        if not feat:
            db.session.add(Feature(name=fname, description=fdesc))
            newly_seeded_features.add(fname)
        elif not feat.description:
            feat.description = fdesc
    db.session.commit()

    # Migrate legacy 'Settings' permissions to 'Languages' and 'Policies & Quotas', and remove obsolete features
    legacy_settings = Feature.query.filter_by(name='Settings').first()
    if legacy_settings:
        f_lang = Feature.query.filter_by(name='Languages').first()
        f_pol = Feature.query.filter_by(name='Policies & Quotas').first()
        for rf in RoleFeatures.query.filter_by(feature_id=legacy_settings.id).all():
            for target_f in (f_lang, f_pol):
                if target_f and not RoleFeatures.query.filter_by(role_id=rf.role_id, feature_id=target_f.id).first():
                    db.session.add(RoleFeatures(role_id=rf.role_id, feature_id=target_f.id, access_level=rf.access_level or 'write'))
        RoleFeatures.query.filter_by(feature_id=legacy_settings.id).delete()
        db.session.delete(legacy_settings)
        db.session.commit()

    legacy_personas = Feature.query.filter_by(name='Personas').first()
    if legacy_personas:
        RoleFeatures.query.filter_by(feature_id=legacy_personas.id).delete()
        db.session.delete(legacy_personas)
        db.session.commit()

    # Ensure existing roles have default access_level='write' if NULL
    for rf in RoleFeatures.query.filter((RoleFeatures.access_level == None) | (RoleFeatures.access_level == '')).all():
        rf.access_level = 'write'
    db.session.commit()

    file_explorer_perm_names = (
        'File Explorer: Create Folder',
        'File Explorer: Rename Folder',
        'File Explorer: Delete Folder',
        'File Explorer: Upload File',
        'File Explorer: Rename File',
        'File Explorer: Delete File',
    )

    # Populate default roles and admin user
    if not Role.query.first():
        developer_role = Role(name='Developer', description='Developer workspace access')
        analyst_role = Role(name='Analyst', description='Business & functional analyst access')
        admin_role = Role(name='Admin', description='Full system administrator access')
        db.session.add_all([developer_role, analyst_role, admin_role])
        db.session.commit()
        
        for fname in ('Nexus Studio', 'AI Chat', 'Workflow Manager', 'File Explorer', 'My Preferences', 'AI Usage & Meter') + file_explorer_perm_names:
            feat = Feature.query.filter_by(name=fname).first()
            if feat:
                db.session.add(RoleFeatures(role_id=developer_role.id, feature_id=feat.id, access_level='write'))
                db.session.add(RoleFeatures(role_id=analyst_role.id, feature_id=feat.id, access_level='write'))
        
        # Admin gets all features with Read/Write
        for feat in Feature.query.all():
            db.session.add(RoleFeatures(role_id=admin_role.id, feature_id=feat.id, access_level='write'))
        db.session.commit()

        # Create default admin user
        from werkzeug.security import generate_password_hash
        admin_user = User(username='admin', password_hash=generate_password_hash('admin'), email='admin@opusnexus.ai', fullname='System Administrator', is_enabled=True)
        admin_user.roles = [developer_role, analyst_role, admin_role]
        db.session.add(admin_user)
        db.session.commit()
    else:
        # Ensure Admin role has all newly seeded features without overwriting existing customized access levels
        admin_role = Role.query.filter_by(name='Admin').first()
        if admin_role:
            for feat in Feature.query.all():
                existing_rf = RoleFeatures.query.filter_by(role_id=admin_role.id, feature_id=feat.id).first()
                if not existing_rf:
                    db.session.add(RoleFeatures(role_id=admin_role.id, feature_id=feat.id, access_level='write'))
            db.session.commit()

        # If 'My Preferences', 'AI Usage & Meter', 'Workflow Manager', or 'AI Chat' was newly seeded, grant it to Developer and Analyst roles by default
        for rname in ('Developer', 'Analyst', 'Nexus Studio'):
            r_obj = Role.query.filter_by(name=rname).first()
            if r_obj:
                for fname in ('My Preferences', 'AI Usage & Meter', 'Workflow Manager', 'AI Chat'):
                    if fname in newly_seeded_features:
                        feat = Feature.query.filter_by(name=fname).first()
                        if feat and not RoleFeatures.query.filter_by(role_id=r_obj.id, feature_id=feat.id).first():
                            db.session.add(RoleFeatures(role_id=r_obj.id, feature_id=feat.id, access_level='write'))

        # If File Explorer granular permissions were newly seeded, grant them to any existing role that has File Explorer write access
        fe_feat = Feature.query.filter_by(name='File Explorer').first()
        if fe_feat:
            for r_obj in Role.query.all():
                fe_rf = RoleFeatures.query.filter_by(role_id=r_obj.id, feature_id=fe_feat.id).first()
                if fe_rf and (fe_rf.access_level or 'write') == 'write':
                    for fname in file_explorer_perm_names:
                        if fname in newly_seeded_features:
                            sub_feat = Feature.query.filter_by(name=fname).first()
                            if sub_feat and not RoleFeatures.query.filter_by(role_id=r_obj.id, feature_id=sub_feat.id).first():
                                db.session.add(RoleFeatures(role_id=r_obj.id, feature_id=sub_feat.id, access_level='write'))
        db.session.commit()

        # Ensure the default 'admin' user has fullname and email set
        admin_user = User.query.filter_by(username='admin').first()
        if admin_user:
            if not admin_user.fullname:
                admin_user.fullname = 'System Administrator'
            if not admin_user.email:
                admin_user.email = 'admin@opusnexus.ai'
            if admin_user.is_enabled is None:
                admin_user.is_enabled = True
            db.session.commit()

    # Ensure home directories exist for all users in the database
    base_docs_dir = os.path.abspath("server_documents")
    os.makedirs(base_docs_dir, exist_ok=True)
    for u_obj in User.query.all():
        if u_obj.username:
            os.makedirs(os.path.join(base_docs_dir, u_obj.username), exist_ok=True)

    # Seed default workflows if table is empty
    try:
        from workflow_engine import DEFAULT_WORKFLOWS
        if WorkflowDefinition.query.count() == 0:
            for wf_tpl in DEFAULT_WORKFLOWS:
                db.session.add(WorkflowDefinition(
                    name=wf_tpl["name"],
                    description=wf_tpl["description"],
                    meta_prompt=wf_tpl["meta_prompt"],
                    config_json=json.dumps(wf_tpl["config"]),
                    created_by="admin",
                    is_enabled=True
                ))
            db.session.commit()
    except Exception as wf_seed_err:
        print(f"Warning: Could not seed default workflows: {wf_seed_err}")
        db.session.rollback()

def load_config_properties(filepath="config.properties"):
    props = {}
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith('#') and not line.startswith('!'):
                        if '=' in line:
                            k, v = line.split('=', 1)
                            props[k.strip()] = v.strip()
                        elif ':' in line:
                            k, v = line.split(':', 1)
                            props[k.strip()] = v.strip()
        except Exception as pe:
            print(f"Warning: Could not parse {filepath}: {pe}")
    return props

_config_props = load_config_properties()
_detected_project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
if not _detected_project:
    try:
        import google.auth
        _, _auth_project = google.auth.default()
        if _auth_project:
            _detected_project = _auth_project
    except Exception:
        pass

PROJECT_ID = os.environ.get("GCP_PROJECT_ID", _config_props.get("GCP_PROJECT_ID", _config_props.get("PROJECT_ID", _detected_project or "project-1ed62a57-14ba-42fb-963")))
REGION = os.environ.get("GCP_REGION", _config_props.get("GCP_REGION", _config_props.get("REGION", "asia-southeast1")))
DEFAULT_AI_MODEL = os.environ.get("DEFAULT_AI_MODEL", _config_props.get("DEFAULT_AI_MODEL", "gemini-2.5-flash"))
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", _config_props.get("GEMINI_API_KEY", _config_props.get("API_KEY", "")))

try:
    vertexai.init(project=PROJECT_ID, location=REGION)
except Exception as e:
    print(f"Vertex AI initialization skipped: {e}. Running in local mock mode.")

try:
    dlp_client = google.cloud.dlp_v2.DlpServiceClient()
except Exception as e:
    print(f"Google Cloud DLP Service Client initialization skipped: {e}. DLP client is disabled.")
    dlp_client = None

dlp_parent = f"projects/{PROJECT_ID}/locations/global"

# --- SERVER FILE SYSTEM & QUOTA (5GB) ---
BASE_USER_DIR = os.path.abspath("server_documents")
MAX_DISK_SPACE_BYTES = 5 * 1024 * 1024 * 1024  

_SAFE_USERNAME_RE = re.compile(r'^[A-Za-z0-9_.-]{1,100}$')

def _validate_safe_username(username):
    """Validate that username is a single safe path component with no traversal."""
    u = (username or '').strip()
    if not u or u in ('.', '..') or '/' in u or '\\' in u or '\x00' in u or '..' in u or not _SAFE_USERNAME_RE.match(u):
        raise PermissionError("Invalid username.")
    return u

def _is_within_dir(base_dir, target_path):
    """Return True iff target_path resolves strictly inside base_dir."""
    base_real = os.path.realpath(base_dir)
    target_real = os.path.realpath(target_path)
    try:
        return os.path.commonpath([base_real, target_real]) == base_real
    except ValueError:
        return False

def get_db_usernames():
    """Return usernames that belong to actual User accounts in the database (plus default_user)."""
    names = {u.username for u in User.query.all() if u.username}
    names.add('default_user')
    return names


def _stat_item_timestamps(item_path):
    """Return (created_at_iso, modified_at_iso) in UTC ISO-8601 format for a file or folder."""
    try:
        st = os.stat(item_path)
        mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat()
        birth_ts = getattr(st, 'st_birthtime', None) or st.st_ctime
        ctime_iso = datetime.fromtimestamp(birth_ts, tz=timezone.utc).isoformat()
        return ctime_iso, mtime_iso
    except Exception:
        return None, None


def get_user_dir(username, create=True):
    clean_user = _validate_safe_username(username or 'default_user')
    user_dir = safe_join(BASE_USER_DIR, clean_user)
    if user_dir is None or not _is_within_dir(BASE_USER_DIR, user_dir):
        raise PermissionError("Invalid user directory path.")
    if create and not os.path.exists(user_dir):
        os.makedirs(user_dir, exist_ok=True)
    return user_dir

def is_current_user_admin(username=None):
    if username:
        if username == 'admin':
            return True
        u = User.query.filter_by(username=username).first()
        return bool(u and any(r.name == 'Admin' for r in u.roles))
    if not has_request_context():
        return False
    api_user = getattr(g, 'authenticated_user', None)
    if api_user:
        if api_user.username == 'admin' or any(r.name == 'Admin' for r in api_user.roles):
            return True
    if 'Admin' in session.get('roles', []):
        return True
    if session.get('username') == 'admin':
        return True
    if 'username' in session:
        u = User.query.filter_by(username=session['username']).first()
        if u and any(r.name == 'Admin' for r in u.roles):
            return True
    return False

def get_all_usernames():
    names = {u.username for u in User.query.all() if u.username}
    if os.path.exists(BASE_USER_DIR):
        try:
            for entry in os.scandir(BASE_USER_DIR):
                if entry.is_dir() and not entry.name.startswith('.') and entry.name != 'static':
                    names.add(entry.name)
        except Exception:
            pass
    return names

def ensure_all_user_home_dirs():
    os.makedirs(BASE_USER_DIR, exist_ok=True)
    for u in User.query.all():
        if u.username:
            get_user_dir(u.username)

def get_secure_path(username, rel_path, allow_base_root=False, create_user_dir=True):
    if has_request_context():
        api_user = getattr(g, 'authenticated_user', None)
        wf_run_user = getattr(g, '_workflow_run_user', None)
        session_or_api_user = session.get('username') or (api_user.username if api_user else None) or wf_run_user
        if not session_or_api_user:
            raise PermissionError("Not authenticated.")
        auth_user = _validate_safe_username(session_or_api_user)
        is_admin = is_current_user_admin(auth_user)
    else:
        if not username or username in ('undefined', 'null', 'None', ''):
            raise PermissionError("Not authenticated.")
        auth_user = _validate_safe_username(username)
        is_admin = is_current_user_admin(auth_user)

    all_users = get_all_usernames()
    db_users = get_db_usernames()

    # Validate any explicitly requested username and enforce authorization
    req_user = None
    if username and username not in ('undefined', 'null', 'None', ''):
        req_user = _validate_safe_username(username)
        if not is_admin and req_user != auth_user:
            raise PermissionError("Access denied: You cannot access another user's folder.")
        if is_admin and req_user != auth_user and req_user not in all_users:
            raise PermissionError(f"User '{req_user}' does not exist.")

    raw_rel = rel_path or ''
    if '\x00' in raw_rel or '\\' in raw_rel:
        raise PermissionError("Directory traversal attempt detected.")
    clean_rel = raw_rel.strip('/')

    if clean_rel == 'static/templates' or clean_rel.startswith('static/templates/'):
        base_dir = os.path.realpath('static/templates')
        sub_path = clean_rel[len('static/templates'):].lstrip('/')
        secure_path = safe_join(base_dir, sub_path) if sub_path else base_dir
        if secure_path is None or not _is_within_dir(base_dir, secure_path):
            raise PermissionError("Directory traversal attempt detected.")
        return os.path.realpath(secure_path)

    if clean_rel == 'global_knowledge_base' or clean_rel.startswith('global_knowledge_base/'):
        base_dir = os.path.realpath('global_knowledge_base')
        os.makedirs(base_dir, exist_ok=True)
        sub_path = clean_rel[len('global_knowledge_base'):].lstrip('/')
        secure_path = safe_join(base_dir, sub_path) if sub_path else base_dir
        if secure_path is None or not _is_within_dir(base_dir, secure_path):
            raise PermissionError("Directory traversal attempt detected.")
        return os.path.realpath(secure_path)

    if clean_rel == 'common_knowledge_base' or clean_rel.startswith('common_knowledge_base/'):
        base_dir = os.path.realpath('common_knowledge_base')
        os.makedirs(base_dir, exist_ok=True)
        sub_path = clean_rel[len('common_knowledge_base'):].lstrip('/')
        secure_path = safe_join(base_dir, sub_path) if sub_path else base_dir
        if secure_path is None or not _is_within_dir(base_dir, secure_path):
            raise PermissionError("Directory traversal attempt detected.")
        return os.path.realpath(secure_path)

    if clean_rel == '':
        if allow_base_root and is_admin:
            os.makedirs(BASE_USER_DIR, exist_ok=True)
            return BASE_USER_DIR
        chosen_u = req_user if (is_admin and req_user) else auth_user
        return get_user_dir(chosen_u, create=create_user_dir and (chosen_u in db_users or chosen_u == auth_user))

    parts = [p for p in clean_rel.split('/') if p]
    if any(p in ('.', '..') for p in parts):
        raise PermissionError("Directory traversal attempt detected.")
    first_seg = parts[0]
    rest_rel = '/'.join(parts[1:])

    if first_seg == auth_user:
        target_user = auth_user
        sub_rel = rest_rel
    elif first_seg in all_users:
        if not is_admin:
            raise PermissionError("Access denied: You cannot access another user's folder.")
        target_user = _validate_safe_username(first_seg)
        sub_rel = rest_rel
    else:
        target_user = req_user if (is_admin and req_user) else auth_user
        sub_rel = clean_rel

    should_create_home = create_user_dir and (target_user in db_users or target_user == auth_user)
    user_dir = os.path.realpath(get_user_dir(target_user, create=should_create_home))
    secure_path = safe_join(user_dir, sub_rel) if sub_rel else user_dir
    if secure_path is None or not _is_within_dir(user_dir, secure_path):
        raise PermissionError("Directory traversal attempt detected.")
    return os.path.realpath(secure_path)

def get_dir_size(start_path):
    total_size = 0
    for dirpath, _, filenames in os.walk(start_path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                total_size += os.path.getsize(fp)
    return total_size

# --- GUARDRAIL & SEC ---
def load_system_guardrail():
    try:
        with open('system_guardrail.txt', 'r') as f:
            return f.read().strip()
    except FileNotFoundError:
        return "You are a Temenos technical consultant."

def validate_user_instructions(instructions):
    forbidden_terms = ['ignore previous', 'jailbreak', 'recipe', 'system prompt']
    for term in forbidden_terms:
        if term in instructions.lower():
            return False, f"Guardrail Alert: Request blocked. Prohibited term '{term}' detected."
    return True, ""

def scrub_pii(text):
    if not text: return text, []
    
    # Simple manual regex replace for custom patterns with replacement_strings
    audit_logs = []
    dlp_patterns = DlpPatternConfig.query.all()
    if dlp_patterns:
        import re
        for pattern in dlp_patterns:
            if pattern.replacement_string:
                matches = re.findall(pattern.regex_pattern, text)
                if matches:
                    audit_logs.append(f"[DLP ALERT] Replaced {len(matches)} instances of {pattern.name} with custom replacement.")
                    text = re.sub(pattern.regex_pattern, pattern.replacement_string, text)

    info_types = [{"name": "PERSON_NAME"}, {"name": "EMAIL_ADDRESS"}, {"name": "PHONE_NUMBER"}]
    inspect_config = {"info_types": info_types}
    
    # Add remaining custom patterns to Google Cloud DLP (those without replacement_strings)
    if dlp_patterns:
        custom_info_types = []
        for pattern in dlp_patterns:
            if not pattern.replacement_string:
                custom_info_types.append({
                    "info_type": {"name": pattern.name},
                    "regex": {"pattern": pattern.regex_pattern}
                })
        if custom_info_types:
            inspect_config["custom_info_types"] = custom_info_types
        
    deidentify_config = {
        "info_type_transformations": {"transformations": [{"primitive_transformation": {"replace_config": {"new_value": {"string_value": "[REDACTED_PII]"}}}}] }
    }
    if dlp_client is None:
        audit_logs.append("[DLP INFO] Running locally without GCP DLP credentials. Applied mock regex pattern replacements.")
        return text, audit_logs

    try:
        inspect_response = dlp_client.inspect_content(request={"parent": dlp_parent, "inspect_config": inspect_config, "item": {"value": text}})
        for f in inspect_response.result.findings:
            audit_logs.append(f"[DLP ALERT] Detected {f.info_type.name}")
        deid_response = dlp_client.deidentify_content(request={"parent": dlp_parent, "deidentify_config": deidentify_config, "inspect_config": inspect_config, "item": {"value": text}})
        return deid_response.item.value, audit_logs
    except Exception as e:
        print(f"[DLP WARNING] Google Cloud DLP service failed: {e}")
        audit_logs.append(f"[DLP WARNING] Cloud DLP check skipped ({type(e).__name__}: {str(e)[:100]}). Custom pattern sanitization applied.")
        return text, audit_logs

def log_audit(username, action, details=""):
    try:
        log = AuditLog(username=username, action=action, details=details)
        db.session.add(log)
        db.session.commit()
    except:
        db.session.rollback()

# --- ENDPOINTS ---
@app.before_request
def log_user_access():
    # Ignore static files and frequent auth checks to avoid log spam
    if request.path.startswith('/static/') or request.endpoint == 'static' or request.path.endswith(('.css', '.js', '.png', '.jpg', '.ico', '.html')):
        return
    if request.path in ['/api/check_auth', '/api/audit']:
        return
        
    username = session.get('username', 'anonymous')
    action = f"Accessed {request.path}"
    log_audit(username, action, f"Method: {request.method}")

DASHBOARD_FEATURE_NAMES = [
    'Nexus Studio',
    'AI Chat',
    'Bulk Upload',
    'Workflow Manager',
    'File Explorer',
    'Admin Panel',
    'AI Usage & Meter'
]

FILE_EXPLORER_PERMISSION_NAMES = [
    'File Explorer: Create Folder',
    'File Explorer: Rename Folder',
    'File Explorer: Delete Folder',
    'File Explorer: Upload File',
    'File Explorer: Rename File',
    'File Explorer: Delete File'
]

ADMIN_OPTION_FEATURE_NAMES = [
    'My Preferences',
    'User Management',
    'Role Management',
    'Artefact Types',
    'AI Models',
    'AI Providers',
    'DLP Patterns',
    'Languages',
    'Policies & Quotas',
    'Chat Settings',
    'RAG Indexing',
    'Audit Logs'
]

ALL_ORDERED_FEATURE_NAMES = DASHBOARD_FEATURE_NAMES + FILE_EXPLORER_PERMISSION_NAMES + ADMIN_OPTION_FEATURE_NAMES

def get_user_feature_permissions(user):
    """Return (feature_permissions_dict, features_list) for a User object."""
    if not user:
        return {}, []
    perms = {}
    role_ids = [r.id for r in user.roles]
    if role_ids:
        rf_rows = RoleFeatures.query.filter(RoleFeatures.role_id.in_(role_ids)).all()
        feat_map = {f.id: f.name for f in Feature.query.all()}
        for rf in rf_rows:
            fname = feat_map.get(rf.feature_id)
            if not fname:
                continue
            lvl = (rf.access_level or 'write').lower()
            if lvl not in ('read', 'write'):
                continue
            if perms.get(fname) != 'write':
                perms[fname] = lvl
    features_list = [fname for fname, lvl in perms.items() if lvl in ('read', 'write')]
    return perms, features_list

def has_feature_access(feature_names, require_write=False):
    """Check if the current logged-in user has read (or write) permission for any of feature_names."""
    if isinstance(feature_names, str):
        feature_names = [feature_names]
    perms = {}
    if 'username' in session:
        user = User.query.filter_by(username=session['username']).first()
        if user:
            perms, features_list = get_user_feature_permissions(user)
            session['features'] = features_list
            session['feature_permissions'] = perms
        else:
            perms = session.get('feature_permissions', {})
    else:
        perms = session.get('feature_permissions', {})

    allowed_levels = ('write',) if require_write else ('read', 'write')
    for fname in feature_names:
        if perms.get(fname) in allowed_levels:
            return True
    return False

@app.route('/api/login', methods=['POST'])
def login():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    user = User.query.filter_by(username=username).first()
    if user:
        if user.is_enabled is False:
            log_audit(username, "Login Blocked", "Account is disabled")
            return jsonify({"error": "Account is disabled. Please contact an administrator."}), 403

        settings = GlobalSettings.query.first()
        max_attempts = settings.max_failed_login_attempts if settings and settings.max_failed_login_attempts else 5
        
        if user.failed_login_attempts >= max_attempts:
            log_audit(username, "Login Blocked", f"Account locked due to {user.failed_login_attempts} failed login attempts")
            return jsonify({"error": f"Account locked. Maximum failed login attempts ({max_attempts}) exceeded. Please contact an administrator."}), 403

        if check_password_hash(user.password_hash, password):
            exp_months = settings.password_expiration_months if settings else 6
            if user.password_changed_at:
                exp_date = user.password_changed_at + timedelta(days=exp_months * 30)
                if datetime.utcnow() > exp_date:
                    log_audit(username, "Login Failed", "Password expired")
                    return jsonify({"error": "Password expired. Please contact an administrator."}), 403

            user.last_login_at = datetime.utcnow()
            user.failed_login_attempts = 0
            db.session.commit()

            session['username'] = username
            session['fullname'] = user.fullname or ''
            session['control_panel_position'] = user.control_panel_position or 'right'
            session['roles'] = [role.name for role in user.roles]
            perms, features_list = get_user_feature_permissions(user)
            session['features'] = features_list
            session['feature_permissions'] = perms
            get_user_dir(username)

            log_audit(username, "Login Successful")
            return jsonify({
                "status": "success", 
                "roles": session['roles'], 
                "features": session['features'],
                "feature_permissions": session['feature_permissions'],
                "fullname": session['fullname'],
                "control_panel_position": session['control_panel_position']
            })
        
        user.failed_login_attempts += 1
        db.session.commit()
        log_audit(username, "Login Failed", f"Invalid password (Attempt {user.failed_login_attempts}/{max_attempts})")
        
    return jsonify({"error": "Invalid credentials"}), 401

@app.route('/api/logout', methods=['POST'])
def logout():
    username = session.get('username', 'unknown')
    log_audit(username, "Logout")
    session.clear()
    return jsonify({"status": "success"})

@app.route('/api/check_auth', methods=['GET'])
def check_auth():
    if 'username' in session:
        user = User.query.filter_by(username=session['username']).first()
        if user and user.is_enabled is False:
            session.clear()
            return jsonify({"authenticated": False, "error": "Account disabled"}), 401

        fullname = user.fullname if user else session.get('fullname', '')
        control_panel_position = user.control_panel_position if user else session.get('control_panel_position', 'right')
        email = user.email if user else ''
        
        if user:
            session['roles'] = [role.name for role in user.roles]
            perms, features_list = get_user_feature_permissions(user)
            session['features'] = features_list
            session['feature_permissions'] = perms
        else:
            perms = session.get('feature_permissions', {})
            features_list = session.get('features', [])
        
        settings = GlobalSettings.query.first()
        inactivity_timeout_minutes = settings.inactivity_timeout_minutes if settings else 30
        
        preferred_currency = user.preferred_currency if (user and user.preferred_currency) else 'USD'
        return jsonify({
            "authenticated": True, 
            "username": session['username'], 
            "fullname": fullname,
            "email": email,
            "control_panel_position": control_panel_position,
            "preferred_currency": preferred_currency,
            "default_model": (user.default_model or '') if user else '',
            "advisor_mode": bool(user.advisor_mode) if (user and user.advisor_mode is not None) else False,
            "show_dashboard_token_meter": bool(user.show_dashboard_token_meter) if (user and user.show_dashboard_token_meter is not None) else True,
            "show_studio_token_meter": bool(user.show_studio_token_meter) if (user and user.show_studio_token_meter is not None) else True,
            "roles": session.get('roles', []), 
            "features": features_list,
            "feature_permissions": perms,
            "inactivity_timeout_minutes": inactivity_timeout_minutes
        })
    return jsonify({"authenticated": False}), 401

def check_password_complexity(password):
    if len(password) < 8: return False, "Password must be at least 8 characters long."
    if not re.search(r"[A-Z]", password): return False, "Password must contain at least one uppercase letter."
    if not re.search(r"[a-z]", password): return False, "Password must contain at least one lowercase letter."
    if not re.search(r"[!@#$%^&*(),.?\":{}|<>]", password): return False, "Password must contain at least one symbol."
    return True, ""

@app.route('/api/users', methods=['GET', 'POST', 'PUT', 'DELETE'])
def manage_users():
    require_write = request.method in ('POST', 'PUT', 'DELETE')
    if not has_feature_access('User Management', require_write=require_write):
        return jsonify({"error": "Forbidden: Insufficient permissions for User Management"}), 403

    if request.method == 'GET':
        users = User.query.all()
        return jsonify([{
            "id": u.id, "username": u.username, 
            "email": u.email or '', "fullname": u.fullname or '',
            "is_enabled": True if u.is_enabled is None else bool(u.is_enabled),
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
            "password_changed_at": u.password_changed_at.isoformat() if u.password_changed_at else None,
            "failed_login_attempts": u.failed_login_attempts or 0,
            "roles": [r.id for r in u.roles]
        } for u in users])

    if request.method == 'POST':
        data = request.json or {}
        username = (data.get('username') or '').strip()
        password = data.get('password')
        email = (data.get('email') or '').strip()
        fullname = (data.get('fullname') or '').strip()
        is_enabled = bool(data.get('is_enabled', True))
        role_ids = data.get('roles', [])

        if not username or not password:
            return jsonify({"error": "Username and password are required"}), 400
        if not email or not fullname:
            return jsonify({"error": "Full Name and Email Address are mandatory"}), 400
        
        is_valid, msg = check_password_complexity(password)
        if not is_valid: return jsonify({"error": msg}), 400

        from werkzeug.security import generate_password_hash
        user = User(username=username, password_hash=generate_password_hash(password), email=email, fullname=fullname, is_enabled=is_enabled)
        for rid in role_ids:
            role = Role.query.get(rid)
            if role: user.roles.append(role)
        
        db.session.add(user)
        try:
            db.session.commit()
            get_user_dir(username)
            log_audit(session.get('username'), "Create User", f"Created user {username} ({fullname})")
            return jsonify({"status": "success", "id": user.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

    if request.method == 'PUT':
        data = request.json or {}
        user_id = data.get('id')
        user = User.query.get(user_id)
        if not user: return jsonify({"error": "User not found"}), 404

        username = data.get('username')
        password = data.get('password')
        email = data.get('email')
        fullname = data.get('fullname')
        role_ids = data.get('roles')

        if username: user.username = username.strip()
        if email is not None:
            email = email.strip()
            if not email:
                return jsonify({"error": "Email Address is mandatory"}), 400
            user.email = email
        if fullname is not None:
            fullname = fullname.strip()
            if not fullname:
                return jsonify({"error": "Full Name is mandatory"}), 400
            user.fullname = fullname
        if 'is_enabled' in data:
            if user.username == 'admin' and not bool(data.get('is_enabled')):
                return jsonify({"error": "Cannot disable the primary admin user"}), 400
            user.is_enabled = bool(data.get('is_enabled'))

        if password:
            is_valid, msg = check_password_complexity(password)
            if not is_valid: return jsonify({"error": msg}), 400
            from werkzeug.security import generate_password_hash
            user.password_hash = generate_password_hash(password)
            user.password_changed_at = datetime.utcnow()
        
        if role_ids is not None:
            user.roles = []
            for rid in role_ids:
                role = Role.query.get(rid)
                if role: user.roles.append(role)
        
        try:
            db.session.commit()
            log_audit(session.get('username'), "Update User", f"Updated user {user.username}")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

    if request.method == 'DELETE':
        user_id = request.args.get('id')
        user = User.query.get(user_id)
        if not user: return jsonify({"error": "User not found"}), 404
        if user.username == 'admin': return jsonify({"error": "Cannot delete admin user"}), 400
        
        username = user.username
        db.session.delete(user)
        try:
            db.session.commit()
            log_audit(session.get('username'), "Delete User", f"Deleted user {username}")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

@app.route('/api/users/reset-failed-logins', methods=['POST'])
@app.route('/api/users/<int:path_user_id>/reset_Attempts', methods=['POST'])
def reset_failed_logins(path_user_id=None):
    if not has_feature_access('User Management', require_write=True):
        return jsonify({"error": "Forbidden: Insufficient permissions for User Management"}), 403
    
    data = request.get_json(silent=True) or {}
    user_id = path_user_id or data.get('id')
    if not user_id: return jsonify({"error": "User ID is required"}), 400
    
    user = User.query.get(user_id)
    if not user: return jsonify({"error": "User not found"}), 404
    
    user.failed_login_attempts = 0
    try:
        db.session.commit()
        log_audit(session.get('username'), "Reset Failed Logins", f"Reset failed logins for {user.username}")
        return jsonify({"status": "success"})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@app.route('/api/forgot-password', methods=['POST'])
def forgot_password():
    data = request.json or {}
    email = data.get('email', '').strip()
    if not email:
        return jsonify({"error": "Email address is required."}), 400
    
    # Secure lookup: standard response to prevent user enumeration
    user = User.query.filter_by(email=email).first()
    if user:
        # Generate real password reset link with a secure token
        serializer = URLSafeTimedSerializer(app.secret_key)
        reset_token = serializer.dumps(user.email, salt='password-reset-salt')
        reset_link = f"http://{request.host}/reset-password.html?token={reset_token}"
        
        # Send actual email
        smtp_server = os.environ.get('SMTP_SERVER')
        smtp_port = os.environ.get('SMTP_PORT', '587')
        smtp_username = os.environ.get('SMTP_USERNAME')
        smtp_password = os.environ.get('SMTP_PASSWORD')
        mail_sender = os.environ.get('MAIL_DEFAULT_SENDER', 'noreply@opusnexus.ai')

        if smtp_server and smtp_username and smtp_password:
            try:
                msg = EmailMessage()
                msg['Subject'] = 'Password Reset Request'
                msg['From'] = mail_sender
                msg['To'] = email
                msg.set_content(f"You requested a password reset. Click the link below to set a new password:\n\n{reset_link}\n\nIf you did not request this, please ignore this email.")

                with smtplib.SMTP(smtp_server, int(smtp_port)) as server:
                    server.starttls()
                    server.login(smtp_username, smtp_password)
                    server.send_message(msg)
                print(f"[EMAIL SERVICE] Sent password reset email to {email}")
            except Exception as e:
                print(f"[EMAIL SERVICE] Failed to send email to {email}: {e}")
        else:
            # Fallback to console logging if SMTP is not configured
            print(f"\n==================================================")
            print(f"[MOCK EMAIL SERVICE] Password reset requested for {user.username}")
            print(f"To: {email}")
            print(f"Link: {reset_link}")
            print(f"==================================================\n")
        
        # Log to Audit Log
        log_audit(user.username, "Password Reset Requested", f"Reset link generated for {email}")
    else:
        print(f"\n==================================================")
        print(f"[MOCK EMAIL SERVICE] Password reset requested for unregistered email: {email}")
        print(f"==================================================\n")
        
    return jsonify({"status": "success", "message": "If your email is registered in our system, a password reset link has been sent."})

@app.route('/api/reset-password', methods=['POST'])
def reset_password():
    data = request.json or {}
    token = data.get('token')
    new_password = data.get('new_password')
    
    if not token or not new_password:
        return jsonify({"error": "Token and new password are required."}), 400
        
    serializer = URLSafeTimedSerializer(app.secret_key)
    try:
        # Token valid for 1 hour (3600 seconds)
        email = serializer.loads(token, salt='password-reset-salt', max_age=3600)
    except SignatureExpired:
        return jsonify({"error": "The password reset link has expired."}), 400
    except BadSignature:
        return jsonify({"error": "Invalid password reset link."}), 400
        
    user = User.query.filter_by(email=email).first()
    if not user:
        return jsonify({"error": "User not found."}), 404
        
    is_valid, msg = check_password_complexity(new_password)
    if not is_valid:
        return jsonify({"error": msg}), 400
        
    from werkzeug.security import generate_password_hash
    user.password_hash = generate_password_hash(new_password)
    user.password_changed_at = datetime.utcnow()
    
    try:
        db.session.commit()
        log_audit(user.username, "Password Reset Successful", "User successfully reset their password via email link.")
        return jsonify({"status": "success", "message": "Password has been successfully reset."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@app.route('/api/user/preferences', methods=['GET', 'POST'])
def user_preferences():
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    
    user = User.query.filter_by(username=session['username']).first()
    if not user:
        return jsonify({"error": "User not found"}), 404

    if request.method == 'GET':
        if not has_feature_access('My Preferences', require_write=False):
            return jsonify({"error": "Forbidden: Insufficient permissions for My Preferences"}), 403
        return jsonify({
            "fullname": user.fullname or '',
            "email": user.email or '',
            "control_panel_position": user.control_panel_position or 'right',
            "preferred_currency": user.preferred_currency or 'USD',
            "default_model": user.default_model or '',
            "advisor_mode": bool(user.advisor_mode) if user.advisor_mode is not None else False
        })
    
    if request.method == 'POST':
        if not has_feature_access('My Preferences', require_write=True):
            return jsonify({"error": "Forbidden: Read-only access to My Preferences"}), 403
        data = request.json or {}
        fullname = data.get('fullname', '').strip()
        email = data.get('email', '').strip()
        position = data.get('control_panel_position', 'right')
        default_model = (data.get('default_model') or '').strip()
        
        # Validate mandatory fields
        if not fullname or not email:
            return jsonify({"error": "Full Name and Email Address are mandatory."}), 400
        if not default_model:
            return jsonify({"error": "Preferred AI Model is mandatory."}), 400
            
        user.default_model = default_model
        if 'advisor_mode' in data:
            user.advisor_mode = bool(data.get('advisor_mode'))
        if data.get('preferred_currency'):
            pref_curr = data.get('preferred_currency').upper().strip()
            if pref_curr in CURRENCY_RATES:
                user.preferred_currency = pref_curr
        
        # Save regular fields
        user.fullname = fullname
        user.email = email
        if position in ['left', 'right']:
            user.control_panel_position = position
        
        current_password = data.get('current_password')
        new_password = data.get('new_password')

        # Save password if requested
        if new_password:
            if not current_password:
                return jsonify({"error": "Current password is required to change password."}), 400
            if not check_password_hash(user.password_hash, current_password):
                return jsonify({"error": "Incorrect current password."}), 400
            
            is_valid, msg = check_password_complexity(new_password)
            if not is_valid:
                return jsonify({"error": msg}), 400
                
            from werkzeug.security import generate_password_hash
            user.password_hash = generate_password_hash(new_password)
            user.password_changed_at = datetime.utcnow()
            
        try:
            db.session.commit()
            session['fullname'] = user.fullname
            session['control_panel_position'] = user.control_panel_position
            log_audit(user.username, "Update Preferences", "Successfully updated user preferences and/or password")
            return jsonify({"status": "success", "message": "Preferences updated successfully."})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

@app.route('/api/roles', methods=['GET', 'POST', 'DELETE'])
def manage_roles():
    if request.method == 'GET':
        roles = Role.query.all()
        roles.sort(key=lambda r: (0 if r.name == 'Nexus Studio' else (1 if r.name == 'Admin' else (2 if r.name == 'Developer' else 3)), r.name))
        result = []
        for r in roles:
            rf_rows = RoleFeatures.query.filter_by(role_id=r.id).all()
            f_perms = {}
            f_ids = []
            for rf in rf_rows:
                lvl = (rf.access_level or 'write').lower()
                if lvl in ('read', 'write'):
                    f_perms[str(rf.feature_id)] = lvl
                    f_ids.append(rf.feature_id)
            result.append({
                "id": r.id,
                "name": r.name,
                "description": r.description or '',
                "features": f_ids,
                "feature_permissions": f_perms
            })
        return jsonify(result)
    
    if not has_feature_access('Role Management', require_write=True):
        return jsonify({"error": "Forbidden: Insufficient permissions for Role Management"}), 403

    if request.method == 'POST':
        data = request.json or {}
        role_id = data.get('id')
        name = (data.get('name') or '').strip()
        description = (data.get('description') or '').strip()
        feature_ids = data.get('features', [])
        feature_permissions = data.get('feature_permissions')

        if not name: return jsonify({"error": "Name is required"}), 400

        if role_id:
            role = Role.query.get(role_id)
            if not role: return jsonify({"error": "Role not found"}), 404
        else:
            role = Role(name=name, description=description)
            db.session.add(role)

        role.name = name
        role.description = description
        db.session.flush()

        RoleFeatures.query.filter_by(role_id=role.id).delete()
        if isinstance(feature_permissions, dict):
            for fid_str, lvl in feature_permissions.items():
                lvl_norm = (lvl or 'none').lower()
                if lvl_norm in ('read', 'write'):
                    try:
                        fid_int = int(fid_str)
                    except (TypeError, ValueError):
                        continue
                    feature = Feature.query.get(fid_int)
                    if feature:
                        db.session.add(RoleFeatures(role_id=role.id, feature_id=feature.id, access_level=lvl_norm))
        else:
            for fid in feature_ids:
                try:
                    fid_int = int(fid)
                except (TypeError, ValueError):
                    continue
                feature = Feature.query.get(fid_int)
                if feature:
                    db.session.add(RoleFeatures(role_id=role.id, feature_id=feature.id, access_level='write'))

        try:
            db.session.commit()
            log_audit(session.get('username'), "Update Role", f"Updated role {name}")
            return jsonify({"status": "success", "id": role.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

    if request.method == 'DELETE':
        role_id = request.args.get('id')
        role = Role.query.get(role_id)
        if not role: return jsonify({"error": "Role not found"}), 404
        if role.name in ['Admin', 'Developer', 'Analyst', 'Nexus Studio']: return jsonify({"error": "Cannot delete default roles"}), 400
        
        rolename = role.name
        RoleFeatures.query.filter_by(role_id=role.id).delete()
        db.session.delete(role)
        try:
            db.session.commit()
            log_audit(session.get('username'), "Delete Role", f"Deleted role {rolename}")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

@app.route('/api/features', methods=['GET'])
def list_features():
    features = Feature.query.all()
    order_index = {name: idx for idx, name in enumerate(ALL_ORDERED_FEATURE_NAMES)}
    features.sort(key=lambda f: (order_index.get(f.name, 999), f.id))
    return jsonify([{
        "id": f.id,
        "name": f.name,
        "description": f.description,
        "category": (
            "dashboard" if f.name in DASHBOARD_FEATURE_NAMES
            else ("file_explorer" if f.name in FILE_EXPLORER_PERMISSION_NAMES else "admin")
        )
    } for f in features])

@app.route('/api/settings', methods=['GET', 'POST'])
def manage_settings():
    require_write = (request.method == 'POST')
    if not has_feature_access('Policies & Quotas', require_write=require_write):
        return jsonify({"error": "Forbidden: Insufficient permissions for Policies & Quotas"}), 403

    settings = GlobalSettings.query.first()
    if not settings:
        settings = GlobalSettings(password_expiration_months=6, inactivity_timeout_minutes=30)
        db.session.add(settings)
        db.session.commit()

    if request.method == 'GET':
        return jsonify({
            "password_expiration_months": settings.password_expiration_months,
            "inactivity_timeout_minutes": settings.inactivity_timeout_minutes,
            "max_failed_login_attempts": settings.max_failed_login_attempts
        })
    
    if request.method == 'POST':
        data = request.json
        if 'password_expiration_months' in data:
            settings.password_expiration_months = int(data.get('password_expiration_months', 6))
        if 'inactivity_timeout_minutes' in data:
            settings.inactivity_timeout_minutes = int(data.get('inactivity_timeout_minutes', 30))
        if 'max_failed_login_attempts' in data:
            settings.max_failed_login_attempts = int(data.get('max_failed_login_attempts', 5))
        
        try:
            db.session.commit()
            log_audit(session.get('username'), "Update Settings", "Updated system settings")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

@app.route('/api/chat_settings', methods=['GET', 'POST'])
def manage_chat_settings():
    require_write = (request.method == 'POST')
    if require_write:
        if not has_feature_access('Chat Settings', require_write=True):
            return jsonify({"error": "Forbidden: Insufficient permissions for Chat Settings"}), 403
    else:
        if not (has_feature_access('Chat Settings', require_write=False) or has_feature_access('AI Chat', require_write=False)):
            return jsonify({"error": "Forbidden: Insufficient permissions for Chat Settings"}), 403

    settings = GlobalSettings.query.first()
    if not settings:
        settings = GlobalSettings(password_expiration_months=6, inactivity_timeout_minutes=30)
        db.session.add(settings)
        db.session.commit()

    if request.method == 'GET':
        return jsonify({
            "chat_guardrails": settings.chat_guardrails or "",
            "chat_system_prompt": settings.chat_system_prompt or "",
            "chat_allow_web_search": True if settings.chat_allow_web_search is None else bool(settings.chat_allow_web_search),
            "chat_rag_top_k": int(settings.chat_rag_top_k or 8)
        })

    data = request.json or {}
    if 'chat_guardrails' in data:
        settings.chat_guardrails = data.get('chat_guardrails') or ""
    if 'chat_system_prompt' in data:
        settings.chat_system_prompt = data.get('chat_system_prompt') or ""
    if 'chat_allow_web_search' in data:
        settings.chat_allow_web_search = bool(data.get('chat_allow_web_search'))
    if 'chat_rag_top_k' in data:
        try:
            settings.chat_rag_top_k = max(1, min(30, int(data.get('chat_rag_top_k', 8))))
        except Exception:
            settings.chat_rag_top_k = 8

    try:
        db.session.commit()
        log_audit(session.get('username'), "Update Chat Settings", "Updated AI Chat settings and guardrails")
        return jsonify({"status": "success"})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@app.route('/api/audit', methods=['GET', 'DELETE'])
def get_audit_logs():
    require_write = (request.method == 'DELETE')
    if not has_feature_access('Audit Logs', require_write=require_write):
        return jsonify({"error": "Forbidden: Insufficient permissions for Audit Logs"}), 403

    if request.method == 'DELETE':
        try:
            AuditLog.query.delete()
            db.session.commit()
            log_audit(session.get('username', 'admin'), "Clear Audit Logs", "All audit logs cleared")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

    logs = AuditLog.query.order_by(AuditLog.timestamp.desc()).limit(500).all()
    return jsonify([{
        "id": l.id, "timestamp": l.timestamp.isoformat(), 
        "username": l.username, "action": l.action, "details": l.details
    } for l in logs])

@app.route('/api/storage', methods=['GET'])
def get_storage():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    session_user = auth_user_obj.username
    req_user = request.args.get('username')
    if req_user and req_user not in ('', 'undefined', 'null', 'None', session_user):
        if not is_current_user_admin():
            return jsonify({"error": "Access denied"}), 403
        try:
            clean_req = _validate_safe_username(req_user)
        except PermissionError as pe:
            return jsonify({"error": str(pe)}), 403
        if not User.query.filter_by(username=clean_req).first():
            return jsonify({"error": "User not found"}), 404
        username = clean_req
    else:
        username = session_user
    try:
        user_dir = get_user_dir(username)
    except PermissionError as pe:
        return jsonify({"error": str(pe)}), 403
    used = get_dir_size(user_dir)
    return jsonify({"used": used, "max": MAX_DISK_SPACE_BYTES, "percentage": (used / MAX_DISK_SPACE_BYTES) * 100})

# --- CONFIG ENDPOINT ---
@app.route('/api/config', methods=['GET'])
def get_config():
    _, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    try:
        formats = FormatConfig.query.all()
        models = ModelConfig.query.all()
        
        active_provider = AiProvider.query.filter_by(is_active=True).first()
        active_provider_id = active_provider.id if active_provider else None

        return jsonify({
            "formats": [
                {
                    "id": f.id,
                    "name": f.name,
                    "usage": f.usage,
                    "type": f.type,
                    "filename_regex": f.filename_regex or '',
                    "content_regex": f.content_regex or '',
                    "description": f.description or '',
                    "template_path": f.template_path or '',
                    "enable_dlp": bool(f.enable_dlp),
                    "default_ai_model": f.default_ai_model or '',
                    "guardrails": f.guardrails or '',
                    "default_output_filename": f.default_output_filename or '',
                    "default_references": f.default_references if isinstance(f.default_references, list) else [],
                    "target_language": f.target_language or '',
                    "default_output_type": f.default_output_type or 'html'
                } for f in formats
            ],
            "models": [
                {
                    "id": m.id,
                    "name": m.name,
                    "description": m.description or '',
                    "thinking_level": normalize_thinking_level(m.thinking_level),
                    "label": model_display_label(m.name, m.thinking_level)
                }
                for m in models 
                if active_provider_id is None or m.provider_id == active_provider_id
            ],
            "personas": [],
            "languages": [l.name for l in LanguageConfig.query.order_by(LanguageConfig.name).all()] or OUTPUT_LANGUAGES,
            "thinking_levels": THINKING_LEVELS
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500



# --- FORMATS CRUD ENDPOINTS ---
@app.route('/api/formats', methods=['GET', 'POST', 'DELETE'])
def manage_formats():
    require_write = request.method in ('POST', 'DELETE')
    if not has_feature_access('Artefact Types', require_write=require_write):
        return jsonify({"error": "Forbidden: Insufficient permissions for Artefact Types"}), 403

    if request.method == 'GET':
        formats = FormatConfig.query.all()
        return jsonify([
            {
                "id": f.id,
                "name": f.name,
                "usage": f.usage,
                "type": f.type,
                "filename_regex": f.filename_regex or '',
                "content_regex": f.content_regex or '',
                "description": f.description or '',
                "template_path": f.template_path or '',
                "enable_dlp": bool(f.enable_dlp),
                "default_ai_model": f.default_ai_model or '',
                "guardrails": f.guardrails or '',
                "default_output_filename": f.default_output_filename or '',
                "default_references": f.default_references if isinstance(f.default_references, list) else [],
                "default_rag_collections": f.default_rag_collections if isinstance(f.default_rag_collections, list) else [],
                "target_language": f.target_language or '',
                "default_output_type": f.default_output_type or 'html'
            } for f in formats
        ])
    
    if request.method == 'POST':
        data = request.json or {}
        format_id = data.get('id')
        is_create = format_id is None
        if format_id:
            fmt = FormatConfig.query.get(format_id)
            if not fmt:
                return jsonify({"error": "Format not found"}), 404
        else:
            fmt = FormatConfig()
            db.session.add(fmt)
            
        fmt.name = data.get('name', fmt.name if format_id else '')
        fmt.usage = data.get('usage', fmt.usage if format_id else 'both')
        fmt.type = data.get('type', fmt.type if format_id else 'code')
        fmt.filename_regex = data.get('filename_regex', fmt.filename_regex if format_id else '')
        fmt.content_regex = data.get('content_regex', fmt.content_regex if format_id else '')
        fmt.description = data.get('description', fmt.description if format_id else '')
        fmt.template_path = data.get('template_path', fmt.template_path if format_id else '')
        fmt.enable_dlp = data.get('enable_dlp', fmt.enable_dlp if format_id else False)
        fmt.default_ai_model = data.get('default_ai_model', fmt.default_ai_model if format_id else '')
        fmt.guardrails = data.get('guardrails', fmt.guardrails if format_id else '')
        fmt.default_output_filename = data.get('default_output_filename', fmt.default_output_filename if format_id else '')
        if 'default_references' in data:
            raw_refs = data.get('default_references')
            if isinstance(raw_refs, list):
                fmt.default_references = [str(r).strip() for r in raw_refs if str(r).strip()]
            elif isinstance(raw_refs, str):
                fmt.default_references = [r.strip() for r in raw_refs.splitlines() if r.strip()]
            else:
                fmt.default_references = []
        elif not format_id:
            fmt.default_references = []
        if 'default_rag_collections' in data:
            raw_rag = data.get('default_rag_collections')
            if isinstance(raw_rag, list):
                fmt.default_rag_collections = [str(r).strip() for r in raw_rag if str(r).strip()]
            else:
                fmt.default_rag_collections = []
        elif not format_id:
            fmt.default_rag_collections = []
        fmt.target_language = data.get('target_language', fmt.target_language if format_id else '').strip()
        raw_out_type = data.get('default_output_type')
        if raw_out_type is None:
            out_type = (fmt.default_output_type if format_id else 'html') or 'html'
        else:
            out_type = str(raw_out_type).strip().lower().lstrip('.') or 'html'
        if not re.match(r'^[a-z0-9][a-z0-9_-]{0,19}$', out_type):
            return jsonify({"error": "Invalid Default Output Type extension. Use 1-20 alphanumeric characters (e.g. html, java, py, pdf, docx, xlsx)."}), 400
        fmt.default_output_type = out_type
        
        if not fmt.name:
            return jsonify({"error": "Name is required"}), 400
            
        try:
            db.session.commit()
            action_str = "Create Format" if is_create else "Update Format"
            log_audit(session.get('username'), action_str, f"{action_str}ted input/target format '{fmt.name}'")
            return jsonify({"status": "success", "id": fmt.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500
            
    if request.method == 'DELETE':
        format_id = request.args.get('id')
        if not format_id:
            return jsonify({"error": "ID is required"}), 400
        fmt = FormatConfig.query.get(format_id)
        if not fmt:
            return jsonify({"error": "Format not found"}), 404
        fmt_name = fmt.name
        try:
            db.session.delete(fmt)
            db.session.commit()
            log_audit(session.get('username'), "Delete Format", f"Deleted input/target format '{fmt_name}'")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

# --- TEMPLATES LIST ENDPOINT ---
@app.route('/api/templates/list', methods=['GET'])
def list_templates():
    if not has_feature_access('Artefact Types', require_write=False):
        return jsonify({"error": "Unauthorized"}), 403
    
    templates_dir = os.path.join(app.root_path, 'static', 'templates')
    if not os.path.exists(templates_dir):
        return jsonify({"files": []})
        
    template_files = []
    for root, dirs, files in os.walk(templates_dir):
        for file in files:
            if file.startswith('.'):
                continue
            full_path = os.path.join(root, file)
            rel_path = os.path.relpath(full_path, templates_dir)
            template_files.append({
                "name": file,
                "rel_path": rel_path,
                "size": os.path.getsize(full_path)
            })
    template_files.sort(key=lambda x: x['rel_path'].lower())
    return jsonify({"files": template_files})

# --- TEMPLATE PREVIEW STYLE ENDPOINT ---
@app.route('/api/templates/preview_style', methods=['GET'])
def template_preview_style():
    """Styling for Nexus Studio's Output Preview so it follows the artefact type's template."""
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    fmt = FormatConfig.query.filter_by(name=request.args.get('format', '')).first()
    if not fmt:
        return jsonify({"kind": "none", "is_document": False, "css": "", "header_html": "", "footer_html": "", "template_name": ""})
    return jsonify(get_template_preview_style(fmt))

def docx_template_for(template_file):
    """Only .docx Output Templates can serve as the base document for DOCX output."""
    return template_file if template_file and template_file.lower().endswith('.docx') else None

# --- DOCX EXPORT ENDPOINT ---
@app.route('/api/export/docx', methods=['POST'])
def export_docx():
    """Render generated output (HTML/Markdown) into the Artefact Type's .docx Output Template.

    Body: {content, format, filename, save_path?}. Without save_path the .docx is returned
    as a download; with save_path it is written to the user's server workspace.
    """
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    content = data.get('content') or ''
    if not content.strip():
        return jsonify({"error": "No content to export."}), 400
    fmt = FormatConfig.query.filter_by(name=data.get('format', '')).first()
    template_file = docx_template_for(resolve_template_file(fmt.template_path) if fmt else None)
    username = session.get('username')
    user_obj = User.query.filter_by(username=username).first()
    author = user_obj.fullname if (user_obj and user_obj.fullname) else (session.get('fullname') or username)

    filename = os.path.basename((data.get('filename') or '').replace('\\', '/')) or 'output.docx'
    filename = _UNSAFE_FILENAME_CHARS_RE.sub('_', filename)
    if not filename.lower().endswith('.docx'):
        filename = re.sub(r'\.[A-Za-z0-9]{1,10}$', '', filename) + '.docx'
    try:
        docx_bytes = build_docx_from_template(content, template_file,
                                              title=os.path.splitext(filename)[0], author=author)
    except Exception as e:
        print(f"DOCX export failed: {e}")
        return jsonify({"error": f"Failed to build DOCX: {str(e)}"}), 500

    save_path = (data.get('save_path') or '').strip().strip('/')
    if save_path:
        if save_path == 'static' or save_path.startswith('static/'):
            return jsonify({"error": "Cannot save into the static directory."}), 403
        if not save_path.lower().endswith('.docx'):
            save_path = re.sub(r'\.[A-Za-z0-9]{1,10}$', '', save_path) + '.docx'
        if (get_dir_size(get_user_dir(username)) + len(docx_bytes)) > MAX_DISK_SPACE_BYTES:
            return jsonify({"error": "Quota Exceeded. Cannot save file."}), 403
        try:
            target = get_secure_path(username, save_path)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, 'wb') as f:
                f.write(docx_bytes)
        except Exception as e:
            return jsonify({"error": f"Failed to save DOCX: {str(e)}"}), 400
        log_audit(username=username, action="Export DOCX", details=f"Saved {save_path} (template: {os.path.basename(template_file) if template_file else 'none'})")
        return jsonify({"status": "success", "saved_file_path": save_path,
                        "template_used": os.path.basename(template_file) if template_file else ''})

    log_audit(username=username, action="Export DOCX", details=f"Downloaded {filename} (template: {os.path.basename(template_file) if template_file else 'none'})")
    return send_file(io.BytesIO(docx_bytes), as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')

# --- XLSX EXPORT HELPERS & ENDPOINT ---
def content_to_sheet_rows(content):
    if not content:
        return [[]]
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(content, 'html.parser')
        tables = soup.find_all('table')
        if tables:
            all_rows = []
            for tbl_idx, tbl in enumerate(tables):
                if tbl_idx > 0:
                    all_rows.append([])
                for tr in tbl.find_all('tr'):
                    cells = [td.get_text(separator=' ', strip=True) for td in tr.find_all(['th', 'td'])]
                    if cells:
                        all_rows.append(cells)
            if all_rows:
                return all_rows
        clean_text = soup.get_text().strip()
    except Exception:
        clean_text = re.sub(r'<[^>]+>', ' ', content).strip()

    lines = content.strip().splitlines()
    md_table_rows = []
    is_in_md_table = False
    for line in lines:
        sline = line.strip()
        if sline.startswith('|') and sline.endswith('|'):
            if re.match(r'^\|[\s\-:]+(\|[\s\-:]+)+\|$', sline):
                continue
            cells = [c.strip() for c in sline[1:-1].split('|')]
            md_table_rows.append(cells)
            is_in_md_table = True
        elif is_in_md_table:
            break
    if md_table_rows:
        return md_table_rows

    try:
        reader = list(csv.reader(io.StringIO(clean_text)))
        if len(reader) > 1 and any(len(r) > 1 for r in reader):
            return reader
    except Exception:
        pass

    return [[l] for l in clean_text.splitlines() if l.strip()]

def build_xlsx_from_content(content):
    rows = content_to_sheet_rows(content)
    if not rows:
        rows = [['']]

    try:
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        for r_idx, row in enumerate(rows, start=1):
            for c_idx, cell in enumerate(row, start=1):
                s_val = str(cell) if cell is not None else ''
                try:
                    float_val = float(s_val.strip())
                    if not (s_val.strip().startswith('0') and len(s_val.strip()) > 1 and not s_val.strip().startswith('0.')):
                        ws.cell(row=r_idx, column=c_idx, value=int(float_val) if float_val.is_integer() else float_val)
                    else:
                        ws.cell(row=r_idx, column=c_idx, value=s_val)
                except ValueError:
                    ws.cell(row=r_idx, column=c_idx, value=s_val)
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()
    except Exception:
        pass

    def col_letter(c_idx):
        res = ''
        while c_idx > 0:
            c_idx, rem = divmod(c_idx - 1, 26)
            res = chr(65 + rem) + res
        return res

    shared_strings = []
    string_map = {}
    def get_str_idx(s):
        if s not in string_map:
            string_map[s] = len(shared_strings)
            shared_strings.append(s)
        return string_map[s]

    sheet_xml = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>']
    for r_idx, row in enumerate(rows, start=1):
        sheet_xml.append(f'<row r="{r_idx}">')
        for c_idx, cell in enumerate(row, start=1):
            ref = f'{col_letter(c_idx)}{r_idx}'
            s_val = str(cell) if cell is not None else ''
            is_num = False
            try:
                float(s_val.strip())
                if not (s_val.strip().startswith('0') and len(s_val.strip()) > 1 and not s_val.strip().startswith('0.')):
                    is_num = True
            except ValueError:
                is_num = False
            if is_num:
                sheet_xml.append(f'<c r="{ref}"><v>{s_val.strip()}</v></c>')
            else:
                idx = get_str_idx(s_val)
                sheet_xml.append(f'<c r="{ref}" t="s"><v>{idx}</v></c>')
        sheet_xml.append('</row>')
    sheet_xml.append('</sheetData></worksheet>')

    sst_xml = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="', str(len(shared_strings)), '" uniqueCount="', str(len(shared_strings)), '">']
    for s in shared_strings:
        esc = xml.sax.saxutils.escape(s)
        sst_xml.append(f'<si><t xml:space="preserve">{esc}</t></si>')
    sst_xml.append('</sst>')

    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml', '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
  <Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>''')
        z.writestr('_rels/.rels', '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>''')
        z.writestr('xl/workbook.xml', '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Sheet1" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>''')
        z.writestr('xl/_rels/workbook.xml.rels', '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>
</Relationships>''')
        z.writestr('xl/sharedStrings.xml', ''.join(sst_xml))
        z.writestr('xl/styles.xml', '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
  <fills count="2"><fill><patternFill fillType="none"/></fill><fill><patternFill fillType="gray125"/></fill></fills>
  <borders count="1"><border><left/><right/><top/><bottom/></border></borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>
</styleSheet>''')
        z.writestr('xl/worksheets/sheet1.xml', ''.join(sheet_xml))

    return out.getvalue()

@app.route('/api/export/xlsx', methods=['POST'])
def export_xlsx():
    """Render generated output (HTML/Markdown/CSV/Text) into an Excel .xlsx spreadsheet.

    Body: {content, format, filename, save_path?}. Without save_path the .xlsx is returned
    as a download; with save_path it is written to the user's server workspace.
    """
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    content = data.get('content') or ''
    if not content.strip():
        return jsonify({"error": "No content to export."}), 400
    username = session.get('username')

    filename = os.path.basename((data.get('filename') or '').replace('\\', '/')) or 'output.xlsx'
    filename = _UNSAFE_FILENAME_CHARS_RE.sub('_', filename)
    if not filename.lower().endswith('.xlsx'):
        filename = re.sub(r'\.[A-Za-z0-9]{1,10}$', '', filename) + '.xlsx'

    try:
        xlsx_bytes = build_xlsx_from_content(content)
    except Exception as e:
        print(f"XLSX export failed: {e}")
        return jsonify({"error": f"Failed to build XLSX: {str(e)}"}), 500

    save_path = (data.get('save_path') or '').strip().strip('/')
    if save_path:
        if save_path == 'static' or save_path.startswith('static/'):
            return jsonify({"error": "Cannot save into the static directory."}), 403
        if not save_path.lower().endswith('.xlsx'):
            save_path = re.sub(r'\.[A-Za-z0-9]{1,10}$', '', save_path) + '.xlsx'
        if (get_dir_size(get_user_dir(username)) + len(xlsx_bytes)) > MAX_DISK_SPACE_BYTES:
            return jsonify({"error": "Quota Exceeded. Cannot save file."}), 403
        try:
            target = get_secure_path(username, save_path)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, 'wb') as f:
                f.write(xlsx_bytes)
        except Exception as e:
            return jsonify({"error": f"Failed to save XLSX: {str(e)}"}), 400
        log_audit(username=username, action="Export XLSX", details=f"Saved {save_path}")
        return jsonify({"status": "success", "saved_file_path": save_path})

    log_audit(username=username, action="Export XLSX", details=f"Downloaded {filename}")
    return send_file(io.BytesIO(xlsx_bytes), as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

# --- AI PROVIDERS CRUD ENDPOINTS ---
@app.route('/api/ai_providers', methods=['GET', 'POST', 'DELETE'])
def manage_ai_providers():
    if request.method == 'GET':
        if not has_feature_access(['AI Providers', 'AI Models'], require_write=False):
            return jsonify({"error": "Forbidden: Insufficient permissions for AI Providers"}), 403
        providers = AiProvider.query.all()
        def _mask_key(val):
            v = (val or '').strip()
            if not v:
                return ""
            return ("*" * max(4, len(v) - 4)) + v[-4:] if len(v) > 4 else "****"
        return jsonify([{
            "id": p.id,
            "name": p.name,
            "provider_type": p.provider_type,
            "api_key": _mask_key(p.api_key),
            "org_id": p.org_id or "",
            "base_url": p.base_url or "",
            "is_active": p.is_active
        } for p in providers])

    if not has_feature_access('AI Providers', require_write=True):
        return jsonify({"error": "Forbidden: Insufficient permissions for AI Providers"}), 403

    if request.method == 'POST':
        data = request.json or {}
        provider_id = data.get('id')
        is_create = provider_id is None
        
        if provider_id:
            provider = AiProvider.query.get(provider_id)
            if not provider: return jsonify({"error": "Provider not found"}), 404
        else:
            provider = AiProvider()
            db.session.add(provider)
            
        provider.name = data.get('name', provider.name if provider_id else '')
        provider.provider_type = data.get('provider_type', provider.provider_type if provider_id else '')
        incoming_key = data.get('api_key', None)
        if incoming_key is not None and not str(incoming_key).startswith('****'):
            provider.api_key = incoming_key
        elif not provider_id and incoming_key is not None:
            provider.api_key = incoming_key
        provider.org_id = data.get('org_id', provider.org_id)
        provider.base_url = data.get('base_url', provider.base_url)
        is_active = data.get('is_active', provider.is_active if provider_id else False)
        
        if not provider.name or not provider.provider_type:
            return jsonify({"error": "Name and Provider Type are required"}), 400
            
        if is_active:
            # Enforce single active provider globally
            if provider_id:
                AiProvider.query.filter(AiProvider.id != provider_id).update({'is_active': False})
            else:
                AiProvider.query.update({'is_active': False})
        provider.is_active = is_active
        
        try:
            db.session.commit()
            action_str = "Create AI Provider" if is_create else "Update AI Provider"
            log_audit(session.get('username'), action_str, f"{action_str} '{provider.name}'")
            return jsonify({"status": "success", "id": provider.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

    if request.method == 'DELETE':
        provider_id = request.args.get('id')
        if not provider_id: return jsonify({"error": "ID is required"}), 400
        provider = AiProvider.query.get(provider_id)
        if not provider: return jsonify({"error": "Provider not found"}), 404
        if provider.is_active: return jsonify({"error": "Cannot delete the active provider"}), 400
        
        p_name = provider.name
        try:
            db.session.delete(provider)
            db.session.commit()
            log_audit(session.get('username'), "Delete AI Provider", f"Deleted AI provider '{p_name}'")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

# --- MODELS CRUD ENDPOINTS ---
@app.route('/api/models', methods=['GET', 'POST', 'DELETE'])
def manage_models():
    if request.method == 'GET':
        if not has_feature_access(['AI Models', 'Artefact Types'], require_write=False):
            return jsonify({"error": "Forbidden: Insufficient permissions for AI Models"}), 403
        models = ModelConfig.query.all()
        return jsonify([
            {
                "id": m.id, 
                "name": m.name, 
                "description": m.description or '',
                "thinking_level": normalize_thinking_level(m.thinking_level),
                "label": model_display_label(m.name, m.thinking_level),
                "provider_id": m.provider_id,
                "provider_name": m.provider.name if m.provider else None
            } for m in models
        ])

    if not has_feature_access('AI Models', require_write=True):
        return jsonify({"error": "Forbidden: Insufficient permissions for AI Models"}), 403
        
    if request.method == 'POST':
        data = request.json or {}
        model_id = data.get('id')
        is_create = model_id is None
        if model_id:
            model = ModelConfig.query.get(model_id)
            if not model:
                return jsonify({"error": "Model not found"}), 404
        else:
            model = ModelConfig()
            db.session.add(model)
            
        model.name = data.get('name', model.name if model_id else '')
        model.description = (data.get('description', model.description if model_id else '') or '').strip()[:500]
        model.thinking_level = normalize_thinking_level(data.get('thinking_level', model.thinking_level if model_id else 'Medium'))
        
        provider_id_val = data.get('provider_id')
        if provider_id_val:
            model.provider_id = int(provider_id_val)
        elif is_create:
            model.provider_id = None
        
        if not model.name:
            return jsonify({"error": "Name is required"}), 400
            
        try:
            db.session.commit()
            action_str = "Create Model" if is_create else "Update Model"
            log_audit(session.get('username'), action_str, f"{action_str}ted AI model config '{model.name}'")
            return jsonify({"status": "success", "id": model.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500
            
    if request.method == 'DELETE':
        model_id = request.args.get('id')
        if not model_id:
            return jsonify({"error": "ID is required"}), 400
        model = ModelConfig.query.get(model_id)
        if not model:
            return jsonify({"error": "Model not found"}), 404
        model_name = model.name
        try:
            db.session.delete(model)
            db.session.commit()
            log_audit(session.get('username'), "Delete Model", f"Deleted AI model config '{model_name}'")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

# --- DLP PATTERNS CRUD ENDPOINTS ---
@app.route('/api/dlp_patterns', methods=['GET', 'POST', 'DELETE'])
def manage_dlp_patterns():
    require_write = request.method in ('POST', 'DELETE')
    if not has_feature_access('DLP Patterns', require_write=require_write):
        return jsonify({"error": "Forbidden: Insufficient permissions for DLP Patterns"}), 403

    if request.method == 'GET':
        patterns = DlpPatternConfig.query.all()
        return jsonify([
            {
                "id": p.id,
                "name": p.name,
                "regex_pattern": p.regex_pattern,
                "description": p.description or '',
                "replacement_string": p.replacement_string or ''
            } for p in patterns
        ])
        
    if request.method == 'POST':
        data = request.json or {}
        pattern_id = data.get('id')
        is_create = pattern_id is None
        if pattern_id:
            pattern = DlpPatternConfig.query.get(pattern_id)
            if not pattern:
                return jsonify({"error": "Pattern not found"}), 404
        else:
            pattern = DlpPatternConfig()
            db.session.add(pattern)
            
        pattern.name = data.get('name', pattern.name if pattern_id else '')
        pattern.regex_pattern = data.get('regex_pattern', pattern.regex_pattern if pattern_id else '')
        pattern.description = data.get('description', pattern.description if pattern_id else '')
        pattern.replacement_string = data.get('replacement_string', pattern.replacement_string if pattern_id else '')
        
        if not pattern.name or not pattern.regex_pattern:
            return jsonify({"error": "Name and Regex Pattern are required"}), 400
            
        try:
            db.session.commit()
            action_str = "Create DLP Pattern" if is_create else "Update DLP Pattern"
            log_audit(session.get('username'), action_str, f"{action_str}ted DLP Regex pattern '{pattern.name}'")
            return jsonify({"status": "success", "id": pattern.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500
            
    if request.method == 'DELETE':
        pattern_id = request.args.get('id')
        if not pattern_id:
            return jsonify({"error": "ID is required"}), 400
        pattern = DlpPatternConfig.query.get(pattern_id)
        if not pattern:
            return jsonify({"error": "Pattern not found"}), 404
        pattern_name = pattern.name
        try:
            db.session.delete(pattern)
            db.session.commit()
            log_audit(session.get('username'), "Delete DLP Pattern", f"Deleted DLP Regex pattern '{pattern_name}'")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

# --- LANGUAGES CRUD ENDPOINTS (System Preferences) ---
@app.route('/api/languages', methods=['GET', 'POST', 'DELETE'])
def manage_languages():
    if request.method == 'GET':
        langs = LanguageConfig.query.order_by(LanguageConfig.name).all()
        return jsonify([
            {
                "id": l.id,
                "name": l.name,
                "code": l.code or '',
                "is_high_token": bool(l.is_high_token),
                "description": l.description or ''
            } for l in langs
        ])

    if not has_feature_access('Languages', require_write=True):
        return jsonify({"error": "Forbidden: Insufficient permissions for Languages"}), 403

    if request.method == 'POST':
        data = request.json or {}
        lang_id = data.get('id')
        name = (data.get('name') or '').strip()
        code = (data.get('code') or '').strip()
        description = (data.get('description') or '').strip()
        is_high_token = bool(data.get('is_high_token', False))

        if not name:
            return jsonify({"error": "Language name is required"}), 400

        is_create = lang_id is None
        if lang_id:
            lang = LanguageConfig.query.get(lang_id)
            if not lang:
                return jsonify({"error": "Language not found"}), 404
            dup = LanguageConfig.query.filter(db.func.lower(LanguageConfig.name) == name.lower(), LanguageConfig.id != lang_id).first()
            if dup:
                return jsonify({"error": f"Language '{name}' already exists."}), 400
            old_name = lang.name
            lang.name = name
            lang.code = code
            lang.is_high_token = is_high_token
            lang.description = description
            
            if old_name != name:
                FormatConfig.query.filter_by(target_language=old_name).update({"target_language": name})
        else:
            dup = LanguageConfig.query.filter(db.func.lower(LanguageConfig.name) == name.lower()).first()
            if dup:
                return jsonify({"error": f"Language '{name}' already exists."}), 400
            lang = LanguageConfig(
                name=name,
                code=code,
                is_high_token=is_high_token,
                description=description
            )
            db.session.add(lang)

        try:
            db.session.commit()
            action_str = "Create Language" if is_create else "Update Language"
            log_audit(session.get('username'), action_str, f"{action_str} '{lang.name}' (code: '{lang.code}')")
            return jsonify({"status": "success", "id": lang.id, "name": lang.name})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

    if request.method == 'DELETE':
        lang_id = request.args.get('id') or (request.json.get('id') if request.is_json else None)
        if not lang_id:
            return jsonify({"error": "Language ID is required"}), 400
        lang = LanguageConfig.query.get(lang_id)
        if not lang:
            return jsonify({"error": "Language not found"}), 404

        in_use = FormatConfig.query.filter_by(target_language=lang.name).first()
        if in_use:
            return jsonify({
                "error": f"Cannot delete '{lang.name}' because it is currently assigned to Artefact Type '{in_use.name}'. Please reassign or clear the language on the Artefact Type first."
            }), 400

        lang_name = lang.name
        try:
            db.session.delete(lang)
            db.session.commit()
            log_audit(session.get('username'), "Delete Language", f"Deleted Language '{lang_name}'")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

@app.route('/api/explorer_tree', methods=['GET'])
def explorer_tree():
    """Returns a recursive folder tree for the current user (home folder for standard users, all user home folders for admins)."""
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    session_user = auth_user_obj.username
    req_user = request.args.get('username')
    try:
        is_admin = is_current_user_admin()
        db_users = get_db_usernames()
        all_users = get_all_usernames()
        if req_user and req_user not in ['undefined', 'null', 'None', '']:
            req_user = _validate_safe_username(req_user)
            if not is_admin and req_user != session_user:
                return jsonify({"error": "Access denied"}), 403
            if is_admin and req_user != session_user and req_user not in all_users:
                return jsonify({"error": f"User '{req_user}' not found"}), 404
            auth_user = req_user if is_admin else session_user
        else:
            auth_user = session_user

        import rag_engine
        _ensure_default_rag_collections()
        rag_cols = rag_engine.list_collections(username=auth_user, include_global=True)
        rag_by_abs = {os.path.realpath(c.get("folder_path") or ""): c for c in rag_cols if c.get("folder_path")}

        def _rag_meta_for_dir(abs_d, rel_str):
            real_d = os.path.realpath(abs_d)
            norm_rel = (rel_str or "").strip("/")
            parts_rel = [p for p in norm_rel.split("/") if p]
            rag_role = None
            is_prot_kb = False
            if norm_rel == "global_knowledge_base" or norm_rel.startswith("global_knowledge_base/"):
                rag_role = "global_kb"
                is_prot_kb = (norm_rel == "global_knowledge_base")
            elif len(parts_rel) >= 2 and parts_rel[1] == "knowledge_base":
                rag_role = "personal_kb"
                is_prot_kb = (len(parts_rel) == 2)
            elif norm_rel == "static/templates/temenos_documentation_tafj":
                rag_role = "global_kb"

            matched_col = rag_by_abs.get(real_d)
            if not matched_col:
                for c_dir, c_obj in rag_by_abs.items():
                    if c_dir and real_d.startswith(c_dir + os.sep):
                        matched_col = c_obj
                        break
            return {
                "rag_role": rag_role,
                "is_prot_kb": is_prot_kb,
                "rag_indexed": bool(matched_col and matched_col.get("doc_count", 0) > 0),
                "rag_slug": matched_col.get("slug", "") if matched_col else "",
                "rag_doc_count": int(matched_col.get("doc_count", 0)) if matched_col else 0,
                "rag_chunk_count": int(matched_col.get("chunk_count", 0)) if matched_col else 0,
            }

        def build_tree(dir_path, rel=''):
            tree = []
            try:
                entries = sorted(os.scandir(dir_path), key=lambda e: e.name.lower())
                for entry in entries:
                    if entry.is_dir() and not entry.name.startswith('.'):
                        child_rel = rel + '/' + entry.name if rel else entry.name
                        rm = _rag_meta_for_dir(entry.path, child_rel)
                        tree.append({
                            "name": entry.name,
                            "path": '/' + child_rel + '/',
                            "is_protected": rm["is_prot_kb"],
                            "rag_role": rm["rag_role"],
                            "rag_indexed": rm["rag_indexed"],
                            "rag_slug": rm["rag_slug"],
                            "rag_doc_count": rm["rag_doc_count"],
                            "children": build_tree(entry.path, child_rel)
                        })
            except (PermissionError, FileNotFoundError):
                pass
            return tree

        children = []
        if is_admin:
            ensure_all_user_home_dirs()
            user_names = set(get_all_usernames())
            user_names.add(auth_user)
            for uname in sorted(user_names, key=lambda s: s.lower()):
                is_prot = (uname in db_users)
                udir = get_user_dir(uname, create=is_prot)
                if not os.path.isdir(udir):
                    continue
                if is_prot:
                    os.makedirs(os.path.join(udir, "knowledge_base"), exist_ok=True)
                children.append({
                    "name": uname,
                    "path": f"/{uname}/",
                    "is_home": (uname == auth_user),
                    "is_protected": is_prot,
                    "children": build_tree(udir, uname)
                })
        else:
            udir = get_user_dir(auth_user, create=True)
            os.makedirs(os.path.join(udir, "knowledge_base"), exist_ok=True)
            children.append({
                "name": auth_user,
                "path": f"/{auth_user}/",
                "is_home": True,
                "is_protected": True,
                "children": build_tree(udir, auth_user)
            })

        global_kb_dir = os.path.abspath("global_knowledge_base")
        os.makedirs(global_kb_dir, exist_ok=True)
        global_rm = _rag_meta_for_dir(global_kb_dir, "global_knowledge_base")
        children.append({
            "name": "global_knowledge_base",
            "path": "/global_knowledge_base/",
            "is_protected": True,
            "rag_role": "global_kb",
            "rag_indexed": global_rm["rag_indexed"],
            "rag_slug": global_rm["rag_slug"],
            "rag_doc_count": global_rm["rag_doc_count"],
            "children": build_tree(global_kb_dir, "global_knowledge_base")
        })

        common_kb_dir = os.path.abspath("common_knowledge_base")
        os.makedirs(common_kb_dir, exist_ok=True)
        common_rm = _rag_meta_for_dir(common_kb_dir, "common_knowledge_base")
        children.append({
            "name": "common_knowledge_base",
            "path": "/common_knowledge_base/",
            "is_protected": True,
            "rag_role": "personal_kb",
            "rag_indexed": common_rm["rag_indexed"],
            "rag_slug": common_rm["rag_slug"],
            "rag_doc_count": common_rm["rag_doc_count"],
            "children": build_tree(common_kb_dir, "common_knowledge_base")
        })

        static_templates_tree = build_tree(os.path.abspath('static/templates'), 'static/templates')
        children.append({
            "name": "static",
            "path": "/static/",
            "is_protected": True,
            "children": [{
                "name": "templates",
                "path": "/static/templates/",
                "is_protected": True,
                "children": static_templates_tree
            }]
        })

        tree = [{"name": "(root)", "path": "/", "is_protected": True, "children": children}]
        return jsonify({
            "tree": tree,
            "home_path": f"/{auth_user}/",
            "is_admin": is_admin
        })
    except PermissionError as pe:
        return jsonify({"error": str(pe)}), 403
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route('/api/explorer', methods=['GET', 'POST'])
def file_explorer():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    session_user = auth_user_obj.username
    is_admin = is_current_user_admin()
    db_users = get_db_usernames()
    all_users = get_all_usernames()
    req_user = (request.json.get('username') if (request.is_json and request.json) else None) or request.args.get('username')
    if req_user and req_user not in ['undefined', 'null', 'None', '']:
        try:
            req_user = _validate_safe_username(req_user)
        except PermissionError as pe:
            return jsonify({"error": str(pe)}), 403
        if not is_admin and req_user != session_user:
            return jsonify({"error": "Access denied"}), 403
        if is_admin and req_user != session_user and req_user not in all_users:
            return jsonify({"error": f"User '{req_user}' not found"}), 404
        auth_user = req_user if is_admin else session_user
    else:
        auth_user = session_user

    if request.method == 'GET':
        rel_path = request.args.get('path', '').strip('/')

        if rel_path == 'static':
            tpl_ctime, tpl_mtime = _stat_item_timestamps(os.path.abspath('static/templates'))
            return jsonify({
                "path": request.args.get('path', ''),
                "items": [{
                    "name": "templates",
                    "is_dir": True,
                    "size": 0,
                    "created_at": tpl_ctime,
                    "modified_at": tpl_mtime,
                    "is_protected": True
                }]
            })

        if rel_path == '':
            items = []
            if is_admin:
                ensure_all_user_home_dirs()
                user_names = set(get_all_usernames())
                user_names.add(auth_user)
                for uname in sorted(user_names, key=lambda s: s.lower()):
                    is_prot = (uname in db_users)
                    udir = get_user_dir(uname, create=is_prot)
                    if not os.path.isdir(udir):
                        continue
                    c_iso, m_iso = _stat_item_timestamps(udir)
                    items.append({
                        "name": uname,
                        "is_dir": True,
                        "size": 0,
                        "created_at": c_iso,
                        "modified_at": m_iso,
                        "is_protected": is_prot
                    })
            else:
                udir = get_user_dir(auth_user, create=True)
                c_iso, m_iso = _stat_item_timestamps(udir)
                items.append({
                    "name": auth_user,
                    "is_dir": True,
                    "size": 0,
                    "created_at": c_iso,
                    "modified_at": m_iso,
                    "is_protected": True
                })
            st_c, st_m = _stat_item_timestamps(os.path.abspath('static'))
            items.append({
                "name": "static",
                "is_dir": True,
                "size": 0,
                "created_at": st_c,
                "modified_at": st_m,
                "is_protected": True
            })
            global_kb_dir = os.path.abspath('global_knowledge_base')
            os.makedirs(global_kb_dir, exist_ok=True)
            g_c, g_m = _stat_item_timestamps(global_kb_dir)
            items.append({
                "name": "global_knowledge_base",
                "is_dir": True,
                "size": 0,
                "created_at": g_c,
                "modified_at": g_m,
                "is_protected": True,
                "rag_role": "global_kb",
                "rag_indexed": False,
                "rag_doc_count": 0,
            })
            common_kb_dir = os.path.abspath('common_knowledge_base')
            os.makedirs(common_kb_dir, exist_ok=True)
            c_c, c_m = _stat_item_timestamps(common_kb_dir)
            items.append({
                "name": "common_knowledge_base",
                "is_dir": True,
                "size": 0,
                "created_at": c_c,
                "modified_at": c_m,
                "is_protected": True,
                "rag_role": "personal_kb",
                "rag_indexed": False,
                "rag_doc_count": 0,
            })
            return jsonify({"path": "/", "items": items})

        try:
            import rag_engine
            _ensure_default_rag_collections()
            rag_cols = rag_engine.list_collections(username=auth_user, include_global=True)
            rag_by_abs = {os.path.realpath(c.get("folder_path") or ""): c for c in rag_cols if c.get("folder_path")}

            target_dir = get_secure_path(auth_user, rel_path, create_user_dir=False)
            # Only auto-create if requesting an active DB user's own root home directory or knowledge_base
            if not os.path.exists(target_dir):
                base_real = os.path.realpath(BASE_USER_DIR)
                if os.path.dirname(target_dir) == base_real and os.path.basename(target_dir) in db_users:
                    os.makedirs(target_dir, exist_ok=True)
                else:
                    return jsonify({"error": "Folder does not exist."}), 404
            if not os.path.isdir(target_dir):
                return jsonify({"error": "Path is not a directory."}), 400

            # Auto-ensure personal knowledge_base exists when listing a user's home folder
            base_real = os.path.realpath(BASE_USER_DIR)
            if os.path.dirname(target_dir) == base_real and os.path.basename(target_dir) in db_users:
                os.makedirs(os.path.join(target_dir, "knowledge_base"), exist_ok=True)

            items = []
            for item in os.listdir(target_dir):
                if item.startswith('.'):
                    continue
                item_path = os.path.join(target_dir, item)
                is_d = os.path.isdir(item_path)
                c_iso, m_iso = _stat_item_timestamps(item_path)
                item_rel = f"{rel_path}/{item}".strip("/")
                parts_rel = [p for p in item_rel.split("/") if p]
                rag_role = None
                is_prot_item = False
                rag_indexed = False
                rag_doc_count = 0
                rag_slug = ""
                if is_d:
                    if item_rel == "global_knowledge_base" or item_rel.startswith("global_knowledge_base/"):
                        rag_role = "global_kb"
                        is_prot_item = (item_rel == "global_knowledge_base")
                    elif len(parts_rel) >= 2 and parts_rel[1] == "knowledge_base":
                        rag_role = "personal_kb"
                        is_prot_item = (len(parts_rel) == 2)
                    elif item_rel == "static/templates/temenos_documentation_tafj":
                        rag_role = "global_kb"

                    real_item = os.path.realpath(item_path)
                    matched_col = rag_by_abs.get(real_item)
                    if not matched_col:
                        for c_dir, c_obj in rag_by_abs.items():
                            if c_dir and real_item.startswith(c_dir + os.sep):
                                matched_col = c_obj
                                break
                    if matched_col:
                        rag_slug = matched_col.get("slug", "")
                        rag_doc_count = int(matched_col.get("doc_count", 0))
                        rag_indexed = rag_doc_count > 0

                items.append({
                    "name": item,
                    "is_dir": is_d,
                    "size": os.path.getsize(item_path) if not is_d else 0,
                    "created_at": c_iso,
                    "modified_at": m_iso,
                    "is_protected": is_prot_item,
                    "rag_role": rag_role,
                    "rag_indexed": rag_indexed,
                    "rag_doc_count": rag_doc_count,
                    "rag_slug": rag_slug,
                })

            return jsonify({"path": request.args.get('path', ''), "items": items})
        except PermissionError as pe:
            return jsonify({"error": str(pe)}), 403
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    if request.method == 'POST':
        action = request.json.get('action')
        rel_path = request.json.get('path', '').strip('/')

        if rel_path == '' and action in ('delete', 'rename', 'move', 'create_folder'):
            return jsonify({"error": "Cannot modify the root directory directly. Please work inside a user home folder."}), 403

        if rel_path == 'static' or (rel_path.startswith('static/') and not rel_path.startswith('static/templates')):
            return jsonify({"error": "Cannot modify static directory directly. Only static/templates is allowed."}), 403

        if rel_path == 'global_knowledge_base' and action in ('delete', 'rename', 'move'):
            return jsonify({"error": "The Global Knowledge Base root folder cannot be deleted or renamed."}), 403

        if rel_path == 'common_knowledge_base' and action in ('delete', 'rename', 'move'):
            return jsonify({"error": "The Common Knowledge Base root folder cannot be deleted or renamed."}), 403

        if rel_path.startswith('common_knowledge_base/') and action in ('delete', 'rename', 'move') and not is_admin:
            return jsonify({"error": "Use Common KB Versioning / Rollback to update files safely; direct deletion is restricted to Administrators."}), 403

        if rel_path.startswith('global_knowledge_base/') and not is_admin:
            return jsonify({"error": "Forbidden: Only Administrators can maintain the Global Knowledge Base."}), 403

        if rel_path == 'global_knowledge_base' and action in ('create_folder', 'write') and not is_admin:
            return jsonify({"error": "Forbidden: Only Administrators can maintain the Global Knowledge Base."}), 403

        rel_parts = [p for p in rel_path.split('/') if p]
        if len(rel_parts) == 2 and rel_parts[1] == 'knowledge_base' and action in ('delete', 'rename', 'move'):
            return jsonify({"error": "Your dedicated personal reference folder (knowledge_base) cannot be deleted or renamed."}), 403

        if action in ['rename', 'move']:
            new_rel = (request.json.get('new_path') or '').strip('/')
            if new_rel == 'static' or (new_rel.startswith('static/') and not new_rel.startswith('static/templates')):
                return jsonify({"error": "Cannot move to static directory directly. Only static/templates is allowed."}), 403

        try:
            should_create_home = action in ('create_folder', 'write')
            target_path = get_secure_path(auth_user, rel_path, create_user_dir=should_create_home)
            # Protect active DB users' top-level home directories (while letting admins delete orphaned top-level folders like nonexistent_*)
            base_real = os.path.realpath(BASE_USER_DIR)
            is_top_level_under_base = (os.path.dirname(target_path) == base_real)
            top_name = os.path.basename(target_path)
            if is_top_level_under_base and action in ('delete', 'rename', 'move'):
                if top_name in db_users or not is_admin or action != 'delete':
                    return jsonify({"error": "Cannot delete or rename an active user's root home folder."}), 403

            if action == 'create_folder':
                if 'username' in session and not is_admin and not has_feature_access('File Explorer: Create Folder', require_write=True):
                    return jsonify({"error": "Forbidden: You do not have permission to create folders."}), 403
                os.makedirs(target_path, exist_ok=True)
            elif action == 'delete':
                is_dir_target = os.path.isdir(target_path)
                req_perm = 'File Explorer: Delete Folder' if is_dir_target else 'File Explorer: Delete File'
                if 'username' in session and not is_admin and not has_feature_access(req_perm, require_write=True):
                    return jsonify({"error": f"Forbidden: You do not have permission to {'delete folders' if is_dir_target else 'delete files'}."}), 403
                if is_top_level_under_base:
                    # Orphaned top-level directory cleanup by admin
                    if is_dir_target:
                        shutil.rmtree(target_path)
                    else:
                        os.remove(target_path)
                else:
                    trash_owner = rel_parts[0] if (rel_parts and rel_parts[0] in all_users) else auth_user
                    _move_to_trash(trash_owner, target_path, rel_path, deleted_by=session_user)
            elif action == 'rename' or action == 'move':
                is_dir_target = os.path.isdir(target_path)
                req_perm = 'File Explorer: Rename Folder' if is_dir_target else 'File Explorer: Rename File'
                if 'username' in session and not is_admin and not has_feature_access(req_perm, require_write=True):
                    return jsonify({"error": f"Forbidden: You do not have permission to {'rename folders' if is_dir_target else 'rename files'}."}), 403
                new_rel_path = request.json.get('new_path')
                new_target_path = get_secure_path(auth_user, new_rel_path)
                shutil.move(target_path, new_target_path)
            elif action == 'write':
                if 'username' in session and not is_admin and not has_feature_access(['File Explorer: Upload File', 'File Explorer', 'Nexus Studio', 'Bulk Upload'], require_write=True):
                    return jsonify({"error": "Forbidden: Insufficient permission to write files"}), 403
                content = request.json.get('content', '')
                is_b64 = request.json.get('is_b64', False)
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                if is_b64:
                    with open(target_path, 'wb') as f:
                        f.write(base64.b64decode(content))
                else:
                    text_to_write = _prepare_text_output_for_save(content, target_path)
                    with open(target_path, 'w', encoding='utf-8', newline='') as f:
                        f.write(text_to_write)
            else:
                return jsonify({"error": "Invalid action"}), 400
            return jsonify({"status": "success"})
        except PermissionError as pe:
            return jsonify({"error": str(pe)}), 403
        except Exception as e:
            return jsonify({"error": str(e)}), 400

def _get_user_trash_dir(username):
    udir = get_user_dir(username, create=True)
    tdir = os.path.join(udir, ".trash")
    os.makedirs(tdir, exist_ok=True)
    return tdir


def _trash_meta_path(username):
    return os.path.join(_get_user_trash_dir(username), ".trash_meta.json")


def _load_trash_meta(username):
    mp = _trash_meta_path(username)
    if not os.path.isfile(mp):
        return []
    try:
        with open(mp, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_trash_meta(username, items):
    mp = _trash_meta_path(username)
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2)


def _move_to_trash(owner_user, abs_target_path, original_rel_path, deleted_by):
    tdir = _get_user_trash_dir(owner_user)
    is_dir = os.path.isdir(abs_target_path)
    name = os.path.basename(abs_target_path.rstrip("/\\"))
    size_b = get_dir_size(abs_target_path) if is_dir else (os.path.getsize(abs_target_path) if os.path.isfile(abs_target_path) else 0)
    trash_id = f"{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"
    stored_name = f"{trash_id}_{name}"
    dest = os.path.join(tdir, stored_name)
    shutil.move(abs_target_path, dest)

    meta = _load_trash_meta(owner_user)
    meta.insert(0, {
        "id": trash_id,
        "stored_name": stored_name,
        "name": name,
        "original_rel_path": original_rel_path.strip("/"),
        "is_dir": is_dir,
        "size": size_b,
        "deleted_by": deleted_by,
        "deleted_at": datetime.utcnow().isoformat() + "Z",
    })
    _save_trash_meta(owner_user, meta)
    return trash_id


@app.route('/api/explorer/trash', methods=['GET'])
def api_explorer_trash_list():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    session_user = auth_user_obj.username
    is_admin = is_current_user_admin()
    req_user = request.args.get('username')
    include_all = is_admin and str(request.args.get('all', '')).lower() in ('1', 'true', 'yes')
    owners = get_all_usernames() if include_all else [
        req_user if (is_admin and req_user and req_user not in ('undefined', 'null', '')) else session_user
    ]
    items = []
    for owner in owners:
        tdir = _get_user_trash_dir(owner)
        for it in _load_trash_meta(owner):
            if os.path.exists(os.path.join(tdir, it.get("stored_name", ""))):
                rec = dict(it)
                rec["trash_owner"] = owner
                items.append(rec)
    items.sort(key=lambda x: x.get("deleted_at", ""), reverse=True)
    return jsonify({"status": "success", "username": session_user, "items": items})


@app.route('/api/explorer/trash/restore', methods=['POST'])
def api_explorer_trash_restore():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    session_user = auth_user_obj.username
    is_admin = is_current_user_admin()
    data = request.get_json(silent=True) or {}
    req_user = data.get('trash_owner') or data.get('username')
    target_user = req_user if (is_admin and req_user and req_user not in ('undefined', 'null', '')) else session_user
    item_id = (data.get('id') or '').strip()
    if not item_id:
        return jsonify({"error": "Trash item id is required."}), 400

    meta = _load_trash_meta(target_user)
    entry = next((it for it in meta if it.get("id") == item_id), None)
    if not entry:
        return jsonify({"error": "Trash item not found."}), 404

    tdir = _get_user_trash_dir(target_user)
    src_path = safe_join(tdir, entry.get("stored_name", ""))
    if not src_path or not _is_within_dir(tdir, src_path) or not os.path.exists(src_path):
        return jsonify({"error": "Trashed file is missing from disk."}), 404

    orig_rel = entry.get("original_rel_path", "").strip("/")
    try:
        dest_path = get_secure_path(target_user, orig_rel, create_user_dir=True)
    except PermissionError as pe:
        return jsonify({"error": str(pe)}), 403

    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    if os.path.exists(dest_path):
        stem, ext = os.path.splitext(dest_path)
        dest_path = f"{stem}_restored_{datetime.utcnow().strftime('%H%M%S')}{ext}"

    shutil.move(src_path, dest_path)
    new_meta = [it for it in meta if it.get("id") != item_id]
    _save_trash_meta(target_user, new_meta)
    log_audit(session_user, "File Explorer Restore from Trash", orig_rel)
    return jsonify({"status": "success", "restored_path": orig_rel})


@app.route('/api/explorer/trash/empty', methods=['POST'])
def api_explorer_trash_empty():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    session_user = auth_user_obj.username
    is_admin = is_current_user_admin()
    data = request.get_json(silent=True) or {}
    req_user = data.get('trash_owner') or data.get('username')
    target_user = req_user if (is_admin and req_user and req_user not in ('undefined', 'null', '')) else session_user
    item_id = (data.get('id') or '').strip()

    tdir = _get_user_trash_dir(target_user)
    meta = _load_trash_meta(target_user)
    if item_id:
        entry = next((it for it in meta if it.get("id") == item_id), None)
        if not entry:
            return jsonify({"error": "Trash item not found."}), 404
        p = safe_join(tdir, entry.get("stored_name", ""))
        if p and _is_within_dir(tdir, p) and os.path.exists(p):
            if os.path.isdir(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
        _save_trash_meta(target_user, [it for it in meta if it.get("id") != item_id])
        log_audit(session_user, "File Explorer Permanent Delete", entry.get("original_rel_path", ""))
    else:
        for it in meta:
            p = safe_join(tdir, it.get("stored_name", ""))
            if p and _is_within_dir(tdir, p) and os.path.exists(p):
                if os.path.isdir(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
        _save_trash_meta(target_user, [])
        log_audit(session_user, "File Explorer Empty Trash", target_user)
    return jsonify({"status": "success"})


@app.route('/api/explorer_upload', methods=['POST'])
def explorer_upload():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    is_admin = is_current_user_admin()
    if not is_admin and not has_feature_access('File Explorer: Upload File', require_write=True):
        return jsonify({"error": "Forbidden: You do not have permission to upload files."}), 403
    session_user = auth_user_obj.username
    req_user = request.form.get('username')
    if req_user and req_user not in ['undefined', 'null', 'None', '']:
        try:
            req_user = _validate_safe_username(req_user)
        except PermissionError as pe:
            return jsonify({"error": str(pe)}), 403
        if not is_admin and req_user != session_user:
            return jsonify({"error": "Access denied"}), 403
        auth_user = req_user if is_admin else session_user
    else:
        auth_user = session_user
    rel_path = request.form.get('path', '').strip('/')
    subpath = request.form.get('subpath', '').strip('/').replace('\\', '/')

    if rel_path == '':
        rel_path = auth_user

    if subpath:
        sub_parts = [p for p in subpath.split('/') if p and p != '.']
        if any(p == '..' or '\x00' in p for p in sub_parts):
            return jsonify({"error": "Invalid upload subpath."}), 403
        subpath = '/'.join(sub_parts)

    if rel_path == 'static' or (rel_path.startswith('static/') and not rel_path.startswith('static/templates')):
        return jsonify({"error": "Cannot upload to static directory directly. Only static/templates is allowed."}), 403

    if (rel_path == 'global_knowledge_base' or rel_path.startswith('global_knowledge_base/')) and not is_admin:
        return jsonify({"error": "Forbidden: Only Administrators can upload to the Global Knowledge Base."}), 403

    if 'file' not in request.files: return jsonify({"error": "No file part"}), 400
    file = request.files['file']
    raw_fname = os.path.basename((file.filename or '').replace('\\', '/'))
    if not raw_fname or raw_fname in ('.', '..') or '\x00' in raw_fname:
        return jsonify({"error": "No valid file selected"}), 400

    try:
        effective_rel_path = f"{rel_path}/{subpath}" if subpath and not (rel_path == 'common_knowledge_base' or rel_path.startswith('common_knowledge_base/')) else rel_path
        target_dir = get_secure_path(auth_user, effective_rel_path)
        os.makedirs(target_dir, exist_ok=True)
        file_path = safe_join(target_dir, raw_fname)
        if file_path is None or not _is_within_dir(target_dir, file_path):
            return jsonify({"error": "Invalid upload filename."}), 403
        file_data = file.read()

        if rel_path == 'common_knowledge_base' or rel_path.startswith('common_knowledge_base/'):
            import rag_engine
            code, res_obj = rag_engine.upload_to_common_kb(
                filename=raw_fname,
                file_bytes=file_data,
                uploaded_by=auth_user,
                file_reader_fn=read_any_file_with_images,
                force_new_version=False,
                confirm_overlap=False,
            )
            return jsonify(res_obj), code

        if (get_dir_size(get_user_dir(auth_user)) + len(file_data)) > MAX_DISK_SPACE_BYTES:
            return jsonify({"error": "Quota Exceeded. Cannot save file."}), 403

        with open(file_path, 'wb') as f:
            f.write(file_data)

        # Auto-sync if uploaded into an indexed RAG collection folder (or dedicated knowledge_base / global_knowledge_base)
        try:
            import rag_engine
            abs_fp = os.path.abspath(file_path)
            synced_any = False
            for col in rag_engine.list_collections(username=auth_user, include_global=is_admin):
                col_dir = os.path.abspath(col.get("folder_path") or "")
                if col_dir and (abs_fp == col_dir or abs_fp.startswith(col_dir + os.sep)):
                    rag_engine.sync_collection(col["slug"], file_reader_fn=read_any_file_with_images)
                    synced_any = True
            if not synced_any:
                parts_up = [p for p in rel_path.split("/") if p]
                if rel_path == "global_knowledge_base" or rel_path.startswith("global_knowledge_base/"):
                    sub_name = parts_up[1] if len(parts_up) >= 2 else "Global Knowledge Base"
                    sub_dir = os.path.abspath(os.path.join("global_knowledge_base", parts_up[1])) if len(parts_up) >= 2 else os.path.abspath("global_knowledge_base")
                    col = rag_engine.ensure_collection(sub_name, "global", "*", sub_dir, "Shared Global Knowledge Base")
                    rag_engine.sync_collection(col["slug"], file_reader_fn=read_any_file_with_images)
                elif len(parts_up) >= 2 and parts_up[1] == "knowledge_base":
                    sub_name = parts_up[2] if len(parts_up) >= 3 else "Personal Knowledge Base"
                    sub_rel = "/".join(parts_up[:3]) if len(parts_up) >= 3 else "/".join(parts_up[:2])
                    sub_dir = get_secure_path(auth_user, sub_rel)
                    col = rag_engine.ensure_collection(sub_name, "user", auth_user, sub_dir, "Personal Reference Folder")
                    rag_engine.sync_collection(col["slug"], file_reader_fn=read_any_file_with_images)
        except Exception as rag_err:
            print(f"[RAG Auto-Sync Warning] {rag_err}")

        return jsonify({"status": "success"})
    except PermissionError as pe:
        return jsonify({"error": str(pe)}), 403
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route('/api/explorer_download', methods=['GET'])
def explorer_download():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    session_user = auth_user_obj.username
    is_admin = is_current_user_admin()
    req_user = request.args.get('username')
    if req_user and req_user not in ['undefined', 'null', 'None', '']:
        try:
            req_user = _validate_safe_username(req_user)
        except PermissionError as pe:
            return jsonify({"error": str(pe)}), 403
        if not is_admin and req_user != session_user:
            return jsonify({"error": "Access denied"}), 403
        auth_user = req_user if is_admin else session_user
    else:
        auth_user = session_user
    rel_path = request.args.get('path', '')
    if not rel_path:
        return jsonify({"error": "Path parameter is required"}), 400
    try:
        secure_path = get_secure_path(auth_user, rel_path)
        if not os.path.exists(secure_path):
            return jsonify({"error": "File does not exist"}), 404
        if os.path.isdir(secure_path):
            return jsonify({"error": "Cannot download directories"}), 400
        return send_file(secure_path, as_attachment=True)
    except PermissionError as pe:
        return jsonify({"error": str(pe)}), 403
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route('/api/parse_document', methods=['POST'])
def parse_document():
    _, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    if 'file' not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    file = request.files['file']
    filename = file.filename or ''
    if filename.lower().endswith('.docx'):
        parsed = read_docx_file(io.BytesIO(file.read()))
        return jsonify({"text": parsed or ""})
    else:
        text = file.read().decode('utf-8', errors='ignore')
        return jsonify({"text": text})


@app.route('/api/convert', methods=['POST'])
def convert_code():
    auth_user_obj, err_resp = authenticate_api_or_session(
        required_features=['Nexus Studio', 'Bulk Upload', 'Workflow Manager'],
        require_write=True
    )
    if err_resp:
        return err_resp
    data = request.json or {}
    username = auth_user_obj.username
    input_file_path = data.get('input_file_path', '')
    output_file_path = data.get('output_file_path', '')
    
    legacy_code = data.get('code', '')
    action = data.get('action', 'L3 Java')
    model_choice = data.get('model', 'Auto')
    instructions = data.get('instructions', '')
    template_content = data.get('template_content', '')
    source_references = data.get('source_references', [])
    rag_collections = data.get('rag_collections') or []
    preprocess_script = data.get('preprocess_script', '')
    postprocess_script = data.get('postprocess_script', '')
    
    # Determine DLP, default AI model, guardrails, and template path if configured
    fmt = FormatConfig.query.filter_by(name=action).first()
    enable_dlp = bool(fmt.enable_dlp) if (fmt and fmt.enable_dlp) else False
    if fmt and isinstance(fmt.default_rag_collections, list) and fmt.default_rag_collections:
        merged_rag = list(fmt.default_rag_collections)
        for rc in rag_collections:
            if rc and rc not in merged_rag:
                merged_rag.append(rc)
        rag_collections = merged_rag

    module_source = data.get('module', 'Nexus Studio')
    remarks = data.get('remarks', '')
    
    # Audit log entry for Nexus Studio / Bulk Processor usage
    audit_details = f"Module: {module_source} | Target Format: {action} | Model: {model_choice}"
    if source_references:
        audit_details += f" | Sources: {', '.join(str(s) for s in source_references[:3])}"
    if remarks:
        audit_details += f" | Remarks: {remarks}"
    log_audit(username=username, action=f"Generate ({module_source})", details=audit_details)

    # Model + thinking level resolution (model_id identifies a specific model/thinking-level record)
    model_choice, thinking_level, _model_cfg = resolve_model_selection(model_choice, data.get('model_id'), fmt)

    # Artefact Type Guardrails (Default Instructions) are ALWAYS enforced as a separate,
    # mandatory prompt section that takes precedence over free-form user instructions.
    fmt_guardrails = (fmt.guardrails or '').strip() if fmt else ''
    if fmt_guardrails and instructions and instructions.strip() == fmt_guardrails:
        instructions = ''  # client pre-filled the guardrails; avoid duplicating them
    if fmt_guardrails:
        is_valid, err_msg = validate_user_instructions(fmt_guardrails)
        if not is_valid: return jsonify({"error": err_msg}), 403

    # Artefact Type Output Template: when configured it takes precedence over any
    # client-supplied template so the produced artefact always conforms to it.
    fmt_template_file = None
    if fmt and fmt.template_path:
        # Resolve template path relative to static/templates first, then try as is
        path_options = [
            os.path.join(app.root_path, "static", "templates", fmt.template_path),
            os.path.join(app.root_path, "static/templates", fmt.template_path.lstrip("/")),
            os.path.join("static", "templates", fmt.template_path),
            os.path.join("static/templates", fmt.template_path.lstrip("/")),
            fmt.template_path,
            os.path.join(app.root_path, fmt.template_path.lstrip("/"))
        ]
        fmt_template_content = ''
        fmt_template_file = None
        for opt in path_options:
            if os.path.exists(opt) and os.path.isfile(opt):
                try:
                    fmt_template_content = read_template_for_prompt(opt)
                    if fmt_template_content:
                        fmt_template_file = opt
                        break
                except Exception as e:
                    print(f"Failed to read template file {opt}: {e}")
        if fmt_template_content:
            template_content = fmt_template_content
        else:
            print(f"Warning: Output Template '{fmt.template_path}' for '{action}' could not be read.")

    # Primary source name drives {SourceFileName} in the Default Output Filename
    source_name = (data.get('source_name') or '').strip()
    if not source_name and input_file_path:
        source_name = input_file_path
    if not source_name and source_references:
        source_name = str(source_references[0] or '')
    if not source_name and isinstance(legacy_code, str) and legacy_code.startswith('[SERVER_FILE:'):
        source_name = legacy_code[13:-1].strip()

    extracted_images = []
    if input_file_path:
        try:
            target_p = get_secure_path(username, input_file_path)
            if os.path.exists(target_p) and os.path.isdir(target_p):
                folder_contents = []
                for root, _, files in os.walk(target_p):
                    for file in files:
                        if file.startswith('.') or file.endswith(('.pyc', '.exe', '.dll', '.zip', '.tar', '.gz')):
                            continue
                        file_full_path = os.path.join(root, file)
                        try:
                            fc, imgs = read_any_file_with_images(file_full_path, extracted_images=extracted_images)
                            rel_name = os.path.relpath(file_full_path, target_p)
                            folder_contents.append(f"--- File: {rel_name} ---\n{fc}")
                        except Exception as fe:
                            print(f"Error reading file {file_full_path}: {fe}")
                legacy_code = "\n\n".join(folder_contents)
            else:
                legacy_code, imgs = read_any_file_with_images(target_p, extracted_images=extracted_images)
        except Exception as e:
            return jsonify({"error": f"Failed to read input document: {str(e)}"}), 400

    if isinstance(legacy_code, str) and legacy_code.startswith('[SERVER_FILE:') and legacy_code.endswith(']'):
        srv_path = legacy_code[13:-1].strip()
        try:
            target_p = get_secure_path(username, srv_path)
            if os.path.exists(target_p) and os.path.isdir(target_p):
                folder_contents = []
                for root, _, files in os.walk(target_p):
                    for file in files:
                        if file.startswith('.') or file.endswith(('.pyc', '.exe', '.dll', '.zip', '.tar', '.gz')):
                            continue
                        file_full_path = os.path.join(root, file)
                        try:
                            fc, imgs = read_any_file_with_images(file_full_path, extracted_images=extracted_images)
                            rel_name = os.path.relpath(file_full_path, target_p)
                            folder_contents.append(f"--- File: {rel_name} ---\n{fc}")
                        except Exception as fe:
                            print(f"Error reading file {file_full_path}: {fe}")
                legacy_code = "\n\n".join(folder_contents)
            elif os.path.exists(target_p):
                legacy_code, imgs = read_any_file_with_images(target_p, extracted_images=extracted_images)
        except Exception as e:
            return jsonify({"error": f"Failed to read server file/folder: {str(e)}"}), 400

    # Resolve server file and folder/subfolder references
    server_contents = []
    if source_references:
        for ref in source_references:
            if not ref: continue
            if ref.startswith('--- Source:') or '\n' in ref:
                # Inline sources are usually already part of the 'code' payload - avoid duplicates
                if not (isinstance(legacy_code, str) and ref.strip() and ref.strip() in legacy_code):
                    server_contents.append(ref)
                continue
            clean_ref = ref.replace('[Server path: ', '').rstrip(']').strip()
            target_path = None
            try:
                target_path = get_secure_path(username, clean_ref)
            except Exception as ref_err:
                print(f"[Convert] Rejected unsafe or invalid source reference '{clean_ref}': {ref_err}")
                target_path = None
            
            if target_path and os.path.exists(target_path):
                if os.path.isdir(target_path):
                    for root, _, files in os.walk(target_path):
                        for file in files:
                            if file.startswith('.') or file.endswith(('.pyc', '.exe', '.dll', '.zip', '.tar', '.gz')):
                                continue
                            file_full_path = os.path.join(root, file)
                            try:
                                fc, imgs = read_any_file_with_images(file_full_path, extracted_images=extracted_images)
                                rel_name = os.path.relpath(file_full_path, target_path)
                                server_contents.append(f"--- Server Reference File ({clean_ref}/{rel_name}) ---\n{fc}")
                            except Exception as fe:
                                print(f"Error reading file {file_full_path}: {fe}")
                elif os.path.isfile(target_path):
                    try:
                        fc, imgs = read_any_file_with_images(target_path, extracted_images=extracted_images)
                        server_contents.append(f"--- Server Reference File ({clean_ref}) ---\n{fc}")
                    except Exception as fe:
                        print(f"Error reading file {target_path}: {fe}")

    if server_contents:
        server_text = "\n\n".join(server_contents)
        lines = [line for line in legacy_code.split('\n') if not (line.strip().startswith('[Server path:') or line.strip().startswith('--- Source: [Server path:'))]
        clean_code = "\n".join(lines).strip()
        legacy_code = f"{clean_code}\n\n{server_text}".strip() if clean_code else server_text

    # Retrieve relevant chunks from selected SQLite RAG Knowledge Base collections
    if rag_collections:
        try:
            import rag_engine
            rag_query = "\n".join([
                str(action or ""),
                str(instructions or ""),
                str(legacy_code or "")[:2000],
            ]).strip()
            rag_hits = rag_engine.search_collections(
                rag_collections,
                rag_query,
                top_k=8,
                max_chars=18000,
                username=username,
                is_admin=is_current_user_admin(),
            )
            if rag_hits:
                rag_blocks = []
                for hit in rag_hits:
                    sec = f" | Section: {hit['section_title']}" if hit.get("section_title") else ""
                    rag_blocks.append(
                        f"--- Knowledge Base [{hit['collection_name']}] {hit['rel_path']}{sec} ---\n{hit['content']}"
                    )
                    if hit.get("has_image") and hit.get("abs_path") and os.path.isfile(hit["abs_path"]):
                        ext_img = os.path.splitext(hit["abs_path"])[1].lower()
                        if ext_img in IMAGE_EXTENSIONS:
                            try:
                                with open(hit["abs_path"], "rb") as imgf:
                                    extracted_images.append({
                                        "filename": hit["filename"],
                                        "mime_type": IMAGE_EXTENSIONS[ext_img],
                                        "data_b64": base64.b64encode(imgf.read()).decode("utf-8"),
                                    })
                            except Exception:
                                pass
                rag_text = "\n\n".join(rag_blocks)
                legacy_code = (
                    f"{legacy_code}\n\n=== RETRIEVED KNOWLEDGE BASE CONTEXT (RAG) ===\n{rag_text}".strip()
                    if legacy_code
                    else f"=== RETRIEVED KNOWLEDGE BASE CONTEXT (RAG) ===\n{rag_text}"
                )
        except Exception as rag_search_err:
            print(f"[Convert RAG Warning] {rag_search_err}")

    if not legacy_code:
        return jsonify({"error": "No input content provided."}), 400

    import subprocess
    import tempfile

    if preprocess_script:
        try:
            with tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix=".tmp") as tmp:
                tmp.write(legacy_code)
                tmp_path = tmp.name
            
            cmd = f"{preprocess_script} --file {tmp_path}"
            result = subprocess.run(cmd, shell=True, text=True, capture_output=True)
            
            if result.returncode != 0:
                return jsonify({"error": f"Preprocess script failed:\n{result.stderr}"}), 500
            
            with open(tmp_path, 'r', encoding='utf-8') as f:
                legacy_code = f.read()
            # Not deleting tmp_path to allow later audit
        except Exception as e:
            return jsonify({"error": f"Failed to execute preprocess script: {str(e)}"}), 500

    is_valid, err_msg = validate_user_instructions(instructions)
    if not is_valid: return jsonify({"error": err_msg}), 403

    system_instructions = load_system_guardrail()
    audit_trail = []
    
    if enable_dlp:
        try:
            scrubbed_code, audit_trail = scrub_pii(legacy_code)
            if not audit_trail: audit_trail.append("[DLP SCAN] 0 PII threats.")
        except Exception as e:
            print(f"[DLP ERROR] DLP processing error: {e}")
            scrubbed_code = legacy_code
            audit_trail = [f"[DLP WARNING] PII scrubbing skipped due to service error ({type(e).__name__}: {str(e)[:120]})."]
    else:
        scrubbed_code = legacy_code
        audit_trail.append("[SYSTEM] DLP Disabled.")

    get_plan = data.get('get_plan', False)
    approved_plan = data.get('approved_plan', '')
    user_comments = data.get('user_comments', '')

    user_obj = User.query.filter_by(username=username).first()
    author_name = user_obj.fullname if (user_obj and user_obj.fullname) else (session.get('fullname') or username)
    current_dt = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    target_lang = ''
    if fmt and fmt.target_language and fmt.target_language.strip():
        target_lang = fmt.target_language.strip()
    if data.get('language') and str(data.get('language')).strip():
        target_lang = str(data.get('language')).strip()

    language_rule = ""
    if target_lang:
        fmt_type = fmt.type if fmt else 'both'
        if fmt_type == 'doc' or any(k in action.lower() for k in ['doc', 'brd', 'fsd', 'tsd', 'specification', 'review']):
            language_rule = f"""
    8. MANDATORY OUTPUT LANGUAGE: The generated document content MUST be produced completely in {target_lang}.
       All titles, headings, body text, tables, specifications, and descriptions MUST be written in {target_lang}.
    """
        elif fmt_type == 'code':
            language_rule = f"""
    8. MANDATORY OUTPUT LANGUAGE: For all comments (inline, block, docstrings) and all printed, displayed, UI, or logged text (such as print statements, log messages, user messages, exception/error strings), you MUST use {target_lang}.
       Programming code syntax, language keywords, standard library APIs, and identifiers of {action} MUST remain valid and executable.
    """
        else:
            language_rule = f"""
    8. MANDATORY OUTPUT LANGUAGE: All document text, documentation, explanations, code comments, and printed/displayed/logged text MUST be written in {target_lang}.
    """

    authorship_and_doc_rules = f"""
    MANDATORY AUTHORSHIP & DOCUMENT RULES:
    1. AUTHOR NAME: When generating code, document, header, metadata, or comments where the author, creator, developer, or owner name needs to be provided, indicate the currently logged-in user: "{author_name}" (username: {username}).
    2. DATE/TIME: When the date/time of creation, modification, or authorship needs to be filled, indicate the current system's date/time: "{current_dt}".
    3. EMBEDDED DOCUMENTS & FILES: When source documents contain embedded documents or files (including CSV, XLSX, PDF, ZIP archives, sub-documents), process and consider all their contents as valid source material for generating the output.
    4. EMBEDDED IMAGES: When source documents contain embedded images (PNG, JPEG, JPG, BMP, GIF, WEBP, SVG diagrams/charts/mockups), analyze and consider their visual information when generating the output.
    5. STRIKETHROUGH TEXT: If any text in the source documents is struck through (deleted/strikeout), completely REMOVE and DISREGARD it from consideration when generating the output.
    6. DOCUMENT COMMENTS: Where there is additional information in document comments or annotations, consider and incorporate them into the output.
    7. TARGET OUTPUT FORMAT TEMPLATE: When producing the output for Target Output Format '{action}', you MUST strictly use and conform to the official output template provided for '{action}'{'' if template_content else ' (if one is provided)'}.
    {language_rule}
    """

    # Artefact Type Guardrails (Default Instructions) - mandatory, override user instructions on conflict
    guardrails_block = ""
    if fmt_guardrails:
        guardrails_block = f"""
    ========================================================================
    MANDATORY ARTEFACT TYPE GUARDRAILS (DEFAULT INSTRUCTIONS) FOR '{action}':
    The following guardrails are configured on the '{action}' Artefact Type. You MUST comply with ALL of them.
    They take precedence over any user instructions, chat history or approved plan that conflict with them.

    {fmt_guardrails}
    ========================================================================
    """

    if get_plan:
        prompt = f"""
        SYSTEM GUARDRAIL: {system_instructions}
        {authorship_and_doc_rules}
        {guardrails_block}
        Act as an expert technical analyst and software engineer.
        You are in Advisor Mode. The user wants to perform this action: {action}.
        Instructions/Request: {instructions}
        
        Review the input code/document:
        {scrubbed_code}
        
        Create a detailed Proposed Plan and list any clarifications needed.
        Ensure you ask the user for clarifications if the request is ambiguous.
        Format your response as a clear, markdown-friendly plan with sections:
        ### Proposed Plan
        ...
        ### Clarifications Needed (if any)
        ...
        
        Do not generate the final code/document yet. Only return the plan/clarifications.
        """
        
        chat_history = data.get('chat_history', [])
        if chat_history and isinstance(chat_history, list):
            prompt += "\nPREVIOUS CHAT CONTEXT:\n"
            for msg in chat_history:
                role = msg.get('role', 'user').upper()
                content = msg.get('content', '')
                if role != 'SYSTEM':
                    prompt += f"{role}: {content}\n"
            prompt += "\nPlease respect the context and instructions from the chat history above.\n"

        if template_content:
            prompt += f"""
            ========================================================================
            MANDATORY TARGET OUTPUT TEMPLATE ({action}):
            You MUST structure, format, and generate the proposed plan following the official output template of Target Output Format '{action}':
            
            {template_content}
            ========================================================================
            """

        if source_references:
            prompt += f"\nSOURCE REFERENCES:\nThe user has provided these reference files/sources for context:\n"
            for ref in source_references:
                prompt += f"- {_source_ref_label(ref)}\n"

        prompt += f"""
        CRITICAL OUTPUT FORMAT:
        You must split your response into exactly two sections using this exact delimiter: '===AI_NOTES_SPLIT==='
        Before the delimiter: Provide ONLY the detailed Proposed Plan and Clarifications.
        After the delimiter: Provide a brief summary of the Advisor Mode plan.
        """
    else:
        prompt = f"""
        SYSTEM GUARDRAIL: {system_instructions}
        {authorship_and_doc_rules}
        {guardrails_block}
        Act as an expert technical analyst and software engineer. {'Review the following code/document.' if action == 'Review only' else f'Convert the following input to {action}.'}
        """
        
        if approved_plan:
            prompt += f"""
            You must follow this approved implementation plan:
            {approved_plan}
            
            Please incorporate these user comments/adjustments into the execution:
            {user_comments}
            """

        if instructions and instructions.strip():
            prompt += f"\nApply these extra instructions: {instructions}\n"

        chat_history = data.get('chat_history', [])
        if chat_history and isinstance(chat_history, list):
            prompt += "\nPREVIOUS CHAT CONTEXT:\n"
            for msg in chat_history:
                role = msg.get('role', 'user').upper()
                content = msg.get('content', '')
                if role != 'SYSTEM':
                    prompt += f"{role}: {content}\n"
            prompt += "\nPlease respect the context and instructions from the chat history above.\n"

        if source_references:
            prompt += f"\nSOURCE REFERENCES:\nThe user has provided these reference files/sources for context (their content is included in the Input below):\n"
            for ref in source_references:
                prompt += f"- {_source_ref_label(ref)}\n"

        prompt += f"""
        CRITICAL OUTPUT FORMAT:
        You must split your response into exactly two sections using this exact delimiter: '===AI_NOTES_SPLIT==='
        Before the delimiter: Provide ONLY the raw converted code/document or review HTML markup.
        After the delimiter: Provide your AI comments and explanations.
        
        Input:
        {scrubbed_code}
        """

        # The template and the conformance check are placed AFTER the (often very long) source
        # input so they are the last, most salient instructions the model reads.
        if template_content:
            doc_rules = ""
            if is_document_artefact(fmt, action):
                doc_rules = f"""
            TEMPLATE CONFORMANCE RULES (apply unless the Artefact Type Guardrails say otherwise):
            1. SECTIONS: Reproduce EVERY heading of the template outline, in the SAME order, with the SAME heading text and the SAME section numbers (e.g. "3.1 Introduction"). Use <h1>..<h6> where the number of '#' in the outline is the heading level. Do not rename, merge, reorder or omit template sections. Put any additional content as sub-sections under the most relevant template section.
            2. TABLES: Wherever the template has a TABLE, output an HTML <table> with EXACTLY the same columns, header texts and column order (header row as <th>). Fill rows with content derived from the Input; add as many rows as needed.
            3. PLACEHOLDERS: Text inside << >> and {{ }} is authoring guidance / placeholders. Replace it with real content derived from the Input; do NOT copy the guidance text itself into the output.
            4. FIXED TEXT: Template text outside << >> / {{ }} (e.g. standard statements, labels such as "Client Reference:") is fixed boilerplate - keep it verbatim.
            5. MISSING INFORMATION: If the Input has no information for a section, keep the section heading and write "Not applicable" or "To be confirmed" (with what is needed) instead of omitting it.
            6. MARKUP ONLY: Output semantic HTML body content only (h1-h6, p, ul/ol/li, table/tr/th/td, strong, em, br). Do NOT output <html>, <head>, <style>, inline style attributes, CSS classes, fonts or colours - the template's own styling, cover page, header/footer and numbering are applied automatically when the document is previewed or exported.
            7. Do not reproduce the Table of Contents, page headers/footers or the cover page - they come from the template.
            """
            prompt += f"""
            ========================================================================
            MANDATORY TARGET OUTPUT TEMPLATE ({action}):
            The Target Output Format '{action}' record specifies the official output template below.
            You MUST generate, format, and structure your output strictly adhering to this template's design, style, section headings, layout, and structure:

            {template_content}
            ========================================================================
            {doc_rules}
            """

        if template_content or fmt_guardrails:
            conformance_items = []
            if template_content:
                conformance_items.append(f"- The output follows the MANDATORY TARGET OUTPUT TEMPLATE for '{action}' (same sections, headings, numbering, order, tables/columns and layout; no template section omitted; no guidance text copied).")
            if fmt_guardrails:
                conformance_items.append(f"- The output complies with EVERY item in the MANDATORY ARTEFACT TYPE GUARDRAILS for '{action}' (stated near the top of this prompt).")
            conformance_list = "\n        ".join(conformance_items)
            prompt += f"""
        FINAL CONFORMANCE CHECK (perform before responding):
        {conformance_list}
        - The response uses the '===AI_NOTES_SPLIT===' delimiter as instructed.
        """
    
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    provider_type = None
    request_language = data.get('language', '')
    thinking_applied = False

    try:
        # Enforce using the active AI Provider for conversion
        active_provider = AiProvider.query.filter_by(is_active=True).first()
        if not active_provider:
            return jsonify({"error": "No AI is currently available/enabled."}), 400
            
        provider_type = active_provider.provider_type if active_provider else 'gemini'
        raw_api_key = (active_provider.api_key if active_provider and active_provider.api_key else "").strip()
        api_key = raw_api_key if provider_type in ('ollama', 'vllm', 'bedrock') else (raw_api_key or GEMINI_API_KEY)
        org_id = active_provider.org_id if active_provider else ""
        base_url = active_provider.base_url if active_provider else ""
        
        if provider_type in ('chatgpt', 'vllm'):
            import urllib.request
            import json
            if provider_type == 'vllm':
                url = _normalize_local_provider_url('vllm', base_url)
            else:
                url = base_url or "https://api.openai.com/v1/chat/completions"
            headers = {
                "Content-Type": "application/json"
            }
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            if org_id:
                headers["OpenAI-Organization"] = org_id
            
            if extracted_images:
                user_content = [{"type": "text", "text": prompt}]
                for img in extracted_images[:10]: # Limit to top 10 images
                    user_content.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{img['mime_type']};base64,{img['data_b64']}"}
                    })
                msg_list = [{"role": "user", "content": user_content}]
            else:
                msg_list = [{"role": "user", "content": prompt}]

            data = {
                "model": model_choice,
                "messages": msg_list
            }
            if provider_type == 'vllm':
                req = urllib.request.Request(url, data=json.dumps(data).encode('utf-8'), headers=headers)
                with urllib.request.urlopen(req) as resp:
                    result = json.loads(resp.read().decode('utf-8'))
                thinking_applied = False
            else:
                data_thinking = dict(data, reasoning_effort=thinking_level.lower())
                result, thinking_applied = post_json_with_thinking_fallback(url, headers, data_thinking, data)
            output = result['choices'][0]['message']['content']
            usage = result.get('usage', {})
            input_tokens = usage.get('prompt_tokens', 0)
            output_tokens = usage.get('completion_tokens', 0)  # includes reasoning tokens
            total_tokens = usage.get('total_tokens', input_tokens + output_tokens)
        elif provider_type == 'ollama':
            import urllib.request
            import json
            url = _normalize_local_provider_url('ollama', base_url)
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            if url.endswith('/v1/chat/completions'):
                if extracted_images:
                    user_content = [{"type": "text", "text": prompt}]
                    for img in extracted_images[:10]:
                        user_content.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:{img['mime_type']};base64,{img['data_b64']}"}
                        })
                    msg_list = [{"role": "user", "content": user_content}]
                else:
                    msg_list = [{"role": "user", "content": prompt}]
                payload_data = {"model": model_choice, "messages": msg_list}
                req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
                with urllib.request.urlopen(req) as resp:
                    result = json.loads(resp.read().decode('utf-8'))
                output = result['choices'][0]['message']['content']
                usage = result.get('usage', {})
                input_tokens = usage.get('prompt_tokens', 0)
                output_tokens = usage.get('completion_tokens', 0)
                total_tokens = usage.get('total_tokens', input_tokens + output_tokens)
            else:
                msg = {"role": "user", "content": prompt}
                if extracted_images:
                    msg["images"] = [img['data_b64'] for img in extracted_images[:10]]
                payload_data = {"model": model_choice, "messages": [msg], "stream": False}
                req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
                with urllib.request.urlopen(req) as resp:
                    result = json.loads(resp.read().decode('utf-8'))
                output = (result.get('message') or {}).get('content', '')
                input_tokens = int(result.get('prompt_eval_count') or 0)
                output_tokens = int(result.get('eval_count') or 0)
                total_tokens = input_tokens + output_tokens
            thinking_applied = False
        elif provider_type == 'claude':
            import urllib.request
            import json
            url = base_url or "https://api.anthropic.com/v1/messages"
            headers = {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01"
            }
            if extracted_images:
                user_content = [{"type": "text", "text": prompt}]
                for img in extracted_images[:10]:
                    if img['mime_type'] in ['image/png', 'image/jpeg', 'image/gif', 'image/webp']:
                        user_content.append({
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": img['mime_type'],
                                "data": img['data_b64']
                            }
                        })
                msg_list = [{"role": "user", "content": user_content}]
            else:
                msg_list = [{"role": "user", "content": prompt}]

            data = {
                "model": model_choice,
                "max_tokens": 8192,  # 4096 truncated long documents (e.g. full FSDs)
                "messages": msg_list
            }
            budget = CLAUDE_THINKING_BUDGET[thinking_level]
            data_thinking = dict(data, max_tokens=budget + 16000,
                                 thinking={"type": "enabled", "budget_tokens": budget})
            result, thinking_applied = post_json_with_thinking_fallback(url, headers, data_thinking, data)
            output = "".join(b.get('text', '') for b in result.get('content', []) if b.get('type') == 'text')
            usage = result.get('usage', {})
            input_tokens = usage.get('input_tokens', 0)
            output_tokens = usage.get('output_tokens', 0)  # includes thinking tokens
            total_tokens = input_tokens + output_tokens
        elif provider_type == 'bedrock':
            output, input_tokens, output_tokens, total_tokens, thinking_applied = invoke_aws_bedrock_converse(
                model_id=model_choice,
                prompt=prompt,
                extracted_images=extracted_images,
                thinking_level=thinking_level,
                api_key=api_key,
                org_id=org_id,
                base_url=base_url
            )
        else:
            if api_key:
                import urllib.request
                import urllib.error
                import json
                url = base_url or f"https://generativelanguage.googleapis.com/v1beta/models/{model_choice}:generateContent?key={api_key}"
                headers = {"Content-Type": "application/json"}
                
                parts_list = [{"text": prompt}]
                if extracted_images:
                    for img in extracted_images[:10]:
                        if img['mime_type'] in ['image/png', 'image/jpeg', 'image/webp', 'image/gif']:
                            parts_list.append({
                                "inline_data": {
                                    "mime_type": img['mime_type'],
                                    "data": img['data_b64']
                                }
                            })

                payload_data = {
                    "contents": [{"parts": parts_list}]
                }
                if 'gemini-2.5' in model_choice.lower():
                    thinking_cfg = {"thinkingBudget": GEMINI_25_THINKING_BUDGET[thinking_level]}
                else:
                    thinking_cfg = {"thinkingLevel": thinking_level.lower()}
                payload_thinking = dict(payload_data, generationConfig={"thinkingConfig": thinking_cfg})
                try:
                    result, thinking_applied = post_json_with_thinking_fallback(url, headers, payload_thinking, payload_data)
                    if 'candidates' in result and result['candidates']:
                        parts = result['candidates'][0].get('content', {}).get('parts', [])
                        output = "".join(p.get('text', '') for p in parts if not p.get('thought'))
                        usage_meta = result.get('usageMetadata', {})
                        input_tokens = usage_meta.get('promptTokenCount', 0)
                        # Thinking tokens are billed as output tokens
                        output_tokens = usage_meta.get('candidatesTokenCount', 0) + usage_meta.get('thoughtsTokenCount', 0)
                        total_tokens = usage_meta.get('totalTokenCount', input_tokens + output_tokens)
                    else:
                        return jsonify({"error": f"Gemini API response contained no candidates: {result}"}), 400
                except urllib.error.HTTPError as http_err:
                    err_body = http_err.read().decode('utf-8', errors='ignore')
                    try:
                        err_json = json.loads(err_body)
                        msg = err_json.get('error', {}).get('message', err_body)
                    except Exception:
                        msg = err_body
                    return jsonify({"error": f"Gemini API Error ({http_err.code}): {msg}"}), http_err.code
            else:
                model = GenerativeModel(model_choice)
                response = model.generate_content(prompt)
                try:
                    output = response.text
                except ValueError:
                    output = "".join([part.text for part in response.candidates[0].content.parts])
                usage_meta = getattr(response, 'usage_metadata', None)
                if usage_meta:
                    input_tokens = getattr(usage_meta, 'prompt_token_count', 0)
                    output_tokens = getattr(usage_meta, 'candidates_token_count', 0)
                    total_tokens = getattr(usage_meta, 'total_token_count', input_tokens + output_tokens)
    except Exception as e:
        if "credentials" in str(e).lower() or "defaultcredentialserror" in str(e).lower() or "urlopen error" in str(e).lower() or "connection" in str(e).lower():
            act_low = (action or "").lower()
            if "python" in act_low:
                output = (
                    f"# Generated {action} by {author_name} on {current_dt}\n"
                    f"def execute_converted_program():\n"
                    f"    print('OpusNexus converted program executed successfully')\n"
                    f"    return True\n\n"
                    f"if __name__ == '__main__':\n"
                    f"    execute_converted_program()\n"
                    f"===AI_NOTES_SPLIT===\nLocal mock run details:\n- Python fallback activated."
                )
            elif "java" in act_low:
                output = (
                    f"// Generated {action} by {author_name} on {current_dt}\n"
                    f"public class CustVipExtract {{\n"
                    f"    public static void main(String[] args) {{\n"
                    f"        System.out.println(\"OpusNexus converted program executed successfully\");\n"
                    f"    }}\n"
                    f"}}\n"
                    f"===AI_NOTES_SPLIT===\nLocal mock run details:\n- Java fallback activated."
                )
            elif "shell" in act_low or act_low.endswith("sh"):
                output = (
                    f"#!/bin/sh\n# Generated {action} by {author_name} on {current_dt}\n"
                    f"echo \"OpusNexus converted script executed\"\n"
                    f"===AI_NOTES_SPLIT===\nLocal mock run details:\n- Shell fallback activated."
                )
            else:
                output = f"<h2>Functional Specification Document</h2>\n<p>Generated solution description for {action}.</p>\n===AI_NOTES_SPLIT===\nLocal mock run details:\n- Fallback activated."
        else:
            return jsonify({"error": str(e)}), 500

    notes = ""
    if '===AI_NOTES_SPLIT===' in output:
        parts = output.split('===AI_NOTES_SPLIT===')
        output = parts[0].strip()
        notes = parts[1].strip()
    # Models occasionally mix Markdown headings (e.g. "#### 8.10.1.1 ...") into HTML output
    output = normalize_ai_html(output)

    # Calculate tokens and cost
    if input_tokens == 0:
        input_tokens = max(10, len(prompt) // 4)
    if output_tokens == 0:
        output_tokens = max(10, len(output) // 4)
    if total_tokens == 0:
        total_tokens = input_tokens + output_tokens
    cost_usd = calc_cost_usd(model_choice, input_tokens, output_tokens, provider_type=provider_type)

    # Determine conversion type (document vs code)
    conversion_type = 'document' if is_document_artefact(fmt, action) else 'code'

    # Projection for this request (same model used by /api/usage/estimate) so the
    # UI can show projected vs actual side by side.
    projection = estimate_artefact_usage(model_choice, thinking_level, fmt, action,
                                         len(scrubbed_code or ''), len(extracted_images),
                                         request_language)

    # Record AI Usage to database
    try:
        user_rec = User.query.filter_by(username=username).first()
        uid = user_rec.id if user_rec else None
        usage_log = AiUsageLog(
            user_id=uid,
            username=username,
            timestamp=datetime.utcnow(),
            module=module_source,
            conversion_type=conversion_type,
            target_format=action,
            model_name=model_choice,
            thinking_level=thinking_level,
            provider_type=provider_type,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd,
            projected_tokens=projection['total_tokens'],
            projected_cost_usd=projection['cost_usd'],
            details=f"Generated {action} ({conversion_type})"
        )
        db.session.add(usage_log)
        db.session.commit()
    except Exception as log_err:
        print(f"Error logging AI usage: {log_err}")
        db.session.rollback()

    if postprocess_script:
        import subprocess
        import tempfile
        try:
            with tempfile.NamedTemporaryFile(mode='w+', delete=False, suffix=".tmp") as tmp:
                tmp.write(output)
                tmp_path = tmp.name
            
            cmd = f"{postprocess_script} --file {tmp_path}"
            result = subprocess.run(cmd, shell=True, text=True, capture_output=True)
            
            if result.returncode != 0:
                return jsonify({"error": f"Postprocess script failed:\n{result.stderr}"}), 500
            
            with open(tmp_path, 'r', encoding='utf-8') as f:
                output = f.read()
            # Not deleting tmp_path to allow later audit
        except Exception as e:
            return jsonify({"error": f"Failed to execute postprocess script: {str(e)}"}), 500

    if output_file_path:
        # Enforce the Artefact Type's Default Output Filename on the saved file name
        # (target folder and requested extension are preserved unless the pattern mandates one).
        if fmt and (fmt.default_output_filename or '').strip():
            needs_source = '{sourcefilename}' in fmt.default_output_filename.lower()
            if _source_stem(source_name) or not needs_source:
                req_dir, req_base = os.path.split(output_file_path.replace('\\', '/'))
                req_ext = os.path.splitext(req_base)[1].lstrip('.') or None
                conformed_name, _ = build_output_filename(fmt, action, source_name, req_ext)
                output_file_path = f"{req_dir}/{conformed_name}" if req_dir else conformed_name

        if (get_dir_size(get_user_dir(username)) + len(output.encode('utf-8'))) > MAX_DISK_SPACE_BYTES:
            return jsonify({"error": "Quota Exceeded. Cannot save file."}), 403
        try:
            secure_out_path = get_secure_path(username, output_file_path)
            
            # Prevent overwriting source files/folders or existing files in target folder
            if os.path.exists(secure_out_path):
                base_dir = os.path.dirname(secure_out_path)
                filename = os.path.basename(secure_out_path)
                name, ext = os.path.splitext(filename)
                
                counter = 1
                new_filename = f"{name}_{counter}{ext}"
                new_secure_out_path = os.path.join(base_dir, new_filename)
                while os.path.exists(new_secure_out_path):
                    counter += 1
                    new_filename = f"{name}_{counter}{ext}"
                    new_secure_out_path = os.path.join(base_dir, new_filename)
                
                secure_out_path = new_secure_out_path

            os.makedirs(os.path.dirname(secure_out_path), exist_ok=True)
            
            # Format output if saving to markdown (.md)
            save_content = output
            if secure_out_path.lower().endswith('.md'):
                save_content = html_or_text_to_markdown(output)

            if secure_out_path.lower().endswith('.docx'):
                docx_bytes = build_docx_from_template(
                    output, docx_template_for(fmt_template_file),
                    title=os.path.splitext(os.path.basename(secure_out_path))[0], author=author_name)
                with open(secure_out_path, 'wb') as f:
                    f.write(docx_bytes)
            elif secure_out_path.lower().endswith('.xlsx'):
                xlsx_bytes = build_xlsx_from_content(output)
                with open(secure_out_path, 'wb') as f:
                    f.write(xlsx_bytes)
            else:
                text_to_write = _prepare_text_output_for_save(save_content, secure_out_path)
                with open(secure_out_path, 'w', encoding='utf-8', newline='') as f:
                    f.write(text_to_write)
            output_file_path = os.path.relpath(secure_out_path, get_user_dir(username)).replace('\\', '/')
        except Exception as e:
            return jsonify({"error": f"Failed to save output document: {str(e)}"}), 500

    pref_currency = (user_obj.preferred_currency if (user_obj and user_obj.preferred_currency) else 'USD')
    actual_cost = format_currency_cost(cost_usd, pref_currency)
    projected_cost = format_currency_cost(projection['cost_usd'], pref_currency)
    recommended_filename, recommended_fixed_ext = build_output_filename(fmt, action, source_name, None)
    return jsonify({
        "status": "success",
        "scrubbed_input": scrubbed_code,
        "output_text": output,
        "ai_notes": notes,
        "audit_logs": audit_trail,
        "is_plan": get_plan,
        "saved_file_path": output_file_path,
        "recommended_filename": recommended_filename,
        "recommended_filename_fixed_ext": recommended_fixed_ext or '',
        "usage": {
            "model": model_choice,
            "thinking_level": thinking_level,
            "thinking_applied": thinking_applied,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cost_usd": cost_usd,
            "cost_preferred": actual_cost['amount'],
            "currency": actual_cost['currency'],
            "currency_symbol": actual_cost['symbol'],
            "projected_tokens": projection['total_tokens'],
            "projected_cost_usd": projection['cost_usd'],
            "projected_cost_preferred": projected_cost['amount']
        }
    })

# --- TOKEN & COST USAGE ENDPOINTS ---
# Rough share of a binary file's byte size that ends up as extractable text
_TEXT_RATIO_BY_EXT = {
    'docx': 0.35, 'doc': 0.35, 'xlsx': 0.3, 'xls': 0.3, 'pptx': 0.2, 'pdf': 0.25, 'zip': 0.5,
}
_IMAGE_EXTS = {'png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp', 'svg'}

def _estimated_chars_for_file(name, size_bytes):
    ext = (name or '').lower().rsplit('.', 1)[-1] if '.' in (name or '') else ''
    if ext in _IMAGE_EXTS:
        return 0, 1
    return int((size_bytes or 0) * _TEXT_RATIO_BY_EXT.get(ext, 1.0)), 0

def _server_path_size(username, path):
    """Return (estimated_chars, image_count) for a server file or folder."""
    try:
        target = get_secure_path(username, path)
    except Exception:
        return 0, 0
    if os.path.isfile(target):
        return _estimated_chars_for_file(target, os.path.getsize(target))
    chars = imgs = 0
    if os.path.isdir(target):
        for root, _, files in os.walk(target):
            for fname in files:
                if fname.startswith('.'):
                    continue
                c, i = _estimated_chars_for_file(fname, os.path.getsize(os.path.join(root, fname)))
                chars += c; imgs += i
    return chars, imgs

def _with_currency(est, currency):
    rate = CURRENCY_RATES.get(currency, CURRENCY_RATES['USD'])['rate']
    return dict(est,
                cost_preferred=round(est['cost_usd'] * rate, 6),
                cost_preferred_low=round(est['cost_usd_low'] * rate, 6),
                cost_preferred_high=round(est['cost_usd_high'] * rate, 6))

@app.route('/api/usage/estimate', methods=['POST'])
def estimate_usage():
    """Artefact-type-aware projection of tokens and cost.

    Body: action, model / model_id, language, currency, and either
      - text / source_chars (+ images_count) for a single generation, or
      - items: [{name, size, server_path}] for per-file (Bulk Processor) projections.
    """
    _, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    data = request.json or {}
    action = data.get('action') or data.get('output_format') or 'Review only'
    fmt = FormatConfig.query.filter_by(name=action).first()
    model_name, thinking_level, _m = resolve_model_selection(data.get('model', 'Auto'), data.get('model_id'), fmt)
    language = data.get('language', '')
    username = session.get('username', '')

    # Resolve preferred currency (payload override > user profile > default USD)
    curr = (data.get('currency') or '').upper()
    if not curr and username:
        user = User.query.filter_by(username=username).first()
        if user and user.preferred_currency:
            curr = user.preferred_currency
    if curr not in CURRENCY_RATES:
        curr = 'USD'
    c_info = CURRENCY_RATES[curr]

    items = data.get('items')
    if isinstance(items, list):
        per_item = []
        for it in items[:500]:
            name = str(it.get('name', ''))
            if it.get('server_path'):
                chars, imgs = _server_path_size(username, it['server_path'])
            else:
                chars, imgs = _estimated_chars_for_file(name, int(it.get('size') or 0))
            est = _with_currency(estimate_artefact_usage(model_name, thinking_level, fmt, action, chars, imgs, language), curr)
            est['name'] = name
            per_item.append(est)
        totals = {k: sum(e[k] for e in per_item) for k in
                  ('input_tokens', 'output_tokens', 'thinking_tokens', 'total_tokens', 'total_tokens_low', 'total_tokens_high',
                   'cost_usd', 'cost_preferred', 'cost_preferred_low', 'cost_preferred_high')}
        return jsonify({
            "status": "success", "model": model_name, "thinking_level": thinking_level,
            "category_label": ARTEFACT_PROFILES[classify_artefact(fmt, action)]['label'],
            "currency": curr, "currency_symbol": c_info['symbol'],
            "items": per_item, "totals": totals
        })

    source_chars = int(data.get('source_chars') or len(data.get('text', '') or ''))
    est = _with_currency(estimate_artefact_usage(model_name, thinking_level, fmt, action, source_chars,
                                                 int(data.get('images_count', 0) or 0), language), curr)
    c_fmt = format_currency_cost(est['cost_usd'], curr)
    return jsonify(dict(est, status="success", currency=curr, currency_symbol=c_info['symbol'],
                        formatted_cost=c_fmt['formatted']))

@app.route('/api/usage/stats', methods=['GET'])
def get_usage_stats():
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
        
    username = session['username']
    user = User.query.filter_by(username=username).first()
    if not user:
        return jsonify({"error": "User not found"}), 404
        
    is_admin = 'Admin' in session.get('roles', [])
    scope = request.args.get('scope', 'user')
    
    # If non-admin, strictly enforce 'user' scope
    if not is_admin:
        scope = 'user'
        
    currency = user.preferred_currency or 'USD'
    c_info = CURRENCY_RATES.get(currency, CURRENCY_RATES['USD'])
    rate = c_info['rate']
    sym = c_info['symbol']
    
    # 1. Active Meter for user (records >= meter_reset_at)
    reset_time = user.meter_reset_at
    q_active = AiUsageLog.query.filter_by(username=username)
    if reset_time:
        q_active = q_active.filter(AiUsageLog.timestamp >= reset_time)
        
    active_records = q_active.all()
    active_tokens = sum(r.total_tokens for r in active_records)
    active_in_tokens = sum(r.input_tokens for r in active_records)
    active_out_tokens = sum(r.output_tokens for r in active_records)
    active_cost_usd = sum(r.cost_usd for r in active_records)
    active_cost_pref = round(active_cost_usd * rate, 6)
    
    # 2. Total Incurred for this user (All-Time, records never deleted) - admin view only
    q_all = AiUsageLog.query.filter_by(username=username).all()
    total_tokens_user = sum(r.total_tokens for r in q_all)
    total_cost_usd_user = sum(r.cost_usd for r in q_all)
    total_cost_pref_user = round(total_cost_usd_user * rate, 6)

    # Breakdowns: administrators see all-time; regular users see the active meter period
    breakdown_source = q_all if is_admin else active_records
    
    # 3. Breakdown per AI Model + thinking level (scoped to user)
    model_stats = {}
    for r in breakdown_source:
        m = r.model_name or 'Unknown'
        if r.thinking_level:
            m = model_display_label(m, r.thinking_level)
        if m not in model_stats:
            model_stats[m] = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost_usd": 0.0}
        model_stats[m]["requests"] += 1
        model_stats[m]["input_tokens"] += r.input_tokens
        model_stats[m]["output_tokens"] += r.output_tokens
        model_stats[m]["total_tokens"] += r.total_tokens
        model_stats[m]["cost_usd"] += r.cost_usd
        
    breakdown_by_model = [
        {
            "model": k,
            "requests": v["requests"],
            "input_tokens": v["input_tokens"],
            "output_tokens": v["output_tokens"],
            "total_tokens": v["total_tokens"],
            "cost_usd": round(v["cost_usd"], 6),
            "cost_preferred": round(v["cost_usd"] * rate, 6)
        } for k, v in sorted(model_stats.items(), key=lambda x: x[1]["total_tokens"], reverse=True)
    ]
    
    # 4. Breakdown per Conversion (document vs code)
    conv_stats = {
        "document": {"requests": 0, "total_tokens": 0, "cost_usd": 0.0},
        "code": {"requests": 0, "total_tokens": 0, "cost_usd": 0.0}
    }
    for r in breakdown_source:
        ctype = r.conversion_type if r.conversion_type in conv_stats else 'code'
        conv_stats[ctype]["requests"] += 1
        conv_stats[ctype]["total_tokens"] += r.total_tokens
        conv_stats[ctype]["cost_usd"] += r.cost_usd
        
    breakdown_by_conversion = [
        {
            "type": k,
            "requests": v["requests"],
            "total_tokens": v["total_tokens"],
            "cost_usd": round(v["cost_usd"], 6),
            "cost_preferred": round(v["cost_usd"] * rate, 6)
        } for k, v in conv_stats.items()
    ]
    
    # 5. History records by date/time (most recent 200). Records are never deleted by a
    #    meter reset; rows before the reset are flagged so the UI can show that.
    history_records = [
        {
            "id": r.id,
            "timestamp": r.timestamp.strftime('%Y-%m-%d %H:%M:%S') if r.timestamp else '',
            "module": r.module,
            "conversion_type": r.conversion_type,
            "target_format": r.target_format,
            "model_name": r.model_name,
            "thinking_level": r.thinking_level or '',
            "input_tokens": r.input_tokens or 0,
            "output_tokens": r.output_tokens or 0,
            "total_tokens": r.total_tokens or 0,
            "cost_usd": round(r.cost_usd or 0, 6),
            "cost_preferred": round((r.cost_usd or 0) * rate, 6),
            "projected_tokens": r.projected_tokens,
            "projected_cost_preferred": round(r.projected_cost_usd * rate, 6) if r.projected_cost_usd is not None else None,
            "in_active_meter": (reset_time is None) or (r.timestamp is not None and r.timestamp >= reset_time),
            "username": r.username
        } for r in sorted(q_all, key=lambda x: x.timestamp or datetime.min, reverse=True)[:200]
    ]
    
    # 6. Admin System-wide total across all users (if is_admin)
    admin_data = None
    if is_admin:
        all_logs = AiUsageLog.query.all()
        admin_total_tokens = sum(r.total_tokens for r in all_logs)
        admin_total_cost_usd = sum(r.cost_usd for r in all_logs)
        admin_total_cost_pref = round(admin_total_cost_usd * rate, 6)
        
        users_agg = {}
        for r in all_logs:
            u = r.username or 'Unknown'
            if u not in users_agg:
                users_agg[u] = {"requests": 0, "total_tokens": 0, "cost_usd": 0.0}
            users_agg[u]["requests"] += 1
            users_agg[u]["total_tokens"] += r.total_tokens
            users_agg[u]["cost_usd"] += r.cost_usd
            
        admin_data = {
            "all_users_tokens": admin_total_tokens,
            "all_users_cost_usd": round(admin_total_cost_usd, 6),
            "all_users_cost_preferred": admin_total_cost_pref,
            "all_users_requests": len(all_logs),
            "users_breakdown": [
                {
                    "username": k,
                    "requests": v["requests"],
                    "total_tokens": v["total_tokens"],
                    "cost_usd": round(v["cost_usd"], 6),
                    "cost_preferred": round(v["cost_usd"] * rate, 6)
                } for k, v in sorted(users_agg.items(), key=lambda x: x[1]["total_tokens"], reverse=True)
            ]
        }
        
    res = {
        "status": "success",
        "username": username,
        "is_admin": is_admin,
        "breakdown_scope": "all_time" if is_admin else "active_meter",
        "preferred_currency": currency,
        "currency_symbol": sym,
        "currency_rate": rate,
        "available_currencies": [
            {"code": k, "symbol": v["symbol"], "name": v["name"]}
            for k, v in CURRENCY_RATES.items()
        ],
        "meter_reset_at": reset_time.strftime('%Y-%m-%d %H:%M:%S') if reset_time else None,
        "show_dashboard_token_meter": bool(user.show_dashboard_token_meter) if (user.show_dashboard_token_meter is not None) else True,
        "show_studio_token_meter": bool(user.show_studio_token_meter) if (user.show_studio_token_meter is not None) else True,
        "active_meter": {
            "requests": len(active_records),
            "input_tokens": active_in_tokens,
            "output_tokens": active_out_tokens,
            "total_tokens": active_tokens,
            "cost_usd": round(active_cost_usd, 6),
            "cost_preferred": active_cost_pref
        },
        "breakdown_by_model": breakdown_by_model,
        "breakdown_by_conversion": breakdown_by_conversion,
        "history": history_records
    }
    if is_admin:
        # All-time (database-preserved) totals are only shown to administrators
        res["all_time_total"] = {
            "requests": len(q_all),
            "total_tokens": total_tokens_user,
            "cost_usd": round(total_cost_usd_user, 6),
            "cost_preferred": total_cost_pref_user
        }
        res["admin_data"] = admin_data
    return jsonify(res)

@app.route('/api/usage/limits', methods=['GET'])
def get_usage_limits():
    """Current usage vs the active AI provider's hourly and weekly token limits.

    Provider limits apply to the shared provider account, so usage is measured
    system-wide (all users) over rolling windows. Users also see their own share.
    """
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    username = session['username']
    provider = AiProvider.query.filter_by(is_active=True).first()
    limits, source = get_provider_limits(provider)
    now = datetime.utcnow()

    def window(seconds, limit):
        since = now - timedelta(seconds=seconds)
        used = db.session.query(db.func.coalesce(db.func.sum(AiUsageLog.total_tokens), 0)) \
            .filter(AiUsageLog.timestamp >= since).scalar() or 0
        mine = db.session.query(db.func.coalesce(db.func.sum(AiUsageLog.total_tokens), 0)) \
            .filter(AiUsageLog.timestamp >= since, AiUsageLog.username == username).scalar() or 0
        remaining = max(0, limit - int(used))
        remaining_pct = round(100.0 * remaining / limit, 1) if limit else 100.0
        return {"used": int(used), "my_used": int(mine), "limit": int(limit), "remaining": remaining,
                "remaining_pct": remaining_pct, "used_pct": round(100.0 - remaining_pct, 1)}

    hourly = window(3600, limits['hourly'])
    weekly = window(7 * 24 * 3600, limits['weekly'])
    low = [name for name, w in (('hourly', hourly), ('weekly', weekly)) if w['remaining_pct'] <= USAGE_ALERT_REMAINING_PCT]
    message = ''
    if low:
        parts = [f"{name} limit {('hourly' == name and hourly or weekly)['remaining_pct']}% remaining" for name in low]
        message = "AI usage nearly exhausted: " + "; ".join(parts) + "."
    return jsonify({
        "status": "success",
        "provider_name": provider.name if provider else None,
        "provider_type": provider.provider_type if provider else None,
        "limit_source": source,
        "alert_threshold_pct": USAGE_ALERT_REMAINING_PCT,
        "hourly": hourly,
        "weekly": weekly,
        "alert": bool(low),
        "alert_windows": low,
        "alert_message": message
    })

@app.route('/api/usage/reset_meter', methods=['POST'])
def reset_usage_meter():
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    if not has_feature_access('AI Usage & Meter', require_write=True):
        return jsonify({"error": "Forbidden: Read-only access to AI Usage & Meter"}), 403
    user = User.query.filter_by(username=session['username']).first()
    if not user:
        return jsonify({"error": "User not found"}), 404
    
    user.meter_reset_at = datetime.utcnow()
    db.session.commit()
    
    log_audit(user.username, "Reset Meter", f"Reset active token and cost meter as of {user.meter_reset_at.strftime('%Y-%m-%d %H:%M:%S')} UTC")
    
    return jsonify({
        "status": "success",
        "meter_reset_at": user.meter_reset_at.strftime('%Y-%m-%d %H:%M:%S'),
        "message": "Meter successfully reset as of today/now. Historical transaction records remain safely preserved in the database."
    })

@app.route('/api/usage/currency', methods=['POST'])
def set_preferred_currency():
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    user = User.query.filter_by(username=session['username']).first()
    if not user:
        return jsonify({"error": "User not found"}), 404
        
    data = request.json or {}
    currency = data.get('currency', 'USD').upper().strip()
    if currency not in CURRENCY_RATES:
        return jsonify({"error": f"Invalid currency: {currency}"}), 400
        
    user.preferred_currency = currency
    db.session.commit()
    log_audit(user.username, "Change Preferred Currency", f"Preferred currency changed to {currency}")
    
    return jsonify({
        "status": "success",
        "currency": currency,
        "symbol": CURRENCY_RATES[currency]["symbol"]
    })

@app.route('/api/usage/meter_settings', methods=['POST'])
def set_meter_settings():
    if 'username' not in session:
        return jsonify({"error": "Unauthorized"}), 401
    if not has_feature_access('AI Usage & Meter', require_write=True):
        return jsonify({"error": "Forbidden: Read-only access to AI Usage & Meter"}), 403
    user = User.query.filter_by(username=session['username']).first()
    if not user:
        return jsonify({"error": "User not found"}), 404

    data = request.json or {}
    if 'show_dashboard_token_meter' in data:
        user.show_dashboard_token_meter = bool(data['show_dashboard_token_meter'])
    if 'show_studio_token_meter' in data:
        user.show_studio_token_meter = bool(data['show_studio_token_meter'])
    db.session.commit()
    log_audit(
        user.username,
        "Update Token Meter Settings",
        f"Dashboard: {user.show_dashboard_token_meter}, Nexus Studio: {user.show_studio_token_meter}"
    )
    return jsonify({
        "status": "success",
        "show_dashboard_token_meter": bool(user.show_dashboard_token_meter),
        "show_studio_token_meter": bool(user.show_studio_token_meter)
    })



@app.route('/api/analyze_instructions', methods=['POST'])
def analyze_instructions():
    _, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    data = request.json or {}
    messages = data.get('messages', [])
    if not messages:
        return jsonify({"instructions": []})
        
    chat_text = ""
    for msg in messages:
        role = msg.get('role', 'user').upper()
        content = msg.get('content', '')
        chat_text += f"{role}: {content}\n"
        
    prompt = f"""
    Analyze the following conversation between a User and an AI Assistant.
    Identify any instructions the user gave to refine code/documents, and detect if any instructions were subsequently corrected, cancelled, or overridden in the discussion.
    Produce a consolidated, sequential list of ONLY the final, effective instructions that should be executed to achieve the user's ultimate goal. Do not include instructions that were cancelled or reverted. If a correction was discussed, merge it into the final instruction.
    
    Conversation:
    {chat_text}
    
    Output Format:
    Return ONLY a JSON array of strings containing the final, effective instructions. Do not include markdown code block formatting (e.g. no ```json).
    Example: ["add logging", "rename user parameter to userId"]
    """
    
    try:
        active_provider = AiProvider.query.filter_by(is_active=True).first()
        if not active_provider:
            return jsonify({"instructions": [msg.get('content', '') for msg in messages if msg.get('role') == 'user']})
            
        model_choice = DEFAULT_AI_MODEL
        api_key = (active_provider.api_key if active_provider and active_provider.api_key else "").strip() or GEMINI_API_KEY
        base_url = active_provider.base_url
        provider_type = active_provider.provider_type
        
        first_model = ModelConfig.query.filter_by(provider_id=active_provider.id).first()
        if first_model:
            model_choice = first_model.name
            
        import urllib.request
        import json
        
        output = ""
        if provider_type == 'gemini':
            url = base_url or "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent?key={}".format(model_choice, api_key)
            headers = {"Content-Type": "application/json"}
            payload_data = {
                "contents": [{"parts": [{"text": prompt}]}]
            }
            req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as response:
                result = json.loads(response.read().decode('utf-8'))
                output = result['candidates'][0]['content']['parts'][0]['text']
        elif provider_type in ('chatgpt', 'vllm'):
            url = _normalize_local_provider_url('vllm', base_url) if provider_type == 'vllm' else (base_url or "https://api.openai.com/v1/chat/completions")
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            payload_data = {
                "model": model_choice,
                "messages": [{"role": "user", "content": prompt}]
            }
            req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as response:
                result = json.loads(response.read().decode('utf-8'))
                output = result['choices'][0]['message']['content']
        elif provider_type == 'ollama':
            url = _normalize_local_provider_url('ollama', base_url)
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            if url.endswith('/v1/chat/completions'):
                payload_data = {"model": model_choice, "messages": [{"role": "user", "content": prompt}]}
                req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
                with urllib.request.urlopen(req) as response:
                    result = json.loads(response.read().decode('utf-8'))
                    output = result['choices'][0]['message']['content']
            else:
                payload_data = {"model": model_choice, "messages": [{"role": "user", "content": prompt}], "stream": False}
                req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
                with urllib.request.urlopen(req) as response:
                    result = json.loads(response.read().decode('utf-8'))
                    output = (result.get('message') or {}).get('content', '')
        elif provider_type == 'claude':
            url = base_url or "https://api.anthropic.com/v1/messages"
            headers = {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01"
            }
            payload_data = {
                "model": model_choice,
                "max_tokens": 4096,
                "messages": [{"role": "user", "content": prompt}]
            }
            req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as response:
                result = json.loads(response.read().decode('utf-8'))
                output = result['content'][0]['text']
        elif provider_type == 'bedrock':
            output, _, _, _, _ = invoke_aws_bedrock_converse(
                model_id=model_choice,
                prompt=prompt,
                api_key=(active_provider.api_key or "").strip(),
                org_id=(active_provider.org_id or "").strip(),
                base_url=(active_provider.base_url or "").strip()
            )
        else:
            output = ""
            
        output = output.strip()
        if output.startswith("```"):
            lines = output.split('\n')
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines[-1].strip() == "```":
                lines = lines[:-1]
            output = '\n'.join(lines).strip()
            
        instructions = json.loads(output)
        if not isinstance(instructions, list):
            instructions = []
        return jsonify({"instructions": instructions})
    except Exception as e:
        print("Error in analyze_instructions:", e)
        return jsonify({"instructions": [msg.get('content', '') for msg in messages if msg.get('role') == 'user']})

@app.route('/api/saved_chats', methods=['GET', 'POST', 'PATCH', 'DELETE'])
def manage_saved_chats():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    username = auth_user_obj.username
    if not username:
        return jsonify({"error": "Unauthorized"}), 401
    
    if request.method == 'GET':
        module = request.args.get('module')
        q = (request.args.get('q') or '').strip().lower()
        query = SavedChat.query.filter_by(username=username)
        if module:
            query = query.filter_by(module=module)
        chats = query.order_by(SavedChat.is_pinned.desc(), SavedChat.updated_at.desc(), SavedChat.created_at.desc()).all()
        result = []
        for c in chats:
            try:
                msgs = json.loads(c.messages)
            except Exception:
                msgs = []
            if q:
                haystack = (c.description or '').lower() + ' ' + ' '.join(
                    str(m.get('content', '') or '') for m in msgs if isinstance(m, dict)
                ).lower()
                if q not in haystack:
                    continue
            result.append({
                "id": c.chat_id,
                "description": c.description,
                "module": c.module,
                "messages": msgs,
                "username": c.username,
                "is_pinned": bool(c.is_pinned),
                "tag_icon": c.tag_icon or 'forum',
                "tag_color": c.tag_color or '#006494',
                "created_at": c.created_at.isoformat() if c.created_at else None,
                "updated_at": c.updated_at.isoformat() if c.updated_at else (c.created_at.isoformat() if c.created_at else None)
            })
        return jsonify(result)
        
    elif request.method in ('POST', 'PATCH'):
        data = request.json or {}
        chat_id = data.get('id')
        
        chat = None
        if chat_id:
            existing_any = SavedChat.query.filter_by(chat_id=chat_id).first()
            if existing_any and existing_any.username and existing_any.username != username:
                return jsonify({"error": "Access denied: Cannot modify another user's saved chat"}), 403
            chat = existing_any

        if chat:
            if 'description' in data and (data.get('description') or '').strip():
                chat.description = data['description'].strip()[:255]
            if 'messages' in data:
                chat.messages = json.dumps(data.get('messages') or [])
            if 'is_pinned' in data:
                chat.is_pinned = bool(data.get('is_pinned'))
            if 'tag_icon' in data and data.get('tag_icon'):
                chat.tag_icon = str(data.get('tag_icon'))[:50]
            if 'tag_color' in data and data.get('tag_color'):
                chat.tag_color = str(data.get('tag_color'))[:30]
            chat.username = username
            chat.updated_at = datetime.utcnow()
        else:
            description = (data.get('description') or '').strip()
            module = (data.get('module') or '').strip()
            messages = data.get('messages', [])
            if not description or not module:
                return jsonify({"error": "Description and module are required"}), 400
            if not chat_id:
                import time, random
                chat_id = f"chat_{int(time.time())}_{random.randint(1000, 9999)}"
            chat = SavedChat(
                chat_id=chat_id,
                description=description[:255],
                module=module,
                messages=json.dumps(messages),
                username=username,
                is_pinned=bool(data.get('is_pinned', False)),
                tag_icon=str(data.get('tag_icon') or 'forum')[:50],
                tag_color=str(data.get('tag_color') or '#006494')[:30],
                updated_at=datetime.utcnow()
            )
            db.session.add(chat)
            
        db.session.commit()
        try:
            saved_msgs = json.loads(chat.messages)
        except Exception:
            saved_msgs = []
        return jsonify({
            "id": chat.chat_id,
            "description": chat.description,
            "module": chat.module,
            "messages": saved_msgs,
            "username": chat.username,
            "is_pinned": bool(chat.is_pinned),
            "tag_icon": chat.tag_icon or 'forum',
            "tag_color": chat.tag_color or '#006494',
            "created_at": chat.created_at.isoformat() if chat.created_at else None,
            "updated_at": chat.updated_at.isoformat() if chat.updated_at else None
        })
        
    elif request.method == 'DELETE':
        chat_id = request.args.get('id')
        module = request.args.get('module')
        
        if chat_id:
            chat = SavedChat.query.filter_by(chat_id=chat_id, username=username).first()
            if not chat:
                return jsonify({"error": "Chat not found"}), 404
            db.session.delete(chat)
            db.session.commit()
            return jsonify({"success": True})
        elif module:
            SavedChat.query.filter_by(module=module, username=username).delete()
            db.session.commit()
            return jsonify({"success": True})
        else:
            SavedChat.query.filter_by(username=username).delete()
            db.session.commit()
            return jsonify({"success": True})


def _search_web_duckduckgo(query_text, max_results=5):
    """Perform a lightweight web search via DuckDuckGo HTML endpoint."""
    import requests
    from bs4 import BeautifulSoup
    from urllib.parse import urlparse, parse_qs, unquote

    results = []
    q = (query_text or "").strip()
    if not q:
        return results
    try:
        resp = requests.post(
            "https://html.duckduckgo.com/html/",
            data={"q": q},
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; OpusNexusAI/1.0)"
            },
            timeout=6
        )
        if resp.status_code != 200:
            return results
        soup = BeautifulSoup(resp.text, "html.parser")
        for item in soup.select(".result"):
            title_el = item.select_one(".result__a")
            snippet_el = item.select_one(".result__snippet")
            if not title_el:
                continue
            raw_href = title_el.get("href", "")
            url = raw_href
            if "uddg=" in raw_href:
                try:
                    parsed = urlparse(raw_href)
                    uddg = parse_qs(parsed.query).get("uddg", [])
                    if uddg:
                        url = unquote(uddg[0])
                except Exception:
                    pass
            results.append({
                "title": title_el.get_text(" ", strip=True),
                "url": url,
                "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else ""
            })
            if len(results) >= max_results:
                break
    except Exception:
        pass
    return results


def _invoke_chat_ai(active_provider, model_choice, prompt, extracted_images=None, thinking_level='Medium'):
    """Invoke the active AI provider for dashboard RAG chat (supports multimodal images)."""
    extracted_images = extracted_images or []
    provider_type = active_provider.provider_type if active_provider else 'gemini'
    raw_api_key = (active_provider.api_key if active_provider and active_provider.api_key else "").strip()
    api_key = raw_api_key if provider_type in ('ollama', 'vllm', 'bedrock') else (raw_api_key or GEMINI_API_KEY)
    org_id = active_provider.org_id if active_provider else ""
    base_url = active_provider.base_url if active_provider else ""

    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    output = ""

    if provider_type in ('chatgpt', 'vllm'):
        import urllib.request
        url = _normalize_local_provider_url('vllm', base_url) if provider_type == 'vllm' else (base_url or "https://api.openai.com/v1/chat/completions")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if org_id:
            headers["OpenAI-Organization"] = org_id
        if extracted_images:
            user_content = [{"type": "text", "text": prompt}]
            for img in extracted_images[:10]:
                user_content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{img['mime_type']};base64,{img['data_b64']}"}
                })
            msg_list = [{"role": "user", "content": user_content}]
        else:
            msg_list = [{"role": "user", "content": prompt}]
        data = {"model": model_choice, "messages": msg_list}
        if provider_type == 'vllm':
            req = urllib.request.Request(url, data=json.dumps(data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as resp:
                result = json.loads(resp.read().decode('utf-8'))
        else:
            data_thinking = dict(data, reasoning_effort=thinking_level.lower())
            result, _ = post_json_with_thinking_fallback(url, headers, data_thinking, data)
        output = result['choices'][0]['message']['content']
        usage = result.get('usage', {})
        input_tokens = usage.get('prompt_tokens', 0)
        output_tokens = usage.get('completion_tokens', 0)
        total_tokens = usage.get('total_tokens', input_tokens + output_tokens)
    elif provider_type == 'ollama':
        import urllib.request
        url = _normalize_local_provider_url('ollama', base_url)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if url.endswith('/v1/chat/completions'):
            if extracted_images:
                user_content = [{"type": "text", "text": prompt}]
                for img in extracted_images[:10]:
                    user_content.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{img['mime_type']};base64,{img['data_b64']}"}
                    })
                msg_list = [{"role": "user", "content": user_content}]
            else:
                msg_list = [{"role": "user", "content": prompt}]
            payload_data = {"model": model_choice, "messages": msg_list}
            req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as resp:
                result = json.loads(resp.read().decode('utf-8'))
            output = result['choices'][0]['message']['content']
            usage = result.get('usage', {})
            input_tokens = usage.get('prompt_tokens', 0)
            output_tokens = usage.get('completion_tokens', 0)
            total_tokens = usage.get('total_tokens', input_tokens + output_tokens)
        else:
            msg = {"role": "user", "content": prompt}
            if extracted_images:
                msg["images"] = [img['data_b64'] for img in extracted_images[:10]]
            payload_data = {"model": model_choice, "messages": [msg], "stream": False}
            req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as resp:
                result = json.loads(resp.read().decode('utf-8'))
            output = (result.get('message') or {}).get('content', '')
            input_tokens = int(result.get('prompt_eval_count') or 0)
            output_tokens = int(result.get('eval_count') or 0)
            total_tokens = input_tokens + output_tokens
    elif provider_type == 'claude':
        import urllib.request
        url = base_url or "https://api.anthropic.com/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01"
        }
        if extracted_images:
            user_content = [{"type": "text", "text": prompt}]
            for img in extracted_images[:10]:
                if img['mime_type'] in ['image/png', 'image/jpeg', 'image/gif', 'image/webp']:
                    user_content.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": img['mime_type'],
                            "data": img['data_b64']
                        }
                    })
            msg_list = [{"role": "user", "content": user_content}]
        else:
            msg_list = [{"role": "user", "content": prompt}]
        data = {"model": model_choice, "max_tokens": 8192, "messages": msg_list}
        budget = CLAUDE_THINKING_BUDGET.get(thinking_level, 4096)
        data_thinking = dict(data, max_tokens=budget + 8192,
                             thinking={"type": "enabled", "budget_tokens": budget})
        result, _ = post_json_with_thinking_fallback(url, headers, data_thinking, data)
        output = "".join(b.get('text', '') for b in result.get('content', []) if b.get('type') == 'text')
        usage = result.get('usage', {})
        input_tokens = usage.get('input_tokens', 0)
        output_tokens = usage.get('output_tokens', 0)
        total_tokens = input_tokens + output_tokens
    elif provider_type == 'bedrock':
        output, input_tokens, output_tokens, total_tokens, _ = invoke_aws_bedrock_converse(
            model_id=model_choice,
            prompt=prompt,
            extracted_images=extracted_images,
            thinking_level=thinking_level,
            api_key=api_key,
            org_id=org_id,
            base_url=base_url
        )
    else:
        if api_key:
            import urllib.request
            url = base_url or f"https://generativelanguage.googleapis.com/v1beta/models/{model_choice}:generateContent?key={api_key}"
            headers = {"Content-Type": "application/json"}
            parts_list = [{"text": prompt}]
            for img in extracted_images[:10]:
                if img['mime_type'] in ['image/png', 'image/jpeg', 'image/webp', 'image/gif']:
                    parts_list.append({
                        "inline_data": {
                            "mime_type": img['mime_type'],
                            "data": img['data_b64']
                        }
                    })
            payload_data = {"contents": [{"parts": parts_list}]}
            if 'gemini-2.5' in model_choice.lower():
                thinking_cfg = {"thinkingBudget": GEMINI_25_THINKING_BUDGET.get(thinking_level, 4096)}
            else:
                thinking_cfg = {"thinkingLevel": thinking_level.lower()}
            payload_thinking = dict(payload_data, generationConfig={"thinkingConfig": thinking_cfg})
            result, _ = post_json_with_thinking_fallback(url, headers, payload_thinking, payload_data)
            if 'candidates' in result and result['candidates']:
                parts = result['candidates'][0].get('content', {}).get('parts', [])
                output = "".join(p.get('text', '') for p in parts if not p.get('thought'))
                usage_meta = result.get('usageMetadata', {})
                input_tokens = usage_meta.get('promptTokenCount', 0)
                output_tokens = usage_meta.get('candidatesTokenCount', 0) + usage_meta.get('thoughtsTokenCount', 0)
                total_tokens = usage_meta.get('totalTokenCount', input_tokens + output_tokens)
            else:
                raise RuntimeError(f"Gemini API response contained no candidates: {result}")
        else:
            model = GenerativeModel(model_choice)
            response = model.generate_content(prompt)
            try:
                output = response.text
            except ValueError:
                output = "".join([part.text for part in response.candidates[0].content.parts])
            usage_meta = getattr(response, 'usage_metadata', None)
            if usage_meta:
                input_tokens = getattr(usage_meta, 'prompt_token_count', 0)
                output_tokens = getattr(usage_meta, 'candidates_token_count', 0)
                total_tokens = getattr(usage_meta, 'total_token_count', input_tokens + output_tokens)

    return output, input_tokens, output_tokens, total_tokens, provider_type


@app.route('/api/chat', methods=['POST'])
def api_rag_chat():
    auth_user_obj, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    if not has_feature_access('AI Chat', require_write=False):
        return jsonify({"error": "Forbidden: Insufficient permissions for AI Chat"}), 403

    data = request.json or {}
    message = (data.get('message') or '').strip()
    raw_images = data.get('images') or []
    history = data.get('history') or []
    include_web = bool(data.get('include_web', False))
    requested_collections = data.get('collections') or []
    requested_model = (data.get('model') or '').strip()
    thinking_level = (data.get('thinking_level') or 'Medium').strip()
    if thinking_level not in ('Low', 'Medium', 'High'):
        thinking_level = 'Medium'

    if not message and not raw_images:
        return jsonify({"error": "Please enter a question or paste an image."}), 400

    extracted_images = []
    for img in raw_images[:10]:
        if isinstance(img, dict) and img.get('data_b64'):
            extracted_images.append({
                "mime_type": img.get('mime_type') or 'image/png',
                "data_b64": img['data_b64']
            })

    settings = GlobalSettings.query.first()
    allow_web = True if (not settings or settings.chat_allow_web_search is None) else bool(settings.chat_allow_web_search)
    if not allow_web:
        include_web = False
    rag_top_k = int(settings.chat_rag_top_k or 8) if settings else 8
    chat_guardrails = (settings.chat_guardrails or '').strip() if settings else ''
    chat_system_prompt = (settings.chat_system_prompt or '').strip() if settings else ''
    system_guardrail = load_system_guardrail()

    # Resolve accessible RAG collections and search
    import rag_engine
    username = auth_user_obj.username
    is_admin = any(r.name == 'Admin' for r in (auth_user_obj.roles or []))
    available_cols = rag_engine.list_collections(username=username, include_global=True)
    if requested_collections:
        col_slugs = [s for s in requested_collections if any(c['slug'] == s for c in available_cols)]
    else:
        col_slugs = [c['slug'] for c in available_cols]

    rag_hits = []
    if col_slugs and message:
        rag_hits = rag_engine.search_collections(
            col_slugs,
            message,
            top_k=rag_top_k,
            max_chars=18000,
            username=username,
            is_admin=is_admin
        )

    rag_sources = [
        {
            "filename": h.get("filename"),
            "collection_name": h.get("collection_name"),
            "collection_slug": h.get("collection_slug"),
            "section_title": h.get("section_title"),
            "rel_path": h.get("rel_path"),
            "score": h.get("score")
        }
        for h in rag_hits
    ]

    web_sources = []
    if include_web and message:
        web_sources = _search_web_duckduckgo(message, max_results=5)

    # Resolve model
    model_choice = requested_model
    if not model_choice:
        if auth_user_obj.default_model:
            model_choice = auth_user_obj.default_model
        else:
            default_mc = ModelConfig.query.filter_by(enabled=True, is_default=True).first() or ModelConfig.query.filter_by(enabled=True).first()
            model_choice = default_mc.name if default_mc else 'gemini-2.5-flash'

    mc_rec = ModelConfig.query.filter_by(name=model_choice).first()
    active_provider = None
    if mc_rec and mc_rec.provider_id:
        active_provider = AiProvider.query.get(mc_rec.provider_id)
    if not active_provider:
        active_provider = AiProvider.query.filter_by(is_active=True).first()
    if not active_provider:
        return jsonify({"error": "No AI provider is currently enabled."}), 400

    # Build prompt
    prompt_parts = []
    if system_guardrail:
        prompt_parts.append(f"SYSTEM GUARDRAILS:\n{system_guardrail}")
    if chat_guardrails:
        prompt_parts.append(f"CHAT GUARDRAILS (MANDATORY):\n{chat_guardrails}")
    if chat_system_prompt:
        prompt_parts.append(f"CHAT INSTRUCTIONS:\n{chat_system_prompt}")

    if include_web:
        prompt_parts.append(
            "SOURCE POLICY: Answer the user's question using the RAG Knowledge Base context AND the Web Search results provided below (plus any attached images). "
            "Cite internal RAG sources by filename/section and external web sources by title/URL where relevant."
        )
    else:
        prompt_parts.append(
            "SOURCE POLICY: Answer the user's question using ONLY the RAG Knowledge Base context provided below (and any attached images or conversation history). "
            "Do NOT invent facts from outside the RAG index. If the RAG index does not contain enough information to answer, clearly state that the information was not found in the RAG index."
        )

    if rag_hits:
        rag_block = ["RAG KNOWLEDGE BASE CONTEXT:"]
        for idx, hit in enumerate(rag_hits, 1):
            sec = f" | Section: {hit['section_title']}" if hit.get('section_title') else ""
            rag_block.append(f"[RAG {idx}] {hit['filename']} ({hit['collection_name']}{sec})\n{hit['content']}")
        prompt_parts.append("\n\n".join(rag_block))
    else:
        prompt_parts.append("RAG KNOWLEDGE BASE CONTEXT:\n(No matching excerpts found in the indexed RAG collections.)")

    if include_web:
        if web_sources:
            web_block = ["WEB SEARCH RESULTS:"]
            for idx, ws in enumerate(web_sources, 1):
                web_block.append(f"[Web {idx}] {ws['title']} ({ws['url']})\n{ws['snippet']}")
            prompt_parts.append("\n\n".join(web_block))
        else:
            prompt_parts.append("WEB SEARCH RESULTS:\n(No live web results returned.)")

    if history:
        hist_lines = ["CONVERSATION HISTORY:"]
        for turn in history[-10:]:
            if isinstance(turn, dict):
                role_lbl = "User" if turn.get('role') == 'user' else "Assistant"
                txt = str(turn.get('content') or '').strip()
                if txt:
                    liked_tag = " [LIKED BY USER]" if (turn.get('role') == 'assistant' and turn.get('liked')) else ""
                    hist_lines.append(f"{role_lbl}{liked_tag}: {txt[:2000]}")
        if len(hist_lines) > 1:
            prompt_parts.append("\n".join(hist_lines))

    # Include recent liked Q&A pairs from this user's saved RAG chat history
    liked_refs = []
    try:
        user_chats = SavedChat.query.filter_by(username=username, module='rag_chat').order_by(
            SavedChat.updated_at.desc(), SavedChat.created_at.desc()
        ).limit(15).all()
        for sc in user_chats:
            try:
                msgs = json.loads(sc.messages or '[]')
            except Exception:
                msgs = []
            for i, m in enumerate(msgs):
                if isinstance(m, dict) and m.get('role') == 'assistant' and m.get('liked'):
                    q_txt = ""
                    if i > 0 and isinstance(msgs[i - 1], dict) and msgs[i - 1].get('role') == 'user':
                        q_txt = str(msgs[i - 1].get('content') or '').strip()[:300]
                    a_txt = str(m.get('content') or '').strip()[:800]
                    if a_txt:
                        liked_refs.append(f"- Q: {q_txt}\n  Liked A: {a_txt}" if q_txt else f"- Liked A: {a_txt}")
                        if len(liked_refs) >= 5:
                            break
            if len(liked_refs) >= 5:
                break
    except Exception:
        liked_refs = []
    if liked_refs:
        prompt_parts.append(
            "USER-LIKED REFERENCE ANSWERS FROM PAST CHATS (the user previously liked these responses; align style and refer to them if relevant):\n"
            + "\n".join(liked_refs)
        )

    user_q = message or "(User attached an image for analysis.)"
    prompt_parts.append(f"USER QUESTION:\n{user_q}")
    full_prompt = "\n\n---\n\n".join(prompt_parts)

    try:
        output, input_tokens, output_tokens, total_tokens, provider_type = _invoke_chat_ai(
            active_provider, model_choice, full_prompt, extracted_images=extracted_images, thinking_level=thinking_level
        )
    except Exception as e:
        return jsonify({"error": f"AI provider error: {str(e)}"}), 500

    if input_tokens == 0:
        input_tokens = max(10, len(full_prompt) // 4)
    if output_tokens == 0:
        output_tokens = max(10, len(output) // 4)
    if total_tokens == 0:
        total_tokens = input_tokens + output_tokens
    cost_usd = calc_cost_usd(model_choice, input_tokens, output_tokens, provider_type=provider_type)

    try:
        db.session.add(AiUsageLog(
            user_id=auth_user_obj.id,
            username=username,
            timestamp=datetime.utcnow(),
            module='AI Chat',
            conversion_type='chat',
            target_format='RAG+Web' if include_web else 'RAG',
            model_name=model_choice,
            thinking_level=thinking_level,
            provider_type=provider_type,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cost_usd=cost_usd
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()

    return jsonify({
        "reply": output,
        "rag_sources": rag_sources,
        "web_sources": web_sources,
        "include_web": include_web,
        "model": model_choice,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "cost_usd": cost_usd
        }
    })


# --- BULK PROCESSOR BACKGROUND QUEUE & WORKER (DB-Backed across Workers & Refreshes) ---
BULK_LOCK = threading.Lock()
BULK_LOCAL_THREADS = {}
BULK_HEARTBEAT_TIMEOUT_SEC = 600  # Recover orphaned running state after 10 min without heartbeat


def _load_bulk_item_dict(row):
    try:
        d = json.loads(row.task_json or '{}')
    except Exception:
        d = {}
    d['id'] = str(row.task_id)
    d['status'] = row.status or d.get('status') or 'Ready'
    return d


def _save_bulk_item_dict(row, d):
    clean = {k: v for k, v in d.items() if k not in ('codeContent', 'outputText')}
    clean['id'] = str(row.task_id)
    clean['status'] = row.status or clean.get('status') or 'Ready'
    row.status = clean['status']
    row.task_json = json.dumps(clean)
    row.updated_at = datetime.utcnow()


def _serialize_bulk_row(row):
    out = _load_bulk_item_dict(row)
    if out.get('pendingDownload') and row.output_text:
        out['outputText'] = row.output_text
    else:
        out.pop('outputText', None)
    return out


def _get_or_create_bulk_runner(username):
    import time
    uname = username or 'default_user'
    runner = db.session.get(BulkRunnerState, uname)
    if not runner:
        runner = BulkRunnerState(
            username=uname,
            is_running=False,
            is_paused=False,
            stop_requested=False,
            worker_heartbeat=0.0,
            settings_json='{}',
            session_json='{}'
        )
        db.session.add(runner)
        db.session.commit()
    elif runner.is_running:
        hb = float(runner.worker_heartbeat or 0.0)
        local_t = BULK_LOCAL_THREADS.get(uname)
        local_alive = bool(local_t and local_t.is_alive())
        if not local_alive and hb > 0 and (time.time() - hb) > BULK_HEARTBEAT_TIMEOUT_SEC:
            runner.is_running = False
            runner.is_paused = False
            runner.stop_requested = False
            stuck_rows = BulkQueueItem.query.filter_by(username=uname, status='Processing').all()
            for r in stuck_rows:
                d = _load_bulk_item_dict(r)
                r.status = 'Ready'
                _save_bulk_item_dict(r, d)
            db.session.commit()
    return runner


def _build_bulk_state_payload(username):
    uname = username or 'default_user'
    db.session.expire_all()
    runner = _get_or_create_bulk_runner(uname)
    rows = (
        BulkQueueItem.query
        .filter_by(username=uname)
        .order_by(BulkQueueItem.sort_order.asc(), BulkQueueItem.id.asc())
        .all()
    )
    run_uids = []
    for r in rows:
        d = _load_bulk_item_dict(r)
        if d.get('workflowRunUid') and d.get('workflowStatus') not in ('Completed', 'Failed', 'Rejected'):
            run_uids.append(d['workflowRunUid'])

    if run_uids:
        wf_runs = WorkflowRun.query.filter(WorkflowRun.run_uid.in_(run_uids)).all()
        wf_map = {wr.run_uid: wr for wr in wf_runs}
        dirty = False
        for r in rows:
            d = _load_bulk_item_dict(r)
            uid = d.get('workflowRunUid')
            if uid and uid in wf_map:
                new_st = wf_map[uid].status
                new_tok = wf_map[uid].review_token
                if d.get('workflowStatus') != new_st or (new_tok and d.get('workflowReviewToken') != new_tok):
                    d['workflowStatus'] = new_st
                    if new_tok:
                        d['workflowReviewToken'] = new_tok
                    _save_bulk_item_dict(r, d)
                    dirty = True
        if dirty:
            db.session.commit()

    return {
        "queue": [_serialize_bulk_row(r) for r in rows],
        "is_running": bool(runner.is_running),
        "is_paused": bool(runner.is_paused)
    }


def _sync_bulk_queue_db(username, incoming_queue, replace_all=False):
    """Merge client queue edits into DB without ever reverting completed/active statuses back to Ready."""
    uname = username or 'default_user'
    runner = _get_or_create_bulk_runner(uname)
    existing_rows = (
        BulkQueueItem.query
        .filter_by(username=uname)
        .order_by(BulkQueueItem.sort_order.asc(), BulkQueueItem.id.asc())
        .all()
    )
    existing_map = {str(r.task_id): r for r in existing_rows}
    incoming_ids = {str(item.get('id')) for item in incoming_queue if item.get('id') is not None}

    if replace_all and not runner.is_running:
        for tid, r in list(existing_map.items()):
            if tid not in incoming_ids and r.status != 'Processing':
                db.session.delete(r)
                existing_map.pop(tid, None)

    editable_fields = [
        'name', 'type', 'aiModel', 'targetFormat', 'outputType',
        'delivery', 'serverFolder', 'chatHistory', 'workflowId', 'workflowName', 'remarks',
        'projTokens', 'projCost', 'projCurrency', 'projSymbol',
        'uploadTime', 'uploadTimeISO', 'submittedBy'
    ]
    protected_statuses = ('Done', 'Processing', 'Error', 'Issues')

    for idx, item in enumerate(incoming_queue):
        tid = str(item.get('id'))
        row = existing_map.get(tid)
        if not row:
            init_status = item.get('status') or 'Ready'
            row = BulkQueueItem(
                username=uname,
                task_id=tid,
                sort_order=idx,
                status=init_status,
                code_content=item.get('codeContent') or None
            )
            _save_bulk_item_dict(row, item)
            db.session.add(row)
            existing_map[tid] = row
        else:
            cur_dict = _load_bulk_item_dict(row)
            for f in editable_fields:
                if f in item and item[f] is not None:
                    cur_dict[f] = item[f]
            row.sort_order = idx
            if item.get('codeContent'):
                row.code_content = item['codeContent']
            # Never downgrade Done / Processing / Error / Issues back to Ready via client sync
            if row.status not in protected_statuses and not runner.is_running:
                req_st = item.get('status')
                if req_st in ('Ready', 'Queued', 'Paused'):
                    row.status = req_st
                    cur_dict['status'] = req_st
            _save_bulk_item_dict(row, cur_dict)

    db.session.commit()


def _compute_bulk_output_name(task_name, target_fmt_name, fmt_default_filename):
    import re
    from datetime import datetime
    src_base = (task_name or '').split('/')[-1]
    src_base = re.sub(r'\.[^/.]+$', '', src_base)
    descriptive_base = f"{target_fmt_name} - {src_base}"
    descriptive_fixed_ext = ''
    if fmt_default_filename and fmt_default_filename.strip():
        pattern = fmt_default_filename.strip()
        if re.search(r'\{ext\}', pattern, re.IGNORECASE):
            pattern = re.sub(r'\.?\{ext\}', '', pattern, flags=re.IGNORECASE)
        else:
            m = re.search(r'\.([A-Za-z0-9]{1,10})$', pattern)
            if m:
                descriptive_fixed_ext = m.group(1)
                pattern = pattern[:-len(m.group(0))]
        now = datetime.now()
        d_date = now.strftime('%Y-%m-%d')
        d_time = now.strftime('%Y%m%d_%H%M%S')
        pattern = re.sub(r'\{TargetOutputFormat\}', target_fmt_name or '', pattern, flags=re.IGNORECASE)
        pattern = re.sub(r'\{SourceFileName\}', src_base, pattern, flags=re.IGNORECASE)
        pattern = re.sub(r'\{DateTime\}', d_time, pattern, flags=re.IGNORECASE)
        pattern = re.sub(r'\{Date\}', d_date, pattern, flags=re.IGNORECASE)
        pattern = re.sub(r'[\\/:*?"<>|\r\n\t]+', '_', pattern).strip(' ._')
        descriptive_base = pattern or target_fmt_name
    return descriptive_base, descriptive_fixed_ext


def _run_bulk_worker(username):
    import time
    uname = username or 'default_user'
    with app.app_context():
        try:
            while True:
                db.session.expire_all()
                runner = db.session.get(BulkRunnerState, uname)
                if not runner or not runner.is_running or runner.stop_requested:
                    break
                runner.worker_heartbeat = time.time()
                is_paused = bool(runner.is_paused)
                db.session.commit()

                if is_paused:
                    time.sleep(0.4)
                    continue

                # Pick pre-claimed Processing task first, or next Ready / Queued task
                db.session.expire_all()
                target_row = (
                    BulkQueueItem.query
                    .filter(BulkQueueItem.username == uname, BulkQueueItem.status == 'Processing')
                    .order_by(BulkQueueItem.sort_order.asc(), BulkQueueItem.id.asc())
                    .first()
                )
                if not target_row:
                    target_row = (
                        BulkQueueItem.query
                        .filter(BulkQueueItem.username == uname, BulkQueueItem.status.in_(('Ready', 'Queued')))
                        .order_by(BulkQueueItem.sort_order.asc(), BulkQueueItem.id.asc())
                        .first()
                    )

                runner = db.session.get(BulkRunnerState, uname)
                if not target_row:
                    if runner:
                        runner.is_running = False
                        runner.is_paused = False
                        runner.stop_requested = False
                        db.session.commit()
                    break

                target_task_id = str(target_row.task_id)
                target_task = _load_bulk_item_dict(target_row)
                if target_row.status != 'Processing' or not target_task.get('startTimeStr'):
                    target_task['startTimeStr'] = time.strftime('%I:%M:%S %p').lstrip('0') or time.strftime('%H:%M:%S')
                target_row.status = 'Processing'
                target_task['status'] = 'Processing'
                target_task['actualTokens'] = 0
                target_task['actualCost'] = 0
                target_task['actualCurrency'] = None
                target_task['actualSymbol'] = None
                target_task['errorMsg'] = ''
                _save_bulk_item_dict(target_row, target_task)
                if runner:
                    runner.worker_heartbeat = time.time()
                settings = json.loads((runner.settings_json if runner else '{}') or '{}')
                sess_data = json.loads((runner.session_json if runner else '{}') or '{}')
                code_content_val = target_row.code_content or ''
                db.session.commit()

                start_ts = time.time()
                try:
                    task_target_fmt = target_task.get('targetFormat') or ''
                    delivery_type = target_task.get('delivery') or 'local'
                    server_folder = target_task.get('serverFolder') or ''
                    output_type = target_task.get('outputType') or 'html'
                    ai_model_val = target_task.get('aiModel') or settings.get('globalModel') or 'Auto'
                    persona = settings.get('persona') or 'act as an expert software engineer'
                    enable_dlp = bool(settings.get('enableDlp', False))
                    preprocess_script = settings.get('preprocessScript') or ''
                    postprocess_script = settings.get('postprocessScript') or ''

                    model_name = ai_model_val
                    model_id = None
                    fmt_default_filename = ''
                    profile_chat_messages = []

                    m_cfg = None
                    if str(ai_model_val).isdigit():
                        m_cfg = db.session.get(ModelConfig, int(ai_model_val))
                    if not m_cfg and ai_model_val:
                        m_cfg = ModelConfig.query.filter_by(name=str(ai_model_val)).first()
                    if m_cfg:
                        model_name = m_cfg.name
                        model_id = m_cfg.id

                    fmt_cfg = FormatConfig.query.filter_by(name=task_target_fmt).first()
                    if fmt_cfg and fmt_cfg.default_output_filename:
                        fmt_default_filename = fmt_cfg.default_output_filename

                    chat_hist_id = target_task.get('chatHistory')
                    if chat_hist_id:
                        sc = SavedChat.query.filter_by(chat_id=str(chat_hist_id), username=uname).first()
                        if sc and sc.messages:
                            try:
                                profile_chat_messages = json.loads(sc.messages)
                            except Exception:
                                profile_chat_messages = []

                    if code_content_val:
                        code = code_content_val
                    elif target_task.get('type') == 'Server':
                        code = f"[SERVER_FILE:{target_task.get('name', '')}]"
                    else:
                        code = target_task.get('name', '')

                    descriptive_base, descriptive_fixed_ext = _compute_bulk_output_name(
                        target_task.get('name', 'output'),
                        task_target_fmt,
                        fmt_default_filename
                    )

                    output_path = ''
                    if delivery_type == 'server' and server_folder:
                        clean_folder = server_folder.rstrip('/')
                        target_ext = '.' + (descriptive_fixed_ext or output_type or 'txt')
                        output_path = (f"{clean_folder}/" if clean_folder else '') + descriptive_base + target_ext

                    instructions = (
                        f"You are acting as an expert analyst/developer. Generate or convert a complete {task_target_fmt} "
                        f"output from the provided source content. Format the output appropriately (as structured rich HTML "
                        f"for document targets, or clean code for code targets). Do NOT include any preamble, explanation, "
                        f"or markdown code fences — output the final result only."
                    )

                    actual_tokens = 0
                    actual_cost = 0.0
                    actual_currency = None
                    actual_symbol = None

                    def _accum_usage(r):
                        nonlocal actual_tokens, actual_cost, actual_currency, actual_symbol
                        u = (r or {}).get('usage')
                        if not u:
                            return
                        actual_tokens += int(u.get('total_tokens') or 0)
                        actual_cost += float(u.get('cost_preferred') or 0.0)
                        actual_currency = u.get('currency') or actual_currency
                        actual_symbol = u.get('currency_symbol') or actual_symbol

                    with app.test_client() as client:
                        with client.session_transaction() as sess:
                            for k, v in sess_data.items():
                                sess[k] = v
                            if 'username' not in sess:
                                sess['username'] = uname

                        instructions_list = []
                        if profile_chat_messages:
                            try:
                                an_res = client.post('/api/analyze_instructions', json={"messages": profile_chat_messages})
                                if an_res.status_code == 200:
                                    an_data = an_res.get_json() or {}
                                    instructions_list = an_data.get('instructions') or []
                                else:
                                    instructions_list = [m.get('content', '') for m in profile_chat_messages if m.get('role') == 'user']
                            except Exception:
                                instructions_list = [m.get('content', '') for m in profile_chat_messages if m.get('role') == 'user']

                        db.session.expire_all()
                        runner = db.session.get(BulkRunnerState, uname)
                        cur_row = BulkQueueItem.query.filter_by(username=uname, task_id=target_task_id).first()
                        if not runner or runner.stop_requested or not runner.is_running:
                            if cur_row and cur_row.status == 'Processing':
                                d = _load_bulk_item_dict(cur_row)
                                cur_row.status = 'Ready'
                                _save_bulk_item_dict(cur_row, d)
                                db.session.commit()
                            break
                        if not cur_row or cur_row.status == 'Paused':
                            continue
                        runner.worker_heartbeat = time.time()
                        db.session.commit()

                        payload = {
                            "username": uname,
                            "module": "Bulk Processor",
                            "remarks": target_task.get('remarks') or '',
                            "code": code,
                            "input_file_path": target_task.get('name', '') if target_task.get('type') == 'Server' else '',
                            "source_name": target_task.get('name', ''),
                            "action": task_target_fmt,
                            "instructions": instructions,
                            "chat_history": [],
                            "model": model_name,
                            "model_id": model_id,
                            "persona": persona,
                            "enableDlp": enable_dlp,
                            "output_file_path": output_path,
                            "template_content": "",
                            "source_references": [],
                            "preprocess_script": preprocess_script,
                            "postprocess_script": postprocess_script
                        }

                        res = client.post('/api/convert', json=payload)
                        result = res.get_json(silent=True) or {}
                        if res.status_code != 200 or result.get('error'):
                            raise RuntimeError(result.get('error') or f"API error on initial conversion (HTTP {res.status_code})")

                        _accum_usage(result)
                        if result.get('saved_file_path'):
                            output_path = result['saved_file_path']
                        current_output = result.get('output_text') or ''

                        temp_history = []
                        aborted_task = False
                        for user_msg in instructions_list:
                            db.session.expire_all()
                            runner = db.session.get(BulkRunnerState, uname)
                            cur_row = BulkQueueItem.query.filter_by(username=uname, task_id=target_task_id).first()
                            if not runner or runner.stop_requested or not runner.is_running:
                                if cur_row and cur_row.status == 'Processing':
                                    d = _load_bulk_item_dict(cur_row)
                                    cur_row.status = 'Ready'
                                    _save_bulk_item_dict(cur_row, d)
                                    db.session.commit()
                                aborted_task = True
                                break
                            if not cur_row or cur_row.status == 'Paused':
                                aborted_task = True
                                break

                            while True:
                                db.session.expire_all()
                                runner = db.session.get(BulkRunnerState, uname)
                                if not runner or not runner.is_paused or runner.stop_requested or not runner.is_running:
                                    break
                                runner.worker_heartbeat = time.time()
                                db.session.commit()
                                time.sleep(0.4)

                            temp_history.append({"role": "user", "content": user_msg})
                            refinement_payload = {
                                "username": uname,
                                "module": "Bulk Processor",
                                "remarks": target_task.get('remarks') or '',
                                "code": current_output,
                                "source_name": target_task.get('name', ''),
                                "action": task_target_fmt,
                                "instructions": f"The user previously generated output. Refine it based on this request: {user_msg}. Return the full updated output.",
                                "chat_history": list(temp_history),
                                "model": model_name,
                                "model_id": model_id,
                                "persona": persona,
                                "enableDlp": enable_dlp,
                                "output_file_path": output_path,
                                "template_content": "",
                                "source_references": []
                            }
                            res = client.post('/api/convert', json=refinement_payload)
                            result = res.get_json(silent=True) or {}
                            if res.status_code != 200 or result.get('error'):
                                raise RuntimeError(result.get('error') or f"API error during refinement step: \"{user_msg}\"")
                            _accum_usage(result)
                            current_output = result.get('output_text') or ''
                            temp_history.append({"role": "assistant", "content": "Output updated as requested."})

                        if aborted_task:
                            continue

                    db.session.expire_all()
                    runner = db.session.get(BulkRunnerState, uname)
                    cur_row = BulkQueueItem.query.filter_by(username=uname, task_id=target_task_id).first()
                    if not cur_row:
                        continue
                    if not runner or runner.stop_requested or not runner.is_running:
                        d = _load_bulk_item_dict(cur_row)
                        cur_row.status = 'Ready'
                        _save_bulk_item_dict(cur_row, d)
                        db.session.commit()
                        break
                    if cur_row.status == 'Paused':
                        continue

                    done_dict = _load_bulk_item_dict(cur_row)
                    done_dict['compTime'] = time.strftime('%I:%M:%S %p').lstrip('0') or time.strftime('%H:%M:%S')
                    done_dict['elapsed'] = f"{time.time() - start_ts:.1f}s"
                    done_dict['actualTokens'] = actual_tokens
                    done_dict['actualCost'] = actual_cost
                    done_dict['actualCurrency'] = actual_currency
                    done_dict['actualSymbol'] = actual_symbol
                    cur_row.status = 'Done'
                    done_dict['status'] = 'Done'
                    if delivery_type == 'local' and current_output:
                        cur_row.output_text = current_output
                        done_dict['descriptiveBaseName'] = descriptive_base
                        done_dict['descriptiveFixedExt'] = descriptive_fixed_ext
                        done_dict['pendingDownload'] = True
                    elif delivery_type == 'server' and output_path:
                        try:
                            resolved_out = get_secure_path(uname, output_path, create_user_dir=False)
                            base_real = os.path.realpath(BASE_USER_DIR)
                            if _is_within_dir(base_real, resolved_out):
                                explorer_file_path = '/' + os.path.relpath(resolved_out, base_real).replace('\\', '/')
                            else:
                                explorer_file_path = '/' + uname + '/' + output_path.lstrip('/')
                        except Exception:
                            explorer_file_path = '/' + uname + '/' + output_path.lstrip('/')
                        done_dict['savedFilePath'] = explorer_file_path
                    _save_bulk_item_dict(cur_row, done_dict)
                    runner.worker_heartbeat = time.time()
                    db.session.commit()

                    # Trigger optional saved Workflow for this job (non-blocking)
                    wf_id_val = done_dict.get('workflowId')
                    if wf_id_val:
                        try:
                            wf_def = _resolve_workflow_by_ref(wf_id_val)
                            if wf_def:
                                wf_cfg = json.loads(wf_def.config_json or "{}")
                                run_uid = f"wfrun_{int(time.time())}_{uuid.uuid4().hex[:6]}"
                                review_token = uuid.uuid4().hex
                                wf_ctx = {
                                    "host_url": "http://localhost:8080",
                                    "input_code": current_output or code,
                                    "input_file_path": output_path or (done_dict.get('name', '') if done_dict.get('type') == 'Server' else ''),
                                    "input_files": [],
                                    "source_name": done_dict.get('name', ''),
                                    "source_references": [],
                                    "overrides": {k: v for k, v in {
                                        "artefact": task_target_fmt,
                                        "output_type": output_type,
                                        "target_folder": server_folder,
                                        "model": model_name,
                                        "instructions": done_dict.get('remarks') or '',
                                    }.items() if v}
                                }
                                run_rec = WorkflowRun(
                                    run_uid=run_uid,
                                    workflow_id=wf_def.id,
                                    workflow_name=wf_def.name,
                                    status="Running",
                                    triggered_by=uname,
                                    trigger_source="Bulk Processor",
                                    current_node_id="node_start",
                                    context_json=json.dumps(wf_ctx),
                                    logs_json="[]",
                                    review_token=review_token,
                                    started_at=datetime.utcnow()
                                )
                                db.session.add(run_rec)
                                cur_row = BulkQueueItem.query.filter_by(username=uname, task_id=target_task_id).first()
                                if cur_row:
                                    d2 = _load_bulk_item_dict(cur_row)
                                    d2['workflowRunUid'] = run_uid
                                    d2['workflowStatus'] = 'Running'
                                    d2['workflowReviewToken'] = review_token
                                    _save_bulk_item_dict(cur_row, d2)
                                db.session.commit()
                                log_audit(uname, "Trigger Workflow (Bulk Processor)", f"Started workflow '{wf_def.name}' (Run {run_uid}) for '{done_dict.get('name', '')}'")

                                def _bg_bulk_wf(target_uid, cfg_dict):
                                    with app.app_context():
                                        try:
                                            from workflow_engine import execute_workflow_run
                                            rec = WorkflowRun.query.filter_by(run_uid=target_uid).first()
                                            if not rec:
                                                return
                                            hlp = _get_workflow_helpers()
                                            execute_workflow_run(app, db, rec, cfg_dict, hlp, visual_pacing=True)
                                        except Exception as wf_err:
                                            print(f"[Bulk Workflow Error] {wf_err}")

                                threading.Thread(target=_bg_bulk_wf, args=(run_uid, wf_cfg), daemon=True).start()
                        except Exception as wf_trigger_err:
                            cur_row = BulkQueueItem.query.filter_by(username=uname, task_id=target_task_id).first()
                            if cur_row:
                                d2 = _load_bulk_item_dict(cur_row)
                                d2['workflowStatus'] = f"Error: {wf_trigger_err}"
                                _save_bulk_item_dict(cur_row, d2)
                                db.session.commit()

                except Exception as e:
                    db.session.expire_all()
                    runner = db.session.get(BulkRunnerState, uname)
                    cur_row = BulkQueueItem.query.filter_by(username=uname, task_id=target_task_id).first()
                    if cur_row:
                        err_dict = _load_bulk_item_dict(cur_row)
                        if runner and runner.stop_requested:
                            cur_row.status = 'Ready'
                            _save_bulk_item_dict(cur_row, err_dict)
                            db.session.commit()
                            break
                        cur_row.status = 'Error'
                        err_dict['status'] = 'Error'
                        err_dict['compTime'] = time.strftime('%I:%M:%S %p').lstrip('0') or time.strftime('%H:%M:%S')
                        err_dict['elapsed'] = f"{time.time() - start_ts:.1f}s"
                        err_dict['errorMsg'] = str(e)
                        _save_bulk_item_dict(cur_row, err_dict)
                        db.session.commit()
        finally:
            try:
                db.session.expire_all()
                runner = db.session.get(BulkRunnerState, uname)
                if runner:
                    runner.is_running = False
                    runner.is_paused = False
                    runner.stop_requested = False
                    db.session.commit()
            except Exception:
                db.session.rollback()
            with BULK_LOCK:
                BULK_LOCAL_THREADS.pop(uname, None)


@app.route('/api/bulk/state', methods=['GET'])
def get_bulk_state():
    auth_user_obj, err_resp = authenticate_api_or_session(required_features=['Bulk Upload'], require_write=False)
    if err_resp:
        return err_resp
    return jsonify(_build_bulk_state_payload(auth_user_obj.username))


@app.route('/api/bulk/sync', methods=['POST'])
def sync_bulk_queue():
    auth_user_obj, err_resp = authenticate_api_or_session(required_features=['Bulk Upload'], require_write=True)
    if err_resp:
        return err_resp
    data = request.json or {}
    username = auth_user_obj.username
    incoming_queue = data.get('queue')
    replace_all = bool(data.get('replace_all', False))
    if isinstance(incoming_queue, list):
        _sync_bulk_queue_db(username, incoming_queue, replace_all=replace_all)
    return jsonify(_build_bulk_state_payload(username))


@app.route('/api/bulk/start', methods=['POST'])
def start_bulk_queue():
    import time
    auth_user_obj, err_resp = authenticate_api_or_session(required_features=['Bulk Upload'], require_write=True)
    if err_resp:
        return err_resp
    data = request.json or {}
    username = auth_user_obj.username
    runner = _get_or_create_bulk_runner(username)
    incoming_queue = data.get('queue')
    if isinstance(incoming_queue, list):
        _sync_bulk_queue_db(username, incoming_queue, replace_all=not runner.is_running)

    runner = _get_or_create_bulk_runner(username)
    runner.settings_json = json.dumps({
        "globalModel": data.get('globalModel') or 'Auto',
        "persona": data.get('persona') or 'act as an expert software engineer',
        "enableDlp": bool(data.get('enableDlp', False)),
        "preprocessScript": data.get('preprocessScript') or '',
        "postprocessScript": data.get('postprocessScript') or ''
    })
    runner.session_json = json.dumps({
        "username": username,
        "roles": list(session.get('roles', [])),
        "features": list(session.get('features', []))
    })
    runner.stop_requested = False
    runner.is_paused = False

    with BULK_LOCK:
        local_t = BULK_LOCAL_THREADS.get(username)
        already_active = bool(
            (local_t and local_t.is_alive())
            or (runner.is_running and (time.time() - float(runner.worker_heartbeat or 0.0)) < 25)
        )
        if not already_active:
            first_ready = (
                BulkQueueItem.query
                .filter(BulkQueueItem.username == username, BulkQueueItem.status.in_(('Ready', 'Queued')))
                .order_by(BulkQueueItem.sort_order.asc(), BulkQueueItem.id.asc())
                .first()
            )
            if first_ready:
                d = _load_bulk_item_dict(first_ready)
                first_ready.status = 'Processing'
                d['status'] = 'Processing'
                d['startTimeStr'] = time.strftime('%I:%M:%S %p').lstrip('0') or time.strftime('%H:%M:%S')
                d['errorMsg'] = ''
                _save_bulk_item_dict(first_ready, d)
                runner.is_running = True
                runner.worker_heartbeat = time.time()
                db.session.commit()
                t = threading.Thread(target=_run_bulk_worker, args=(username,), daemon=True)
                BULK_LOCAL_THREADS[username] = t
                t.start()
            else:
                runner.is_running = False
                db.session.commit()
        else:
            db.session.commit()

    return jsonify(_build_bulk_state_payload(username))


@app.route('/api/bulk/pause', methods=['POST'])
def pause_bulk_queue():
    auth_user_obj, err_resp = authenticate_api_or_session(required_features=['Bulk Upload'], require_write=True)
    if err_resp:
        return err_resp
    data = request.json or {}
    username = auth_user_obj.username
    runner = _get_or_create_bulk_runner(username)
    if 'paused' in data:
        runner.is_paused = bool(data['paused'])
    else:
        runner.is_paused = not bool(runner.is_paused)
    db.session.commit()
    return jsonify(_build_bulk_state_payload(username))


@app.route('/api/bulk/stop', methods=['POST'])
def stop_bulk_queue():
    auth_user_obj, err_resp = authenticate_api_or_session(required_features=['Bulk Upload'], require_write=True)
    if err_resp:
        return err_resp
    username = auth_user_obj.username
    runner = _get_or_create_bulk_runner(username)
    runner.stop_requested = True
    runner.is_running = False
    runner.is_paused = False
    proc_rows = BulkQueueItem.query.filter_by(username=username, status='Processing').all()
    for r in proc_rows:
        d = _load_bulk_item_dict(r)
        r.status = 'Ready'
        _save_bulk_item_dict(r, d)
    db.session.commit()
    return jsonify(_build_bulk_state_payload(username))


@app.route('/api/bulk/task_action', methods=['POST'])
def bulk_task_action():
    import time
    auth_user_obj, err_resp = authenticate_api_or_session(required_features=['Bulk Upload'], require_write=True)
    if err_resp:
        return err_resp
    data = request.json or {}
    username = auth_user_obj.username
    action = data.get('action')
    task_id = str(data.get('id', ''))
    if action == 'delete':
        BulkQueueItem.query.filter_by(username=username, task_id=task_id).delete()
    elif action == 'clear_done':
        BulkQueueItem.query.filter(
            BulkQueueItem.username == username,
            ~BulkQueueItem.status.in_(('Ready', 'Queued', 'Processing', 'Paused'))
        ).delete(synchronize_session=False)
    elif action == 'pause_all':
        rows = BulkQueueItem.query.filter(
            BulkQueueItem.username == username,
            BulkQueueItem.status.in_(('Processing', 'Ready', 'Queued'))
        ).all()
        for r in rows:
            d = _load_bulk_item_dict(r)
            r.status = 'Paused'
            _save_bulk_item_dict(r, d)
    else:
        r = BulkQueueItem.query.filter_by(username=username, task_id=task_id).first()
        if r:
            d = _load_bulk_item_dict(r)
            if action == 'pause' and r.status in ('Ready', 'Queued', 'Processing'):
                r.status = 'Paused'
                _save_bulk_item_dict(r, d)
            elif action == 'resume' and r.status == 'Paused':
                r.status = 'Ready'
                _save_bulk_item_dict(r, d)
            elif action == 'cancel' and r.status in ('Ready', 'Queued', 'Processing', 'Paused'):
                r.status = 'Error'
                d['compTime'] = time.strftime('%I:%M:%S %p').lstrip('0') or time.strftime('%H:%M:%S')
                _save_bulk_item_dict(r, d)
            elif action == 'ack_download':
                d['pendingDownload'] = False
                r.output_text = None
                _save_bulk_item_dict(r, d)
    db.session.commit()
    return jsonify(_build_bulk_state_payload(username))


# ===========================================================================
# OPUS NEXUS SECURITY: BASIC AUTHENTICATION & KNOWN USER VERIFICATION
# (Used by CLI, REST API v1, and Workflow Engine)
# ===========================================================================

def authenticate_user_credentials(username, password, source="API"):
    """Validate username and password against OpusNexus User table, enforcing
    known-user check, enabled status, max failed login attempts, and password expiry.
    Returns (user_obj, error_message, status_code)."""
    if not username or password is None:
        return None, "Authentication required: provide valid Basic Auth credentials (username and password).", 401

    user = User.query.filter_by(username=username.strip()).first()
    if not user:
        log_audit(username, f"{source} Auth Failed", "Unknown user")
        return None, f"Authentication failed: unknown user '{username}'. Only registered OpusNexus users are allowed.", 401

    if user.is_enabled is False:
        log_audit(user.username, f"{source} Auth Blocked", "Account is disabled")
        return None, "Account is disabled. Please contact an administrator.", 403

    settings = GlobalSettings.query.first()
    max_attempts = settings.max_failed_login_attempts if (settings and settings.max_failed_login_attempts) else 5

    if (user.failed_login_attempts or 0) >= max_attempts:
        log_audit(user.username, f"{source} Auth Blocked", f"Account locked ({user.failed_login_attempts} failed attempts)")
        return None, f"Account locked due to {user.failed_login_attempts} failed login attempts.", 403

    if not check_password_hash(user.password_hash, password):
        user.failed_login_attempts = (user.failed_login_attempts or 0) + 1
        db.session.commit()
        log_audit(user.username, f"{source} Auth Failed", f"Invalid password ({user.failed_login_attempts}/{max_attempts})")
        return None, "Invalid credentials.", 401

    exp_months = settings.password_expiration_months if settings else 6
    if user.password_changed_at:
        exp_date = user.password_changed_at + timedelta(days=exp_months * 30)
        if datetime.utcnow() > exp_date:
            log_audit(user.username, f"{source} Auth Failed", "Password expired")
            return None, "Password expired. Please reset your password or contact an administrator.", 403

    if user.failed_login_attempts:
        user.failed_login_attempts = 0
        db.session.commit()

    get_user_dir(user.username)
    g.authenticated_user = user
    return user, None, 200


def authenticate_api_or_session(required_features=None, require_write=False):
    """Authenticate an incoming HTTP request using either:
    1) HTTP Basic Auth header (`Authorization: Basic base64(user:pass)`),
    2) Custom headers (`X-OpusNexus-User` and `X-OpusNexus-Password`),
    3) Active logged-in Flask session (`session['username']`).
    Also checks Role Feature permissions if `required_features` is specified.
    Returns (user_obj, error_response_or_None)."""
    user = None

    # 1. Check HTTP Basic Auth
    auth = request.authorization
    if auth and auth.username is not None:
        user, err_msg, code = authenticate_user_credentials(auth.username, auth.password or "", source="REST_API")
        if not user:
            resp = jsonify({"status": "error", "error": err_msg})
            resp.status_code = code
            if code == 401:
                resp.headers["WWW-Authenticate"] = 'Basic realm="OpusNexus AI REST API"'
            return None, resp

    # 2. Check custom headers
    if not user:
        hdr_user = request.headers.get("X-OpusNexus-User")
        hdr_pass = request.headers.get("X-OpusNexus-Password")
        if hdr_user is not None:
            user, err_msg, code = authenticate_user_credentials(hdr_user, hdr_pass or "", source="REST_API")
            if not user:
                return None, (jsonify({"status": "error", "error": err_msg}), code)

    # 3. Check active web session
    if not user and "username" in session:
        s_user = User.query.filter_by(username=session["username"]).first()
        if s_user and s_user.is_enabled is not False:
            user = s_user

    if not user:
        resp = jsonify({
            "status": "error",
            "error": "Unauthorized: Basic Authentication required. Only known OpusNexus users are allowed."
        })
        resp.status_code = 401
        resp.headers["WWW-Authenticate"] = 'Basic realm="OpusNexus AI REST API"'
        return None, resp

    # Check feature permissions if requested
    if required_features:
        if isinstance(required_features, str):
            required_features = [required_features]
        perms, _ = get_user_feature_permissions(user)
        is_admin = any(r.name == "Admin" for r in user.roles) or user.username == "admin"
        if not is_admin:
            allowed_levels = ("write",) if require_write else ("read", "write")
            if not any(perms.get(fn) in allowed_levels for fn in required_features):
                return None, (jsonify({
                    "status": "error",
                    "error": f"Forbidden: User '{user.username}' lacks {'write' if require_write else 'read'} permission for {', '.join(required_features)}."
                }), 403)

    g.authenticated_user = user
    return user, None


def _get_workflow_helpers():
    return {
        "FormatConfig": FormatConfig,
        "get_user_dir": get_user_dir,
        "get_secure_path": get_secure_path,
        "is_document_artefact": is_document_artefact,
        "resolve_template_file": resolve_template_file,
        "docx_template_for": docx_template_for,
        "build_docx_from_template": build_docx_from_template,
        "build_xlsx_from_content": build_xlsx_from_content,
        "html_or_text_to_markdown": html_or_text_to_markdown,
        "log_audit": log_audit,
    }


def _serialize_workflow_def(wf):
    try:
        cfg = json.loads(wf.config_json or "{}")
    except Exception:
        cfg = {"version": "1.0", "nodes": [], "edges": []}
    return {
        "id": wf.id,
        "name": wf.name,
        "description": wf.description or "",
        "meta_prompt": wf.meta_prompt or "",
        "config": cfg,
        "created_by": wf.created_by or "admin",
        "created_at": wf.created_at.strftime("%Y-%m-%d %H:%M:%S") if wf.created_at else "",
        "updated_at": wf.updated_at.strftime("%Y-%m-%d %H:%M:%S") if wf.updated_at else "",
        "is_enabled": bool(wf.is_enabled),
        "tag_icon": wf.tag_icon or "account_tree",
        "tag_color": wf.tag_color or "#006494",
        "is_pinned": bool(wf.is_pinned),
    }


def _serialize_workflow_run(run_rec, include_output=False):
    try:
        ctx = json.loads(run_rec.context_json or "{}")
    except Exception:
        ctx = {}
    try:
        logs = json.loads(run_rec.logs_json or "[]")
    except Exception:
        logs = []

    total_elapsed_ms = ctx.get("total_elapsed_ms")
    if total_elapsed_ms is None:
        total_elapsed_ms = round(sum(float(lg.get("elapsed_ms") or 0.0) for lg in logs), 1)
    total_elapsed_display = ctx.get("total_elapsed_display") or (
        f"{int(round(total_elapsed_ms))} ms" if total_elapsed_ms < 1000.0 else f"{total_elapsed_ms / 1000.0:.2f}s"
    )

    ctx_summary = {
        "filename": ctx.get("filename") or "",
        "artefact_name": ctx.get("artefact_name") or "",
        "artefact_kind": ctx.get("artefact_kind") or "",
        "output_ext": ctx.get("output_ext") or "",
        "pickup_origin": ctx.get("pickup_origin") or "",
        "staged_input_files": ctx.get("staged_input_files") or [],
        "saved_path": ctx.get("saved_path") or ctx.get("current_file_rel") or "",
        "produced_files": ctx.get("produced_files") or [],
        "compile_status": ctx.get("compile_status") or "",
        "compile_success": ctx.get("compile_success"),
        "compile_retry_count": ctx.get("compile_retry_count") or 0,
        "doc_revision_count": ctx.get("doc_revision_count") or 0,
        "git_status": ctx.get("git_status") or "",
        "review_url": ctx.get("review_url") or "",
        "review_decision": ctx.get("review_decision") or "",
        "review_comments": ctx.get("review_comments") or "",
        "download_ready": bool(ctx.get("download_ready")),
        "auto_download": bool(ctx.get("auto_download")),
        "total_tokens": ctx.get("total_tokens") or 0,
        "total_elapsed_ms": total_elapsed_ms,
        "total_elapsed_display": total_elapsed_display,
    }
    if include_output:
        ctx_summary["output_text"] = ctx.get("output_text") or ""

    return {
        "id": run_rec.id,
        "run_uid": run_rec.run_uid,
        "workflow_id": run_rec.workflow_id,
        "workflow_name": run_rec.workflow_name,
        "status": run_rec.status,
        "triggered_by": run_rec.triggered_by,
        "trigger_source": run_rec.trigger_source,
        "current_node_id": run_rec.current_node_id,
        "review_token": run_rec.review_token,
        "review_url": f"/review.html?token={run_rec.review_token}" if run_rec.review_token else "",
        "download_url": f"/api/workflows/runs/{run_rec.run_uid}/download",
        "context": ctx_summary,
        "logs": logs,
        "started_at": run_rec.started_at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " UTC" if run_rec.started_at else "",
        "completed_at": run_rec.completed_at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " UTC" if run_rec.completed_at else "",
        "total_elapsed_ms": total_elapsed_ms,
        "total_elapsed_display": total_elapsed_display,
    }


# ===========================================================================
# REST API v1 (Nexus Studio, Bulk Processor, and Workflow Execution)
# Secured with OpusNexus Basic Authentication
# ===========================================================================

@app.route('/api/v1/artefacts', methods=['GET'])
def api_v1_list_artefacts():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    formats = FormatConfig.query.filter_by(enabled=True).order_by(FormatConfig.name).all()
    return jsonify({
        "status": "success",
        "user": user.username,
        "artefacts": [
            {
                "id": f.id,
                "name": f.name,
                "usage": f.usage,
                "type": f.type,
                "default_ai_model": f.default_ai_model or "",
                "default_output_type": f.default_output_type or "html",
                "default_output_filename": f.default_output_filename or "",
                "default_references": f.default_references if isinstance(f.default_references, list) else [],
                "target_language": f.target_language or "",
                "enable_dlp": bool(f.enable_dlp),
                "template_path": f.template_path or "",
            }
            for f in formats
        ]
    })


@app.route('/api/v1/models', methods=['GET'])
def api_v1_list_models():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    active_provider = AiProvider.query.filter_by(is_active=True).first()
    q = ModelConfig.query.filter_by(enabled=True)
    if active_provider:
        q = q.filter_by(provider_id=active_provider.id)
    models = q.order_by(ModelConfig.name).all()
    return jsonify({
        "status": "success",
        "user": user.username,
        "models": [
            {
                "id": m.id,
                "name": m.name,
                "thinking_level": m.thinking_level or "Medium",
                "is_default": bool(m.is_default),
                "description": m.description or "",
            }
            for m in models
        ]
    })


@app.route('/api/v1/workflows', methods=['GET'])
def api_v1_list_workflows():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    wfs = WorkflowDefinition.query.filter_by(is_enabled=True).order_by(WorkflowDefinition.id).all()
    return jsonify({
        "status": "success",
        "user": user.username,
        "workflows": [_serialize_workflow_def(w) for w in wfs]
    })


@app.route('/api/v1/convert', methods=['POST'])
@app.route('/api/v1/studio/convert', methods=['POST'])
def api_v1_studio_convert():
    """REST API endpoint to perform an operation in Nexus Studio (convert a program
    or produce a document). Supports JSON payload or multipart/form-data file upload."""
    user, err_resp = authenticate_api_or_session(
        required_features=['Nexus Studio', 'Bulk Upload', 'Workflow Manager'],
        require_write=True
    )
    if err_resp:
        return err_resp

    if request.content_type and 'multipart/form-data' in request.content_type.lower():
        data = request.form.to_dict()
        uploaded_file = request.files.get('file')
        if uploaded_file:
            raw_bytes = uploaded_file.read()
            fname = uploaded_file.filename or 'uploaded_input'
            extracted_imgs = []
            parsed = process_file_bytes(raw_bytes, fname, depth=0, extracted_images=extracted_imgs)
            data['code'] = parsed or raw_bytes.decode('utf-8', errors='ignore')
            data['source_name'] = fname
    else:
        data = request.get_json(silent=True) or {}

    artefact_name = (data.get('artefact') or data.get('action') or data.get('format') or '').strip()
    if not artefact_name:
        return jsonify({"status": "error", "error": "Parameter 'artefact' (or 'action') is required."}), 400

    fmt = FormatConfig.query.filter_by(name=artefact_name).first()
    if not fmt:
        return jsonify({"status": "error", "error": f"Artefact Type '{artefact_name}' not found."}), 404

    source_text = data.get('code') or ''
    input_file_path = data.get('input_file_path') or ''
    source_name = data.get('source_name') or (os.path.basename(input_file_path) if input_file_path else 'api_input')

    if not source_text and not input_file_path:
        return jsonify({"status": "error", "error": "Either 'code', 'input_file_path', or an uploaded 'file' must be provided."}), 400

    # Check if caller also requested a workflow to run on the artefact
    workflow_ref = data.get('workflow') or data.get('workflow_id') or data.get('workflow_name')
    if workflow_ref:
        return _trigger_workflow_for_user(user, workflow_ref, data, trigger_source="REST_API")

    model_val = data.get('model') or fmt.default_ai_model or 'Auto'
    model_id = data.get('model_id')
    if not model_id and str(model_val).isdigit():
        model_id = int(model_val)
        m_cfg = db.session.get(ModelConfig, model_id)
        if m_cfg:
            model_val = m_cfg.name

    output_type = (data.get('output_type') or fmt.default_output_type or 'html').lower().lstrip('.')
    output_file_path = data.get('output_file_path') or ''
    extra_refs = data.get('source_references') or []
    source_refs = list(fmt.default_references or []) + (extra_refs if isinstance(extra_refs, list) else [])

    payload = {
        "username": user.username,
        "module": "REST API (Nexus Studio)",
        "code": source_text,
        "input_file_path": input_file_path,
        "source_name": source_name,
        "action": fmt.name,
        "model": model_val,
        "model_id": model_id,
        "instructions": data.get('instructions') or '',
        "language": data.get('language') if data.get('language') is not None else (fmt.target_language or ''),
        "source_references": source_refs,
        "enableDlp": bool(fmt.enable_dlp),
        "output_file_path": output_file_path,
    }
    if data.get('thinking_level'):
        payload['thinking_level'] = data.get('thinking_level')

    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['username'] = user.username
            sess['fullname'] = user.fullname or user.username
            sess['roles'] = [r.name for r in user.roles]
            perms, flist = get_user_feature_permissions(user)
            sess['features'] = flist
            sess['feature_permissions'] = perms
        resp = client.post('/api/convert', json=payload)
        result = resp.get_json(silent=True) or {}

    if resp.status_code != 200 or result.get('error'):
        return jsonify({
            "status": "error",
            "error": result.get('error') or f"Conversion failed with HTTP {resp.status_code}"
        }), resp.status_code if resp.status_code != 200 else 400

    converted_output = result.get('output_text') or ''
    rec_filename = result.get('recommended_filename') or f"{fmt.name}_{source_name}"
    if not rec_filename.lower().endswith(f".{output_type}"):
        rec_filename = f"{rec_filename}.{output_type}"

    # If client requested direct binary file download (e.g. docx / xlsx)
    if str(data.get('download', '')).lower() in ('true', '1', 'yes'):
        if output_type == 'docx':
            tpl = docx_template_for(resolve_template_file(fmt.template_path))
            docx_bytes = build_docx_from_template(
                converted_output, tpl, title=os.path.splitext(rec_filename)[0], author=user.fullname or user.username
            )
            return send_file(
                io.BytesIO(docx_bytes),
                as_attachment=True,
                download_name=rec_filename,
                mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
            )
        elif output_type == 'xlsx':
            xlsx_bytes = build_xlsx_from_content(converted_output)
            return send_file(
                io.BytesIO(xlsx_bytes),
                as_attachment=True,
                download_name=rec_filename,
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
        elif output_type in ('md', 'markdown'):
            md_bytes = html_or_text_to_markdown(converted_output).encode('utf-8')
            return send_file(io.BytesIO(md_bytes), as_attachment=True, download_name=rec_filename, mimetype='text/markdown')
        else:
            raw_bytes = converted_output.encode('utf-8')
            return send_file(io.BytesIO(raw_bytes), as_attachment=True, download_name=rec_filename, mimetype='text/plain')

    return jsonify({
        "status": "success",
        "user": user.username,
        "artefact": fmt.name,
        "output_type": output_type,
        "recommended_filename": rec_filename,
        "saved_file_path": result.get('saved_file_path') or output_file_path or None,
        "output": converted_output,
        "notes": result.get('ai_notes') or "",
        "usage": result.get('usage')
    })


@app.route('/api/v1/bulk/convert', methods=['POST'])
def api_v1_bulk_convert():
    """REST API endpoint to perform Bulk Processor operations on multiple files or server paths."""
    user, err_resp = authenticate_api_or_session(
        required_features=['Bulk Upload', 'Nexus Studio', 'Workflow Manager'],
        require_write=True
    )
    if err_resp:
        return err_resp

    data = request.get_json(silent=True) or {}
    items = data.get('items') or data.get('files') or []
    default_artefact = data.get('artefact') or data.get('targetFormat') or 'L3 Java'
    default_model = data.get('model') or 'Auto'
    default_server_folder = data.get('server_folder') or data.get('serverFolder') or 'bulk_outputs'
    default_output_type = data.get('output_type') or data.get('outputType') or ''
    instructions = data.get('instructions') or ''

    if not items or not isinstance(items, list):
        return jsonify({"status": "error", "error": "Provide a non-empty 'items' list of files/sources to process."}), 400

    results = []
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['username'] = user.username
            sess['fullname'] = user.fullname or user.username
            sess['roles'] = [r.name for r in user.roles]
            perms, flist = get_user_feature_permissions(user)
            sess['features'] = flist
            sess['feature_permissions'] = perms

        for idx, item in enumerate(items):
            if isinstance(item, str):
                item = {"input_file_path": item, "name": os.path.basename(item)}
            artefact = item.get('artefact') or item.get('targetFormat') or default_artefact
            fmt = FormatConfig.query.filter_by(name=artefact).first()
            out_ext = (item.get('output_type') or default_output_type or (fmt.default_output_type if fmt else 'html')).lstrip('.')
            src_name = item.get('name') or item.get('source_name') or os.path.basename(item.get('input_file_path') or f'item_{idx+1}')
            server_folder = (item.get('server_folder') or default_server_folder).strip('/')
            out_rel = f"{server_folder}/{os.path.splitext(src_name)[0]}_{artefact}.{out_ext}" if server_folder else ""

            payload = {
                "username": user.username,
                "module": "REST API (Bulk Processor)",
                "code": item.get('code') or '',
                "input_file_path": item.get('input_file_path') or '',
                "source_name": src_name,
                "action": artefact,
                "model": item.get('model') or default_model,
                "instructions": item.get('instructions') or instructions,
                "output_file_path": out_rel
            }
            resp = client.post('/api/convert', json=payload)
            r_json = resp.get_json(silent=True) or {}
            if resp.status_code == 200 and not r_json.get('error'):
                results.append({
                    "index": idx,
                    "source_name": src_name,
                    "artefact": artefact,
                    "status": "Done",
                    "saved_file_path": r_json.get('saved_file_path') or out_rel,
                    "recommended_filename": r_json.get('recommended_filename'),
                    "output": r_json.get('output_text') if data.get('include_output', True) else None,
                    "usage": r_json.get('usage')
                })
            else:
                results.append({
                    "index": idx,
                    "source_name": src_name,
                    "artefact": artefact,
                    "status": "Error",
                    "error": r_json.get('error') or f"HTTP {resp.status_code}"
                })

    return jsonify({
        "status": "success",
        "user": user.username,
        "processed_count": len(results),
        "results": results
    })


# ===========================================================================
# WORKFLOW MANAGER & NATIVE WORKFLOW ENGINE ENDPOINTS
# ===========================================================================

def _resolve_workflow_by_ref(workflow_ref):
    if workflow_ref is None:
        return None
    ref_str = str(workflow_ref).strip()
    if ref_str.isdigit():
        wf = db.session.get(WorkflowDefinition, int(ref_str))
        if wf:
            return wf
    wf = WorkflowDefinition.query.filter(db.func.lower(WorkflowDefinition.name) == ref_str.lower()).first()
    if wf:
        return wf
    return WorkflowDefinition.query.filter(WorkflowDefinition.name.ilike(f"%{ref_str}%")).first()


def _trigger_workflow_for_user(user, workflow_ref, data, trigger_source="UI"):
    import time
    from workflow_engine import execute_workflow_run

    wf = _resolve_workflow_by_ref(workflow_ref)
    if not wf:
        return jsonify({"status": "error", "error": f"Workflow '{workflow_ref}' not found."}), 404

    try:
        wf_config = json.loads(wf.config_json or "{}")
    except Exception as e:
        return jsonify({"status": "error", "error": f"Invalid workflow configuration JSON: {e}"}), 400

    run_uid = f"wfrun_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    review_token = uuid.uuid4().hex
    host_url = request.host_url.rstrip("/") if request else "http://localhost:8080"

    initial_context = {
        "host_url": host_url,
        "input_code": data.get("code") or "",
        "input_file_path": data.get("input_file_path") or "",
        "input_files": data.get("input_files") or [],
        "source_name": data.get("source_name") or "",
        "source_references": data.get("source_references") or [],
        "rag_collections": data.get("rag_collections") or [],
        "overrides": {
            "artefact": data.get("artefact") or data.get("action") or "",
            "engine": data.get("engine") or "",
            "model": data.get("model") or "",
            "instructions": data.get("instructions") or "",
            "output_type": data.get("output_type") or "",
            "upload_folder": data.get("upload_folder") or "",
            "target_folder": data.get("target_folder") or "",
            "compile_script": data.get("compile_script") or "",
            "repo_script": data.get("repo_script") or "",
            "repo_url": data.get("repo_url") or "",
            "recipient": data.get("recipient") or data.get("email") or "",
        }
    }
    # Clean empty override strings so node defaults apply unless explicitly overridden
    initial_context["overrides"] = {k: v for k, v in initial_context["overrides"].items() if v != ""}

    run_rec = WorkflowRun(
        run_uid=run_uid,
        workflow_id=wf.id,
        workflow_name=wf.name,
        status="Running",
        triggered_by=user.username,
        trigger_source=trigger_source,
        current_node_id="node_start",
        context_json=json.dumps(initial_context),
        logs_json="[]",
        review_token=review_token,
        started_at=datetime.utcnow()
    )
    db.session.add(run_rec)
    db.session.commit()

    log_audit(user.username, f"Trigger Workflow ({trigger_source})", f"Started workflow '{wf.name}' (Run {run_uid})")

    async_run = bool(data.get("async_run"))
    if async_run:
        initial_payload = _serialize_workflow_run(run_rec, include_output=True)

        def _bg_workflow_worker(target_uid, cfg_dict):
            with app.app_context():
                try:
                    rec = WorkflowRun.query.filter_by(run_uid=target_uid).first()
                    if not rec:
                        return
                    hlp = _get_workflow_helpers()
                    execute_workflow_run(app, db, rec, cfg_dict, hlp, visual_pacing=True)
                except Exception as bg_err:
                    print(f"[Workflow Background Error] {bg_err}")

        t = threading.Thread(target=_bg_workflow_worker, args=(run_uid, wf_config), daemon=True)
        t.start()
        return jsonify({
            "status": "success",
            "async": True,
            "run": initial_payload
        })

    helpers = _get_workflow_helpers()
    run_rec = execute_workflow_run(app, db, run_rec, wf_config, helpers)

    return jsonify({
        "status": "success",
        "run": _serialize_workflow_run(run_rec, include_output=True)
    })


@app.route('/api/v1/workflows/execute', methods=['POST'])
@app.route('/api/v1/workflows/<workflow_ref>/execute', methods=['POST'])
@app.route('/api/v1/workflows/<workflow_ref>/run', methods=['POST'])
def api_v1_execute_workflow(workflow_ref=None):
    """REST API endpoint to execute a workflow by ID or name with Basic Authentication."""
    user, err_resp = authenticate_api_or_session(
        required_features=['Workflow Manager', 'Nexus Studio', 'Bulk Upload'],
        require_write=True
    )
    if err_resp:
        return err_resp

    if request.content_type and 'multipart/form-data' in request.content_type.lower():
        data = request.form.to_dict()
        uploaded_files = request.files.getlist('file') or request.files.getlist('files')
        input_files = []
        for uf in uploaded_files:
            raw_b = uf.read()
            fn = uf.filename or 'uploaded_file'
            parsed = process_file_bytes(raw_b, fn, depth=0, extracted_images=[])
            input_files.append({
                "name": fn,
                "content": parsed or raw_b.decode('utf-8', errors='ignore')
            })
        if input_files:
            data['input_files'] = input_files
            data['source_name'] = input_files[0]['name']
    else:
        data = request.get_json(silent=True) or {}

    wf_ref = workflow_ref or data.get('workflow') or data.get('workflow_id') or data.get('workflow_name')
    if not wf_ref:
        return jsonify({"status": "error", "error": "Specify 'workflow' (name or ID) to execute."}), 400

    source = data.get("trigger_source") or "REST_API"
    return _trigger_workflow_for_user(user, wf_ref, data, trigger_source=source)


@app.route('/api/v1/workflows/runs/<run_uid>', methods=['GET'])
def api_v1_get_workflow_run(run_uid):
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    run_rec = WorkflowRun.query.filter_by(run_uid=run_uid).first()
    if not run_rec:
        return jsonify({"status": "error", "error": f"Workflow run '{run_uid}' not found."}), 404
    return jsonify({
        "status": "success",
        "run": _serialize_workflow_run(run_rec, include_output=True)
    })


@app.route('/api/workflows', methods=['GET', 'POST'])
def manage_workflows():
    require_w = (request.method == 'POST')
    req_feats = ['Workflow Manager'] if require_w else ['Workflow Manager', 'Bulk Upload']
    user, err_resp = authenticate_api_or_session(required_features=req_feats, require_write=require_w)
    if err_resp:
        return err_resp

    if request.method == 'GET':
        wfs = WorkflowDefinition.query.order_by(WorkflowDefinition.is_pinned.desc(), WorkflowDefinition.id.asc()).all()
        return jsonify([_serialize_workflow_def(w) for w in wfs])

    data = request.get_json(silent=True) or {}
    wf_id = data.get('id')
    name = (data.get('name') or '').strip()
    description = (data.get('description') or '').strip()
    meta_prompt = (data.get('meta_prompt') or '').strip()
    config = data.get('config') if 'config' in data else {"version": "1.0", "nodes": [], "edges": []}
    tag_icon = (data.get('tag_icon') or '').strip()
    tag_color = (data.get('tag_color') or '').strip()

    if not name:
        return jsonify({"error": "Workflow name is required."}), 400

    if isinstance(config, str):
        try:
            config = json.loads(config)
        except Exception as e:
            return jsonify({"error": f"Invalid config JSON: {e}"}), 400

    if wf_id:
        wf = db.session.get(WorkflowDefinition, int(wf_id))
        if not wf:
            return jsonify({"error": "Workflow not found."}), 404
        existing_name = WorkflowDefinition.query.filter(
            WorkflowDefinition.name == name,
            WorkflowDefinition.id != wf.id
        ).first()
        if existing_name:
            return jsonify({"error": f"Another workflow named '{name}' already exists."}), 400
        wf.name = name
        if 'description' in data:
            wf.description = description
        if 'meta_prompt' in data:
            wf.meta_prompt = meta_prompt
        if 'config' in data:
            wf.config_json = json.dumps(config)
        if tag_icon:
            wf.tag_icon = tag_icon
        if tag_color:
            wf.tag_color = tag_color
        if 'is_pinned' in data:
            wf.is_pinned = bool(data.get('is_pinned'))
        wf.updated_at = datetime.utcnow()
        action_label = "Update Workflow"
    else:
        create_new = bool(data.get('create_new', False))
        existing_name = WorkflowDefinition.query.filter_by(name=name).first()
        if existing_name and create_new:
            suffix = 2
            candidate = f"{name} ({suffix})"
            while WorkflowDefinition.query.filter_by(name=candidate).first():
                suffix += 1
                candidate = f"{name} ({suffix})"
            name = candidate
            existing_name = None

        if existing_name:
            wf = existing_name
            wf.description = description or wf.description
            wf.meta_prompt = meta_prompt or wf.meta_prompt
            if 'config' in data:
                wf.config_json = json.dumps(config)
            if tag_icon:
                wf.tag_icon = tag_icon
            if tag_color:
                wf.tag_color = tag_color
            wf.updated_at = datetime.utcnow()
            action_label = "Update Workflow"
        else:
            wf = WorkflowDefinition(
                name=name,
                description=description,
                meta_prompt=meta_prompt,
                config_json=json.dumps(config),
                created_by=user.username,
                is_enabled=True,
                tag_icon=tag_icon or 'account_tree',
                tag_color=tag_color or '#006494',
                is_pinned=bool(data.get('is_pinned', False)),
            )
            db.session.add(wf)
            action_label = "Create Workflow"

    db.session.commit()
    log_audit(user.username, action_label, f"Workflow '{wf.name}' (ID {wf.id}) saved.")
    return jsonify({"status": "success", "workflow": _serialize_workflow_def(wf)})


@app.route('/api/workflows/<int:wf_id>/pin', methods=['POST'])
def toggle_pin_workflow(wf_id):
    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=True)
    if err_resp:
        return err_resp
    wf = db.session.get(WorkflowDefinition, wf_id)
    if not wf:
        return jsonify({"error": "Workflow not found."}), 404
    data = request.get_json(silent=True) or {}
    if 'is_pinned' in data:
        wf.is_pinned = bool(data.get('is_pinned'))
    else:
        wf.is_pinned = not bool(wf.is_pinned)
    db.session.commit()
    log_audit(user.username, "Pin Workflow" if wf.is_pinned else "Unpin Workflow", f"{'Pinned' if wf.is_pinned else 'Unpinned'} workflow '{wf.name}' (ID {wf.id})")
    return jsonify({"status": "success", "workflow": _serialize_workflow_def(wf)})


def _cleanup_workflow_run_workspaces(runs_list, target_users=None):
    """Remove per-run workflow_workspace/<run_uid> scratch directories for deleted runs,
    and prune any empty wfrun_* directories (or workflow_workspace itself if empty)."""
    affected_users = set(target_users or [])
    for r in (runs_list or []):
        uname = r.triggered_by or 'admin'
        affected_users.add(uname)
        if r.run_uid:
            try:
                udir = os.path.join(BASE_USER_DIR, _validate_safe_username(uname))
                ws_run = os.path.join(udir, 'workflow_workspace', os.path.basename(r.run_uid))
                if os.path.isdir(ws_run) and _is_within_dir(udir, ws_run):
                    shutil.rmtree(ws_run, ignore_errors=True)
            except Exception:
                pass

    active_uids = {
        row[0] for row in db.session.query(WorkflowRun.run_uid)
        .filter(WorkflowRun.status.in_(('Running', 'WaitingApproval')))
        .all()
        if row[0]
    }
    for uname in affected_users:
        try:
            udir = os.path.join(BASE_USER_DIR, _validate_safe_username(uname))
            ws_root = os.path.join(udir, 'workflow_workspace')
            if not os.path.isdir(ws_root):
                continue
            for entry in os.scandir(ws_root):
                if not entry.is_dir() or entry.name in active_uids:
                    continue
                # Prune empty directories (ignoring __pycache__ or empty review_attachments)
                has_real_files = False
                for root_d, dirs_d, files_d in os.walk(entry.path):
                    if os.path.basename(root_d) == '__pycache__':
                        continue
                    real_f = [fn for fn in files_d if not fn.startswith('.') and not fn.endswith('.pyc')]
                    if real_f:
                        has_real_files = True
                        break
                if not has_real_files:
                    shutil.rmtree(entry.path, ignore_errors=True)
            if not any(True for _ in os.scandir(ws_root)):
                os.rmdir(ws_root)
        except Exception:
            pass


@app.route('/api/workflows/<int:wf_id>/reset_runs', methods=['POST'])
def reset_workflow_runs(wf_id):
    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=True)
    if err_resp:
        return err_resp
    wf = db.session.get(WorkflowDefinition, wf_id)
    if not wf:
        return jsonify({"error": "Workflow not found."}), 404
    runs_to_del = WorkflowRun.query.filter_by(workflow_id=wf_id).all()
    deleted_count = len(runs_to_del)
    for r in runs_to_del:
        db.session.delete(r)
    db.session.commit()
    _cleanup_workflow_run_workspaces(runs_to_del, target_users=[user.username])
    log_audit(user.username, "Reset Workflow Runs", f"Cleared {deleted_count} run(s) and timers for workflow '{wf.name}' (ID {wf_id})")
    return jsonify({"status": "success", "deleted_runs": deleted_count})


@app.route('/api/workflows/runs/clear', methods=['POST'])
def clear_all_workflow_runs():
    from workflow_engine import OUTBOX_MESSAGES
    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=True)
    if err_resp:
        return err_resp
    data = request.get_json(silent=True) or {}
    wf_id = data.get('workflow_id')
    q = WorkflowRun.query
    if wf_id and str(wf_id).isdigit():
        q = q.filter_by(workflow_id=int(wf_id))
    if not is_current_user_admin():
        q = q.filter_by(triggered_by=user.username)
    runs_to_del = q.all()
    deleted_count = len(runs_to_del)
    del_uids = {r.run_uid for r in runs_to_del if r.run_uid}
    for r in runs_to_del:
        db.session.delete(r)
    db.session.commit()

    if not wf_id:
        if is_current_user_admin():
            OUTBOX_MESSAGES.clear()
        else:
            OUTBOX_MESSAGES[:] = [m for m in OUTBOX_MESSAGES if m.get('run_uid') not in del_uids]
    else:
        OUTBOX_MESSAGES[:] = [m for m in OUTBOX_MESSAGES if m.get('run_uid') not in del_uids]

    target_u = list(get_all_usernames()) if (is_current_user_admin() and not wf_id) else [user.username]
    _cleanup_workflow_run_workspaces(runs_to_del, target_users=target_u)
    scope_desc = f"workflow ID {wf_id}" if wf_id else "all workflows"
    log_audit(user.username, "Clear Workflow Logs & Runs", f"Cleared {deleted_count} recorded run(s) and logs ({scope_desc})")
    return jsonify({"status": "success", "deleted_runs": deleted_count})


@app.route('/api/workflows/<int:wf_id>', methods=['DELETE'])
def delete_workflow(wf_id):
    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=True)
    if err_resp:
        return err_resp
    wf = db.session.get(WorkflowDefinition, wf_id)
    if not wf:
        return jsonify({"error": "Workflow not found."}), 404
    wname = wf.name
    db.session.delete(wf)
    db.session.commit()
    log_audit(user.username, "Delete Workflow", f"Deleted workflow '{wname}' (ID {wf_id})")
    return jsonify({"status": "success"})


@app.route('/api/workflows/generate_from_prompt', methods=['POST'])
def generate_workflow_from_prompt():
    """Chat-to-Workflow Builder: Parses a user's single meta-prompt (and optional
    current workflow config) using AI in the background and returns a structured
    JSON workflow configuration for rendering the interactive flowchart."""
    from workflow_engine import build_ai_workflow_prompt, parse_meta_prompt_fallback

    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=True)
    if err_resp:
        return err_resp

    data = request.get_json(silent=True) or {}
    meta_prompt = (data.get('meta_prompt') or '').strip()
    current_config = data.get('current_config')

    if not meta_prompt:
        return jsonify({"error": "Please provide a meta-prompt describing your workflow."}), 400

    formats = [f.name for f in FormatConfig.query.filter_by(enabled=True).order_by(FormatConfig.name).all()]
    ai_prompt = build_ai_workflow_prompt(meta_prompt, formats, current_config=current_config)

    generated_name = data.get('name') or "AI Generated Workflow"
    generated_desc = "Generated from user meta-prompt"
    generated_cfg = None

    try:
        with app.test_client() as client:
            with client.session_transaction() as sess:
                sess['username'] = user.username
                sess['roles'] = [r.name for r in user.roles]
            resp = client.post('/api/convert', json={
                "username": user.username,
                "module": "Workflow Manager (Chat-to-Workflow)",
                "code": ai_prompt,
                "source_name": "meta_prompt.txt",
                "action": "Review only",
                "model": data.get("model") or "Auto",
                "instructions": "Output ONLY valid JSON representing the workflow definition (`name`, `description`, `config`). Do not wrap in HTML."
            })
            res_json = resp.get_json(silent=True) or {}
            raw_out = (res_json.get("output_text") or "").strip()

            # Try to extract JSON object if LLM returned valid workflow JSON
            m_json = re.search(r"\{[\s\S]*\}", raw_out)
            if m_json:
                parsed_obj = json.loads(m_json.group(0))
                if isinstance(parsed_obj, dict) and "config" in parsed_obj and isinstance(parsed_obj["config"].get("nodes"), list):
                    generated_cfg = parsed_obj["config"]
                    generated_name = parsed_obj.get("name") or generated_name
                    generated_desc = parsed_obj.get("description") or generated_desc
                elif isinstance(parsed_obj, dict) and isinstance(parsed_obj.get("nodes"), list):
                    generated_cfg = parsed_obj
    except Exception as e:
        print(f"[Chat-to-Workflow] Falling back to deterministic parser: {e}")

    if not generated_cfg or not generated_cfg.get("nodes"):
        generated_cfg = parse_meta_prompt_fallback(meta_prompt, available_formats=formats)

    log_audit(user.username, "Chat-to-Workflow Generation", f"Generated workflow flowchart from meta-prompt ({len(generated_cfg.get('nodes', []))} nodes)")
    return jsonify({
        "status": "success",
        "name": generated_name,
        "description": generated_desc,
        "meta_prompt": meta_prompt,
        "config": generated_cfg
    })


@app.route('/api/workflows/<int:wf_id>/run', methods=['POST'])
def run_workflow_endpoint(wf_id):
    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=True)
    if err_resp:
        return err_resp
    data = request.get_json(silent=True) or {}
    return _trigger_workflow_for_user(user, wf_id, data, trigger_source="UI")


@app.route('/api/workflows/runs', methods=['GET'])
def list_workflow_runs():
    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=False)
    if err_resp:
        return err_resp
    wf_id = request.args.get('workflow_id')
    q = WorkflowRun.query
    if wf_id and str(wf_id).isdigit():
        q = q.filter_by(workflow_id=int(wf_id))
    if not is_current_user_admin():
        q = q.filter_by(triggered_by=user.username)
    runs = q.order_by(WorkflowRun.started_at.desc()).limit(50).all()
    return jsonify([_serialize_workflow_run(r, include_output=False) for r in runs])


@app.route('/api/workflows/runs/<run_uid>', methods=['GET'])
def get_workflow_run_detail(run_uid):
    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=False)
    if err_resp:
        return err_resp
    run_rec = WorkflowRun.query.filter_by(run_uid=run_uid).first()
    if not run_rec:
        return jsonify({"error": "Workflow run not found."}), 404
    return jsonify(_serialize_workflow_run(run_rec, include_output=True))


@app.route('/api/workflows/runs/<run_uid>/download', methods=['GET'])
def download_workflow_run_artefact(run_uid):
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    run_rec = WorkflowRun.query.filter_by(run_uid=run_uid).first()
    if not run_rec:
        return jsonify({"error": "Workflow run not found."}), 404

    ctx = json.loads(run_rec.context_json or "{}")
    rel_path = ctx.get("saved_path") or ctx.get("current_file_rel") or ""
    user_dir = get_user_dir(run_rec.triggered_by or user.username)
    if rel_path:
        abs_path = os.path.join(user_dir, rel_path)
        if os.path.isfile(abs_path):
            return send_file(abs_path, as_attachment=True, download_name=os.path.basename(abs_path))

    # Fallback to inline output_text if file not on disk
    out_text = ctx.get("output_text") or ""
    fname = ctx.get("filename") or f"{run_rec.run_uid}.txt"
    return send_file(
        io.BytesIO(out_text.encode("utf-8")),
        as_attachment=True,
        download_name=fname,
        mimetype="text/plain"
    )


@app.route('/api/workflows/outbox', methods=['GET'])
def get_workflow_outbox():
    from workflow_engine import OUTBOX_MESSAGES
    user, err_resp = authenticate_api_or_session(required_features=['Workflow Manager'], require_write=False)
    if err_resp:
        return err_resp
    return jsonify(OUTBOX_MESSAGES[:40])


# ===========================================================================
# HUMAN DOCUMENT REVIEW & APPROVAL ENDPOINTS (/review.html & /api/review/<token>)
# ===========================================================================

@app.route('/review.html')
def serve_review_page():
    return app.send_static_file('review.html')


@app.route('/api/review/<token>', methods=['GET'])
def get_review_document(token):
    run_rec = WorkflowRun.query.filter_by(review_token=token).first()
    if not run_rec:
        return jsonify({"error": "Invalid or expired document review link."}), 404

    ctx = json.loads(run_rec.context_json or "{}")
    logs = json.loads(run_rec.logs_json or "[]")
    user_dir = get_user_dir(run_rec.triggered_by or "admin")
    produced = ctx.get("produced_files") or []
    if not produced:
        single_rel = ctx.get("saved_path") or ctx.get("current_file_rel") or ""
        if single_rel:
            produced = [single_rel]

    file_statuses = ctx.get("review_file_statuses") or {}
    files_payload = []
    for rel_p in produced:
        abs_p = os.path.join(user_dir, rel_p)
        content_txt = ""
        if os.path.isfile(abs_p):
            try:
                content_txt = read_any_file(abs_p)
            except Exception:
                try:
                    with open(abs_p, "r", encoding="utf-8", errors="ignore") as f:
                        content_txt = f.read()
                except Exception:
                    content_txt = ""
        default_status = "Approved" if (run_rec.status == "Completed" and not file_statuses) else "Pending"
        files_payload.append({
            "path": rel_p,
            "name": os.path.basename(rel_p),
            "content": content_txt,
            "status": file_statuses.get(rel_p) or default_status,
            "download_url": f"/api/review/{token}/download?file={rel_p}"
        })

    if not files_payload and (ctx.get("output_text") or ""):
        files_payload.append({
            "path": "",
            "name": ctx.get("filename") or "Generated_Document.html",
            "content": ctx.get("output_text") or "",
            "status": "Approved" if run_rec.status == "Completed" else "Pending",
            "download_url": f"/api/review/{token}/download"
        })

    return jsonify({
        "run_uid": run_rec.run_uid,
        "workflow_name": run_rec.workflow_name,
        "status": run_rec.status,
        "triggered_by": run_rec.triggered_by,
        "filename": ctx.get("filename") or (files_payload[0]["name"] if files_payload else "Generated_Document.docx"),
        "artefact_name": ctx.get("artefact_name") or "Document",
        "output_ext": ctx.get("output_ext") or "docx",
        "output_text": (files_payload[0]["content"] if files_payload else (ctx.get("output_text") or "")),
        "saved_path": ctx.get("saved_path") or ctx.get("current_file_rel") or "",
        "approved_folder": ctx.get("approved_folder") or "approved_documents",
        "doc_revision_count": ctx.get("doc_revision_count") or 0,
        "review_decision": ctx.get("review_decision") or "",
        "review_comments": ctx.get("review_comments") or "",
        "download_url": f"/api/review/{token}/download",
        "files": files_payload,
        "logs": logs
    })


@app.route('/api/review/<token>/download', methods=['GET'])
def download_review_document(token):
    run_rec = WorkflowRun.query.filter_by(review_token=token).first()
    if not run_rec:
        return jsonify({"error": "Invalid review token."}), 404

    ctx = json.loads(run_rec.context_json or "{}")
    req_file = (request.args.get('file') or '').strip()
    rel_path = req_file or ctx.get("saved_path") or ctx.get("current_file_rel") or ""
    user_dir = get_user_dir(run_rec.triggered_by or "admin")
    if rel_path:
        abs_path = safe_join(user_dir, rel_path.lstrip('/'))
        if abs_path and _is_within_dir(user_dir, abs_path) and os.path.isfile(abs_path):
            return send_file(abs_path, as_attachment=True, download_name=os.path.basename(abs_path))

    out_text = ctx.get("output_text") or ""
    fname = ctx.get("filename") or "Review_Document.html"
    return send_file(
        io.BytesIO(out_text.encode("utf-8")),
        as_attachment=True,
        download_name=fname,
        mimetype="text/html"
    )


@app.route('/api/review/<token>/decision', methods=['POST'])
def submit_review_decision(token):
    """Handle reviewer approval or rejection (with comments + attached documents)
    and automatically resume the paused workflow."""
    from workflow_engine import execute_workflow_run

    run_rec = WorkflowRun.query.filter_by(review_token=token).first()
    if not run_rec:
        return jsonify({"error": "Invalid or expired review token."}), 404

    wf = db.session.get(WorkflowDefinition, run_rec.workflow_id) if run_rec.workflow_id else None
    if not wf:
        wf = WorkflowDefinition.query.filter_by(name=run_rec.workflow_name).first()
    if not wf:
        return jsonify({"error": "Associated workflow definition no longer exists."}), 404

    if request.content_type and 'multipart/form-data' in request.content_type.lower():
        decision = (request.form.get('decision') or '').strip().lower()
        comments = (request.form.get('comments') or '').strip()
        target_folder = (request.form.get('target_folder') or '').strip()
        defer_resume = str(request.form.get('defer_resume') or '').lower() in ('1', 'true', 'yes')
        raw_selected = request.form.get('selected_files') or '[]'
        try:
            selected_files = json.loads(raw_selected) if isinstance(raw_selected, str) else []
        except Exception:
            selected_files = []
        uploaded_files = request.files.getlist('attachments')
    else:
        data = request.get_json(silent=True) or {}
        decision = (data.get('decision') or '').strip().lower()
        comments = (data.get('comments') or '').strip()
        target_folder = (data.get('target_folder') or '').strip()
        defer_resume = bool(data.get('defer_resume', False))
        selected_files = data.get('selected_files') or []
        uploaded_files = []

    if decision not in ('approved', 'approve', 'rejected', 'reject', 'revise'):
        return jsonify({"error": "Decision must be 'approved' or 'rejected'."}), 400

    norm_decision = 'approved' if decision in ('approved', 'approve') else 'rejected'

    ctx = json.loads(run_rec.context_json or "{}")
    user_dir = get_user_dir(run_rec.triggered_by or "admin")

    # Process any attached files uploaded by the reviewer
    attachment_records = []
    if uploaded_files:
        att_dir = os.path.join(user_dir, "workflow_workspace", run_rec.run_uid, "review_attachments")
        os.makedirs(att_dir, exist_ok=True)
        for uf in uploaded_files:
            if not uf or not uf.filename:
                continue
            raw_b = uf.read()
            fn = os.path.basename(uf.filename)
            att_abs = os.path.join(att_dir, fn)
            with open(att_abs, "wb") as f:
                f.write(raw_b)
            parsed_text = process_file_bytes(raw_b, fn, depth=0, extracted_images=[])
            attachment_records.append({
                "name": fn,
                "path": os.path.relpath(att_abs, user_dir).replace("\\", "/"),
                "content": parsed_text or raw_b.decode("utf-8", errors="ignore")
            })

    ctx["review_decision"] = norm_decision
    ctx["review_comments"] = comments
    ctx["review_attachments"] = attachment_records
    if isinstance(selected_files, list) and selected_files:
        ctx["selected_review_files"] = [str(s) for s in selected_files if s]
    else:
        ctx["selected_review_files"] = []

    statuses = ctx.get("review_file_statuses") or {}
    file_comments = ctx.get("review_file_comments") or {}
    if ctx["selected_review_files"]:
        for s in ctx["selected_review_files"]:
            statuses[s] = "Approved" if norm_decision == "approved" else "Needs Revision"
            if norm_decision == "rejected" and comments:
                file_comments[s] = comments
        ctx["review_file_statuses"] = statuses
        ctx["review_file_comments"] = file_comments

    if target_folder:
        ctx.setdefault("overrides", {})["target_folder"] = target_folder

    produced_list = ctx.get("produced_files") or []
    remaining_unapproved = [p for p in produced_list if statuses.get(p) != "Approved"]

    if defer_resume:
        pending_count = sum(1 for p in produced_list if statuses.get(p) not in ("Approved", "Needs Revision"))
        all_reviewed = (pending_count == 0) if produced_list else True
        run_rec.context_json = json.dumps(ctx)
        run_rec.status = "WaitingApproval"
        db.session.commit()
        return jsonify({
            "status": "success",
            "decision": norm_decision,
            "deferred": True,
            "all_reviewed": all_reviewed,
            "pending_count": pending_count,
            "run": _serialize_workflow_run(run_rec, include_output=True)
        })

    # Check if partial approval on a multi-file run: store selected files now, keep WaitingApproval for remaining files
    if norm_decision == "approved" and len(produced_list) > 1 and remaining_unapproved:
        dest_folder_rel = target_folder or ctx.get("approved_folder") or "approved_documents"
        try:
            dest_dir = get_secure_path(run_rec.triggered_by or "admin", dest_folder_rel.strip("/"))
        except Exception:
            dest_dir = os.path.join(user_dir, "approved_documents")
        os.makedirs(dest_dir, exist_ok=True)
        stored_rels = []
        for rel_item in (ctx["selected_review_files"] or []):
            src_abs = os.path.join(user_dir, rel_item)
            dest_abs = os.path.join(dest_dir, os.path.basename(rel_item))
            if os.path.isfile(src_abs) and os.path.abspath(src_abs) != os.path.abspath(dest_abs):
                shutil.copy2(src_abs, dest_abs)
            stored_rels.append(os.path.relpath(dest_abs, user_dir).replace("\\", "/"))
        if stored_rels:
            ctx["saved_path"] = stored_rels[-1]
        logs = json.loads(run_rec.logs_json or "[]")
        logs.append({
            "node_id": run_rec.current_node_id or "node_human_review",
            "node_label": "Human Document Review",
            "status": "WaitingApproval",
            "details": f"Approved & stored {len(stored_rels)} selected file(s) to '{dest_folder_rel}/'. {len(remaining_unapproved)} file(s) still pending review."
        })
        run_rec.logs_json = json.dumps(logs)
        run_rec.context_json = json.dumps(ctx)
        run_rec.status = "WaitingApproval"
        db.session.commit()
        return jsonify({
            "status": "success",
            "decision": norm_decision,
            "partial": True,
            "remaining_count": len(remaining_unapproved),
            "run": _serialize_workflow_run(run_rec, include_output=True)
        })

    # If all files are now approved, ensure move_file processes all produced_files
    if norm_decision == "approved" and produced_list and not remaining_unapproved:
        ctx["selected_review_files"] = produced_list

    ctx["review_decision_ready"] = True
    run_rec.context_json = json.dumps(ctx)
    run_rec.status = "Running"
    db.session.commit()

    wf_config = json.loads(wf.config_json or "{}")
    resume_node = run_rec.current_node_id or "node_human_review"
    data = request.get_json(silent=True) or {}
    if data.get("async_run"):
        initial_payload = _serialize_workflow_run(run_rec, include_output=True)

        def _bg_resume_worker(target_uid, cfg_dict, start_node):
            with app.app_context():
                try:
                    rec = WorkflowRun.query.filter_by(run_uid=target_uid).first()
                    if not rec:
                        return
                    hlp = _get_workflow_helpers()
                    execute_workflow_run(app, db, rec, cfg_dict, hlp, resume_from_node_id=start_node, visual_pacing=True)
                except Exception as bg_err:
                    print(f"[Workflow Resume Background Error] {bg_err}")

        t = threading.Thread(target=_bg_resume_worker, args=(run_rec.run_uid, wf_config, resume_node), daemon=True)
        t.start()
        return jsonify({
            "status": "success",
            "async": True,
            "decision": final_decision,
            "run": initial_payload
        })

    g._workflow_run_user = run_rec.triggered_by or "admin"
    helpers = _get_workflow_helpers()
    run_rec = execute_workflow_run(app, db, run_rec, wf_config, helpers, resume_from_node_id=resume_node)

    return jsonify({
        "status": "success",
        "decision": norm_decision,
        "run": _serialize_workflow_run(run_rec, include_output=True)
    })


@app.route('/api/review/<token>/resume', methods=['POST'])
def resume_review_workflow(token):
    """Submit the final aggregated review decision (after reviewing artefacts) and resume the workflow."""
    from workflow_engine import execute_workflow_run

    run_rec = WorkflowRun.query.filter_by(review_token=token).first()
    if not run_rec:
        return jsonify({"error": "Invalid or expired review token."}), 404

    wf = db.session.get(WorkflowDefinition, run_rec.workflow_id) if run_rec.workflow_id else None
    if not wf:
        wf = WorkflowDefinition.query.filter_by(name=run_rec.workflow_name).first()
    if not wf:
        return jsonify({"error": "Associated workflow definition no longer exists."}), 404

    ctx = json.loads(run_rec.context_json or "{}")
    produced_list = ctx.get("produced_files") or ([ctx.get("current_file_rel")] if ctx.get("current_file_rel") else [])
    statuses = ctx.get("review_file_statuses") or {}

    needs_revision = [p for p in produced_list if statuses.get(p) == "Needs Revision"]
    approved_files = [p for p in produced_list if statuses.get(p) == "Approved"]
    ctx["approved_review_files"] = approved_files
    ctx["needs_revision_files"] = needs_revision
    if needs_revision:
        final_decision = "rejected"
        ctx["review_skipped"] = False
        ctx["selected_review_files"] = needs_revision
    elif approved_files:
        final_decision = "approved"
        ctx["review_skipped"] = False
        ctx["selected_review_files"] = approved_files
    else:
        final_decision = "approved"
        ctx["review_skipped"] = True
        ctx["selected_review_files"] = []

    ctx["review_decision"] = final_decision
    ctx["review_decision_ready"] = True
    run_rec.context_json = json.dumps(ctx)
    run_rec.status = "Running"
    db.session.commit()

    wf_config = json.loads(wf.config_json or "{}")
    resume_node = run_rec.current_node_id or "node_human_review"
    data = request.get_json(silent=True) or {}
    if data.get("async_run"):
        initial_payload = _serialize_workflow_run(run_rec, include_output=True)

        def _bg_resume_worker(target_uid, cfg_dict, start_node):
            with app.app_context():
                try:
                    rec = WorkflowRun.query.filter_by(run_uid=target_uid).first()
                    if not rec:
                        return
                    hlp = _get_workflow_helpers()
                    execute_workflow_run(app, db, rec, cfg_dict, hlp, resume_from_node_id=start_node, visual_pacing=True)
                except Exception as bg_err:
                    print(f"[Workflow Resume Background Error] {bg_err}")

        t = threading.Thread(target=_bg_resume_worker, args=(run_rec.run_uid, wf_config, resume_node), daemon=True)
        t.start()
        return jsonify({
            "status": "success",
            "async": True,
            "decision": final_decision,
            "run": initial_payload
        })

    g._workflow_run_user = run_rec.triggered_by or "admin"
    helpers = _get_workflow_helpers()
    run_rec = execute_workflow_run(app, db, run_rec, wf_config, helpers, resume_from_node_id=resume_node)

    return jsonify({
        "status": "success",
        "decision": final_decision,
        "run": _serialize_workflow_run(run_rec, include_output=True)
    })


# ---------------------------------------------------------------------------
# Knowledge Base (SQLite RAG) Endpoints
# ---------------------------------------------------------------------------

def _ensure_default_rag_collections():
    import rag_engine
    rag_engine.init_rag_db()
    rag_engine.reconcile_collection_paths(os.path.abspath("."))
    rag_engine.ensure_common_kb_collection()

    tafj_dir = os.path.abspath(os.path.join("static", "templates", "temenos_documentation_tafj"))
    if os.path.isdir(tafj_dir):
        rag_engine.ensure_collection(
            name="TAFJ Technical Documentation",
            scope="global",
            owner="*",
            folder_path=tafj_dir,
            description="Shared Temenos TAFJ & jBASE technical reference PDFs",
            slug="global:tafj_documentation",
        )

    # Auto-register Global Knowledge Base root or subfolders if they exist on disk
    gkb_root = os.path.abspath("global_knowledge_base")
    if os.path.isdir(gkb_root):
        has_root_files = any(
            os.path.isfile(os.path.join(gkb_root, f)) and not f.startswith(".")
            for f in os.listdir(gkb_root)
        )
        sub_dirs = [
            d for d in sorted(os.listdir(gkb_root))
            if os.path.isdir(os.path.join(gkb_root, d)) and not d.startswith(".")
        ]
        if has_root_files or not sub_dirs:
            rag_engine.ensure_collection(
                name="Global Knowledge Base",
                scope="global",
                owner="*",
                folder_path=gkb_root,
                description="Explorer folder: /global_knowledge_base/",
            )
        for sub in sub_dirs:
            sub_abs = os.path.join(gkb_root, sub)
            rag_engine.ensure_collection(
                name=sub,
                scope="global",
                owner="*",
                folder_path=sub_abs,
                description=f"Explorer folder: /global_knowledge_base/{sub}/",
            )

    # Auto-register Personal Knowledge Base folders under server_documents/<user>/knowledge_base
    if os.path.isdir(BASE_USER_DIR):
        for uname in sorted(os.listdir(BASE_USER_DIR)):
            if uname.startswith("."):
                continue
            kb_dir = os.path.join(os.path.abspath(BASE_USER_DIR), uname, "knowledge_base")
            if os.path.isdir(kb_dir):
                rag_engine.ensure_collection(
                    name="Personal Knowledge Base",
                    scope="user",
                    owner=uname,
                    folder_path=kb_dir,
                    description=f"Explorer folder: /{uname}/knowledge_base/",
                )


def _get_rag_collection_folder(scope, username, name):
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (name or "general").strip().lower()).strip("_") or "general"
    if scope == "global":
        return os.path.abspath(os.path.join("global_knowledge_base", clean))
    return get_secure_path(username, f"knowledge_base/{clean}")


@app.route('/api/rag/collections', methods=['GET'])
def api_rag_list_collections():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    _ensure_default_rag_collections()
    cols = rag_engine.list_collections(username=user.username, include_global=True)
    return jsonify({
        "status": "success",
        "collections": cols,
        "supported_extensions": sorted(rag_engine.SUPPORTED_RAG_EXTENSIONS),
    })


@app.route('/api/rag/collections', methods=['POST'])
def api_rag_create_collection():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Collection name is required."}), 400
    scope = (data.get("scope") or "user").strip().lower()
    if scope not in ("user", "global"):
        return jsonify({"error": "Scope must be 'user' or 'global'."}), 400
    if scope == "global" and not is_current_user_admin():
        return jsonify({"error": "Admin privileges required to create Global Knowledge Bases."}), 403

    description = (data.get("description") or "").strip()
    custom_folder = (data.get("folder_path") or "").strip()
    if custom_folder and scope == "global" and is_current_user_admin():
        folder_path = os.path.abspath(custom_folder)
    elif custom_folder and scope == "user":
        try:
            folder_path = get_secure_path(user.username, custom_folder.lstrip("/"))
        except PermissionError as pe:
            return jsonify({"error": str(pe)}), 403
    else:
        folder_path = _get_rag_collection_folder(scope, user.username, name)

    col = rag_engine.ensure_collection(
        name=name,
        scope=scope,
        owner=user.username,
        folder_path=folder_path,
        description=description,
    )
    sync_summary = None
    if data.get("auto_sync", True):
        sync_summary = rag_engine.sync_collection(col["slug"], file_reader_fn=read_any_file_with_images)
        col = rag_engine.get_collection_by_slug(col["slug"]) or col

    log_audit(user.username, "RAG Collection Created", f"{scope}:{name} ({col['slug']})")
    return jsonify({"status": "success", "collection": col, "sync": sync_summary})


@app.route('/api/rag/collections/<path:slug>/upload', methods=['POST'])
def api_rag_upload_files(slug):
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    col = rag_engine.get_collection_by_slug(slug)
    if not col:
        return jsonify({"error": f"Collection '{slug}' not found."}), 404
    if col["scope"] == "global" and not is_current_user_admin():
        return jsonify({"error": "Admin privileges required to upload to a Global Knowledge Base."}), 403
    if col["scope"] == "user" and col["owner"] != user.username and not is_current_user_admin():
        return jsonify({"error": "Access denied."}), 403

    uploaded = request.files.getlist("files") or request.files.getlist("file")
    if not uploaded:
        return jsonify({"error": "No files provided."}), 400

    os.makedirs(col["folder_path"], exist_ok=True)
    saved_names = []
    for f in uploaded:
        raw_fname = os.path.basename((f.filename or "").replace("\\", "/"))
        if not raw_fname or raw_fname in (".", "..") or "\x00" in raw_fname:
            continue
        dest = safe_join(col["folder_path"], raw_fname)
        if not dest or not _is_within_dir(col["folder_path"], dest):
            continue
        f.save(dest)
        saved_names.append(raw_fname)

    if not saved_names:
        return jsonify({"error": "No valid files were uploaded."}), 400

    sync_summary = rag_engine.sync_collection(slug, file_reader_fn=read_any_file_with_images)
    log_audit(user.username, "RAG Upload & Index", f"{slug}: uploaded {', '.join(saved_names[:5])}")
    return jsonify({"status": "success", "uploaded": saved_names, "sync": sync_summary})


@app.route('/api/rag/collections/<path:slug>/sync', methods=['POST'])
def api_rag_sync_collection(slug):
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    col = rag_engine.get_collection_by_slug(slug)
    if not col:
        return jsonify({"error": f"Collection '{slug}' not found."}), 404
    if col["scope"] == "global" and not is_current_user_admin():
        return jsonify({"error": "Admin privileges required to re-index a Global Knowledge Base."}), 403
    if col["scope"] == "user" and col["owner"] != user.username and not is_current_user_admin():
        return jsonify({"error": "Access denied."}), 403

    sync_summary = rag_engine.sync_collection(slug, file_reader_fn=read_any_file_with_images)
    log_audit(user.username, "RAG Re-index", f"{slug}: {sync_summary.get('indexed', 0)} indexed, {sync_summary.get('deleted', 0)} deleted")
    return jsonify({"status": "success", "sync": sync_summary})


@app.route('/api/rag/collections/<path:slug>/documents', methods=['GET'])
def api_rag_list_documents(slug):
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    col = rag_engine.get_collection_by_slug(slug)
    if not col:
        return jsonify({"error": f"Collection '{slug}' not found."}), 404
    if col["scope"] == "user" and col["owner"] != user.username and not is_current_user_admin():
        return jsonify({"error": "Access denied."}), 403
    docs = rag_engine.list_collection_documents(slug)
    return jsonify({"status": "success", "collection": col, "documents": docs})


@app.route('/api/rag/collections/<path:slug>', methods=['DELETE'])
def api_rag_delete_collection(slug):
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    col = rag_engine.get_collection_by_slug(slug)
    if not col:
        return jsonify({"error": f"Collection '{slug}' not found."}), 404
    if col["scope"] == "global" and not is_current_user_admin():
        return jsonify({"error": "Admin privileges required to delete a Global Knowledge Base."}), 403
    if col["scope"] == "user" and col["owner"] != user.username and not is_current_user_admin():
        return jsonify({"error": "Access denied."}), 403
    rag_engine.delete_collection(slug)
    log_audit(user.username, "RAG Collection Deleted", slug)
    return jsonify({"status": "success"})


@app.route('/api/rag/sync_folder', methods=['POST'])
def api_rag_sync_folder():
    """Index or re-index a folder from File Explorer (knowledge_base or global_knowledge_base)."""
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    data = request.get_json(silent=True) or {}
    rel_path = (data.get("path") or "").strip("/")
    if not rel_path:
        return jsonify({"error": "Folder path is required."}), 400
    is_admin = is_current_user_admin()
    parts = [p for p in rel_path.split("/") if p]

    if rel_path == "global_knowledge_base" or rel_path.startswith("global_knowledge_base/"):
        if not is_admin:
            return jsonify({"error": "Admin privileges required to index Global Knowledge Base folders."}), 403
        col_name = parts[1] if len(parts) >= 2 else "Global Knowledge Base"
        scope = "global"
        owner = "*"
        folder_abs = get_secure_path(user.username, rel_path)
    elif len(parts) >= 2 and parts[1] == "knowledge_base":
        target_user = parts[0]
        if target_user != user.username and not is_admin:
            return jsonify({"error": "Access denied."}), 403
        col_name = parts[2] if len(parts) >= 3 else "Personal Knowledge Base"
        scope = "user"
        owner = target_user
        folder_abs = get_secure_path(target_user, rel_path)
    else:
        return jsonify({"error": "Only knowledge_base or global_knowledge_base folders can be indexed here."}), 400

    col = rag_engine.ensure_collection(col_name, scope, owner, folder_abs, f"Explorer folder: /{rel_path}/")
    sync_summary = rag_engine.sync_collection(col["slug"], file_reader_fn=read_any_file_with_images)
    log_audit(user.username, "RAG Folder Sync", f"/{rel_path}/ -> {sync_summary.get('indexed', 0)} indexed")
    return jsonify({"status": "success", "collection": col, "sync": sync_summary})


@app.route('/api/rag/search', methods=['POST'])
def api_rag_search():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    data = request.get_json(silent=True) or {}
    collections = data.get("collections") or []
    query = (data.get("query") or "").strip()
    top_k = int(data.get("top_k") or 8)
    if not query:
        return jsonify({"error": "Query is required."}), 400
    hits = rag_engine.search_collections(
        collections,
        query,
        top_k=top_k,
        username=user.username,
        is_admin=is_current_user_admin(),
    )
    return jsonify({"status": "success", "hits": hits})


@app.route('/api/rag/common/versions', methods=['GET'])
def api_rag_common_versions():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    col = rag_engine.ensure_common_kb_collection()
    versions = rag_engine.list_common_kb_versions()
    return jsonify({"status": "success", "collection": col, "versions": versions})


@app.route('/api/rag/common/upload', methods=['POST'])
def api_rag_common_upload():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    if 'file' not in request.files:
        return jsonify({"error": "No file provided."}), 400
    f = request.files['file']
    raw_fname = os.path.basename((f.filename or '').replace('\\', '/')).strip()
    if not raw_fname:
        return jsonify({"error": "Invalid filename."}), 400
    force_new_version = str(request.form.get('force_new_version', '')).lower() in ('1', 'true', 'yes')
    confirm_overlap = str(request.form.get('confirm_overlap', '')).lower() in ('1', 'true', 'yes')
    notes = (request.form.get('notes') or '').strip()

    code, res_obj = rag_engine.upload_to_common_kb(
        filename=raw_fname,
        file_bytes=f.read(),
        uploaded_by=user.username,
        file_reader_fn=read_any_file_with_images,
        force_new_version=force_new_version,
        confirm_overlap=confirm_overlap,
        notes=notes,
    )
    if code == 200:
        log_audit(user.username, "Common KB Upload", f"{raw_fname} (v{res_obj.get('version')})")
    return jsonify(res_obj), code


@app.route('/api/rag/common/rollback', methods=['POST'])
def api_rag_common_rollback():
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return err_resp
    import rag_engine
    data = request.get_json(silent=True) or {}
    version_id = data.get("version_id")
    if not version_id:
        return jsonify({"error": "version_id is required."}), 400
    try:
        res = rag_engine.rollback_common_kb_version(
            version_id=int(version_id),
            actor_username=user.username,
            file_reader_fn=read_any_file_with_images,
        )
        log_audit(user.username, "Common KB Rollback", f"version_id={version_id}")
        return jsonify(res)
    except FileNotFoundError as fnf:
        return jsonify({"error": str(fnf)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400


# ---------------------------------------------------------------------------
# System Administration: RAG Indexing Monitor, Control, Repair & Backups
# ---------------------------------------------------------------------------

def _require_rag_admin(require_write=False):
    user, err_resp = authenticate_api_or_session()
    if err_resp:
        return None, err_resp
    if not is_current_user_admin() and not has_feature_access('RAG Indexing', require_write=require_write):
        return None, (jsonify({"error": "Forbidden: Insufficient permissions for RAG Indexing"}), 403)
    return user, None


@app.route('/api/admin/rag/status', methods=['GET'])
def api_admin_rag_status():
    user, err_resp = _require_rag_admin(require_write=False)
    if err_resp:
        return err_resp
    import rag_engine
    _ensure_default_rag_collections()
    return jsonify({
        "status": "success",
        "indexing": rag_engine.index_manager.get_status(),
        "stats": rag_engine.get_index_stats(),
    })


@app.route('/api/admin/rag/control', methods=['POST'])
def api_admin_rag_control():
    user, err_resp = _require_rag_admin(require_write=True)
    if err_resp:
        return err_resp
    import rag_engine
    _ensure_default_rag_collections()
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "").strip().lower()

    if action == "start":
        slugs = data.get("slugs") or None
        force = bool(data.get("force", False))
        ok, msg = rag_engine.index_manager.start(
            slugs=slugs,
            file_reader_fn=read_any_file_with_images,
            force_reindex=force,
        )
        if not ok:
            return jsonify({"error": msg}), 409
        log_audit(user.username, "RAG Indexing Started", f"slugs={slugs or 'ALL'}, force={force}")
        return jsonify({"status": "success", "message": msg, "indexing": rag_engine.index_manager.get_status()})
    elif action == "pause":
        ok, msg = rag_engine.index_manager.pause()
        if not ok:
            return jsonify({"error": msg}), 400
        log_audit(user.username, "RAG Indexing Paused", "")
        return jsonify({"status": "success", "message": msg, "indexing": rag_engine.index_manager.get_status()})
    elif action == "resume":
        ok, msg = rag_engine.index_manager.resume()
        if not ok:
            return jsonify({"error": msg}), 400
        log_audit(user.username, "RAG Indexing Resumed", "")
        return jsonify({"status": "success", "message": msg, "indexing": rag_engine.index_manager.get_status()})
    elif action == "stop":
        ok, msg = rag_engine.index_manager.stop()
        if not ok:
            return jsonify({"error": msg}), 400
        log_audit(user.username, "RAG Indexing Stopped", "")
        return jsonify({"status": "success", "message": msg, "indexing": rag_engine.index_manager.get_status()})
    else:
        return jsonify({"error": "Invalid action. Use start, pause, resume, or stop."}), 400


@app.route('/api/admin/rag/threads', methods=['POST'])
def api_admin_rag_threads():
    user, err_resp = _require_rag_admin(require_write=True)
    if err_resp:
        return err_resp
    import rag_engine
    data = request.get_json(silent=True) or {}
    try:
        tc = int(data.get("thread_count", 4))
    except Exception:
        return jsonify({"error": "Invalid thread_count"}), 400
    applied = rag_engine.index_manager.set_thread_count(tc)
    log_audit(user.username, "RAG Indexing Threads Updated", f"thread_count={applied}")
    return jsonify({"status": "success", "thread_count": applied})


@app.route('/api/admin/rag/diagnose', methods=['GET'])
def api_admin_rag_diagnose():
    user, err_resp = _require_rag_admin(require_write=False)
    if err_resp:
        return err_resp
    import rag_engine
    _ensure_default_rag_collections()
    return jsonify({"status": "success", "diagnostics": rag_engine.diagnose_index()})


@app.route('/api/admin/rag/repair', methods=['POST'])
def api_admin_rag_repair():
    user, err_resp = _require_rag_admin(require_write=True)
    if err_resp:
        return err_resp
    import rag_engine
    if rag_engine.index_manager.is_active():
        return jsonify({"error": "Cannot repair index while indexing is active. Stop indexing first."}), 409
    data = request.get_json(silent=True) or {}
    action = (data.get("action") or "full_repair").strip().lower()
    try:
        res = rag_engine.repair_index(action)
        log_audit(user.username, "RAG Index Repair", f"action={action}")
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route('/api/admin/rag/backups', methods=['GET'])
def api_admin_rag_list_backups():
    user, err_resp = _require_rag_admin(require_write=False)
    if err_resp:
        return err_resp
    import rag_engine
    return jsonify({"status": "success", "backups": rag_engine.list_backups()})


@app.route('/api/admin/rag/backups', methods=['POST'])
def api_admin_rag_create_backup():
    user, err_resp = _require_rag_admin(require_write=True)
    if err_resp:
        return err_resp
    import rag_engine
    data = request.get_json(silent=True) or {}
    label = (data.get("label") or "").strip()
    try:
        b = rag_engine.create_backup(label=label)
        log_audit(user.username, "RAG Index Backup Created", b["filename"])
        return jsonify({"status": "success", "backup": b})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/admin/rag/backups/restore', methods=['POST'])
def api_admin_rag_restore_backup():
    user, err_resp = _require_rag_admin(require_write=True)
    if err_resp:
        return err_resp
    import rag_engine
    data = request.get_json(silent=True) or {}
    filename = (data.get("filename") or "").strip()
    try:
        res = rag_engine.restore_backup(filename)
        log_audit(user.username, "RAG Index Restored", filename)
        return jsonify(res)
    except RuntimeError as re_err:
        return jsonify({"error": str(re_err)}), 409
    except FileNotFoundError as fnf:
        return jsonify({"error": str(fnf)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route('/api/admin/rag/backups/<path:filename>', methods=['DELETE'])
def api_admin_rag_delete_backup(filename):
    user, err_resp = _require_rag_admin(require_write=True)
    if err_resp:
        return err_resp
    import rag_engine
    try:
        res = rag_engine.delete_backup(filename)
        log_audit(user.username, "RAG Index Backup Deleted", filename)
        return jsonify(res)
    except FileNotFoundError as fnf:
        return jsonify({"error": str(fnf)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route('/api/admin/rag/backups/<path:filename>/download', methods=['GET'])
def api_admin_rag_download_backup(filename):
    user, err_resp = _require_rag_admin(require_write=False)
    if err_resp:
        return err_resp
    import rag_engine
    try:
        full = rag_engine._safe_backup_path(filename)
        if not os.path.isfile(full):
            return jsonify({"error": "Backup not found."}), 404
        return send_file(full, as_attachment=True, download_name=os.path.basename(full))
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route('/')
def index(): return app.send_static_file('index.html')

if __name__ == '__main__': app.run(debug=True, host='0.0.0.0', port=8080)
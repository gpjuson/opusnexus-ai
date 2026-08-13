import os
import shutil
import zipfile
import io
import xml.etree.ElementTree as ET
from flask import Flask, request, jsonify, send_file, session
from werkzeug.security import check_password_hash
from flask_sqlalchemy import SQLAlchemy
import vertexai
from vertexai.generative_models import GenerativeModel
import google.cloud.dlp_v2
from werkzeug.utils import safe_join
from datetime import datetime, timedelta
import re
import json
import uuid
import glob
import smtplib
from email.message import EmailMessage
from itsdangerous import URLSafeTimedSerializer
from itsdangerous.exc import BadSignature, SignatureExpired

import base64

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

app = Flask(__name__, static_folder='static', static_url_path='')
app.secret_key = os.environ.get('SECRET_KEY', 'super_secret_key_change_in_prod')

# --- DATABASE SETUP ---
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///opusnexus.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
db = SQLAlchemy(app)

class Feature(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=True)

class Role(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    features = db.relationship('Feature', secondary='role_features', backref=db.backref('roles', lazy='dynamic'))

class RoleFeatures(db.Model):
    __tablename__ = 'role_features'
    id = db.Column(db.Integer, primary_key=True)
    role_id = db.Column(db.Integer, db.ForeignKey('role.id', ondelete='CASCADE'))
    feature_id = db.Column(db.Integer, db.ForeignKey('feature.id', ondelete='CASCADE'))

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    email = db.Column(db.String(255), nullable=False, default='')
    fullname = db.Column(db.String(255), nullable=False, default='')
    control_panel_position = db.Column(db.String(10), nullable=False, default='right')
    default_model = db.Column(db.String(100), nullable=True)
    default_persona = db.Column(db.String(100), nullable=True)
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

class AuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)
    username = db.Column(db.String(100), nullable=False)
    action = db.Column(db.String(255), nullable=False)
    details = db.Column(db.Text, nullable=True)

class ModelConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    is_default = db.Column(db.Boolean, default=False)
    provider_id = db.Column(db.Integer, db.ForeignKey('ai_provider.id', ondelete='SET NULL'), nullable=True)
    provider = db.relationship('AiProvider', backref=db.backref('models', lazy='dynamic'))

class PersonaConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    system_prompt = db.Column(db.Text, nullable=True)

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

class DlpPatternConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    regex_pattern = db.Column(db.String(255), nullable=False)
    description = db.Column(db.String(255), nullable=True)
    enabled = db.Column(db.Boolean, default=True)
    replacement_string = db.Column(db.String(100), nullable=True)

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
    created_at = db.Column(db.DateTime, default=db.func.current_timestamp())




with app.app_context():
    db.create_all()
    
    # Clean up removed features
    try:
        db.session.execute(db.text("DROP TABLE IF EXISTS saved_profile"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    
    # Alter table if needed to add columns safely (handling existing databases)
    try:
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"))
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN last_login_at TIMESTAMP"))
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN password_changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"))
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN email VARCHAR(255) DEFAULT ''"))
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN fullname VARCHAR(255) DEFAULT ''"))
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN control_panel_position VARCHAR(10) DEFAULT 'right'"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN default_model VARCHAR(100)"))
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN default_persona VARCHAR(100)"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE \"user\" ADD COLUMN failed_login_attempts INTEGER DEFAULT 0"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE global_settings ADD COLUMN max_failed_login_attempts INTEGER DEFAULT 5"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE model_config ADD COLUMN enabled BOOLEAN DEFAULT TRUE"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE persona_config ADD COLUMN enabled BOOLEAN DEFAULT TRUE"))
        db.session.commit()
    except Exception:
        db.session.rollback()
        
    try:
        db.session.execute(db.text("ALTER TABLE persona_config ADD COLUMN system_prompt TEXT"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE dlp_pattern_config ADD COLUMN replacement_string VARCHAR(100)"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE format_config ADD COLUMN template_path VARCHAR(500)"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE format_config ADD COLUMN enable_dlp BOOLEAN DEFAULT FALSE"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE global_settings ADD COLUMN gemini_api_key VARCHAR(255)"))
        db.session.execute(db.text("ALTER TABLE global_settings ADD COLUMN copilot_api_key VARCHAR(255)"))
        db.session.execute(db.text("ALTER TABLE global_settings ADD COLUMN chatgpt_api_key VARCHAR(255)"))
        db.session.execute(db.text("ALTER TABLE global_settings ADD COLUMN chatgpt_org_id VARCHAR(255)"))
        db.session.execute(db.text("ALTER TABLE global_settings ADD COLUMN claude_api_key VARCHAR(255)"))
        db.session.execute(db.text("ALTER TABLE global_settings ADD COLUMN active_ai_provider VARCHAR(50) DEFAULT 'gemini'"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE global_settings ADD COLUMN inactivity_timeout_minutes INTEGER DEFAULT 30"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE model_config ADD COLUMN provider_id INTEGER REFERENCES ai_provider(id)"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE format_config ADD COLUMN default_ai_model VARCHAR(100)"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(db.text("ALTER TABLE format_config ADD COLUMN guardrails TEXT"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Populate default models if empty
    if not ModelConfig.query.first():
        db.session.add(ModelConfig(name="gemini-2.5-flash", enabled=True, is_default=True))
        db.session.add(ModelConfig(name="gemini-1.5-pro", enabled=True))
        db.session.commit()

    # Populate default personas if empty
    if not PersonaConfig.query.first():
        db.session.add(PersonaConfig(name="Temenos Technical Engineer", enabled=True))
        db.session.add(PersonaConfig(name="Temenos Business Engineer", enabled=True))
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

    if not Feature.query.first():
        f_studio = Feature(name='Nexus Studio', description='Access to Nexus Studio (Document & Code Analysis)')
        f_bulk = Feature(name='Bulk Upload', description='Access to Bulk Operations')
        f_explorer = Feature(name='File Explorer', description='Access to File Explorer')
        f_admin = Feature(name='Admin Panel', description='System Administrator Access')
        db.session.add_all([f_studio, f_bulk, f_explorer, f_admin])
        db.session.commit()

    # Dynamic seeding to ensure all refined granular features exist
    features_to_seed = [
        ('Nexus Studio', 'Access to Nexus Studio (Document & Code Analysis)'),
        ('Bulk Upload', 'Access to Bulk Operations'),
        ('File Explorer', 'Access to File Explorer'),
        ('Admin Panel', 'System Administrator Access'),
        ('User Management', 'Access to User Management'),
        ('Role Management', 'Access to Role Management'),
        ('Artefact Types', 'Access to Input & Target Formats'),
        ('Personas', 'Access to Personas'),
        ('AI Models', 'Access to AI Models'),
        ('DLP Patterns', 'Access to DLP Patterns'),
        ('Settings', 'Access to Global Settings'),
        ('Audit Logs', 'Access to Audit Logs')
    ]
    for fname, fdesc in features_to_seed:
        feat = Feature.query.filter_by(name=fname).first()
        if not feat:
            db.session.add(Feature(name=fname, description=fdesc))
    db.session.commit()

    # Populate default roles and admin user
    if not Role.query.first():
        developer_role = Role(name='Developer')
        analyst_role = Role(name='Analyst')
        admin_role = Role(name='Admin')
        db.session.add_all([developer_role, analyst_role, admin_role])
        db.session.commit()
        
        f_studio = Feature.query.filter_by(name='Nexus Studio').first()
        f_bulk = Feature.query.filter_by(name='Bulk Upload').first()
        f_explorer = Feature.query.filter_by(name='File Explorer').first()

        developer_role.features = [f_studio, f_explorer]
        analyst_role.features = [f_studio, f_explorer]
        
        # Admin gets all features
        all_feats = Feature.query.all()
        admin_role.features = all_feats
        db.session.commit()

        # Create default admin user
        from werkzeug.security import generate_password_hash
        admin_user = User(username='admin', password_hash=generate_password_hash('admin'), email='admin@opusnexus.ai', fullname='System Administrator')
        admin_user.roles = [developer_role, analyst_role, admin_role]
        db.session.add(admin_user)
        db.session.commit()
    else:
        # If Admin role already exists, ensure it is assigned all granular features
        admin_role = Role.query.filter_by(name='Admin').first()
        if admin_role:
            all_feats = Feature.query.all()
            admin_role.features = all_feats
            db.session.commit()

        # Ensure the default 'admin' user has fullname and email set
        admin_user = User.query.filter_by(username='admin').first()
        if admin_user:
            if not admin_user.fullname:
                admin_user.fullname = 'System Administrator'
            if not admin_user.email:
                admin_user.email = 'admin@opusnexus.ai'
            db.session.commit()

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
PROJECT_ID = os.environ.get("GCP_PROJECT_ID", _config_props.get("GCP_PROJECT_ID", _config_props.get("PROJECT_ID", "gen-lang-client-0447767674")))
REGION = os.environ.get("GCP_REGION", _config_props.get("GCP_REGION", _config_props.get("REGION", "asia-southeast1")))
DEFAULT_AI_MODEL = os.environ.get("DEFAULT_AI_MODEL", _config_props.get("DEFAULT_AI_MODEL", "gemini-3.6-flash"))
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

def get_user_dir(username):
    user_dir = os.path.join(BASE_USER_DIR, username)
    if not os.path.exists(user_dir):
        os.makedirs(user_dir)
    return user_dir

def get_secure_path(username, rel_path):
    if 'username' not in session and username != 'default_user':
        raise PermissionError("Not authenticated.")
    
    # If the user is an admin, they can access any username directory.
    # Otherwise, they can only access their own.
    is_admin = 'Admin' in session.get('roles', [])
    if not is_admin and session.get('username') != username and username != 'default_user':
        raise PermissionError("Access denied to another user's folder.")
        
    rel_path = rel_path.lstrip('/') 
    
    if rel_path.startswith('static/templates'):
        base_dir = os.path.abspath('static/templates')
        sub_path = rel_path[len('static/templates'):].lstrip('/')
        secure_path = safe_join(base_dir, sub_path)
        if secure_path is None or not secure_path.startswith(base_dir):
            raise PermissionError("Directory traversal attempt detected.")
        return secure_path

    user_dir = get_user_dir(username)
    secure_path = safe_join(user_dir, rel_path)
    if secure_path is None or not secure_path.startswith(user_dir):
        raise PermissionError("Directory traversal attempt detected.")
    return secure_path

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
    dlp_patterns = DlpPatternConfig.query.filter_by(enabled=True).all()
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
        raise Exception(f"Security Interceptor Failed: {e}")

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

@app.route('/api/login', methods=['POST'])
def login():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    user = User.query.filter_by(username=username).first()
    if user:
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
            features = set()
            for role in user.roles:
                for feature in role.features:
                    features.add(feature.name)
            session['features'] = list(features)

            log_audit(username, "Login Successful")
            return jsonify({
                "status": "success", 
                "roles": session['roles'], 
                "features": session['features'],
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
        fullname = user.fullname if user else session.get('fullname', '')
        control_panel_position = user.control_panel_position if user else session.get('control_panel_position', 'right')
        email = user.email if user else ''
        
        settings = GlobalSettings.query.first()
        inactivity_timeout_minutes = settings.inactivity_timeout_minutes if settings else 30
        
        return jsonify({
            "authenticated": True, 
            "username": session['username'], 
            "fullname": fullname,
            "email": email,
            "control_panel_position": control_panel_position,
            "roles": session.get('roles', []), 
            "features": session.get('features', []),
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
    is_admin = 'User Management' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_admin: return jsonify({"error": "Unauthorized"}), 403

    if request.method == 'GET':
        users = User.query.all()
        return jsonify([{
            "id": u.id, "username": u.username, 
            "email": u.email or '', "fullname": u.fullname or '',
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
            "password_changed_at": u.password_changed_at.isoformat() if u.password_changed_at else None,
            "failed_login_attempts": u.failed_login_attempts,
            "roles": [r.id for r in u.roles]
        } for u in users])

    if request.method == 'POST':
        data = request.json
        username = data.get('username')
        password = data.get('password')
        email = data.get('email', '').strip()
        fullname = data.get('fullname', '').strip()
        role_ids = data.get('roles', [])

        if not username or not password:
            return jsonify({"error": "Username and password are required"}), 400
        if not email or not fullname:
            return jsonify({"error": "Full Name and Email Address are mandatory"}), 400
        
        is_valid, msg = check_password_complexity(password)
        if not is_valid: return jsonify({"error": msg}), 400

        from werkzeug.security import generate_password_hash
        user = User(username=username, password_hash=generate_password_hash(password), email=email, fullname=fullname)
        for rid in role_ids:
            role = Role.query.get(rid)
            if role: user.roles.append(role)
        
        db.session.add(user)
        try:
            db.session.commit()
            log_audit(session.get('username'), "Create User", f"Created user {username} ({fullname})")
            return jsonify({"status": "success", "id": user.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

    if request.method == 'PUT':
        data = request.json
        user_id = data.get('id')
        user = User.query.get(user_id)
        if not user: return jsonify({"error": "User not found"}), 404

        username = data.get('username')
        password = data.get('password')
        email = data.get('email')
        fullname = data.get('fullname')
        role_ids = data.get('roles')

        if username: user.username = username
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
def reset_failed_logins():
    is_admin = 'User Management' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_admin: return jsonify({"error": "Unauthorized"}), 403
    
    data = request.json
    user_id = data.get('id')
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
        return jsonify({
            "fullname": user.fullname or '',
            "email": user.email or '',
            "control_panel_position": user.control_panel_position or 'right',
            "default_model": user.default_model or '',
            "default_persona": user.default_persona or ''
        })
    
    if request.method == 'POST':
        data = request.json or {}
        fullname = data.get('fullname', '').strip()
        email = data.get('email', '').strip()
        position = data.get('control_panel_position', 'right')
        
        user.default_model = data.get('default_model')
        user.default_persona = data.get('default_persona')
        
        current_password = data.get('current_password')
        new_password = data.get('new_password')
        
        # Validate mandatory fields
        if not fullname or not email:
            return jsonify({"error": "Full Name and Email Address are mandatory."}), 400
        
        # Save regular fields
        user.fullname = fullname
        user.email = email
        if position in ['left', 'right']:
            user.control_panel_position = position
        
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
        return jsonify([{
            "id": r.id, "name": r.name, "features": [f.id for f in r.features]
        } for r in roles])
    
    if request.method == 'POST':
        data = request.json
        role_id = data.get('id')
        name = data.get('name')
        feature_ids = data.get('features', [])

        if not name: return jsonify({"error": "Name is required"}), 400

        if role_id:
            role = Role.query.get(role_id)
            if not role: return jsonify({"error": "Role not found"}), 404
        else:
            role = Role(name=name)
            db.session.add(role)

        role.name = name
        role.features = []
        for fid in feature_ids:
            feature = Feature.query.get(fid)
            if feature: role.features.append(feature)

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
        if role.name in ['Admin', 'Developer', 'Analyst']: return jsonify({"error": "Cannot delete default roles"}), 400
        
        rolename = role.name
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
    return jsonify([{"id": f.id, "name": f.name, "description": f.description} for f in features])

@app.route('/api/settings', methods=['GET', 'POST'])
def manage_settings():
    is_auth = 'Settings' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_auth: return jsonify({"error": "Unauthorized"}), 403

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

@app.route('/api/audit', methods=['GET', 'DELETE'])
def get_audit_logs():
    is_auth = 'Audit Logs' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_auth: return jsonify({"error": "Unauthorized"}), 403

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
    username = request.args.get('username', 'default_user')
    user_dir = get_user_dir(username)
    used = get_dir_size(user_dir)
    return jsonify({"used": used, "max": MAX_DISK_SPACE_BYTES, "percentage": (used / MAX_DISK_SPACE_BYTES) * 100})

# --- CONFIG ENDPOINT ---
@app.route('/api/config', methods=['GET'])
def get_config():
    try:
        formats = FormatConfig.query.all()
        models = ModelConfig.query.all()
        personas = PersonaConfig.query.all()
        
        active_provider = AiProvider.query.filter_by(is_active=True).first()
        active_provider_id = active_provider.id if active_provider else None

        return jsonify({
            "formats": [
                {
                    "id": f.id,
                    "name": f.name,
                    "enabled": f.enabled,
                    "usage": f.usage,
                    "type": f.type,
                    "filename_regex": f.filename_regex or '',
                    "content_regex": f.content_regex or '',
                    "description": f.description or '',
                    "template_path": f.template_path or '',
                    "enable_dlp": bool(f.enable_dlp),
                    "default_ai_model": f.default_ai_model or '',
                    "guardrails": f.guardrails or ''
                } for f in formats
            ],
            "models": [
                {"id": m.id, "name": m.name, "enabled": m.enabled} 
                for m in models 
                if active_provider_id is None or m.provider_id == active_provider_id
            ],
            "personas": [
                {"id": p.id, "name": p.name, "enabled": p.enabled} for p in personas
            ]
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500



# --- FORMATS CRUD ENDPOINTS ---
@app.route('/api/formats', methods=['GET', 'POST', 'DELETE'])
def manage_formats():
    is_auth = 'Artefact Types' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_auth: return jsonify({"error": "Unauthorized"}), 403

    if request.method == 'GET':
        formats = FormatConfig.query.all()
        return jsonify([
            {
                "id": f.id,
                "name": f.name,
                "enabled": f.enabled,
                "usage": f.usage,
                "type": f.type,
                "filename_regex": f.filename_regex or '',
                "content_regex": f.content_regex or '',
                "description": f.description or '',
                "template_path": f.template_path or '',
                "enable_dlp": bool(f.enable_dlp),
                "default_ai_model": f.default_ai_model or '',
                "guardrails": f.guardrails or ''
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
        fmt.enabled = data.get('enabled', fmt.enabled if format_id else True)
        fmt.usage = data.get('usage', fmt.usage if format_id else 'both')
        fmt.type = data.get('type', fmt.type if format_id else 'code')
        fmt.filename_regex = data.get('filename_regex', fmt.filename_regex if format_id else '')
        fmt.content_regex = data.get('content_regex', fmt.content_regex if format_id else '')
        fmt.description = data.get('description', fmt.description if format_id else '')
        fmt.template_path = data.get('template_path', fmt.template_path if format_id else '')
        fmt.enable_dlp = data.get('enable_dlp', fmt.enable_dlp if format_id else False)
        fmt.default_ai_model = data.get('default_ai_model', fmt.default_ai_model if format_id else '')
        fmt.guardrails = data.get('guardrails', fmt.guardrails if format_id else '')
        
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
    is_auth = 'Admin' in session.get('roles', []) or 'Admin Panel' in session.get('features', []) or 'Artefact Types' in session.get('features', [])
    if not is_auth:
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

# --- AI PROVIDERS CRUD ENDPOINTS ---
@app.route('/api/ai_providers', methods=['GET', 'POST', 'DELETE'])
def manage_ai_providers():
    is_auth = 'Settings' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_auth: return jsonify({"error": "Unauthorized"}), 403

    if request.method == 'GET':
        providers = AiProvider.query.all()
        return jsonify([{
            "id": p.id,
            "name": p.name,
            "provider_type": p.provider_type,
            "api_key": p.api_key or "",
            "org_id": p.org_id or "",
            "base_url": p.base_url or "",
            "is_active": p.is_active
        } for p in providers])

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
        provider.api_key = data.get('api_key', provider.api_key)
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
    is_auth = 'AI Models' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_auth: return jsonify({"error": "Unauthorized"}), 403

    if request.method == 'GET':
        models = ModelConfig.query.all()
        return jsonify([
            {
                "id": m.id, 
                "name": m.name, 
                "enabled": m.enabled,
                "provider_id": m.provider_id,
                "provider_name": m.provider.name if m.provider else None
            } for m in models
        ])
        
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
        model.enabled = data.get('enabled', model.enabled if model_id else True)
        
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

# --- PERSONAS CRUD ENDPOINTS ---
@app.route('/api/personas', methods=['GET', 'POST', 'DELETE'])
def manage_personas():
    is_auth = 'Personas' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_auth: return jsonify({"error": "Unauthorized"}), 403

    if request.method == 'GET':
        personas = PersonaConfig.query.all()
        return jsonify([
            {"id": p.id, "name": p.name, "enabled": p.enabled, "system_prompt": p.system_prompt or ''} for p in personas
        ])
        
    if request.method == 'POST':
        data = request.json or {}
        persona_id = data.get('id')
        is_create = persona_id is None
        if persona_id:
            persona = PersonaConfig.query.get(persona_id)
            if not persona:
                return jsonify({"error": "Persona not found"}), 404
        else:
            persona = PersonaConfig()
            db.session.add(persona)
            
        persona.name = data.get('name', persona.name if persona_id else '')
        persona.enabled = data.get('enabled', persona.enabled if persona_id else True)
        persona.system_prompt = data.get('system_prompt', persona.system_prompt if persona_id else '')
        
        if not persona.name:
            return jsonify({"error": "Name is required"}), 400
            
        try:
            db.session.commit()
            action_str = "Create Persona" if is_create else "Update Persona"
            log_audit(session.get('username'), action_str, f"{action_str}ted persona '{persona.name}'")
            return jsonify({"status": "success", "id": persona.id})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500
            
    if request.method == 'DELETE':
        persona_id = request.args.get('id')
        if not persona_id:
            return jsonify({"error": "ID is required"}), 400
        persona = PersonaConfig.query.get(persona_id)
        if not persona:
            return jsonify({"error": "Persona not found"}), 404
        persona_name = persona.name
        try:
            db.session.delete(persona)
            db.session.commit()
            log_audit(session.get('username'), "Delete Persona", f"Deleted persona '{persona_name}'")
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

# --- DLP PATTERNS CRUD ENDPOINTS ---
@app.route('/api/dlp_patterns', methods=['GET', 'POST', 'DELETE'])
def manage_dlp_patterns():
    is_auth = 'DLP Patterns' in session.get('features', []) or 'Admin Panel' in session.get('features', []) or 'Admin' in session.get('roles', [])
    if not is_auth: return jsonify({"error": "Unauthorized"}), 403

    if request.method == 'GET':
        patterns = DlpPatternConfig.query.all()
        return jsonify([
            {
                "id": p.id,
                "name": p.name,
                "regex_pattern": p.regex_pattern,
                "description": p.description or '',
                "enabled": p.enabled,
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
        pattern.enabled = data.get('enabled', pattern.enabled if pattern_id else True)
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

@app.route('/api/explorer_tree', methods=['GET'])
def explorer_tree():
    """Returns a recursive folder tree for the current user."""
    username = request.args.get('username', 'default_user')
    try:
        user_dir = get_user_dir(username)
        # Check auth
        is_admin = 'Admin' in session.get('roles', [])
        if not is_admin and session.get('username') != username and username != 'default_user':
            return jsonify({"error": "Access denied"}), 403

        def build_tree(dir_path, rel=''):
            tree = []
            try:
                entries = sorted(os.scandir(dir_path), key=lambda e: e.name.lower())
                for entry in entries:
                    if entry.is_dir():
                        child_rel = rel + '/' + entry.name if rel else entry.name
                        tree.append({
                            "name": entry.name,
                            "path": '/' + child_rel + '/',
                            "children": build_tree(entry.path, child_rel)
                        })
            except PermissionError:
                pass
            return tree

        children = build_tree(user_dir)
        static_node = next((c for c in children if c['name'] == 'static'), None)
        static_templates_tree = build_tree(os.path.abspath('static/templates'), 'static/templates')
        
        if static_node:
            templates_node = next((c for c in static_node['children'] if c['name'] == 'templates'), None)
            if not templates_node:
                static_node['children'].append({
                    "name": "templates",
                    "path": "/static/templates/",
                    "children": static_templates_tree
                })
        else:
            children.append({
                "name": "static",
                "path": "/static/",
                "children": [{
                    "name": "templates",
                    "path": "/static/templates/",
                    "children": static_templates_tree
                }]
            })
            children.sort(key=lambda x: x['name'].lower())

        tree = [{"name": "(root)", "path": "/", "children": children}]
        return jsonify({"tree": tree})
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route('/api/explorer', methods=['GET', 'POST'])
def file_explorer():
    username = request.json.get('username', 'default_user') if request.is_json else request.args.get('username', 'default_user')
    
    if request.method == 'GET':
        rel_path = request.args.get('path', '').strip('/')
        
        if rel_path == 'static':
            return jsonify({
                "path": request.args.get('path', ''), 
                "items": [{"name": "templates", "is_dir": True, "size": 0}]
            })
            
        try:
            target_dir = get_secure_path(username, rel_path)
            if not os.path.exists(target_dir):
                return jsonify({"error": "Path does not exist"}), 404
            
            items = []
            for item in os.listdir(target_dir):
                item_path = os.path.join(target_dir, item)
                items.append({"name": item, "is_dir": os.path.isdir(item_path), "size": os.path.getsize(item_path) if not os.path.isdir(item_path) else 0})
                
            if rel_path == '':
                if not any(i['name'] == 'static' for i in items):
                    items.append({"name": "static", "is_dir": True, "size": 0})
                    
            return jsonify({"path": request.args.get('path', ''), "items": items})
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    if request.method == 'POST':
        action = request.json.get('action')
        rel_path = request.json.get('path', '').strip('/')
        
        if rel_path == 'static' or (rel_path.startswith('static/') and not rel_path.startswith('static/templates')):
            return jsonify({"error": "Cannot modify static directory directly. Only static/templates is allowed."}), 403
            
        if action in ['rename', 'move']:
            new_rel = request.json.get('new_path', '').strip('/')
            if new_rel == 'static' or (new_rel.startswith('static/') and not new_rel.startswith('static/templates')):
                return jsonify({"error": "Cannot move to static directory directly. Only static/templates is allowed."}), 403

        try:
            target_path = get_secure_path(username, rel_path)
            if action == 'create_folder':
                os.makedirs(target_path, exist_ok=True)
            elif action == 'delete':
                if os.path.isdir(target_path): shutil.rmtree(target_path)
                else: os.remove(target_path)
            elif action == 'rename' or action == 'move':
                new_rel_path = request.json.get('new_path')
                new_target_path = get_secure_path(username, new_rel_path)
                shutil.move(target_path, new_target_path)
            else:
                return jsonify({"error": "Invalid action"}), 400
            return jsonify({"status": "success"})
        except Exception as e:
            return jsonify({"error": str(e)}), 400

@app.route('/api/explorer_upload', methods=['POST'])
def explorer_upload():
    username = request.form.get('username', 'default_user')
    rel_path = request.form.get('path', '').strip('/')
    
    if rel_path == 'static' or (rel_path.startswith('static/') and not rel_path.startswith('static/templates')):
        return jsonify({"error": "Cannot upload to static directory directly. Only static/templates is allowed."}), 403
        
    if 'file' not in request.files: return jsonify({"error": "No file part"}), 400
    file = request.files['file']
    if file.filename == '': return jsonify({"error": "No selected file"}), 400
    
    try:
        target_dir = get_secure_path(username, rel_path)
        os.makedirs(target_dir, exist_ok=True)
        file_path = os.path.join(target_dir, file.filename)
        file_data = file.read()
        
        if (get_dir_size(get_user_dir(username)) + len(file_data)) > MAX_DISK_SPACE_BYTES:
            return jsonify({"error": "Quota Exceeded. Cannot save file."}), 403
            
        with open(file_path, 'wb') as f:
            f.write(file_data)
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route('/api/explorer_download', methods=['GET'])
def explorer_download():
    username = request.args.get('username', 'default_user')
    rel_path = request.args.get('path', '')
    if not rel_path:
        return jsonify({"error": "Path parameter is required"}), 400
    try:
        secure_path = get_secure_path(username, rel_path)
        if not os.path.exists(secure_path):
            return jsonify({"error": "File does not exist"}), 404
        if os.path.isdir(secure_path):
            return jsonify({"error": "Cannot download directories"}), 400
        return send_file(secure_path, as_attachment=True)
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route('/api/parse_document', methods=['POST'])
def parse_document():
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

def resolve_template_and_filename(action, source_filename=""):
    template_file_path = None
    template_base_name = "Functional Specification Document"

    if action:
        fmt = FormatConfig.query.filter_by(name=action).first()
        if fmt and fmt.template_path:
            path_options = [
                os.path.join(app.root_path, "static", "templates", fmt.template_path),
                os.path.join(app.root_path, "static/templates", fmt.template_path.lstrip("/")),
                os.path.join("static", "templates", fmt.template_path),
                os.path.join("static/templates", fmt.template_path.lstrip("/")),
                fmt.template_path,
                os.path.join(app.root_path, fmt.template_path.lstrip("/"))
            ]
            for opt in path_options:
                if os.path.exists(opt) and os.path.isfile(opt):
                    template_file_path = opt
                    break

    if not template_file_path:
        tmpl_dir = os.path.join(app.root_path, "static", "templates", "temenos_documentation_templates")
        if os.path.exists(tmpl_dir):
            act_lower = (action or "").lower()
            if "brd" in act_lower:
                cand = os.path.join(tmpl_dir, "Product- Business Requirement Document - Template.docx")
            elif "fsd" in act_lower or "functional" in act_lower:
                cand = os.path.join(tmpl_dir, "Functional Specification Document.docx")
            else:
                cand = os.path.join(tmpl_dir, "Functional Specification Document.docx")
            if cand and os.path.exists(cand):
                template_file_path = cand

    if template_file_path:
        base = os.path.basename(template_file_path)
        base_no_ext = re.sub(r'\.(docx|doc|template)$', '', base, flags=re.I)
        base_no_ext = re.sub(r'[\s_\-]*Template$', '', base_no_ext, flags=re.I).strip()
        if base_no_ext:
            template_base_name = base_no_ext
    elif action and action not in ['Review only']:
        template_base_name = action

    req_name = ""
    if source_filename:
        s_base = os.path.basename(source_filename)
        s_base = re.sub(r'\.(docx|pdf|txt|xlsx|csv|html)$', '', s_base, flags=re.I)
        s_base = re.sub(r'^(brd|fsd|req|doc)\s*[-_:]\s*', '', s_base, flags=re.I).strip()
        req_name = s_base

    if not req_name:
        req_name = "General Fees & Charges"

    words = req_name.split()
    formatted_words = []
    for w in words:
        if w == '&':
            formatted_words.append('And')
        elif w.islower() or w.isupper():
            formatted_words.append(w.capitalize())
        else:
            formatted_words.append(w)
    req_title_formatted = " ".join(formatted_words)

    output_filename = f"{template_base_name} - {req_title_formatted}.docx"
    return template_file_path, output_filename, template_base_name, req_title_formatted

def generate_docx_from_html(html_content, action="FSD", source_filename="", username="default_user"):
    try:
        import docx
        from bs4 import BeautifulSoup, NavigableString
    except ImportError:
        raise RuntimeError("python-docx and beautifulsoup4 are required for template DOCX export.")

    template_path, output_filename, template_base_name, req_title = resolve_template_and_filename(action, source_filename)
    
    user_dir = get_user_dir(username)
    out_dir = os.path.join(user_dir, "exports")
    os.makedirs(out_dir, exist_ok=True)
    out_file_path = os.path.join(out_dir, output_filename)

    if template_path and os.path.exists(template_path):
        doc = docx.Document(template_path)
    else:
        doc = docx.Document()

    user_obj = User.query.filter_by(username=username).first()
    author_name = user_obj.fullname if (user_obj and user_obj.fullname) else ((session.get('fullname') if session else None) or username or "System Administrator")
    date_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Update metadata in template tables & paragraphs
    for t in doc.tables:
        for r in t.rows:
            for c in r.cells:
                if '{Author Name}' in c.text:
                    c.text = c.text.replace('{Author Name}', author_name)
                if '{Version Number}' in c.text:
                    c.text = c.text.replace('{Version Number}', '1.0')
                if '{Date document created}' in c.text or '{Date}' in c.text:
                    c.text = c.text.replace('{Date document created}', date_str).replace('{Date}', date_str)
                if 'Client Name(s)' in c.text or 'Client Name:' in c.text:
                    c.text = re.sub(r'Client Name\(s\)\s*:.*', f'Client Name(s): Baiduri Bank', c.text)

    for p in doc.paragraphs[:40]:
        if 'SI xxx' in p.text:
            p.text = p.text.replace('SI xxx', f'SI: {req_title}')
        if 'Enhancement xxx' in p.text:
            p.text = p.text.replace('Enhancement xxx', f'Enhancement: Core {req_title} Parameterisation')
        if 'Client Name:' in p.text:
            p.text = f'Client Name: Baiduri Bank'

    # Clear template placeholder body elements after cover page / TOC so AI preview content replaces them
    if template_path and os.path.exists(template_path):
        body = doc._element.body
        children = list(body)
        cut_idx = None
        for i, child in enumerate(children):
            if child.tag.endswith('p'):
                texts = ''.join(child.itertext())
                if any(kw in texts for kw in ['Document History', '1. Contractual Information', 'Contractual Information', '1. Executive Summary', '1. Introduction', '1. Scope']):
                    cut_idx = i
                    break
        if cut_idx is not None:
            for child in children[cut_idx:]:
                if not child.tag.endswith('sectPr'):
                    body.remove(child)

    soup = BeautifulSoup(html_content, 'html.parser')

    def add_node_to_doc(node, parent_doc):
        if isinstance(node, NavigableString):
            txt = str(node).strip()
            if txt:
                p = parent_doc.add_paragraph(txt, style='Normal')
            return

        tag = node.name.lower() if node.name else ''

        if tag in ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']:
            lvl = int(tag[1])
            style_name = f'Heading {lvl}'
            if style_name not in parent_doc.styles:
                style_name = 'Heading 1'
            p = parent_doc.add_paragraph(style=style_name)
            p.text = node.get_text().strip()
        elif tag == 'p':
            p = parent_doc.add_paragraph(style='Normal')
            for child in node.children:
                if isinstance(child, NavigableString):
                    p.add_run(str(child))
                elif child.name in ['b', 'strong']:
                    p.add_run(child.get_text()).bold = True
                elif child.name in ['i', 'em']:
                    p.add_run(child.get_text()).italic = True
                elif child.name == 'u':
                    p.add_run(child.get_text()).underline = True
                else:
                    p.add_run(child.get_text())
        elif tag in ['ul', 'ol']:
            for li in node.find_all('li', recursive=False):
                style_name = 'List Bullet' if tag == 'ul' else 'List Number'
                if style_name not in parent_doc.styles:
                    style_name = 'List Paragraph'
                p = parent_doc.add_paragraph(style=style_name)
                p.add_run(li.get_text().strip())
        elif tag == 'table':
            rows = node.find_all('tr')
            if rows:
                num_rows = len(rows)
                num_cols = max(len(r.find_all(['td', 'th'])) for r in rows)
                tbl = parent_doc.add_table(rows=num_rows, cols=num_cols)
                if 'Table Grid' in parent_doc.styles:
                    tbl.style = 'Table Grid'
                for r_idx, r in enumerate(rows):
                    cells = r.find_all(['td', 'th'])
                    for c_idx, c in enumerate(cells):
                        if c_idx < num_cols:
                            cell_p = tbl.cell(r_idx, c_idx).paragraphs[0]
                            cell_p.text = c.get_text().strip()
                            if c.name == 'th' or r_idx == 0:
                                for run in cell_p.runs:
                                    run.bold = True
        elif tag in ['div', 'body', 'section', 'article', 'main', 'html']:
            for child in node.children:
                add_node_to_doc(child, parent_doc)

    add_node_to_doc(soup, doc)
    doc.save(out_file_path)
    return out_file_path, output_filename

@app.route('/api/export_docx', methods=['POST'])
def export_docx():
    data = request.json or {}
    html_content = data.get('html_content', '') or data.get('content', '')
    action = data.get('action', 'FSD')
    source_filename = data.get('source_filename', '')
    username = data.get('username', 'default_user')

    if not html_content:
        return jsonify({"error": "No content provided for export."}), 400

    try:
        file_path, filename = generate_docx_from_html(html_content, action, source_filename, username)
        return send_file(file_path, as_attachment=True, download_name=filename)
    except Exception as e:
        print(f"Error exporting DOCX: {e}")
        return jsonify({"error": f"Failed to generate DOCX document: {str(e)}"}), 500


@app.route('/api/convert', methods=['POST'])
def convert_code():
    data = request.json
    username = data.get('username', 'default_user')
    input_file_path = data.get('input_file_path', '')
    output_file_path = data.get('output_file_path', '')
    
    legacy_code = data.get('code', '')
    action = data.get('action', 'L3 Java')
    persona = data.get('persona', 'Temenos Technical Engineer')
    model_choice = data.get('model', 'Auto')
    instructions = data.get('instructions', '')
    template_content = data.get('template_content', '')
    source_references = data.get('source_references', [])
    preprocess_script = data.get('preprocess_script', '')
    postprocess_script = data.get('postprocess_script', '')
    
    # Determine DLP, default AI model, guardrails, and template path if configured
    fmt = FormatConfig.query.filter_by(name=action).first()
    enable_dlp = bool(fmt.enable_dlp) if fmt else False

    # Auto model resolution
    if not model_choice or model_choice.strip().lower() in ['auto', '']:
        if fmt and fmt.default_ai_model and fmt.default_ai_model.strip():
            model_choice = fmt.default_ai_model.strip()
        else:
            model_choice = DEFAULT_AI_MODEL

    # Apply default format guardrails if instructions are empty or append if custom instructions exist
    if fmt and fmt.guardrails and fmt.guardrails.strip():
        fmt_guardrails = fmt.guardrails.strip()
        if not instructions or instructions.strip() == '':
            instructions = fmt_guardrails
        elif fmt_guardrails not in instructions:
            instructions = f"Default Guardrails:\n{fmt_guardrails}\n\nUser Instructions:\n{instructions}"

    if not template_content and fmt and fmt.template_path:
        # Resolve template path relative to static/templates first, then try as is
        path_options = [
            os.path.join(app.root_path, "static", "templates", fmt.template_path),
            os.path.join(app.root_path, "static/templates", fmt.template_path.lstrip("/")),
            os.path.join("static", "templates", fmt.template_path),
            os.path.join("static/templates", fmt.template_path.lstrip("/")),
            fmt.template_path,
            os.path.join(app.root_path, fmt.template_path.lstrip("/"))
        ]
        for opt in path_options:
            if os.path.exists(opt) and os.path.isfile(opt):
                try:
                    template_content = read_any_file(opt)
                    if template_content:
                        break
                except Exception as e:
                    print(f"Failed to read template file {opt}: {e}")

    extracted_images = []
    if input_file_path:
        try:
            legacy_code, imgs = read_any_file_with_images(get_secure_path(username, input_file_path), extracted_images=extracted_images)
        except Exception as e:
            return jsonify({"error": f"Failed to read input document: {str(e)}"}), 400

    # Resolve server file and folder/subfolder references
    server_contents = []
    if source_references:
        for ref in source_references:
            if not ref: continue
            clean_ref = ref.replace('[Server path: ', '').rstrip(']').strip()
            target_path = None
            try:
                target_path = get_secure_path(username, clean_ref)
            except Exception:
                if os.path.exists(clean_ref):
                    target_path = clean_ref
                elif os.path.exists(os.path.join(get_user_dir(username), clean_ref)):
                    target_path = os.path.join(get_user_dir(username), clean_ref)
            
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
            return jsonify({"error": str(e)}), 500
    else:
        scrubbed_code = legacy_code
        audit_trail.append("[SYSTEM] DLP Disabled.")

    get_plan = data.get('get_plan', False)
    approved_plan = data.get('approved_plan', '')
    user_comments = data.get('user_comments', '')

    user_obj = User.query.filter_by(username=username).first()
    author_name = user_obj.fullname if (user_obj and user_obj.fullname) else (session.get('fullname') or username)
    current_dt = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    authorship_and_doc_rules = f"""
    MANDATORY AUTHORSHIP & DOCUMENT RULES:
    1. AUTHOR NAME: When generating code, document, header, metadata, or comments where the author, creator, developer, or owner name needs to be provided, indicate the currently logged-in user: "{author_name}" (username: {username}).
    2. DATE/TIME: When the date/time of creation, modification, or authorship needs to be filled, indicate the current system's date/time: "{current_dt}".
    3. EMBEDDED DOCUMENTS & FILES: When source documents contain embedded documents or files (including CSV, XLSX, PDF, ZIP archives, sub-documents), process and consider all their contents as valid source material for generating the output.
    4. EMBEDDED IMAGES: When source documents contain embedded images (PNG, JPEG, JPG, BMP, GIF, WEBP, SVG diagrams/charts/mockups), analyze and consider their visual information when generating the output.
    5. STRIKETHROUGH TEXT: If any text in the source documents is struck through (deleted/strikeout), completely REMOVE and DISREGARD it from consideration when generating the output.
    6. DOCUMENT COMMENTS: Where there is additional information in document comments or annotations, consider and incorporate them into the output.
    7. TARGET OUTPUT FORMAT TEMPLATE: When producing the output for Target Output Format '{action}', you MUST strictly use and conform to the official output template provided for '{action}'.
    """

    if get_plan:
        prompt = f"""
        SYSTEM GUARDRAIL: {system_instructions}
        {authorship_and_doc_rules}
        Act as a {persona}.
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
                prompt += f"- {ref}\n"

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
        Act as a {persona}. {'Review the following code/document.' if action == 'Review only' else f'Convert the following input to {action}.'}
        """
        
        if approved_plan:
            prompt += f"""
            You must follow this approved implementation plan:
            {approved_plan}
            
            Please incorporate these user comments/adjustments into the execution:
            {user_comments}
            """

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

        if template_content:
            prompt += f"""
            ========================================================================
            MANDATORY TARGET OUTPUT TEMPLATE ({action}):
            The Target Output Format '{action}' record specifies the official output template below.
            You MUST generate, format, and structure your output strictly adhering to this template's design, style, section headings, layout, and structure:

            {template_content}
            ========================================================================
            """

        if source_references:
            prompt += f"\nSOURCE REFERENCES:\nThe user has provided these reference files/sources for context:\n"
            for ref in source_references:
                prompt += f"- {ref}\n"

        prompt += f"""
        CRITICAL OUTPUT FORMAT:
        You must split your response into exactly two sections using this exact delimiter: '===AI_NOTES_SPLIT==='
        Before the delimiter: Provide ONLY the raw converted code/document or review HTML markup.
        After the delimiter: Provide your AI comments and explanations.
        
        Input:
        {scrubbed_code}
        """
    
    try:
        # Enforce using the active AI Provider for conversion
        active_provider = AiProvider.query.filter_by(is_active=True).first()
        if not active_provider:
            return jsonify({"error": "No AI is currently available/enabled."}), 400
            
        provider_type = active_provider.provider_type if active_provider else 'gemini'
        api_key = (active_provider.api_key if active_provider and active_provider.api_key else "").strip() or GEMINI_API_KEY
        org_id = active_provider.org_id if active_provider else ""
        base_url = active_provider.base_url if active_provider else ""
        
        if provider_type == 'chatgpt':
            import urllib.request
            import json
            url = base_url or "https://api.openai.com/v1/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}"
            }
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
            req = urllib.request.Request(url, data=json.dumps(data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as response:
                result = json.loads(response.read().decode('utf-8'))
                output = result['choices'][0]['message']['content']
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
                "max_tokens": 4096,
                "messages": msg_list
            }
            req = urllib.request.Request(url, data=json.dumps(data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as response:
                result = json.loads(response.read().decode('utf-8'))
                output = result['content'][0]['text']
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
                try:
                    req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
                    with urllib.request.urlopen(req) as response:
                        result = json.loads(response.read().decode('utf-8'))
                        if 'candidates' in result and result['candidates']:
                            output = result['candidates'][0]['content']['parts'][0]['text']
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
    except Exception as e:
        if "credentials" in str(e).lower() or "defaultcredentialserror" in str(e).lower() or "urlopen error" in str(e).lower() or "connection" in str(e).lower():
            output = f"<h2>Functional Specification Document</h2>\n<p>Generated solution description for {action}.</p>\n===AI_NOTES_SPLIT===\nLocal mock run details:\n- Fallback activated."
        else:
            return jsonify({"error": str(e)}), 500

    notes = ""
    if '===AI_NOTES_SPLIT===' in output:
        parts = output.split('===AI_NOTES_SPLIT===')
        output = parts[0].strip()
        notes = parts[1].strip()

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
        if (get_dir_size(get_user_dir(username)) + len(output.encode('utf-8'))) > MAX_DISK_SPACE_BYTES:
            return jsonify({"error": "Quota Exceeded. Cannot save file."}), 403
        try:
            secure_out_path = get_secure_path(username, output_file_path)
            os.makedirs(os.path.dirname(secure_out_path), exist_ok=True)
            with open(secure_out_path, 'w', encoding='utf-8') as f:
                f.write(output)
        except Exception as e:
            return jsonify({"error": f"Failed to save output document: {str(e)}"}), 500

    src_ref = source_references[0] if source_references else ''
    _, rec_filename, _, _ = resolve_template_and_filename(action, src_ref)

    return jsonify({
        "status": "success",
        "scrubbed_input": scrubbed_code,
        "output_text": output,
        "ai_notes": notes,
        "audit_logs": audit_trail,
        "is_plan": get_plan,
        "recommended_filename": rec_filename
    })



@app.route('/api/analyze_instructions', methods=['POST'])
def analyze_instructions():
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
        elif provider_type == 'chatgpt':
            url = base_url or "https://api.openai.com/v1/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}"
            }
            payload_data = {
                "model": model_choice,
                "messages": [{"role": "user", "content": prompt}]
            }
            req = urllib.request.Request(url, data=json.dumps(payload_data).encode('utf-8'), headers=headers)
            with urllib.request.urlopen(req) as response:
                result = json.loads(response.read().decode('utf-8'))
                output = result['choices'][0]['message']['content']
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

@app.route('/api/saved_chats', methods=['GET', 'POST', 'DELETE'])
def manage_saved_chats():
    username = session.get('username') or request.args.get('username') or (request.json.get('username') if (request.is_json and request.json) else None) or 'default_user'
    
    if request.method == 'GET':
        module = request.args.get('module')
        query = SavedChat.query
        if module:
            query = query.filter_by(module=module)
        chats = query.order_by(SavedChat.created_at.desc()).all()
        result = []
        for c in chats:
            try:
                msgs = json.loads(c.messages)
            except Exception:
                msgs = []
            result.append({
                "id": c.chat_id,
                "description": c.description,
                "module": c.module,
                "messages": msgs,
                "username": c.username
            })
        return jsonify(result)
        
    elif request.method == 'POST':
        data = request.json or {}
        chat_id = data.get('id')
        description = data.get('description', '')
        module = data.get('module', '')
        messages = data.get('messages', [])
        
        if not description or not module:
            return jsonify({"error": "Description and module are required"}), 400
            
        messages_str = json.dumps(messages)
        
        chat = None
        if chat_id:
            chat = SavedChat.query.filter_by(chat_id=chat_id).first()
            
        if chat:
            chat.description = description
            chat.messages = messages_str
            chat.username = username
        else:
            if not chat_id:
                import time, random
                chat_id = f"chat_{int(time.time())}_{random.randint(1000, 9999)}"
            chat = SavedChat(
                chat_id=chat_id,
                description=description,
                module=module,
                messages=messages_str,
                username=username
            )
            db.session.add(chat)
            
        db.session.commit()
        return jsonify({
            "id": chat.chat_id,
            "description": chat.description,
            "module": chat.module,
            "messages": messages,
            "username": chat.username
        })
        
    elif request.method == 'DELETE':
        chat_id = request.args.get('id')
        module = request.args.get('module')
        
        if chat_id:
            chat = SavedChat.query.filter_by(chat_id=chat_id).first()
            if not chat:
                return jsonify({"error": "Chat not found"}), 404
            db.session.delete(chat)
            db.session.commit()
            return jsonify({"success": True})
        elif module:
            SavedChat.query.filter_by(module=module).delete()
            db.session.commit()
            return jsonify({"success": True})
        else:
            SavedChat.query.delete()
            db.session.commit()
            return jsonify({"success": True})


@app.route('/')
def index(): return app.send_static_file('index.html')

if __name__ == '__main__': app.run(debug=True, host='0.0.0.0', port=8080)
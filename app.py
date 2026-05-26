import os
import shutil
from flask import Flask, request, jsonify, send_file
from flask_sqlalchemy import SQLAlchemy
import vertexai
from vertexai.generative_models import GenerativeModel
import google.cloud.dlp_v2
from werkzeug.utils import safe_join

app = Flask(__name__, static_folder='static', static_url_path='')

# --- POSTGRESQL DATABASE SETUP ---
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'postgresql://postgres:password@localhost/opusnexus')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)

class ModelConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    is_default = db.Column(db.Boolean, default=False)

class PersonaConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    enabled = db.Column(db.Boolean, default=True)

class FormatConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    usage = db.Column(db.String(20), default='both')  # 'input', 'target', 'both'
    type = db.Column(db.String(20), default='code')    # 'code', 'doc', 'both'
    filename_regex = db.Column(db.String(255), nullable=True)
    content_regex = db.Column(db.Text, nullable=True)
    description = db.Column(db.String(255), nullable=True)

class DlpPatternConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    regex_pattern = db.Column(db.String(255), nullable=False)
    description = db.Column(db.String(255), nullable=True)
    enabled = db.Column(db.Boolean, default=True)

class UserPrompt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=False)
    config_json = db.Column(db.Text, nullable=False) 

with app.app_context():
    db.create_all()
    
    # Alter table if needed to add columns safely (handling existing databases)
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

PROJECT_ID = "project-1ed62a57-14ba-42fb-963"
REGION = "asia-southeast1" 
vertexai.init(project=PROJECT_ID, location=REGION)

dlp_client = google.cloud.dlp_v2.DlpServiceClient()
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
    user_dir = get_user_dir(username)
    rel_path = rel_path.lstrip('/') 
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
    info_types = [{"name": "PERSON_NAME"}, {"name": "EMAIL_ADDRESS"}, {"name": "PHONE_NUMBER"}]
    inspect_config = {"info_types": info_types}
    
    # Load custom DLP patterns from the database
    dlp_patterns = DlpPatternConfig.query.filter_by(enabled=True).all()
    if dlp_patterns:
        custom_info_types = []
        for pattern in dlp_patterns:
            custom_info_types.append({
                "info_type": {"name": pattern.name},
                "regex": {"pattern": pattern.regex_pattern}
            })
        inspect_config["custom_info_types"] = custom_info_types
        
    deidentify_config = {
        "info_type_transformations": {"transformations": [{"primitive_transformation": {"replace_config": {"new_value": {"string_value": "[REDACTED_PII]"}}}}] }
    }
    try:
        inspect_response = dlp_client.inspect_content(request={"parent": dlp_parent, "inspect_config": inspect_config, "item": {"value": text}})
        audit_logs = [f"[DLP ALERT] Detected {f.info_type.name}" for f in inspect_response.result.findings]
        deid_response = dlp_client.deidentify_content(request={"parent": dlp_parent, "deidentify_config": deidentify_config, "inspect_config": inspect_config, "item": {"value": text}})
        return deid_response.item.value, audit_logs
    except Exception as e:
        raise Exception(f"Security Interceptor Failed: {e}")

# --- ENDPOINTS ---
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
                    "description": f.description or ''
                } for f in formats
            ],
            "models": [
                {"id": m.id, "name": m.name, "enabled": m.enabled} for m in models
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
                "description": f.description or ''
            } for f in formats
        ])
    
    if request.method == 'POST':
        data = request.json or {}
        format_id = data.get('id')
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
        
        if not fmt.name:
            return jsonify({"error": "Name is required"}), 400
            
        try:
            db.session.commit()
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
        try:
            db.session.delete(fmt)
            db.session.commit()
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

# --- MODELS CRUD ENDPOINTS ---
@app.route('/api/models', methods=['GET', 'POST', 'DELETE'])
def manage_models():
    if request.method == 'GET':
        models = ModelConfig.query.all()
        return jsonify([
            {"id": m.id, "name": m.name, "enabled": m.enabled} for m in models
        ])
        
    if request.method == 'POST':
        data = request.json or {}
        model_id = data.get('id')
        if model_id:
            model = ModelConfig.query.get(model_id)
            if not model:
                return jsonify({"error": "Model not found"}), 404
        else:
            model = ModelConfig()
            db.session.add(model)
            
        model.name = data.get('name', model.name if model_id else '')
        model.enabled = data.get('enabled', model.enabled if model_id else True)
        
        if not model.name:
            return jsonify({"error": "Name is required"}), 400
            
        try:
            db.session.commit()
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
        try:
            db.session.delete(model)
            db.session.commit()
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

# --- PERSONAS CRUD ENDPOINTS ---
@app.route('/api/personas', methods=['GET', 'POST', 'DELETE'])
def manage_personas():
    if request.method == 'GET':
        personas = PersonaConfig.query.all()
        return jsonify([
            {"id": p.id, "name": p.name, "enabled": p.enabled} for p in personas
        ])
        
    if request.method == 'POST':
        data = request.json or {}
        persona_id = data.get('id')
        if persona_id:
            persona = PersonaConfig.query.get(persona_id)
            if not persona:
                return jsonify({"error": "Persona not found"}), 404
        else:
            persona = PersonaConfig()
            db.session.add(persona)
            
        persona.name = data.get('name', persona.name if persona_id else '')
        persona.enabled = data.get('enabled', persona.enabled if persona_id else True)
        
        if not persona.name:
            return jsonify({"error": "Name is required"}), 400
            
        try:
            db.session.commit()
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
        try:
            db.session.delete(persona)
            db.session.commit()
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

# --- DLP PATTERNS CRUD ENDPOINTS ---
@app.route('/api/dlp_patterns', methods=['GET', 'POST', 'DELETE'])
def manage_dlp_patterns():
    if request.method == 'GET':
        patterns = DlpPatternConfig.query.all()
        return jsonify([
            {
                "id": p.id,
                "name": p.name,
                "regex_pattern": p.regex_pattern,
                "description": p.description or '',
                "enabled": p.enabled
            } for p in patterns
        ])
        
    if request.method == 'POST':
        data = request.json or {}
        pattern_id = data.get('id')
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
        
        if not pattern.name or not pattern.regex_pattern:
            return jsonify({"error": "Name and Regex Pattern are required"}), 400
            
        try:
            db.session.commit()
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
        try:
            db.session.delete(pattern)
            db.session.commit()
            return jsonify({"status": "success"})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

@app.route('/api/explorer', methods=['GET', 'POST'])
def file_explorer():
    username = request.json.get('username', 'default_user') if request.is_json else request.args.get('username', 'default_user')
    
    if request.method == 'GET':
        rel_path = request.args.get('path', '')
        try:
            target_dir = get_secure_path(username, rel_path)
            if not os.path.exists(target_dir):
                return jsonify({"error": "Path does not exist"}), 404
            
            items = []
            for item in os.listdir(target_dir):
                item_path = os.path.join(target_dir, item)
                items.append({"name": item, "is_dir": os.path.isdir(item_path), "size": os.path.getsize(item_path) if not os.path.isdir(item_path) else 0})
            return jsonify({"path": rel_path, "items": items})
        except Exception as e:
            return jsonify({"error": str(e)}), 400

    if request.method == 'POST':
        action = request.json.get('action')
        rel_path = request.json.get('path', '')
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
    rel_path = request.form.get('path', '')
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

@app.route('/api/convert', methods=['POST'])
def convert_code():
    data = request.json
    username = data.get('username', 'default_user')
    input_file_path = data.get('input_file_path', '')
    output_file_path = data.get('output_file_path', '')
    
    legacy_code = data.get('code', '')
    enable_dlp = data.get('enableDlp', False)
    action = data.get('action', 'L3 Java')
    persona = data.get('persona', 'Temenos Technical Engineer')
    model_choice = data.get('model', 'gemini-2.5-flash')
    instructions = data.get('instructions', '')
    template_content = data.get('template_content', '')
    source_references = data.get('source_references', [])
    
    if input_file_path:
        try:
            with open(get_secure_path(username, input_file_path), 'r', encoding='utf-8') as f:
                legacy_code = f.read()
        except Exception as e:
            return jsonify({"error": f"Failed to read input document: {str(e)}"}), 400

    if not legacy_code:
        return jsonify({"error": "No input content provided."}), 400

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

    model = GenerativeModel(model_choice)
    prompt = f"""
    SYSTEM GUARDRAIL: {system_instructions}
    Act as a {persona}. {'Review the following code/document.' if action == 'Review only' else f'Convert the following input to {action}.'}
    Apply these extra instructions: {instructions}
    """

    if template_content:
        prompt += f"\nOUTPUT TEMPLATE:\nYou must format your converted output to strictly match this template's design, style, structure, or content requirements:\n{template_content}\n"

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
        response = model.generate_content(prompt)
        output = response.text
        notes = ""
        if '===AI_NOTES_SPLIT===' in output:
            parts = output.split('===AI_NOTES_SPLIT===')
            output = parts[0].strip()
            notes = parts[1].strip()

        if output_file_path:
            if (get_dir_size(get_user_dir(username)) + len(output.encode('utf-8'))) > MAX_DISK_SPACE_BYTES:
                return jsonify({"error": "Quota Exceeded. Cannot save file."}), 403
            try:
                secure_out_path = get_secure_path(username, output_file_path)
                os.makedirs(os.path.dirname(secure_out_path), exist_ok=True)
                with open(secure_out_path, 'w', encoding='utf-8') as f:
                    f.write(output)
                audit_trail.append(f"[SYSTEM] Output saved to server at: {output_file_path}")
            except Exception as e:
                return jsonify({"error": f"Failed to save output document: {str(e)}"}), 500

        return jsonify({"status": "success", "scrubbed_input": scrubbed_code, "output_text": output, "ai_notes": notes, "audit_logs": audit_trail})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/')
def index(): return app.send_static_file('index.html')

if __name__ == '__main__': app.run(debug=True, host='0.0.0.0', port=8080)
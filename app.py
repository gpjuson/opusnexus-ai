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
    is_default = db.Column(db.Boolean, default=False)

class PersonaConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)

class DropdownOption(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(50)) 
    value = db.Column(db.String(100))
    description = db.Column(db.String(255))
    is_enabled = db.Column(db.Boolean, default=True)

class UserPrompt(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=False)
    config_json = db.Column(db.Text, nullable=False) 

with app.app_context():
    db.create_all()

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
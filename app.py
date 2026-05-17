import os
import urllib.request
from flask import Flask, request, jsonify
from flask_sqlalchemy import SQLAlchemy
import vertexai
from vertexai.generative_models import GenerativeModel
import google.cloud.dlp_v2

app = Flask(__name__, static_folder='static', static_url_path='')

# --- POSTGRESQL DATABASE SETUP ---
# Replace with your actual PostgreSQL connection string
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'postgresql://postgres:password@localhost/opusnexus')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)

# Database Models (The Foundation for your Admin CRUD)
class ModelConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    is_default = db.Column(db.Boolean, default=False)

class PersonaConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)

class DropdownOption(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(50)) # 'input' or 'target'
    value = db.Column(db.String(100))
    description = db.Column(db.String(255))
    is_enabled = db.Column(db.Boolean, default=True)

class UserPreset(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    description = db.Column(db.String(255), nullable=False)
    config_json = db.Column(db.Text, nullable=False) # Stores the UI state

# Create tables if they don't exist
with app.app_context():
    db.create_all()

PROJECT_ID = "project-1ed62a57-14ba-42fb-963"
REGION = "asia-southeast1" 
vertexai.init(project=PROJECT_ID, location=REGION)

dlp_client = google.cloud.dlp_v2.DlpServiceClient()
dlp_parent = f"projects/{PROJECT_ID}/locations/global"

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

@app.route('/api/convert', methods=['POST'])
def convert_code():
    data = request.json
    legacy_code = data.get('code', '')
    enable_dlp = data.get('enableDlp', False)
    action = data.get('action', 'L3 Java')
    persona = data.get('persona', 'Temenos Technical Engineer')
    model_choice = data.get('model', 'gemini-2.5-flash')
    instructions = data.get('instructions', '')
    
    if not legacy_code:
        return jsonify({"error": "No code provided"}), 400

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

    # Initialize dynamic model based on UI selection
    model = GenerativeModel(model_choice)

    if action == 'Review only':
        prompt = f"""
        Act as a {persona}. Review the following code/document.
        Apply these extra instructions: {instructions}
        Output ONLY valid HTML markup containing your review findings, formatted nicely with headings and lists. Do not include markdown ticks.
        
        Input:
        {scrubbed_code}
        """
    else:
        prompt = f"""
        Act as a {persona}. Convert the following input to {action}.
        Apply these extra instructions: {instructions}
        
        CRITICAL OUTPUT FORMAT:
        You must split your response into exactly two sections using this exact delimiter: '===AI_NOTES_SPLIT==='
        Before the delimiter: Provide ONLY the raw converted code/document.
        After the delimiter: Provide your AI comments and explanations.
        
        Input:
        {scrubbed_code}
        """
    
    try:
        response = model.generate_content(prompt)
        output = response.text
        notes = ""
        
        if action != 'Review only' and '===AI_NOTES_SPLIT===' in output:
            parts = output.split('===AI_NOTES_SPLIT===')
            output = parts[0].strip()
            notes = parts[1].strip()

        return jsonify({
            "status": "success",
            "scrubbed_input": scrubbed_code, 
            "output_text": output,
            "ai_notes": notes,
            "audit_logs": audit_trail
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/')
def index():
    return app.send_static_file('index.html')

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=8080)

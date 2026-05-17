import os
import urllib.request
from flask import Flask, request, jsonify
import vertexai
from vertexai.generative_models import GenerativeModel
import google.cloud.dlp_v2

app = Flask(__name__, static_folder='static', static_url_path='')

PROJECT_ID = "project-1ed62a57-14ba-42fb-963"
REGION = "asia-southeast1" 

vertexai.init(project=PROJECT_ID, location=REGION)
model = GenerativeModel("gemini-2.5-flash")

dlp_client = google.cloud.dlp_v2.DlpServiceClient()
dlp_parent = f"projects/{PROJECT_ID}/locations/global"

def scrub_pii_with_audit(text):
    if not text:
        return text, []
    
    info_types = [{"name": "PERSON_NAME"}, {"name": "EMAIL_ADDRESS"}, {"name": "PHONE_NUMBER"}]
    inspect_config = {"info_types": info_types}
    
    deidentify_config = {
        "info_type_transformations": {
            "transformations": [
                {
                    "primitive_transformation": {
                        "replace_config": {"new_value": {"string_value": "[REDACTED_PII]"}}
                    }
                }
            ]
        }
    }
    
    try:
        inspect_response = dlp_client.inspect_content(
            request={"parent": dlp_parent, "inspect_config": inspect_config, "item": {"value": text}}
        )
        audit_logs = []
        for finding in inspect_response.result.findings:
            audit_logs.append(f"[DLP ALERT] Detected and redacted {finding.info_type.name} (Likelihood: {finding.likelihood.name})")

        deid_response = dlp_client.deidentify_content(
            request={
                "parent": dlp_parent,
                "deidentify_config": deidentify_config,
                "inspect_config": inspect_config,
                "item": {"value": text},
            }
        )
        return deid_response.item.value, audit_logs
    except Exception as e:
        print(f"CRITICAL DLP ERROR: {e}")
        raise Exception(f"Security Interceptor Failed. Details: {e}")

# --- ROUTE 1: Unified Converter & Reviewer ---
@app.route('/api/convert', methods=['POST'])
def convert_code():
    data = request.json
    legacy_code = data.get('code', '')
    enable_dlp = data.get('enableDlp', False)
    action = data.get('action', 'convert') # NEW: Reads action type
    
    if not legacy_code:
        return jsonify({"error": "No code provided"}), 400

    audit_trail = []
    if enable_dlp:
        try:
            scrubbed_code, audit_trail = scrub_pii_with_audit(legacy_code)
            if not audit_trail:
                audit_trail.append("[DLP SCAN] Complete: 0 PII threats detected.")
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    else:
        scrubbed_code = legacy_code
        audit_trail.append("[SYSTEM] DLP Security Interceptor is Disabled.")

    # Dynamic Prompting based on user target selection
    if action == 'review':
        prompt = f"""
        You are a Temenos Transact expert code reviewer.
        Review the following TAFJ/InfoBasic code for code quality, adherence to standard Temenos development best practices, performance bottlenecks, and potential bugs.
        Provide a structured summary of your findings. Do NOT generate L3 Java code.
        
        Code to review:
        {scrubbed_code}
        """
    else:
        prompt = f"""
        You are a Temenos Transact expert. Convert the following TAFJ/InfoBasic code to L3 Java.
        Ensure it conforms to standard Temenos development frameworks and best practices.
        Only output the raw Java code, no markdown formatting.
        
        Code to convert:
        {scrubbed_code}
        """
    
    try:
        response = model.generate_content(prompt)
        return jsonify({
            "status": "success",
            "scrubbed_input": scrubbed_code, 
            "output_text": response.text, # Renamed variable to be agnostic
            "audit_logs": audit_trail
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# --- ROUTE 2: Document Drafter ---
@app.route('/api/draft', methods=['POST'])
def draft_fsd():
    data = request.json
    brd_text = data.get('brd', '')
    
    if not brd_text:
        return jsonify({"error": "No BRD provided"}), 400
        
    prompt = f"""
    You are a Temenos Transact Business Analyst. Convert the following Business Requirement Document (BRD) extract into a formal Temenos Functional Specification Document (FSD).
    Structure the FSD with standard headers: Overview, Functional Requirements, T24 Screen Impact, and Validation Rules.
    
    BRD Extract:
    {brd_text}
    """
    try:
        response = model.generate_content(prompt)
        return jsonify({"status": "success", "fsd_content": response.text})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# --- ROUTE 3: GitHub Fetcher ---
@app.route('/api/github', methods=['POST'])
def fetch_github():
    data = request.json
    raw_url = data.get('url', '')
    
    try:
        req = urllib.request.Request(raw_url, headers={'User-Agent': 'OpusNexus-AI-MVP'})
        with urllib.request.urlopen(req) as response:
            code = response.read().decode('utf-8')
        return jsonify({"status": "success", "code": code})
    except Exception as e:
        return jsonify({"error": f"Failed to fetch from repository: {str(e)}"}), 500

@app.route('/')
def index():
    return app.send_static_file('index.html')

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=8080)

import os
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

def scrub_pii(text):
    if not text:
        return text
    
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
        response = dlp_client.deidentify_content(
            request={
                "parent": dlp_parent,
                "deidentify_config": deidentify_config,
                "inspect_config": inspect_config,
                "item": {"value": text},
            }
        )
        return response.item.value
    except Exception as e:
        print(f"CRITICAL DLP ERROR: {e}")
        raise Exception(f"Security Interceptor Failed. Details: {e}")

@app.route('/api/convert', methods=['POST'])
def convert_code():
    data = request.json
    legacy_code = data.get('code', '')
    
    # NEW: Read the DLP flag directly from the UI request (defaults to False)
    enable_dlp = data.get('enableDlp', False)
    
    if not legacy_code:
        return jsonify({"error": "No code provided"}), 400

    # Conditional Execution based on UI Checkbox
    if enable_dlp:
        print("UI requested DLP execution. Scrubbing PII...")
        try:
            scrubbed_code = scrub_pii(legacy_code)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    else:
        print("DLP disabled via UI. Proceeding with raw payload...")
        scrubbed_code = legacy_code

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
            "java_code": response.text,
            "dlp_status": "Enabled" if enable_dlp else "Disabled"
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/')
def index():
    return app.send_static_file('index.html')

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=8080)

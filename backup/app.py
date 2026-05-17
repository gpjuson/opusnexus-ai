import os
from flask import Flask, request, jsonify
import vertexai
from vertexai.generative_models import GenerativeModel

app = Flask(__name__)

# Replace with your actual GCP Project ID and Region (e.g., 'asia-southeast1' for Singapore)
PROJECT_ID = "648942414651"
REGION = "asia-southeast1" 

# Initialize Vertex AI
vertexai.init(project=PROJECT_ID, location=REGION)

# Load the Gemini 2.5 Flash model
model = GenerativeModel("gemini-2.5-flash")

@app.route('/api/convert', methods=['POST'])
def convert_code():
    data = request.json
    legacy_code = data.get('code', '')
    
    if not legacy_code:
        return jsonify({"error": "No code provided"}), 400

    # The prompt engineering for the conversion rules
    prompt = f"""
    You are a Temenos Transact expert. Convert the following TAFJ/InfoBasic code to L3 Java.
    Ensure it conforms to standard Temenos development frameworks and best practices.
    
    Code to convert:
    {legacy_code}
    """
    
    try:
        response = model.generate_content(prompt)
        return jsonify({
            "status": "success",
            "java_code": response.text
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    # Run locally on port 8080
    app.run(debug=True, host='0.0.0.0', port=8080)


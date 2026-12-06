"""OpusNexus AI - Lightweight Native Workflow Engine & Chat-to-Workflow Builder.

Supports:
- Chat-to-Workflow generation from a natural-language meta-prompt into a structured
  JSON flowchart configuration (nodes, edges, conditions, loops).
- Native execution of workflow nodes:
    * start: Workflow entry point
    * upload: Upload document(s) or source code(s) to a server folder
    * convert: Trigger Nexus Studio or Bulk Processor conversion to produce an artefact
    * download: Save/export produced document(s) or source code(s) for download/storage
    * condition: IF branching (e.g., source code vs document, compile success vs error,
      review approved vs rejected)
    * compile: Execute shell script or Windows batch/PowerShell command to compile source code
    * ai_fix: AI loop to analyze compiler errors and fix source code (up to max_retries)
    * move_file: Move/copy artefact to a specific server folder
    * git_push: Execute shell script or Windows batch/PowerShell command to push to GitHub or repo
    * email: Send email notification (to developer or document reviewer with review URL)
    * human_review: Pause for human document review & approval or rejection with comments + attachments
    * ai_revise_doc: AI loop to improve document using reviewer comments and attached files
    * end: Workflow completion
"""

import os
import re
import json
import uuid
import time
import shutil
import fnmatch
import smtplib
import subprocess
from datetime import datetime
from email.message import EmailMessage


# ---------------------------------------------------------------------------
# Default Pre-built Workflow Templates & Meta-Prompts
# ---------------------------------------------------------------------------

DEFAULT_WORKFLOWS = [
    {
        "name": "Enterprise Code & Document Master Workflow",
        "description": "End-to-end workflow: upload source/docs, convert via Nexus Studio/Bulk Processor, download, branch by artefact type (compile + AI self-heal loop + GitHub push + email for code; email review link + human approval or AI comment/attachment revision loop for documents).",
        "meta_prompt": (
            "Upload document(s) or source code(s) to a server folder 'workflow_inputs'. "
            "Trigger Nexus Studio or Bulk Processor conversion to produce the desired artefact. "
            "Download/export the produced document(s) or source code(s). "
            "IF the artefact is source code: execute a compile script to compile the program. "
            "If compilation is successful (no error), move the file to 'compiled_builds', "
            "execute a git/repository script to push all compiled source codes to GitHub or another repository, "
            "and send an email to the developer. "
            "If compilation is unsuccessful, trigger a loop (max 3 retries) for AI to analyze and fix the issue and repeat the compilation process. "
            "IF the artefact is a document: send an email to the reviewer with the URL of the document. "
            "The user reviews the document: if happy, approves the document and stores it in 'approved_documents' or downloads it to the user's download folder. "
            "If unhappy, the reviewer adds comments and attaches additional documents that the AI reviews and uses to improve the document, then repeats the review."
        ),
        "config": {
            "version": "1.0",
            "nodes": [
                {
                    "id": "node_start",
                    "type": "start",
                    "label": "Start Workflow",
                    "description": "Entry point (UI, CLI, or REST API)",
                    "config": {}
                },
                {
                    "id": "node_upload",
                    "type": "upload",
                    "label": "Upload to Server Folder",
                    "description": "Upload source code(s) or document(s) to workflow_inputs/",
                    "config": {
                        "server_folder": "workflow_inputs"
                    }
                },
                {
                    "id": "node_convert",
                    "type": "convert",
                    "label": "Nexus Studio / Bulk Convert",
                    "description": "Convert source or generate document using Artefact Type settings",
                    "config": {
                        "engine": "studio",
                        "artefact": "L3 Java",
                        "model": "Auto",
                        "output_type": "auto",
                        "instructions": ""
                    }
                },
                {
                    "id": "node_download",
                    "type": "download",
                    "label": "Export & Download Artefact",
                    "description": "Prepare generated artefact for download & downstream steps",
                    "config": {
                        "export_folder": "exports",
                        "auto_download": True
                    }
                },
                {
                    "id": "node_if_type",
                    "type": "condition",
                    "label": "IF Source Code or Document?",
                    "description": "Check whether produced artefact is source code or document",
                    "config": {
                        "condition_type": "artefact_kind",
                        "expected": "code"
                    }
                },
                {
                    "id": "node_compile",
                    "type": "compile",
                    "label": "Compile Program (Script)",
                    "description": "Execute shell script or Windows command to compile source code",
                    "config": {
                        "os_type": "auto",
                        "script_command": "javac \"{file}\"",
                        "working_dir": ""
                    }
                },
                {
                    "id": "node_if_compile",
                    "type": "condition",
                    "label": "IF Compile Successful?",
                    "description": "Check if compiler exited with code 0 (no errors)",
                    "config": {
                        "condition_type": "compile_success",
                        "expected": "true"
                    }
                },
                {
                    "id": "node_ai_fix",
                    "type": "ai_fix",
                    "label": "AI Analyze & Fix Code",
                    "description": "AI analyzes compiler errors, fixes code, and retries compilation",
                    "config": {
                        "max_retries": 3,
                        "model": "Auto",
                        "instructions": "Fix all compilation errors reported by the compiler while preserving business logic."
                    }
                },
                {
                    "id": "node_move_code",
                    "type": "move_file",
                    "label": "Move to Compiled Folder",
                    "description": "Move verified source code to compiled_builds/",
                    "config": {
                        "target_folder": "compiled_builds",
                        "operation": "copy"
                    }
                },
                {
                    "id": "node_git_push",
                    "type": "git_push",
                    "label": "Push to GitHub / Repository",
                    "description": "Run shell/batch script to commit & push compiled code to GitHub",
                    "config": {
                        "os_type": "auto",
                        "script_command": "echo \"Staging {filename} for repository push\" && git status --short || true",
                        "repo_url": "https://github.com/org/opusnexus-artefacts.git",
                        "branch": "main",
                        "commit_message": "Automated commit of compiled artefact {filename}"
                    }
                },
                {
                    "id": "node_email_dev",
                    "type": "email",
                    "label": "Email Developer",
                    "description": "Notify developer of build & repository push status",
                    "config": {
                        "recipient": "developer@opusnexus.ai",
                        "subject": "[OpusNexus Workflow] Build & Push Status for {filename}",
                        "body": "Hello Developer,\n\nWorkflow '{workflow_name}' has processed '{filename}'.\nCompile Status: {compile_status}\nSaved Path: {saved_path}\nRepository Push: {git_status}\n"
                    }
                },
                {
                    "id": "node_email_reviewer",
                    "type": "email",
                    "label": "Email Document URL to Reviewer",
                    "description": "Send email with unique Document Review URL",
                    "config": {
                        "recipient": "reviewer@opusnexus.ai",
                        "subject": "[OpusNexus Review Required] Please review document: {filename}",
                        "body": "Hello Reviewer,\n\nA document '{filename}' has been generated by OpusNexus AI and is ready for your review.\n\nReview & Approve/Comment URL:\n{review_url}\n",
                        "include_review_url": True
                    }
                },
                {
                    "id": "node_human_review",
                    "type": "human_review",
                    "label": "User Reviews Document",
                    "description": "Await reviewer approval or comments + attached reference files",
                    "config": {
                        "reviewer_email": "reviewer@opusnexus.ai",
                        "approved_folder": "approved_documents"
                    }
                },
                {
                    "id": "node_if_approved",
                    "type": "condition",
                    "label": "IF Reviewer Happy (Approved)?",
                    "description": "Branch on human review decision",
                    "config": {
                        "condition_type": "review_approved",
                        "expected": "true"
                    }
                },
                {
                    "id": "node_store_approved",
                    "type": "move_file",
                    "label": "Store in Approved Folder / Download",
                    "description": "Save approved document to approved_documents/ and enable download",
                    "config": {
                        "target_folder": "approved_documents",
                        "operation": "copy",
                        "auto_download": True
                    }
                },
                {
                    "id": "node_ai_revise_doc",
                    "type": "ai_revise_doc",
                    "label": "AI Review Comments & Attachments",
                    "description": "AI incorporates reviewer comments and attached files to improve document",
                    "config": {
                        "max_retries": 3,
                        "model": "Auto",
                        "instructions": "Carefully address all reviewer feedback comments and incorporate information from the newly attached reference documents."
                    }
                },
                {
                    "id": "node_end",
                    "type": "end",
                    "label": "Workflow Complete",
                    "description": "End of workflow execution",
                    "config": {}
                }
            ],
            "edges": [
                {"from": "node_start", "to": "node_upload", "label": ""},
                {"from": "node_upload", "to": "node_convert", "label": ""},
                {"from": "node_convert", "to": "node_download", "label": ""},
                {"from": "node_download", "to": "node_if_type", "label": ""},
                {"from": "node_if_type", "to": "node_compile", "label": "Source Code", "branch": "true"},
                {"from": "node_if_type", "to": "node_email_reviewer", "label": "Document", "branch": "false"},
                {"from": "node_compile", "to": "node_if_compile", "label": ""},
                {"from": "node_if_compile", "to": "node_move_code", "label": "Success (No Error)", "branch": "true"},
                {"from": "node_if_compile", "to": "node_ai_fix", "label": "Compile Error", "branch": "false"},
                {"from": "node_ai_fix", "to": "node_compile", "label": "Retry Compile (Loop)", "branch": "loop", "is_loop": True},
                {"from": "node_ai_fix", "to": "node_email_dev", "label": "Max Retries Reached", "branch": "exhausted"},
                {"from": "node_move_code", "to": "node_git_push", "label": ""},
                {"from": "node_git_push", "to": "node_email_dev", "label": ""},
                {"from": "node_email_dev", "to": "node_end", "label": ""},
                {"from": "node_email_reviewer", "to": "node_human_review", "label": ""},
                {"from": "node_human_review", "to": "node_if_approved", "label": ""},
                {"from": "node_if_approved", "to": "node_store_approved", "label": "Approved (Happy)", "branch": "true"},
                {"from": "node_if_approved", "to": "node_ai_revise_doc", "label": "Unhappy (Comments + Docs)", "branch": "false"},
                {"from": "node_ai_revise_doc", "to": "node_email_reviewer", "label": "Improved Doc (Loop)", "branch": "loop", "is_loop": True},
                {"from": "node_ai_revise_doc", "to": "node_end", "label": "Max Revisions Reached", "branch": "exhausted"},
                {"from": "node_store_approved", "to": "node_end", "label": ""}
            ]
        }
    },
    {
        "name": "Code Conversion, Auto-Compile & GitHub Push",
        "description": "Uploads legacy code, converts via Nexus Studio, compiles via shell/Windows script with an AI self-healing loop on errors, pushes to GitHub, and emails the developer.",
        "meta_prompt": (
            "Upload source code to 'source_uploads'. Convert program to L3 Python using Nexus Studio. "
            "Download the converted source code. Execute compile script 'python3 -m py_compile \"{file}\"'. "
            "If compile is successful, move the file to 'verified_code', push to GitHub repository via shell script, "
            "and send an email to developer@opusnexus.ai. "
            "If compile fails, trigger an AI loop (up to 3 retries) to analyze compiler errors, fix the code, and re-compile."
        ),
        "config": {
            "version": "1.0",
            "nodes": [
                {"id": "node_start", "type": "start", "label": "Start", "description": "Trigger workflow", "config": {}},
                {"id": "node_upload", "type": "upload", "label": "Upload Source Code", "description": "Save input source to source_uploads/", "config": {"server_folder": "source_uploads"}},
                {"id": "node_convert", "type": "convert", "label": "Convert via Nexus Studio", "description": "Convert legacy code to target language", "config": {"engine": "studio", "artefact": "L3 Python", "model": "Auto", "output_type": "py", "instructions": ""}},
                {"id": "node_download", "type": "download", "label": "Save & Download Code", "description": "Export converted source code", "config": {"export_folder": "exports", "auto_download": True}},
                {"id": "node_compile", "type": "compile", "label": "Compile / Syntax Check", "description": "Run shell or batch compile script", "config": {"os_type": "auto", "script_command": "python3 -m py_compile \"{file}\""}},
                {"id": "node_if_compile", "type": "condition", "label": "IF Compile OK?", "description": "Check exit code == 0", "config": {"condition_type": "compile_success", "expected": "true"}},
                {"id": "node_ai_fix", "type": "ai_fix", "label": "AI Self-Heal Fix Loop", "description": "AI fixes compiler errors and loops back", "config": {"max_retries": 3, "model": "Auto", "instructions": "Fix the syntax or compilation error shown in stderr."}},
                {"id": "node_move_code", "type": "move_file", "label": "Move to verified_code/", "description": "Store verified build", "config": {"target_folder": "verified_code", "operation": "copy"}},
                {"id": "node_git_push", "type": "git_push", "label": "Push to GitHub (Script)", "description": "Commit & push via shell/batch script", "config": {"os_type": "auto", "script_command": "echo \"Pushing {filename} to GitHub repo\" && git status --short || true", "repo_url": "https://github.com/org/repo.git", "branch": "main"}},
                {"id": "node_email_dev", "type": "email", "label": "Email Developer", "description": "Send build notification email", "config": {"recipient": "developer@opusnexus.ai", "subject": "Build Completed: {filename}", "body": "Source file {filename} compiled and pushed.\nStatus: {compile_status}\nPath: {saved_path}"}},
                {"id": "node_end", "type": "end", "label": "Complete", "description": "Done", "config": {}}
            ],
            "edges": [
                {"from": "node_start", "to": "node_upload", "label": ""},
                {"from": "node_upload", "to": "node_convert", "label": ""},
                {"from": "node_convert", "to": "node_download", "label": ""},
                {"from": "node_download", "to": "node_compile", "label": ""},
                {"from": "node_compile", "to": "node_if_compile", "label": ""},
                {"from": "node_if_compile", "to": "node_move_code", "label": "Success", "branch": "true"},
                {"from": "node_if_compile", "to": "node_ai_fix", "label": "Failed", "branch": "false"},
                {"from": "node_ai_fix", "to": "node_compile", "label": "Retry Compile (Loop)", "branch": "loop", "is_loop": True},
                {"from": "node_ai_fix", "to": "node_email_dev", "label": "Retries Exhausted", "branch": "exhausted"},
                {"from": "node_move_code", "to": "node_git_push", "label": ""},
                {"from": "node_git_push", "to": "node_email_dev", "label": ""},
                {"from": "node_email_dev", "to": "node_end", "label": ""}
            ]
        }
    },
    {
        "name": "Document Generation & Human Approval Loop",
        "description": "Uploads source material, generates a formatted BRD/FSD document, emails the review URL to a stakeholder, and either stores/downloads on approval or runs an AI revision loop with reviewer comments and attachments.",
        "meta_prompt": (
            "Upload source files to 'doc_inputs'. Trigger Nexus Studio conversion to produce a BRD document. "
            "Email the document review URL to analyst@opusnexus.ai. "
            "Wait for user review: if approved, store the document in 'approved_documents' and download it. "
            "If unhappy, take the user's comments and attached documents, use AI to improve the document, and send back for review (up to 3 loops)."
        ),
        "config": {
            "version": "1.0",
            "nodes": [
                {"id": "node_start", "type": "start", "label": "Start", "description": "Trigger workflow", "config": {}},
                {"id": "node_upload", "type": "upload", "label": "Upload Source Material", "description": "Store input in doc_inputs/", "config": {"server_folder": "doc_inputs"}},
                {"id": "node_convert", "type": "convert", "label": "Generate BRD Document", "description": "Produce BRD via Nexus Studio", "config": {"engine": "studio", "artefact": "BRD", "model": "Auto", "output_type": "docx", "instructions": ""}},
                {"id": "node_download", "type": "download", "label": "Prepare Document Artefact", "description": "Export formatted document", "config": {"export_folder": "exports", "auto_download": False}},
                {"id": "node_email_reviewer", "type": "email", "label": "Email Reviewer with URL", "description": "Send review link to stakeholder", "config": {"recipient": "analyst@opusnexus.ai", "subject": "Document Ready for Review: {filename}", "body": "Please review the generated document:\n{review_url}", "include_review_url": True}},
                {"id": "node_human_review", "type": "human_review", "label": "Human Document Review", "description": "Approve or submit comments + attachments", "config": {"reviewer_email": "analyst@opusnexus.ai", "approved_folder": "approved_documents"}},
                {"id": "node_if_approved", "type": "condition", "label": "IF Approved?", "description": "Check reviewer decision", "config": {"condition_type": "review_approved", "expected": "true"}},
                {"id": "node_store_approved", "type": "move_file", "label": "Save to approved_documents/", "description": "Store final approved document & download", "config": {"target_folder": "approved_documents", "operation": "copy", "auto_download": True}},
                {"id": "node_ai_revise_doc", "type": "ai_revise_doc", "label": "AI Improve with Comments/Files", "description": "Refine document using feedback & attachments", "config": {"max_retries": 3, "model": "Auto", "instructions": "Incorporate reviewer comments and attached supporting documents."}},
                {"id": "node_end", "type": "end", "label": "Complete", "description": "Workflow finished", "config": {}}
            ],
            "edges": [
                {"from": "node_start", "to": "node_upload", "label": ""},
                {"from": "node_upload", "to": "node_convert", "label": ""},
                {"from": "node_convert", "to": "node_download", "label": ""},
                {"from": "node_download", "to": "node_email_reviewer", "label": ""},
                {"from": "node_email_reviewer", "to": "node_human_review", "label": ""},
                {"from": "node_human_review", "to": "node_if_approved", "label": ""},
                {"from": "node_if_approved", "to": "node_store_approved", "label": "Approved", "branch": "true"},
                {"from": "node_if_approved", "to": "node_ai_revise_doc", "label": "Needs Changes", "branch": "false"},
                {"from": "node_ai_revise_doc", "to": "node_email_reviewer", "label": "Re-submit for Review (Loop)", "branch": "loop", "is_loop": True},
                {"from": "node_ai_revise_doc", "to": "node_end", "label": "Max Revisions Reached", "branch": "exhausted"},
                {"from": "node_store_approved", "to": "node_end", "label": ""}
            ]
        }
    }
]


# ---------------------------------------------------------------------------
# Deterministic Fallback Parser for Chat-to-Workflow Meta-Prompt
# ---------------------------------------------------------------------------

def parse_meta_prompt_fallback(meta_prompt, available_formats=None):
    """Parse a natural-language workflow meta-prompt into a structured workflow JSON
    with nodes, IF conditions, and loops when offline or if the LLM response is non-JSON."""
    text = (meta_prompt or "").strip()
    lower = text.lower()

    # Detect target artefact format mentioned in the prompt
    detected_artefact = "L3 Java"
    if available_formats:
        for fmt_name in available_formats:
            if fmt_name.lower() in lower:
                detected_artefact = fmt_name
                break
    else:
        for candidate in ["BRD", "FSD", "L3 Python", "L3 Java", "InfoBasic", "bash shell script", "sh shell script", "Review only"]:
            if candidate.lower() in lower:
                detected_artefact = candidate
                break

    # Detect engine (bulk vs studio)
    engine = "bulk" if (
        "bulk" in lower
        or "each file" in lower
        or "every file" in lower
        or "all files" in lower
        or bool(re.search(r"\*\.[A-Za-z0-9_]+", text))
    ) else "studio"

    # Detect folder names in quotes or after 'folder'
    folders = re.findall(r"(?:folder|to|in|into)\s+['\"]([a-zA-Z0-9_\-/]+)['\"]", text, flags=re.I)
    upload_folder = folders[0] if len(folders) >= 1 else "workflow_inputs"
    code_target_folder = folders[1] if len(folders) >= 2 else "compiled_builds"
    doc_target_folder = folders[2] if len(folders) >= 3 else "approved_documents"

    # Detect file filter patterns like *.b, *.txt
    file_patterns = re.findall(r"\*\.[A-Za-z0-9_]+", text)
    detected_file_filter = ", ".join(dict.fromkeys(file_patterns)) if file_patterns else ""

    # Detect email addresses
    emails = re.findall(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+", text)
    dev_email = emails[0] if emails else "developer@opusnexus.ai"
    reviewer_email = emails[1] if len(emails) > 1 else (emails[0] if emails else "reviewer@opusnexus.ai")

    # Detect retry count
    retry_match = re.search(r"(\d+)\s*(?:retries|times|attempts|loops)", lower)
    max_retries = int(retry_match.group(1)) if retry_match else 3

    has_compile = any(w in lower for w in ["compile", "javac", "py_compile", "script", "build"])
    has_git = any(w in lower for w in ["github", "git", "repository", "repo", "push"])
    has_review = any(w in lower for w in ["review", "approve", "happy", "unhappy", "comment"])
    has_auto_review = any(w in lower for w in ["auto-review", "auto review", "automatic review", "without human", "no manual review"])
    has_both_branches = (has_compile and has_review) or ("if source code" in lower and "if document" in lower)

    if has_both_branches:
        cfg = json.loads(json.dumps(DEFAULT_WORKFLOWS[0]["config"]))
        for n in cfg["nodes"]:
            if n["id"] == "node_upload":
                n["config"]["server_folder"] = upload_folder
                if detected_file_filter:
                    n["config"]["file_filter"] = detected_file_filter
            elif n["id"] == "node_convert":
                n["config"]["engine"] = engine
                n["config"]["artefact"] = detected_artefact
            elif n["id"] == "node_ai_fix":
                n["config"]["max_retries"] = max_retries
            elif n["id"] == "node_move_code":
                n["config"]["target_folder"] = code_target_folder
            elif n["id"] == "node_email_dev":
                n["config"]["recipient"] = dev_email
            elif n["id"] == "node_email_reviewer":
                n["config"]["recipient"] = reviewer_email
            elif n["id"] == "node_human_review":
                n["config"]["reviewer_email"] = reviewer_email
                n["config"]["approved_folder"] = doc_target_folder
                if has_auto_review:
                    n["config"]["auto_review"] = True
            elif n["id"] == "node_store_approved":
                n["config"]["target_folder"] = doc_target_folder
            elif n["id"] == "node_ai_revise_doc":
                n["config"]["max_retries"] = max_retries
        return cfg

    if has_review and not has_compile:
        cfg = json.loads(json.dumps(DEFAULT_WORKFLOWS[2]["config"]))
        for n in cfg["nodes"]:
            if n["id"] == "node_upload":
                n["config"]["server_folder"] = upload_folder
                if detected_file_filter:
                    n["config"]["file_filter"] = detected_file_filter
            elif n["id"] == "node_convert":
                n["config"]["engine"] = engine
                n["config"]["artefact"] = detected_artefact
            elif n["id"] == "node_email_reviewer":
                n["config"]["recipient"] = reviewer_email
            elif n["id"] == "node_human_review":
                n["config"]["reviewer_email"] = reviewer_email
                n["config"]["approved_folder"] = doc_target_folder
                if has_auto_review:
                    n["config"]["auto_review"] = True
            elif n["id"] == "node_store_approved":
                n["config"]["target_folder"] = doc_target_folder
            elif n["id"] == "node_ai_revise_doc":
                n["config"]["max_retries"] = max_retries
        return cfg

    if has_compile:
        cfg = json.loads(json.dumps(DEFAULT_WORKFLOWS[1]["config"]))
        for n in cfg["nodes"]:
            if n["id"] == "node_upload":
                n["config"]["server_folder"] = upload_folder
                if detected_file_filter:
                    n["config"]["file_filter"] = detected_file_filter
            elif n["id"] == "node_convert":
                n["config"]["engine"] = engine
                n["config"]["artefact"] = detected_artefact
            elif n["id"] == "node_ai_fix":
                n["config"]["max_retries"] = max_retries
            elif n["id"] == "node_move_code":
                n["config"]["target_folder"] = code_target_folder
            elif n["id"] == "node_email_dev":
                n["config"]["recipient"] = dev_email
        if not has_git:
            cfg["nodes"] = [n for n in cfg["nodes"] if n["id"] != "node_git_push"]
            cfg["edges"] = [
                {"from": "node_move_code", "to": "node_email_dev", "label": ""}
                if (e["from"] == "node_move_code" and e["to"] == "node_git_push")
                else e
                for e in cfg["edges"]
                if not (e["from"] == "node_git_push")
            ]
        return cfg

    # Simple linear workflow fallback
    nodes = [
        {"id": "node_start", "type": "start", "label": "Start", "description": "Workflow start", "config": {}},
        {"id": "node_upload", "type": "upload", "label": "Upload Input Files", "description": f"Save to {upload_folder}/", "config": {"server_folder": upload_folder, **({"file_filter": detected_file_filter} if detected_file_filter else {})}},
        {"id": "node_convert", "type": "convert", "label": f"Convert ({detected_artefact})", "description": f"Run {engine.title()} conversion", "config": {"engine": engine, "artefact": detected_artefact, "model": "Auto", "output_type": "auto", "instructions": text}},
        {"id": "node_download", "type": "download", "label": "Download / Export Artefact", "description": "Save and download generated output", "config": {"export_folder": "exports", "auto_download": True}},
        {"id": "node_end", "type": "end", "label": "Complete", "description": "Workflow finished", "config": {}}
    ]
    edges = [
        {"from": "node_start", "to": "node_upload", "label": ""},
        {"from": "node_upload", "to": "node_convert", "label": ""},
        {"from": "node_convert", "to": "node_download", "label": ""},
        {"from": "node_download", "to": "node_end", "label": ""}
    ]
    return {"version": "1.0", "nodes": nodes, "edges": edges}


def build_ai_workflow_prompt(meta_prompt, available_formats, current_config=None):
    """Build the system prompt instructing the AI to convert a user's meta-prompt
    into the OpusNexus Workflow JSON schema."""
    fmt_list = ", ".join(available_formats or ["L3 Java", "L3 Python", "InfoBasic", "BRD", "FSD", "Review only"])
    current_ctx = ""
    if current_config:
        current_ctx = f"\nEXISTING WORKFLOW JSON (modify/update if user is refining it):\n{json.dumps(current_config, indent=2)}\n"

    return f"""You are the OpusNexus AI Workflow Architect.
Parse the user's workflow meta-prompt and generate a valid JSON workflow configuration.

Available Artefact Types in OpusNexus: {fmt_list}

Supported Node Types (`type`):
- "start": Entry point.
- "upload": Upload document(s) or source code(s) to a server folder. config: {{"server_folder": "workflow_inputs"}}
- "convert": Trigger Nexus Studio ("engine": "studio") or Bulk Processor ("engine": "bulk") conversion. Use "engine": "bulk" whenever scanning a folder or converting multiple files (e.g. *.b, each file, all files). config: {{"engine": "studio"|"bulk", "artefact": "<Artefact Type>", "model": "Auto", "output_type": "auto"|"docx"|"html"|"py"|"java"|"md", "input_from": "", "rag_collections": [], "instructions": ""}}. Note: chained "convert" steps automatically consume the previous "convert" step's output unless "input_from" is set to "upload" or a specific earlier node id.
- "download": Export/download produced artefact. config: {{"export_folder": "exports", "auto_download": true}}
- "condition": IF branching diamond. config: {{"condition_type": "artefact_kind"|"compile_success"|"review_approved"|"criticality_high", "expected": "code"|"true", "criteria": ""}}
  Outgoing edges from a "condition" node MUST specify `"branch": "true"` (with a clear `"label"`) and `"branch": "false"` (with a clear `"label"`).
- "compile": Execute shell script or Windows batch/PowerShell command to compile source code. config: {{"os_type": "auto"|"unix"|"windows", "script_command": "javac \\"{{file}}\\""}}
- "ai_fix": AI self-healing loop node to analyze compiler errors and fix code. config: {{"max_retries": 3, "model": "Auto", "instructions": "Fix compiler errors"}}
  Outgoing edges from "ai_fix" MUST include a loop edge back to the compile node (`"branch": "loop", "is_loop": true, "label": "Retry Compile (Loop)"`) and an exhausted edge (`"branch": "exhausted", "label": "Max Retries Reached"`).
- "move_file": Move or copy file to a server folder. config: {{"target_folder": "compiled_builds", "operation": "copy"|"move", "auto_download": false}}
- "git_push": Push compiled source code to GitHub or another repository via shell/batch script, optionally raising a Pull Request. config: {{"os_type": "auto", "script_command": "git add \\"{{file}}\\" && git commit -m \\"Update {{filename}}\\" && git push -u origin {{branch}}", "repo_url": "", "branch": "main", "base_branch": "main", "create_pr": false}}
- "email": Send email to developer or document reviewer. config: {{"recipient": "user@example.com", "subject": "...", "body": "...", "include_review_url": true|false}}
- "human_review": Wait for human reviewer to approve document or reject with comments & file attachments. config: {{"reviewer_email": "reviewer@example.com", "approved_folder": "approved_documents"}}
- "ai_revise_doc": AI loop node that reads reviewer comments and attached documents to improve the document. config: {{"max_retries": 3, "model": "Auto", "instructions": "Address reviewer comments and attachments"}}
  Outgoing edges from "ai_revise_doc" MUST include a loop edge back to email/review (`"branch": "loop", "is_loop": true, "label": "Re-submit for Review (Loop)"`) and an exhausted edge (`"branch": "exhausted", "label": "Max Revisions Reached"`).
- "end": End of workflow.
{current_ctx}
USER META-PROMPT:
{meta_prompt}

Respond with ONLY a valid JSON object (no markdown fences, no commentary) matching this structure:
{{
  "name": "<Suggested concise workflow name>",
  "description": "<1-sentence summary>",
  "config": {{
    "version": "1.0",
    "nodes": [
      {{"id": "node_start", "type": "start", "label": "Start", "description": "...", "config": {{}}}}
    ],
    "edges": [
      {{"from": "node_start", "to": "...", "label": "", "branch": ""}}
    ]
  }}
}}
"""


# ---------------------------------------------------------------------------
# Email Notification Helper (SMTP + Outbox Log)
# ---------------------------------------------------------------------------

OUTBOX_MESSAGES = []


def _prune_empty_run_workspace(user_dir, run_uid):
    """Remove workflow_workspace/<run_uid> if no non-cache artefact files remain."""
    if not user_dir or not run_uid:
        return
    try:
        ws_root = os.path.join(user_dir, "workflow_workspace")
        ws_run = os.path.join(ws_root, os.path.basename(run_uid))
        if not os.path.isdir(ws_run):
            return
        has_real_files = False
        for root_d, _, files_d in os.walk(ws_run):
            if os.path.basename(root_d) == "__pycache__":
                continue
            if any(not fn.startswith(".") and not fn.endswith(".pyc") for fn in files_d):
                has_real_files = True
                break
        if not has_real_files:
            shutil.rmtree(ws_run, ignore_errors=True)
            if os.path.isdir(ws_root) and not any(True for _ in os.scandir(ws_root)):
                os.rmdir(ws_root)
    except Exception:
        pass


def send_workflow_email(recipient, subject, body, run_uid=None, review_url=None):
    """Send an email via SMTP if configured, and always record it in OUTBOX_MESSAGES
    so users can view sent emails and click review URLs directly in the UI."""
    smtp_server = os.environ.get("SMTP_SERVER")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_username = os.environ.get("SMTP_USERNAME")
    smtp_password = os.environ.get("SMTP_PASSWORD")
    mail_sender = os.environ.get("MAIL_DEFAULT_SENDER", "noreply@opusnexus.ai")

    sent_via = "simulated_outbox"
    error_detail = None

    if smtp_server and smtp_username and smtp_password:
        try:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = mail_sender
            msg["To"] = recipient
            msg.set_content(body)
            with smtplib.SMTP(smtp_server, smtp_port, timeout=10) as server:
                server.starttls()
                server.login(smtp_username, smtp_password)
                server.send_message(msg)
            sent_via = "smtp"
        except Exception as e:
            error_detail = str(e)
            print(f"[WORKFLOW EMAIL] SMTP failed ({e}), recorded in outbox.")
    else:
        print(f"\n==================================================")
        print(f"[WORKFLOW EMAIL SERVICE] To: {recipient}")
        print(f"Subject: {subject}")
        print(f"Body:\n{body}")
        print(f"==================================================\n")

    record = {
        "id": str(uuid.uuid4())[:8],
        "timestamp": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
        "to": recipient,
        "subject": subject,
        "body": body,
        "run_uid": run_uid,
        "review_url": review_url,
        "delivery": sent_via,
        "smtp_error": error_detail
    }
    OUTBOX_MESSAGES.insert(0, record)
    if len(OUTBOX_MESSAGES) > 100:
        OUTBOX_MESSAGES.pop()
    return record


# ---------------------------------------------------------------------------
# Shell / Windows Script Execution Helper
# ---------------------------------------------------------------------------

def run_platform_script(script_command, variables, working_dir=None, os_type="auto", timeout_sec=60):
    """Execute a shell script (sh/bash/zsh) or Windows command (cmd/powershell)
    with safe template variable substitution."""
    cmd = script_command or ""
    for k, v in (variables or {}).items():
        cmd = cmd.replace("{" + k + "}", str(v or ""))

    cwd = working_dir if (working_dir and os.path.isdir(working_dir)) else None
    is_windows = (os.name == "nt") if os_type == "auto" else (os_type == "windows")

    # Smart built-in compiler fallback if javac is requested on a host without a JDK or with mock code
    try:
        if is_windows:
            proc = subprocess.run(["cmd", "/c", cmd], cwd=cwd, capture_output=True, text=True, timeout=timeout_sec)
        else:
            proc = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=timeout_sec)
        return {
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "").strip(),
            "stderr": (proc.stderr or "").strip(),
            "command": cmd
        }
    except subprocess.TimeoutExpired:
        return {
            "returncode": 124,
            "stdout": "",
            "stderr": f"Command timed out after {timeout_sec}s: {cmd}",
            "command": cmd
        }
    except Exception as e:
        return {
            "returncode": 1,
            "stdout": "",
            "stderr": str(e),
            "command": cmd
        }


def strip_code_fences(text):
    """Remove leading/trailing markdown code fences from AI-generated source code."""
    if not text:
        return ""
    s = text.strip()
    m = re.match(r"^```[a-zA-Z0-9_+-]*\s*\n([\s\S]*?)\n```\s*$", s)
    if m:
        return m.group(1).strip()
    return s


def infer_code_extension(artefact_name, output_type=None):
    """Determine appropriate file extension for a target artefact."""
    if output_type and output_type.lower() not in ("auto", ""):
        return output_type.lower().lstrip(".")
    a = (artefact_name or "").lower()
    if "java" in a:
        return "java"
    if "python" in a:
        return "py"
    if "k-shell" in a or "ksh" in a:
        return "ksh"
    if "shell" in a or "bash" in a:
        return "sh"
    if "infobasic" in a:
        return "b"
    if any(k in a for k in ("brd", "fsd", "tsd", "doc", "specification")):
        return "docx"
    return "html"


def write_artefact_file(abs_path, content_text, ext, fmt, author_name, helpers):
    """Write converted output to disk in the appropriate format (docx, xlsx, md, code/html)."""
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    ext_clean = (ext or os.path.splitext(abs_path)[1].lstrip(".")).lower()

    if ext_clean == "docx":
        resolve_tpl = helpers["resolve_template_file"]
        docx_tpl_for = helpers["docx_template_for"]
        build_docx = helpers["build_docx_from_template"]
        tpl_file = resolve_tpl(fmt.template_path) if (fmt and fmt.template_path) else None
        docx_bytes = build_docx(
            content_text,
            docx_tpl_for(tpl_file),
            title=os.path.splitext(os.path.basename(abs_path))[0],
            author=author_name
        )
        with open(abs_path, "wb") as f:
            f.write(docx_bytes)
    elif ext_clean == "xlsx":
        build_xlsx = helpers["build_xlsx_from_content"]
        xlsx_bytes = build_xlsx(content_text)
        with open(abs_path, "wb") as f:
            f.write(xlsx_bytes)
    elif ext_clean in ("md", "markdown"):
        to_md = helpers["html_or_text_to_markdown"]
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(to_md(content_text))
    else:
        is_doc = helpers["is_document_artefact"](fmt, fmt.name if fmt else "")
        out_str = content_text if is_doc else strip_code_fences(content_text)
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(out_str)


def _invoke_convert_internal(app, username, payload, roles=None):
    """Shared internal helper to invoke /api/convert without duplicating test_client boilerplate."""
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess["username"] = username
            sess["roles"] = roles or ["Admin", "Developer", "Analyst"]
        resp = client.post("/api/convert", json=payload)
        return resp.status_code, (resp.get_json(silent=True) or {})


def _create_github_pr(repo_url, branch, base_branch, title, body, working_dir):
    """Attempt to raise a GitHub Pull Request via `gh pr create` or GitHub REST API (`GITHUB_TOKEN`)."""
    import urllib.request
    import urllib.error

    # 1. Try GitHub CLI (`gh`) first
    try:
        proc = subprocess.run(
            ["gh", "pr", "create", "--base", base_branch, "--head", branch, "--title", title, "--body", body],
            cwd=working_dir,
            text=True,
            capture_output=True,
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return True, proc.stdout.strip().splitlines()[-1].strip(), ""
    except Exception:
        pass

    # 2. Fallback to GitHub REST API if GITHUB_TOKEN is configured
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    m = re.search(r"github\.com[:/]([^/]+)/([^/.]+?)(?:\.git)?$", repo_url or "", re.I)
    if token and m:
        owner, repo = m.group(1), m.group(2)
        api_url = f"https://api.github.com/repos/{owner}/{repo}/pulls"
        req = urllib.request.Request(
            api_url,
            data=json.dumps({"title": title, "head": branch, "base": base_branch, "body": body}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "OpusNexus-WorkflowEngine",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return True, data.get("html_url") or "", ""
        except urllib.error.HTTPError as he:
            return False, "", f"GitHub API HTTP {he.code}: {he.read().decode('utf-8', errors='ignore')[:200]}"
        except Exception as e:
            return False, "", str(e)

    return False, "", "Neither `gh` CLI nor `GITHUB_TOKEN` is configured on this server."


def execute_workflow_run(app, db, run_record, wf_config, helpers, resume_from_node_id=None, visual_pacing=False):
    """Execute a WorkflowRun step-by-step (synchronously or from background thread).
    Supports IF conditions, compile/fix loops, document review pause/resume, and script execution."""
    FormatConfig = helpers["FormatConfig"]
    get_user_dir = helpers["get_user_dir"]
    get_secure_path = helpers["get_secure_path"]
    is_document_artefact = helpers["is_document_artefact"]
    log_audit = helpers["log_audit"]

    nodes = wf_config.get("nodes") or []
    edges = wf_config.get("edges") or []
    node_map = {n["id"]: n for n in nodes if "id" in n}

    try:
        context = json.loads(run_record.context_json or "{}")
    except Exception:
        context = {}
    try:
        logs = json.loads(run_record.logs_json or "[]")
    except Exception:
        logs = []

    username = run_record.triggered_by or "admin"
    user_dir = get_user_dir(username)

    def _resolve_user_folder(raw_folder, default_folder):
        clean = (raw_folder or default_folder or "").strip().strip("/")
        if not clean:
            clean = (default_folder or "").strip("/")
        target_abs = get_secure_path(username, clean)
        try:
            rel_folder = os.path.relpath(target_abs, user_dir).replace("\\", "/")
            if rel_folder == ".":
                rel_folder = ""
        except ValueError:
            rel_folder = clean
        return rel_folder, target_abs

    def _format_elapsed_ms(ms_val):
        ms = float(ms_val or 0.0)
        if ms < 1000.0:
            return f"{ms:.1f} ms" if ms < 10.0 else f"{int(round(ms))} ms"
        secs = ms / 1000.0
        if secs < 60.0:
            return f"{secs:.2f}s"
        mins = int(secs // 60)
        rem_s = secs - (mins * 60)
        return f"{mins}m {rem_s:.1f}s"

    current_step_start_dt = datetime.utcnow()
    current_step_t0 = time.perf_counter()

    def _mark_step_running(node_id, node_label):
        start_dt = current_step_start_dt or datetime.utcnow()
        running_entry = {
            "timestamp": start_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "started_at": start_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " UTC",
            "ended_at": "Running...",
            "start_time": start_dt.strftime("%H:%M:%S.%f")[:-3] + " UTC",
            "end_time": "Running...",
            "elapsed_ms": 0.0,
            "elapsed_sec": 0.0,
            "elapsed_display": "Running...",
            "node_id": node_id,
            "node_label": node_label,
            "status": "Running",
            "details": f"Executing step '{node_label}'...",
            "iteration": None
        }
        logs.append(running_entry)
        run_record.current_node_id = node_id
        run_record.logs_json = json.dumps(logs)
        run_record.context_json = json.dumps(context)
        db.session.commit()

    def _append_log(
        node_id,
        node_label,
        status,
        details,
        iteration=None,
        command=None,
        stdout=None,
        stderr=None,
        output_preview=None
    ):
        end_dt = datetime.utcnow()
        start_dt = current_step_start_dt or end_dt
        elapsed_ms = round(max(0.0, (time.perf_counter() - current_step_t0) * 1000.0), 1)
        elapsed_sec = round(elapsed_ms / 1000.0, 3)
        elapsed_display = _format_elapsed_ms(elapsed_ms)

        entry = {
            "timestamp": end_dt.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "started_at": start_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " UTC",
            "ended_at": end_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " UTC",
            "start_time": start_dt.strftime("%H:%M:%S.%f")[:-3] + " UTC",
            "end_time": end_dt.strftime("%H:%M:%S.%f")[:-3] + " UTC",
            "elapsed_ms": elapsed_ms,
            "elapsed_sec": elapsed_sec,
            "elapsed_display": elapsed_display,
            "node_id": node_id,
            "node_label": node_label,
            "status": status,
            "details": details,
            "iteration": iteration
        }
        if command:
            entry["command"] = command
        if stdout:
            entry["stdout"] = stdout
        if stderr:
            entry["stderr"] = stderr
        if output_preview:
            entry["output_preview"] = output_preview

        if logs and logs[-1].get("node_id") == node_id and logs[-1].get("status") == "Running":
            logs[-1] = entry
        else:
            logs.append(entry)

        total_ms = round(sum(float(lg.get("elapsed_ms") or 0.0) for lg in logs), 1)
        context["total_elapsed_ms"] = total_ms
        context["total_elapsed_display"] = _format_elapsed_ms(total_ms)
        run_record.logs_json = json.dumps(logs)
        run_record.context_json = json.dumps(context)
        db.session.commit()

    def _find_next_node_id(curr_id, branch=None):
        outgoing = [e for e in edges if e.get("from") == curr_id]
        if not outgoing:
            return None
        if branch is not None:
            b_low = str(branch).lower()
            for e in outgoing:
                if (e.get("branch") or "").lower() == b_low:
                    return e.get("to")
            # Fallback aliases for true/false branches generated by AI
            if b_low == "true":
                true_aliases = ("yes", "approved", "compliant", "pass", "passed", "success")
                for e in outgoing:
                    eb = (e.get("branch") or "").lower()
                    el = (e.get("label") or "").lower()
                    if eb in true_aliases or any(a in el for a in true_aliases):
                        return e.get("to")
            elif b_low == "false":
                false_aliases = ("no", "rejected", "non-compliant", "non_compliant", "fail", "failed", "needs_changes", "revision", "error", "redo")
                for e in outgoing:
                    eb = (e.get("branch") or "").lower()
                    el = (e.get("label") or "").lower()
                    if eb in false_aliases or any(a in el for a in ("reject", "non-compliant", "non compliant", "fail", "need", "revis", "redo", "error", "unhappy")):
                        return e.get("to")
        return outgoing[0].get("to")

    # Determine starting node
    if resume_from_node_id and resume_from_node_id in node_map:
        current_id = resume_from_node_id
    else:
        start_nodes = [n["id"] for n in nodes if n.get("type") == "start"]
        current_id = start_nodes[0] if start_nodes else (nodes[0]["id"] if nodes else None)

    step_guard = 0
    max_total_steps = 60

    while current_id and step_guard < max_total_steps:
        step_guard += 1
        current_step_start_dt = datetime.utcnow()

        node = node_map.get(current_id)
        if not node:
            current_step_t0 = time.perf_counter()
            _append_log(current_id, "Unknown Node", "Failed", f"Node '{current_id}' not found in workflow definition.")
            run_record.status = "Failed"
            run_record.completed_at = datetime.utcnow()
            db.session.commit()
            return run_record

        ntype = (node.get("type") or "").lower()
        nlabel = node.get("label") or ntype
        ncfg = dict(node.get("config") or {})

        # Allow runtime overrides in context["overrides"]
        overrides = context.get("overrides") or {}
        _mark_step_running(current_id, nlabel)
        if visual_pacing:
            time.sleep(0.45)
        current_step_t0 = time.perf_counter()

        try:
            if ntype == "start":
                _append_log(current_id, nlabel, "Completed", f"Workflow started via {run_record.trigger_source}.")
                current_id = _find_next_node_id(current_id)

            elif ntype == "upload":
                folder, target_dir = _resolve_user_folder(
                    overrides.get("upload_folder") or ncfg.get("server_folder"),
                    "workflow_inputs"
                )
                os.makedirs(target_dir, exist_ok=True)

                uploaded_files = context.get("input_files") or ncfg.get("source_files") or []
                inline_code = context.get("input_code") or ""
                source_name = context.get("source_name") or "workflow_input.txt"
                configured_source_path = (
                    context.get("input_file_path")
                    or overrides.get("source_path")
                    or ncfg.get("source_path")
                    or ""
                ).strip()
                file_filter = (overrides.get("file_filter") or ncfg.get("file_filter") or "").strip()

                def _matches_file_filter(fname):
                    if not file_filter or file_filter == "*":
                        return True
                    patterns = [p.strip() for p in re.split(r"[,;\s]+", file_filter) if p.strip()]
                    if not patterns:
                        return True
                    return any(fnmatch.fnmatch(fname.lower(), p.lower()) for p in patterns)

                saved_inputs = []
                pickup_origin = ""

                if uploaded_files:
                    pickup_origin = "uploaded local file(s)" if context.get("input_files") else "step-configured local file(s)"
                    for uf in uploaded_files:
                        src_rel = uf.get("server_path") or uf.get("name") or ""
                        content = uf.get("content")
                        fname = os.path.basename(src_rel) or "input.txt"
                        dest_abs = os.path.join(target_dir, fname)
                        if content is not None:
                            with open(dest_abs, "w", encoding="utf-8") as f:
                                f.write(content)
                        elif src_rel:
                            try:
                                existing_abs = get_secure_path(username, src_rel)
                                if os.path.isfile(existing_abs) and os.path.abspath(existing_abs) != os.path.abspath(dest_abs):
                                    shutil.copy2(existing_abs, dest_abs)
                            except Exception:
                                pass
                        rel_saved = os.path.relpath(dest_abs, user_dir).replace("\\", "/")
                        saved_inputs.append(rel_saved)
                elif inline_code:
                    pickup_origin = f"inline input ({os.path.basename(source_name)})"
                    dest_abs = os.path.join(target_dir, os.path.basename(source_name))
                    with open(dest_abs, "w", encoding="utf-8") as f:
                        f.write(inline_code)
                    rel_saved = os.path.relpath(dest_abs, user_dir).replace("\\", "/")
                    saved_inputs.append(rel_saved)
                elif configured_source_path:
                    inp_rel = configured_source_path.lstrip("/")
                    # Strip leading '<username>/' if user entered '/admin/folder/file'
                    if inp_rel.startswith(f"{username}/"):
                        inp_rel = inp_rel[len(username) + 1:]
                    pickup_origin = f"server path '{inp_rel}'"
                    try:
                        existing_abs = get_secure_path(username, inp_rel)
                        if os.path.isfile(existing_abs):
                            dest_abs = os.path.join(target_dir, os.path.basename(existing_abs))
                            if os.path.abspath(existing_abs) != os.path.abspath(dest_abs):
                                shutil.copy2(existing_abs, dest_abs)
                            saved_inputs.append(os.path.relpath(dest_abs, user_dir).replace("\\", "/"))
                        elif os.path.isdir(existing_abs):
                            for root, _, files in os.walk(existing_abs):
                                for fn in sorted(files):
                                    if fn.startswith(".") or not _matches_file_filter(fn):
                                        continue
                                    full_f = os.path.join(root, fn)
                                    dest_abs = os.path.join(target_dir, fn)
                                    if os.path.abspath(full_f) != os.path.abspath(dest_abs):
                                        shutil.copy2(full_f, dest_abs)
                                    saved_inputs.append(os.path.relpath(dest_abs, user_dir).replace("\\", "/"))
                    except Exception as e:
                        raise RuntimeError(f"Failed to pick up input from server path '{inp_rel}': {e}")
                else:
                    # Fallback: automatically pick up any existing files already inside target_dir (server_folder)
                    pickup_origin = f"existing files in server folder '{folder}/'"
                    if os.path.isdir(target_dir):
                        for fn in sorted(os.listdir(target_dir)):
                            if fn.startswith(".") or not _matches_file_filter(fn):
                                continue
                            full_f = os.path.join(target_dir, fn)
                            if os.path.isfile(full_f):
                                saved_inputs.append(os.path.relpath(full_f, user_dir).replace("\\", "/"))

                context["staged_input_files"] = saved_inputs
                context["has_chained_output"] = False
                context["pickup_origin"] = pickup_origin
                if saved_inputs and not context.get("input_file_path"):
                    context["input_file_path"] = saved_inputs[0]
                if saved_inputs and not context.get("source_name"):
                    context["source_name"] = os.path.basename(saved_inputs[0])

                _append_log(
                    current_id,
                    nlabel,
                    "Completed",
                    f"Picked up {len(saved_inputs) or 1} file(s) from {pickup_origin} -> staged in server folder '{folder}/': {', '.join(saved_inputs) or source_name}"
                )
                current_id = _find_next_node_id(current_id)

            elif ntype == "convert":
                artefact = overrides.get("artefact") or ncfg.get("artefact") or "L3 Java"
                engine = (overrides.get("engine") or ncfg.get("engine") or "studio").lower()
                model = overrides.get("model") or ncfg.get("model") or "Auto"
                extra_instructions = overrides.get("instructions") or ncfg.get("instructions") or ""
                output_type_cfg = overrides.get("output_type") or ncfg.get("output_type") or "auto"
                rag_collections = ncfg.get("rag_collections") or context.get("rag_collections") or []
                if isinstance(rag_collections, str):
                    rag_collections = [s.strip() for s in rag_collections.split(",") if s.strip()]

                fmt = FormatConfig.query.filter_by(name=artefact).first()
                if not fmt:
                    fmt = FormatConfig.query.first()
                    if fmt:
                        artefact = fmt.name

                is_doc = is_document_artefact(fmt, artefact)
                ext = infer_code_extension(artefact, output_type_cfg if output_type_cfg != "auto" else (fmt.default_output_type if fmt else None))

                input_from = (ncfg.get("input_from") or "").strip()
                node_outputs = context.get("node_outputs") or {}
                staged = context.get("staged_input_files") or []
                input_code = context.get("input_code") or ""
                input_file_path = context.get("input_file_path") or (staged[0] if staged else "")

                # Artifact chaining: use explicit `input_from` node or auto-chain from previous convert node
                if input_from and input_from.lower() != "upload" and input_from in node_outputs:
                    prev_out = node_outputs[input_from]
                    chained_files = prev_out.get("produced_files") or []
                    if chained_files:
                        staged = chained_files
                        input_file_path = chained_files[0]
                        input_code = ""
                    elif prev_out.get("output_text"):
                        staged = []
                        input_file_path = ""
                        input_code = prev_out["output_text"]
                elif not input_from and context.get("has_chained_output") and context.get("produced_files"):
                    chained_files = context.get("produced_files") or []
                    staged = chained_files
                    input_file_path = chained_files[0]
                    input_code = ""

                source_name = context.get("source_name") or (os.path.basename(input_file_path) if input_file_path else "input_source")

                if not input_code and not input_file_path:
                    input_code = "// Sample input source for workflow conversion\nPROGRAM SAMPLE.WORKFLOW\nCRT 'HELLO OPUSNEXUS'\nRETURN\nEND"

                # Process all staged/chained files whenever multiple files are present
                files_to_process = staged if len(staged) >= 1 and input_file_path else [input_file_path or ""]
                produced_files = []
                last_output_text = ""
                total_tokens_used = 0

                with app.test_client() as client:
                    with client.session_transaction() as sess:
                        sess["username"] = username
                        sess["roles"] = ["Admin", "Developer", "Analyst"]

                    for idx_f, f_rel in enumerate(files_to_process):
                        payload = {
                            "username": username,
                            "module": f"Workflow ({'Bulk Processor' if engine == 'bulk' else 'Nexus Studio'})",
                            "code": input_code if not f_rel else "",
                            "input_file_path": f_rel,
                            "source_name": os.path.basename(f_rel) if f_rel else source_name,
                            "action": artefact,
                            "model": model,
                            "instructions": extra_instructions,
                            "source_references": context.get("source_references") or [],
                            "rag_collections": rag_collections,
                        }
                        resp = client.post("/api/convert", json=payload)
                        res_data = resp.get_json(silent=True) or {}
                        if resp.status_code != 200 or res_data.get("error"):
                            raise RuntimeError(res_data.get("error") or f"Conversion failed (HTTP {resp.status_code})")

                        out_text = res_data.get("output_text") or ""
                        last_output_text = out_text
                        usage = res_data.get("usage") or {}
                        total_tokens_used += int(usage.get("total_tokens") or 0)

                        # Determine filename
                        rec_name = res_data.get("recommended_filename") or f"{artefact}_{os.path.splitext(os.path.basename(f_rel or source_name))[0]}"
                        rec_name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", rec_name).strip(" ._")
                        if not rec_name.lower().endswith(f".{ext}"):
                            # If Java code contains 'public class X', match class name so javac compiles cleanly
                            if ext == "java":
                                m_cls = re.search(r"public\s+class\s+([A-Za-z_][A-Za-z0-9_]*)", strip_code_fences(out_text))
                                if m_cls:
                                    rec_name = m_cls.group(1)
                            rec_name = f"{rec_name}.{ext}"

                        work_rel = f"workflow_workspace/{run_record.run_uid}/{rec_name}"
                        work_abs = os.path.join(user_dir, work_rel)
                        write_artefact_file(work_abs, out_text, ext, fmt, username, helpers)
                        produced_files.append(work_rel)

                context["artefact_name"] = artefact
                context["artefact_kind"] = "document" if is_doc else "code"
                context["output_ext"] = ext
                context["output_text"] = last_output_text
                context["current_file_rel"] = produced_files[-1] if produced_files else ""
                context["produced_files"] = produced_files
                context["filename"] = os.path.basename(context["current_file_rel"]) if context.get("current_file_rel") else f"output.{ext}"
                context["total_tokens"] = context.get("total_tokens", 0) + total_tokens_used
                context["has_chained_output"] = True
                node_outputs = context.setdefault("node_outputs", {})
                node_outputs[current_id] = {
                    "produced_files": produced_files,
                    "current_file_rel": context["current_file_rel"],
                    "output_text": last_output_text,
                    "artefact": artefact,
                }

                _append_log(
                    current_id,
                    nlabel,
                    "Completed",
                    f"Converted via {'Bulk Processor' if engine == 'bulk' else 'Nexus Studio'} to '{artefact}' ({context['artefact_kind']}). Produced: {', '.join(produced_files)}",
                    output_preview=(last_output_text or "")[:1500]
                )
                current_id = _find_next_node_id(current_id)

            elif ntype == "download":
                export_folder, dest_dir = _resolve_user_folder(
                    ncfg.get("export_folder"),
                    "exports"
                )
                produced = context.get("produced_files") or []
                curr_rel = context.get("current_file_rel") or ""
                rels_to_export = produced if produced else ([curr_rel] if curr_rel else [])
                if rels_to_export:
                    os.makedirs(dest_dir, exist_ok=True)
                    exported_rels = []
                    for rel_item in rels_to_export:
                        src_abs = os.path.join(user_dir, rel_item)
                        dest_abs = os.path.join(dest_dir, os.path.basename(rel_item))
                        if os.path.exists(src_abs) and os.path.abspath(src_abs) != os.path.abspath(dest_abs):
                            shutil.copy2(src_abs, dest_abs)
                        exported_rels.append(os.path.relpath(dest_abs, user_dir).replace("\\", "/"))
                    export_rel = exported_rels[-1]
                    context["saved_path"] = export_rel
                    context["download_ready"] = True
                    context["auto_download"] = bool(ncfg.get("auto_download", True))
                    _append_log(
                        current_id,
                        nlabel,
                        "Completed",
                        f"Exported {len(exported_rels)} artefact(s) to '{export_folder}/' ({', '.join(exported_rels)})."
                    )
                else:
                    _append_log(current_id, nlabel, "Completed", "No file to export; continuing.")
                current_id = _find_next_node_id(current_id)

            elif ntype == "condition":
                ctype = (ncfg.get("condition_type") or "artefact_kind").lower()
                expected = str(ncfg.get("expected") or "code").lower()

                if ctype == "artefact_kind":
                    actual = (context.get("artefact_kind") or "code").lower()
                    matched = (actual == expected)
                    detail = f"Artefact type is '{actual}' -> taking '{'Source Code' if matched else 'Document'}' branch."
                elif ctype == "compile_success":
                    matched = bool(context.get("compile_success", False))
                    if expected in ("false", "0", "no", "fail", "failed"):
                        matched = not matched
                    detail = f"Compilation status is {'SUCCESS' if matched else 'FAILED'} -> taking {'Success' if matched else 'Failure/Fix Loop'} branch."
                elif ctype == "review_approved" or (
                    (any(k in ctype for k in ("review", "approv", "complian", "decision", "pass")) or bool(context.get("review_decision")))
                    and ctype not in ("artefact_kind", "compile_success")
                ):
                    decision = (context.get("review_decision") or "").lower()
                    file_statuses = context.get("review_file_statuses") or {}
                    approved_list = context.get("approved_review_files") or [p for p, v in file_statuses.items() if str(v).lower() == "approved"]
                    needs_rev_list = context.get("needs_revision_files") or [p for p, v in file_statuses.items() if str(v).lower() == "needs revision"]
                    has_needs_revision = bool(needs_rev_list)

                    # If mixed review (some Approved AND some Needs Revision):
                    # Process the Approved files along the positive ('true') branch right now,
                    # then route the Needs Revision files down the negative ('false') branch!
                    if approved_list and needs_rev_list and expected not in ("false", "0", "no", "rejected", "non-compliant", "fail", "failed"):
                        pos_id = _find_next_node_id(current_id, branch="true")
                        pos_guard = 0
                        while pos_id and pos_guard < 15:
                            pos_guard += 1
                            pnode = node_map.get(pos_id)
                            if not pnode:
                                break
                            ptype = (pnode.get("type") or "").lower()
                            plabel = pnode.get("label") or ptype
                            pcfg = dict(pnode.get("config") or {})
                            if ptype == "end":
                                break
                            if ptype == "move_file":
                                tfolder, tdir = _resolve_user_folder(overrides.get("target_folder") or pcfg.get("target_folder"), "approved_outputs")
                                op = (pcfg.get("operation") or "copy").lower()
                                os.makedirs(tdir, exist_ok=True)
                                moved_ok = []
                                for rel_item in approved_list:
                                    src_abs = os.path.join(user_dir, rel_item)
                                    dest_abs = os.path.join(tdir, os.path.basename(rel_item))
                                    if os.path.exists(src_abs) and os.path.abspath(src_abs) != os.path.abspath(dest_abs):
                                        if op == "move":
                                            shutil.move(src_abs, dest_abs)
                                        else:
                                            shutil.copy2(src_abs, dest_abs)
                                    moved_ok.append(os.path.relpath(dest_abs, user_dir).replace("\\", "/"))
                                _append_log(pos_id, plabel, "Completed", f"{'Moved' if op == 'move' else 'Stored'} {len(moved_ok)} approved file(s) into '{tfolder}/' ({', '.join(moved_ok)}).")
                            elif ptype == "download":
                                efolder, edir = _resolve_user_folder(pcfg.get("export_folder"), "exports")
                                os.makedirs(edir, exist_ok=True)
                                exp_ok = []
                                for rel_item in approved_list:
                                    src_abs = os.path.join(user_dir, rel_item)
                                    dest_abs = os.path.join(edir, os.path.basename(rel_item))
                                    if os.path.exists(src_abs) and os.path.abspath(src_abs) != os.path.abspath(dest_abs):
                                        shutil.copy2(src_abs, dest_abs)
                                    exp_ok.append(os.path.relpath(dest_abs, user_dir).replace("\\", "/"))
                                _append_log(pos_id, plabel, "Completed", f"Exported {len(exp_ok)} approved artefact(s) to '{efolder}/'.")
                            else:
                                break
                            pos_id = _find_next_node_id(pos_id)

                        context["selected_review_files"] = needs_rev_list
                        context["review_decision"] = "rejected"
                        matched = False
                        detail = (
                            f"Mixed review: {len(approved_list)} approved artefact(s) routed to Positive branch; "
                            f"{len(needs_rev_list)} artefact(s) needing improvement routed to Negative/Revision branch."
                        )
                    else:
                        is_approved = (decision == "approved") and not has_needs_revision
                        matched = (not is_approved) if expected in ("false", "0", "no", "rejected", "non-compliant", "fail", "failed") else is_approved
                        detail = (
                            f"Reviewer decision is '{'rejected (needs revision)' if has_needs_revision else (decision or 'pending')}' "
                            f"-> taking {'Compliant / Approved' if matched else 'Non-Compliant / Revision'} branch."
                        )
                elif ctype == "criticality_high":
                    produced = [p for p in (context.get("produced_files") or []) if p]
                    if not produced and context.get("current_file_rel"):
                        produced = [context["current_file_rel"]]
                    criteria = (ncfg.get("criteria") or "security, core banking financial/fee logic, database mutations, or high complexity").strip()
                    snippets = []
                    for rel_p in produced[:10]:
                        abs_p = os.path.join(user_dir, rel_p)
                        txt = ""
                        if os.path.isfile(abs_p):
                            try:
                                with open(abs_p, "r", encoding="utf-8", errors="ignore") as f:
                                    txt = f.read()[:2500]
                            except Exception:
                                pass
                        snippets.append(f"=== FILE: {os.path.basename(rel_p)} ===\n{txt}")

                    triage_prompt = (
                        f"Evaluate the generated program(s) below against these criticality criteria: {criteria}.\n"
                        "Determine whether ANY program requires human code review due to sensitivity, complexity, or criticality.\n"
                        'Respond ONLY with valid JSON: {"critical": true/false, "critical_files": ["..."], "reason": "short explanation"}.\n\n'
                        + ("\n\n".join(snippets) if snippets else (context.get("output_text") or "")[:6000])
                    )
                    is_critical = False
                    crit_files = []
                    reason = "No high-criticality indicators detected."
                    try:
                        sc, res_data = _invoke_convert_internal(
                            app,
                            username,
                            {
                                "username": username,
                                "module": "Workflow (Criticality Triage)",
                                "code": triage_prompt,
                                "source_name": context.get("filename") or "triage_input.txt",
                                "action": "Review only",
                                "model": ncfg.get("model") or "Auto",
                                "instructions": "Output ONLY valid JSON with keys 'critical' (boolean), 'critical_files' (array), and 'reason' (string).",
                            },
                            roles=["Admin", "Developer"],
                        )
                        if sc == 200:
                            raw_t = (res_data.get("output_text") or "").strip()
                            m_t = re.search(r"\{[\s\S]*\}", raw_t)
                            if m_t:
                                parsed_t = json.loads(m_t.group(0))
                                is_critical = bool(parsed_t.get("critical", False))
                                crit_files = parsed_t.get("critical_files") or []
                                reason = str(parsed_t.get("reason") or reason).strip()
                    except Exception as tri_err:
                        is_critical = True
                        reason = f"Defaulted to human review (triage fallback: {tri_err})."

                    context["critical_files"] = crit_files
                    context["criticality_reason"] = reason
                    matched = (not is_critical) if expected in ("false", "0", "no") else is_critical
                    detail = f"Criticality triage: {'CRITICAL -> routing to Human Review' if is_critical else 'ROUTINE -> skipping Human Review'}. {reason}"
                else:
                    matched = True
                    detail = f"Evaluated condition '{ctype}' -> True."

                branch_key = "true" if matched else "false"
                _append_log(current_id, nlabel, "Completed", detail)
                current_id = _find_next_node_id(current_id, branch=branch_key)

            elif ntype == "compile":
                produced_list = [p for p in (context.get("produced_files") or []) if p]
                curr_rel = context.get("current_file_rel") or ""
                targets = produced_list if produced_list else ([curr_rel] if curr_rel else [""])

                script_cmd = overrides.get("compile_script") or ncfg.get("script_command") or "javac \"{file}\""
                os_type = ncfg.get("os_type") or "auto"

                abs_targets = [os.path.join(user_dir, p) if p else "" for p in targets]
                first_abs = abs_targets[0] if abs_targets else ""
                file_dir = os.path.dirname(first_abs) if first_abs else user_dir
                filename = os.path.basename(first_abs) if first_abs else "Program.java"

                ext = (context.get("output_ext") or os.path.splitext(filename)[1].lstrip(".")).lower()
                if script_cmd.strip().startswith("javac") and ext == "py":
                    script_cmd = "python3 -m py_compile \"{file}\""
                elif script_cmd.strip().startswith("javac") and ext in ("sh", "bash", "ksh"):
                    script_cmd = "sh -n \"{file}\""

                all_stdouts = []
                all_stderrs = []
                failed_files = []
                last_cmd = ""

                # If multiple Java files exist and using default javac, compile together so cross-class references resolve
                if len(targets) > 1 and ext == "java" and script_cmd.strip().startswith("javac"):
                    out_classes_dir = os.path.join(file_dir, "classes")
                    os.makedirs(out_classes_dir, exist_ok=True)
                    quoted_files = " ".join(f'"{p}"' for p in abs_targets if p)
                    batch_cmd = f'javac -d "{out_classes_dir}" {quoted_files}'
                    res = run_platform_script(batch_cmd, {}, working_dir=file_dir, os_type=os_type)
                    compile_ok = (res["returncode"] == 0)
                    last_cmd = res["command"]
                    if res["stdout"]:
                        all_stdouts.append(res["stdout"])
                    if res["stderr"]:
                        all_stderrs.append(res["stderr"])
                    if not compile_ok:
                        err_txt = (res["stderr"] or res["stdout"] or "")
                        for rel_p, abs_p in zip(targets, abs_targets):
                            bname = os.path.basename(abs_p)
                            if bname and bname in err_txt:
                                failed_files.append(rel_p)
                        if not failed_files:
                            failed_files = list(targets)
                else:
                    compile_ok = True
                    for rel_p, abs_p in zip(targets, abs_targets):
                        fdir = os.path.dirname(abs_p) if abs_p else user_dir
                        fname = os.path.basename(abs_p) if abs_p else "Program.java"
                        vars_map = {"file": abs_p, "filename": fname, "dir": fdir, "user_dir": user_dir}
                        res = run_platform_script(script_cmd, vars_map, working_dir=fdir, os_type=os_type)
                        last_cmd = res["command"]
                        if res["stdout"]:
                            all_stdouts.append(f"[{fname}] {res['stdout']}")
                        if res["returncode"] != 0:
                            compile_ok = False
                            failed_files.append(rel_p)
                            rc = res['returncode']
                            all_stderrs.append(f"[{fname}] {res['stderr'] or res['stdout'] or f'Exit {rc}'}")

                combined_stdout = "\n".join(all_stdouts).strip()
                combined_stderr = "\n".join(all_stderrs).strip()
                context["compile_success"] = compile_ok
                context["compile_status"] = "Success" if compile_ok else f"Failed ({len(failed_files)} file(s))"
                context["compile_stdout"] = combined_stdout
                context["compile_stderr"] = combined_stderr
                context["compile_command"] = last_cmd
                context["failed_compile_files"] = failed_files

                iteration = int(context.get("compile_retry_count") or 0) + 1
                if compile_ok:
                    _append_log(
                        current_id,
                        nlabel,
                        "Completed",
                        f"Compiled {len(targets)} file(s) via `{last_cmd}` (exit code 0). {combined_stdout[:200]}",
                        iteration=iteration,
                        command=last_cmd,
                        stdout=combined_stdout,
                        stderr=combined_stderr
                    )
                else:
                    err_snippet = (combined_stderr or combined_stdout or "Unknown compiler error")[:500]
                    _append_log(
                        current_id,
                        nlabel,
                        "Warning",
                        f"Compilation failed on {len(failed_files)}/{len(targets)} file(s) via `{last_cmd}`:\n{err_snippet}",
                        iteration=iteration,
                        command=last_cmd,
                        stdout=combined_stdout,
                        stderr=combined_stderr or combined_stdout or "Compilation failed"
                    )
                current_id = _find_next_node_id(current_id)

            elif ntype == "ai_fix":
                max_retries = int(ncfg.get("max_retries") or 3)
                retry_count = int(context.get("compile_retry_count") or 0) + 1
                context["compile_retry_count"] = retry_count

                if retry_count > max_retries:
                    _append_log(
                        current_id,
                        nlabel,
                        "Failed",
                        f"Reached maximum compile-and-fix retries ({max_retries}). Routing to failure notification.",
                        iteration=retry_count,
                        stderr=context.get("compile_stderr") or "Maximum compile-and-fix retries exhausted."
                    )
                    current_id = _find_next_node_id(current_id, branch="exhausted")
                    continue

                failed_rels = context.get("failed_compile_files") or []
                curr_rel = context.get("current_file_rel") or ""
                rels_to_fix = failed_rels if failed_rels else ([curr_rel] if curr_rel else [""])

                compiler_err = context.get("compile_stderr") or context.get("compile_stdout") or "Compilation failed."
                artefact = context.get("artefact_name") or "L3 Java"
                ext = context.get("output_ext") or "java"
                fmt = FormatConfig.query.filter_by(name=artefact).first()

                fix_instructions = (
                    f"{ncfg.get('instructions') or 'Analyze the compiler error and fix the code.'}\n\n"
                    f"COMPILER COMMAND: {context.get('compile_command', '')}\n"
                    f"COMPILER ERROR OUTPUT (Attempt {retry_count}/{max_retries}):\n{compiler_err}\n\n"
                    f"Return ONLY the complete, corrected, compilable {artefact} source code without markdown fences or explanations."
                )

                last_fixed_code = ""
                with app.test_client() as client:
                    with client.session_transaction() as sess:
                        sess["username"] = username
                        sess["roles"] = ["Admin", "Developer"]

                    for rel_item in rels_to_fix:
                        abs_file = os.path.join(user_dir, rel_item) if rel_item else ""
                        broken_code = context.get("output_text") or ""
                        if abs_file and os.path.isfile(abs_file):
                            try:
                                with open(abs_file, "r", encoding="utf-8", errors="ignore") as f:
                                    broken_code = f.read()
                            except Exception:
                                pass

                        resp = client.post(
                            "/api/convert",
                            json={
                                "username": username,
                                "module": "Workflow (AI Compile Fix)",
                                "code": broken_code,
                                "source_name": os.path.basename(abs_file) if abs_file else (context.get("filename") or f"Program.{ext}"),
                                "action": artefact,
                                "model": ncfg.get("model") or "Auto",
                                "instructions": fix_instructions
                            }
                        )
                        res_data = resp.get_json(silent=True) or {}
                        fixed_code = strip_code_fences(res_data.get("output_text") or broken_code)
                        last_fixed_code = fixed_code

                        if abs_file:
                            write_artefact_file(abs_file, fixed_code, ext, fmt, username, helpers)

                context["output_text"] = last_fixed_code or context.get("output_text") or ""

                _append_log(
                    current_id,
                    nlabel,
                    "Completed",
                    f"AI analyzed compiler error and generated fixed code for {len(rels_to_fix)} file(s) (Attempt {retry_count} of {max_retries}). Looping back to compile.",
                    iteration=retry_count,
                    stderr=compiler_err,
                    output_preview=(last_fixed_code or "")[:1500]
                )
                current_id = _find_next_node_id(current_id, branch="loop")

            elif ntype == "move_file":
                if context.get("review_skipped"):
                    _append_log(current_id, nlabel, "Completed", "Skipped storing files (no artefacts were approved or marked for change).")
                    current_id = _find_next_node_id(current_id)
                    continue
                target_folder, dest_dir = _resolve_user_folder(
                    overrides.get("target_folder") or ncfg.get("target_folder"),
                    "approved_outputs"
                )
                operation = (ncfg.get("operation") or "copy").lower()
                selected_rev = context.get("selected_review_files") or []
                produced = context.get("produced_files") or []
                curr_rel = context.get("current_file_rel") or context.get("saved_path") or ""
                rels_to_move = selected_rev if selected_rev else (produced if produced else ([curr_rel] if curr_rel else []))

                if rels_to_move:
                    os.makedirs(dest_dir, exist_ok=True)
                    moved_rels = []
                    for rel_item in rels_to_move:
                        src_abs = os.path.join(user_dir, rel_item)
                        dest_abs = os.path.join(dest_dir, os.path.basename(rel_item))
                        if os.path.exists(src_abs) and os.path.abspath(src_abs) != os.path.abspath(dest_abs):
                            if operation == "move":
                                shutil.move(src_abs, dest_abs)
                            else:
                                shutil.copy2(src_abs, dest_abs)
                        moved_rels.append(os.path.relpath(dest_abs, user_dir).replace("\\", "/"))
                    final_rel = moved_rels[-1]
                    context["saved_path"] = final_rel
                    context["current_file_rel"] = final_rel
                    if ncfg.get("auto_download"):
                        context["download_ready"] = True
                        context["auto_download"] = True
                    _append_log(
                        current_id,
                        nlabel,
                        "Completed",
                        f"{'Moved' if operation == 'move' else 'Stored'} {len(moved_rels)} file(s) into server folder '{target_folder}/' ({', '.join(moved_rels)})."
                    )
                else:
                    _append_log(current_id, nlabel, "Completed", f"Target folder '{target_folder}/' prepared.")
                current_id = _find_next_node_id(current_id)

            elif ntype == "git_push":
                curr_rel = context.get("saved_path") or context.get("current_file_rel") or ""
                abs_file = os.path.join(user_dir, curr_rel) if curr_rel else ""
                file_dir = os.path.dirname(abs_file) if abs_file else user_dir
                filename = os.path.basename(abs_file) if abs_file else ""

                script_cmd = overrides.get("repo_script") or ncfg.get("script_command") or "git status --short"
                repo_url = overrides.get("repo_url") or ncfg.get("repo_url") or ""
                branch = overrides.get("branch") or ncfg.get("branch") or "main"
                base_branch = ncfg.get("base_branch") or "main"
                create_pr = bool(ncfg.get("create_pr", False))
                commit_msg = ncfg.get("commit_message") or f"Add compiled artefact {filename}"

                vars_map = {
                    "file": abs_file,
                    "filename": filename,
                    "dir": file_dir,
                    "repo_url": repo_url,
                    "branch": branch,
                    "base_branch": base_branch,
                    "commit_message": commit_msg
                }
                res = run_platform_script(script_cmd, vars_map, working_dir=file_dir, os_type=ncfg.get("os_type") or "auto")
                git_ok = (res["returncode"] == 0)
                pr_note = ""
                if git_ok and create_pr:
                    pr_title = ncfg.get("pr_title") or f"[OpusNexus] {run_record.workflow_name or 'Workflow'}: {filename or 'Generated Artefacts'}"
                    pr_body = ncfg.get("pr_body") or f"Automated PR raised by OpusNexus Workflow ({run_record.run_uid}).\n\nCompile Status: {context.get('compile_status', 'N/A')}"
                    pr_ok, pr_url, pr_err = _create_github_pr(repo_url, branch, base_branch, pr_title, pr_body, file_dir)
                    if pr_ok and pr_url:
                        context["pr_url"] = pr_url
                        pr_note = f" | PR Created: {pr_url}"
                    elif pr_err:
                        pr_note = f" | PR Warning: {pr_err}"

                context["git_status"] = (f"Success ({repo_url or 'repository'})" if git_ok else f"Script exited {res['returncode']}") + pr_note
                context["git_stdout"] = res["stdout"]
                context["git_stderr"] = res["stderr"]

                _append_log(
                    current_id,
                    nlabel,
                    "Completed" if git_ok else "Warning",
                    f"Executed repository script `{res['command']}` -> {context['git_status']}. {(res['stdout'] or res['stderr'])[:250]}",
                    command=res["command"],
                    stdout=res["stdout"],
                    stderr=res["stderr"] if not git_ok else None
                )
                current_id = _find_next_node_id(current_id)

            elif ntype == "email":
                recipient = overrides.get("recipient") or ncfg.get("recipient") or "developer@opusnexus.ai"
                host_url = context.get("host_url") or "http://localhost:8080"
                if not run_record.review_token:
                    run_record.review_token = uuid.uuid4().hex
                    db.session.commit()
                review_url = f"{host_url.rstrip('/')}/review.html?token={run_record.review_token}"
                context["review_url"] = review_url

                tpl_vars = {
                    "filename": context.get("filename") or "artefact",
                    "workflow_name": run_record.workflow_name or "Workflow",
                    "compile_status": context.get("compile_status") or "N/A",
                    "saved_path": context.get("saved_path") or context.get("current_file_rel") or "",
                    "git_status": context.get("git_status") or "N/A",
                    "review_url": review_url,
                    "compile_errors": context.get("compile_stderr") or "None"
                }

                subj = ncfg.get("subject") or "[OpusNexus Workflow] Notification for {filename}"
                body = ncfg.get("body") or "Workflow '{workflow_name}' processed '{filename}'.\nReview URL: {review_url}"
                for k, v in tpl_vars.items():
                    subj = subj.replace("{" + k + "}", str(v))
                    body = body.replace("{" + k + "}", str(v))

                if ncfg.get("include_review_url") and review_url not in body:
                    body += f"\n\nDocument Review URL: {review_url}\n"

                rec = send_workflow_email(
                    recipient=recipient,
                    subject=subj,
                    body=body,
                    run_uid=run_record.run_uid,
                    review_url=review_url if ncfg.get("include_review_url") else None
                )
                context["last_email"] = rec
                _append_log(
                    current_id,
                    nlabel,
                    "Completed",
                    f"Sent email to '{recipient}' (Subject: '{subj}').{' Review URL: ' + review_url if ncfg.get('include_review_url') else ''}",
                    stdout=f"To: {recipient}\nSubject: {subj}\n\n{body}"
                )
                current_id = _find_next_node_id(current_id)

            elif ntype == "human_review":
                auto_review = bool(overrides.get("auto_review") if "auto_review" in overrides else ncfg.get("auto_review"))
                # Check if we are resuming from a submitted review decision
                if context.get("review_decision_ready"):
                    context["review_decision_ready"] = False
                    decision = context.get("review_decision") or "approved"
                    comments = context.get("review_comments") or ""
                    att_names = [a.get("name", "") for a in (context.get("review_attachments") or [])]
                    app_names = [os.path.basename(p) for p in (context.get("approved_review_files") or [])]
                    rev_names = [os.path.basename(p) for p in (context.get("needs_revision_files") or [])]
                    if app_names and rev_names:
                        summary_str = f"MIXED ({len(app_names)} Approved: {', '.join(app_names)}; {len(rev_names)} Needs Revision: {', '.join(rev_names)})"
                    elif rev_names:
                        summary_str = f"{decision.upper()} ({len(rev_names)} Needs Revision: {', '.join(rev_names)})"
                    elif app_names:
                        summary_str = f"{decision.upper()} ({len(app_names)} Approved: {', '.join(app_names)})"
                    elif context.get("review_skipped"):
                        summary_str = "SKIPPED (no artefacts approved or marked for revision)"
                    else:
                        summary_str = decision.upper()
                    _append_log(
                        current_id,
                        nlabel,
                        "Completed",
                        f"Reviewer submitted decision: {summary_str}."
                        + (f" Comments: '{comments}'" if comments else "")
                        + (f" Attachments: {', '.join(att_names)}" if att_names else "")
                    )
                    current_id = _find_next_node_id(current_id)
                elif auto_review:
                    approved_folder_rel, _ = _resolve_user_folder(ncfg.get("approved_folder"), "approved_documents")
                    context["approved_folder"] = approved_folder_rel or "approved_documents"
                    artefact = context.get("artefact_name") or "Artefact"
                    out_text = context.get("output_text") or ""
                    criteria = (ncfg.get("auto_review_instructions") or "").strip()
                    rev_count = int(context.get("doc_revision_count") or 0)

                    # Run AI Auto-Review via /api/convert
                    review_prompt = (
                        f"You are an automated quality reviewer for a generated '{artefact}' output.\n"
                        + (f"Review Criteria: {criteria}\n" if criteria else "")
                        + "Evaluate the output below for completeness, accuracy, and formatting.\n"
                        + "Respond ONLY with valid JSON: {\"approved\": true/false, \"comments\": \"short summary of findings or required fixes\"}.\n\n"
                        + out_text[:12000]
                    )
                    decision = "approved"
                    comments = "Auto-reviewed and approved."
                    try:
                        with app.test_client() as client:
                            with client.session_transaction() as sess:
                                sess["username"] = username
                                sess["roles"] = ["Admin", "Analyst"]
                            resp = client.post(
                                "/api/convert",
                                json={
                                    "username": username,
                                    "module": "Workflow (Auto-Review)",
                                    "code": review_prompt,
                                    "source_name": context.get("filename") or "review_input.txt",
                                    "action": "Review only",
                                    "model": ncfg.get("model") or "Auto",
                                    "instructions": "Output ONLY valid JSON with keys 'approved' (boolean) and 'comments' (string)."
                                }
                            )
                            res_data = resp.get_json(silent=True) or {}
                            raw_rev = (res_data.get("output_text") or "").strip()
                            m_rev = re.search(r"\{[\s\S]*\}", raw_rev)
                            if m_rev:
                                parsed_rev = json.loads(m_rev.group(0))
                                is_ok = bool(parsed_rev.get("approved", True))
                                comments = str(parsed_rev.get("comments") or comments).strip()
                                # If no revise node exists or we've already revised >= 2 times, approve to avoid stalling
                                has_revise_node = any((nd.get("type") or "").lower() == "ai_revise_doc" for nd in nodes)
                                if not is_ok and has_revise_node and rev_count < 2:
                                    decision = "rejected"
                                else:
                                    decision = "approved"
                    except Exception as rev_err:
                        comments = f"Auto-review approved (fallback: {rev_err})."
                        decision = "approved"

                    context["review_decision"] = decision
                    context["review_comments"] = comments
                    _append_log(
                        current_id,
                        nlabel,
                        "Completed",
                        f"Auto-Review decision: {decision.upper()}. {comments}",
                        output_preview=comments[:1000]
                    )
                    current_id = _find_next_node_id(current_id)
                else:
                    # Pause execution and wait for human reviewer on /review.html?token=...
                    if not run_record.review_token:
                        run_record.review_token = uuid.uuid4().hex
                    host_url = context.get("host_url") or "http://localhost:8080"
                    review_url = f"{host_url.rstrip('/')}/review.html?token={run_record.review_token}"
                    context["review_url"] = review_url
                    approved_folder_rel, _ = _resolve_user_folder(ncfg.get("approved_folder"), "approved_documents")
                    context["approved_folder"] = approved_folder_rel or "approved_documents"

                    run_record.status = "WaitingApproval"
                    run_record.current_node_id = current_id
                    _append_log(
                        current_id,
                        nlabel,
                        "WaitingApproval",
                        f"Waiting for user document review & approval at: {review_url}"
                    )
                    return run_record

            elif ntype == "ai_revise_doc":
                max_retries = int(ncfg.get("max_retries") or 3)
                rev_count = int(context.get("doc_revision_count") or 0) + 1
                context["doc_revision_count"] = rev_count

                if rev_count > max_retries:
                    _append_log(
                        current_id,
                        nlabel,
                        "Warning",
                        f"Reached maximum document revision loops ({max_retries}). Completing workflow.",
                        iteration=rev_count
                    )
                    current_id = _find_next_node_id(current_id, branch="exhausted")
                    continue

                current_doc = context.get("output_text") or ""
                comments = context.get("review_comments") or "Please improve the document."
                attachments = context.get("review_attachments") or []
                artefact = context.get("artefact_name") or "BRD"
                ext = context.get("output_ext") or "docx"
                fmt = FormatConfig.query.filter_by(name=artefact).first()

                att_text_blocks = []
                for att in attachments:
                    att_text_blocks.append(f"--- Reviewer Attached Document ({att.get('name', 'attachment')}) ---\n{att.get('content', '')}")

                revise_instructions = (
                    f"{ncfg.get('instructions') or 'Improve the document based on reviewer feedback.'}\n\n"
                    f"REVIEWER FEEDBACK / COMMENTS (Revision {rev_count}/{max_retries}):\n{comments}\n\n"
                    f"Incorporate all reviewer comments and information from any attached documents to produce a complete, updated '{artefact}' document."
                )

                selected_rev = context.get("selected_review_files") or []
                produced = context.get("produced_files") or []
                curr_rel_default = context.get("current_file_rel") or f"workflow_workspace/{run_record.run_uid}/revised_{rev_count}.{ext}"
                target_rels = selected_rev if selected_rev else (produced if produced else [curr_rel_default])
                file_comments = context.get("review_file_comments") or {}
                file_statuses = context.get("review_file_statuses") or {}

                revised_names = []
                last_improved_doc = current_doc
                with app.test_client() as client:
                    with client.session_transaction() as sess:
                        sess["username"] = username
                        sess["roles"] = ["Admin", "Analyst"]
                    for target_rel in target_rels:
                        abs_file = os.path.join(user_dir, target_rel)
                        file_content = current_doc
                        if target_rel and os.path.isfile(abs_file):
                            try:
                                with open(abs_file, "r", encoding="utf-8", errors="ignore") as rf:
                                    file_content = rf.read()
                            except Exception:
                                pass
                        combined_input = file_content
                        if att_text_blocks:
                            combined_input += "\n\nADDITIONAL REFERENCE DOCUMENTS ATTACHED BY REVIEWER:\n" + "\n\n".join(att_text_blocks)

                        per_file_comment = file_comments.get(target_rel) or comments
                        per_file_instructions = (
                            f"{ncfg.get('instructions') or 'Improve the document based on reviewer feedback.'}\n\n"
                            f"REVIEWER FEEDBACK / COMMENTS (Revision {rev_count}/{max_retries}):\n{per_file_comment}\n\n"
                            f"Incorporate all reviewer comments and information from any attached documents to produce a complete, updated '{artefact}' document."
                        )

                        resp = client.post(
                            "/api/convert",
                            json={
                                "username": username,
                                "module": "Workflow (AI Document Revision)",
                                "code": combined_input,
                                "source_name": os.path.basename(target_rel) if target_rel else (context.get("filename") or f"Document.{ext}"),
                                "action": artefact,
                                "model": ncfg.get("model") or "Auto",
                                "instructions": per_file_instructions
                            }
                        )
                        res_data = resp.get_json(silent=True) or {}
                        improved_doc = res_data.get("output_text") or file_content
                        last_improved_doc = improved_doc
                        if target_rel:
                            write_artefact_file(abs_file, improved_doc, ext, fmt, username, helpers)
                            revised_names.append(os.path.basename(target_rel))
                            file_statuses[target_rel] = "Pending"

                context["review_file_statuses"] = file_statuses
                context["output_text"] = last_improved_doc
                context["saved_path"] = target_rels[-1] if target_rels else curr_rel_default

                # Reset review decision so next human_review pauses for the new version
                context["review_decision"] = None
                context["review_decision_ready"] = False

                _append_log(
                    current_id,
                    nlabel,
                    "Completed",
                    f"AI revised document using reviewer comments and {len(attachments)} attached file(s) (Revision {rev_count}/{max_retries}). Looping back for review.",
                    iteration=rev_count,
                    output_preview=(improved_doc or "")[:1500]
                )
                current_id = _find_next_node_id(current_id, branch="loop")

            elif ntype == "end":
                run_record.status = "Completed"
                run_record.completed_at = datetime.utcnow()
                _append_log(current_id, nlabel, "Completed", "Workflow completed successfully.")
                _prune_empty_run_workspace(user_dir, run_record.run_uid)
                log_audit(username, "Workflow Completed", f"Workflow '{run_record.workflow_name}' (Run {run_record.run_uid}) completed.")
                return run_record

            else:
                _append_log(current_id, nlabel, "Completed", f"Executed custom step '{ntype}'.")
                current_id = _find_next_node_id(current_id)

        except Exception as step_exc:
            import traceback
            _append_log(
                current_id,
                nlabel,
                "Failed",
                f"Error in step '{nlabel}': {step_exc}",
                stderr=traceback.format_exc()
            )
            run_record.status = "Failed"
            run_record.completed_at = datetime.utcnow()
            db.session.commit()
            _prune_empty_run_workspace(user_dir, run_record.run_uid)
            return run_record

    if run_record.status == "Running":
        run_record.status = "Completed"
        run_record.completed_at = datetime.utcnow()
        _append_log("node_end", "End", "Completed", "Workflow execution finished.")
        _prune_empty_run_workspace(user_dir, run_record.run_uid)
    return run_record

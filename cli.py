#!/usr/bin/env python3
"""OpusNexus AI Command-Line Execution Tool (Secured with Basic Auth & Workflow Support).

Allows workflow software (CI/CD, Airflow, Jenkins, cron, shell scripts) and developers
to trigger Nexus Studio conversions, Bulk Processor jobs, or Native Workflows from the
command line while enforcing OpusNexus AI security (Basic Authentication for known users)
and Artefact Type settings.
"""

import argparse
import base64
import json
import os
import sys
import urllib.request
import urllib.error

from app import (
    app,
    FormatConfig,
    ModelConfig,
    AiProvider,
    WorkflowDefinition,
    authenticate_user_credentials,
    build_output_filename,
    build_xlsx_from_content,
    docx_template_for,
    resolve_template_file,
    read_any_file,
    html_or_text_to_markdown,
)
from docx_template import build_docx_from_template


def _authenticate_cli_user(username, password, as_json=False):
    with app.app_context():
        user, err_msg, _ = authenticate_user_credentials(username, password, source="CLI")
        if not user:
            if as_json:
                print(json.dumps({"status": "error", "error": err_msg}))
            else:
                print(f"Authentication Error: {err_msg}", file=sys.stderr)
            return None
        return user.username


def _list_artefacts(as_json=False):
    with app.app_context():
        formats = FormatConfig.query.filter_by(enabled=True).order_by(FormatConfig.name).all()
        items = [
            {
                "id": f.id,
                "name": f.name,
                "usage": f.usage,
                "type": f.type,
                "default_ai_model": f.default_ai_model or "",
                "default_output_type": f.default_output_type or "html",
                "default_output_filename": f.default_output_filename or "",
                "target_language": f.target_language or "",
                "enable_dlp": bool(f.enable_dlp),
                "template_path": f.template_path or "",
            }
            for f in formats
        ]
    if as_json:
        print(json.dumps({"artefacts": items}, indent=2))
    else:
        for it in items:
            print(
                f"{it['name']} (type={it['type']}, output={it['default_output_type']}, "
                f"model={it['default_ai_model'] or 'Auto'}, dlp={it['enable_dlp']})"
            )


def _list_models(as_json=False):
    with app.app_context():
        active_provider = AiProvider.query.filter_by(is_active=True).first()
        q = ModelConfig.query.filter_by(enabled=True)
        if active_provider:
            q = q.filter_by(provider_id=active_provider.id)
        models = q.order_by(ModelConfig.name).all()
        items = [
            {
                "id": m.id,
                "name": m.name,
                "thinking_level": m.thinking_level or "Medium",
                "is_default": bool(m.is_default),
                "description": m.description or "",
            }
            for m in models
        ]
    if as_json:
        print(json.dumps({"models": items}, indent=2))
    else:
        for it in items:
            default_tag = " [default]" if it["is_default"] else ""
            print(f"{it['id']}: {it['name']} ({it['thinking_level']}){default_tag}")


def _list_workflows(as_json=False):
    with app.app_context():
        wfs = WorkflowDefinition.query.filter_by(is_enabled=True).order_by(WorkflowDefinition.id).all()
        items = [
            {
                "id": w.id,
                "name": w.name,
                "description": w.description or "",
                "meta_prompt": w.meta_prompt or "",
                "created_by": w.created_by or "admin",
            }
            for w in wfs
        ]
    if as_json:
        print(json.dumps({"workflows": items}, indent=2))
    else:
        for it in items:
            print(f"[{it['id']}] {it['name']} - {it['description']}")


def _read_input_source(input_path, inline_code):
    if inline_code is not None:
        return inline_code, "inline_input"
    if input_path == "-":
        return sys.stdin.read(), "stdin"
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Input file not found: {input_path}")
    if input_path.lower().endswith((".docx", ".pdf", ".xlsx", ".csv", ".zip")):
        text = read_any_file(input_path)
    else:
        with open(input_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    return text or "", os.path.basename(input_path)


def _read_reference_files(ref_paths):
    refs = []
    for rp in ref_paths or []:
        if not os.path.exists(rp):
            raise FileNotFoundError(f"Reference file not found: {rp}")
        content = read_any_file(rp) if rp.lower().endswith((".docx", ".pdf", ".xlsx", ".csv", ".zip")) else open(
            rp, "r", encoding="utf-8", errors="ignore"
        ).read()
        refs.append({"name": os.path.basename(rp), "content": content or ""})
    return refs


def _make_basic_auth_header(username, password):
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _call_remote_rest_api(api_url, endpoint, username, password, payload=None, method="POST"):
    url = f"{api_url.rstrip('/')}{endpoint}"
    headers = {
        "Authorization": _make_basic_auth_header(username, password),
        "Content-Type": "application/json",
    }
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"error": body or str(e)}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="OpusNexus AI CLI - Trigger conversions or workflows using Basic Authentication."
    )
    parser.add_argument("-u", "--user", default=os.environ.get("OPUSNEXUS_USER", ""), help="OpusNexus username (or set OPUSNEXUS_USER).")
    parser.add_argument("-p", "--password", default=os.environ.get("OPUSNEXUS_PASSWORD", ""), help="OpusNexus password (or set OPUSNEXUS_PASSWORD).")
    parser.add_argument("--api-url", default=os.environ.get("OPUSNEXUS_API_URL", ""), help="Optional remote OpusNexus REST API base URL (e.g. http://localhost:8080).")
    parser.add_argument("-i", "--input", help="Path to input file, or '-' to read from stdin.")
    parser.add_argument("--code", help="Inline source code/text to convert (alternative to --input).")
    parser.add_argument(
        "-f", "--artefact", "--format", "--action",
        dest="artefact",
        help="Artefact Type name configured in OpusNexus AI (e.g. 'L3 Java', 'BRD').",
    )
    parser.add_argument(
        "-w", "--workflow",
        help="Workflow name or ID configured in OpusNexus Workflow Manager to process the artefact.",
    )
    parser.add_argument("-o", "--output", help="Output file path. Auto-generated if omitted.")
    parser.add_argument("--stdout", action="store_true", help="Write converted text output to stdout.")
    parser.add_argument(
        "--output-type",
        help="Override output type (html, docx, xlsx, md, txt, java, py, etc.).",
    )
    parser.add_argument("-m", "--model", help="Override AI model name or numeric ID.")
    parser.add_argument("--thinking-level", choices=["Low", "Medium", "High"], help="Override thinking level.")
    parser.add_argument("--instructions", default="", help="Additional instructions for the conversion or workflow.")
    parser.add_argument("--language", help="Override target output language.")
    parser.add_argument("-r", "--reference", action="append", default=[], help="Additional reference file path (repeatable).")
    parser.add_argument("--compile-script", help="Override compile script command when running a workflow.")
    parser.add_argument("--repo-script", help="Override GitHub/repository push script command when running a workflow.")
    parser.add_argument("--email", help="Override recipient email address when running a workflow.")
    parser.add_argument("--server-path", help="Server workspace file or folder path for the workflow Upload step to pick up.")
    parser.add_argument("--list-artefacts", action="store_true", help="List enabled Artefact Types and exit.")
    parser.add_argument("--list-models", action="store_true", help="List enabled AI models for the active provider and exit.")
    parser.add_argument("--list-workflows", action="store_true", help="List enabled Workflows and exit.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")

    args = parser.parse_args(argv)

    # Enforce Basic Authentication for all CLI operations: only known users are allowed
    auth_user = _authenticate_cli_user(args.user, args.password, as_json=args.json)
    if not auth_user:
        return 1

    if args.list_artefacts:
        _list_artefacts(as_json=args.json)
        return 0
    if args.list_models:
        _list_models(as_json=args.json)
        return 0
    if args.list_workflows:
        _list_workflows(as_json=args.json)
        return 0

    if not args.artefact and not args.workflow:
        parser.error("Either --artefact (-f) or --workflow (-w) is required.")
    if not args.workflow and not args.input and args.code is None:
        parser.error("Either --input (-i) or --code must be provided.")

    try:
        if args.input or args.code is not None:
            source_text, source_name = _read_input_source(args.input, args.code)
        else:
            source_text, source_name = "", ""
        extra_refs = _read_reference_files(args.reference)
    except Exception as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

    basic_hdr = _make_basic_auth_header(args.user, args.password)

    # -----------------------------------------------------------------------
    # Mode A: Execute a Workflow (--workflow)
    # -----------------------------------------------------------------------
    if args.workflow:
        wf_payload = {
            "workflow": args.workflow,
            "trigger_source": "CLI",
            "code": source_text,
            "source_name": source_name,
            "input_file_path": args.server_path or "",
            "input_files": [{"name": source_name, "content": source_text}] if source_text else [],
            "artefact": args.artefact or "",
            "model": args.model or "",
            "instructions": args.instructions or "",
            "output_type": args.output_type or "",
            "compile_script": args.compile_script or "",
            "repo_script": args.repo_script or "",
            "recipient": args.email or "",
            "source_references": extra_refs,
        }
        if args.api_url:
            status_code, result = _call_remote_rest_api(
                args.api_url, "/api/v1/workflows/execute", args.user, args.password, wf_payload
            )
        else:
            with app.app_context():
                with app.test_client() as client:
                    resp = client.post(
                        "/api/v1/workflows/execute",
                        json=wf_payload,
                        headers={"Authorization": basic_hdr},
                    )
                    status_code = resp.status_code
                    result = resp.get_json(silent=True) or {}

        if status_code != 200 or result.get("status") == "error" or result.get("error"):
            err = result.get("error") or f"Workflow execution failed with HTTP {status_code}"
            if args.json:
                print(json.dumps({"status": "error", "error": err}))
            else:
                print(f"Error: {err}", file=sys.stderr)
            return 1

        run_info = result.get("run") or {}
        run_ctx = run_info.get("context") or {}
        output_text = run_ctx.get("output_text") or ""

        if args.output and output_text:
            out_abs = os.path.abspath(args.output)
            os.makedirs(os.path.dirname(out_abs), exist_ok=True)
            with open(out_abs, "w", encoding="utf-8") as f:
                f.write(output_text)

        if args.json:
            print(json.dumps(result, indent=2))
        elif args.stdout:
            print(output_text)
        else:
            print(
                f"Workflow '{run_info.get('workflow_name')}' (Run ID: {run_info.get('run_uid')}) "
                f"-> Status: {run_info.get('status')} | Total Elapsed: {run_info.get('total_elapsed_display') or run_ctx.get('total_elapsed_display') or 'N/A'}"
            )
            print(f"  Run Start: {run_info.get('started_at')} | Run End: {run_info.get('completed_at') or 'In Progress'}")
            if run_ctx.get("saved_path"):
                print(f"  Saved Artefact Path: {run_ctx.get('saved_path')}")
            if run_info.get("status") == "WaitingApproval" and run_info.get("review_url"):
                print(f"  Waiting for Human Document Review at: {run_info.get('review_url')}")
            for lg in run_info.get("logs") or []:
                timing = f"Start: {lg.get('start_time') or lg.get('started_at') or 'N/A'} | End: {lg.get('end_time') or lg.get('ended_at') or 'N/A'} | Elapsed: {lg.get('elapsed_display') or '0 ms'}"
                print(f"  [{lg.get('status')}] {lg.get('node_label')} ({timing}): {lg.get('details')}")
        return 0

    # -----------------------------------------------------------------------
    # Mode B: Execute Nexus Studio / Artefact Conversion (--artefact)
    # -----------------------------------------------------------------------
    with app.app_context():
        fmt = FormatConfig.query.filter_by(name=args.artefact).first()
        if not fmt:
            err = f"Artefact Type '{args.artefact}' not found."
            if args.json:
                print(json.dumps({"status": "error", "error": err}))
            else:
                print(f"Error: {err}", file=sys.stderr)
            return 1

        model_val = args.model or fmt.default_ai_model or "Auto"
        model_id = None
        if str(model_val).isdigit():
            model_id = int(model_val)
            m_cfg = db.session.get(ModelConfig, model_id)
            if m_cfg:
                model_val = m_cfg.name

        language = args.language if args.language is not None else (fmt.target_language or "")
        output_type = (args.output_type or fmt.default_output_type or "html").lower().lstrip(".")
        source_refs = list(fmt.default_references or []) + extra_refs

        payload = {
            "artefact": fmt.name,
            "code": source_text,
            "source_name": source_name,
            "model": model_val,
            "model_id": model_id,
            "instructions": args.instructions or "",
            "language": language,
            "output_type": output_type,
            "source_references": source_refs,
        }
        if args.thinking_level:
            payload["thinking_level"] = args.thinking_level

        if args.api_url:
            status_code, result = _call_remote_rest_api(
                args.api_url, "/api/v1/studio/convert", args.user, args.password, payload
            )
        else:
            with app.test_client() as client:
                resp = client.post(
                    "/api/v1/studio/convert",
                    json=payload,
                    headers={"Authorization": basic_hdr},
                )
                status_code = resp.status_code
                result = resp.get_json(silent=True) or {}

        if status_code != 200 or result.get("error"):
            err = result.get("error") or f"Conversion failed with HTTP {status_code}"
            if args.json:
                print(json.dumps({"status": "error", "error": err}))
            else:
                print(f"Error: {err}", file=sys.stderr)
            return 1

        converted_output = result.get("output") or result.get("output_text") or ""
        out_path = args.output
        if not out_path and not args.stdout:
            suggested = result.get("recommended_filename")
            fixed_ext = result.get("recommended_filename_fixed_ext") or ""
            if not suggested:
                suggested, fixed_ext = build_output_filename(
                    fmt, fmt.name, source_name=source_name, ext=output_type
                )
            ext_to_use = fixed_ext or output_type
            if ext_to_use and not suggested.lower().endswith(f".{ext_to_use.lower()}"):
                suggested = f"{suggested}.{ext_to_use}"
            out_path = os.path.abspath(suggested)

        if out_path:
            ext = os.path.splitext(out_path)[1].lower().lstrip(".") or output_type
            out_dir = os.path.dirname(os.path.abspath(out_path))
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            if ext == "docx":
                tpl = docx_template_for(resolve_template_file(fmt.template_path))
                docx_bytes = build_docx_from_template(
                    converted_output, tpl, title=os.path.splitext(os.path.basename(out_path))[0], author=auth_user
                )
                with open(out_path, "wb") as f:
                    f.write(docx_bytes)
            elif ext == "xlsx":
                xlsx_bytes = build_xlsx_from_content(converted_output)
                with open(out_path, "wb") as f:
                    f.write(xlsx_bytes)
            elif ext in ("md", "markdown"):
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(html_or_text_to_markdown(converted_output))
            else:
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(converted_output)

        if args.json:
            print(
                json.dumps(
                    {
                        "status": "success",
                        "user": auth_user,
                        "artefact": fmt.name,
                        "output_file": out_path,
                        "output": converted_output if args.stdout else None,
                        "usage": result.get("usage"),
                        "notes": result.get("notes") or result.get("ai_notes") or "",
                    },
                    indent=2,
                )
            )
        elif args.stdout:
            print(converted_output)
        else:
            print(f"Converted '{source_name}' using '{fmt.name}' (user: {auth_user}) -> {out_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

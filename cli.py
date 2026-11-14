#!/usr/bin/env python3
"""OpusNexus AI Command-Line Execution Tool.

Allows workflow software (CI/CD, Airflow, Jenkins, cron, shell scripts) to
trigger document/code conversions from the command line while using the
Artefact Type settings (guardrails, templates, DLP, default model, target
language, output type, output filename pattern, and default references)
configured in OpusNexus AI.
"""

import argparse
import json
import os
import sys

from app import (
    app,
    FormatConfig,
    ModelConfig,
    AiProvider,
    build_output_filename,
    build_xlsx_from_content,
    docx_template_for,
    resolve_template_file,
    read_any_file,
    html_or_text_to_markdown,
)
from docx_template import build_docx_from_template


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


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="OpusNexus AI CLI - Trigger conversions using configured Artefact Type settings."
    )
    parser.add_argument("-i", "--input", help="Path to input file, or '-' to read from stdin.")
    parser.add_argument("--code", help="Inline source code/text to convert (alternative to --input).")
    parser.add_argument(
        "-f", "--artefact", "--format", "--action",
        dest="artefact",
        help="Artefact Type name configured in OpusNexus AI (e.g. 'L3 Java').",
    )
    parser.add_argument("-o", "--output", help="Output file path. Auto-generated if omitted.")
    parser.add_argument("--stdout", action="store_true", help="Write converted text output to stdout.")
    parser.add_argument(
        "--output-type",
        help="Override output type (html, docx, xlsx, md, txt, etc.). Defaults to Artefact Type setting.",
    )
    parser.add_argument("-m", "--model", help="Override AI model name or numeric ID.")
    parser.add_argument("--thinking-level", choices=["Low", "Medium", "High"], help="Override thinking level.")
    parser.add_argument("--instructions", default="", help="Additional instructions for the conversion.")
    parser.add_argument("--language", help="Override target output language.")
    parser.add_argument("-r", "--reference", action="append", default=[], help="Additional reference file path (repeatable).")
    parser.add_argument("-u", "--user", default="cli", help="Username for audit and AI usage logging (default: cli).")
    parser.add_argument("--list-artefacts", action="store_true", help="List enabled Artefact Types and exit.")
    parser.add_argument("--list-models", action="store_true", help="List enabled AI models for the active provider and exit.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")

    args = parser.parse_args(argv)

    if args.list_artefacts:
        _list_artefacts(as_json=args.json)
        return 0
    if args.list_models:
        _list_models(as_json=args.json)
        return 0

    if not args.artefact:
        parser.error("--artefact is required unless --list-artefacts or --list-models is specified.")
    if not args.input and args.code is None:
        parser.error("Either --input or --code must be provided.")

    try:
        source_text, source_name = _read_input_source(args.input, args.code)
        extra_refs = _read_reference_files(args.reference)
    except Exception as exc:
        if args.json:
            print(json.dumps({"status": "error", "error": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1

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
            m_cfg = ModelConfig.query.get(model_id)
            if m_cfg:
                model_val = m_cfg.name

        language = args.language if args.language is not None else (fmt.target_language or "")
        output_type = (args.output_type or fmt.default_output_type or "html").lower().lstrip(".")

        # Combine artefact default references (if any) with CLI --reference files
        source_refs = list(fmt.default_references or []) + extra_refs

        payload = {
            "username": args.user,
            "module": "CLI",
            "code": source_text,
            "source_name": source_name,
            "action": fmt.name,
            "model": model_val,
            "model_id": model_id,
            "instructions": args.instructions or "",
            "language": language,
            "source_references": source_refs,
            "enableDlp": bool(fmt.enable_dlp),
        }
        if args.thinking_level:
            payload["thinking_level"] = args.thinking_level

        with app.test_client() as client:
            with client.session_transaction() as sess:
                sess["username"] = args.user
                sess["roles"] = ["Admin"]
            resp = client.post("/api/convert", json=payload)
            result = resp.get_json(silent=True) or {}

        if resp.status_code != 200 or result.get("error"):
            err = result.get("error") or f"Conversion failed with HTTP {resp.status_code}"
            if args.json:
                print(json.dumps({"status": "error", "error": err}))
            else:
                print(f"Error: {err}", file=sys.stderr)
            return 1

        converted_output = result.get("output_text") or ""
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

        # Determine final export format from explicit output path extension or output_type
        if out_path:
            ext = os.path.splitext(out_path)[1].lower().lstrip(".") or output_type
            out_dir = os.path.dirname(os.path.abspath(out_path))
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            if ext == "docx":
                tpl = docx_template_for(resolve_template_file(fmt.template_path))
                docx_bytes = build_docx_from_template(
                    converted_output, tpl, title=os.path.splitext(os.path.basename(out_path))[0], author=args.user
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
                        "artefact": fmt.name,
                        "output_file": out_path,
                        "output": converted_output if args.stdout else None,
                        "usage": result.get("usage"),
                        "notes": result.get("ai_notes") or "",
                    },
                    indent=2,
                )
            )
        elif args.stdout:
            print(converted_output)
        else:
            print(f"Converted '{source_name}' using '{fmt.name}' -> {out_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

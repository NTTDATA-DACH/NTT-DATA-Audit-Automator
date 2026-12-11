# src/main.py
import argparse
import logging
import asyncio
from pathlib import Path

from .config import load_config_from_env
from .constants import BUILD_VERSION
from .logging_setup import setup_logging
from .clients.gcs_client import GcsClient
from .clients.rag_client import RagClient
from .clients.ai_client import AiClient
from .audit.controller import AuditController
from .audit.docx_exporter import export_report_to_docx, generate_redline_docx
from .audit.report_generator import ReportGenerator
from .audit.report_finalizer import ReportFinalizer
from .audit.report_validator import validate_bsi_report

async def main_async():
    """
    Asynchronous main function to handle all pipeline operations.
    """
    parser = argparse.ArgumentParser(
        description="BSI Grundschutz Audit Automation Pipeline."
    )
    parser.add_argument(
        '--version',
        action='version',
        version=f"NTT DATA Audit Automator {BUILD_VERSION}",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    
    group.add_argument(
        '--scan-previous-report',
        action='store_true',
        help='Run the stage to scan a previous audit report.'
    )
    group.add_argument(
        '--run-gs-check-extraction',
        action='store_true',
        help='Run only the Grundschutz-Check data extraction and mapping stage.'
    )
    group.add_argument(
        '--run-stage',
        type=str,
        help='Run a single audit stage (e.g., --run-stage Chapter-1).'
    )
    group.add_argument(
        '--run-all-stages',
        action='store_true',
        help='Run all audit generation stages sequentially.'
    )
    group.add_argument(
        '--generate-report',
        action='store_true',
        help='Assemble the final report from completed stage stubs.'
    )
    group.add_argument(
        '--finalize-report',
        nargs='?',
        const='',
        metavar='REPORT_PATH',
        help=('Final stage over an assembled (and edited) report: merge duplicate findings, assign '
              'the final numbers and write them into the chapter texts. Takes the bucket path of '
              'the report (e.g. output/results/report_261019.json); without it the newest '
              'output/results/report_*.json is used. Writes <report>_final.json.')
    )

    group.add_argument(
        '--validate-report',
        type=str,
        metavar='REPORT_JSON',
        help='Validate a local or GCS report JSON against all BSI pre-submission invariants.'
    )
    group.add_argument(
        '--export-docx',
        type=str,
        metavar='REPORT_JSON',
        help='Export a validated local or GCS report JSON into the official BSI V 3.0 Word template.'
    )

    parser.add_argument(
        '--propose-ag-split',
        action='store_true',
        help=('With --finalize-report: do not carry out the split of collective AGs (small Teilbefunde '
              'become single recommendations, the major ones stay the AG); only list each split as a '
              'proposal in the finalize log.')
    )
    parser.add_argument(
        '--proofread-notes',
        choices=['preview', 'apply'],
        default=None,
        help='With --finalize-report: run token-safe AI proofreading over 5.5.2/5.6.2 notes (preview in log or apply).'
    )
    parser.add_argument(
        '--docx-output',
        type=str,
        default=None,
        help='With --export-docx: output .docx file path (defaults to <report_stem>.docx).'
    )
    parser.add_argument(
        '--redline-against',
        type=str,
        default=None,
        metavar='PREVIOUS_DOCX',
        help='With --export-docx: also generate an OpenXML Track-Changes *_Redline.docx against PREVIOUS_DOCX.'
    )
    parser.add_argument(
        '--allow-incomplete',
        action='store_true',
        help='With --export-docx: export a draft DOCX even if pre-submission blockers remain.'
    )
    parser.add_argument(
        '--force',
        action='store_true',
        help='Force re-running of completed stages and re-classification of source documents.'
    )

    args = parser.parse_args()

    # Local-file validation and DOCX export work offline with zero GCP credentials!
    if args.validate_report and Path(args.validate_report).is_file():
        import json as _json
        import sys as _sys
        report = _json.loads(Path(args.validate_report).read_text(encoding='utf-8'))
        res = validate_bsi_report(report, strict=False)
        print(_json.dumps(res.as_dict(), ensure_ascii=False, indent=2))
        if not res.ok:
            _sys.exit(1)
        return

    if args.export_docx and Path(args.export_docx).is_file():
        import json as _json
        logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
        src_path = Path(args.export_docx)
        report = _json.loads(src_path.read_text(encoding='utf-8'))
        out_docx = Path(args.docx_output) if args.docx_output else src_path.with_suffix('.docx')
        export_report_to_docx(report, out_docx, allow_incomplete=args.allow_incomplete)
        if args.redline_against:
            red_out = out_docx.with_name(f"{out_docx.stem}_Redline.docx")
            generate_redline_docx(args.redline_against, out_docx, red_out)
        return

    config = load_config_from_env()
    setup_logging(config)

    gcs_client = GcsClient(config)
    ai_client = AiClient(config, gcs_client=gcs_client)

    if args.validate_report:
        import json as _json
        import sys as _sys
        report = await gcs_client.read_json_async(args.validate_report)
        res = validate_bsi_report(report, strict=False)
        print(_json.dumps(res.as_dict(), ensure_ascii=False, indent=2))
        if not res.ok:
            _sys.exit(1)
        return

    if args.export_docx:
        report = await gcs_client.read_json_async(args.export_docx)
        stem = Path(args.export_docx.rsplit("/", 1)[-1]).stem
        out_docx = Path(args.docx_output) if args.docx_output else Path(f"{stem}.docx")
        export_report_to_docx(report, out_docx, allow_incomplete=args.allow_incomplete)
        if args.redline_against:
            red_out = out_docx.with_name(f"{out_docx.stem}_Redline.docx")
            generate_redline_docx(args.redline_against, out_docx, red_out)
        return

    if args.generate_report:
        logging.info("Starting final report assembly...")
        generator = ReportGenerator(config, gcs_client)
        await generator.assemble_report()
        return

    if args.finalize_report is not None:
        logging.info("Starting final report stage (duplicates, numbers, references)...")
        pr_mode = None if args.proofread_notes is None else (args.proofread_notes == 'apply')
        finalizer = ReportFinalizer(
            config, gcs_client, ai_client,
            apply_ag_split=not args.propose_ag_split,
            proofread_notes=pr_mode,
        )
        await finalizer.run(args.finalize_report or None)
        return
        
    # For all other tasks, we need the RagClient (Document Finder)
    logging.info("Initializing Document Finder Client...")
    try:
        rag_client = await RagClient.create(config, gcs_client, ai_client, force_remap=args.force)
    except Exception as e:
        logging.critical(f"Failed to initialize the Document Finder client. This can happen if no source documents are present. Error: {e}", exc_info=True)
        exit(1)

    controller = AuditController(config, gcs_client, ai_client, rag_client)

    if args.scan_previous_report:
        await controller.run_single_stage("Scan-Report", force_overwrite=args.force)
    elif args.run_gs_check_extraction:
        await controller.run_single_stage("Grundschutz-Check-Extraction", force_overwrite=args.force)
    elif args.run_stage:
        await controller.run_single_stage(args.run_stage, force_overwrite=args.force)
    elif args.run_all_stages:
        await controller.run_all_stages(force_overwrite=args.force)


def main():
    """
    Main entry point for the BSI Audit Automator.
    Parses command-line arguments and runs the appropriate async task.
    """
    try:
        asyncio.run(main_async())
        logging.info("Pipeline step completed successfully.")
    except Exception as e:
        logging.critical(f"A critical error occurred in the pipeline: {e}", exc_info=True)
        exit(1)

if __name__ == "__main__":
    main()

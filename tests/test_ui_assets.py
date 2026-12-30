"""Guard the local UI assets: pin the vendored Vue build and forbid XSS sinks."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "app" / "ui"


def test_required_ui_assets_exist() -> None:
    for name in (
        "index.html",
        "app.js",
        "theme.js",
        "styles.css",
        "vendor/vue.global.prod.js",
    ):
        assert (UI / name).is_file(), name


def test_vendored_vue_hash_matches_manifest() -> None:
    bundle = UI / "vendor" / "vue.global.prod.js"
    # Hash the upstream LF form even if the checkout converted line endings.
    digest = hashlib.sha256(bundle.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    manifest = (UI / "vendor" / "SOURCE.txt").read_text(encoding="utf-8")
    assert "Vue 3.5.44" in manifest
    assert digest in manifest
    assert (UI / "vendor" / "LICENSE.vue").is_file()


def test_page_has_restrictive_csp_and_no_remote_assets() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    assert 'http-equiv="Content-Security-Policy"' in html
    assert "connect-src 'none'" in html
    # Vue's in-DOM template compiler needs eval; everything else is local.
    assert "'unsafe-eval'" in html
    for name in ("index.html", "app.js", "theme.js", "styles.css"):
        text = (UI / name).read_text(encoding="utf-8")
        assert "http://" not in text
        assert "https://" not in text


def test_about_dialog_shows_version_and_data_location() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "关于发票管家" in html
    assert "boot.database_version" in html
    assert "boot.frozen" in html
    assert "boot.data_dir" in html
    assert "showAboutModal" in html
    assert "openAboutFromMenu" in script
    assert "showAboutModal: false" in script


def test_invoice_corrections_are_wired_and_auditable() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "保存修正" in html
    assert "确认无误" in html
    assert "修正记录" in html
    assert "规则分类" in html
    # Rule names come from user input; the toast must interpolate, not render HTML.
    assert "{{ toast.message }}" in html
    assert "update_invoice" in script
    assert "get_invoice" in script
    assert "confirm_invoice" in script


def test_pool_shows_company_and_quick_category_editing() -> None:
    """Imported rows must expose buyer company and a one-click category fix."""
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "row.buyer_name" in html
    assert "购买方（发票抬头公司）" in html
    assert "startCategoryEdit" in html
    assert "startCategoryEdit" in script
    assert "commitCategory" in script
    assert "categoryChoices" in script
    assert "update_invoice" in script
    # A successful import switches the pool to the new batch and reopens it.
    assert "String(data.batch_id)" in script
    assert "this.poolVisible = true" in script


def test_database_backup_is_wired_to_the_bridge() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "数据备份" in html
    assert "立即备份" in html
    assert "恢复此备份" in html
    assert "showBackupModal" in script
    for bridge in (
        "list_backups",
        "create_backup",
        "restore_backup",
        "open_backup_folder",
    ):
        assert bridge in script, bridge
    # Restoring swaps row ids, so the handler must drop anything that cached them.
    start = script.index("async restoreBackup(")
    body = script[start : script.index("\n    },", start)]
    for reset in (
        "this.preview = null",
        "this.selected = []",
        "this.report = null",
        "this.lines = []",
        "this.backupsBusy = false",
    ):
        assert reset in body, reset


def test_rule_management_is_wired_to_the_bridge() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "分类规则" in html
    assert "应用到历史" in html
    assert "openRulesModal" in script
    assert "list_rules" in script
    assert "set_rule_enabled" in script
    assert "preview_rule_backfill" in script
    assert "apply_rule_backfill" in script
    assert "delete_rule" in script
    # The backend enforces preview-before-apply via a token; the UI must pass
    # that token through rather than calling apply directly.
    assert "preview.token" in script
    # Seller names are untrusted PDF text; confirmation dialogs use the
    # sanitizer instead of interpolating raw values.
    assert "displayText" in script
    assert "displayText(rule.pattern" in script
    # Unicode categories cover bidi marks and format characters beyond the
    # ranges an explicit list would catch.
    assert "\\p{Cf}" in script


def test_export_result_is_wired_to_the_bridge() -> None:
    """Exports take a long time; the result must stay open with the paths."""
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "exportResult" in html
    assert "打开文件夹" in html
    assert "openExportFolder" in html
    assert "open_output_folder" in script
    assert "this.exportResult = {" in script
    assert "openExportFolder()" in script


def test_invoice_text_is_never_rendered_as_html() -> None:
    """Parsed PDF text is untrusted; the UI must only interpolate it."""
    for name in ("index.html", "app.js"):
        text = (UI / name).read_text(encoding="utf-8")
        for sink in ("v-html", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            assert sink not in text, f"{name} uses {sink}"


def test_folder_picker_is_wired_to_the_bridge() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "浏览…" in html
    assert "pickFolder" in html
    assert "pick_folder" in script
    assert "pickingFolder" in script


def test_theme_switch_is_local_and_applied_before_paint() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    theme = (UI / "theme.js").read_text(encoding="utf-8")
    css = (UI / "styles.css").read_text(encoding="utf-8")
    # theme.js must run before the stylesheet so there is no light flash.
    assert html.index('src="theme.js"') < html.index('href="styles.css"')
    assert "invoicedesk.theme" in theme
    assert "localStorage" in theme
    assert "matchMedia" in theme
    assert "setAttribute('data-theme'" in theme
    assert "cycle" in theme
    # The data-theme attribute is the single source; no duplicate media block.
    assert ':root[data-theme="dark"]' in css
    assert "prefers-color-scheme" not in css
    assert "cycleTheme" in script
    assert "Ctrl+Shift+D" in html


def test_dashboard_is_wired_to_the_bridge() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "汇总看板" in html
    assert "分类分布" in html
    assert "月度分布" in html
    assert "¥{{ dashboard.total }}" in html
    assert "openDashboard" in script
    assert "dashboardLoading" in script
    assert "await this.call('dashboard'" in script
    assert "barPercent" in script
    assert "categoryMax" in script
    assert "monthMax" in script


def test_keyboard_shortcuts_are_wired() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "快捷键" in html
    assert "Ctrl</kbd> + <kbd>K" in html
    assert "Ctrl</kbd> + <kbd>D" in html
    assert "Ctrl</kbd> + <kbd>E" in html
    assert "F1" in html
    assert "onKeydown" in script
    assert "event.ctrlKey || event.metaKey" in script
    assert "focusSearch" in script
    assert "ref=\"searchInput\"" in html
    # Escape must close the newest overlays before the older ones.
    assert script.index("showShortcutsModal) this.showShortcutsModal = false") < script.index(
        "showDashboardModal) this.showDashboardModal = false"
    )


def test_import_and_export_are_prominent_and_wired() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    css = (UI / "styles.css").read_text(encoding="utf-8")
    # Both are primary quick actions in the top bar, with the export choices
    # reachable from one visible menu.
    assert 'class="btn action import"' in html
    assert 'class="btn action export export-main"' in html
    assert "导出报销单" in html
    assert "导出证据包" in html
    assert "exportReportFromMenu" in script
    assert "exportEvidenceFromMenu" in script
    assert ".btn.action.import" in css
    assert ".btn.action.export" in css


def test_import_modal_offers_recent_folders() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "最近用过的文件夹" in html
    assert "recent_import_paths" in script
    assert "folderName" in script
    assert "openImportModal" in script


def _extract_method(script: str, signature: str) -> str:
    """Return a method's source bounded by its 4-space-indented closing brace.

    Vue option methods live at one indentation level, so the first line that
    is exactly ``    },`` after the signature ends the method — no brace
    counting, so braces inside strings or template literals cannot confuse it.
    """
    lines = script.splitlines()
    start = next(
        index
        for index, line in enumerate(lines)
        if line.strip().startswith(signature)
    )
    for end in range(start + 1, len(lines)):
        if lines[end] == "    },":
            block = lines[start : end + 1]
            block[-1] = block[-1].rstrip(",")
            return "\n".join(block)
    raise AssertionError(f"method not found: {signature}")


def _run_node(program: str):
    # Missing node fails loudly: a silent skip would drop the behaviour checks.
    node = shutil.which("node")
    assert node is not None, "node is required for the UI behaviour tests"
    completed = subprocess.run(
        [node, "-e", program],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    return json.loads(completed.stdout)


def test_reimport_restores_deleted_records_from_the_confirmation() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    # A zero-new-file folder with archived rows is no longer a dead end: the
    # confirmation offers the restore, and new-file imports can opt in.
    assert "restore_candidates" in html
    assert "restore_candidates" in script
    assert "importRestore" in html
    assert "importRestore" in script
    assert "已删除/已归档记录" in html
    assert "已恢复" in script
    # The opt-in checkbox resets whenever the plan is opened, submitted or
    # cleared, so a previous tick can never leak into the next import.
    assert "this.importRestore = false" in script


def test_import_message_covers_restore_outcomes() -> None:
    script = (UI / "app.js").read_text(encoding="utf-8")
    method = _extract_method(script, "importMessage(data)")
    cases = [
        {"invoices_imported": 0, "restored": 3},
        {
            "invoices_imported": 2,
            "invoices_duplicate": 1,
            "invoices_conflict": 0,
            "needs_review": 1,
            "amount": "10.00",
            "restored": 4,
        },
        {
            "invoices_imported": 0,
            "restored": 3,
            "reparsed": 2,
            "reparse_failed": 1,
            "cancelled": True,
        },
        {"invoices_imported": 0, "restored": 1, "reparse_failed": 0},
        {"invoices_imported": 0, "restored": 0},
        {"invoices_imported": 1, "restored": 2, "restore_failed": 1},
        {"invoices_imported": 0, "restored": 0, "restore_failed": 2},
        {"invoices_imported": 0, "restored": 0, "cancelled": True},
    ]
    messages = _run_node(
        f"function {method}\n"
        f"const cases = {json.dumps(cases, ensure_ascii=False)};\n"
        "console.log(JSON.stringify(cases.map((c) => importMessage(c))));\n"
    )
    assert messages[0] == "已恢复 3 条已删除/已归档记录到发票池。"
    assert messages[1].startswith("导入完成：新增 2 张")
    assert "已恢复已删除/已归档记录 4 条" in messages[1]
    assert "已恢复 3 条" in messages[2]
    assert "已自动补识别旧记录 2 张" in messages[2]
    assert "仍有 1 张未识别" in messages[2]
    assert "已提前停止补识别" in messages[2]
    assert messages[3] == "已恢复 1 条已删除/已归档记录到发票池。"
    assert messages[4].startswith("导入完成：新增 0 张")
    assert "已恢复" not in messages[4]
    assert "有 1 条未能恢复" in messages[5]
    # A restore-only run where every restore failed must not claim success.
    assert "导入完成" not in messages[6]
    assert "有 2 条未能恢复" in messages[6]
    assert "导入完成" not in messages[7]
    assert messages[7] == "已取消，恢复未执行。"


def test_import_confirmation_gating_covers_restore() -> None:
    script = (UI / "app.js").read_text(encoding="utf-8")
    work = _extract_method(script, "hasImportWork(plan)")
    choice = _extract_method(script, "restoreChoice(plan, optIn)")
    result = _run_node(
        f"function {work}\nfunction {choice}\n"
        "const plans = [\n"
        "  {new_files: 0, reparse_candidates: 0, restore_candidates: 3},\n"
        "  {new_files: 0, reparse_candidates: 0, restore_candidates: 0},\n"
        "  {new_files: 0, reparse_candidates: 2, restore_candidates: 0},\n"
        "  {new_files: 2, reparse_candidates: 0, restore_candidates: 3},\n"
        "];\n"
        "console.log(JSON.stringify({\n"
        "  work: plans.map((plan) => hasImportWork(plan)),\n"
        "  choices: [\n"
        "    restoreChoice(plans[0], false),\n"
        "    restoreChoice(plans[3], false),\n"
        "    restoreChoice(plans[3], true),\n"
        "    restoreChoice(plans[1], false),\n"
        "    restoreChoice(plans[2], false),\n"
        "  ],\n"
        "}));\n"
    )
    # A restore-only folder is no longer refused; a truly empty one still is.
    assert result["work"] == [True, False, True, True]
    # No new files with restore candidates: the restore is the whole action.
    # With new files it only happens when the opt-in checkbox was ticked, and
    # a plan without restore candidates never sends restore=True.
    assert result["choices"] == [True, False, True, False, False]


def test_confirm_import_sends_the_restore_choice_to_the_bridge() -> None:
    script = (UI / "app.js").read_text(encoding="utf-8")
    confirm = _extract_method(script, "async confirmImport()")
    confirm_fn = "async function " + confirm.lstrip().replace("async ", "", 1)
    choice = _extract_method(script, "restoreChoice(plan, optIn)")
    calls = _run_node(
        f"function {choice}\n{confirm_fn}\n"
        "(async () => {\n"
        "  const calls = [];\n"
        "  const base = {\n"
        "    restoreChoice,\n"
        "    notify() {}, importMessage: () => '', showImportModal: true, busy: '',\n"
        "    importForm: {path: 'p', label: 'l'},\n"
        "    async runImport(...args) {\n"
        "      calls.push(args);\n"
        "      return {invoices_imported: 0, restored: 1};\n"
        "    },\n"
        "  };\n"
        "  const plans = [\n"
        "    {token: 't0', new_files: 0, restore_candidates: 1},\n"
        "    {token: 't1', new_files: 2, restore_candidates: 3},\n"
        "  ];\n"
        "  await confirmImport.call({...base, importPlan: plans[0], importRestore: false});\n"
        "  await confirmImport.call({...base, importPlan: plans[1], importRestore: false});\n"
        "  await confirmImport.call({...base, importPlan: plans[1], importRestore: true});\n"
        "  console.log(JSON.stringify(calls));\n"
        "})();\n"
    )
    assert calls == [
        ["p", "l", "t0", True],
        ["p", "l", "t1", False],
        ["p", "l", "t1", True],
    ]


def test_run_import_job_normalizes_the_restore_flag() -> None:
    script = (UI / "app.js").read_text(encoding="utf-8")
    job = _extract_method(script, "async runImportJob(path, label, token, restore)")
    job_fn = "async function " + job.lstrip().replace("async ", "", 1)
    flags = _run_node(
        "globalThis.window = { setTimeout: (fn) => setTimeout(fn, 0) };\n"
        f"{job_fn}\n"
        "(async () => {\n"
        "  const starts = [];\n"
        "  const makeJob = () => ({\n"
        "    importProgress: {},\n"
        "    async call(...args) {\n"
        "      starts.push(args);\n"
        "      return {job_id: 'j', total: 0};\n"
        "    },\n"
        "    async silentCall() {\n"
        "      return {status: 'done', summary: {restored: 1}};\n"
        "    },\n"
        "  });\n"
        "  for (const flag of ['yes', undefined, true]) {\n"
        "    await runImportJob.call(makeJob(), 'p', 'l', 't', flag);\n"
        "  }\n"
        "  console.log(JSON.stringify(starts.map((args) => [args[0], args[4]])));\n"
        "})();\n"
    )
    # The 4th argument reaches import_start as a real boolean, never 'yes'.
    assert flags == [
        ["import_start", True],
        ["import_start", False],
        ["import_start", True],
    ]


def test_report_header_fields_offer_remembered_values() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert 'list="company-options"' in html
    assert 'list="department-options"' in html
    assert 'list="reporter-options"' in html
    assert "hasReportChoices" in script
    assert "boot.report_choices.company" in html
    assert "reportForm.company = name" in html


def test_reparse_action_is_wired_to_the_bridge() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "重新识别未识别" in html
    assert "reparseUnrecognized" in script
    assert "reparse_unrecognized" in script
    # Old scanned records are recoverable with one click from a visible banner,
    # and the pool can be filtered down to rows still awaiting OCR.
    assert "一键重新识别" in html
    assert "仅未识别" in html
    assert "unrecognized_only" in script


def test_review_queue_and_monthly_wizard_are_wired() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    # The queue is a filtered list of review rows walked one at a time.
    assert "待确认队列" in html
    assert "逐个确认" in html
    assert "openReviewQueue" in html
    assert "openReviewQueue" in script
    assert "review_only" in script
    assert "reviewPosition" in script
    assert "skipReview" in script
    # Undo is a real state change, not just navigation.
    assert "撤销确认" in html
    assert "reopen_invoice" in script
    # The monthly wizard orchestrates existing endpoints end to end.
    assert "本月报账" in html
    assert "openWizard" in script
    assert "wizardImport" in script
    assert "wizardStartReview" in script
    assert "wizardCreateReport" in script
    assert "wizardExportEvidence" in script
    assert "resumeWizard" in script
    # Reviewing from the wizard must return to it when the queue is closed.
    assert "this.wizardStep = 2" in script


def test_one_click_export_and_arrow_navigation_are_wired() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    css = (UI / "styles.css").read_text(encoding="utf-8")
    # The main export button runs the evidence package directly; the caret
    # still opens the menu for the report-only export.
    assert 'class="btn action export export-main"' in html
    assert '@click="exportEvidence"' in html
    assert 'class="btn action export export-caret"' in html
    assert "group_dir" in script
    assert "exportResult.groups" in html
    assert "按公司 / 分类拆分的 PDF" in html
    # Preview navigation with the arrow keys, excluding text fields.
    assert "ArrowDown" in script
    assert "ArrowUp" in script
    assert "stepPreview" in script
    assert "isContentEditable" in script
    assert "↑/↓ 切换" in html
    assert ".export-groups" in css
    assert ".notice-bar" in css


def test_duplicate_conflict_review_is_wired_to_the_bridge() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    assert "重复票审查" in html
    assert "保留所选，归档其余" in html
    assert "已归档" in html
    assert "归档不会删除源发票文件" in html
    for method in ("list_conflicts", "resolve_conflict", "restore_invoice"):
        assert method in script
    assert "openConflictModal" in script
    assert "conflictKeep" in script


def test_import_preflight_progress_and_cancel_are_wired_to_the_bridge() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    # Preflight must report counts and ask for confirmation before writing.
    assert "确认导入" in html
    assert "另有" in html
    assert "import_preflight" in script
    assert "this.importPlan = plan" in script
    assert "plan.token" in script
    assert "正在预检" in script
    # Long imports must show a progress bar and stay cancellable.
    assert "progress-fill" in html
    assert "取消导入" in html
    assert "importPercent" in script
    for bridge in ("import_start", "import_status", "cancel_import"):
        assert bridge in script, bridge
    # A cancelled parse is reported as an untouched database.
    assert "数据库没有写入任何数据" in script


def test_first_run_wizard_is_wired_to_the_bridge() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    # The welcome flow explains the privacy guarantees on the first screen.
    assert "欢迎使用发票管家" in html
    assert "源发票只读" in html
    assert "财务数据只在本机" in html
    # The pool stays in the app home while exports follow the invoice folder.
    assert "数据目录" in html
    assert "报销发票整理" in html
    assert "boot.suggested_data_dir" in html
    assert "importPlan.export_dir_preview" in html
    assert "importPlan.export_dir_note" in html
    assert "export_dir" in script or "boot.export_dir" in html
    assert "inspect_data_dir" in script
    assert "select_data_dir" in script
    assert "complete_welcome" in script
    assert "startWelcome" in script
    # The guide can be reopened later from the "更多" menu.
    assert "首次使用向导" in html
    assert "openWelcomeFromMenu" in script
    # The wizard must not let a stray backdrop click hide first-run setup.
    assert "welcomeFirstRun" in script
    assert "boot.first_run" in script


def test_itinerary_classification_and_delete_are_wired() -> None:
    html = (UI / "index.html").read_text(encoding="utf-8")
    script = (UI / "app.js").read_text(encoding="utf-8")
    # 行程单 rows carry their own badge and stay out of the invoice total.
    assert "行程单·非发票" in html
    assert "invoiceSummary.itinerary_count" in html
    assert "itinerary_only" in script
    # Non-invoice records can be deleted from the preview and the pool.
    assert "delete_invoices" in script
    assert "deletePreviewInvoice" in html
    assert "deleteSelectedInvoices" in html
    assert "已归档 / 已删除" in html
    # Deleting a selection that includes real invoices needs a second confirm.
    assert "含已识别发票" in script


def test_non_invoice_types_and_delete_guards_stay_in_sync() -> None:
    import re

    from app.core.models import NON_INVOICE_TYPES

    script = (UI / "app.js").read_text(encoding="utf-8")
    match = re.search(
        r"isNonInvoice\(invoice\) \{\s*return \[([^\]]*)\]\.includes\(", script
    )
    assert match is not None
    listed = sorted(re.findall(r"'([a-z_]+)'", match.group(1)))
    assert listed == sorted(NON_INVOICE_TYPES)

    # Deleting a previewed record never jumps to an unrelated review item.
    drop = script[
        script.index("async dropFromReviewQueue(") : script.index("async stepPreview(")
    ]
    assert "if (index < 0) return;" in drop
    assert "Math.max(index, 0)" not in drop

    # Batch delete refuses unsaved edits on the previewed invoice.
    batch = script[
        script.index("async deleteSelectedInvoices(") : script.index(
            "async dropFromReviewQueue("
        )
    ]
    assert "ids.includes(this.preview.invoice.id)" in batch
    assert "未保存的修正" in batch

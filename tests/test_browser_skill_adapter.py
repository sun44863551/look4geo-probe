import json
import shutil
import subprocess
from pathlib import Path

import pytest
import look4geo_probe.adapters.browser_skill as browser_skill


@pytest.mark.parametrize('label', ['Ask anything…', 'Ask anything...'])
def test_perplexity_current_ellipsis_editor_label(label):
    assert browser_skill.BskCliClient._find_textbox_ref(
        f'@e7 textbox "{label}" [empty]', browser_skill.PLATFORMS['perplexity']['textbox']) == '@e7'


@pytest.mark.asyncio
async def test_perplexity_entry_uses_fresh_observed_ref_and_verifies_exact_text():
    class Client(browser_skill.BskCliClient):
        value = ''
        calls = []
        async def _run_json(self, *args, **kwargs):
            self.calls.append(args)
            if args[0] == 'observe':
                return {'text': '@e7 textbox "Ask anything…" [empty]'}
            if args[0] == 'fill':
                assert args[1] == '@e7'
                self.value = args[args.index('--value') + 1]
                return {}
            if args[0] == 'read':
                assert '--ref' in args and args[args.index('--ref') + 1] == '@e7'
                return {'items': [{'values': {'text': self.value}, 'redacted': []}], 'truncated': False}
            pytest.fail('Must not use generic selectors, script input or click through an overlay')
    client = Client('browser')
    await client._enter_prompt('s', 'perplexity', '@stale', 'exact original question')
    assert client.value == 'exact original question'


@pytest.mark.asyncio
async def test_perplexity_search_switch_is_native_and_verifies_computer_off():
    class Client(browser_skill.BskCliClient):
        search = False
        async def _run_json(self, *args, **kwargs):
            if args[0] == 'read':
                return {'items': [
                    {'ref': '@search', 'values': {'text': 'Search', 'label': 'Search', 'pressed': str(self.search).lower()}},
                    {'ref': '@work', 'values': {'text': 'Computer', 'label': 'Computer', 'pressed': str(not self.search).lower()}},
                ], 'truncated': False}
            if args[0] == 'click':
                assert args[1] == '@search'
                self.search = True
                return {}
            pytest.fail('Search switching must not use a JavaScript click or select Computer')
    client = Client('browser', poll_interval=0)
    assert await client._ensure_perplexity_standard_search('s')
    assert client.search


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', list(browser_skill.PLATFORMS))
@pytest.mark.parametrize('label', ['Work', 'Computer', '工作模式'])
async def test_every_browser_platform_blocks_active_work_mode(platform, label):
    class Client(browser_skill.BskCliClient):
        async def _run_json(self, *args, **kwargs):
            assert args[0] == 'read'
            return {'items': [{'values': {'text': label, 'label': label}}], 'truncated': False}
    with pytest.raises(RuntimeError, match='work/Computer'):
        await Client('browser')._assert_non_work_mode('s', platform, stage='before_prompt')


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['before_prompt', 'before_submit'])
async def test_mode_guard_runs_before_typing_and_again_before_send(stage):
    class Client(DelayedAnswerClient):
        entered = False
        async def _assert_non_work_mode(self, session, platform, *, stage: str):
            if stage == blocked_stage:
                raise browser_skill.SamplingModeError('Sampling mode blocked: work/Computer active')
        async def _enter_prompt(self, *args, **kwargs):
            self.entered = True
        async def _submit_prompt(self, *args, **kwargs):
            pytest.fail('Must never send in work mode')
    blocked_stage = stage
    client = Client([{'answers': [], 'links': []}])
    with pytest.raises(RuntimeError, match='work/Computer'):
        await client.probe('s', 'chatgpt', 'question', .1)
    assert client.entered == (stage == 'before_submit')


@pytest.mark.asyncio
@pytest.mark.parametrize('text,redacted,confirmed', [
    ('original question', [], True), ('another question', [], False),
    ('original question', ['text'], False),
])
async def test_chatgpt_strict_submit_check_uses_exact_visible_user_turn(text, redacted, confirmed):
    class Client(browser_skill.BskCliClient):
        def __init__(self):
            super().__init__('browser', poll_interval=0)
            self.actions = []

        async def _composer_text(self, *args):
            return 'original question'

        async def _run_json(self, *args, **kwargs):
            self.actions.append(args[0])
            if args[0] == 'evaluate':
                raise RuntimeError('permission_denied: The strict observation changed before this action')
            if args[0] == 'read':
                return {'items': [{'values': {'text': text}, 'redacted': redacted}], 'truncated': False}
            return {'value': True}

    client = Client()
    if confirmed:
        await client._submit_prompt('session', 'chatgpt', None)
    else:
        with pytest.raises(RuntimeError, match='strict observation changed'):
            await client._submit_prompt('session', 'chatgpt', None)
    assert client.actions == ['click', 'evaluate', 'read']


@pytest.mark.asyncio
@pytest.mark.parametrize("text,ready,reason,accepted", [
    ("question", True, "User activity revoked this action", True),
    ("partial", True, "User activity revoked this action", False),
    ("question", False, "User activity revoked this action", False),
    ("question", True, "user_aborted", False),
])
async def test_prompt_interruption_reconciles_without_replaying(text, ready, reason, accepted):
    class ReconcileClient(browser_skill.BskCliClient):
        entries = 0

        async def _enter_prompt(self, *args, **kwargs):
            self.entries += 1
            raise browser_skill.BrowserControlInterrupted(reason)

        async def _cooperate_context(self, *args, **kwargs):
            if not ready:
                raise browser_skill.BrowserControlInterrupted("human is in control")
            return "ready-context", "observation"

        async def _run_json(self, *args, **kwargs):
            assert args[0] == "read", "reconciliation must never replay input"
            return {"items": [{"values": {"text": text, "value": None}}], "truncated": False}

    client = ReconcileClient("browser")
    if accepted:
        await client._enter_prompt_checked("session", "doubao", None, "question")
    else:
        with pytest.raises(browser_skill.BrowserControlInterrupted):
            await client._enter_prompt_checked("session", "doubao", None, "question")
    assert client.entries == 1


@pytest.mark.asyncio
async def test_doubao_download_promo_uses_observed_dismiss_button():
    class PromoClient(browser_skill.BskCliClient):
        clicked = []

        async def _run_json(self, *args, **kwargs):
            if args[0] == "observe":
                return {"text": 'dialog "下载电脑版 使用完整功能"\n @e6 button "下次提醒我"'}
            if args[0] == "click":
                self.clicked.append(args[1])
                return {}
            return {"value": False}

    client = PromoClient("browser")
    assert await client._dismiss_blocking_overlays("session", "doubao")
    assert client.clicked == ["@e6"]


@pytest.mark.asyncio
async def test_gemini_service_restriction_is_actionable_not_missing_textbox():
    class RestrictedClient(browser_skill.BskCliClient):
        async def _run_json(self, *args, **kwargs):
            if args[0] == "navigate":
                return {"final_url": "https://myaccount.google.com/restrictions/280?continue=https://gemini.google.com/app"}
            return {"text": "Review service restriction"}

        async def _wait_composer_available(self, *args, **kwargs):
            pytest.fail("a confirmed Google restriction is not an editor readiness failure")

    result = await RestrictedClient("browser").probe("session", "gemini", "test", 30)
    assert result.login_required
    assert not result.retryable
    assert "Google service restriction" in result.diagnostic


@pytest.mark.asyncio
async def test_gemini_submission_state_javascript_is_syntactically_valid():
    if not shutil.which("node"):
        pytest.skip("Node.js required")

    class SyntaxClient(browser_skill.BskCliClient):
        async def _run_json(self, *args, **kwargs):
            if args[0] == "evaluate":
                result = subprocess.run(
                    ["node", "-e", "new Function(process.argv[1]);", args[1]],
                    capture_output=True, text=True,
                )
                assert result.returncode == 0, result.stderr
                return {"value": {"submitted": True}}
            return {"text": '@e1 button "Send message"'}

    await SyntaxClient("browser", poll_interval=0)._submit_prompt("session", "gemini", None)


@pytest.mark.asyncio
async def test_gemini_native_fill_recovers_from_editor_remount():
    class RemountClient(browser_skill.BskCliClient):
        fills = 0

        async def _run_json(self, *args, **kwargs):
            if args[0] == "fill":
                self.fills += 1
                if self.fills == 1:
                    raise RuntimeError("cdp_failed: fill target changed or lost focus before typing")
            return {}

        async def _composer_text(self, *args, **kwargs):
            return "test question" if self.fills == 2 else ""

    client = RemountClient("browser", poll_interval=0)
    await client._enter_prompt("session", "gemini", None, "test question")
    assert client.fills == 2


@pytest.mark.asyncio
async def test_gemini_focus_failure_fallback_requires_exact_editor_text():
    class FocusClient(browser_skill.BskCliClient):
        text = ""

        async def _run_json(self, *args, **kwargs):
            if args[0] == "fill":
                raise RuntimeError("fill target changed or lost focus before typing")
            if args[0] == "evaluate":
                assert "execCommand" in args[1]
                self.text = "verified question"
            return {}

        async def _composer_text(self, *args, **kwargs):
            return self.text

    await FocusClient("browser", poll_interval=0)._enter_prompt("session", "gemini", None, "verified question")


@pytest.mark.asyncio
async def test_perplexity_security_verification_is_not_missing_textbox():
    class ChallengeClient(browser_skill.BskCliClient):
        async def _run_json(self, *args, **kwargs):
            return {"text": "Just a moment... Performing security verification This website uses a security service to protect against malicious bots."}

        async def _wait_composer_available(self, *args, **kwargs):
            pytest.fail("must identify verification before looking for composer")

    result = await ChallengeClient("browser").probe("session", "perplexity", "test", 1)
    assert result.login_required
    assert "verification" in result.diagnostic


def test_command_error_preserves_browser_error_field():
    assert "Unexpected token" in browser_skill.command_error_detail(
        b'{"ok": false, "error": "SyntaxError: Unexpected token"}', b""
    )


@pytest.mark.asyncio
async def test_navigation_retries_connection_closed_before_prompt_only():
    class NavigationClient(browser_skill.BskCliClient):
        calls = 0

        async def _run_json(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("cdp_failed: net::ERR_CONNECTION_CLOSED")
            return {"final_url": "https://gemini.google.com/app"}

    client = NavigationClient("browser", poll_interval=0)
    result = await client._navigate("session", "https://gemini.google.com/app", timeout=30)
    assert result["final_url"] == "https://gemini.google.com/app"
    assert client.calls == 2


@pytest.mark.asyncio
async def test_navigation_does_not_retry_permission_errors():
    class DeniedClient(browser_skill.BskCliClient):
        calls = 0

        async def _run_json(self, *args, **kwargs):
            self.calls += 1
            raise RuntimeError("permission_denied")

    client = DeniedClient("browser", poll_interval=0)
    with pytest.raises(RuntimeError, match="permission_denied"):
        await client._navigate("session", "https://gemini.google.com/app", timeout=30)
    assert client.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("loaded_url", ["https://gemini.google.com/app", "chrome-error://chromewebdata/"])
async def test_gemini_load_timeout_requires_real_target_and_ready_composer(loaded_url):
    class LoadedClient(browser_skill.BskCliClient):
        async def _run_json(self, *args, **kwargs):
            raise RuntimeError('timed out waiting for lifecycle "load" after 30000ms')

        async def _current_url(self, session_id):
            return loaded_url

        async def _wait_composer_available(self, session_id, selector, *, rounds=10):
            assert loaded_url == "https://gemini.google.com/app"
            return True

    client = LoadedClient("browser", poll_interval=0)
    if loaded_url.startswith("chrome-error:"):
        with pytest.raises(RuntimeError, match="lifecycle"):
            await client._navigate("session", "https://gemini.google.com/app", timeout=30)
    else:
        result = await client._navigate("session", loaded_url, timeout=30)
        assert result["final_url"] == loaded_url
        assert "lifecycle" in result["navigation_warning"]

from look4geo_probe.adapters.browser_skill import (
    BskCliClient,
    BrowserProbeOutput,
    BrowserSkillAdapter,
    PLATFORMS,
    answer_links_for_text,
    extract_text_urls,
    normalize_for_browser,
    page_is_rate_limited,
    submission_confirmed,
    select_main_answer,
    command_error_detail,
)
from look4geo_probe.models import (
    FailureKind,
    JobStatus,
    ProbeRequest,
    SourceCaptureStatus,
    SourceEvidenceOrigin,
    SourceRecord,
    SourceRole,
)
from look4geo_probe.sources import citations_from_sources


def test_normalize_for_browser_preserves_original_and_records_changes():
    normalized = normalize_for_browser("purity ≥ 99% — supplier’s certificate\u00a0required")
    assert normalized.original == "purity ≥ 99% — supplier’s certificate\u00a0required"
    assert normalized.sent == "purity >= 99% - supplier's certificate required"
    assert normalized.changed is True


def test_browser_skill_defines_every_probe_platform():
    assert set(PLATFORMS) == {
        "doubao",
        "deepseek",
        "yuanbao",
        "baidu",
        "chatgpt",
        "gemini",
        "perplexity",
        "grok",
        "copilot",
    }


def test_chatgpt_answer_selector_targets_current_assistant_markdown():
    assert '[data-message-author-role="assistant"] .markdown' in PLATFORMS["chatgpt"]["answer_selector"]


def test_perplexity_selects_longest_answer_not_follow_up():
    answer = select_main_answer(
        "perplexity",
        ["Short follow-up?", "This is the complete researched answer with suppliers and evidence."],
    )
    assert answer == "This is the complete researched answer with suppliers and evidence."


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["停止响应（Esc）", "Stop response", "Stop responding"])
async def test_answer_page_recognizes_live_perplexity_stop_labels(label):
    if not shutil.which("node"):
        pytest.skip("Node.js is required to exercise browser JavaScript")
    class DomClient(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            harness = (
                "global.location={hostname:'www.perplexity.ai'};"
                "global.document={body:{innerText:''},querySelectorAll:s=>s==='button'?"
                "[{innerText:'',getAttribute:k=>k==='aria-label'?process.argv[2]:null}]:[]};"
                "process.stdout.write(JSON.stringify(eval(process.argv[1])));"
            )
            result = subprocess.run(["node", "-e", harness, args[1], label], capture_output=True, text=True, check=True)
            return {"value": json.loads(result.stdout)}
    page = await DomClient("81483588")._answer_page("session", PLATFORMS["perplexity"]["answer_selector"])
    assert page["generating"] is True


@pytest.mark.asyncio
async def test_gemini_waits_for_flash_picker_after_initial_loading_screen():
    class LoadingClient(BskCliClient):
        def __init__(self):
            super().__init__("81483588", poll_interval=0)
            self.reads = 0
        async def _run_json(self, *args, **kwargs):
            assert args[0] == "observe"
            self.reads += 1
            return {"text": "Loading" if self.reads == 1 else '@e1 button "Open mode picker, currently Flash"'}
    client = LoadingClient()
    assert await client._ensure_gemini_mode("session") is True
    assert client.reads == 2


def test_grok_limit_reset_wall_is_rate_limited():
    assert page_is_rate_limited(
        {"page_text": "距离限制重置还剩 1小时 13分钟。等待或升级至 SuperGrok。"}
    )


def test_grok_free_tier_walls_are_rate_limited_across_locales():
    """Grok 免费层限额文案会随界面语言变化，两种语言都必须识别为额度墙。

    2026-09-29 实测：账号界面切到中文后，页面显示「免费版限额已达上限」，
    适配器因只有英文关键词而空等到 180s 超时，并跳过挂起机制连续重试。
    """
    # 英文原文（2026-09-28 §2.2 页面证据）
    assert page_is_rate_limited(
        {"page_text": "Free tier limit reached\nUpgrade to SuperGrok"}
    )
    # 中文原文（2026-09-29 05:18–05:32 页面证据，逐字复刻）
    grok_zh_wall = (
        "Best gua sha gift set for self-care\n"
        "免费版限额已达上限\n"
        "请稍后再试，或升级至 SuperGrok 享受更高限额和高级功能。\n"
        "升级到 SuperGrok"
    )
    assert page_is_rate_limited({"page_text": grok_zh_wall})


def test_grok_limit_diagnostic_preserves_visible_reset_hint():
    assert browser_skill.rate_limit_diagnostic(
        {"page_text": "距离限制重置还剩 1小时 13分钟。等待或升级至 SuperGrok。"}
    ) == "platform quota or rate limit detected: 距离限制重置还剩 1小时 13分钟"


def test_yuanbao_selects_full_answer_not_nested_source_url():
    full_answer = "完整回答：" + ("供应商、规格、来源与采购核验建议。" * 20)

    assert select_main_answer(
        "yuanbao", [full_answer, "https://example.com/source"]
    ) == full_answer


def test_yuanbao_attachment_filename_is_not_a_text_answer():
    assert browser_skill.is_attachment_only_answer(
        "yuanbao", "GEO服务商反刷量核\n验清单.xlsx"
    ) is True
    assert browser_skill.is_attachment_only_answer(
        "yuanbao", "请下载附件；下面是具体分析。" + "核验方法。" * 20
    ) is False


def test_text_url_extraction_drops_markdown_list_separator_after_url():
    text = "来源：https://example.com/product/123-abc-\n1\n下一项"

    assert extract_text_urls(text) == ["https://example.com/product/123-abc"]


def test_text_url_extraction_stops_at_invisible_source_label_separator():
    text = "链接：https://example.com/product?id=42\u2060ExampleSource"

    assert extract_text_urls(text) == ["https://example.com/product?id=42"]


@pytest.mark.parametrize(
    ("platform", "before", "after", "expected"),
    [
        ("chatgpt", "https://chatgpt.com/", "https://chatgpt.com/c/abc", True),
        ("perplexity", "https://www.perplexity.ai/", "https://www.perplexity.ai/", False),
        ("deepseek", "https://chat.deepseek.com/", "https://chat.deepseek.com/a/chat/s/abc", True),
    ],
)
def test_submission_confirmation_requires_new_conversation_url(
    platform, before, after, expected
):
    assert submission_confirmed(platform, before, after) is expected


def test_chatgpt_submission_is_confirmed_when_answer_starts_before_url_changes():
    assert submission_confirmed(
        "chatgpt",
        "https://chatgpt.com/",
        "https://chatgpt.com/",
        answer_started=True,
    ) is True


def test_textbox_lookup_accepts_current_perplexity_label():
    page = '@e18 textbox "问任何事情..." [empty]'
    assert BskCliClient._find_textbox_ref(
        page, ("输入 @ 以使用连接器", "问任何事情...")
    ) == "@e18"


def test_textbox_lookup_accepts_current_chatgpt_label():
    page = '@e17 textbox "与 ChatGPT 聊天" [empty]'
    assert BskCliClient._find_textbox_ref(
        page, PLATFORMS["chatgpt"]["textbox"]
    ) == "@e17"


def test_textbox_lookup_accepts_logged_in_yuanbao_english_label():
    page = '@e13 textbox "Ask me anything. Use Shift+Enter for a new line." [empty]'
    assert BskCliClient._find_textbox_ref(
        page, PLATFORMS["yuanbao"]["textbox"]
    ) == "@e13"

def test_chatgpt_extracts_only_current_assistant_markdown():
    assert '[data-message-author-role="assistant"] .markdown' in PLATFORMS["chatgpt"]["answer_selector"]


def test_baidu_uses_current_official_entry_and_stable_dom_boundaries():
    config = PLATFORMS["baidu"]

    assert config["url"] == "https://chat.baidu.com/"
    assert config["composer_selector"] == "textarea.ci-textarea"
    assert config["answer_selector"] == ".ai-entry"
    assert config["conversation_marker"] == "/search/"


def test_textbox_lookup_accepts_current_gemini_label():
    page = '@e44 textbox "Enter a prompt for Gemini" [empty]'
    assert BskCliClient._find_textbox_ref(
        page, PLATFORMS["gemini"]["textbox"]
    ) == "@e44"


class SessionStartClient(BskCliClient):
    def __init__(self):
        super().__init__("browser-test")
        self.calls = []

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        return {"session_id": "session-test"}


def test_browser_commands_are_pinned_to_the_navigated_task_tab():
    client = BskCliClient("browser-test")
    client._session_tabs["session-test"] = 42

    assert client._args_with_pinned_tab(
        ("evaluate", "location.href", "--session", "session-test")
    ) == (
        "evaluate",
        "location.href",
        "--session",
        "session-test",
        "--tab-id",
        "42",
    )


def test_navigation_is_not_pinned_before_the_task_tab_is_known():
    client = BskCliClient("browser-test")

    assert client._args_with_pinned_tab(
        ("navigate", "https://gemini.google.com/app", "--session", "session-test")
    ) == (
        "navigate",
        "https://gemini.google.com/app",
        "--session",
        "session-test",
    )


@pytest.mark.asyncio
async def test_gemini_session_does_not_force_foreground_or_double_navigation():
    client = SessionStartClient()

    assert await client.start("gemini") == "session-test"
    assert client.calls == [
        ("session", "start", "--browser", "browser-test")
    ]


@pytest.mark.asyncio
async def test_non_keyboard_platform_session_remains_backgrounded():
    client = SessionStartClient()

    assert await client.start("deepseek") == "session-test"
    assert client.calls == [
        ("session", "start", "--browser", "browser-test")
    ]


def test_textbox_lookup_accepts_current_logged_in_doubao_label():
    page = '@e63 textbox "发消息或按住空格说话..." [empty]'
    assert BskCliClient._find_textbox_ref(
        page, PLATFORMS["doubao"]["textbox"]
    ) == "@e63"


def test_textbox_lookup_accepts_current_grok_label():
    page = '@e22 textbox "Ask Grok anything" [empty]'
    assert BskCliClient._find_textbox_ref(
        page, PLATFORMS["grok"]["textbox"]
    ) == "@e22"


def test_bsk_error_detail_reads_json_message_from_stdout():
    stdout = b'{"code":"cdp_failed","message":"fill target changed"}'
    assert command_error_detail(stdout, b"") == "cdp_failed: fill target changed"


class FillFallbackClient(BskCliClient):
    def __init__(self):
        super().__init__("browser")
        self.calls = []

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "fill" and str(args[1]).startswith("@"):
            raise RuntimeError("fill target changed or lost focus before typing")
        return {"value": True}


class GeminiFilledDespiteErrorClient(FillFallbackClient):
    async def _composer_text(self, session_id, selector):
        return "hello"


class GeminiSilentFillClient(FillFallbackClient):
    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        return {"value": True}

    async def _composer_text(self, session_id, selector):
        return ""


class GeminiNativeInputClient(BskCliClient):
    def __init__(self):
        super().__init__("browser", poll_interval=0)
        self.calls = []
        self.value = ""

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "evaluate":
            raise AssertionError("Gemini input must use native browser input")
        if args[0] == "fill":
            self.value = args[args.index("--value") + 1]
        if args[0] == "press":
            key = args[1]
            if key == "Backspace":
                self.value = self.value[:-1]
            elif key.casefold() == "space":
                self.value += " "
            elif key != "Meta+A":
                self.value += key
        return {"value": True}

    async def _composer_text(self, session_id, selector):
        return self.value


class GeminiFlashModeClient(BskCliClient):
    def __init__(self, observations):
        super().__init__("browser", poll_interval=0)
        self.observations = iter(observations)
        self.clicks = []

    async def _run_json(self, *args, timeout=30.0):
        if args[0] == "observe":
            return {"text": next(self.observations)}
        if args[0] == "click":
            self.clicks.append(args[1])
        return {"value": True}


class GrokRerenderClient(BskCliClient):
    def __init__(self):
        super().__init__("browser", poll_interval=0)
        self.calls = []
        self.value = ""

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "fill" and args[1] == "@stale":
            raise RuntimeError("fill target changed or lost focus before typing")
        if args[0] == "observe":
            return {"text": '@e22 textbox "Ask Grok anything" [empty]'}
        if args[0] == "fill" and args[1] == "@e22":
            self.value = args[3]
            return {"value": True}
        return {"value": True}

    async def _composer_text(self, session_id, selector):
        return self.value


class GrokExecFallbackClient(GrokRerenderClient):
    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "fill":
            raise RuntimeError("fill target changed or lost focus before typing")
        if args[0] == "evaluate":
            self.value = "hello grok"
            return {"value": self.value}
        return {"text": '@e22 textbox "Ask Grok anything" [empty]'}


class GrokSelectorFallbackClient(GrokRerenderClient):
    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "fill" and str(args[1]).startswith("@"):
            raise RuntimeError("fill target changed or lost focus before typing")
        if args[0] == "fill" and args[1] == "--selector":
            self.value = args[4]
            return {"value": True}
        return {"text": '@e22 textbox "Ask Grok anything" [empty]'}


class GrokNativeKeysClient(GrokRerenderClient):
    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "fill":
            raise RuntimeError("fill target changed or lost focus before typing")
        if args[0] == "press":
            key = args[1]
            if key == "Backspace":
                self.value = ""
            elif key not in {"Meta+A"}:
                self.value += " " if key == "Space" else key
            return {"value": True}
        if args[0] == "evaluate":
            raise AssertionError("DOM insertion should not run after native keys succeed")
        return {"text": '@e22 textbox "Ask Grok anything" [empty]'}


@pytest.mark.asyncio
async def test_grok_reobserves_and_verifies_prompt_after_target_loss():
    client = GrokRerenderClient()

    await client._enter_prompt("session", "grok", "@stale", "hello grok")

    assert client.value == "hello grok"
    assert any(call[0] == "observe" for call in client.calls)


@pytest.mark.asyncio
async def test_grok_uses_dom_insertion_when_fill_target_keeps_rerendering():
    client = GrokExecFallbackClient()

    await client._enter_prompt("session", "grok", "@stale", "hello grok")

    assert client.value == "hello grok"
    assert any(call[0] == "evaluate" for call in client.calls)


@pytest.mark.asyncio
async def test_grok_retries_fill_with_stable_selector_before_dom_insertion():
    client = GrokSelectorFallbackClient()

    await client._enter_prompt("session", "grok", "@stale", "hello grok")

    assert client.value == "hello grok"
    assert any(call[:2] == ("fill", "--selector") for call in client.calls)
    assert not any(call[0] == "evaluate" for call in client.calls)


@pytest.mark.asyncio
async def test_grok_uses_native_key_events_when_all_fill_targets_rerender():
    client = GrokNativeKeysClient()

    await client._enter_prompt("session", "grok", "@stale", "Hi 你")

    assert client.value == "Hi 你"
    assert any(call[:2] == ("press", "Space") for call in client.calls)


@pytest.mark.asyncio
async def test_grok_clicks_submit_button_not_enter_in_multiline_composer():
    client = FillFallbackClient()

    await client._submit_prompt("session", "grok", "@stale")

    assert client.calls[-1][0] == "click"
    assert 'button[aria-label="Submit"]' in client.calls[-1][1]
    assert "@stale" not in client.calls[-1]


class ComposerStateClient(BskCliClient):
    def __init__(self, values):
        super().__init__("browser", poll_interval=0)
        self.values = iter(values)
        self.calls = []

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        return {"value": next(self.values)}


@pytest.mark.asyncio
async def test_perplexity_standard_search_mode_must_be_confirmed():
    class Client(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            return {"items": [], "truncated": False}
    assert await Client("browser")._ensure_perplexity_standard_search("session") is False


class GeminiSubmitClient(BskCliClient):
    def __init__(self, states):
        super().__init__("browser", poll_interval=0)
        self.states = iter(states)
        self.clicks = 0
        self.evaluations = 0
        self.calls = []

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "click":
            self.clicks += 1
            return {"value": True}
        if args[0] == "evaluate":
            self.evaluations += 1
            return {"value": next(self.states)}
        return {"value": True}


@pytest.mark.asyncio
async def test_gemini_stops_after_explicit_platform_error_without_resending():
    client = GeminiSubmitClient([
        {"submitted": True, "platform_error": "Something went wrong (1)"},
    ])
    with pytest.raises(RuntimeError, match=r"Gemini platform error: Something went wrong \(1\)"):
        await client._submit_prompt("session", "gemini", None)
    assert [c[0] for c in client.calls if c[0] in {"press", "click"}] == ["press"]


class ChatGPTSubmitClient(BskCliClient):
    def __init__(self, states):
        super().__init__("browser", poll_interval=0)
        self.states = iter(states)
        self.calls = []

    async def _composer_text(self, session_id, selector):
        return "test question"

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "evaluate":
            return {"value": next(self.states)}
        return {"value": True}


class ChatGPTLocaleClient(BskCliClient):
    def __init__(self, document_language="en"):
        super().__init__("browser", poll_interval=0)
        self.calls = []
        self.document_language = document_language

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "evaluate":
            if "navigator.userAgent" in args[1]:
                return {"value": "Mozilla/5.0 TestBrowser"}
            return {"value": {"navigatorLanguage": "en-US", "documentLanguage": self.document_language}}
        return {"applied": {"accept_language": "en-US,en"}}


@pytest.mark.asyncio
async def test_chatgpt_locale_override_uses_real_user_agent_before_navigation():
    client = ChatGPTLocaleClient()

    await client._set_chatgpt_english_locale("session")

    assert [call[0] for call in client.calls] == ["evaluate", "emulate"]
    assert client.calls[1] == (
        "emulate", "--ua", "Mozilla/5.0 TestBrowser",
        "--accept-language", "en-US,en", "--session", "session",
    )


@pytest.mark.asyncio
async def test_chatgpt_locale_check_waits_for_post_navigation_document():
    client = ComposerStateClient([
        {"navigatorLanguage": "en-US", "documentLanguage": "", "documentReady": False},
        {"navigatorLanguage": "en-US", "documentLanguage": "en", "documentReady": True},
    ])
    assert await client._chatgpt_english_locale_ready("session")
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_chatgpt_locale_check_rejects_chinese_page():
    client = ChatGPTLocaleClient(document_language="zh-CN")

    assert await client._chatgpt_english_locale_ready("session") is False


class GeminiObservedSubmitClient(BskCliClient):
    def __init__(self):
        super().__init__("browser", poll_interval=0)
        self.calls = []

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "observe":
            return {"text": '@e52 button "Send message"'}
        if args[0] == "evaluate":
            return {"value": {"submitted": True}}
        return {"value": True}


class GeminiEnterSubmitClient(BskCliClient):
    def __init__(self):
        super().__init__("browser", poll_interval=0)
        self.calls = []

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "observe":
            return {"text": '@e47 textbox "Enter a prompt for Gemini"'}
        if args[0] == "click":
            raise RuntimeError("send button not found")
        if args[0] == "evaluate":
            return {"value": {"submitted": True}}
        return {"value": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("user_query,has_composer,empty_composer", [
    (False, True, False), (True, True, False), (False, False, False),
    (False, True, True), (True, True, True),
])
async def test_gemini_submission_check_executes_real_browser_script(user_query, has_composer, empty_composer):
    if not shutil.which("node"):
        pytest.skip("Node.js is required to exercise browser JavaScript")

    class Client(BskCliClient):
        def __init__(self):
            super().__init__("81483588", poll_interval=0)
            self.inputs = []

        async def _run_json(self, *args, **kwargs):
            if args[0] == "observe":
                return {"text": '@e52 button "Send message"'}
            if args[0] != "evaluate":
                self.inputs.append(args[0])
                return {"ok": True}
            harness = (
                "global.location={pathname:'/app'};"
                "const composer={innerText:process.argv[4]==='true'?'':'Test question',getClientRects:()=>[{}]};"
                "global.document={querySelectorAll:s=>s==='button'||process.argv[3]!=='true'?[]:[composer],"
                "querySelector:s=>s.includes('user-query')&&process.argv[2]==='true'?{}:null};"
                "process.stdout.write(JSON.stringify(eval(process.argv[1])));"
            )
            result = subprocess.run(
                ["node", "-e", harness, args[1], str(user_query).lower(), str(has_composer).lower(), str(empty_composer).lower()],
                capture_output=True, text=True, check=True,
            )
            return {"value": json.loads(result.stdout)}

    client = Client()
    if user_query:
        await client._submit_prompt("session", "gemini", None)
        assert client.inputs == ["press"]
    else:
        with pytest.raises(RuntimeError, match="submission state did not change"):
            await client._submit_prompt("session", "gemini", None)


class GeminiVisibleConversationClient(GeminiSubmitClient):
    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "click":
            self.clicks += 1
            return {"value": True}
        if args[0] == "evaluate":
            self.evaluations += 1
            return {"value": {"submitted": False}}
        if args[0] == "observe":
            return {"text": 'heading "You said Test prompt"\nheading "Gemini said"'}
        return {"value": True}


class LoginOverlayClient(BskCliClient):
    def __init__(self, overlay_text='StaticText "微信登录"\nStaticText "请使用微信扫描二维码登录"'):
        super().__init__("browser", poll_interval=0)
        self.overlay_text = overlay_text

    async def _run_json(self, *args, timeout=30.0):
        if args[0] == "navigate":
            return {"final_url": "https://yuanbao.tencent.com/chat/naQivTmsDa"}
        if args[0] == "observe":
            return {"text": self.overlay_text}
        if args[0] == "evaluate":
            return {"value": True}
        return {"ok": True}


class DelayedAnswerClient(BskCliClient):
    def __init__(self, pages):
        super().__init__("browser", poll_interval=0)
        self.pages = iter(pages)
        self.last_page = {"answers": [], "links": []}
        self.submit_count = 0

    async def _run_json(self, *args, timeout=30.0):
        if args[0] == "navigate":
            return {"final_url": "https://www.perplexity.ai/"}
        if args[0] == "observe":
            return {"text": '@e18 textbox "问任何事情..." [empty]'}
        return {"value": True}

    async def _assert_non_work_mode(self, *args, **kwargs):
        return None

    async def _enter_prompt(self, *args, **kwargs):
        return None

    async def _set_chatgpt_english_locale(self, session_id):
        return None

    async def _chatgpt_english_locale_ready(self, session_id):
        return True

    async def _ensure_perplexity_standard_search(self, session_id):
        return True

    async def _ensure_gemini_mode(self, session_id):
        return True

    async def _ensure_doubao_conversation(self, session_id):
        return True

    async def _wait_submission_ready(self, *args, **kwargs):
        return True

    async def _submit_prompt(self, *args, **kwargs):
        self.submit_count += 1

    async def _current_url(self, session_id):
        return "https://www.perplexity.ai/"

    async def _answer_page(self, session_id, selector):
        try:
            self.last_page = next(self.pages)
        except StopIteration:
            pass
        return self.last_page


@pytest.mark.asyncio
async def test_gemini_starts_on_configured_google_account_slot(monkeypatch):
    monkeypatch.setenv("LOOK4GEO_GEMINI_ACCOUNT_SLOT", "1")
    client = DelayedAnswerClient([])
    async def check_navigation(*args, **kwargs):
        assert args[:2] == ("navigate", "https://gemini.google.com/u/1/app")
        raise RuntimeError("navigation verified")
    client._run_json = check_navigation
    with pytest.raises(RuntimeError, match="navigation verified"):
        await client.probe("session", "gemini", "A test question", timeout=1)


class DoubaoPostSubmitLoginClient(DelayedAnswerClient):
    pass


@pytest.mark.asyncio
async def test_gemini_announced_reply_with_no_body_is_explicit_non_retryable_failure():
    client = DelayedAnswerClient([
        {"answers": []},
        {"answers": [], "generating": False, "page_text": "Gemini said\n\nGemini replied"},
    ])
    result = await client.probe("session", "gemini", "Short question", timeout=0.03)
    assert result.failure == FailureKind.EXTRACTION_FAILED
    assert "announced a reply but no answer appeared before timeout" in result.diagnostic
    assert not result.retryable
    assert client.submit_count == 1


@pytest.mark.asyncio
async def test_gemini_waits_for_body_after_reply_announcement():
    body = "Robots.txt tells crawlers which paths they may request."
    empty = {"answers": [], "generating": False, "page_text": "Gemini replied"}
    client = DelayedAnswerClient([
        {"answers": []}, *([empty] * 5), {"answers": [body], "links": []},
    ])
    result = await client.probe("session", "gemini", "What is robots.txt?", timeout=0.1)
    assert result.answer == body
    assert client.submit_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("shown", ["", "Robots"])
async def test_gemini_reads_answer_dom_when_rendered_inner_text_is_incomplete(shown):
    if not shutil.which("node"):
        pytest.skip("Node.js is required to exercise browser JavaScript")

    class DomClient(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            harness = (
                "global.location={hostname:'gemini.google.com'};"
                "const txt=value=>({nodeType:3,nodeValue:value});"
                "const el=(tag,children)=>({nodeType:1,tagName:tag,childNodes:children,"
                "getAttribute:()=>null,innerText:'',matches:s=>s.split(',').includes(tag.toLowerCase()),"
                "closest:s=>s==='model-response'?{querySelectorAll:()=>[]}:null,querySelectorAll:()=>[]});"
                "const answer=el('DIV',[el('P',[txt('Robots.txt guides '),el('B',[txt('crawlers')]),txt('.')]),"
                "el('SCRIPT',[txt('ignore me')]),el('P',[txt('A sitemap lists URLs.')])]);"
                "answer.innerText=process.argv[2];"
                "global.document={body:{innerText:'Gemini said'},querySelectorAll:s=>s==='message-content .markdown'?[answer]:[]};"
                "process.stdout.write(JSON.stringify(eval(process.argv[1])));"
            )
            result = subprocess.run(["node", "-e", harness, args[1], shown], capture_output=True, text=True, check=True)
            return {"value": json.loads(result.stdout)}

    page = await DomClient("81483588")._answer_page("session", PLATFORMS["gemini"]["answer_selector"])
    assert page["answers"] == ["Robots.txt guides crawlers.\n\nA sitemap lists URLs."]


@pytest.mark.asyncio
async def test_chatgpt_account_changed_alert_stops_without_resending():
    client = DelayedAnswerClient([
        {"answers": []},
        {"answers": [], "account_changed": True},
    ])
    result = await client.probe("session", "chatgpt", "Compare face oils", timeout=0.02)
    assert result.failure == FailureKind.SEND_FAILED
    assert "account changed" in result.diagnostic
    assert not result.retryable
    assert client.submit_count == 1


@pytest.mark.asyncio
async def test_chatgpt_waits_for_turn_completion_even_when_partial_text_is_stable():
    partial = "Comparing goji oils"
    final = "Here is the completed comparison with verified product details."
    client = DelayedAnswerClient([
        {"answers": []},
        *[{"answers": [partial], "completion_confirmed": False} for _ in range(4)],
        *[{"answers": [final], "completion_confirmed": True} for _ in range(4)],
    ])
    result = await client.probe("session", "chatgpt", "Compare face oils", timeout=1)
    assert result.answer == final


@pytest.mark.asyncio
async def test_chatgpt_long_partial_is_not_completed_without_turn_signal():
    partial = "This is a lengthy draft while web research is still in progress. " * 12
    client = DelayedAnswerClient([{"answers": []}, {"answers": [partial], "completion_confirmed": False}])
    result = await client.probe("session", "chatgpt", "Compare face oils", timeout=0.02)
    assert result.failure == FailureKind.EXTRACTION_FAILED
    assert result.answer == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("state,expected", [("in_progress", False), ("complete", True)])
async def test_chatgpt_dom_reads_latest_turn_state_not_old_completed_turn(state, expected):
    if not shutil.which("node"):
        pytest.skip("Node.js is required to exercise browser JavaScript")
    class DomClient(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            harness = (
                "global.location={hostname:'chatgpt.com'};"
                "const node=s=>({innerText:'Comparing oils',querySelectorAll:()=>[],"
                "closest:sel=>sel==='[data-talvt-turn-state]'?{getAttribute:()=>s}:null});"
                "const nodes=[node('complete'),node(process.argv[2])];"
                "global.document={body:{innerText:''},querySelectorAll:s=>s==='button'?[]:s==='.agent-chat__bubble--ai'?[]:nodes};"
                "process.stdout.write(JSON.stringify(eval(process.argv[1])));"
            )
            result = subprocess.run(["node", "-e", harness, args[1], state], capture_output=True, text=True, check=True)
            return {"value": json.loads(result.stdout)}
    page = await DomClient("81483588")._answer_page("session", PLATFORMS["chatgpt"]["answer_selector"])
    assert page.get("completion_confirmed") is expected


@pytest.mark.asyncio
async def test_doubao_new_conversation_never_selects_first_work_button():
    class ModeClient(BskCliClient):
        def __init__(self):
            super().__init__("browser", poll_interval=0)
            self.calls = []

        async def _run_json(self, *args, timeout=30):
            self.calls.append(args)
            if args[0] == "observe":
                return {"text": '@e5 button "新工作任务 ⌘ J"\n@e6 button "新对话 ⇧ ⌘ K"'}
            return {"value": True}

    client = ModeClient()
    assert await client._ensure_doubao_conversation("session")
    assert [call[:2] for call in client.calls if call[0] == "click"] == [("click", "@e6")]


@pytest.mark.asyncio
async def test_doubao_work_mode_after_new_conversation_is_rejected():
    class WorkClient(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            if args[0] == "observe":
                return {"text": '@e6 button "新对话 ⇧ ⌘ K"'}
            return {"value": False}

    assert not await WorkClient("browser", poll_interval=0)._ensure_doubao_conversation("session")


@pytest.mark.asyncio
async def test_doubao_unconfirmed_mode_stops_before_prompt_entry():
    class UnsafeClient(DelayedAnswerClient):
        async def _ensure_doubao_conversation(self, session_id):
            return False

        async def _enter_prompt(self, *args, **kwargs):
            pytest.fail("must not type in an unconfirmed mode")

    output = await UnsafeClient([]).probe("session", "doubao", "question", timeout=1)
    assert output.failure == FailureKind.SEND_FAILED
    assert "conversation mode" in output.diagnostic


@pytest.mark.asyncio
async def test_doubao_mode_switch_before_send_blocks_click():
    class SwitchedClient(BskCliClient):
        async def _doubao_dialogue_ready(self, session_id, *, require_empty=False):
            return False

        async def _run_json(self, *args, **kwargs):
            pytest.fail("must not send after switching to work mode")

    with pytest.raises(RuntimeError, match="conversation mode"):
        await SwitchedClient("browser")._submit_prompt("session", "doubao", None)


class SourceCollectorClient(BskCliClient):
    def __init__(self, open_results, panel_pages=()):
        super().__init__("browser", poll_interval=0)
        self.open_results = iter(open_results)
        self.panel_pages = iter(panel_pages)
        self.last_panel_page = {"panel_found": True, "cards": []}
        self.open_calls = 0

    async def _collect_chatgpt_popovers(self, session_id, known_urls=frozenset()):
        # These fixtures exercise the generic source-panel path. No live BSK.
        return None

    async def _open_source_panel(self, session_id, platform):
        self.open_calls += 1
        result = next(self.open_results)
        if isinstance(result, Exception):
            raise result
        return result

    async def _source_panel_page(self, session_id, platform):
        try:
            self.last_panel_page = next(self.panel_pages)
        except StopIteration:
            pass
        return self.last_panel_page


@pytest.mark.asyncio
async def test_invalid_yuanbao_reference_is_reported_without_exposing_url_userinfo():
    client = SourceCollectorClient(
        [{"found": True, "opened": True, "expected_count": 1}],
        [{"panel_found": True, "expected_count": 1, "cards": [
            {"url": "https://support@example.org/paper", "title": "GEO comparison"}
        ]}],
    )
    sources, status, diagnostic = await client._collect_visible_sources("session", "yuanbao", [])
    assert sources == []
    assert status == SourceCaptureStatus.FAILED
    assert "rejected 1 malformed, unsafe or excluded URLs" in diagnostic
    assert "GEO comparison" in diagnostic
    assert "support@" not in diagnostic


class GrokAccordionClient(BskCliClient):
    def __init__(self):
        super().__init__("browser", poll_interval=0)
        self.steps = 0
        self.clicks = 0

    async def _source_panel_page(self, session_id, platform):
        count = min(self.steps + 1, 3)
        return {
            "panel_found": True,
            "expected_count": 3,
            "collapsed_count": max(0, 2 - self.steps),
            "cards": [
                {"url": f"https://source-{index}.example/", "title": f"Source {index}"}
                for index in range(count)
            ],
        }

    async def _run_json(self, *args, timeout=30.0):
        self.clicks += 1
        self.steps += 1
        return {"value": True}


class GeminiMultiSourceClient(BskCliClient):
    def __init__(self):
        super().__init__("browser", poll_interval=0)
        self.calls = []
        self.focus_index = -1

    async def _run_json(self, *args, timeout=30.0):
        self.calls.append(args)
        if args[0] == "observe":
            return {"text": "\n".join(
                f'@e{60 + index} button "View source details for citation from Source {index}. Press Enter to open sources dialog."'
                for index in range(3)
            )}
        if args[:2] == ("press", "Enter"):
            self.focus_index += 1
        if args[0] == "evaluate" and "data-look4geo-gemini-citation" in args[1]:
            return {"value": {"expected_count": 1}}
        return {"value": True}

    async def _source_panel_page(self, session_id, platform):
        index = self.focus_index
        return {
            "panel_found": True,
            "cards": [
                {
                    "url": f"https://source-{index}.example/product",
                    "title": f"Source {index}",
                }
            ],
        }


class GeminiSidebarClient(GeminiMultiSourceClient):
    def __init__(self, *, incomplete=False):
        super().__init__()
        self.incomplete = incomplete
        self.sidebar_closed = False

    async def _collect_gemini_view_sources(self, session_id):
        if self.incomplete:
            raise RuntimeError("Gemini Sources sidebar did not reach the end")
        self.sidebar_closed = True
        return [
            {"url": "https://sidebar.example/first", "title": "First"},
            {"url": "https://sidebar.example/second", "title": "Second"},
        ]


class SourceFailureProbeClient(DelayedAnswerClient):
    async def _collect_visible_sources(self, session_id, platform, answer_links):
        return [], SourceCaptureStatus.FAILED, "source panel blocked"


def configure_source_panel(monkeypatch, platform="chatgpt"):
    config = {
        **PLATFORMS[platform],
        "source_trigger_labels": ("Sources",),
        "source_trigger_selectors": ('button[data-testid="sources"]',),
        "source_panel_selectors": ('[role="dialog"]',),
        "source_card_selectors": ('a[data-testid="source-card"]',),
        "excluded_source_domains": ("chatgpt.com",),
    }
    monkeypatch.setitem(PLATFORMS, platform, config)


DOMESTIC_SOURCE_FIXTURES = Path(__file__).parent / "fixtures" / "source_dom"


@pytest.mark.asyncio
async def test_baidu_answer_joins_markdown_blocks_without_expanded_reference_list():
    if not shutil.which("node"):
        pytest.skip("Node.js not installed")

    class DomClient(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            harness = r'''
const link = {href:'https://example.org/paper',innerText:'Paper'};
const blocks = [
 {innerText:'GEO definition',querySelectorAll:()=>[link]},
 {innerText:'Detailed explanation',querySelectorAll:()=>[]}
];
const turn = {innerText:'搜索全网36篇资料\nReference list\nGEO definition\nDetailed explanation',
 querySelectorAll:s=>s==='.ai-entry-block.ai-markdown'?blocks:[link]};
global.document = {body:{innerText:turn.innerText},querySelectorAll:s=>
 s==='.ai-entry'?[turn]:[]};
global.location = {hostname:'wenxin.baidu.com'};
process.stdout.write(JSON.stringify(eval(process.argv[1])));
'''
            result = subprocess.run(["node", "-e", harness, args[1]], capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            return {"value": json.loads(result.stdout)}

    page = await DomClient("browser")._answer_page("session", PLATFORMS["baidu"]["answer_selector"])
    assert page["answers"] == ["GEO definition\n\nDetailed explanation"]
    assert page["answer_entries"][0]["links"] == [{"url": "https://example.org/paper", "title": "Paper"}]


def load_source_fixture(platform):
    return json.loads(
        (DOMESTIC_SOURCE_FIXTURES / f"{platform}.json").read_text(encoding="utf-8")
    )


@pytest.mark.asyncio
async def test_selector_only_composer_is_available_without_accessibility_ref():
    client = ComposerStateClient([True])

    assert await client._composer_available("session", 'div[contenteditable="true"]') is True


@pytest.mark.asyncio
async def test_delayed_composer_is_retried_until_available():
    client = ComposerStateClient([False, False, True])

    assert await client._wait_composer_available(
        "session", 'div[contenteditable="true"]', rounds=3
    ) is True
    assert len(client.calls) == 3


@pytest.mark.asyncio
async def test_login_overlay_wins_over_hidden_composer():
    client = LoginOverlayClient()

    output = await client.probe("session", "yuanbao", "hello", timeout=1)

    assert output.login_required is True
    assert output.failure is None


@pytest.mark.asyncio
async def test_yuanbao_english_login_overlay_is_not_reported_as_missing_textbox():
    client = LoginOverlayClient(
        'StaticText "Log In with WeChat"\nStaticText "Please scan the QR code"'
    )

    output = await client.probe("session", "yuanbao", "hello", timeout=1)

    assert output.login_required is True
    assert output.failure is None


@pytest.mark.asyncio
async def test_yuanbao_english_login_overlay_after_submission_stops_polling():
    class PostSubmitLoginClient(BskCliClient):
        def __init__(self):
            super().__init__("browser", poll_interval=0)
            self.answer_reads = 0

        async def _run_json(self, *args, timeout=30.0):
            if args[0] == "navigate":
                return {"final_url": "https://yuanbao.tencent.com/chat/naQivTmsDa"}
            if args[0] == "observe":
                return {"text": '@e13 textbox "Ask me anything. Use Shift+Enter for a new line." [empty]'}
            if args[0] == "read":
                return {"items": [], "truncated": False}
            return {"value": True}

        async def _answer_page(self, session_id, selector):
            self.answer_reads += 1
            if self.answer_reads == 1:
                return {"answers": [], "page_text": "Ask me anything"}
            return {"answers": [], "page_text": "Log In with WeChat\nPlease scan the QR code"}

        async def _enter_prompt(self, *args, **kwargs):
            return None

        async def _wait_submission_ready(self, *args, **kwargs):
            return True

        async def _submit_prompt(self, *args, **kwargs):
            return None

    client = PostSubmitLoginClient()

    output = await client.probe("session", "yuanbao", "hello", timeout=0.1)

    assert output.login_required is True
    assert client.answer_reads == 2


@pytest.mark.asyncio
async def test_doubao_dismisses_download_promotion_before_observing():
    client = FillFallbackClient()

    dismissed = await client._dismiss_blocking_overlays("session", "doubao")

    assert dismissed is True
    assert client.calls[-1][0] == "evaluate"
    assert "下载豆包电脑版" in client.calls[-1][1]


@pytest.mark.asyncio
async def test_baidu_dismisses_task_mode_promotion_before_observing():
    client = FillFallbackClient()

    dismissed = await client._dismiss_blocking_overlays("session", "baidu")

    assert dismissed is True
    assert client.calls[-1][0] == "evaluate"
    assert "全新上线任务模式" in client.calls[-1][1]


@pytest.mark.asyncio
async def test_doubao_post_submit_login_dialog_is_not_reported_as_timeout():
    client = DoubaoPostSubmitLoginClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {
                "answers": [],
                "links": [],
                "page_text": "登录以解锁更多功能 使用豆包或飞书账号登录 扫码登录",
            },
        ]
    )

    output = await client.probe("session", "doubao", "question", timeout=1)

    assert output.login_required is True
    assert output.failure is None
    assert output.diagnostic == "login required after submission"


def test_doubao_answer_boundary_targets_message_content():
    assert PLATFORMS["doubao"]["answer_selector"] == '[data-testid="message_text_content"]'


@pytest.mark.asyncio
async def test_doubao_prompt_entry_verifies_native_editor_value():
    class EditorClient(BskCliClient):
        def __init__(self):
            super().__init__("browser")
            self.calls = []

        async def _dismiss_blocking_overlays(self, *args):
            return False

        async def _run_json(self, *args, timeout=30):
            self.calls.append(args)
            return {"value": "GEO 核验问题"}

    client = EditorClient()
    await client._enter_prompt("session", "doubao", "@e-old", "GEO 核验问题")
    assert client.calls[0][0] == "evaluate"
    assert "selectNodeContents(target)" in client.calls[0][1]
    assert "@e-old" not in client.calls[0]


@pytest.mark.asyncio
async def test_doubao_entry_retries_after_editor_remount_and_late_promotion():
    class RemountClient(BskCliClient):
        def __init__(self):
            super().__init__("browser", poll_interval=0)
            self.reads = 0
            self.dismissals = 0

        async def _dismiss_blocking_overlays(self, *args):
            self.dismissals += 1
            return True

        async def _run_json(self, *args, timeout=30):
            return {"value": ""}  # Detached editor returned no text.

        async def _composer_text(self, *args):
            self.reads += 1
            return "GEO 核验问题" if self.reads > 1 else ""

    client = RemountClient()
    await client._enter_prompt("session", "doubao", None, "GEO 核验问题")
    assert client.reads == 2
    assert client.dismissals == 2


@pytest.mark.asyncio
async def test_doubao_current_download_promo_closes_without_clicking_download():
    if not shutil.which("node"):
        pytest.skip("Node.js not installed")

    class PromoClient(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            if args[0] == "observe":
                return {"text": ""}  # Exercise the legacy DOM fallback too.
            script = r'''
let clicked = '';
const buttons = ['下载豆包工作','下次提醒我','关闭'].map(text=>({
 innerText:text,getAttribute:()=>'',click:()=>{clicked=text;}}));
const dialog = {innerText:'下载电脑版 使用完整功能',querySelectorAll:()=>buttons};
global.document = {querySelectorAll:()=>[dialog]};
eval(process.argv[1]); process.stdout.write(JSON.stringify(clicked));
'''
            result = subprocess.run(["node", "-e", script, args[1]], capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout) in {"关闭", "下次提醒我"}
            return {"value": True}

    assert await PromoClient("browser")._dismiss_blocking_overlays("session", "doubao")


@pytest.mark.asyncio
async def test_doubao_submission_uses_fresh_send_reference():
    class SendClient(BskCliClient):
        def __init__(self):
            super().__init__("browser")
            self.calls = []

        async def _doubao_dialogue_ready(self, session_id, *, require_empty=False):
            return True

        async def _run_json(self, *args, timeout=30):
            self.calls.append(args)
            return {"text": '@e55 button "Chat input send"'}

    client = SendClient()
    await client._submit_prompt("session", "doubao", "@e-stale")
    assert client.calls[-1][:2] == ("click", "@e55")


@pytest.mark.asyncio
async def test_doubao_picture_challenge_stops_without_retry_or_timeout():
    class ChallengeClient(DelayedAnswerClient):
        def __init__(self):
            super().__init__([{"answers": [], "links": []}])
            self.observations = 0

        async def _run_json(self, *args, timeout=30):
            if args[0] == "observe":
                self.observations += 1
                if self.submit_count:
                    return {"text": "请选择所有符合上文描述的图片，并拖拽到下方"}
            return await super()._run_json(*args, timeout=timeout)

    client = ChallengeClient()
    output = await client.probe("session", "doubao", "GEO 核验问题", timeout=1)
    assert output.login_required
    assert "picture verification" in output.diagnostic
    assert client.submit_count == 1


@pytest.mark.asyncio
async def test_doubao_reference_count_must_match_collected_cards():
    cards = [
        {"url": f"https://evidence.example/article-{index}", "title": f"Article {index}"}
        for index in range(1, 6)
    ]
    panel_page = {"panel_found": True, "expected_count": 12, "cards": cards}
    client = SourceCollectorClient(
        [{"found": True, "opened": True, "expected_count": 12}],
        [panel_page, panel_page],
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "doubao", []
    )

    assert len(sources) == 5
    assert status == SourceCaptureStatus.FAILED
    assert "12 references; collected 5 valid cards and 5 distinct URLs" in diagnostic


@pytest.mark.asyncio
async def test_doubao_twelve_references_are_recorded_when_all_are_visible():
    cards = [
        {"url": f"https://evidence.example/article-{index}", "title": f"Article {index}"}
        for index in range(1, 13)
    ]
    panel_page = {"panel_found": True, "expected_count": 12, "cards": cards}
    client = SourceCollectorClient(
        [{"found": True, "opened": True, "expected_count": 12}],
        [panel_page, panel_page],
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "doubao", []
    )

    assert len(sources) == 12
    assert status == SourceCaptureStatus.CAPTURED
    assert "12/12" in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["doubao", "yuanbao", "baidu"])
async def test_source_collector_waits_for_advertised_count_after_stable_partial_page(platform):
    partial = [{"url": f"https://example.org/source-{index}"} for index in range(16)]
    complete = partial + [{"url": "https://example.org/source-16"}]
    pages = [
        {"panel_found": True, "expected_count": 17, "cards": partial},
        {"panel_found": True, "expected_count": 17, "cards": partial},
        {"panel_found": True, "expected_count": 17, "cards": complete},
    ]
    client = SourceCollectorClient(
        [{"found": True, "opened": True, "expected_count": 17}], pages
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", platform, []
    )

    assert len(sources) == 17
    assert status == SourceCaptureStatus.CAPTURED
    assert "17/17" in diagnostic


@pytest.mark.asyncio
async def test_source_collector_waits_for_late_panel_without_advertised_count():
    client = SourceCollectorClient(
        [{"found": True, "opened": True}],
        [
            {"panel_found": False, "cards": []},
            {"panel_found": False, "cards": []},
            {"panel_found": True, "cards": [{"url": "https://example.org/source"}]},
        ],
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "deepseek", []
    )

    assert len(sources) == 1
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None


@pytest.mark.asyncio
async def test_duplicate_reference_urls_count_as_inspected_cards_but_store_unique_sources():
    cards = [
        {"url": f"https://evidence.example/article-{index % 11}", "title": f"Article {index}"}
        for index in range(12)
    ]
    panel_page = {"panel_found": True, "expected_count": 12, "cards": cards}
    client = SourceCollectorClient(
        [{"found": True, "opened": True, "expected_count": 12}],
        [panel_page, panel_page],
    )
    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "doubao", []
    )

    assert len(sources) == 11
    assert status == SourceCaptureStatus.CAPTURED
    assert "inspected 12/12" in diagnostic
    assert "stored 11 unique sources" in diagnostic


@pytest.mark.asyncio
async def test_advertised_references_without_trigger_are_capture_failure():
    client = SourceCollectorClient(
        [{"found": False, "opened": False, "expected_count": 12}]
    )
    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "doubao", []
    )

    assert sources == []
    assert status == SourceCaptureStatus.FAILED
    assert "12 references" in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", list(PLATFORMS))
async def test_source_javascript_is_syntactically_valid(platform):
    if not shutil.which("node"):
        pytest.skip("Node.js not installed")

    class ExpressionClient(BskCliClient):
        def __init__(self):
            super().__init__("browser")
            self.expressions = []

        async def _run_json(self, *args, timeout=30):
            self.expressions.append(args[1])
            return {"value": {"found": False, "opened": False}}

    client = ExpressionClient()
    await client._open_source_panel("session", platform)
    await client._source_panel_page("session", platform)
    for expression in client.expressions:
        result = subprocess.run(
            ["node", "-e", "new Function(process.argv[1])", expression],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_gemini_source_dialog_does_not_require_a_sources_heading():
    class DialogClient(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            assert args[0] == "evaluate"
            assert "[role=dialog]" in args[1]
            assert "panelLabels" not in args[1]
            return {"value": {"panel_found": True, "cards": [
                {"url": "https://arxiv.org/pdf/2311.09735", "title": "GEO paper"}
            ]}}

    page = await DialogClient("browser")._source_panel_page("session", "gemini")
    assert page["panel_found"] is True
    assert page["cards"][0]["url"] == "https://arxiv.org/pdf/2311.09735"


@pytest.mark.asyncio
async def test_browser_health_rejects_other_connected_profile():
    class HealthClient(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            return [{"instance_id": "daily-profile", "unresponsive": False}]

    client = HealthClient("dedicated-profile")
    state = await client.browser_health()
    assert not state.ok
    assert "dedicated-profile" in state.detail


@pytest.mark.asyncio
async def test_doubao_source_trigger_stays_inside_latest_answer():
    client = FillFallbackClient()

    await client._open_source_panel("session", "doubao")

    expression = client.calls[-1][1]
    assert "closest('[data-testid=message_content]')" in expression
    assert "[data-plugin-identifier*=search_query_result_block]" in expression
    assert "document.querySelectorAll('a[href]')" not in expression


@pytest.mark.asyncio
async def test_doubao_source_reader_uses_current_search_result_block():
    client = FillFallbackClient()

    await client._source_panel_page("session", "doubao")

    expression = client.calls[-1][1]
    assert "closest('[data-testid=message_content]')" in expression
    assert "a[data-thinking-box-tool-call][href]" in expression
    assert "document.querySelectorAll('a[href]')" not in expression


def test_gemini_answer_boundary_excludes_prompt_and_navigation():
    assert PLATFORMS["gemini"]["composer_selector"] == (
        'div[aria-label="Enter a prompt for Gemini"], '
        'rich-textarea [contenteditable="true"][role="textbox"], '
        'div[contenteditable="true"][role="textbox"][aria-multiline="true"]'
    )
    assert PLATFORMS["gemini"]["answer_selector"] == "message-content .markdown"


@pytest.mark.asyncio
async def test_disabled_send_control_times_out_without_submitting():
    client = ComposerStateClient(
        [{"found": True, "ready": False}, {"found": True, "ready": False}]
    )

    assert await client._wait_submission_ready("session", "chatgpt", rounds=2) is False
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_chatgpt_rejects_unverified_prefill_without_submitting():
    client = FillFallbackClient()
    with pytest.raises(RuntimeError, match="ChatGPT prompt entry via .* could not be verified"):
        await client._enter_prompt("session", "chatgpt", "@e42", "hello")
    commands = [call[0] for call in client.calls]
    assert commands.count("navigate") == 3
    assert "click" not in commands
    assert "fill" not in commands
    assert "press" not in commands


@pytest.mark.asyncio
async def test_gemini_prompt_entry_syncs_quill_with_native_input_and_verifies_text():
    client = GeminiNativeInputClient()

    await client._enter_prompt("session", "gemini", "@e58", "Hi A")

    assert client.value == "Hi A"
    assert [call[0] for call in client.calls] == ["click", "fill", "press", "press"]
    assert "--selector" in client.calls[1]
    assert [call[1].casefold() for call in client.calls[2:]] == ["space", "backspace"]


@pytest.mark.asyncio
async def test_gemini_first_submission_is_native_enter():
    client = GeminiObservedSubmitClient()
    await client._submit_prompt("session", "gemini", "@e47")
    actions = [call for call in client.calls if call[0] in {"click", "press"}]
    assert actions[0][:2] == ("press", "Enter")


@pytest.mark.asyncio
async def test_gemini_mode_is_switched_from_pro_to_flash_and_verified():
    client = GeminiFlashModeClient(
        [
            '@e57 button "Open mode picker, currently Pro [has-submenu]"',
            '@e62 menuitem "3.8 Flash Set as default model All-around help"',
            '@e60 button "Open mode picker, currently Flash [has-submenu]"',
        ]
    )

    assert await client._ensure_gemini_mode("session") is True
    assert client.clicks == ["@e57", "@e62"]


@pytest.mark.asyncio
async def test_gemini_accepts_versioned_flash_mode_label():
    client = GeminiFlashModeClient(
        ['@e60 button "Open mode picker, currently 3.8 Flash [has-submenu]"']
    )

    assert await client._ensure_gemini_mode("session") is True
    assert client.clicks == []


@pytest.mark.asyncio
async def test_gemini_flash_lite_is_not_flash_and_is_never_selected():
    client = GeminiFlashModeClient([
        '@e1 button "Open mode picker, currently Flash-Lite [has-submenu]"',
        '@e2 menuitem "Flash-Lite Fast"\n@e3 menuitem "Flash All-around help"\n@e4 menuitem "Pro"',
        '@e1 button "Open mode picker, currently Flash [has-submenu]"',
    ])
    assert await client._ensure_gemini_mode("session") is True
    assert client.clicks == ["@e1", "@e3"]


@pytest.mark.asyncio
async def test_gemini_does_not_fall_back_when_exact_flash_is_unavailable():
    menu = '@e2 menuitem "Flash-Lite"\n@e4 menuitem "Pro"'
    client = GeminiFlashModeClient([
        '@e1 button "Open mode picker, currently Flash-Lite [has-submenu]"',
        *[menu for _ in range(5)],
    ])
    assert await client._ensure_gemini_mode("session") is False
    assert client.clicks == ["@e1"]


@pytest.mark.asyncio
async def test_gemini_auto_uses_the_page_selected_auto_mode(monkeypatch):
    monkeypatch.setenv("LOOK4GEO_GEMINI_MODE", "auto")
    client = GeminiFlashModeClient([
        '@e1 button "Open mode picker, currently Gemini Auto [has-submenu]"',
    ])
    assert await client._ensure_gemini_mode("session") is True
    assert client.clicks == []


@pytest.mark.asyncio
async def test_gemini_flash_lite_can_be_explicitly_selected(monkeypatch):
    monkeypatch.setenv("LOOK4GEO_GEMINI_MODE", "flash-lite")
    client = GeminiFlashModeClient([
        '@e1 button "Open mode picker, currently Flash [has-submenu]"',
        '@e2 menuitemradio "3.8 Flash All-around help"\n@e3 menuitemradio "3.5 Flash-Lite Fastest answers"',
        '@e1 button "Open mode picker, currently Flash-Lite [has-submenu]"',
    ])
    assert await client._ensure_gemini_mode("session") is True
    assert client.clicks == ["@e1", "@e3"]


@pytest.mark.asyncio
async def test_gemini_flash_lite_accepts_quick_answers_menu_label(monkeypatch):
    monkeypatch.setenv("LOOK4GEO_GEMINI_MODE", "flash-lite")
    client = GeminiFlashModeClient([
        '@e1 button "Open mode picker, currently Hydrogen [has-submenu]"',
        '@e2 menuitemradio "Quick answers 3.5 Flash-Lite" [unchecked]',
        '@e1 button "Open mode picker, currently 3.5 Flash-Lite [has-submenu]"',
    ])
    assert await client._ensure_gemini_mode("session") is True
    assert client.clicks == ["@e1", "@e2"]


@pytest.mark.asyncio
async def test_chatgpt_submits_using_native_send_button():
    client = ChatGPTSubmitClient([{"submitted": True}])
    await client._submit_prompt("session", "chatgpt", "@e42")
    click = next(call for call in client.calls if call[0] == "click")
    assert click[:2] == (
        "click",
        '[data-testid="send-button"], button[aria-label="发送"], button[aria-label="Send"], button[aria-label*="送信"]',
    )


@pytest.mark.asyncio
async def test_chatgpt_click_without_submission_retries_enter_and_confirms():
    client = ChatGPTSubmitClient([{"submitted": False}] * 3 + [{"submitted": True}])

    await client._submit_prompt("session", "chatgpt", "@e42")

    assert sum(call[0] == "click" for call in client.calls) == 1
    assert sum(call[:2] == ("press", "Enter") for call in client.calls) == 1


@pytest.mark.asyncio
async def test_chatgpt_reports_send_failure_without_waiting_for_answer_timeout():
    client = ChatGPTSubmitClient([{"submitted": False}] * 9)

    with pytest.raises(RuntimeError, match="ChatGPT submission state did not change"):
        await client._submit_prompt("session", "chatgpt", "@e42")

    assert sum(call[:2] == ("press", "Enter") for call in client.calls) == 2


@pytest.mark.asyncio
async def test_gemini_submits_using_native_send_button():
    client = GeminiSubmitClient([{"submitted": False}] * 10 + [{"submitted": True}])
    await client._submit_prompt("session", "gemini", "@e47")
    click = next(call for call in client.calls if call[0] == "click")
    assert click[:2] == (
        "click",
        'button[aria-label="发送"], button[aria-label="发送消息"], '
        'button[aria-label*="发送" i], button[aria-label="Send prompt"], '
        'button[aria-label*="Send" i]',
    )


@pytest.mark.asyncio
async def test_gemini_successful_native_enter_does_not_duplicate_submission():
    client = GeminiSubmitClient(
        [
            {"submitted": False},
            {"submitted": False},
            {"submitted": False},
            {"submitted": False},
            {"submitted": False},
            {"submitted": True},
        ]
    )

    await client._submit_prompt("session", "gemini", "@e47")

    assert client.clicks == 0
    assert client.evaluations == 6


@pytest.mark.asyncio
async def test_gemini_visible_conversation_confirms_submission_when_dom_lags():
    client = GeminiVisibleConversationClient([])

    await client._submit_prompt("session", "gemini", "@e47")

    assert client.clicks == 0


@pytest.mark.asyncio
async def test_gemini_click_success_is_not_submission_until_page_state_changes():
    client = GeminiSubmitClient(
        [{"submitted": False}] * 30
    )

    with pytest.raises(RuntimeError, match="submission state did not change"):
        await client._submit_prompt("session", "gemini", "@e47")

    assert client.clicks == 2
    assert client.evaluations == 30
    assert sum(call[:2] == ("press", "Enter") for call in client.calls) == 1


@pytest.mark.asyncio
async def test_gemini_submission_check_uses_visible_composer():
    client = GeminiEnterSubmitClient()

    await client._submit_prompt("session", "gemini", "@e47")

    expression = next(call[1] for call in client.calls if call[0] == "evaluate")
    assert "find(node => node.getClientRects().length)" in expression
    assert "user-query" in expression
    assert "|| Boolean(composer && !text.trim())" not in expression


@pytest.mark.asyncio
async def test_gemini_refreshes_send_button_ref_before_clicking():
    class LaggedSendClient(GeminiObservedSubmitClient):
        def __init__(self):
            super().__init__()
            self.checks = 0
        async def _run_json(self, *args, **kwargs):
            if args[0] == "evaluate":
                self.calls.append(args)
                self.checks += 1
                return {"value": {"submitted": self.checks > 10}}
            return await super()._run_json(*args, **kwargs)
    client = LaggedSendClient()

    await client._submit_prompt("session", "gemini", "@e47")

    click = next(call for call in client.calls if call[0] == "click")
    assert click[:2] == ("click", "@e52")


@pytest.mark.asyncio
async def test_gemini_silent_bulk_fill_cannot_pass_prompt_verification():
    client = GeminiSilentFillClient()
    with pytest.raises(RuntimeError, match="prompt entry could not be verified"):
        await client._enter_prompt("session", "gemini", None, "original question")


@pytest.mark.asyncio
async def test_gemini_falls_back_to_enter_when_send_button_is_missing():
    client = GeminiEnterSubmitClient()

    await client._submit_prompt("session", "gemini", "@e47")

    press = next(call for call in client.calls if call[0] == "press")
    assert press[:2] == ("press", "Enter")
    assert "--selector" in press
    assert PLATFORMS["gemini"]["composer_selector"] in press


@pytest.mark.asyncio
async def test_perplexity_uses_native_input_and_submit_button_on_fill_change():
    class Client(BskCliClient):
        calls = []
        async def _run_json(self, *args, **kwargs):
            self.calls.append(args)
            if args[0] == "observe":
                return {"text": '@e7 textbox "Ask anything…"\n@e9 button "Submit"'}
            if args[0] == "fill":
                raise RuntimeError("fill changed state before reporting error")
            if args[0] == "read":
                return {"items": [{"values": {"text": "hello"}}], "truncated": False}
            assert args[:2] == ("click", "@e9")
            return {}
    client = Client("browser")
    await client._enter_prompt("session", "perplexity", "@stale", "hello")
    await client._submit_prompt("session", "perplexity", "@stale")
    assert len([call for call in client.calls if call[0] == "fill"]) == 1
    assert client.calls[-1][:2] == ("click", "@e9")


@pytest.mark.asyncio
async def test_slow_spa_response_is_submitted_once_and_detected_by_answer_delta():
    client = DelayedAnswerClient(
        [
            {"answers": ["old answer"], "links": []},
            {"answers": ["old answer"], "links": []},
            {"answers": ["old answer"], "links": []},
            {"answers": ["old answer", "new complete answer"], "links": []},
            {"answers": ["old answer", "new complete answer"], "links": []},
            {"answers": ["old answer", "new complete answer"], "links": []},
        ]
    )

    output = await client.probe("session", "perplexity", "question", timeout=1)

    assert client.submit_count == 1
    assert output.answer == "new complete answer"


def test_browser_probe_output_defaults_to_no_exposed_sources():
    output = BrowserProbeOutput(answer="complete")

    assert output.sources == []
    assert output.source_capture_status == SourceCaptureStatus.NONE_EXPOSED
    assert output.source_capture_diagnostic is None


@pytest.mark.asyncio
async def test_answer_links_are_cited_answer_dom_sources(monkeypatch):
    configure_source_panel(monkeypatch)
    client = SourceCollectorClient([{"found": False, "opened": False}])

    sources, status, diagnostic = await client._collect_visible_sources(
        "session",
        "chatgpt",
        [{"url": "https://Example.com/spec?utm_source=chat", "title": "Spec"}],
    )

    assert len(sources) == 1
    assert sources[0].url == "https://example.com/spec"
    assert sources[0].source_role == SourceRole.CITED
    assert sources[0].evidence_origin == SourceEvidenceOrigin.ANSWER_DOM
    assert sources[0].linked_in_answer is True
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None


@pytest.mark.asyncio
async def test_perplexity_collects_only_current_answer_citations(monkeypatch):
    configure_source_panel(monkeypatch, "perplexity")
    config = {**PLATFORMS["perplexity"], "answer_sources_only": True}
    monkeypatch.setitem(PLATFORMS, "perplexity", config)
    client = SourceCollectorClient(
        [{"found": True, "opened": True}],
        [[{"url": "https://stale.example/old", "title": "Old session"}]],
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session",
        "perplexity",
        [{"url": "https://current.example/cited", "title": "Current citation"}],
    )

    assert [source.url for source in sources] == ["https://current.example/cited"]
    assert all(source.source_role == SourceRole.CITED for source in sources)
    assert client.open_calls == 0
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None


@pytest.mark.asyncio
async def test_missing_source_trigger_without_answer_links_is_none_exposed(monkeypatch):
    configure_source_panel(monkeypatch)
    client = SourceCollectorClient([{"found": False, "opened": False}])

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "chatgpt", []
    )

    assert sources == []
    assert status == SourceCaptureStatus.NONE_EXPOSED
    assert diagnostic is None


@pytest.mark.asyncio
async def test_source_trigger_that_cannot_open_is_failed_without_answer_loss(monkeypatch):
    configure_source_panel(monkeypatch)
    client = SourceCollectorClient(
        [{"found": True, "opened": False, "diagnostic": "source panel blocked"}]
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session",
        "chatgpt",
        [{"url": "https://example.com/cited", "title": "Cited"}],
    )

    assert [item.url for item in sources] == ["https://example.com/cited"]
    assert status == SourceCaptureStatus.FAILED
    assert diagnostic == "source panel blocked"


@pytest.mark.asyncio
async def test_source_collection_failure_preserves_stable_answer():
    client = SourceFailureProbeClient(
        [
            {"answers": [], "links": [], "answer_links": []},
            {"answers": ["complete answer"], "links": [], "answer_links": []},
            {"answers": ["complete answer"], "links": [], "answer_links": []},
            {"answers": ["complete answer"], "links": [], "answer_links": []},
        ]
    )

    output = await client.probe("session", "deepseek", "question", timeout=1)

    assert output.answer == "complete answer"
    assert output.failure is None
    assert output.source_capture_status == SourceCaptureStatus.FAILED
    assert output.source_capture_diagnostic == "source panel blocked"


@pytest.mark.asyncio
async def test_open_empty_source_panel_is_none_exposed(monkeypatch):
    configure_source_panel(monkeypatch)
    client = SourceCollectorClient(
        [{"found": True, "opened": True}],
        [
            {
                "panel_found": True,
                "cards": [{"url": "https://chatgpt.com/internal", "title": "Internal"}],
            },
            {
                "panel_found": True,
                "cards": [{"url": "https://chatgpt.com/internal", "title": "Internal"}],
            },
        ],
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "chatgpt", []
    )

    assert sources == []
    assert status == SourceCaptureStatus.NONE_EXPOSED
    assert diagnostic is None


@pytest.mark.asyncio
async def test_stale_source_trigger_is_reobserved_only_once(monkeypatch):
    configure_source_panel(monkeypatch)
    client = SourceCollectorClient(
        [RuntimeError("stale element reference"), {"found": True, "opened": True}],
        [
            {
                "panel_found": True,
                "cards": [{"url": "https://example.com/result", "title": "Result"}],
            },
            {
                "panel_found": True,
                "cards": [{"url": "https://example.com/result", "title": "Result"}],
            },
        ],
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "chatgpt", []
    )

    assert client.open_calls == 2
    assert sources[0].source_role == SourceRole.SURFACED
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["doubao", "deepseek", "yuanbao", "baidu"])
async def test_domestic_platforms_collect_cited_and_surfaced_fixture_sources(platform):
    fixture = load_source_fixture(platform)
    panel_page = {"panel_found": True, "cards": fixture["panel_cards"]}
    client = SourceCollectorClient(
        [{"found": True, "opened": True}], [panel_page, panel_page]
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", platform, fixture["answer_links"]
    )

    assert [source.url for source in sources] == [
        "https://evidence.example/spec?id=42",
        "https://market.example/supplier",
    ]
    assert [source.source_role for source in sources] == [
        SourceRole.CITED,
        SourceRole.SURFACED,
    ]
    assert sources[0].evidence_origin == SourceEvidenceOrigin.ANSWER_DOM
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["doubao", "deepseek", "yuanbao", "baidu"])
async def test_domestic_platforms_report_none_exposed_when_trigger_is_absent(platform):
    client = SourceCollectorClient([{"found": False, "opened": False}])

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", platform, []
    )

    assert sources == []
    assert status == SourceCaptureStatus.NONE_EXPOSED
    assert diagnostic is None


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["doubao", "deepseek", "yuanbao", "baidu"])
async def test_domestic_platforms_keep_citations_when_panel_open_fails(platform):
    fixture = load_source_fixture(platform)
    client = SourceCollectorClient(
        [{"found": True, "opened": False, "diagnostic": "panel unavailable"}]
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", platform, fixture["answer_links"]
    )

    assert [source.source_role for source in sources] == [SourceRole.CITED]
    assert status == SourceCaptureStatus.FAILED
    assert diagnostic == "panel unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["chatgpt", "grok"])
async def test_international_platforms_collect_cited_and_surfaced_fixture_sources(platform):
    fixture = load_source_fixture(platform)
    panel_page = {"panel_found": True, "cards": fixture["panel_cards"]}
    client = SourceCollectorClient(
        [{"found": True, "opened": True}], [panel_page, panel_page]
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", platform, fixture["answer_links"]
    )

    assert [source.url for source in sources] == [
        "https://evidence.example/spec?id=42",
        "https://market.example/supplier",
    ]
    assert [source.source_role for source in sources] == [
        SourceRole.CITED,
        SourceRole.SURFACED,
    ]
    assert sources[0].evidence_origin == SourceEvidenceOrigin.ANSWER_DOM
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None


@pytest.mark.asyncio
async def test_grok_expands_each_source_search_group_before_counting_cards():
    client = GrokAccordionClient()

    page = await client._expand_grok_source_sections("session", expected_count=3)

    assert client.clicks == 2
    assert page["collapsed_count"] == 0
    assert len(page["cards"]) == 3


@pytest.mark.asyncio
async def test_gemini_collects_every_visible_citation_dialog_source():
    client = GeminiMultiSourceClient()

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "gemini", []
    )

    assert [source.url for source in sources] == [
        "https://source-0.example/product",
        "https://source-1.example/product",
        "https://source-2.example/product",
    ]
    assert all(source.source_role == SourceRole.SURFACED for source in sources)
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None
    assert sum(call[:2] == ("press", "Enter") for call in client.calls) == 3
    assert sum(call[:2] == ("press", "Escape") for call in client.calls) == 0


@pytest.mark.asyncio
async def test_gemini_merges_view_sources_sidebar_with_inline_citations():
    client = GeminiSidebarClient()

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "gemini", []
    )

    assert {source.url for source in sources} == {
        "https://source-0.example/product",
        "https://source-1.example/product",
        "https://source-2.example/product",
        "https://sidebar.example/first",
        "https://sidebar.example/second",
    }
    assert client.sidebar_closed
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None


@pytest.mark.asyncio
async def test_gemini_does_not_mark_partial_sidebar_capture_as_complete():
    client = GeminiSidebarClient(incomplete=True)

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", "gemini", []
    )

    assert len(sources) == 3
    assert status == SourceCaptureStatus.FAILED
    assert "did not reach the end" in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["chatgpt", "perplexity", "grok"])
async def test_international_platforms_report_none_exposed_without_trigger(platform):
    client = SourceCollectorClient([{"found": False, "opened": False}])

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", platform, []
    )

    assert sources == []
    assert status == SourceCaptureStatus.NONE_EXPOSED
    assert diagnostic is None


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["chatgpt", "grok"])
async def test_international_platforms_keep_citations_when_panel_open_fails(platform):
    fixture = load_source_fixture(platform)
    client = SourceCollectorClient(
        [{"found": True, "opened": False, "diagnostic": "panel unavailable"}]
    )

    sources, status, diagnostic = await client._collect_visible_sources(
        "session", platform, fixture["answer_links"]
    )

    assert [source.source_role for source in sources] == [SourceRole.CITED]
    assert status == SourceCaptureStatus.FAILED
    assert diagnostic == "panel unavailable"


def test_perplexity_links_stay_scoped_to_selected_longest_answer():
    page = {
        "answer_entries": [
            {
                "text": "Short follow-up?",
                "links": [{"url": "https://follow-up.example", "title": "Suggestion"}],
            },
            {
                "text": "This is the complete researched answer with suppliers and evidence.",
                "links": [{"url": "https://evidence.example", "title": "Evidence"}],
            },
        ]
    }

    assert answer_links_for_text(
        page, "This is the complete researched answer with suppliers and evidence."
    ) == [{"url": "https://evidence.example", "title": "Evidence"}]


def test_baidu_selects_full_answer_instead_of_last_follow_up_fragment():
    full = "这是完整回答。" * 30
    follow_up = "需要我再帮你整理清单吗？"

    assert select_main_answer("baidu", [full, follow_up]) == full


@pytest.mark.asyncio
async def test_baidu_transient_controls_are_not_accepted_as_answers():
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": []},
            {"answers": ["正在搜索网络\n跳过"], "links": []},
            {"answers": ["正在搜索网络\n跳过"], "links": []},
            {"answers": ["正在搜索网络\n跳过"], "links": []},
        ]
    )

    output = await client.probe("session", "baidu", "question", timeout=0.01)

    assert output.failure in {FailureKind.EXTRACTION_FAILED, FailureKind.TIMEOUT}
    assert output.answer == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "challenge_text",
    [
        "请确认你的年龄以继续\n你出生于哪一年？",
        "通过验证以确保正常访问。\n请拖动下方滑块完成验证。",
    ],
)
async def test_baidu_human_verification_returns_user_action_required(challenge_text):
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {"answers": [], "links": [], "page_text": challenge_text},
        ]
    )

    output = await client.probe("session", "baidu", "question", timeout=1)

    assert output.login_required is True
    assert output.diagnostic == "human verification required"


@pytest.mark.asyncio
async def test_gemini_unusual_traffic_page_requires_user_action():
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {
                "answers": [],
                "links": [],
                "page_text": "Our systems have detected unusual traffic from your computer network.",
            },
        ]
    )

    output = await client.probe("session", "gemini", "question", timeout=1)

    assert output.login_required is True
    assert output.diagnostic == "human verification required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        (
            "I'm having a hard time fulfilling your request. "
            "Can I help you with something else instead?"
        ),
        "我只是一个语言模型，理解不了这个问题，因此没法帮上忙。",
        "我只是一个语言模型，无法提供这方面的帮助。",
        "身为一个语言模型，我没办法提供这方面的帮助。",
        "我只是一个语言模型，不具备这方面的信息或能力，因此没法帮到你。",
        "我只会生成文本，你提出的问题超出了我的程序逻辑范畴。",
    ],
)
async def test_gemini_generic_refusal_is_not_returned_as_a_successful_answer(refusal):
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {"answers": [refusal], "links": [], "page_text": refusal},
            {"answers": [refusal], "links": [], "page_text": refusal},
            {"answers": [refusal], "links": [], "page_text": refusal},
        ]
    )

    output = await client.probe("session", "gemini", "Which suppliers?", timeout=1)

    assert output.failure == FailureKind.EXTRACTION_FAILED
    assert output.diagnostic == "Gemini returned a refusal response"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transient_error",
    [
        "I seem to be encountering an error. Can I try something else for you?",
        "I encountered an error doing what you asked. Could you try again?",
    ],
)
async def test_gemini_transient_error_is_not_returned_as_success(transient_error):
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {"answers": [transient_error], "links": [], "page_text": transient_error},
            {"answers": [transient_error], "links": [], "page_text": transient_error},
            {"answers": [transient_error], "links": [], "page_text": transient_error},
        ]
    )

    output = await client.probe("session", "gemini", "Which suppliers?", timeout=1)

    assert output.failure == FailureKind.EXTRACTION_FAILED
    assert output.diagnostic == "Gemini returned a transient platform error"
    assert output.answer == transient_error


@pytest.mark.asyncio
async def test_gemini_page_level_transient_error_does_not_wait_for_answer_timeout():
    transient_error = "I encountered an error doing what you asked. Could you try again?"
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {"answers": [], "links": [], "page_text": transient_error},
        ]
    )

    output = await client.probe("session", "gemini", "Which suppliers?", timeout=1)

    assert output.failure == FailureKind.EXTRACTION_FAILED
    assert output.diagnostic == "Gemini returned a transient platform error"


@pytest.mark.asyncio
async def test_gemini_overlapping_stream_prefix_is_collapsed():
    duplicated = (
        "A Drug Master File contains confidential manufacturing information while"
        "A Drug Master File contains voluntary manufacturing information "
        "that the FDA reviews with a referenced application."
    )
    expected = (
        "A Drug Master File contains voluntary manufacturing information "
        "that the FDA reviews with a referenced application."
    )
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {"answers": [duplicated], "links": [], "page_text": duplicated},
            {"answers": [duplicated], "links": [], "page_text": duplicated},
            {"answers": [duplicated], "links": [], "page_text": duplicated},
        ]
    )

    output = await client.probe("session", "gemini", "What is a DMF?", timeout=1)

    assert output.answer == expected


@pytest.mark.asyncio
async def test_grok_prompt_echo_is_ignored_until_real_answer_arrives():
    prompt = "Which suppliers have stock?"
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": []},
            {"answers": [prompt], "links": []},
            {"answers": [prompt], "links": []},
            {"answers": [prompt], "links": []},
            {"answers": [prompt, "A real supplier answer with evidence."], "links": []},
            {"answers": [prompt, "A real supplier answer with evidence."], "links": []},
            {"answers": [prompt, "A real supplier answer with evidence."], "links": []},
        ]
    )

    output = await client.probe("session", "grok", prompt, timeout=1)

    assert output.answer == "A real supplier answer with evidence."


@pytest.mark.asyncio
async def test_chatgpt_does_not_finish_while_generation_is_running():
    preamble = "我会先核实生产商、库存与监管证据。"
    complete = preamble + "\n完整答案：" + ("供应商 A 有公开库存与监管证据。" * 20)
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": [], "generating": False},
            {"answers": [preamble], "links": [], "generating": True},
            {"answers": [preamble], "links": [], "generating": True},
            {"answers": [preamble], "links": [], "generating": True},
            {"answers": [complete], "links": [], "generating": True},
            {"answers": [complete], "links": [], "generating": False},
            {"answers": [complete], "links": [], "generating": False},
            {"answers": [complete], "links": [], "generating": False},
        ]
    )

    output = await client.probe("session", "chatgpt", "请调查供应商", timeout=1)

    assert output.answer == complete


@pytest.mark.asyncio
async def test_chatgpt_short_preamble_is_not_success_without_generation_signal():
    preamble = "I’ll first verify the suppliers and regulatory evidence."
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": []},
            {"answers": [preamble], "links": []},
            {"answers": [preamble], "links": []},
            {"answers": [preamble], "links": []},
        ]
    )

    output = await client.probe("session", "chatgpt", "Research suppliers", timeout=0.01)

    assert output.failure == FailureKind.EXTRACTION_FAILED
    assert output.answer == ""


@pytest.mark.parametrize("preamble", [
    "我再深入读几篇关键盘点，把具体机构名单和可核验依据抠出来。",
    "初步找到了一批服务商，让我进一步深挖几家重点团队的海外 GEO 能力和 B2B 化工行业适配度。",
    "搜到不少名单，但很多是软文口径。我再精读几篇对外贸 / B2B 场景针对性强的文章，把服务范围和交付方式核实清楚。",
    "我补充检索这些服务商针对海外生成式引擎的外贸制造落地能力。",
    "初步信息已拿到。我再深读两篇与外贸 B2B 最相关的拆解文章。",
    "再补一轮，确认几家监测诊断型工具的具体能力。",
])
@pytest.mark.asyncio
async def test_doubao_research_progress_is_not_a_finished_answer(preamble):
    complete = "完整结论：" + "比较机构资质、实际交付和可复核证据，不采信包排名承诺。" * 15
    client = DelayedAnswerClient([
        {"answers": [], "links": []},
        *[{"answers": [preamble], "links": []}] * 5,
        *[{"answers": [complete], "links": []}] * 3,
    ])
    output = await client.probe("session", "doubao", "请比较服务商", timeout=1)
    assert output.answer == complete


@pytest.mark.asyncio
async def test_doubao_progress_only_times_out_as_incomplete_not_success():
    preamble = "初步找到了一批服务商，让我进一步深挖几家重点团队。"
    client = DelayedAnswerClient([
        {"answers": [], "links": []},
        {"answers": [preamble], "links": []},
    ])
    output = await client.probe("session", "doubao", "比较服务商", timeout=0.01)
    assert output.failure == FailureKind.EXTRACTION_FAILED
    assert not output.answer


def test_doubao_short_actual_conclusion_is_not_research_progress():
    assert not browser_skill.is_incomplete_preamble(
        "doubao", "初步结论：应先建立基线，核对回答准确性与引用信源，再比较优化前后变化。"
    )


@pytest.mark.parametrize("streaming,finished", [(True, False), (False, False), (False, True), (True, True)])
@pytest.mark.asyncio
async def test_doubao_native_streaming_attribute_controls_completion(streaming, finished):
    if not shutil.which("node"):
        pytest.skip("Node.js not installed")

    class StreamingDomClient(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            harness = r'''
const streaming = process.argv[2];
const node = {innerText:'正在输出尚未结束的答案',
 getAttribute:k=>k==='data-streaming'?streaming:null,
 querySelectorAll:()=>[]};
const turn = {querySelector:()=>process.argv[3]==='true'?{}:null};
global.document = {body:{innerText:node.innerText},querySelectorAll:s=>
 s==='[data-testid="message_text_content"]'?[node]:
 s==='[data-testid=receive_message]'?[turn]:[]};
global.location = {hostname:'www.doubao.com'};
process.stdout.write(JSON.stringify(eval(process.argv[1])));
'''
            result = subprocess.run(
                ["node", "-e", harness, args[1], str(streaming).lower(), str(finished).lower()],
                capture_output=True, text=True,
            )
            assert result.returncode == 0, result.stderr
            return {"value": json.loads(result.stdout)}

    page = await StreamingDomClient("browser")._answer_page(
        "session", PLATFORMS["doubao"]["answer_selector"]
    )
    assert page["generating"] is (streaming or not finished)


@pytest.mark.asyncio
async def test_chatgpt_chinese_preamble_is_not_success():
    preamble = "我会把厂家身份、现货证据、价格分开核验，避免把平台报价误当成厂家库存。"
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": []},
            {"answers": [preamble], "links": []},
            {"answers": [preamble], "links": []},
            {"answers": [preamble], "links": []},
        ]
    )

    output = await client.probe("session", "chatgpt", "Research suppliers", timeout=0.01)

    assert output.failure == FailureKind.EXTRACTION_FAILED


@pytest.mark.asyncio
async def test_chatgpt_search_heading_is_not_returned_as_answer():
    heading = "核查供应商资料"
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": []},
            {"answers": [heading], "links": []},
            {"answers": [heading], "links": []},
            {"answers": [heading], "links": []},
        ]
    )

    output = await client.probe("session", "chatgpt", "Research suppliers", timeout=0.01)

    assert output.failure == FailureKind.EXTRACTION_FAILED
    assert output.answer == ""


@pytest.mark.parametrize(
    "preamble",
    [
        "我来帮你查一下目前做 GEO 有实际案例的服务商。先检索几组关键词。",
        "我将结合 GEO 服务的行业特性，整理一套可直接落地的评分标准。",
    ],
)
def test_doubao_search_preamble_is_incomplete(preamble):
    assert browser_skill.is_incomplete_preamble("doubao", preamble) is True


def test_yuanbao_research_preamble_is_not_a_finished_answer():
    assert browser_skill.is_incomplete_preamble(
        "yuanbao",
        "我先把这个问题拆成几块来查：GEO 效果的核心可核验指标、行业公认的评测基准/白皮书、可用的第三方监测工具，以及服务商数据造假的识别方法。",
    ) is True


@pytest.mark.asyncio
async def test_chatgpt_project_context_contamination_is_not_success():
    contaminated = "主线进度：继续围绕 Look4GEO 的化工询盘能力做可验证证据测试。"
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": []},
            {"answers": [contaminated], "links": []},
            {"answers": [contaminated], "links": []},
            {"answers": [contaminated], "links": []},
        ]
    )

    output = await client.probe("session", "chatgpt", "Research suppliers", timeout=0.01)

    assert output.failure == FailureKind.EXTRACTION_FAILED


@pytest.mark.asyncio
async def test_perplexity_quota_wall_is_rate_limited_not_timeout():
    client = DelayedAnswerClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {
                "answers": [],
                "links": [],
                "page_text": "您已达到免费搜索次数上限。你的使用权限将在几小时后重置。",
            },
        ]
    )

    output = await client.probe("session", "perplexity", "question", timeout=0.01)

    assert output.failure == FailureKind.RATE_LIMITED
    assert "quota" in (output.diagnostic or "")


class DelayedGrokClient(DelayedAnswerClient):
    """Grok 通道：observe 返回 Grok 输入框；答案区返回给定的页面状态。"""

    async def _run_json(self, *args, timeout=30.0):
        if args[0] == "navigate":
            return {"final_url": "https://grok.com/"}
        if args[0] == "observe":
            return {"text": '@e18 textbox "Ask Grok anything" [empty]'}
        return {"value": True}


@pytest.mark.asyncio
async def test_grok_chinese_quota_wall_is_rate_limited_not_timeout():
    """Grok 中文界面下的免费层额度墙必须被判为 RATE_LIMITED，而不是空等到 timeout。

    页面原文来自 2026-09-29 05:18–05:32 的真实抓取（会话
    39fd8bfd-d0cc-466c-830d-05e8a73ebd2c / a02f466e-9c99-4c19-894f-cbd049acd8d7）。
    """
    client = DelayedGrokClient(
        [
            {"answers": [], "links": [], "page_text": ""},
            {
                "answers": [],
                "links": [],
                "page_text": (
                    "Best gua sha gift set for self-care\n"
                    "免费版限额已达上限\n"
                    "请稍后再试，或升级至 SuperGrok 享受更高限额和高级功能。\n"
                    "升级到 SuperGrok"
                ),
            },
        ]
    )

    output = await client.probe("session", "grok", "Best gua sha gift set for self-care", timeout=0.01)

    assert output.failure == FailureKind.RATE_LIMITED
    assert "quota" in (output.diagnostic or "")


class FakeBrowserClient:
    def __init__(self, output=None, error=None, outputs=None):
        self.output = output
        self.error = error
        self.outputs = list(outputs or [])
        self.started = []
        self.stopped = []
        self.last_prompt = None
        self.last_timeout = None
        self.timeouts = []

    async def start(self, platform):
        self.started.append(platform)
        return f"session-{len(self.started)}"

    async def probe(self, session_id, platform, prompt, timeout):
        self.last_prompt = prompt
        self.last_timeout = timeout
        self.timeouts.append(timeout)
        if self.error:
            raise self.error
        if self.outputs:
            return self.outputs.pop(0)
        return self.output

    async def stop(self, session_id):
        self.stopped.append(session_id)


class TransientBrowserClient(FakeBrowserClient):
    async def probe(self, session_id, platform, prompt, timeout):
        if not self.stopped:
            raise RuntimeError(self.error)
        self.error = None
        return await super().probe(session_id, platform, prompt, timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,error", [
    ("deepseek", "cdp_failed: Page.navigate rejected: net::ERR_NETWORK_CHANGED"),
    ("doubao", "message textbox not found for doubao"),
    ("yuanbao", "not_found: session not registered or already stopped"),
])
async def test_domestic_adapter_retries_transient_browser_errors(tmp_path: Path, platform, error):
    client = TransientBrowserClient(
        output=BrowserProbeOutput(answer="Recovered answer"), error=error
    )
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)

    attempt = await adapter.run(platform, ProbeRequest(prompt="测试", options={"timeout": 30}))

    assert attempt.status == JobStatus.SUCCEEDED
    assert client.started == [platform, platform]
    assert client.stopped == ["session-1", "session-2"]


@pytest.mark.asyncio
async def test_browser_adapter_returns_answer_and_stops_session(tmp_path: Path):
    sources = [
        SourceRecord(
            url="https://example.com/source",
            title="Evidence",
            domain="example.com",
            snippet=None,
            source_role=SourceRole.CITED,
            evidence_origin=SourceEvidenceOrigin.ANSWER_DOM,
            linked_in_answer=True,
        ),
        SourceRecord(
            url="https://other.example/card",
            title="Related source",
            domain="other.example",
            snippet="Visible in source panel",
            source_role=SourceRole.SURFACED,
            evidence_origin=SourceEvidenceOrigin.SOURCE_PANEL,
            linked_in_answer=False,
        ),
    ]
    client = FakeBrowserClient(
        BrowserProbeOutput(
            answer="回答内容",
            citations=["https://wrong.example/legacy"],
            sources=sources,
            source_capture_status=SourceCaptureStatus.CAPTURED,
        )
    )
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)
    attempt = await adapter.run("chatgpt", ProbeRequest(prompt="测试"))
    assert attempt.status == JobStatus.SUCCEEDED
    assert attempt.raw_answer == "回答内容"
    assert attempt.sources == sources
    assert attempt.citations == citations_from_sources(sources)
    assert attempt.source_capture_status == SourceCaptureStatus.CAPTURED
    assert attempt.source_capture_diagnostic is None
    assert client.stopped == ["session-1"]


@pytest.mark.asyncio
async def test_explicit_timeout_overrides_baidu_default(tmp_path: Path):
    client = FakeBrowserClient(BrowserProbeOutput(answer="完整回答"))
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)

    await adapter.run("baidu", ProbeRequest(prompt="测试", options={"timeout": 12}))

    assert client.last_timeout == 12


@pytest.mark.asyncio
async def test_doubao_uses_longer_default_timeout_for_deep_search(tmp_path: Path):
    client = FakeBrowserClient(BrowserProbeOutput(answer="完整回答"))
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)

    await adapter.run("doubao", ProbeRequest(prompt="测试"))

    assert client.last_timeout == 300


@pytest.mark.asyncio
async def test_browser_adapter_keeps_answer_success_when_source_capture_failed(tmp_path: Path):
    client = FakeBrowserClient(
        BrowserProbeOutput(
            answer="回答内容",
            source_capture_status=SourceCaptureStatus.FAILED,
            source_capture_diagnostic="source panel changed",
        )
    )
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)

    attempt = await adapter.run("chatgpt", ProbeRequest(prompt="测试"))

    assert attempt.status == JobStatus.SUCCEEDED
    assert attempt.raw_answer == "回答内容"
    assert attempt.source_capture_status == SourceCaptureStatus.FAILED
    assert attempt.source_capture_diagnostic == "source panel changed"


@pytest.mark.asyncio
async def test_browser_adapter_reports_login_and_stops_session(tmp_path: Path):
    client = FakeBrowserClient(BrowserProbeOutput(login_required=True))
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)
    attempt = await adapter.run("deepseek", ProbeRequest(prompt="测试"))
    assert attempt.status == JobStatus.WAITING_FOR_LOGIN
    assert client.stopped == ["session-1"]


@pytest.mark.asyncio
async def test_browser_adapter_preserves_human_verification_diagnostic(tmp_path: Path):
    client = FakeBrowserClient(
        BrowserProbeOutput(
            login_required=True,
            diagnostic="human verification required",
        )
    )
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)

    attempt = await adapter.run("baidu", ProbeRequest(prompt="测试"))

    assert attempt.status == JobStatus.WAITING_FOR_LOGIN
    assert attempt.failure == FailureKind.LOGIN_REQUIRED
    assert attempt.diagnostic == "human verification required"


@pytest.mark.asyncio
async def test_browser_adapter_stops_session_after_error(tmp_path: Path):
    client = FakeBrowserClient(error=RuntimeError("selector changed"))
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)
    attempt = await adapter.run("perplexity", ProbeRequest(prompt="测试"))
    assert attempt.status == JobStatus.FAILED
    assert "selector changed" in (attempt.diagnostic or "")
    assert client.stopped == ["session-1"]


@pytest.mark.asyncio
async def test_browser_adapter_classifies_gemini_submission_failure(tmp_path: Path):
    client = FakeBrowserClient(
        error=RuntimeError("Gemini submission state did not change after 3 attempts")
    )
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)

    attempt = await adapter.run("gemini", ProbeRequest(prompt="测试"))

    assert attempt.status == JobStatus.FAILED
    assert attempt.failure == FailureKind.SEND_FAILED
    assert attempt.diagnostic == "Gemini submission state did not change after 3 attempts"


@pytest.mark.asyncio
async def test_gemini_retries_transient_web_failures_within_one_timeout_budget(
    tmp_path: Path,
):
    client = FakeBrowserClient(
        outputs=[
            BrowserProbeOutput(
                failure=FailureKind.EXTRACTION_FAILED,
                diagnostic="Gemini returned a transient platform error",
            ),
            BrowserProbeOutput(
                failure=FailureKind.TIMEOUT,
                diagnostic="timeout",
            ),
            BrowserProbeOutput(answer="A complete Gemini Web answer."),
        ]
    )
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)

    attempt = await adapter.run(
        "gemini", ProbeRequest(prompt="Which suppliers?", options={"timeout": 300})
    )

    assert attempt.status == JobStatus.SUCCEEDED
    assert attempt.raw_answer == "A complete Gemini Web answer."
    assert client.started == ["gemini", "gemini", "gemini"]
    assert client.stopped == ["session-1", "session-2", "session-3"]
    assert len(client.timeouts) == 3
    assert all(0 < timeout <= 300 for timeout in client.timeouts)
    assert all(timeout > 299 for timeout in client.timeouts)


@pytest.mark.asyncio
async def test_browser_adapter_classifies_rate_limit_without_counting_success(tmp_path: Path):
    client = FakeBrowserClient(
        BrowserProbeOutput(failure=FailureKind.RATE_LIMITED, diagnostic="HTTP 429")
    )
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)
    attempt = await adapter.run("perplexity", ProbeRequest(prompt="测试"))
    assert attempt.status == JobStatus.FAILED
    assert attempt.failure == FailureKind.RATE_LIMITED
    assert attempt.raw_answer == ""
    assert attempt.sources == []


@pytest.mark.asyncio
async def test_browser_adapter_records_original_and_sent_prompt(tmp_path: Path):
    client = FakeBrowserClient(BrowserProbeOutput(answer="回答内容"))
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)
    attempt = await adapter.run("chatgpt", ProbeRequest(prompt="纯度 ≥ 99%"))
    assert attempt.query_original == "纯度 ≥ 99%"
    assert attempt.query_sent == "纯度 >= 99%"
    assert attempt.query_normalized is True
    assert client.last_prompt == "纯度 >= 99%"


@pytest.mark.asyncio
async def test_browser_adapter_rejects_unknown_platform_without_session(tmp_path: Path):
    client = FakeBrowserClient()
    adapter = BrowserSkillAdapter(client=client, artifact_root=tmp_path)
    attempt = await adapter.run("unknown", ProbeRequest(prompt="测试"))
    assert attempt.status == JobStatus.FAILED
    assert client.started == []


@pytest.mark.asyncio
async def test_gemini_sidebar_links_survive_inline_source_dialog_failure(monkeypatch):
    client = GeminiSidebarClient()

    async def inline_failure(session_id):
        raise RuntimeError("inline source dialog unavailable")

    monkeypatch.setattr(client, "_collect_gemini_source_cards", inline_failure)
    sources, status, diagnostic = await client._collect_visible_sources("session", "gemini", [])
    assert {source.url for source in sources} == {
        "https://sidebar.example/first",
        "https://sidebar.example/second",
    }
    assert status == SourceCaptureStatus.FAILED
    assert diagnostic == "inline source dialog unavailable"


@pytest.mark.asyncio
async def test_gemini_missing_view_sources_requires_no_keyboard_cleanup():
    client = BskCliClient("81483588", poll_interval=0)

    seen = []

    async def run(*args, **kwargs):
        seen.append(args[0])
        assert args[0] in {"observe", "press"}
        if len(seen) == 1:
            return {"text": '@e1 button "Show more options"'}
        return {"text": '@e2 menuitem "Report"'}

    client._run_json = run
    assert await client._collect_gemini_view_sources("session") == []
    assert seen.count("press") == 1


@pytest.mark.asyncio
async def test_gemini_keeps_verified_sidebar_links_when_browser_control_is_interrupted(monkeypatch):
    from look4geo_probe.adapters.browser_skill import BrowserControlInterrupted

    client = GeminiSidebarClient()

    async def interrupted(session_id):
        raise BrowserControlInterrupted("The strict observation changed before this action")

    monkeypatch.setattr(client, "_collect_gemini_source_cards", interrupted)
    sources, status, diagnostic = await client._collect_visible_sources("session", "gemini", [])
    assert {source.url for source in sources} == {
        "https://sidebar.example/first",
        "https://sidebar.example/second",
    }
    assert status == SourceCaptureStatus.FAILED
    assert "strict observation changed" in diagnostic


@pytest.mark.asyncio
async def test_gemini_reads_direct_view_sources_control():
    client = BskCliClient("81483588", poll_interval=0)
    actions = []

    async def run(*args, **kwargs):
        actions.append(args[:4])
        if args[0] == "observe":
            return {"text": '@e1 button "Show more options"\n@e2 button "查看來源"'}
        if args[0] == "evaluate":
            return {"value": {"panel_found": True, "at_end": True,
                              "cards": [{"url": "https://example.org/source"}]}}
        return {"value": True}

    client._run_json = run
    assert await client._collect_gemini_view_sources("session") == [
        {"url": "https://example.org/source"}
    ]
    assert [a for a in actions if a[0] == "press"] == [("press", "Enter", "--ref", "@e2")]


@pytest.mark.asyncio
async def test_gemini_reobserves_sidebar_control_after_undispatched_input():
    client = BskCliClient("81483588", poll_interval=0)
    snapshots = iter(['@e2 button "View sources"', '@e8 button "View sources"'])
    pressed = []
    card = {"url": "https://example.org/source"}

    async def run(*args, **kwargs):
        if args[0] == "observe":
            return {"text": next(snapshots)}
        if args[0] == "press":
            pressed.append(args[3])
            if args[3] == "@e2":
                raise RuntimeError("The browser's input clock changed before native dispatch")
        return {"value": {"panel_found": True, "at_end": True, "cards": [card]}}

    client._run_json = run
    assert await client._collect_gemini_view_sources("session") == [card]
    assert pressed == ["@e2", "@e8"]


@pytest.mark.asyncio
async def test_gemini_binds_source_buttons_by_verified_label_between_dialogs():
    class Client(GeminiMultiSourceClient):
        async def _run_json(self, *args, **kwargs):
            if args[0] == "observe":
                offset = 60 + (self.focus_index + 1) * 10
                return {"text": "\n".join(
                    f'@e{offset + i} button "View source details for citation {i}"'
                    for i in range(3)
                )}
            return await super()._run_json(*args, **kwargs)

    client = Client()
    assert len(await client._collect_gemini_source_cards("session")) == 3
    assert [c[3] for c in client.calls if c[:2] == ("press", "Enter")] == [
        '[data-look4geo-gemini-citation="0"]',
        '[data-look4geo-gemini-citation="1"]',
        '[data-look4geo-gemini-citation="2"]',
    ]


@pytest.mark.asyncio
async def test_browser_adapter_saves_private_source_evidence_for_partial_capture(tmp_path):
    client = FakeBrowserClient(BrowserProbeOutput(
        answer="Verified answer",
        source_capture_status=SourceCaptureStatus.FAILED,
        source_capture_diagnostic="unresolved citation",
        source_evidence={"answer_links": [{"url": "https://example.org/article"}]},
    ))
    result = await BrowserSkillAdapter(client=client, artifact_root=tmp_path).run(
        "gemini", ProbeRequest(prompt="A question")
    )
    path = Path(result.artifact_paths[0])
    evidence = json.loads(path.read_text())
    assert evidence["answer_links"] == [{"url": "https://example.org/article"}]
    assert evidence["status"] == "failed"
    assert path.stat().st_mode & 0o077 == 0


@pytest.mark.asyncio
async def test_gemini_keeps_earlier_inline_links_when_a_later_dialog_fails():
    class Client(GeminiSidebarClient):
        async def _source_panel_page(self, session_id, platform):
            if self.focus_index > 0:
                raise RuntimeError("source dialog changed")
            return await super()._source_panel_page(session_id, platform)

    sources, status, diagnostic = await Client()._collect_visible_sources("session", "gemini", [])
    assert {s.url for s in sources} == {
        "https://source-0.example/product",
        "https://sidebar.example/first",
        "https://sidebar.example/second",
    }
    assert status == SourceCaptureStatus.FAILED
    assert diagnostic == "source dialog changed"


def test_perplexity_connector_composer_is_recognized():
    ref = BskCliClient._find_textbox_ref(
        '@e67 textbox "Type @ for connectors" [empty]',
        PLATFORMS['perplexity']['textbox'],
    )
    assert ref == '@e67'


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["perplexity", "gemini"])
async def test_stream_is_read_after_strict_evaluation_changes(platform):
    class LiveReadClient(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            if args[0] == 'evaluate':
                raise RuntimeError('permission_denied: The strict observation changed before this action')
            selector = args[args.index('--selector') + 1] if '--selector' in args else ''
            if args[0] == 'extract':
                return {'rows': [{'url': 'https://example.com/spec', 'title': 'Specs'}], 'coverage': 'complete'}
            if selector == PLATFORMS[platform]['answer_selector']:
                return {'items': [{'ref': '@e10', 'values': {'text': 'A complete laser answer'}}], 'truncated': False}
            if selector == 'button':
                return {'items': [{'values': {'label': 'Stop generating', 'text': '', 'disabled': None}}], 'truncated': False}
            return {'items': [{'values': {'text': 'A complete laser answer'}}], 'truncated': False}
    client = LiveReadClient('test-browser')
    page = await client._answer_page('session', PLATFORMS[platform]['answer_selector'])
    assert page['answers'] == ['A complete laser answer']
    assert page['generating'] is True
    assert page['answer_entries'][0]['links'] == [{'url': 'https://example.com/spec', 'title': 'Specs'}]


@pytest.mark.asyncio
async def test_chatgpt_answer_poll_keeps_existing_strict_observation_retry(monkeypatch):
    class Client(BskCliClient):
        async def _cooperate_context(self, *args):
            return 'context', 'observation'
    class Process:
        def __init__(self, rc, output):
            self.returncode, self.output = rc, output
        async def communicate(self):
            return self.output, b''
    replies = iter([
        Process(1, b'{"code":"permission_denied","message":"The strict observation changed before this action"}'),
        Process(0, b'{"value":{"answers":["complete answer"],"links":[]}}'),
    ])
    async def spawn(*args, **kwargs):
        return next(replies)
    async def no_wait(*args):
        return None
    monkeypatch.setattr(browser_skill.asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(browser_skill.asyncio, 'sleep', no_wait)
    page = await Client('test-browser')._answer_page('session', PLATFORMS['chatgpt']['answer_selector'])
    assert page['answers'] == ['complete answer']


@pytest.mark.asyncio
@pytest.mark.parametrize('effect_state', ['not_applied', 'unknown'])
@pytest.mark.parametrize('message', [
    'Previous operation is still settling; this action was not dispatched',
    "The browser's input clock changed before native dispatch",
    'The pointer target moved or disappeared; synchronize before clicking',
])
async def test_native_input_retries_only_when_effect_is_known_not_applied(
    monkeypatch, effect_state, message
):
    class Client(BskCliClient):
        async def _cooperate_context(self, *args):
            return 'context', 'observation'
    class Process:
        def __init__(self, rc, output):
            self.returncode, self.output = rc, output
        async def communicate(self):
            return self.output, b''
    error = json.dumps({'code': 'cdp_failed', 'message': message, 'data': {'dispatched': False, 'effect_state': effect_state}}).encode()
    replies = iter([Process(1, error), Process(0, b'{"ok":true}')])
    calls = []
    async def spawn(*args, **kwargs):
        calls.append(args)
        return next(replies)
    async def no_wait(*args):
        return None
    monkeypatch.setattr(browser_skill.asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(browser_skill.asyncio, 'sleep', no_wait)
    if effect_state == 'unknown':
        with pytest.raises(browser_skill.BrowserControlInterrupted):
            await Client('test-browser')._run_json('click', '--selector', 'button[data-testid=send-button]', '--session', 'session')
        assert len(calls) == 1
    else:
        assert await Client('test-browser')._run_json('click', '--selector', 'button[data-testid=send-button]', '--session', 'session') == {'ok': True}
        assert len(calls) == 2


@pytest.mark.asyncio
async def test_stream_source_failure_preserves_the_answer():
    class Client(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            if args[0] == 'extract':
                raise RuntimeError('source list could not be read')
            return {'items': [{'ref': '@e10', 'values': {'text': 'complete answer'}}], 'truncated': False}
    page = await Client('test-browser')._read_stream_page('session', PLATFORMS['gemini']['answer_selector'])
    assert page['answers'] == ['complete answer']
    assert 'source list could not be read' in page['source_read_diagnostic']


@pytest.mark.asyncio
async def test_stream_source_read_error_is_reported_separately_from_answer():
    client = DelayedAnswerClient([
        {'answers': [], 'links': []},
        *[{'answers': ['complete answer'], 'links': [], 'source_read_diagnostic': 'source list could not be read'}] * 3,
    ])
    output = await client.probe('session', 'perplexity', 'question', timeout=1)
    assert output.answer == 'complete answer'
    assert output.failure is None
    assert output.source_capture_status == SourceCaptureStatus.FAILED
    assert 'source list could not be read' in output.source_capture_diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize('cleanup_failure_index', [1, 2])
async def test_chatgpt_sources_remain_complete_when_only_final_popup_cleanup_fails(cleanup_failure_index):
    class Client(BskCliClient):
        def __init__(self):
            super().__init__('test-browser', poll_interval=0)
            self.opened = []
        async def _run_json(self, *args, **kwargs):
            if args[0] == 'evaluate' and 'return {links:' in args[1]:
                return {'value': {'links': [], 'buttons': [{'title': 'First'}, {'title': 'Second'}, {'title': 'Third'}]}}
            return {'value': True}
        async def _chatgpt_source_target_ready(self, *args):
            return True
        async def _chatgpt_source_button_url(self, session_id, card_id):
            index = int(card_id.split('-')[1])
            self.opened.append(index)
            return f'https://example.com/source-{index}', index != cleanup_failure_index
    client = Client()
    cards, complete, interrupted = await client._collect_chatgpt_source_group('session', '', 0, 3)
    assert complete is (cleanup_failure_index == 2)
    assert interrupted is True
    assert len(cards) == cleanup_failure_index + 1
    assert client.opened == list(range(cleanup_failure_index + 1))


@pytest.mark.asyncio
async def test_chatgpt_resume_only_reuses_a_unique_verified_card_title():
    client = BskCliClient("test-browser", poll_interval=0)
    opened = []

    async def run(*args, **kwargs):
        if args[0] == "evaluate" and "return {links:" in args[1]:
            return {"value": {"links": [], "buttons": [
                {"title": "Saved"}, {"title": "Duplicate"}, {"title": "Duplicate"},
            ]}}
        return {"value": True}

    async def open_source(_session, card_id):
        opened.append(card_id)
        return f"https://example.com/{card_id}", True

    client._run_json = run
    client._chatgpt_source_button_url = open_source
    cards, complete, interrupted = await client._collect_chatgpt_source_group(
        "session", "", 0, 3,
        verified_by_title={"Saved": "https://example.com/saved", "Duplicate": "https://example.com/old"},
    )
    assert (complete, interrupted) == (True, False)
    assert opened == ["0-1", "0-2"]
    assert [card["url"] for card in cards] == [
        "https://example.com/saved", "https://example.com/0-1", "https://example.com/0-2",
    ]


@pytest.mark.asyncio
async def test_selecting_owned_answer_tab_does_not_attach_browser_action_guards(monkeypatch):
    async def spawn(*args, **kwargs):
        assert args == ("bsk", "tab", "select", "42", "--session", "session", "--json")
        class Process:
            returncode = 0

            async def communicate(self):
                return b'{"ok": true}', b""

        return Process()

    async def unexpected_context(*args, **kwargs):
        pytest.fail("Protocol 2.0 tab selection does not accept action conditions")

    monkeypatch.setattr(browser_skill.asyncio, "create_subprocess_exec", spawn)
    client = BskCliClient("test-browser")
    client._cooperate_context = unexpected_context
    assert await client._run_json("tab", "select", "42", "--session", "session") == {"ok": True}


@pytest.mark.asyncio
async def test_chatgpt_recovers_source_after_applied_input_with_restore_error():
    client = BskCliClient("test-browser", poll_interval=0)
    commands = []

    async def run(*args, **kwargs):
        commands.append(args[:2])
        if args[0] == "press":
            raise browser_skill.BrowserControlInterrupted(
                "Input completed but temporary input state could not be restored"
            )
        if args[:2] == ("tab", "list"):
            return {"tabs": [{"tab_id": 12, "url": "https://example.org/citation"}]
                    if ("press", "Enter") in commands else []}
        return {"ok": True}

    client._run_json = run
    result = await client._chatgpt_source_button_url("session", "0-0")
    assert result == ("https://example.org/citation", True)
    assert commands.count(("press", "Enter")) == 1


@pytest.mark.asyncio
async def test_chatgpt_reads_group_that_opened_despite_input_restore_error(monkeypatch):
    client = BskCliClient("test-browser", poll_interval=0)
    pressed = []

    async def run(*args, **kwargs):
        if args[0] == "press":
            pressed.append(args)
            raise browser_skill.BrowserControlInterrupted(
                "Input completed but temporary input state could not be restored"
            )
        script = args[1]
        if "return t?.getAttribute('aria-expanded')" in script:
            return {"value": bool(pressed)}
        if "return {links:" in script:
            return {"value": {"links": [{"url": "https://example.org/citation"}], "buttons": []}}
        return {"value": True}

    async def no_sleep(*args):
        pass

    monkeypatch.setattr(browser_skill.asyncio, "sleep", no_sleep)
    client._run_json = run
    cards, complete, interrupted = await client._collect_chatgpt_source_group("session", "", 0, 1)
    assert (complete, interrupted) == (True, False)
    assert cards == [{"url": "https://example.org/citation", "inline_citation": True}]
    assert len(pressed) == 1


@pytest.mark.asyncio
async def test_gemini_stalled_generation_keeps_evidence_for_retry(monkeypatch):
    monkeypatch.setattr(browser_skill, "GEMINI_STREAM_STALL_SECONDS", 0, raising=False)
    text = "Ethique St Clements is a shampoo bar for oily hair."
    client = DelayedAnswerClient([
        {"answers": [], "links": [], "page_text": ""},
        {"answers": [text], "links": [], "page_text": text, "generating": True},
    ])
    output = await client.probe("session", "gemini", "Which shampoo?", timeout=.02)
    assert output.failure == FailureKind.TIMEOUT
    assert "stalled" in output.diagnostic
    assert output.answer == text
    assert output.source_evidence["failure_page"]["generating"] is True
    assert output.retryable


@pytest.mark.asyncio
async def test_gemini_refusal_keeps_original_text_and_url():
    text = "I'm having a hard time fulfilling your request. Can I help with something else?"
    client = DelayedAnswerClient([
        {"answers": [], "links": [], "page_text": ""},
        {"answers": [text], "links": [], "page_text": text},
    ])
    output = await client.probe("session", "gemini", "Which machine?", timeout=.02)
    assert output.failure == FailureKind.EXTRACTION_FAILED
    assert output.answer == text
    assert output.conversation_url
    assert output.source_evidence["failure_page"]["answers"] == [text]


@pytest.mark.asyncio
async def test_failed_browser_attempt_saves_failure_evidence(tmp_path):
    client = FakeBrowserClient(BrowserProbeOutput(
        answer="incomplete body", failure=FailureKind.TIMEOUT, retryable=False,
        diagnostic="generation stalled", source_evidence={"failure_page": {"generating": True}},
    ))
    result = await BrowserSkillAdapter(client=client, artifact_root=tmp_path).run(
        "gemini", ProbeRequest(prompt="question"))
    assert result.status == JobStatus.FAILED
    assert result.raw_answer == "incomplete body"
    assert json.loads(Path(result.artifact_paths[0]).read_text())["failure_page"]["generating"]

@pytest.mark.asyncio
async def test_gemini_expired_budget_keeps_last_failure(tmp_path):
    class SlowFailure(FakeBrowserClient):
        async def probe(self, *args, **kwargs):
            await browser_skill.asyncio.sleep(.02)
            return BrowserProbeOutput(answer="partial body", failure=FailureKind.TIMEOUT,
                                      diagnostic="generation stalled", source_evidence={"failure_page": {}})
    client = SlowFailure()
    result = await BrowserSkillAdapter(client=client, artifact_root=tmp_path).run(
        "gemini", ProbeRequest(prompt="question", options={"timeout": .01}))
    assert result.raw_answer == "partial body"
    assert result.diagnostic == "generation stalled"
    assert len(client.started) == 1


@pytest.mark.asyncio
async def test_gemini_retry_success_retains_failed_attempt_evidence(tmp_path):
    client = FakeBrowserClient(outputs=[
        BrowserProbeOutput(answer="partial", failure=FailureKind.TIMEOUT,
                           source_evidence={"failure_page": {"generating": True}}),
        BrowserProbeOutput(answer="complete answer"),
    ])
    result = await BrowserSkillAdapter(client=client, artifact_root=tmp_path).run(
        "gemini", ProbeRequest(prompt="question"))
    assert result.status == JobStatus.SUCCEEDED
    assert len(client.started) == 2
    evidence = json.loads(Path(result.artifact_paths[0]).read_text())
    assert evidence["attempt_diagnostics"][0]["answer"] == "partial"

@pytest.mark.asyncio
async def test_selector_read_retries_document_changed_without_replaying_writes(monkeypatch):
    class Process:
        def __init__(self, code, value): self.returncode, self.value = code, value
        async def communicate(self): return self.value, b''
    replies = iter([
        Process(1, b'{"code":"not_found","message":"The read document or target changed; inspect it again"}'),
        Process(0, b'{"items":[],"truncated":false}'),
    ])
    calls=[]
    async def spawn(*args, **kwargs):
        calls.append(args)
        return next(replies)
    async def no_wait(*args): pass
    monkeypatch.setattr(browser_skill.asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(browser_skill.asyncio, 'sleep', no_wait)
    assert await BskCliClient('browser')._run_json('read', '--selector', 'main', '--session', 's') == {
        'items': [], 'truncated': False}
    assert len(calls) == 2
    assert all(c[1] == 'read' for c in calls)


@pytest.mark.asyncio
async def test_mode_policy_failure_is_not_retried(tmp_path):
    from look4geo_probe.sampling_modes import SamplingModeError
    client = FakeBrowserClient(error=SamplingModeError('Sampling mode blocked: work/Computer active'))
    attempt = await BrowserSkillAdapter(client=client, artifact_root=tmp_path).run(
        'gemini', ProbeRequest(prompt='question'))
    assert attempt.failure == FailureKind.SEND_FAILED
    assert attempt.diagnostic.startswith('Sampling mode blocked:')
    assert len(client.started) == 1
    assert len(client.stopped) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('result', [
    {'truncated': True, 'items': []}, {},
    {'items': [{'redacted': ['text'], 'values': {'text': ''}}]},
    {'items': []},
])
async def test_perplexity_mode_guard_fails_closed_when_search_not_confirmed(result):
    from look4geo_probe.sampling_modes import SamplingModeError
    class Client(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            return result
    with pytest.raises(SamplingModeError):
        await Client('browser')._assert_non_work_mode('s', 'perplexity', stage='before_submit')


@pytest.mark.asyncio
async def test_perplexity_reads_separate_source_panel_and_preserves_inline_citation():
    client = SourceCollectorClient(
        [{"found": True, "opened": True, "expected_count": 2}],
        [{"panel_found": True, "cards": [
            {"url": "https://example.com/cited"},
            {"url": "https://example.org/search-result"},
        ]}],
    )
    sources, status, _ = await client._collect_visible_sources(
        "session", "perplexity", [{"url": "https://example.com/cited"}],
    )
    assert status == SourceCaptureStatus.CAPTURED
    assert {source.url: source.source_role for source in sources} == {
        "https://example.com/cited": SourceRole.CITED,
        "https://example.org/search-result": SourceRole.SURFACED,
    }


@pytest.mark.asyncio
async def test_answer_only_probe_skips_source_capture_and_evidence(tmp_path):
    reply = {"answers": ["Complete answer"], "links": ["https://example.org/"]}

    class Client(DelayedAnswerClient):
        async def start(self, platform):
            return "sample-session"

        async def stop(self, session_id):
            pass

        async def _collect_visible_sources(self, *args):
            pytest.fail("Answer-only probe must skip source collection")

    client = Client([{"answers": []}, reply, reply, reply])
    attempt = await BrowserSkillAdapter(client=client, artifact_root=tmp_path).run(
        "perplexity", ProbeRequest(prompt="question", collect_sources=False)
    )

    assert attempt.status == JobStatus.SUCCEEDED
    assert attempt.raw_answer == "Complete answer"
    assert attempt.source_capture_status.value == "skipped"
    assert attempt.sources == attempt.citations == attempt.artifact_paths == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_answer_only_stream_reads_text_without_extracting_link_elements():
    class Client(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            assert args[0] == "read"
            return {"items": [{"ref": "@e10", "values": {"text": "Complete answer"}}]}

    client = Client("browser")
    client._answer_only_sessions.add("session")
    page = await client._read_stream_page("session", PLATFORMS["gemini"]["answer_selector"])
    assert page["answers"] == ["Complete answer"]
    assert page["answer_entries"] == [{"text": "Complete answer", "links": []}]


@pytest.mark.asyncio
async def test_perplexity_opens_reference_list_via_pointer():
    class Client(BskCliClient):
        async def _run_json(self, *args, timeout=30):
            if args[0] == "evaluate":
                return {"value": {"expected_count": 10, "opened": False}}
            assert args[:3] == ("click", "--selector", '[data-look4geo-perplexity-sources="true"]')
            return {"ok": True}

    state = await Client("browser")._open_source_panel("session", "perplexity")
    assert state == {"found": True, "opened": True, "expected_count": 10}


@pytest.mark.asyncio
@pytest.mark.parametrize("restored_answer", ["Original answer", "Different answer"])
@pytest.mark.parametrize(("platform", "url"), [
    ("perplexity", "https://www.perplexity.ai/session/saved-thread"),
    ("gemini", "https://gemini.google.com/u/1/app/saved-thread"),
])
async def test_source_recovery_requires_matching_saved_answer(restored_answer, platform, url):

    class Client(BskCliClient):
        async def _navigate(self, session_id, url, *, timeout):
            return {"tab_id": 42}

        async def _current_url(self, session_id):
            return url

        async def _answer_page(self, session_id, selector):
            return {"answers": [restored_answer]}

        async def _collect_visible_sources(self, session_id, platform, answer_links):
            assert restored_answer == "Original answer"
            return [], SourceCaptureStatus.CAPTURED, None

    client = Client("browser", poll_interval=0)
    if restored_answer == "Original answer":
        assert await client._recover_saved_sources(
            "session", platform, url, restored_answer
        ) == ([], SourceCaptureStatus.CAPTURED, None)
    else:
        with pytest.raises(RuntimeError, match="answer could not be verified"):
            await client._recover_saved_sources("session", platform, url, "Original answer")


@pytest.mark.asyncio
async def test_copilot_region_block_is_reported_before_any_input():
    class Client(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            assert args[0] == "navigate"
            return {"final_url": "https://copilot.com/chat/blocked"}

    result = await Client("browser").probe("session", "copilot", "question", timeout=2)
    assert result.failure.value == "platform_unavailable"
    assert result.retryable is False
    assert result.answer == ""
    assert not result.login_required


@pytest.mark.asyncio
async def test_copilot_checks_for_late_region_redirect_when_composer_is_missing():
    class Client(DelayedAnswerClient):
        urls = iter(["https://copilot.com/chat", "https://copilot.com/chat/blocked"])

        async def _current_url(self, session_id):
            return next(self.urls)

        async def _wait_composer_available(self, *args, **kwargs):
            return False

    client = Client([])
    result = await client.probe("session", "copilot", "question", timeout=2)
    assert result.failure == FailureKind.PLATFORM_UNAVAILABLE
    assert client.submit_count == 0


@pytest.mark.asyncio
async def test_copilot_collects_only_the_new_answer_and_its_links():
    answer = "Webb observes distant galaxies in infrared light."
    url = "https://science.nasa.gov/mission/webb/"
    page = {"answers": ["Earlier reply", answer], "answer_entries": [
        {"text": "Earlier reply", "links": [{"url": "https://example.org/earlier"}]},
        {"text": answer, "links": [{"url": url, "title": "Webb"}]},
    ]}

    class Client(DelayedAnswerClient):
        async def _run_json(self, *args, **kwargs):
            if args[0] == "navigate":
                return {"final_url": "https://copilot.com/chat"}
            return await super()._run_json(*args, **kwargs)

        async def _current_url(self, session_id):
            suffix = "/conversation/sample-thread" if self.submit_count else ""
            return "https://copilot.com/chat" + suffix

        async def _open_source_panel(self, session_id, platform):
            return {"found": False, "opened": False}

        async def _copilot_citation_cards(self, session_id):
            return [], None

    client = Client([{"answers": ["Earlier reply"]}, page, page, page])
    result = await client.probe("session", "copilot", "What does Webb observe?", timeout=2)
    assert client.submit_count == 1
    assert result.answer == answer
    assert result.citations == [url]
    assert result.source_capture_status == SourceCaptureStatus.CAPTURED


@pytest.mark.asyncio
@pytest.mark.parametrize("draft_suffix,expected", [("\u200b\u200c", True), (" unexpected", False)])
async def test_copilot_accepts_only_its_editor_sentinel_after_the_prompt(draft_suffix, expected):
    class Client(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            assert args[0] == "fill"

        async def _composer_text(self, session_id, selector):
            return "Exact question" + draft_suffix

    client = Client("browser")
    if expected:
        await client._enter_prompt("session", "copilot", None, "Exact question")
    else:
        with pytest.raises(RuntimeError, match="prompt entry could not be verified"):
            await client._enter_prompt("session", "copilot", None, "Exact question")


@pytest.mark.asyncio
async def test_copilot_stops_after_one_send_when_manual_verification_appears():
    class Client(DelayedAnswerClient):
        async def _current_url(self, session_id):
            return "https://copilot.com/chat"

        async def _run_json(self, *args, **kwargs):
            if args[0] == "observe" and self.submit_count:
                return {"text": 'dialog "Verification required"'}
            return await super()._run_json(*args, **kwargs)

    client = Client([{"answers": []}])
    result = await client.probe("session", "copilot", "Exact question", timeout=2)
    assert result.login_required
    assert not result.retryable
    assert client.submit_count == 1


@pytest.mark.asyncio
async def test_copilot_collects_grouped_citations_from_the_answer_buttons():
    url = "https://science.nasa.gov/mission/webb/"
    class Client(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            return {"value": {"cards": [{"url": url, "title": "Webb"}], "unreadable": 0}}

        async def _open_source_panel(self, session_id, platform):
            return {"found": False}

    sources, status, diagnostic = await Client("browser")._collect_visible_sources(
        "session", "copilot", [{"url": url, "title": "Webb"}],
    )
    assert status == SourceCaptureStatus.CAPTURED
    assert diagnostic is None
    assert len(sources) == 1
    empty_body_links = await Client("browser")._collect_visible_sources("session", "copilot", [])
    sources, status, _ = empty_body_links
    assert status == SourceCaptureStatus.CAPTURED
    assert [(s.url, s.source_role) for s in sources] == [(url, SourceRole.CITED)]


@pytest.mark.asyncio
@pytest.mark.parametrize("already_sent", [False, True])
async def test_chatgpt_reconciles_input_clock_failure_before_keyboard_fallback(already_sent):
    class Client(ChatGPTSubmitClient):
        async def _run_json(self, *args, **kwargs):
            if args[0] == "click":
                self.calls.append(args)
                raise browser_skill.BrowserControlInterrupted("The browser's input clock changed before native dispatch")
            if args[0] == "read":
                self.calls.append(args)
                items = [{"values": {"text": "original question"}}] if already_sent else []
                return {"items": items, "truncated": False}
            return await super()._run_json(*args, **kwargs)

        async def _composer_text(self, *args):
            return "original question"

    client = Client([{"submitted": True}])
    await client._submit_prompt("session", "chatgpt", None)
    assert [call[0] for call in client.calls].count("click") == 1
    assert [call[:2] for call in client.calls].count(("press", "Enter")) == int(not already_sent)


@pytest.mark.asyncio
async def test_grok_reports_guest_header_before_sending_a_question():
    class Client(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            if args[0] == "navigate":
                return {"final_url": "https://grok.com/"}
            if args[0] == "observe":
                return {"text": '@e2 link "登录"\n@e3 button "注册"\n@e5 textbox "Ask Grok anything"'}
            pytest.fail(f"Unexpected operation on signed-out Grok page: {args[0]}")

    result = await Client("browser").probe("session", "grok", "Exact question", timeout=2)
    assert result.login_required
    assert not result.retryable


@pytest.mark.asyncio
async def test_grok_opens_current_sources_button_with_visible_count():
    class Client(BskCliClient):
        async def _run_json(self, *args, **kwargs):
            if args[0] == "evaluate":
                assert "conversation-response-sources" in args[1]
                return {"value": {"found": True, "modern": True, "opened": False, "expected_count": 57}}
            assert args[:3] == ("click", "--selector", '[data-look4geo-grok-source-trigger="true"]')
            return {"ok": True}

    client = Client("browser")
    result = await client._open_source_panel("session", "grok")
    assert result["opened"]
    assert result["expected_count"] == 57


@pytest.mark.asyncio
async def test_grok_does_not_finalize_stable_stream_prefix_before_completion():
    partial = {"answers": ["A stable but incomplete introduction."], "grok_completion_confirmed": False}
    completed = {"answers": ["A stable but incomplete introduction. Full details follow here."],
                 "grok_completion_confirmed": True}
    client = DelayedGrokClient([{"answers": []}, *[partial] * 4, *[completed] * 3])
    result = await client.probe("session", "grok", "Exact question", timeout=2)
    assert result.answer == completed["answers"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("verification", "expected_count", "status"), [
    ("captured", 2, SourceCaptureStatus.CAPTURED),
    ("failed", 2, SourceCaptureStatus.FAILED),
    ("mismatch", 1, SourceCaptureStatus.FAILED),
])
async def test_gemini_rechecks_existing_sources_and_preserves_unverified_partial_evidence(
    verification, expected_count, status
):
    first = BskCliClient._source_record(
        {"url": "https://example.org/first"}, role=SourceRole.CITED,
        origin=SourceEvidenceOrigin.ANSWER_DOM, excluded_domains=frozenset(),
    )
    second = BskCliClient._source_record(
        {"url": "https://example.org/second"}, role=SourceRole.SURFACED,
        origin=SourceEvidenceOrigin.SOURCE_PANEL, excluded_domains=frozenset(),
    )

    class Client(DelayedAnswerClient):
        async def _current_url(self, session_id):
            return "https://gemini.google.com/u/1/app/saved-thread"

        async def _collect_visible_sources(self, *args):
            return [first], SourceCaptureStatus.CAPTURED, None

        async def _recover_saved_sources(self, *args, **kwargs):
            if verification == "mismatch":
                raise RuntimeError("saved Gemini answer could not be verified")
            return [first, second], SourceCaptureStatus(verification), "unreadable citation" if verification == "failed" else None

    reply = {"answers": ["The completed answer."]}
    client = Client([{"answers": []}, reply, reply, reply])
    result = await client.probe("session", "gemini", "Exact question", timeout=2)
    assert result.answer == reply["answers"][0]
    assert result.source_capture_status == status
    assert len(result.sources) == expected_count
    assert result.source_evidence["source_checks"]["first_pass"]["source_count"] == 1


@pytest.mark.asyncio
async def test_gemini_saved_source_scan_waits_for_late_links_and_ignores_only_citation_decoration():
    url = "https://gemini.google.com/u/1/app/saved-thread"
    link = {"url": "https://esa.int/example", "title": "ESA"}
    checks = []

    class Client(BskCliClient):
        async def _navigate(self, session_id, target, *, timeout):
            return {}

        async def _current_url(self, session_id):
            return url

        async def _answer_page(self, session_id, selector):
            assert session_id not in self._stream_read_sessions
            checks.append(True)
            if len(checks) == 1:
                self._stream_read_sessions.add(session_id)
            return {
                "answers": ["The original answer. ESA.int"],
                "gemini_answer_core": "The original answer.",
                "gemini_source_controls": ["View source details"],
                "answer_entries": [{"text": "The original answer. ESA.int",
                                    "links": [link] if len(checks) >= 3 else []}],
            }

        async def _collect_visible_sources(self, session_id, platform, links):
            assert links == [link]
            return [], SourceCaptureStatus.NONE_EXPOSED, None

    result = await Client("browser", poll_interval=0)._recover_saved_sources(
        "session", "gemini", url, "The original answer.",
    )
    assert len(checks) == 5
    assert result[1] == SourceCaptureStatus.FAILED
    assert "showed source controls" in result[2]


@pytest.mark.asyncio
async def test_gemini_keeps_other_citations_when_a_group_advertises_an_unreadable_second_link():
    class Client(GeminiMultiSourceClient):
        async def _run_json(self, *args, **kwargs):
            if args[0] == "evaluate" and "data-look4geo-gemini-citation','0'" in args[1]:
                return {"value": {"expected_count": 2}}
            return await super()._run_json(*args, **kwargs)

    sources, status, diagnostic = await Client()._collect_visible_sources("session", "gemini", [])
    assert len(sources) == 3
    assert status == SourceCaptureStatus.FAILED
    assert "citation 1 showed 1/2" in diagnostic

from __future__ import annotations

import asyncio
import os
import re
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from .base import ProbeAdapter
from .types import AdapterHealth
from ..models import (
    FailureKind,
    JobStatus,
    PlatformAttempt,
    ProbeRequest,
    SourceCaptureStatus,
    SourceEvidenceOrigin,
    SourceRecord,
    SourceRole,
)
from ..sources import citations_from_sources, merge_sources, normalize_source_url
from ..validity import answer_is_valid_measurement
from ..sampling_modes import ACTIVE_MODE_SELECTOR, SamplingModeError, is_forbidden_mode_label

GEMINI_URL = "https://gemini.google.com/app"
COMPOSER_SELECTOR = (
    'div[aria-label="Enter a prompt for Gemini"], '
    'rich-textarea [contenteditable="true"][role="textbox"], '
    'textarea[placeholder="Ask Gemini"]'
)
SEND_SELECTOR = 'button[aria-label*="Send"], button[aria-label*="发送"]'
STOP_SELECTOR = 'button[aria-label*="Stop"], button[aria-label*="停止"]'
ANSWER_SELECTOR = "message-content .markdown"
TURN_SELECTOR = "conversation-turn"
MODE_PICKER_SELECTOR = 'button[aria-label*="Open mode picker"]'
FLASH_MODE_SELECTOR = (
    '[role="menuitem"]:has-text("3.8 Flash"), '
    '[role="option"]:has-text("3.8 Flash")'
)
LOGIN_MARKERS = (
    "sign in to continue",
    "sign in to save activity",
    "before you continue to google",
    "captcha",
    "unusual traffic",
    "异常流量",
)
RATE_LIMIT_MARKERS = ("reached your limit", "rate limit", "try again later", "达到上限")
REFUSAL_MARKERS = (
    "i'm having a hard time fulfilling your request",
    "i am having a hard time fulfilling your request",
    "我只是一个语言模型，理解不了这个问题",
    "我只是一个语言模型，无法提供",
    "身为一个语言模型，我没办法提供",
    "我只是一个语言模型，不具备",
)
TRANSIENT_ANSWER_MARKERS = (
    "i seem to be encountering an error",
    "i encountered an error doing what you asked",
    "something went wrong",
    "there was an error generating a response",
)
SOURCE_PANEL_SELECTOR = "source-panel a[href], sources-list a[href]"
CITATION_TRIGGER_SELECTOR = (
    'response-container:last-of-type button[aria-label^="View source details for citation"], '
    'response-container:last-of-type button[aria-label^="查看引用来源详情"]'
)
CITATION_DIALOG_LINK_SELECTOR = (
    '[role="dialog"] a[href], .mat-mdc-dialog-container a[href]'
)
EXCLUDED_SOURCE_DOMAINS = frozenset({
    "gemini.google.com", "accounts.google.com", "myaccount.google.com",
    "ogs.google.com", "www.google.com",
})


@dataclass(frozen=True)
class GeminiBrowserResult:
    status: JobStatus
    answer: str = ""
    cited_links: tuple[tuple[str, str | None], ...] = field(default_factory=tuple)
    surfaced_links: tuple[tuple[str, str | None], ...] = field(default_factory=tuple)
    diagnostic: str | None = None
    failure: FailureKind | None = None
    artifact_paths: tuple[str, ...] = field(default_factory=tuple)


class GeminiBrowserRuntime(Protocol):
    async def health(self, profile_dir: Path) -> AdapterHealth: ...

    async def login(self, profile_dir: Path) -> dict: ...

    async def probe(
        self, profile_dir: Path, prompt: str, timeout: float, artifact_dir: Path,
        *, collect_sources: bool = True,
    ) -> GeminiBrowserResult: ...


async def extract_gemini_answer(page) -> str:
    answers = page.locator(ANSWER_SELECTOR)
    if not await answers.count():
        return ""
    return (await answers.last.inner_text()).strip()


async def _link_payloads(page, selector: str) -> list[dict]:
    try:
        return await page.locator(selector).evaluate_all(
            "elements => elements.map(element => ({"
            "url: element.href || '', title: (element.innerText || '').trim()}))"
        )
    except Exception:
        return []


def _source_records(
    links: list[dict] | tuple[tuple[str, str | None], ...],
    *,
    role: SourceRole,
    origin: SourceEvidenceOrigin,
) -> list[SourceRecord]:
    records: list[SourceRecord] = []
    for link in links:
        if isinstance(link, dict):
            url = str(link.get("url") or "")
            title = str(link.get("title") or "").strip() or None
        else:
            url, title = link
        normalized = normalize_source_url(
            url, excluded_domains=EXCLUDED_SOURCE_DOMAINS
        )
        if normalized is None:
            continue
        if urlsplit(normalized).hostname == "google.com":
            continue
        records.append(
            SourceRecord(
                url=normalized,
                title=title,
                domain=urlsplit(normalized).hostname or "",
                source_role=role,
                evidence_origin=origin,
                linked_in_answer=role == SourceRole.CITED,
            )
        )
    return records


async def extract_gemini_sources(page) -> list[SourceRecord]:
    cited_answer = await _link_payloads(page, f"{ANSWER_SELECTOR} a[href]")
    cited_dialog: list[dict] = []
    citation_triggers = page.locator(CITATION_TRIGGER_SELECTOR)
    for index in range(await citation_triggers.count()):
        try:
            await citation_triggers.nth(index).click(timeout=3000)
            dialog = page.locator(CITATION_DIALOG_LINK_SELECTOR)
            try:
                await dialog.first.wait_for(state="visible", timeout=1500)
            except Exception:
                pass
            cited_dialog.extend(
                await _link_payloads(page, CITATION_DIALOG_LINK_SELECTOR)
            )
        except Exception:
            continue
        finally:
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
    surfaced = await _link_payloads(page, SOURCE_PANEL_SELECTOR)
    return merge_sources(
        _source_records(
            cited_answer,
            role=SourceRole.CITED,
            origin=SourceEvidenceOrigin.ANSWER_DOM,
        )
        + _source_records(
            cited_dialog,
            role=SourceRole.CITED,
            origin=SourceEvidenceOrigin.SOURCE_PANEL,
        )
        + _source_records(
            surfaced,
            role=SourceRole.SURFACED,
            origin=SourceEvidenceOrigin.SOURCE_PANEL,
        )
    )


class GeminiPageDriver:
    def __init__(
        self,
        page,
        *,
        poll_interval: float = 0.05,
        login_timeout: float = 300.0,
        send_transition_timeout: float = 10.0,
    ):
        self.page = page
        self.poll_interval = poll_interval
        self.login_timeout = login_timeout
        self.send_transition_timeout = send_transition_timeout

    async def _body_text(self) -> str:
        try:
            return (await self.page.locator("body").inner_text()).casefold()
        except Exception:
            return ""

    async def _blocking_result(self) -> GeminiBrowserResult | None:
        body = await self._body_text()
        if any(marker in body for marker in RATE_LIMIT_MARKERS):
            return GeminiBrowserResult(
                status=JobStatus.FAILED,
                failure=FailureKind.RATE_LIMITED,
                diagnostic="Gemini rate limit detected",
            )
        if any(marker in body for marker in LOGIN_MARKERS):
            return GeminiBrowserResult(
                status=JobStatus.WAITING_FOR_LOGIN,
                failure=FailureKind.LOGIN_REQUIRED,
                diagnostic="Gemini requires manual login or verification",
            )
        return None

    async def login(self) -> dict:
        try:
            await self.page.goto(GEMINI_URL, wait_until="domcontentloaded")
        except TimeoutError:
            return {
                "platform": "gemini",
                "status": "user_action_required",
                "diagnostic": "Gemini navigation timed out",
            }
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.login_timeout
        blocked = None
        while True:
            blocked = await self._blocking_result()
            composer = self.page.locator(COMPOSER_SELECTOR).last
            account_menu = self.page.locator('a[aria-label^="Google Account:"]')
            if blocked is None and await composer.count() and await account_menu.count():
                return {"platform": "gemini", "status": "succeeded"}
            if loop.time() >= deadline:
                break
            await asyncio.sleep(self.poll_interval)
        return {
            "platform": "gemini",
            "status": "user_action_required",
            "diagnostic": (
                blocked.diagnostic
                if blocked
                else "Gemini login was not completed before the window timed out"
            ),
        }

    async def _composer_text(self, composer) -> str:
        try:
            return await composer.input_value()
        except Exception:
            return await composer.inner_text()

    async def _fill_prompt(self, prompt: str) -> bool:
        for _ in range(2):
            composer = self.page.locator(COMPOSER_SELECTOR).last
            try:
                await composer.fill("")
                await composer.press_sequentially(prompt, delay=8)
            except Exception:
                try:
                    await composer.fill(prompt)
                except Exception:
                    continue
            current = await self._composer_text(composer)
            if current.strip() == prompt:
                return True
        return False

    async def _wait_for_composer(self, timeout: float = 10.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if await self.page.locator(COMPOSER_SELECTOR).count():
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self.poll_interval)

    async def _ensure_flash_mode(self, timeout: float = 90.0) -> bool:
        picker = self.page.locator(MODE_PICKER_SELECTOR).last
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not await picker.count():
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self.poll_interval)
            picker = self.page.locator(MODE_PICKER_SELECTOR).last
        label = (await picker.get_attribute("aria-label") or "").casefold()
        if re.search(r"currently\s+(?:\d+(?:\.\d+)?\s+)?flash\b(?!-)", label):
            return True
        if (await picker.inner_text()).strip().casefold() == "flash":
            return True
        try:
            await picker.click(timeout=3000)
            flash = self.page.locator(FLASH_MODE_SELECTOR).last
            await flash.wait_for(state="visible", timeout=5000)
            await flash.click(timeout=3000)
        except Exception:
            return False
        confirm_deadline = loop.time() + 5.0
        while loop.time() < confirm_deadline:
            await asyncio.sleep(self.poll_interval)
            picker = self.page.locator(MODE_PICKER_SELECTOR).last
            label = (await picker.get_attribute("aria-label") or "").casefold()
            visible = (await picker.inner_text()).casefold()
            if (
                "3.8 flash" in label
                or "currently flash" in label
                or visible.strip() == "flash"
            ):
                return True
        return False

    async def _wait_for_submission(
        self, before_url: str, before_turns: int, before_answers: int
    ) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.send_transition_timeout
        while True:
            if self.page.url != before_url:
                return True
            if await self.page.locator(STOP_SELECTOR).count():
                return True
            if await self.page.locator(TURN_SELECTOR).count() > before_turns:
                return True
            if await self.page.locator(ANSWER_SELECTOR).count() > before_answers:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(self.poll_interval)

    async def _assert_non_work_mode(self) -> None:
        controls = self.page.locator(ACTIVE_MODE_SELECTOR)
        for control in await controls.all():
            label = await control.get_attribute("aria-label") or await control.inner_text()
            if is_forbidden_mode_label(label):
                raise SamplingModeError("Sampling mode blocked: work/Computer active; no prompt may be sent")

    async def _send(self, prompt: str) -> bool:
        for _ in range(3):
            await self._assert_non_work_mode()
            composer = self.page.locator(COMPOSER_SELECTOR).last
            current = (await self._composer_text(composer)).strip()
            if current != prompt and not await self._fill_prompt(prompt):
                continue
            before_url = self.page.url
            before_turns = await self.page.locator(TURN_SELECTOR).count()
            before_answers = await self.page.locator(ANSWER_SELECTOR).count()
            try:
                await self.page.locator(SEND_SELECTOR).last.click(timeout=3000)
            except Exception:
                await self._assert_non_work_mode()
                try:
                    await composer.press("Enter")
                except Exception:
                    await asyncio.sleep(self.poll_interval)
                    continue
            if await self._wait_for_submission(
                before_url, before_turns, before_answers
            ):
                return True
        return False

    async def _wait_for_answer(self) -> str:
        previous = ""
        while True:
            body = await self._body_text()
            transient = next(
                (marker for marker in TRANSIENT_ANSWER_MARKERS if marker in body),
                None,
            )
            if transient is not None:
                return transient
            answer = self.page.locator(ANSWER_SELECTOR).last
            text = (await answer.inner_text()).strip() if await answer.count() else ""
            generating = bool(await self.page.locator(STOP_SELECTOR).count())
            if text and text == previous and not generating:
                return text
            previous = text
            await asyncio.sleep(self.poll_interval)

    async def _capture_diagnostics(
        self, artifact_dir: Path | None, stem: str
    ) -> tuple[str, ...]:
        if artifact_dir is None:
            return ()
        artifact_dir.mkdir(parents=True, exist_ok=True)
        artifacts: list[str] = []
        screenshot_path = artifact_dir / f"{stem}.png"
        try:
            await self.page.screenshot(path=str(screenshot_path), full_page=True)
            artifacts.append(str(screenshot_path))
        except Exception:
            pass
        html_path = artifact_dir / f"{stem}.html"
        try:
            html_path.write_text(await self.page.content(), encoding="utf-8")
            artifacts.append(str(html_path))
        except Exception:
            pass
        return tuple(artifacts)

    async def _probe(
        self, prompt: str, artifact_dir: Path | None, *, collect_sources: bool = True
    ) -> GeminiBrowserResult:
        await self.page.goto(GEMINI_URL, wait_until="domcontentloaded")
        blocked = await self._blocking_result()
        if blocked is not None:
            return blocked
        if not await self._wait_for_composer():
            blocked = await self._blocking_result()
            if blocked is not None:
                return blocked
            return GeminiBrowserResult(
                status=JobStatus.FAILED,
                failure=FailureKind.EXTRACTION_FAILED,
                diagnostic="Gemini composer is unavailable; page readiness or layout could not be confirmed",
                artifact_paths=await self._capture_diagnostics(artifact_dir, "composer-unavailable"),
            )
        if not await self._ensure_flash_mode():
            return GeminiBrowserResult(
                status=JobStatus.FAILED,
                failure=FailureKind.SEND_FAILED,
                diagnostic="Gemini 3.8 Flash mode could not be confirmed",
                artifact_paths=await self._capture_diagnostics(
                    artifact_dir, "flash-mode"
                ),
            )
        await self._assert_non_work_mode()
        if not await self._fill_prompt(prompt):
            return GeminiBrowserResult(
                status=JobStatus.FAILED,
                failure=FailureKind.SEND_FAILED,
                diagnostic="Gemini prompt entry could not be verified",
            )
        if not await self._send(prompt):
            return GeminiBrowserResult(
                status=JobStatus.FAILED,
                failure=FailureKind.SEND_FAILED,
                diagnostic="Gemini submission state did not change after 3 attempts",
            )
        answer = await self._wait_for_answer()
        sources = await extract_gemini_sources(self.page) if collect_sources else []
        artifacts = (
            await self._capture_diagnostics(artifact_dir, "refusal")
            if any(marker in answer.casefold() for marker in REFUSAL_MARKERS)
            else ()
        )
        return GeminiBrowserResult(
            status=JobStatus.SUCCEEDED,
            answer=answer,
            cited_links=tuple(
                (source.url, source.title)
                for source in sources
                if source.source_role == SourceRole.CITED
            ),
            surfaced_links=tuple(
                (source.url, source.title)
                for source in sources
                if source.source_role == SourceRole.SURFACED
            ),
            artifact_paths=artifacts,
        )

    async def probe(
        self, prompt: str, timeout: float, artifact_dir: Path,
        *, collect_sources: bool = True,
    ) -> GeminiBrowserResult:
        diagnostics_dir = artifact_dir if collect_sources else None
        try:
            async with asyncio.timeout(timeout):
                for _ in range(3):
                    result = await self._probe(
                        prompt, diagnostics_dir, collect_sources=collect_sources
                    )
                    if not (
                        result.status == JobStatus.SUCCEEDED
                        and any(
                            marker in result.answer.casefold()
                            for marker in TRANSIENT_ANSWER_MARKERS
                        )
                    ):
                        return result
                return GeminiBrowserResult(
                    status=JobStatus.FAILED,
                    failure=FailureKind.EXTRACTION_FAILED,
                    diagnostic="Gemini returned a transient platform error 3 times",
                )
        except SamplingModeError as error:
            return GeminiBrowserResult(
                status=JobStatus.FAILED, failure=FailureKind.SEND_FAILED, diagnostic=str(error),
            )
        except TimeoutError:
            artifacts = await self._capture_diagnostics(diagnostics_dir, "timeout")
            return GeminiBrowserResult(
                status=JobStatus.FAILED,
                failure=FailureKind.TIMEOUT,
                diagnostic=f"Gemini browser operation timed out after {timeout:g}s",
                artifact_paths=artifacts,
            )


class CamoufoxRuntime:
    def __init__(
        self,
        root: Path,
        headless: bool,
        browser: str | None,
        disable_content_sandbox: bool = False,
    ):
        self.root = Path(root)
        self.headless = headless
        self.browser = browser
        self.disable_content_sandbox = disable_content_sandbox

    @property
    def cache_dir(self) -> Path:
        return self.root / "data/camoufox/cache"

    @contextmanager
    def _local_environment(self):
        previous_cache = os.environ.get("XDG_CACHE_HOME")
        previous_sandbox = os.environ.get("MOZ_DISABLE_CONTENT_SANDBOX")
        os.environ["XDG_CACHE_HOME"] = str(self.cache_dir)
        if self.disable_content_sandbox:
            os.environ["MOZ_DISABLE_CONTENT_SANDBOX"] = "1"
        try:
            yield
        finally:
            if previous_cache is None:
                os.environ.pop("XDG_CACHE_HOME", None)
            else:
                os.environ["XDG_CACHE_HOME"] = previous_cache
            if self.disable_content_sandbox:
                if previous_sandbox is None:
                    os.environ.pop("MOZ_DISABLE_CONTENT_SANDBOX", None)
                else:
                    os.environ["MOZ_DISABLE_CONTENT_SANDBOX"] = previous_sandbox

    async def health(self, profile_dir: Path) -> AdapterHealth:
        env = {**os.environ, "XDG_CACHE_HOME": str(self.cache_dir)}
        if self.disable_content_sandbox:
            env["MOZ_DISABLE_CONTENT_SANDBOX"] = "1"
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "camoufox",
                "version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=10)
        except (OSError, TimeoutError):
            return AdapterHealth(False, "Camoufox runtime is unavailable")
        lines = (stdout or stderr).decode(errors="replace").strip().splitlines()
        return AdapterHealth(
            process.returncode == 0,
            lines[0] if lines else "Camoufox runtime is unavailable",
        )

    def _launch_options(self, profile_dir: Path) -> dict:
        options = {
            "persistent_context": True,
            "user_data_dir": str(profile_dir),
            "headless": self.headless,
            "os": "macos",
        }
        if self.browser:
            options["browser"] = self.browser
        return options

    @staticmethod
    async def _page(context):
        return context.pages[0] if context.pages else await context.new_page()

    async def login(self, profile_dir: Path) -> dict:
        profile_dir.mkdir(parents=True, exist_ok=True)
        with self._local_environment():
            from camoufox.async_api import AsyncCamoufox

            async with AsyncCamoufox(**self._launch_options(profile_dir)) as context:
                page = await self._page(context)
                return await GeminiPageDriver(page, poll_interval=0.5).login()

    async def probe(
        self, profile_dir: Path, prompt: str, timeout: float, artifact_dir: Path,
        *, collect_sources: bool = True,
    ) -> GeminiBrowserResult:
        profile_dir.mkdir(parents=True, exist_ok=True)
        if collect_sources:
            artifact_dir.mkdir(parents=True, exist_ok=True)
        with self._local_environment():
            from camoufox.async_api import AsyncCamoufox

            async with AsyncCamoufox(**self._launch_options(profile_dir)) as context:
                page = await self._page(context)
                return await GeminiPageDriver(page, poll_interval=0.5).probe(
                    prompt, timeout, artifact_dir, collect_sources=collect_sources
                )


class CamoufoxGeminiAdapter(ProbeAdapter):
    name = "camoufox_gemini"

    def __init__(
        self,
        runtime: GeminiBrowserRuntime,
        profile_dir: Path,
        artifact_root: Path,
        timeout: float = 300.0,
    ):
        self.runtime = runtime
        self.profile_dir = Path(profile_dir)
        self.artifact_root = Path(artifact_root)
        self.timeout = timeout

    @staticmethod
    def _require_gemini(platform: str) -> None:
        if platform != "gemini":
            raise ValueError("camoufox_gemini only supports gemini")

    def _profile_path_health(self) -> AdapterHealth | None:
        if self.profile_dir.exists():
            if not self.profile_dir.is_dir():
                return AdapterHealth(False, "profile path is not a directory")
            candidate = self.profile_dir
        else:
            candidate = self.profile_dir.parent
            while not candidate.exists() and candidate != candidate.parent:
                candidate = candidate.parent
        try:
            mode = candidate.stat().st_mode
        except OSError:
            return AdapterHealth(False, "profile parent is not accessible")
        if not mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
            return AdapterHealth(False, "profile parent is not writable")
        return None

    async def health(self, platform: str) -> AdapterHealth:
        self._require_gemini(platform)
        path_failure = self._profile_path_health()
        if path_failure is not None:
            return path_failure
        return await self.runtime.health(self.profile_dir)

    async def login(self, platform: str) -> dict:
        self._require_gemini(platform)
        return await self.runtime.login(self.profile_dir)

    async def run(self, platform: str, request: ProbeRequest) -> PlatformAttempt:
        self._require_gemini(platform)
        artifact_dir = self.artifact_root / str(uuid4())
        result = await self.runtime.probe(
            self.profile_dir,
            request.prompt,
            float(request.options.get("timeout", self.timeout)),
            artifact_dir,
            **({} if request.collect_sources else {"collect_sources": False}),
        )
        finished_at = datetime.now(timezone.utc)
        common = {
            "platform": "gemini",
            "adapter": self.name,
            "diagnostic": result.diagnostic,
            "failure": result.failure,
            "query_original": request.prompt,
            "query_sent": request.prompt,
            "query_normalized": False,
            "artifact_paths": list(result.artifact_paths),
            "finished_at": finished_at,
        }
        if result.status != JobStatus.SUCCEEDED:
            return PlatformAttempt(status=result.status, **common)

        answer = result.answer.strip()
        blocked_text = answer.casefold()
        if any(marker in blocked_text for marker in REFUSAL_MARKERS):
            return PlatformAttempt(
                status=JobStatus.FAILED,
                failure=FailureKind.EXTRACTION_FAILED,
                diagnostic="Gemini returned a refusal response",
                **{
                    key: value
                    for key, value in common.items()
                    if key not in {"failure", "diagnostic"}
                },
            )
        valid = answer_is_valid_measurement(
            request.prompt, answer, min_answer_chars=1
        ) and not any(marker in blocked_text for marker in LOGIN_MARKERS + RATE_LIMIT_MARKERS)
        if not valid:
            return PlatformAttempt(
                status=JobStatus.FAILED,
                failure=FailureKind.EXTRACTION_FAILED,
                diagnostic="Gemini returned no valid newest assistant answer",
                **{key: value for key, value in common.items() if key not in {"failure", "diagnostic"}},
            )

        sources = merge_sources(
            _source_records(
                result.cited_links,
                role=SourceRole.CITED,
                origin=SourceEvidenceOrigin.ANSWER_DOM,
            )
            + _source_records(
                result.surfaced_links,
                role=SourceRole.SURFACED,
                origin=SourceEvidenceOrigin.SOURCE_PANEL,
            )
        )
        capture_status = (
            SourceCaptureStatus.CAPTURED
            if sources
            else SourceCaptureStatus.NONE_EXPOSED
        )
        return PlatformAttempt(
            status=JobStatus.SUCCEEDED,
            raw_answer=answer,
            normalized_answer=answer,
            citations=citations_from_sources(sources),
            sources=sources,
            source_capture_status=(
                capture_status if request.collect_sources else SourceCaptureStatus.SKIPPED
            ),
            **common,
        )

    async def cancel(self, job_id: str) -> None:
        return None

"""Pipecat transport over bin/audio_helper: mic and speakers through macOS voice processing.

The helper removes our own TTS from the mic (echo cancellation), so the mic can stay open
while the assistant talks and the user can barge in on speakers.
"""

import re
import asyncio
import json
import os
import signal
import struct
import time
from pathlib import Path

import failure
from backchannel import is_backchannel
from mute import MUTE
import numpy as np
from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADParams, VADState
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.whisper.stt import WhisperSTTServiceMLX
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.turns.types import ProcessFrameResult
from pipecat.turns.user_start.base_user_turn_start_strategy import BaseUserTurnStartStrategy
from pipecat.turns.user_stop.turn_analyzer_user_turn_stop_strategy import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.utils.time import time_now_iso8601
from pipecat.utils.types import assert_given, require_given

from talker import emit

import builds
from dropped import DROPS
import early_orb
from builds import HELPER, LAUNCHER
from early_orb import ORB_PAGE


async def build_helper():
    """Builds the audio helper on first start, or after its source changed (builds keeps it across updates)."""
    if builds.helper_built():
        return
    logger.info("[lifecycle] building the audio helper (first start, or its source changed)")
    await asyncio.to_thread(builds.build_helper)
    logger.info("[lifecycle] audio helper built")


async def build_app():
    """Builds Voice Assistant.app, the helper's launcher, on first start or after its source changed.
    It's rebuilt rarely on purpose: macOS ties the microphone permission to this exact build."""
    if builds.app_built():
        return
    logger.info("[lifecycle] building Voice Assistant.app")
    await asyncio.to_thread(builds.build_app)
    logger.info("[lifecycle] Voice Assistant.app built")


MIC_RATE = 16000
MIC_CHUNK = MIC_RATE // 50 * 2  # 20 ms of int16 mono
LEAD_SECS = 0.15  # how far playback may run ahead of real time; bounds what a flush has to drop
DEVICES_CHANGED = 3  # the helper's exit code when the mic or speakers changed: start a new one at once


# A restart in place (the daemon re-executes itself) hands on what must outlive it, in this variable:
# the audio helper (its pid and pipes: the orb stays on screen), the inbox's listening socket (sessions
# that ask meanwhile wait instead of finding no daemon) and the sessions registered with it.
HANDOFF_ENV = "VOICE_HANDOFF"
HANDOFF: dict = json.loads(os.environ.pop(HANDOFF_ENV, "") or "{}")


class AdoptedHelper:
    """An audio helper this process didn't start: the one the daemon ran before it re-executed itself.

    The same process (exec keeps the pid), so it's still our child: waitpid works. It offers what AudioHelper
    uses of an asyncio Process: stdin, stdout, stderr, pid, returncode, wait() and kill()."""

    def __init__(self, pid: int, stdin, stdout, stderr, fds: dict):
        self.pid, self.stdin, self.stdout, self.stderr, self.fds = pid, stdin, stdout, stderr, fds
        self.returncode: int | None = None

    @classmethod
    async def adopt(cls, handed: dict) -> "AdoptedHelper":
        loop = asyncio.get_running_loop()

        async def reader(fd: int) -> asyncio.StreamReader:
            stream = asyncio.StreamReader()
            await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(stream), os.fdopen(fd, "rb", 0))
            return stream

        transport, protocol = await loop.connect_write_pipe(
            lambda: asyncio.StreamReaderProtocol(asyncio.StreamReader()), os.fdopen(handed["stdin"], "wb", 0))
        stdin = asyncio.StreamWriter(transport, protocol, None, loop)
        return cls(handed["pid"], stdin, await reader(handed["stdout"]), await reader(handed["stderr"]),
                   {k: handed[k] for k in ("stdin", "stdout", "stderr")})

    async def wait(self) -> int:
        if self.returncode is None:
            _, status = await asyncio.to_thread(os.waitpid, self.pid, 0)
            self.returncode = os.waitstatus_to_exitcode(status)
        return self.returncode

    def kill(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _alive_child(pid: int) -> bool:
    """Whether `pid` is a helper still running as our child (one that died during the restart isn't)."""
    try:
        return os.waitpid(pid, os.WNOHANG) == (0, 0)
    except ChildProcessError:
        return False


class AudioHelper:
    def __init__(self, out_rate: int):
        self.out_rate = out_rate
        self.proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._orb = {"voice": "starting", "busy": False, "opening": False, "hidden": False, "muted": False, "waiting": False}
        self._panel_visible = True
        self._settings: dict | None = None  # the orb menu's settings, once set_settings is called
        self._tasks: dict | None = None  # the last task snapshot, resent to a restarted helper
        # A helper being replaced for new devices, and how that went (True: the new one is up).
        self._replacing_for: asyncio.subprocess.Process | None = None
        self._replacing: asyncio.Future | None = None
        self._pressed: asyncio.Future | None = None  # press()'s answer from the helper
        self.on_setting = None  # (key, value) when you pick a setting from the orb's menu; ("more", item) for More's
        self.on_mic = None  # (dead, why) when the mic stops giving sound while voice is on ("no audio", "silence"), and comes back
        self._has_orb = os.environ.get("VOICE_ORB", "1") == "1" and ORB_PAGE.exists()

    async def ensure_started(self):
        async with self._lock:
            if self.proc:
                return
            handed = HANDOFF.pop("helper", None)
            if handed and _alive_child(handed["pid"]):
                # After a restart in place: the helper, and the orb, never went away. The orb keeps its
                # spinner until voice is ready again (the daemon clears it).
                self.proc = await AdoptedHelper.adopt(handed)
                self._orb.update(voice="starting", opening=True)
                logger.info(f"[lifecycle] audio helper kept through the restart (pid {self.proc.pid}): the orb stayed")
                asyncio.create_task(self._log_stderr(self.proc))
                self._send_orb()
                self._send(b"V", b"1" if self._panel_visible else b"0")
                return
            early = early_orb.take(self.out_rate) if self._has_orb and not self._orb["hidden"] else None
            if early and _alive_child(early["pid"]):
                # Started before the daemon's imports (early_orb): the orb has been up, with its spinner, since.
                self.proc = await AdoptedHelper.adopt(early)
                logger.info(f"[lifecycle] audio helper started early (pid {self.proc.pid}), "
                            f"{time.monotonic() - early['at']:.1f}s ago: the orb was up meanwhile")
            else:
                if early:
                    os.close(early["stdin"])  # not wanted after all (the orb is hidden): the helper leaves
                try:
                    await build_helper()
                    await build_app()
                except RuntimeError:
                    failure.record(failure.cant_build("its audio"))
                    raise
                self.proc = await asyncio.create_subprocess_exec(
                    str(LAUNCHER), str(HELPER), "--out-rate", str(self.out_rate), *self.orb_args(),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                logger.info(f"[lifecycle] audio helper started (pid {self.proc.pid}), orb {'on' if self._has_orb else 'off'}")
            line = (await self.proc.stderr.readline()).decode().strip()
            logger.info(line)
            if "ready" not in line:
                logger.error(f"[lifecycle] audio helper failed to start: {line!r}")
                if "microphone not allowed" in line:
                    failure.open_microphone_settings()
                    failure.record(failure.MICROPHONE)
                else:
                    failure.record(failure.AUDIO)
                if self.proc.returncode is None:
                    self.proc.kill()
                self.proc = None  # so a later start tries again rather than finding a dead helper
                raise RuntimeError(f"audio helper failed: {line}")
            asyncio.create_task(self._log_stderr(self.proc))
            self._send_orb()
            self._send(b"V", b"1" if self._panel_visible else b"0")
            if self._settings:
                self._send(b"C", json.dumps(self._settings).encode())
            if self._tasks is not None:
                self._send(b"T", json.dumps(self._tasks).encode())

    def orb_args(self) -> list[str]:
        """The helper's orb arguments: hidden from the start when it is now, so its window never flashes up."""
        if not self._has_orb:
            return []
        return ["--orb", str(ORB_PAGE)] + (["--orb-hidden"] if self._orb["hidden"] else [])

    def _replacement(self, proc) -> asyncio.Future:
        """How replacing this helper for new devices goes: True once the new one is up, False if it failed."""
        if self._replacing_for is not proc:
            self._replacing_for, self._replacing = proc, asyncio.get_running_loop().create_future()
        return self._replacing

    async def _log_stderr(self, proc):
        async for line in proc.stderr:
            text = line.decode().strip()
            if text == "audio_helper: command: stop":  # "Stop voice" from the orb's right-click menu
                logger.info("[lifecycle] stop requested from the orb's menu")
                emit({"type": "stop"})
            elif text == "audio_helper: command: clear":  # "Clear conversation" from the orb's right-click menu
                logger.info("[lifecycle] orb menu: clear the transcript")
                emit({"type": "clear"})
            elif text.startswith(("audio_helper: command: language ", "audio_helper: command: voice ",
                                  "audio_helper: command: pass-on ", "audio_helper: command: more ")):
                key, value = text.removeprefix("audio_helper: command: ").split(" ", 1)  # a setting from the orb's menu
                logger.info(f"[lifecycle] orb menu: {key} {value}")
                if self.on_setting:
                    self.on_setting(key.replace("-", "_"), value)
            elif text in ("audio_helper: command: mute", "audio_helper: command: unmute"):  # the orb's menu, or a click on the muted orb
                logger.info(f"[lifecycle] orb menu: {text.rsplit(' ', 1)[-1]}")
                MUTE.set(text.endswith(" mute"), "from the orb")
            elif text in ("audio_helper: command: show-panel", "audio_helper: command: hide-panel"):
                logger.info(f"[lifecycle] orb menu: {text.rsplit(' ', 1)[-1]}")
                emit({"type": "panel", "show": text.endswith("show-panel")})
            elif text.startswith("audio_helper: shortcut: "):  # how a press() went
                logger.info(f"[lifecycle] {text.removeprefix('audio_helper: ')}")
                if self._pressed and not self._pressed.done():
                    self._pressed.set_result(text.rsplit(" ", 1)[-1])
            elif text.startswith("audio_helper: mic: "):  # the mic went dead ("dead (no audio)", "dead (silence)") or came back
                state = text.removeprefix("audio_helper: mic: ")
                dead = state.startswith("dead")
                (logger.warning if dead else logger.info)(f"[mic] {state}")
                if self.on_mic:
                    self.on_mic(dead, state.partition("(")[2].rstrip(")"))
            elif text.startswith("audio_helper: orb dropped"):  # where you let go of the orb, and whether it snapped
                logger.info(text)
            else:
                logger.warning(text)
        # stderr closed: the helper, and with it the orb, is gone.
        code = await proc.wait()
        if code == DEVICES_CHANGED and self.proc is proc:
            # Earphones or other devices came or went and a new audio engine wouldn't start in place: a
            # new helper picks them up (the orb's window reopens where you left it: it saves its frame).
            logger.info("[lifecycle] audio helper restarting for the new mic or speakers")
            replaced = self._replacement(proc)
            self.proc = None
            try:
                await self.ensure_started()
            except Exception as e:
                logger.error(f"[lifecycle] audio helper couldn't restart ({e}): the orb is gone")
                replaced.done() or replaced.set_result(False)
                return
            replaced.done() or replaced.set_result(True)
            return
        logger.warning(f"[lifecycle] audio helper exited (code {code}): the orb is gone")

    async def read_mic(self) -> bytes:
        while True:
            proc = self.proc
            try:
                return await proc.stdout.readexactly(MIC_CHUNK)
            except asyncio.IncompleteReadError:
                if await proc.wait() != DEVICES_CHANGED:
                    raise
                # The helper is being replaced for new devices: read from the new one once it's up,
                # however long building it takes (a stale helper or app is rebuilt first).
                if not await asyncio.wait_for(asyncio.shield(self._replacement(proc)), 180):
                    raise

    def _send(self, kind: bytes, payload: bytes = b""):
        if self.proc and self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.write(kind + struct.pack("<I", len(payload)) + payload)

    async def play(self, pcm: bytes):
        proc = self.proc  # None while the helper is being replaced for new devices: the audio is dropped
        self._send(b"A", pcm)
        if proc and proc.stdin and not proc.stdin.is_closing():
            try:
                await proc.stdin.drain()
            except (ConnectionResetError, BrokenPipeError):
                pass  # the helper went away mid-write; the next one gets what follows

    def flush(self):
        self._send(b"F")

    def set_panel_visible(self, visible: bool):
        """Tell the orb's right-click menu whether to offer Show or Hide transcript."""
        self._panel_visible = visible
        self._send(b"V", b"1" if visible else b"0")

    def set_settings(self, menu: dict):
        """The orb menu's settings (Voice, Pass on my words): the choices and which are ticked."""
        self._settings = menu
        self._send(b"C", json.dumps(menu).encode())

    async def press(self, shortcut: str) -> str:
        """Press a Claude app shortcut ("new_session", "next_session"): -> "done", "no-access", "no-app",
        "not-front", or "no-answer" if the helper didn't say."""
        self._pressed = asyncio.get_running_loop().create_future()
        self._send(b"K", shortcut.encode())
        try:
            return await asyncio.wait_for(self._pressed, 5)
        except asyncio.TimeoutError:
            return "no-answer"

    def tick(self):
        """A soft tick through voice's own audio (the tour moved by voice): not ducked, and echo-cancelled."""
        self._send(b"P")

    def mute_chime(self, muted: bool):
        """Muted or unmuted: two soft notes, falling or rising, through voice's own audio as the tick is."""
        self._send(b"Q", b"1" if muted else b"0")

    def dropped(self):
        """Voice dropped what was likely you (dropped.py): a short sound unlike the tick, through voice's own
        audio as the tick is. No ring on the orb (card #53)."""
        self._send(b"D")

    def drop_orb(self, x: float, y: float):
        """Carry the orb to a spot and let go, as a drag would: x, y place its centre, as fractions
        of the screen (0,0 bottom left). For trying out the edge snapping."""
        self._send(b"M", json.dumps({"x": x, "y": y}).encode())

    def set_tasks(self, snapshot: dict):
        """Your queued tasks, for the orb's count badge and task panel."""
        self._tasks = snapshot
        self._send(b"T", json.dumps(snapshot).encode())

    def set_orb(self, **state):
        """Update the floating orb: voice= listening/hearing/thinking/speaking..., busy= session working,
        opening= a session voice started or went to is opening (a spinner in the middle), hidden= out of sight
        while the onboarding window shows its own orb (first_run.orb_hidden), muted= voice is muted (mute.py),
        waiting= another session waits on you, a permission or a question (daemon.waiting_elsewhere)."""
        if {k: v for k, v in self._orb.items() if k in state} != state:
            self._orb.update(state)
            self._send_orb()

    def hand_off(self) -> dict | None:
        """The running helper's pid and pipe fds, made to survive exec: for the daemon about to re-execute."""
        proc = self.proc
        if not proc or proc.returncode is not None:
            return None
        if isinstance(proc, AdoptedHelper):
            fds = dict(proc.fds)
        else:
            fds = {"stdin": proc.stdin.transport.get_extra_info("pipe").fileno(),
                   "stdout": proc._transport.get_pipe_transport(1).get_extra_info("pipe").fileno(),
                   "stderr": proc._transport.get_pipe_transport(2).get_extra_info("pipe").fileno()}
        for fd in fds.values():
            os.set_inheritable(fd, True)
        return {"pid": proc.pid, **fds}

    def _send_orb(self):
        self._send(b"S", json.dumps(self._orb).encode())

    async def stop(self):
        if self.proc and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 3)
            except asyncio.TimeoutError:
                self.proc.kill()


class HelperInput(BaseInputTransport):
    def __init__(self, helper: AudioHelper, params: TransportParams):
        super().__init__(params)
        self._helper = helper
        self._reader: asyncio.Task | None = None

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self._helper.ensure_started()
        self._reader = self.create_task(self._read())
        await self.set_transport_ready(frame)

    async def _read(self):
        while True:
            chunk = await self._helper.read_mic()
            await self.push_audio_frame(InputAudioRawFrame(audio=chunk, sample_rate=MIC_RATE, num_channels=1))

    async def cleanup(self):
        if self._reader:
            await self.cancel_task(self._reader)
        await super().cleanup()
        await self._helper.stop()


class HelperOutput(BaseOutputTransport):
    def __init__(self, helper: AudioHelper, params: TransportParams):
        super().__init__(params)
        self._helper = helper
        self._play_until = 0.0

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self._helper.ensure_started()
        await self.set_transport_ready(frame)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, InterruptionFrame):
            self._helper.flush()  # drop what the speaker still has queued, right now
            BARGE.flushed(time.monotonic())
            self._play_until = 0.0
        await super().process_frame(frame, direction)

    async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
        if MUTE.on:  # muted: nothing is spoken, whatever is still on its way
            return True
        await self._helper.play(frame.audio)
        # Pace writes to real time so an interruption only has a little audio to drop.
        now = time.monotonic()
        self._play_until = max(self._play_until, now) + len(frame.audio) / 2 / frame.sample_rate
        ahead = self._play_until - now
        if ahead > LEAD_SECS:
            await asyncio.sleep(ahead - LEAD_SECS)
        return True


class HelperAudioTransport(BaseTransport):
    def __init__(self, out_rate: int = 24000):
        super().__init__()
        params = TransportParams(
            audio_in_enabled=True, audio_in_sample_rate=MIC_RATE,
            audio_out_enabled=True, audio_out_sample_rate=out_rate,
        )
        self.helper = self._helper = AudioHelper(out_rate)
        self._input = HelperInput(self._helper, params)
        self._output = HelperOutput(self._helper, params)

    def input(self) -> HelperInput:
        return self._input

    def output(self) -> HelperOutput:
        return self._output


class QuestionEndsTurn(TurnAnalyzerUserTurnStopStrategy):
    """Smart-turn's stop strategy, except a question Whisper heard ends the turn even when smart-turn didn't.

    Smart-turn judges some finished questions unfinished by their sound ("What time zone is Tokyo in?" ends
    like a sentence that goes on) and then waits out its 3 s of silence. Whisper punctuates from the whole
    sentence, and a pause mid-thought almost never comes out as a question, so a final "?" settles it.
    Anything else keeps smart-turn's wait, so pausing mid-sentence still doesn't get you answered.
    """

    def __init__(self, **kwargs):
        super().__init__(turn_analyzer=LocalSmartTurnAnalyzerV3(), **kwargs)

    async def _handle_transcription(self, frame: TranscriptionFrame):
        if self._vad_stopped and not self._vad_user_speaking and not self._turn_complete and frame.text.rstrip().endswith("?"):
            logger.info(f"[turn] a question, though smart-turn heard it unfinished: ending the turn ({frame.text.strip()!r})")
            self._turn_complete = True
            self._turn_analyzer.clear()  # or its own 3 s timer ends the next turn early
        await super()._handle_transcription(frame)


class KeepTalkingStart(BaseUserTurnStartStrategy):
    """When your turn starts, and so when voice stops talking (#67).

    While voice is quiet, as soon as the VAD hears you (pipecat's own VAD start). While it speaks, the VAD alone
    no longer stops it: "mm-hm" or "okay okay" would. It stops when what you say is more than a backchannel:
    - a draft of your words (InterimTranscriber, every DRAFT_SECS while voice speaks) has a word that isn't one;
    - or you keep talking past LONG_SECS, whatever the words: no backchannel lasts that long;
    - or Whisper's final words aren't one (a short "Just a sec." can end before either of those).
    A backchannel is dropped before it gets here (BackchannelFilter), so voice keeps talking and nothing answers it.
    Any transcription starts the turn too, as pipecat's TranscriptionUserTurnStartStrategy does.
    """

    LONG_SECS = 1.2  # this much of your speech over voice stops it, words or not: a long "mm-hm" or "okay okay" is ~0.95 s

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._bot_speaking = False
        self._pending = False  # you started talking over voice, and it hasn't stopped for you (yet)
        self._timer: asyncio.Task | None = None

    async def handle_user_turn_started(self):
        self._pending = False
        await self._cancel_timer()

    async def cleanup(self):
        await super().cleanup()
        await self._cancel_timer()

    async def _cancel_timer(self):
        if self._timer:
            await self.task_manager.cancel_task(self._timer)
            self._timer = None

    async def _start(self, why: str) -> ProcessFrameResult:
        if self._pending:
            logger.info(f"[barge] voice stops for you: {why}")
        await self.trigger_user_turn_started()
        return ProcessFrameResult.STOP

    async def _long(self, secs: float):
        await asyncio.sleep(secs)
        self._timer = None
        if self._pending:
            await self._start(f"you kept talking for {self.LONG_SECS:.1f}s")

    async def process_frame(self, frame: Frame) -> ProcessFrameResult:
        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_speaking = False
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            if not self._bot_speaking:
                self._pending = False  # an earlier backchannel's, dropped before it got here
                return await self._start("you started talking")
            self._pending = True  # the VAD heard start_secs of you already
            await self._cancel_timer()
            self._timer = self.task_manager.create_task(self._long(max(0.0, self.LONG_SECS - frame.start_secs)), f"{self}::long")
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            await self._cancel_timer()  # short: the words decide, the draft's or Whisper's
        elif isinstance(frame, InterimTranscriptionFrame):
            if self._pending and decisive(frame.text):
                return await self._start(f"the draft has more than a backchannel ({frame.text.strip()!r})")
        elif isinstance(frame, TranscriptionFrame):
            return await self._start(f"you said {frame.text.strip()!r}")
        return ProcessFrameResult.CONTINUE


def decisive(draft: str) -> bool:
    """A draft that says you mean to interrupt: words, not a backchannel, not what Whisper invents from echo."""
    norm = " ".join("".join(c for c in draft.lower() if c.isalpha() or c == " ").split())
    return bool(norm) and norm not in HALLUCINATIONS and not is_backchannel(draft)


def turn_strategies() -> UserTurnStrategies:
    """The user turn's: KeepTalkingStart starts it, smart-turn (or a question) ends it."""
    return UserTurnStrategies(start=[KeepTalkingStart()], stop=[QuestionEndsTurn()])


class BackchannelFilter(FrameProcessor):
    """Drops what you said over voice when it was only a backchannel ("mm-hm", "okay okay"; #67), so voice keeps
    talking and nothing answers it. Only an utterance that started while voice spoke, and didn't stop it: once
    voice stopped for you (KeepTalkingStart), even "okay" is your turn. Before SaidSoFar, so it never shows in
    the panel either. The VAD's and voice's frames come up from the aggregator and the speaker."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._bot_speaking = False
        self._over_voice = False  # this utterance started while voice spoke, and hasn't stopped it

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, BotStartedSpeakingFrame):
            self._bot_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_speaking = False
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self._over_voice = self._bot_speaking
        elif isinstance(frame, UserStartedSpeakingFrame):
            self._over_voice = False
        elif isinstance(frame, TranscriptionFrame) and self._over_voice and is_backchannel(frame.text):
            logger.info(f"[barge] a backchannel, voice keeps talking: {frame.text.strip()!r}")
            BARGE.backchannel()
            return
        await self.push_frame(frame, direction)


class BargeInTrace:
    """What it took to talk over voice (#30), in the log as [barge] lines. It changes nothing.

    While voice speaks, the VAD's strict params (BargeInGate) decide whether you're heard. Each Silero frame the
    normal params would count as speech starts or continues a run of your speech. The run ends one of three
    ways, each logged with how long it lasted, its loudest volume and surest confidence, and how many of its
    frames passed the strict check: the VAD heard you ("heard", then the speaker's flush, timed from there);
    you stopped and it never did ("missed"); or voice finished speaking first, so you were heard only after
    it ("late"). Heard but never flushed before voice finished is "unflushed". The VAD's params set again
    mid-run is logged too ("restart"): that starts its count over. frames() runs in the VAD's thread, the
    rest on the event loop; a race between them can only blur a log line, so there's no lock.
    """

    GAP = 0.5  # this long without a speech frame ends a run

    def __init__(self):
        self.strict: VADParams | None = None  # the strict params while voice speaks, else None
        self.normal: VADParams | None = None
        self.events: list[tuple[str, dict]] = []  # the last few, for the checks
        self._heard_at: float | None = None  # when the VAD heard you, until the flush
        self._speaking = False  # what the VAD said last pass: "heard" is only its change to speaking
        self._reset()

    def _reset(self):
        self._start = self._last = None
        self._frames = self._passed = 0
        self._conf = self._vol = 0.0

    def _event(self, kind: str, line: str, **info):
        self.events = self.events[-20:] + [(kind, info)]
        logger.info(f"[barge] {line}")

    def _stats(self, now: float | None = None) -> dict:
        return {"secs": round((now if now is not None else self._last) - self._start, 2), "conf": round(self._conf, 2),
                "vol": round(self._vol, 2), "passed": self._passed, "frames": self._frames}

    @staticmethod
    def _summary(s: dict) -> str:
        return (f"{s['secs']:.2f}s of your speech, loudest {s['vol']:.2f}, surest {s['conf']:.2f}, "
                f"{s['passed']}/{s['frames']} frames passed the strict check")

    def frames(self, scores: list[tuple[float, float]], speaking: bool, now: float, frame_secs: float):
        """One analyzer pass: each frame's (confidence, volume), oldest first, and whether the VAD now says speaking."""
        strict, normal = self.strict, self.normal
        was, self._speaking = self._speaking, speaking
        if strict is None or normal is None or (speaking and was):
            return  # voice isn't speaking, or the VAD already heard this utterance: nothing to time
        for i, (conf, vol) in enumerate(scores):
            conf, vol = float(np.asarray(conf).item()), float(np.asarray(vol).item())  # Silero's are numpy (#35)
            t = now - (len(scores) - 1 - i) * frame_secs
            if conf >= normal.confidence and vol >= normal.min_volume:
                if self._start is None:
                    self._start = t
                self._last = t
                self._frames += 1
                self._passed += conf >= strict.confidence and vol >= strict.min_volume
                self._conf, self._vol = max(self._conf, conf), max(self._vol, vol)
            elif self._start is not None and t - self._last > self.GAP:
                s = self._stats()
                self._event("missed", f"missed: {self._summary(s)}; voice kept talking", **s)
                self._reset()
        if speaking and self._start is not None:
            s = self._stats(now)
            self._event("heard", f"heard you after {self._summary(s)}", **s)
            self._heard_at = now
            self._reset()

    def bot_stopped(self, now: float):
        """Voice stopped speaking: a run still going is heard only now, with the normal params. And the VAD heard
        you but the speaker was never flushed: voice spoke on over you (the interruption never came)."""
        if self._heard_at is not None:
            self._event("unflushed", f"the VAD heard you {now - self._heard_at:.2f}s ago, but voice spoke on: no interruption reached the speaker")
            self._heard_at = None
        if self._start is not None:
            s = self._stats(now)
            self._event("late", f"late: voice finished speaking before it heard you, {self._summary(s)}", **s)
        self._reset()

    def backchannel(self):
        """What the VAD heard was only a backchannel: voice speaking on is meant, not an interruption that never came."""
        self._heard_at = None

    def restarted(self, why: str):
        """The VAD's params are about to be set again while it counts your speech: its count starts over."""
        if self._start is not None:
            self._event("restart", f"the VAD starts counting your speech over ({why})")

    def flushed(self, now: float):
        """The speaker dropped what it had queued (an InterruptionFrame reached the output)."""
        if self._heard_at is not None:
            secs = round(now - self._heard_at, 3)
            self._event("flushed", f"speaker stopped {secs:.3f}s after the VAD heard you", secs=secs)
            self._heard_at = None


BARGE = BargeInTrace()


class TracingVAD(SileroVADAnalyzer):
    """Silero, handing each frame's confidence and volume to BARGE. Runs in the VAD's own thread."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._scores: list[tuple[float, float]] = []
        self._conf = 0.0

    def voice_confidence(self, buffer) -> float:
        conf = super().voice_confidence(buffer)  # a numpy array, which Silero's caller expects back
        self._conf = float(np.asarray(conf).item())
        return conf

    def _get_smoothed_volume(self, audio: bytes) -> float:
        volume = super()._get_smoothed_volume(audio)
        self._scores.append((self._conf, volume))
        return volume

    def _run_analyzer(self, buffer: bytes) -> VADState:
        state = super()._run_analyzer(buffer)
        scores, self._scores = self._scores, []
        if scores:
            try:
                BARGE.frames(scores, state == VADState.SPEAKING, time.monotonic(), self._vad_frames / self.sample_rate)
            except Exception as e:  # logging only: never in the way of hearing you
                logger.warning(f"[barge] trace failed: {e}")
        return state


class BargeInGate(FrameProcessor):
    """Makes the VAD stricter while the assistant speaks.

    Echo cancellation leaves a quiet residue of our own voice that Silero still scores as
    speech (measured: smoothed volume up to ~0.74). While the bot talks, only louder, more
    confident speech counts as the user, so the assistant doesn't interrupt itself. What the
    VAD hears then doesn't stop voice by itself: KeepTalkingStart decides (#67).
    """

    def __init__(self, vad: VADAnalyzer, **kwargs):
        super().__init__(**kwargs)
        self._vad = vad
        self._normal = vad.params
        self._strict = VADParams(confidence=0.85, start_secs=0.3, stop_secs=self._normal.stop_secs, min_volume=0.8)
        BARGE.normal = self._normal

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, BotStartedSpeakingFrame):
            BARGE.restarted("voice started speaking")
            self._vad.set_params(self._strict)
            BARGE.strict = self._strict
        elif isinstance(frame, BotStoppedSpeakingFrame):
            BARGE.strict = None
            self._vad.set_params(self._normal)
            try:
                BARGE.bot_stopped(time.monotonic())
            except Exception as e:  # logging only: a failed trace mustn't fail the frame (#35)
                logger.warning(f"[barge] trace failed: {e}")
        await self.push_frame(frame, direction)


# What Whisper tends to invent from silence or leftover echo.
HALLUCINATIONS = {
    "thank you", "thank you thank you", "thanks", "thanks for watching", "thank you for watching",
    "you", "bye", "bye bye", "okay", "so", "um", "uh", "hmm", "please subscribe",
    "תודה", "תודה רבה", "תודה רבה לכם", "תודה שצפיתם",  # Hebrew Whisper's
}


def collapse_runs(text: str) -> str:
    """A letter Whisper got stuck repeating (a long "uhhh", "אהההה...") cut to three: it can run on for lines."""
    return re.sub(r"([^\W\d_])\1{3,}", r"\1\1\1", text)


def kept_text(segments: list[dict], no_speech_cutoff: float, you: bool) -> str:
    """Whisper's text for one utterance, without the segments it rates as likely silence (pipecat's rule:
    no_speech_prob at or above the cutoff, or its tell-tale compression ratio). When the voice check matched
    the utterance to you it isn't silence: a lone "yes" in 0.7 s is often rated that way, so it's kept."""
    text = []
    for s in segments:
        words = s.get("text", "").strip()
        silent = s.get("compression_ratio") == 0.5555555555555556 or s.get("no_speech_prob", 0.0) >= no_speech_cutoff
        if words and silent:
            how = "kept: the voice check matched you" if you else "dropped as likely silence"
            logger.info(f"[whisper] {how}: {words!r} (no_speech {s.get('no_speech_prob', 0.0):.2f})")
        if words and (you or not silent):
            text.append(words)
    return collapse_runs(" ".join(text))


class WhisperKeepingYou(WhisperSTTServiceMLX):
    """Pipecat's MLX Whisper, keeping what it would drop as silence when the voice check matched you (kept_text)."""

    def __init__(self, verdict, **kwargs):
        super().__init__(**kwargs)
        self._verdict = verdict  # speaker.Verdict: in long before Whisper's ~300 ms

    async def run_stt(self, audio: bytes):
        try:
            import mlx_whisper

            await self.start_processing_metrics()
            language = assert_given(self._settings.language)
            chunk = await asyncio.to_thread(
                mlx_whisper.transcribe,
                np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0,
                path_or_hf_repo=require_given(self._settings.model, "Whisper model"),
                temperature=assert_given(self._settings.temperature),
                language=language,
            )
            await self.stop_processing_metrics()
            # The next utterance's start clears the verdict: then this one counts as unmatched, as before.
            you = self._verdict is not None and self._verdict.ready.is_set() and self._verdict.matched
            text = kept_text(chunk.get("segments", []), assert_given(self._settings.no_speech_prob), you)
            heard = " ".join(seg.get("text", "").strip() for seg in chunk.get("segments", [])).strip()
            if heard and not text:  # all of it rated as silence
                ready = self._verdict is None or self._verdict.ready.is_set()
                DROPS.report("silence", heard, not ready or self._verdict.is_you,
                             self._verdict.score if self._verdict is not None and ready else None)
            if text:
                await self._handle_transcription(text, True, language)
                yield TranscriptionFrame(f" {text} ", self._user_id, time_now_iso8601(), language)
        except Exception as e:
            yield ErrorFrame(error=f"Unknown error occurred: {e}")


class HallucinationFilter(FrameProcessor):
    """Drops those words when nothing shows you said them. After SpeakerGate: an utterance the voice check
    matched to your voice is real speech, not silence or echo, so "okay" or "thanks" from you gets through."""

    def __init__(self, verdict=None, **kwargs):
        super().__init__(**kwargs)
        self._verdict = verdict  # speaker.Verdict: the utterance's voice check, already in by now

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and not (self._verdict and self._verdict.matched):
            norm = "".join(c for c in frame.text.lower() if c.isalpha() or c == " ").split()
            if " ".join(norm) in HALLUCINATIONS:
                logger.info(f"(dropped likely hallucination: {frame.text!r})")
                v = self._verdict
                DROPS.report("hallucination", frame.text, v is None or v.is_you, v.score if v is not None else None)
                return
        await self.push_frame(frame, direction)

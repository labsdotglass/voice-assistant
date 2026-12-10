"""Backchannels don't stop voice; interruptions do (no model, #67).

While voice speaks, "mm-hm" or "okay okay" leaves it talking and goes nowhere: not interrupting, not to the
talker. A draft with other words ("Just a"), speech going on past KeepTalkingStart.LONG_SECS, or Whisper's final
words being more than a backchannel ("Just a sec.") stop it. While voice is quiet, the VAD starts your turn at once.
The pipeline is BackchannelFilter and pipecat's user aggregator with KeepTalkingStart, fed the VAD's, the draft's,
Whisper's and the speaker's frames by hand.
"""

import _root  # noqa: F401  (the repo root on the import path)
import asyncio
import sys
import time

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame, BotStoppedSpeakingFrame, InterimTranscriptionFrame, InterruptionFrame, TranscriptionFrame,
    VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair, LLMUserAggregatorParams
from pipecat.turns.user_stop.speech_timeout_user_turn_stop_strategy import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.utils.time import time_now_iso8601

from backchannel import BACKCHANNELS, is_backchannel
from helper_transport import BackchannelFilter, KeepTalkingStart, decisive

START_SECS = 0.3  # the strict VAD's, while voice speaks
results = []


def ok(cond, msg):
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {msg}")


class Watch(BaseObserver):
    """When the first interruption came, and the words that got past the filter to the aggregator."""

    def __init__(self, filt):
        super().__init__()
        self.filt, self.interrupted, self.passed = filt, None, []

    async def on_push_frame(self, data: FramePushed):
        if isinstance(data.frame, InterruptionFrame) and self.interrupted is None:
            self.interrupted = time.monotonic()
        elif isinstance(data.frame, TranscriptionFrame) and data.source is self.filt:
            self.passed.append(data.frame.text)


def said(text):
    return TranscriptionFrame(text=text, user_id="", timestamp=time_now_iso8601(), finalized=True)


def draft(text):
    return InterimTranscriptionFrame(text=text, user_id="", timestamp=time_now_iso8601())


async def scenario(steps, speaking=True) -> tuple[float | None, list[str]]:
    """Runs steps ((seconds to wait, frame) pairs) with voice speaking or not; returns how long after the VAD
    heard you voice was interrupted (None: it kept talking) and what got through the filter."""
    filt = BackchannelFilter()
    params = LLMUserAggregatorParams(
        user_turn_strategies=UserTurnStrategies(start=[KeepTalkingStart()], stop=[SpeechTimeoutUserTurnStopStrategy()]))
    user, _ = LLMContextAggregatorPair(LLMContext(), user_params=params)
    watch = Watch(filt)
    task = PipelineTask(Pipeline([filt, user]), observers=[watch], idle_timeout_secs=None)

    async def feed():
        await asyncio.sleep(0.2)
        if speaking:
            await task.queue_frame(BotStartedSpeakingFrame())
            await asyncio.sleep(0.05)
        heard = None
        for wait, frame in steps:
            await asyncio.sleep(wait)
            if isinstance(frame, VADUserStartedSpeakingFrame):
                heard = time.monotonic()
            await task.queue_frame(frame)
        await asyncio.sleep(0.3)
        await task.cancel()
        return round(watch.interrupted - heard, 2) if watch.interrupted and heard else None

    _, took = await asyncio.gather(PipelineRunner(handle_sigint=False).run(task), feed())
    return took, watch.passed


def vad_start():
    return VADUserStartedSpeakingFrame(start_secs=START_SECS, timestamp=time.time())


def vad_stop():
    return VADUserStoppedSpeakingFrame(stop_secs=0.2, timestamp=time.time())


def short(final: str, drafts=()):
    """An utterance of ~0.5 s: the VAD hears it, a draft or two, it ends, Whisper's words 0.3 s later."""
    return [(0, vad_start()), *[(0.1, draft(d)) for d in drafts], (0.2, vad_stop()), (0.3, said(final))]


async def main():
    logger.remove()

    # The words alone.
    for text in ["Mm-hmm.", "mhm", "Okay, okay.", "Yeah.", "Right.", "Uh-huh", "okay yeah", "סבבה", "D'accord.", "ठीक है"]:
        ok(is_backchannel(text), f"{text!r} is a backchannel")
    for text in ["Just a sec.", "Please rename this session.", "Wait, stop.", "Okay, wait.", "yes", "", "..."]:
        ok(not is_backchannel(text), f"{text!r} isn't")
    ok(not decisive("Thank you.") and not decisive("Mm-hmm") and decisive("Just a"),
       "a draft decides only with real words: not echo's 'Thank you.', not a backchannel")
    ok(all(BACKCHANNELS[code] for code in BACKCHANNELS), "every language has its backchannels")

    # While voice speaks.
    for text in ["Mm-hmm.", "Okay, okay.", "Yeah.", "Right."]:
        took, passed = await scenario(short(text, drafts=[text]))
        ok(took is None and passed == [], f"{text!r} over voice: it keeps talking, nothing answers ({took}, {passed})")

    took, passed = await scenario(short("Just a sec.", drafts=["Just a"]))
    ok(took is not None and took < 0.25 and passed == ["Just a sec."],
       f"'Just a sec.' over voice: the draft stops it at once ({took} s after the VAD), and it's your turn ({passed})")

    took, passed = await scenario(short("Just a sec."))
    ok(took is not None and 0.4 < took < 0.7 and passed == ["Just a sec."],
       f"with no draft in time, Whisper's words stop it ({took} s after the VAD)")

    long_backchannel = [(0, vad_start()), (0.1, draft("Okay")), (1.1, vad_stop()), (0.3, said("Okay okay okay okay."))]
    took, passed = await scenario(long_backchannel)
    want = KeepTalkingStart.LONG_SECS - START_SECS
    ok(took is not None and abs(took - want) < 0.1 and passed == ["Okay okay okay okay."],
       f"talking on past {KeepTalkingStart.LONG_SECS} s stops it whatever the words ({took} s after the VAD), and they're your turn")

    took, passed = await scenario(short("Thank you.", drafts=["Thank you."]))
    ok(took is not None and took > 0.4, f"echo's 'Thank you.' in a draft doesn't stop it; Whisper's final words do ({took})")

    # While voice is quiet, nothing changes: the VAD starts your turn, and even "okay" is answered.
    took, passed = await scenario(short("Okay."), speaking=False)
    ok(took is not None and took < 0.1 and passed == ["Okay."], f"voice quiet: the VAD starts your turn at once ({took}), 'Okay.' goes on")

    # Voice finished while you said it: the backchannel began over voice, so it still goes nowhere.
    took, passed = await scenario([(0, vad_start()), (0.1, BotStoppedSpeakingFrame()), (0.1, vad_stop()), (0.3, said("Mm-hmm."))])
    ok(took is None and passed == [], f"a backchannel begun over voice is dropped even once voice is done ({took}, {passed})")

    print(f"{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


asyncio.run(main())

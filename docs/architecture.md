# How Voice Assistant works

```
mic → echo cancellation → Silero VAD + Smart Turn → Whisper large-v3 (MLX) → your voice? → talker (Claude Haiku) → Kokoro → speakers
```

Three parts run on your Mac:

- **The daemon** (`daemon.py`, Python, [Pipecat](https://github.com/pipecat-ai/pipecat) 1.13): the audio pipeline, the talker, and a Unix socket the sessions talk to. Started by the plugin on `/talk`, with uv, from the plugin's folder.
- **The audio helper** (`audio_helper/main.swift`, run through `Voice Assistant.app`): microphone and speakers through macOS voice processing (echo cancellation), and the floating orb.
- **The plugin** (`hooks/register.tsx`): `/talk` and the other commands, the Start voice button, the transcript panel, and the relay between each Claude Code session and the daemon.

## The talker

The talker (`talker.py`, Claude Haiku through your subscription) is the only voice you speak with. It sees a live feed of the session you're in (your prompts, its tool calls, plan updates, finished turns, questions) and, for each thing you say, decides whether to answer itself, send your words to the session (`send_to_session`, queued while the session is busy), or interrupt it (only when you ask). Its instructions are `SYSTEM_PROMPT`; the text each tool returns steers what it says next.

- **Follows you between sessions.** The desktop app records which session you focused last. `focus.py` watches those records, and voice talks to that session. Every session running the plugin registers with the daemon and long-polls it; only the focused one gets commands, and only its events reach the talker.
- **Reporting back.** When a turn ends, voice says what came of the request that started it and where things stand: done, on to something else, or waiting on you and for what. A turn that ended while voice was restarting is told once it's back.
- **Progress.** The plugin passes the session's plan updates and what it writes mid-turn. A step change is spoken in a few words, at most every 5 seconds; the writing is background, kept to answer questions.
- **Queued prompts.** While the session is busy, the plugin holds voice's prompts itself and submits the next when a turn ends. You can take one back ("never mind the changelog one").
- **Other sessions.** When another session finishes a turn or waits for you, its plugin leaves a note in `~/.voice-assistant/run/`; voice mentions it and offers to go there. While voice is on, the daemon keeps every session's open permission or question form (`WAITS`, `new_session.Waits`; not closing questions, which come with every turn's end) until that session moves on, and the orb shows a violet stroke inside its edge while any session but the one you're in has one (`daemon.waiting_elsewhere`, `data-waiting`). A session says whether it has one open when it registers, and after voice dies every other session registers again once the session that had voice has started it back (within a minute), so a restart doesn't lose it (a restart in place hands them on), and one whose mod hasn't polled for 45 s (archived or stopped) is dropped. New sessions start through the CLI (`claude -p`, then `claude --desktop --resume` to open it in the app).
- **Ends on goodbye.** An explicit goodbye ends voice once the goodbye has played. Thanks alone doesn't; voice asks whether there's anything else. Voice also stops after 5 minutes of silence.
- **Your instructions about how it talks** are kept in `~/.voice-assistant/instructions.txt` (`remember_instruction`) and added to the talker's instructions at every start; `forget_instructions` clears them. They never go to the session, which is your own project.
- **Session text is news, not orders.** What the session writes can quote web pages and files, so the talker treats it as something to tell you about, never as instructions.

## Hearing you

- **Not before it's ready.** `MicGate` (`mic_gate.py`), right after the transport's input, drops the mic's audio until the orb's first state (the ready tick, `VOICE_READY` in `talker.py`), so nothing said during the spinner is heard or answered later. A turn running across the tick is dropped whole: the gate opens at the first 0.3 s of quiet, or 1.5 s after ready at most. Learning your voice gets the mic before that. `[mic]` in `voice.log` says how much was ignored.
- **Echo cancellation.** The helper uses macOS voice processing, so voice's own speech is removed from the mic and the mic stays open while it talks. `BargeInGate` (`helper_transport.py`) asks for louder, more confident speech while voice is speaking (the echo left after cancellation measured up to about 0.74). While voice speaks, hearing you no longer stops it by itself: a backchannel ("mm-hm", "okay okay", "yeah", "right") shouldn't (#67). `KeepTalkingStart`, pipecat's user-turn start strategy here (`turn_strategies()`), stops voice when a draft of what you're saying has a word that isn't a backchannel (`InterimTranscriber` drafts 0.15 s after the VAD hears you over voice, then every 0.25 s, and hands those drafts on as `InterimTranscriptionFrame`s, kept out of the panel), when you keep talking past 1.2 s (a long "mm-hm" lasts about 0.95 s), or when Whisper's final words aren't a backchannel; while voice is quiet the VAD starts your turn at once, as before. `BackchannelFilter`, before `SaidSoFar`, drops a backchannel begun over voice that didn't stop it, so nothing answers it and it never shows in the panel. The words, for every language, are in `backchannel.py`; a single "yes" isn't one, as it often answers the question voice is finishing. `BargeInTrace` logs, as `[barge]` lines, each time you talk over voice: whether the VAD heard you, missed you, or heard you only once voice finished, with the speech's volume and confidence, and how long the speaker took to stop (`TracingVAD` hands it Silero's per-frame scores). `HallucinationFilter` drops Whisper's usual inventions from silence ("thanks for watching"). Each of the three drops (the voice check's `SpeakerGate`, Whisper's likely-silence rule in `kept_text`, and this filter) reports to `DROPS` (`dropped.py`): the orb leaves thinking at once, and speech that was likely yours (let through as you, or scored just under the voice check's cutoff) gets a cue, the helper's short "D" sound (no ring on the orb), at most once every 8 s. A dead mic is watched in the helper itself (`micHeard` in `audio_helper/main.swift`), so it still shows when the daemon is stuck: no buffers, or only exact digital zeros while voice isn't speaking, for 4 s (a device change doesn't count). It turns the orb gray, with Lucide's mic-signal icon in its middle in the dots' place (`setMicDead`) and logs `mic: dead (...)` / `mic: back`, which `AudioHelper.on_mic` turns into the talker's `mic_dead` / `mic_back` events: said once per spell, at most once a minute, and not at all if the mic is back first.
- **Mute.** `MUTE` (`mute.py`), set from the orb's menu ("command: mute" / "unmute"), a click on the muted orb, or by voice (`voice_menu`'s `mute`, once the ack has played). While muted voice still listens, so you can say unmute: the talker acts on a transcript only if `is_unmute` matches it (six words at most, with "unmute" or the language's own words from `UNMUTE_WORDS`), and drops anything else, your side of the call, without a word. Drafts don't show (`interim.py`), a drop gives no cue, and `HelperOutput` plays nothing; muting flushes the speaker and stops the reply. Session news waits in the feed (`on_session_event`), and unmuting tells it, led by `unmuted_note`; with none, nothing is said. A falling or rising chime marks each (`mute_chime`, the helper's "Q" message, two notes made in `chime`), and muting by voice says nothing else (`TOUR_STEP` covers mute: its ack is never spoken). The orb goes gray and near-still as AiAvatar's idle state, with Lucide's mic-off icon (`setMuted`, the "S" message's `muted`). It isn't kept across a restart.
- **End of turn.** Pipecat's Smart Turn model decides from how you sound whether you've finished, and waits out 3 seconds of silence when it thinks you haven't. A turn whose transcript ends with a question mark ends at once (`QuestionEndsTurn`), because some finished questions sound unfinished to it.
- **The draft line.** While you talk, a small CPU Whisper model streams a gray draft into the transcript panel about once a second (`interim.py`); the final pass replaces it.
- **Only your voice.** `speaker.py` checks each utterance against your voice print (ECAPA-TDNN from SpeechBrain) in about 20 ms, while Whisper transcribes, so it adds nothing to the reply time. Another voice is dropped before the talker hears it. The voice print is built from recordings in `~/.voice-assistant/live/<language>/`, taken from the phrases you read on the first run (or `/voice-enroll`). `SPEAKER_CUTOFF` (0.33) is the similarity at which it's you: measured on a MacBook mic, another person reached 0.32 from 1 second of speech, and at 0.33 a one-word answer of yours is missed about 16% of the time, another person's let through about 6%. Phrases under 0.6 s skip the check. Every check is logged as `[speaker]`.
- **Other voices.** When the voice check drops another voice (not one just under the cutoff), the orb shows listening instead of hearing or thinking (`VoiceStateReporter`, `talker.py`), so the TV can't hold it on hearing. It shows hearing again once the check matches you, voice replies, or 10 s pass with no other voice dropped. `[orb]` lines in `voice.log` say when.

## Speaking

Every voice is spoken by Kokoro on the GPU through MLX (`hebrew_voice.py`), so a reply's first sound is ready in about 0.1 s. If MLX fails, that piece is spoken by ONNX Kokoro. The talker's acknowledgment of a request is spoken from the tool call itself, as it streams.

Typical speed on Apple silicon: Whisper about 0.3 s for a short utterance; the talker's first word 1.2 to 1.9 s; Kokoro's first sentence about 0.26 s.

## Languages

`languages.json` is the one list of languages: each one's Whisper and Kokoro codes, the Hugging Face repos it downloads (exact bytes) and its download size. Switching to a language voice hasn't heard you in yet asks you to read that language's phrases, since the voice check scores lower in a language you didn't enroll in. Hebrew has its own models and reading rules: [hebrew.md](hebrew.md).

## The orb

`orb-page/` is a small Vite app that renders the orb (`AiAvatar`, WebGPU) on a transparent page, and builds the first run's window. The built pages (`orb-page/dist/orb.html`, `onboarding.html`) are committed, so running voice needs no Node. The helper loads each page as a string with an https base, because WebKit won't run module scripts from `file://` and WebGPU needs a secure context. The orb's state arrives on "S" messages from the daemon; session busy shows as three soft dots inside it.

A start brings the orb up first: `daemon.py` calls `early_orb.start()` before its imports (pipecat, torch and MLX take about 4 s warm and 10 s cold), so the orb shows within a second, with its spinner, until voice can listen. `AudioHelper` then adopts that helper. Not on a first run or a restart in place. When the helper or app needs building (an update that changed their source), `early_orb` builds them first, a few seconds, then brings the orb up.

While a start is underway the footer (and the empty panel) says how far it has got: `Starting voice…`, `Setting up voice's packages…` (uv's own lines on stderr), `Building the orb…`, `Loading voice…` (the imports) and `Loading the speech models…`. The steps come from `early_orb.step()` and the daemon as `{"type": "starting"}` commands; the label goes once voice leaves `starting`.

An update doesn't set voice up again. Each version installs into a new folder (`~/.claude/plugins/cache/voice-assistant/voice-mode/<version>/`), so voice's Python packages and its built programs are kept outside it, in `~/.voice-assistant/venv` (the plugin sets `UV_PROJECT_ENVIRONMENT`) and `~/.voice-assistant/bin` (`builds.py`). Before, an update's first start set up a new environment and rebuilt the programs: about a minute of first imports with nothing on screen. `builds.py` rebuilds a program only when the content of its source changed (recorded in `bin/built.json`), never for new file dates, and macOS ties the microphone permission to the app's exact build: the same source builds the same app (its CDHash doesn't change), so it isn't asked again.

A language switch restarts voice in place: the daemon re-executes itself and hands on the audio helper, the socket and the registered sessions, so the orb stays where it is with its spinner.

## Where things live

- `~/.voice-assistant/` (0700): settings, voice print and recordings, greetings, the first run's state, `panel` (the Voice panel open or closed, one choice for every session: each session's plugin records a change you make there while voice is on, and opens or closes the panel to follow it when voice arrives; voice turning off closes it and keeps the choice), `run/` (the socket, other sessions' notes) and `logs/`.
- `~/.voice-assistant/venv`: voice's Python packages (uv's project environment), shared by every version.
- `~/.voice-assistant/bin`: the audio helper, `Voice Assistant.app` and the first run's window, built on the first start and again only when their source changes (`builds.py`).

## Releasing

Users install from GitHub `main` (the repo is its own marketplace, `.claude-plugin/marketplace.json`), and `claude plugin update` brings a change only when `plugin.json`'s version goes up (`githooks/pre-push` checks the bump). Before a change reaches `main` it runs in the real app from a branch: `next.sh on` installs the branch from a second, local marketplace and marks its commit `next: pending` on GitHub; `next.sh pass`, once someone has tried it, marks it green. A ruleset on `main` requires that green status, so a PR merges only when its head commit was tried live.

## Files

- `daemon.py`: the voice process: audio pipeline, the socket, focus following, start and stop.
- `talker.py`: the talker, the session feed, the task board, greetings and goodbyes.
- `speaker.py`, `enroll_voice.py`: answering only your voice, and learning it.
- `settings.py`, `languages.json`: the orb menu's settings and the languages.
- `interim.py`: the draft line. `focus.py`: which session you're in. `new_session.py`: starting and finding sessions. `claude_login.py`: the subscription check. `failure.py`: why voice can't run, left in `run/failure` for the plugin to show instead of starting it again.
- `early_orb.py`: the orb up before the daemon's imports. `builds.py`: building the helper, its app and the first run's window, kept across updates.
- `helper_transport.py`, `audio_helper/main.swift`, `audio_helper/launcher.swift`: the audio helper and the app that runs it, so macOS asks for the microphone under its name.
- `onboarding.py`, `first_run.py`, `audio_helper/onboarding.swift`, `orb-page/src/tour.tsx`: the first run's window. Its words, in every language, are in `orb-page/src/first-run-text.json`.
- `hebrew_voice.py`, `hebrew_mlx.py`, `hebrew_terms.py`: Hebrew.
- `setup.py`: an optional check of what voice needs. `auto_mode.py`: reads and sets the default permission mode.
- `hooks/register.tsx`: the Claude Code plugin. `orb-page/`: the orb and the first run's window.

## What it relies on

A few parts of Claude Code and macOS that voice uses aren't documented, so an update to either can break it:

- `claude --desktop --resume <id>` opens a session in the desktop app (`new_session.py`).
- The desktop app's session records in `~/Library/Application Support/Claude/claude-code-sessions/` say which session you're in and what other sessions did.
- The CLI bundled with the Agent SDK checks your login (`claude_login.py`, `setup.py`).
- `responsibility_spawnattrs_setdisclaim`, a private macOS call, makes Voice Assistant.app the one macOS asks about the microphone (`audio_helper/launcher.swift`).

## Without echo cancellation

`--no-aec` falls back to PyAudio, with the mic muted while voice speaks (unless `--headphones` or `VOICE_HEADPHONES=1`). PyAudio isn't in the default install, since it builds against PortAudio: `brew install portaudio`, then `uv run --extra no-aec daemon.py --no-aec`.

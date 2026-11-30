# UniFi Camera Voice Assistant

This add-on turns supported UniFi Protect cameras into Home Assistant Assist
satellites. It runs the RTSP microphone bridge, Linux Voice Assistant, and the
Protect speaker bridge together inside Home Assistant OS. One camera or up to
four can be configured; each camera is its own satellite.

It is based on
[OHF-Voice/linux-voice-assistant](https://github.com/OHF-Voice/linux-voice-assistant),
which provides the Linux Voice Assistant runtime.

## Before installing

In UniFi Protect:

1. Enable the camera microphone and an RTSP stream under the camera's
   **Settings > Advanced > RTSP** page. Only the audio is used, so the
   lowest resolution is the best choice.
2. Copy the complete `rtsp://` or `rtsps://` URL.
3. Create a dedicated **local UniFi OS user**, not a UI.com/cloud user.
4. Grant that account Protect **Full Management** for the selected camera.

The broad permission is currently required by Protect's talkback API. Use a
unique password and do not reuse an administrator's credentials.

## Known supported devices

| Device | Microphone | Speaker talkback | Status |
|---|---|---|---|
| UniFi Protect G4 Instant | Yes | Yes | Tested and supported |
| UniFi AI 360 | Yes | Yes | Tested as a single camera |

Other UniFi Protect cameras are currently unverified. Compatible cameras must
provide an audio-enabled RTSP(S) stream and speaker talkback through Protect.

## Configuration

Everything is entered in ordinary fields on the **Configuration** tab; there
is no YAML to edit.

For each camera:

- **RTSP(S) URL**: the complete URL copied from Protect.
- **Name in UniFi Protect**: the camera's exact display name. This is how the
  add-on finds the camera's speaker.
- **Name in Home Assistant**: what the Assist satellite is called.

Shared by all cameras:

- **Protect controller**: hostname/IP and optional port, such as
  `192.168.1.1` or `https://unifi.local:443`.
- **Protect username/password**: the dedicated local account.
- **Verify controller TLS**: leave disabled for the usual self-signed local
  certificate; enable only when the certificate is trusted by the container.
- **Microphone sample rate**: keep `16000` for Linux Voice Assistant.

## Multiple cameras

Up to four cameras can run at once, each as its own Assist satellite. The
form shows **Camera 1** and **Camera 2**. Fill in Camera 2's RTSP URL and
Protect name to add a second camera, or leave them empty to run one. For a
third and fourth camera, switch on **Show unused optional configuration
options** to reveal the Camera 3 and Camera 4 fields.

The local Protect account needs Full Management for every camera you enter.

**Names.** A camera's Home Assistant name is optional. If you leave Camera 2's
name empty, or leave Camera 1's at its default while using more than one
camera, the satellite takes the camera's Protect name.

**Ports.** Each camera has its own ESPHome port, fixed by its position:

| Camera | ESPHome port |
|---|---|
| Camera 1 | `6053` |
| Camera 2 | `6063` |
| Camera 3 | `6073` |
| Camera 4 | `6083` |

The add-on log also prints them at start, for example
`Camera 2 (Kitchen Camera): ESPHome port 6063`.

**Keep each camera in its position.** Home Assistant ties a satellite to the
position it was entered in, not to the URL. You can change a camera's URL or
names freely, but if you move a camera's details from Camera 2 to Camera 3 it
becomes a new device in Home Assistant. Camera 1 is the same device whether
or not other cameras are filled in, so adding a second camera never disturbs
an existing single-camera setup.

### Which camera answers

When two or more cameras share a space, only one of them answers.

1. Every camera listens for the wake word.
2. A camera that hears it reports how well it heard it: how loud the speech
   was, plus how confident the wake-word detection was.
3. The add-on waits a quarter of a second for other cameras to report, or
   less if they all have.
4. The camera with the best score plays the chime and takes the request. The
   others do nothing and keep listening.

**A conversation belongs to the camera that started it.** While any camera is
listening, thinking, speaking, or waiting for your answer to a follow-up
question, every other camera ignores the wake word, however clearly it hears
it. They also stay quiet for three seconds after a reply ends, so a reply
coming out of one camera's speaker cannot wake another.

**The first word is not lost.** The wake word is only recognised a moment
after you finish saying it, so a command spoken straight after it ("Hey
Jarvis, turn on the TV") used to lose its first word. Each camera keeps the
last second and a half of audio, and the camera that answers first sends the
audio from the moment the wake word ended, about 150 ms before it was
detected. It never sends any of the wake word itself: Home Assistant would
take that for the start of your request and stop listening at the pause that
follows.

**A stuck listener is reset.** If a camera sits in "listening" for 15 seconds
with no progress from Home Assistant (for example a stalled speech-to-text
call), it is returned to idle and the log says so. This also frees the other
cameras.

If anything in this mechanism fails, each camera simply answers on its own
again, as if it were the only one. It never stops the cameras from answering.

**Near-ties go to the camera that sees you.** When two cameras score within
3 of each other, the one on which UniFi Protect is currently detecting a
person answers. This needs person detection switched on for the cameras in
Protect. If both or neither see a person, the higher score answers. In rooms
that are open to each other, draw each camera's smart-detection zone around
its own room in Protect, otherwise both will see you and the tie-break cannot
help.

### Reading the log

Every decision is one line in the add-on log, starting with `[arbiter]`.

A wake word heard by both cameras:

```text
[arbiter] "Hey Jarvis": camera_2 (Kitchen) answers | camera_2 score -17.3 dB, level -23.0 dBFS, confidence 0.990 (95% above cutoff) | camera_1 score -31.0 dB, level -34.0 dBFS, confidence 0.900 (50% above cutoff) | arrived 180 ms apart
```

- **level** is how loud the speech was at that camera. Closer to zero is
  louder; a difference of 6 is roughly twice as loud.
- **confidence** is the wake-word detector's certainty, and the percentage
  shows where it sits between your sensitivity setting and certain.
- **score** is the level, plus the camera's calibration, plus up to 2 for
  confidence. The highest score answers. Loudness is deliberately the main
  ingredient: on real cameras it follows distance and confidence does not.
- **sees a person** appears after a camera's figures when Protect is detecting
  a person there, and the line ends with `tie broken by presence` when that
  decided it.
- **arrived ... apart** is the delay between the cameras' streams.

A wake word that was suppressed, and why:

```text
[arbiter] suppressed camera_1 (Living Room): camera_2 (Kitchen) in active conversation (listening) | level -15.0 dBFS, confidence 0.950 (75% above cutoff) | 4200 ms after the last decision
[arbiter] suppressed camera_1 (Living Room): echo guard, a reply just ended | level -30.1 dBFS
[arbiter] suppressed camera_1 (Living Room): duplicate, this wake word was just decided | level -31.0 dBFS | 310 ms after the last decision
```

The word in brackets is what the other camera was doing: `listening`
(including waiting for your answer to a follow-up question), `thinking` or
`speaking`.

Each run on the camera that answered:

```text
[camera_2] ... Run on camera_2 (Kitchen): wake word ended about 17:29:11.674, detected 17:29:11.824, stream started 17:29:11.887, pre-roll starts 0 ms after wake word end, sent 214 ms of earlier audio first (150 ms from before the detection, 64 ms while deciding).
```

"Ended about" is an estimate: the detection time minus the shortest time the
detector needs. "Pre-roll starts 0 ms after wake word end" confirms that
nothing from before that moment was sent.

Each assistant also logs what it plays, and the speaker bridge logs when
sound actually reaches a camera, how loud it was and what was sent to UniFi
Protect:

```text
[camera_2] ... Playback on camera_2 (Kitchen): wake chime -> ucv_camera_2_out
[speaker-bridge] camera_2: playing on "Kitchen" (from ucv_camera_2_out.monitor)
[speaker-bridge] camera_2: finished playing on "Kitchen" after 3.4 s: peak -3.1 dBFS, RMS -17.8 dBFS; 89 AAC frames (27.4 kB) sent to Protect
[speaker-bridge] camera_2: talkback session to "Kitchen" closed after 11.6 s: sent 251 AAC frames (41.9 kB); it opened in 140 ms
```

Peak and RMS describe the audio the bridge encoded, where 0 dBFS is the
loudest possible. Speech normally peaks between about -12 and 0 dBFS. A
talkback session is opened when a sound starts and closed a few seconds after
the last one, so a conversation normally shares one session.

Person detection is logged when it starts and stops:

```text
[speaker-bridge] presence: watching 2 camera(s) for people
[speaker-bridge] presence: camera_2 sees a person
[speaker-bridge] presence: camera_2 no longer sees a person
```

The quoted name on the speaker-bridge lines is the camera in UniFi Protect
that received the audio. To check the routing, use Home Assistant's Assist
satellite **Announce** action on one satellite at a time and confirm that the
right camera speaks and that the lines above name it.

### Testing that a conversation is protected

This checks that a camera in a conversation keeps it when the other camera
hears the wake word. Have the add-on log open.

During a reply (simplest):

1. Stand under the first camera and say "Hey Jarvis, tell me a long story."
2. While it is still talking, walk under the second camera and say
   "Hey Jarvis" clearly.
3. Expected: no chime from the second camera, the story continues, and the
   log shows `suppressed camera_N (...): camera_M (...) in active conversation
   (speaking)`.

During a follow-up question:

1. Stand under the first camera and say "Hey Jarvis, ask me a question."
2. Wait for it to finish asking. It is now listening for your answer without
   a wake word.
3. Within a few seconds, from under the second camera, say
   "Hey Jarvis, what time is it?"
4. Expected: no chime from the second camera. The first camera takes what
   you said as your answer, in the same conversation. The log shows
   `suppressed ... in active conversation (listening)`, and Home Assistant
   shows one pipeline run for that moment, not two.

If no `suppressed` line appears, the second camera did not detect the wake
word at all, which is not a failure of the rule. Repeat it closer to that
camera.

### Tuning

All of these are under **Show unused optional configuration options**.

- **The wrong camera answers, and the levels are similar when you stand
  midway between the cameras.** Nothing to calibrate; the cameras really do
  hear you about equally there.
- **One camera always reports a higher level, even when you stand midway.**
  Give the quieter camera a **loudness calibration** equal to the usual
  difference, for example `4`.
- **You want a faster chime.** When both cameras hear you, the add-on already
  decides the moment the second one reports, usually well under 250 ms. The
  full wait only applies when one camera alone hears the wake word. Lowering
  **Closest camera: wait (ms)** to about `150` shortens that case, at the
  risk of deciding before a slower stream arrives.
- **Both cameras answer, and the log shows one "answers ... no other camera
  heard it" line followed by an "ignored: same wake word was just decided"
  line.** The second camera's stream is slower than the wait. Add the
  "ms after the last decision" figure to **Closest camera: wait (ms)**, plus
  a little.
- **A camera wakes on another camera's reply.** Raise **Closest camera: quiet
  time after a reply (ms)**, or lower the satellites' speaker volume.
- **Long requests are cut off.** Raise **Reset a stuck listener after (s)**.
- **The first word of a command is still missing.** Check the `Run on` line.
  The add-on sends everything from the estimated end of the wake word. If a
  word is still lost, the estimate is too late for your wake word; report the
  line and what was recognised.
- **Home Assistant stops listening too early after the wake word.** Set
  **Most audio to send from before the wake word was detected (ms)** to `0`
  to send nothing from before the detection.

### Advanced options

These are hidden until you switch on **Show unused optional configuration
options**, and none is needed for a normal setup:

- **Default wake word model**: the wake word a new satellite starts with, for
  example `hey_jarvis`. It can still be changed per satellite in Home
  Assistant.
- **Camera N: group**: cameras that can hear each other belong in the same
  group. By default all cameras share one.
- **Camera N: loudness calibration (dB)**: between -24 and 24, added to that
  camera's loudness when cameras are compared.

Configuration and downloaded LVA state are stored in the add-on's private
`/data` directory and are included in Home Assistant backups.
The ESPHome device identity is also persisted there, so restarting or updating
the add-on does not cause a MAC-address mismatch in Home Assistant.

## Add the satellite to Home Assistant

After the add-on log reports that Linux Voice Assistant has started:

1. Follow Home Assistant's
   [local voice assistant guide](https://www.home-assistant.io/voice_control/voice_remote_local_assistant/)
   to install local speech-to-text and text-to-speech services and create an
   Assist voice assistant. In a typical local setup, Speech-to-Phrase or
   Whisper handles speech-to-text and Piper handles text-to-speech.
2. Go to **Settings > Devices & services > Add integration**.
3. Select **ESPHome**.
4. Enter the Home Assistant host's LAN IP or hostname and port `6053`.
5. Finish setup, then assign the voice assistant you created and the desired
   wake word to the new Assist satellite.

With several cameras, repeat steps 2 to 5 once per camera, using each
camera's port, and give each satellite its own area.

The voice assistant defines how Home Assistant processes requests and generates
spoken responses; the satellite provides the camera microphone and speaker.
Also [expose the entities you want to control to Assist](https://www.home-assistant.io/voice_control/voice_remote_expose_devices/)
so voice commands can access them.

Port `6055` exposes the first camera's LVA peripheral API. Most installations
only use the ESPHome ports.

## Troubleshooting

### Initial ESPHome setup keeps spinning

The initial ESPHome setup dialog can keep spinning even though Home Assistant
has added the device successfully. Go to **Settings > Devices & services >
ESPHome** and open the new satellite device. Confirm that its **Assistant** and
**Wake word** settings are assigned correctly, then review the remaining device
settings before testing a voice request.

The log should show, in order:

1. the private PulseAudio server and virtual microphone becoming ready;
2. Linux Voice Assistant starting; and
3. the speaker bridge connecting to the named camera, stating the audio
   format it sends next to the one the camera asks for, and passing a
   talkback test:

```text
[speaker-bridge] connected to "Kitchen"; sending AAC-LC in ADTS, 22050 Hz, 1 channel, 64 kb/s (the camera asks for aac, 22050 Hz, 1 channel, 16 bit) to the controller's talkback WebSocket /proxy/protect/api/ws/talkback
[speaker-bridge] talkback test session opened in 180 ms; a session is opened for each playback
```

With several cameras, each assistant's lines begin with its camera in
brackets, such as `[camera_2]`, and the bridges name the camera they are
reporting on.

### The log says a camera is playing, but nothing is heard

Read the `finished playing` line for that playback:

- `NOTHING was sent to Protect` or a `talkback session ... failed` line: the
  bridge could not open a talkback session. The reason is on the `failed`
  line; check the account's permission and that the camera is online.
- A level marked `very quiet`, or a peak far below -30 dBFS: the audio left
  the assistant almost silent. Check the satellite's media player volume in
  Home Assistant.
- A normal level and a normal number of frames sent: the audio reached UniFi
  Protect, so look at the camera. Check its speaker volume in Protect, and
  the startup line for a warning that the camera asks for a codec the bridge
  does not send.

Earlier versions opened one talkback session at start and kept it for as long
as the add-on ran. On UniFi AI 360 cameras replies were heard for the first
few minutes after a start and then no longer, with no error. A session is now
opened for each playback instead.

### An announcement plays its chime but not the message

Home Assistant can send an announcement, or the opening line of a
conversation it starts, as two files: a chime followed by the spoken message.
The assistant used to ask for the message only after the chime had finished,
and that late request could fail, leaving a chime, silence, and then an open
microphone.

With more than one camera configured, the add-on now fetches the message the
moment the announcement arrives and plays it from a local copy. The log shows
what was received and what happened to it:

```text
[camera_2] ... Announcement on camera_2 (Kitchen) has 2 files: [1] http://.../preannounce.mp3; [2] http://.../api/tts_proxy/....mp3
[camera_2] ... Playing file 2 on camera_2 (Kitchen) from a local copy (48 kB in 1.3 s, HTTP 200, audio/mpeg).
```

If the message still does not play, the reason is on the line that replaces
the second one, for example:

```text
[camera_2] ... File 2 on camera_2 (Kitchen) could not be fetched (HTTP 404 Not Found); letting the player try http://... itself.
```

An HTTP error or an empty body there means Home Assistant did not produce the
audio, which points at the text-to-speech service rather than the camera.

### The add-on stops with a configuration error

The log names the problem and the camera it concerns, for example
`Camera 2: the Protect camera name is required` when only one of a camera's
two required fields is filled in, or a note that two cameras were given the
same URL. Correct it on the **Configuration** tab and start the add-on again.

If the camera is not found or talkback is unauthorized, verify the exact camera
name, use a local (not cloud/SSO) account, and confirm Protect Full Management.
If microphone audio is silent, verify that the selected RTSP stream includes
audio and that the camera microphone is enabled.

The camera can hear its own speaker. Reduce speaker volume or shorten responses
if placement causes echo or feedback.

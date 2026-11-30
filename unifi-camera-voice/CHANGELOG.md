# Changelog

## 0.1.12

Test build from the multi-camera fork. Not an upstream release.

- Add an icon and a logo, shown in Home Assistant's add-on list and on the
  add-on's page.

## 0.1.11

Test build from the multi-camera fork. Not an upstream release.

- Fix cameras going silent a few minutes after the add-on starts while the
  log still reported each playback. The speaker bridge held one talkback
  session open for as long as it ran; it now opens a session when a sound
  starts and closes it a few seconds after the last one.
- Log the peak and RMS level of every playback and how much audio was sent to
  UniFi Protect, and report each talkback session when it closes.
- At start, log the audio format sent next to the one the camera asks for,
  warn if the camera asks for a codec the bridge does not send, and test
  talkback once.
- Restart the encoder if a camera's talkback format changes while running.
- A sound in the first five seconds after a start is no longer delayed: the
  encoder used to read that much audio before producing any.

## 0.1.10

Test build from the multi-camera fork. Not an upstream release.

- Fix requests ending early with "STT response contained no text": the audio
  sent ahead of the stream started inside the wake word, so Home Assistant
  heard "...vis", then a pause, and stopped listening. It now starts at the
  wake word's end and never earlier.
- The run log states how far after the wake word's end the pre-roll starts.

## 0.1.9

Test build from the multi-camera fork. Not an upstream release.

- Fix announcements and started conversations that arrive as two files (a
  chime, then the message) playing only the chime. The message is now fetched
  as soon as the announcement arrives and played from a local copy.
- Log the exact media URLs received and the HTTP result of fetching them.
- A failed media request is reported with its real error instead of
  "youtube-dl failed".

## 0.1.8

Test build from the multi-camera fork. Not an upstream release.

- A near-tie between cameras now goes to the one on which UniFi Protect is
  detecting a person.
- Loudness counts for more and wake-word confidence for less (weight 2 dB
  instead of 6), following measurements on two ceiling cameras.
- The decision log shows which cameras currently see a person.
- Fix the first word after the wake word being cut off ("turn on the TV"
  heard as "on the TV"): each camera keeps a rolling buffer and the one that
  answers sends 400 ms of audio from before the detection first.
- Each run logs when the wake word ended, when the stream started and how
  much earlier audio was sent.
- A suppressed wake word is logged as `suppressed camera_X: camera_Y in
  active conversation (listening / thinking / speaking)`.

## 0.1.7

Test build from the multi-camera fork. Not an upstream release.

- Closest camera answers: when several cameras hear the wake word, the one
  that heard it best takes the request and the others stay quiet.
- A conversation belongs to the camera that started it. Other cameras ignore
  the wake word while it is listening, thinking, speaking or in a follow-up.
- An assistant stuck in "listening" with no progress is reset after 15 s.
- The log shows every decision with its scores, what each assistant plays,
  and which camera the sound was sent to.

## 0.1.6

Test build from the multi-camera fork. Not an upstream release.

- Cameras are now entered in plain fields on the Configuration tab (RTSP URL,
  Protect name and Home Assistant name per camera) instead of a YAML list.
- Camera 1 is the same Home Assistant device with or without other cameras.

## 0.1.5

Test build from the multi-camera fork. Not an upstream release.

- Document multi-camera setup on the Documentation tab.

## 0.1.4

Test build from the multi-camera fork. Not an upstream release.

- Run up to four cameras, each as its own Assist satellite, from a `cameras`
  list. Cameras answer independently; choosing the closest one is not active
  yet.
- Update Linux Voice Assistant to 1.1.18.
- Keep RTSP URLs out of the log when a stream cannot be opened.

## 0.1.3

- Link to Home Assistant's local voice assistant setup guide and explain how to
  create an assistant and assign it to the camera satellite.
- Document how to finish configuring the ESPHome satellite when its initial
  setup dialog keeps spinning.

## 0.1.2

- Persist the ESPHome device MAC so Home Assistant reconnects after add-on
  restarts and updates.
- Document the UniFi Protect G4 Instant as the currently verified supported
  camera.

## 0.1.1

- Clarify that the status-light automation uses the camera status-light switch
  provided by the UniFi Protect integration.
- Credit OHF-Voice/linux-voice-assistant as the project's upstream foundation.

## 0.1.0

- Initial Home Assistant OS add-on.
- Run the RTSP microphone bridge, Linux Voice Assistant, and Protect talkback
  bridge in a single supervised container.
- Persist assistant configuration and downloaded data across updates.

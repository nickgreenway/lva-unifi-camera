# Changelog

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

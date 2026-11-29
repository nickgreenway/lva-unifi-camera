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

In this version every camera listens and answers on its own. When several
hear the same wake word, Home Assistant accepts the first request it receives
and rejects the others, so one camera replies, but not necessarily the
closest. Choosing the best-placed camera is in development. Its settings
(the **Closest camera** options under the unused optional options) are
accepted now and take effect once it is released.

Cameras in the same space can hear each other's replies. If one camera wakes
on another's speech, lower the speaker volume of the satellites in Home
Assistant.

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
3. the speaker bridge connecting to the named camera.

With several cameras, each assistant's lines begin with its camera in
brackets, such as `[camera_2]`, and the bridges name the camera they are
reporting on.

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

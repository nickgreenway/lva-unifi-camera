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

Configure all required values before starting:

- **Camera RTSP(S) URL**: the complete URL copied from Protect.
- **Protect camera name**: the camera's exact display name.
- **Protect controller**: hostname/IP and optional port, such as
  `192.168.1.1` or `https://unifi.local:443`.
- **Protect username/password**: the dedicated local account.
- **Verify controller TLS**: leave disabled for the usual self-signed local
  certificate; enable only when the certificate is trusted by the container.
- **Assist satellite name**: the device name shown in Home Assistant.
- **Microphone sample rate**: keep `16000` for Linux Voice Assistant.

For one camera, fill in the fields above and leave **Cameras** empty. For
several, see the next section.

## Multiple cameras

Leave **Camera RTSP(S) URL** and **Protect camera name** empty and list the
cameras in the **Cameras** field instead. The controller, username and
password are shared by all of them, so the local account needs Full
Management for every listed camera.

```yaml
- id: living_room
  name: Living Room Camera
  rtsp_url: rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_1?enableSrtp
  protect_camera: Camera Name 1
- id: kitchen
  name: Kitchen Camera
  rtsp_url: rtsps://PROTECT_CONTROLLER:7441/STREAM_ID_2?enableSrtp
  protect_camera: Camera Name 2
```

| Field | Required | Meaning |
|---|---|---|
| `id` | Yes | A short permanent label: lowercase letters, digits and underscores, at most 24 characters. The camera's Home Assistant device is tied to it, so choose it once and do not change it. |
| `name` | Yes | The satellite name shown in Home Assistant. Can be changed at any time. |
| `rtsp_url` | Yes | The complete RTSP(S) URL copied from Protect for this camera. |
| `protect_camera` | Yes | The camera's exact display name in Protect. |
| `group` | No | Cameras that can hear each other belong in the same group. Defaults to one shared group. |
| `gain_offset_db` | No | Calibration between -24 and 24 added to this camera's loudness when cameras are compared. Defaults to 0. |

Up to four cameras are supported. Each one gets its own ESPHome port, assigned
the first time it is seen and kept from then on:

| Camera | ESPHome port |
|---|---|
| First | `6053` |
| Second | `6063` |
| Third | `6073` |
| Fourth | `6083` |

The add-on log prints the port of every camera when it starts, for example
`Camera 'kitchen' (Kitchen Camera): ESPHome port 6063`. Reordering the list,
renaming a camera or adding another never moves an existing camera to a
different port or device. Removing a camera frees its port for the next new
one.

**Default wake word model** (`wake_model`) sets the wake word a new satellite
starts with, for example `hey_jarvis`. It can still be changed per satellite
in Home Assistant.

### Which camera answers

In this version every camera listens and answers on its own. When several
hear the same wake word, Home Assistant accepts the first request it receives
and rejects the others, so one camera replies, but not necessarily the
closest. Choosing the best-placed camera is in development; the
**Closest camera answers** (`arbitration`) settings are accepted now and take
effect once it is released.

Cameras in the same space can hear each other's replies. If one camera wakes
on another's speech, lower the speaker volume of the satellites in Home
Assistant.

### Moving from one camera to several

Clear the single-camera fields and add the cameras to the list. The first
camera in the list takes over the existing Home Assistant device, including
its area, assistant and automations. Every other camera appears as a new
device.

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

With several cameras, each assistant's lines begin with the camera's id in
brackets, such as `[kitchen]`, and the bridges name the camera they are
reporting on.

### The add-on stops with a configuration error

The log names the problem and the camera it concerns, for example a missing
field, an `id` used twice, or the single-camera fields being filled in
together with the camera list. Correct it on the **Configuration** tab and
start the add-on again.

If the camera is not found or talkback is unauthorized, verify the exact camera
name, use a local (not cloud/SSO) account, and confirm Protect Full Management.
If microphone audio is silent, verify that the selected RTSP stream includes
audio and that the camera microphone is enabled.

The camera can hear its own speaker. Reduce speaker volume or shorten responses
if placement causes echo or feedback.
